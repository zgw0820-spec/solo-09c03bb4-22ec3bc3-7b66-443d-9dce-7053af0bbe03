"""Minimal OCI Distribution API client used by the webhook.

Only the subset needed to resolve a tagged image index is implemented:

* ``GET /v2/<name>/manifests/<reference>`` (tag -> index, digest -> child)
* conditional tag requests via ``If-None-Match`` / ``ETag`` so repeated
  admissions for an unchanged tag receive a body-less ``304``
* verification that every requested platform is present in one index and
  that the child manifest can be fetched by the digest recorded there

Only **strong** ETags (``"..."``, never ``W/"..."``) are used for
conditional requests, per RFC 9110.  The client speaks plain HTTP because
the bundled registry is a local, unauthenticated Docker Compose service.
``httpx`` is imported lazily so that the policy modules remain importable
(and unit-testable with a fake manifest fetcher) without third-party
packages installed.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Any, Callable, Protocol

from .cache import CacheKey, CachedIndex, IndexCache
from .config import Settings
from .images import ImageReference

logger = logging.getLogger("image-digest-webhook")

# Media types we accept as multi-platform indexes / manifest lists.
INDEX_MEDIA_TYPES = frozenset(
    {
        "application/vnd.oci.image.index.v1+json",
        "application/vnd.docker.distribution.manifest.list.v2+json",
    }
)
# Media types we accept as per-platform child manifests.
MANIFEST_MEDIA_TYPES = frozenset(
    {
        "application/vnd.oci.image.manifest.v1+json",
        "application/vnd.docker.distribution.manifest.v2+json",
    }
)
ACCEPT_HEADER = ", ".join(sorted(INDEX_MEDIA_TYPES | MANIFEST_MEDIA_TYPES))


class RegistryError(Exception):
    """Base class for registry resolution failures (surfaced in denial)."""


class ManifestNotFound(RegistryError):
    pass


class NotAnIndex(RegistryError):
    pass


class PlatformMissing(RegistryError):
    pass


def is_strong_etag(etag: str | None) -> bool:
    """RFC 9110: strong validators are quoted strings without the W/ prefix."""
    return (
        etag is not None
        and not etag.startswith(("W/", "w/"))
        and len(etag) >= 2
        and etag[0] == '"'
        and etag[-1] == '"'
    )


@dataclass(frozen=True)
class Platform:
    os: str
    architecture: str

    @classmethod
    def parse(cls, value: str) -> "Platform":
        parts = value.split("/")
        if len(parts) != 2 or not all(parts):
            raise RegistryError(f"平台标识非法: {value}")
        return cls(os=parts[0], architecture=parts[1])

    def matches(self, manifest_descriptor: dict[str, Any]) -> bool:
        platform = manifest_descriptor.get("platform") or {}
        return (
            platform.get("os") == self.os
            and platform.get("architecture") == self.architecture
        )

    def __str__(self) -> str:
        return f"{self.os}/{self.architecture}"


@dataclass(frozen=True)
class ManifestResponse:
    """Result of one manifest HTTP request.

    * ``full``      - HTTP 200 with a parsed body, digest and optional ETag
    * ``not_modified`` - HTTP 304; ``etag`` carries the validator that was
      sent on the request and the body must come from the caller's cache
    """

    not_modified: bool
    etag: str | None = None
    digest: str | None = None
    manifest: dict[str, Any] | None = None

    @classmethod
    def full(
        cls, manifest: dict[str, Any], digest: str, etag: str | None
    ) -> "ManifestResponse":
        return cls(
            not_modified=False, manifest=manifest, digest=digest, etag=etag
        )

    @classmethod
    def not_modified_result(cls, sent_etag: str) -> "ManifestResponse":
        return cls(not_modified=True, etag=sent_etag)


class ManifestFetcher(Protocol):
    """Callable returning the response for (ref, reference[, etag])."""

    def __call__(
        self,
        ref: ImageReference,
        reference: str,
        etag: str | None = None,
    ) -> ManifestResponse: ...


class HttpxManifestFetcher:
    """Production fetcher talking to the registry over HTTP(S)."""

    def __init__(self, settings: Settings):
        self._base_url = settings.registry_upstream.rstrip("/")
        self._timeout = settings.request_timeout

    def __call__(
        self,
        ref: ImageReference,
        reference: str,
        etag: str | None = None,
    ) -> ManifestResponse:
        import httpx  # lazy import: keeps unit tests dependency-free

        url = f"{self._base_url}/v2/{ref.repository_url_path}/manifests/{reference}"
        headers = {"Accept": ACCEPT_HEADER}
        if etag is not None:
            headers["If-None-Match"] = etag
        try:
            with httpx.Client(timeout=self._timeout) as client:
                response = client.get(url, headers=headers)
        except httpx.HTTPError as exc:
            raise RegistryError(f"访问仓库失败: {exc}") from exc

        if response.status_code == 304:
            if etag is None:
                # A 304 for a request without If-None-Match is a protocol
                # violation; treat it as a registry error rather than
                # silently reusing anything.
                raise RegistryError(
                    f"仓库在无条件请求下返回 304: {ref.repository}:{reference}"
                )
            return ManifestResponse.not_modified_result(etag)

        if response.status_code == 404:
            raise ManifestNotFound(f"清单不存在: {ref.repository}:{reference}")
        if response.status_code != 200:
            raise RegistryError(
                f"仓库返回 HTTP {response.status_code}: "
                f"{ref.repository}:{reference}"
            )

        digest = response.headers.get("Docker-Content-Digest", "")
        if not digest.startswith("sha256:"):
            raise RegistryError("仓库响应缺少 Docker-Content-Digest 摘要头")
        try:
            body = response.json()
        except ValueError as exc:
            raise RegistryError("仓库返回的清单不是合法 JSON") from exc
        if not isinstance(body, dict):
            raise RegistryError("仓库返回的清单结构非法")
        return ManifestResponse.full(
            manifest=body,
            digest=digest,
            etag=response.headers.get("ETag"),
        )


class RegistryClient:
    def __init__(
        self,
        settings: Settings,
        fetcher: ManifestFetcher | Callable[..., Any] | None = None,
        cache: IndexCache | None = None,
    ):
        self._fetch = fetcher or HttpxManifestFetcher(settings)
        self._cache = cache if cache is not None else IndexCache(settings.index_cache_size)

    def resolve_index_digest(
        self, ref: ImageReference, platforms: tuple[Platform, ...]
    ) -> str:
        """Resolve a tagged reference and verify all *platforms*.

        Returns the digest of the multi-platform index.  Raises
        :class:`RegistryError` with a human readable Chinese reason on any
        failure; the caller turns that into an admission denial.  Registry
        failures are never papered over with stale cache contents.
        """
        if not platforms:
            raise RegistryError("未指定需要核对的平台")

        tag = ref.tag or "latest"
        cache_key = CacheKey(ref.registry, ref.repository, tag)
        cached = self._cache.get(cache_key)
        conditional_etag = cached.etag if cached is not None else None

        # The network call happens outside the cache lock; concurrent
        # admissions for the same tag do not serialize on each other.
        response = self._fetch(ref, tag, conditional_etag)

        if response.not_modified:
            entry = self._cache.get_for_etag(cache_key, response.etag or "")
            if entry is None:
                # The copy matching the sent ETag is no longer available
                # (evicted or replaced); the 304 cannot be honored, so fall
                # back to an unconditional full fetch.
                logger.info(
                    "index cache: 304 for %s:%s but etag %s not reusable, "
                    "refetching full body",
                    ref.repository, tag, response.etag,
                )
                response = self._fetch(ref, tag, None)
            else:
                logger.info(
                    "index cache: 304 reused for %s:%s (%s)",
                    ref.repository, tag, entry.digest,
                )
                index, index_digest = entry.manifest, entry.digest
                return self._verify_platforms(ref, platforms, index, index_digest)

        if response.not_modified:
            # Defensive: an unconditional request must not answer 304.
            raise RegistryError("仓库在无条件请求下返回 304, 无法取得索引正文")

        index = response.manifest
        index_digest = response.digest or ""
        if not index_digest.startswith("sha256:") or index is None:
            raise RegistryError("仓库索引响应缺少正文或摘要")

        # Only strong validators may back future conditional requests.
        # A missing/weak ETag means the next admission fetches the full body
        # again, but the current response is still fully usable.
        if is_strong_etag(response.etag):
            self._cache.put(
                cache_key,
                CachedIndex(
                    etag=response.etag or "",
                    digest=index_digest,
                    manifest=index,
                ),
            )
        else:
            logger.info(
                "index cache: no strong ETag for %s:%s, body not cached",
                ref.repository, tag,
            )

        return self._verify_platforms(ref, platforms, index, index_digest)

    def _verify_platforms(
        self,
        ref: ImageReference,
        platforms: tuple[Platform, ...],
        index: dict[str, Any],
        index_digest: str,
    ) -> str:
        media_type = index.get("mediaType")
        manifests = index.get("manifests")
        if media_type not in INDEX_MEDIA_TYPES or not isinstance(manifests, list):
            raise NotAnIndex(
                "标签指向的清单不是 OCI 镜像索引(或 Docker manifest list)"
            )

        for platform in platforms:
            descriptor = next(
                (
                    entry
                    for entry in manifests
                    if isinstance(entry, dict) and platform.matches(entry)
                ),
                None,
            )
            if descriptor is None:
                raise PlatformMissing(
                    f"索引 {index_digest} 中缺少平台 {platform} 的子清单描述符"
                )

            child_digest = descriptor.get("digest", "")
            if not child_digest.startswith("sha256:"):
                raise RegistryError(f"平台 {platform} 的描述符缺少合法摘要")

            # Every required platform must be reachable through the *same*
            # index: fetch the child manifest by the digest recorded in it.
            # Child manifests are never cached, so this check runs on every
            # admission even when the index itself was validated by a 304.
            child_response = self._fetch(ref, child_digest, None)
            if child_response.not_modified:
                raise RegistryError("仓库在无条件请求下返回 304, 无法取得子清单")
            child = child_response.manifest
            returned_digest = child_response.digest or ""
            if returned_digest != child_digest:
                raise RegistryError(
                    f"平台 {platform} 子清单摘要不一致: "
                    f"索引记录 {child_digest}, 仓库返回 {returned_digest}"
                )
            child_type = child.get("mediaType") if isinstance(child, dict) else None
            if child_type not in MANIFEST_MEDIA_TYPES:
                # Nested indexes are not needed for the local test registry
                # and would complicate digest pinning semantics.
                raise RegistryError(
                    f"平台 {platform} 的子清单类型不受支持: {child_type!r}"
                )

        return index_digest
