"""Runtime configuration for the mutating admission webhook.

Only images whose registry host is in ``ALLOWED_REGISTRIES`` are ever
resolved or patched.  The registry that the webhook queries can be a
different host than the one used inside the cluster (for example the
in-container Docker Compose name ``registry:5000`` while the workloads
keep using ``localhost:5000``).
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field


def _split_hosts(raw: str) -> tuple[str, ...]:
    return tuple(item.strip() for item in raw.split(",") if item.strip())


def _env_int(name: str, default: int) -> int:
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        return default
    try:
        value = int(raw.strip())
    except ValueError as exc:
        raise ValueError(f"环境变量 {name} 必须是非负整数, 收到 {raw!r}") from exc
    if value < 0:
        raise ValueError(f"环境变量 {name} 必须是非负整数, 收到 {raw!r}")
    return value


@dataclass(frozen=True)
class Settings:
    # Host:port values that are considered "local repositories". Any image
    # whose reference points at another host is denied.
    allowed_registries: tuple[str, ...] = field(
        default_factory=lambda: _split_hosts(
            os.getenv("ALLOWED_REGISTRIES", "localhost:5000,registry:5000")
        )
    )
    # Host used when talking to the registry from inside the webhook pod.
    registry_upstream: str = os.getenv("REGISTRY_UPSTREAM", "http://registry:5000")
    # Platforms checked when the pod template does not pin an architecture.
    default_platforms: tuple[str, ...] = ("linux/amd64", "linux/arm64")
    request_timeout: float = float(os.getenv("REGISTRY_TIMEOUT", "5"))
    # Maximum number of tagged index manifests kept in the in-process cache.
    # 0 disables the cache and restores full-body fetches on every admission.
    index_cache_size: int = field(
        default_factory=lambda: _env_int("INDEX_CACHE_SIZE", 128)
    )


settings = Settings()
