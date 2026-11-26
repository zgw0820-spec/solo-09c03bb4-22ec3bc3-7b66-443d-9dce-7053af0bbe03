"""Shared in-memory OCI registry fake for the offline test suite.

The fake speaks the same conditional-request contract as
:class:`~app.admission.registry.HttpxManifestFetcher`:

* every stored manifest normally carries a *strong* ETag derived from its
  current content digest, so re-pointing a tag naturally changes its ETag;
* a request whose ``If-None-Match`` equals the current strong ETag is
  answered with a body-less 304;
* ``weak_etags`` / ``no_etags`` simulate registries that only offer weak
  validators (or none at all), in which case caching must be skipped;
* ``failures`` makes chosen references raise a registry error, so tests can
  prove that stale cache entries never mask an outage.

Tag entries and digest entries are stored separately so tag re-pointing
does not rewrite digest history.  ``missing_digests`` simulates child
manifests that the index promises but the registry can no longer serve.
"""

from __future__ import annotations

import hashlib
import json
import sys
import os
from dataclasses import dataclass, field
from typing import Any

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app.admission.images import ImageReference  # noqa: E402
from app.admission.registry import ManifestNotFound, ManifestResponse  # noqa: E402

OCI_INDEX = "application/vnd.oci.image.index.v1+json"
OCI_MANIFEST = "application/vnd.oci.image.manifest.v1+json"


def digest_of(data: bytes) -> str:
    return "sha256:" + hashlib.sha256(data).hexdigest()


def canonical(payload: dict[str, Any]) -> bytes:
    return json.dumps(payload, separators=(",", ":"), sort_keys=True).encode()


@dataclass
class FakeRegistry:
    """Maps (repository, reference) -> manifest dict."""

    tags: dict[tuple[str, str], dict[str, Any]] = field(default_factory=dict)
    missing_digests: set[tuple[str, str]] = field(default_factory=set)
    # References that fail with a transport error regardless of caching.
    failures: set[tuple[str, str]] = field(default_factory=set)
    # References whose ETag must be served weak (W/"...") -> not cached.
    weak_etags: set[tuple[str, str]] = field(default_factory=set)
    # References that must not carry any ETag header -> not cached.
    no_etags: set[tuple[str, str]] = field(default_factory=set)
    # (repository, reference, if_none_match) for every request received.
    call_log: list[tuple[str, str, str | None]] = field(default_factory=list)

    def add_multi_arch(
        self,
        repository: str,
        tag: str,
        architectures: list[str],
        *,
        omit_child: str | None = None,
        variant: str = "",
    ) -> str:
        descriptors = []
        for arch in architectures:
            # Distinct per-arch config content so the child manifests (and
            # therefore their digests) never collide between architectures.
            config_blob = canonical(
                {
                    "architecture": arch,
                    "os": "linux",
                    "config": {"variant": variant},
                }
            )
            child = {
                "schemaVersion": 2,
                "mediaType": OCI_MANIFEST,
                "config": {
                    "mediaType": "application/vnd.oci.image.config.v1+json",
                    "digest": digest_of(config_blob),
                    "size": len(config_blob),
                },
                "layers": [],
            }
            child_digest = digest_of(canonical(child))
            if omit_child != arch:
                self.tags[(repository, child_digest)] = child
            else:
                self.missing_digests.add((repository, child_digest))
            descriptors.append(
                {
                    "mediaType": OCI_MANIFEST,
                    "digest": child_digest,
                    "size": len(canonical(child)),
                    "platform": {"os": "linux", "architecture": arch},
                }
            )
        index = {
            "schemaVersion": 2,
            "mediaType": OCI_INDEX,
            "manifests": descriptors,
        }
        index_digest = digest_of(canonical(index))
        self.tags[(repository, index_digest)] = index
        self.tags[(repository, tag)] = index
        return index_digest

    def retag(self, repository: str, old_tag: str, new_tag: str) -> None:
        self.tags[(repository, old_tag)] = self.tags[(repository, new_tag)]

    def _etag_for(self, key: tuple[str, str], digest: str) -> str | None:
        if key in self.no_etags:
            return None
        if key in self.weak_etags:
            return 'W/"' + digest + '"'
        # Strong validator: quoted, no W/ prefix.
        return '"' + digest + '"'

    def fetcher(
        self,
        ref: ImageReference,
        reference: str,
        etag: str | None = None,
    ) -> ManifestResponse:
        key = (ref.repository, reference)
        self.call_log.append((ref.repository, reference, etag))

        if key in self.failures:
            from app.admission.registry import RegistryError

            raise RegistryError(f"访问仓库失败: simulated outage for {reference}")
        if key in self.missing_digests or key not in self.tags:
            raise ManifestNotFound(f"清单不存在: {ref.repository}:{reference}")

        manifest = self.tags[key]
        digest = digest_of(canonical(manifest))
        current_etag = self._etag_for(key, digest)

        if etag is not None and current_etag is not None and etag == current_etag:
            # Unchanged: answer without a body. Only strong ETags reach this
            # branch because weak ETags are never sent by the client.
            return ManifestResponse.not_modified_result(etag)

        return ManifestResponse.full(
            manifest=manifest, digest=digest, etag=current_etag
        )
