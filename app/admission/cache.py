"""Process-wide LRU cache for tagged OCI image indexes.

Only the *index* manifest fetched through a mutable tag is cached, together
with the registry's strong ETag and the index digest.  Per-platform child
manifests are deliberately never cached here: every admission re-fetches
them by digest, so a child that was deleted or altered keeps failing.

The lock guards in-memory bookkeeping only.  All HTTP I/O happens outside
the lock (see :class:`~app.admission.registry.RegistryClient`), so
concurrent admissions resolving the same tag never serialize on network
requests because of this cache.
"""

from __future__ import annotations

import threading
from collections import OrderedDict
from dataclasses import dataclass
from typing import NamedTuple


class CacheKey(NamedTuple):
    registry: str
    repository: str
    tag: str


@dataclass(frozen=True)
class CachedIndex:
    """A cached index manifest plus the validator it was stored with."""

    etag: str
    """Strong ETag used for the next conditional request."""

    digest: str
    """Docker-Content-Digest observed when the full body was fetched."""

    manifest: dict[str, object]
    """Parsed index body; only ever read, never mutated."""


class IndexCache:
    """Bounded LRU cache; ``max_size=0`` disables caching entirely."""

    def __init__(self, max_size: int):
        if max_size < 0:
            raise ValueError("index_cache_size 不能为负数")
        self._max_size = max_size
        self._entries: OrderedDict[CacheKey, CachedIndex] = OrderedDict()
        self._lock = threading.Lock()

    @property
    def max_size(self) -> int:
        return self._max_size

    def get(self, key: CacheKey) -> CachedIndex | None:
        if self._max_size == 0:
            return None
        with self._lock:
            entry = self._entries.get(key)
            if entry is not None:
                # Mark recency for LRU eviction.
                self._entries.move_to_end(key)
            return entry

    def get_for_etag(self, key: CacheKey, etag: str) -> CachedIndex | None:
        """Return the cached entry only if it still carries *etag*.

        Used after a 304: the response may only be honored by reusing the
        exact index body associated with the ETag that was sent.  If that
        copy was evicted or replaced, the caller must refetch the full body.
        """
        with self._lock:
            entry = self._entries.get(key)
            if entry is not None and entry.etag == etag:
                self._entries.move_to_end(key)
                return entry
            return None

    def put(self, key: CacheKey, entry: CachedIndex) -> None:
        if self._max_size == 0:
            return
        with self._lock:
            self._entries[key] = entry
            self._entries.move_to_end(key)
            while len(self._entries) > self._max_size:
                self._entries.popitem(last=False)

    def __len__(self) -> int:
        with self._lock:
            return len(self._entries)
