"""Offline unit tests for OCI index resolution against the fake registry.

Covers both the original resolution/verification behavior and the new
process-level index cache with conditional (If-None-Match / 304) requests.
"""

import os
import sys
import threading
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app.admission.cache import CacheKey, IndexCache  # noqa: E402
from app.admission.config import Settings  # noqa: E402
from app.admission.images import parse_image_reference  # noqa: E402
from app.admission.registry import (  # noqa: E402
    NotAnIndex,
    Platform,
    PlatformMissing,
    RegistryClient,
    RegistryError,
)
from tests.fake_registry import FakeRegistry  # noqa: E402

SETTINGS = Settings(
    allowed_registries=("localhost:5000",),
    registry_upstream="http://registry.invalid",
    default_platforms=("linux/amd64", "linux/arm64"),
    request_timeout=1.0,
    index_cache_size=16,
)
AMD64 = Platform("linux", "amd64")
ARM64 = Platform("linux", "arm64")
BOTH = (AMD64, ARM64)


def tag_requests(fake: FakeRegistry, repository: str, tag: str):
    return [
        (repo, ref, etag)
        for repo, ref, etag in fake.call_log
        if repo == repository and ref == tag
    ]


class RegistryResolutionTests(unittest.TestCase):
    def _client(self, fake: FakeRegistry, cache_size: int = 16) -> RegistryClient:
        return RegistryClient(
            SETTINGS, fetcher=fake.fetcher, cache=IndexCache(cache_size)
        )

    def test_full_index_resolves_to_index_digest(self):
        fake = FakeRegistry()
        index_digest = fake.add_multi_arch(
            "apps/demo", "v1", ["amd64", "arm64"]
        )
        ref = parse_image_reference("localhost:5000/apps/demo:v1")
        resolved = self._client(fake).resolve_index_digest(ref, BOTH)
        self.assertEqual(resolved, index_digest)
        # tag + two child fetches
        self.assertEqual(len(fake.call_log), 3)
        # First call is unconditional (no cached ETag yet).
        self.assertEqual(fake.call_log[0], ("apps/demo", "v1", None))

    def test_missing_platform_descriptor_denied(self):
        fake = FakeRegistry()
        fake.add_multi_arch("apps/arm-only", "v1", ["arm64"])
        ref = parse_image_reference("localhost:5000/apps/arm-only:v1")
        with self.assertRaises(PlatformMissing) as ctx:
            self._client(fake).resolve_index_digest(ref, BOTH)
        self.assertIn("linux/amd64", str(ctx.exception))

    def test_arch_selector_checks_only_selected_platform(self):
        fake = FakeRegistry()
        index_digest = fake.add_multi_arch(
            "apps/arm-only", "v1", ["arm64"]
        )
        ref = parse_image_reference("localhost:5000/apps/arm-only:v1")
        resolved = self._client(fake).resolve_index_digest(ref, (ARM64,))
        self.assertEqual(resolved, index_digest)
        # tag + one child fetch only
        self.assertEqual(len(fake.call_log), 2)

    def test_child_manifest_unreachable_by_digest_denied(self):
        fake = FakeRegistry()
        fake.add_multi_arch(
            "apps/broken", "v1", ["amd64", "arm64"], omit_child="amd64"
        )
        ref = parse_image_reference("localhost:5000/apps/broken:v1")
        with self.assertRaises(RegistryError) as ctx:
            self._client(fake).resolve_index_digest(ref, BOTH)
        self.assertIn("清单不存在", str(ctx.exception))

    def test_non_index_manifest_rejected(self):
        fake = FakeRegistry()
        ref = parse_image_reference("localhost:5000/apps/single:v1")
        fake.tags[("apps/single", "v1")] = {
            "schemaVersion": 2,
            "mediaType": "application/vnd.oci.image.manifest.v1+json",
            "config": {},
            "layers": [],
        }
        with self.assertRaises(NotAnIndex):
            self._client(fake).resolve_index_digest(ref, BOTH)

    def test_digest_mismatch_rejected(self):
        fake = FakeRegistry()
        fake.add_multi_arch("apps/demo", "v1", ["amd64", "arm64"])
        # Tamper: serve a different child body under the recorded digest.
        for key in list(fake.tags):
            manifest = fake.tags[key]
            if manifest.get("mediaType") == "application/vnd.oci.image.manifest.v1+json":
                fake.tags[key] = dict(manifest, tampered=True)
        ref = parse_image_reference("localhost:5000/apps/demo:v1")
        with self.assertRaises(RegistryError) as ctx:
            self._client(fake).resolve_index_digest(ref, BOTH)
        self.assertIn("摘要不一致", str(ctx.exception))


class IndexCacheConditionalTests(unittest.TestCase):
    def _client(self, fake: FakeRegistry, cache_size: int = 16):
        cache = IndexCache(cache_size)
        return cache, RegistryClient(
            SETTINGS, fetcher=fake.fetcher, cache=cache
        )

    def test_second_admission_uses_conditional_request_and_304(self):
        fake = FakeRegistry()
        index_digest = fake.add_multi_arch("apps/demo", "v1", ["amd64", "arm64"])
        cache, client = self._client(fake)
        ref = parse_image_reference("localhost:5000/apps/demo:v1")

        first = client.resolve_index_digest(ref, BOTH)
        self.assertEqual(first, index_digest)
        first_tag_calls = tag_requests(fake, "apps/demo", "v1")
        self.assertEqual(first_tag_calls, [("apps/demo", "v1", None)])
        self.assertEqual(len(cache), 1)

        # Second admission: tag request must be conditional and answer 304,
        # so no index body is downloaded again.
        second = client.resolve_index_digest(ref, BOTH)
        self.assertEqual(second, index_digest)
        tag_calls = tag_requests(fake, "apps/demo", "v1")
        self.assertEqual(len(tag_calls), 2)
        sent_etag = tag_calls[1][2]
        self.assertIsNotNone(sent_etag)
        self.assertTrue(sent_etag.startswith('"'))
        self.assertFalse(sent_etag.startswith("W/"))

        # Child manifests are re-verified on every admission even on 304:
        # two child fetches per call = four total child requests.
        child_calls = [c for c in fake.call_log if c[1] != "v1"]
        self.assertEqual(len(child_calls), 4)

    def test_304_still_rechecks_platforms_and_missing_child_denies(self):
        # Even when the index is unchanged (304), the child manifests must
        # be fetched again for the platforms required by this admission.
        fake = FakeRegistry()
        fake.add_multi_arch("apps/demo", "v1", ["amd64", "arm64"])
        _, client = self._client(fake)
        ref = parse_image_reference("localhost:5000/apps/demo:v1")

        client.resolve_index_digest(ref, BOTH)

        # The index descriptor for amd64 is still in the cached 304 body,
        # but the child manifest itself is gone. The per-admission
        # re-verification must run and fail.
        cached_index = client._cache.get(CacheKey("localhost:5000", "apps/demo", "v1"))
        self.assertIsNotNone(cached_index)
        amd64_desc = next(
            d for d in cached_index.manifest["manifests"]
            if d["platform"]["architecture"] == "amd64"
        )
        del fake.tags[("apps/demo", amd64_desc["digest"])]

        with self.assertRaises(RegistryError) as ctx:
            client.resolve_index_digest(ref, BOTH)
        self.assertIn("清单不存在", str(ctx.exception))

    def test_tag_repoint_returns_full_body_and_new_digest(self):
        fake = FakeRegistry()
        digest_v1 = fake.add_multi_arch("apps/demo", "v1", ["amd64", "arm64"])
        _, client = self._client(fake)
        ref = parse_image_reference("localhost:5000/apps/demo:v1")
        self.assertEqual(client.resolve_index_digest(ref, BOTH), digest_v1)

        digest_v2 = fake.add_multi_arch(
            "apps/demo", "v2", ["amd64", "arm64"], variant="v2"
        )
        fake.retag("apps/demo", "v1", "v2")

        # The conditional request carries the stale ETag; the registry
        # answers 200 with the new body and the new digest is adopted.
        resolved = client.resolve_index_digest(ref, BOTH)
        self.assertEqual(resolved, digest_v2)
        self.assertNotEqual(digest_v1, digest_v2)
        last_tag_call = tag_requests(fake, "apps/demo", "v1")[-1]
        self.assertIsNotNone(last_tag_call[2])  # conditional request was sent

    def test_304_with_evicted_copy_refetches_full_body(self):
        fake = FakeRegistry()
        index_digest = fake.add_multi_arch("apps/demo", "v1", ["amd64", "arm64"])
        cache, client = self._client(fake)
        ref = parse_image_reference("localhost:5000/apps/demo:v1")
        client.resolve_index_digest(ref, BOTH)

        # The ETag is still sent on the next request, but by the time the
        # 304 arrives the matching cache copy is no longer reusable
        # (evicted/replaced between the two cache lookups).
        key = CacheKey("localhost:5000", "apps/demo", "v1")
        stale_etag = cache.get(key).etag
        # Simulate the copy becoming unreusable between the conditional
        # request and the 304 handling.
        cache.get_for_etag = lambda k, e: None  # type: ignore[method-assign]

        resolved = client.resolve_index_digest(ref, BOTH)
        self.assertEqual(resolved, index_digest)
        calls = tag_requests(fake, "apps/demo", "v1")
        # Conditional 304 first, then an unconditional full refetch.
        self.assertEqual(calls[-2][2], stale_etag)
        self.assertIsNone(calls[-1][2])

    def test_registry_failure_is_not_masked_by_stale_cache(self):
        fake = FakeRegistry()
        index_digest = fake.add_multi_arch("apps/demo", "v1", ["amd64", "arm64"])
        _, client = self._client(fake)
        ref = parse_image_reference("localhost:5000/apps/demo:v1")
        self.assertEqual(client.resolve_index_digest(ref, BOTH), index_digest)

        fake.failures.add(("apps/demo", "v1"))
        with self.assertRaises(RegistryError) as ctx:
            client.resolve_index_digest(ref, BOTH)
        self.assertIn("访问仓库失败", str(ctx.exception))

    def test_child_failure_is_not_masked_by_cached_index(self):
        fake = FakeRegistry()
        index_digest = fake.add_multi_arch("apps/demo", "v1", ["amd64", "arm64"])
        _, client = self._client(fake)
        ref = parse_image_reference("localhost:5000/apps/demo:v1")
        client.resolve_index_digest(ref, BOTH)

        cached = client._cache.get(
            CacheKey("localhost:5000", "apps/demo", "v1")
        )
        arm_desc = next(
            d for d in cached.manifest["manifests"]
            if d["platform"]["architecture"] == "arm64"
        )
        fake.failures.add(("apps/demo", arm_desc["digest"]))
        with self.assertRaises(RegistryError):
            client.resolve_index_digest(ref, BOTH)

    def test_weak_etag_is_not_used_for_conditional_requests(self):
        fake = FakeRegistry()
        index_digest = fake.add_multi_arch("apps/demo", "v1", ["amd64", "arm64"])
        fake.weak_etags.add(("apps/demo", "v1"))
        cache, client = self._client(fake)
        ref = parse_image_reference("localhost:5000/apps/demo:v1")

        self.assertEqual(client.resolve_index_digest(ref, BOTH), index_digest)
        self.assertEqual(len(cache), 0)  # weak validator -> nothing cached

        self.assertEqual(client.resolve_index_digest(ref, BOTH), index_digest)
        tag_calls = tag_requests(fake, "apps/demo", "v1")
        self.assertTrue(all(etag is None for _, _, etag in tag_calls))

    def test_missing_etag_skips_caching(self):
        fake = FakeRegistry()
        index_digest = fake.add_multi_arch("apps/demo", "v1", ["amd64", "arm64"])
        fake.no_etags.add(("apps/demo", "v1"))
        cache, client = self._client(fake)
        ref = parse_image_reference("localhost:5000/apps/demo:v1")
        self.assertEqual(client.resolve_index_digest(ref, BOTH), index_digest)
        self.assertEqual(len(cache), 0)

    def test_cache_size_zero_disables_caching(self):
        fake = FakeRegistry()
        index_digest = fake.add_multi_arch("apps/demo", "v1", ["amd64", "arm64"])
        cache, client = self._client(fake, cache_size=0)
        ref = parse_image_reference("localhost:5000/apps/demo:v1")
        client.resolve_index_digest(ref, BOTH)
        client.resolve_index_digest(ref, BOTH)
        self.assertEqual(len(cache), 0)
        tag_calls = tag_requests(fake, "apps/demo", "v1")
        self.assertEqual(len(tag_calls), 2)
        self.assertTrue(all(etag is None for _, _, etag in tag_calls))
        self.assertEqual(index_digest, client.resolve_index_digest(ref, BOTH))

    def test_lru_eviction_respects_configured_limit(self):
        fake = FakeRegistry()
        cache, client = self._client(fake, cache_size=2)
        for tag in ("v1", "v2", "v3"):
            fake.add_multi_arch("apps/demo", tag, ["amd64", "arm64"])
            ref = parse_image_reference(f"localhost:5000/apps/demo:{tag}")
            client.resolve_index_digest(ref, BOTH)
        self.assertEqual(len(cache), 2)
        # Oldest entry (v1) was evicted.
        self.assertIsNone(
            cache.get(CacheKey("localhost:5000", "apps/demo", "v1"))
        )
        self.assertIsNotNone(
            cache.get(CacheKey("localhost:5000", "apps/demo", "v3"))
        )

    def test_concurrent_same_tag_resolutions_are_not_serialized(self):
        # Two threads resolving the same tag concurrently must both reach
        # the fetcher (the cache never holds a lock across the HTTP call).
        fake = FakeRegistry()
        fake.add_multi_arch("apps/demo", "v1", ["amd64", "arm64"])
        tag_in_flight = threading.Event()
        in_flight_lock = threading.Lock()
        in_flight = 0
        unblock = threading.Event()
        original = fake.fetcher

        def blocking_fetcher(ref, reference, etag=None):
            nonlocal in_flight
            if reference == "v1":
                with in_flight_lock:
                    in_flight += 1
                    if in_flight == 2:
                        tag_in_flight.set()
                # Hold both tag requests simultaneously; a cache lock held
                # across the HTTP call would never let both reach here.
                unblock.wait()
            return original(ref, reference, etag)

        _, client = self._client(fake)
        client._fetch = blocking_fetcher
        ref = parse_image_reference("localhost:5000/apps/demo:v1")
        results: list[Exception | str] = []

        def worker():
            try:
                results.append(client.resolve_index_digest(ref, BOTH))
            except Exception as exc:  # pragma: no cover - failure path
                results.append(exc)

        t1 = threading.Thread(target=worker)
        t2 = threading.Thread(target=worker)
        t1.start()
        t2.start()
        # If the cache serialized tag lookups this would time out.
        self.assertTrue(tag_in_flight.wait(timeout=5))
        unblock.set()
        t1.join(timeout=5)
        t2.join(timeout=5)
        self.assertFalse(t1.is_alive())
        self.assertFalse(t2.is_alive())
        self.assertEqual(len(results), 2)
        self.assertTrue(all(isinstance(r, str) for r in results))
        tag_calls = tag_requests(fake, "apps/demo", "v1")
        self.assertEqual(len(tag_calls), 2)


if __name__ == "__main__":
    unittest.main()
