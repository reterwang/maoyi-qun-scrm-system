"""One-slot, process-local cache for pre-encoded sidebar JSON responses."""

from __future__ import annotations

from dataclasses import dataclass
import gzip
import hashlib
import json
import math
import threading
import time
from typing import Any, Callable, Hashable


@dataclass(frozen=True, slots=True)
class SidebarResponse:
    """Immutable wire representations; the weak ETag covers the original JSON."""

    body: bytes
    gzip_body: bytes
    etag: str


@dataclass(frozen=True, slots=True)
class _Entry:
    key: Hashable
    response: SidebarResponse
    built_at: float
    expires_at: float


class SidebarResponseCache:
    """Keep only the last successful response and serialize concurrent builds.

    Keys must be immutable and include every input/version that affects the
    response, including account/authorization scope. Builders return JSON-ready
    values and must not recursively call the same cache.

    ``max_age_seconds`` defaults to 30 seconds, measured from build start using
    a monotonic clock. Pass None to rely on the version key and/or ``expires_at``
    (an absolute time.monotonic() deadline) instead of periodic rebuilding.
    When both limits are supplied, the earlier one wins. A lookup can shorten,
    but never extend, a stored entry's lifetime; hits do not slide its expiry.

    Errors propagate and leave the previous entry intact, with its original
    key and expiry. Expired entries are never returned as a fallback. The caller
    handles Content-Encoding, Vary: Accept-Encoding, and conditional requests.
    """

    def __init__(self, *, clock: Callable[[], float] = time.monotonic) -> None:
        self._clock = clock
        self._condition = threading.Condition()
        self._entry: _Entry | None = None
        self._building_thread: int | None = None

    def get_or_build(
        self,
        key: Hashable,
        builder: Callable[[], Any],
        max_age_seconds: float | None = 30.0,
        *,
        expires_at: float | None = None,
    ) -> SidebarResponse:
        """Return the cached object, or atomically publish one successful build."""
        max_age = math.inf if max_age_seconds is None else float(max_age_seconds)
        deadline = math.inf if expires_at is None else float(expires_at)
        if max_age_seconds is not None and (not math.isfinite(max_age) or max_age < 0):
            raise ValueError("max_age_seconds must be finite and nonnegative, or None")
        if expires_at is not None and not math.isfinite(deadline):
            raise ValueError("expires_at must be a finite monotonic deadline, or None")

        with self._condition:
            while True:
                now = self._clock()
                entry = self._entry
                if (
                    entry is not None
                    and entry.key == key
                    and now < min(entry.expires_at, entry.built_at + max_age, deadline)
                ):
                    return entry.response
                if self._building_thread is None:
                    self._building_thread = threading.get_ident()
                    built_at = now
                    break
                if self._building_thread == threading.get_ident():
                    raise RuntimeError("a sidebar builder cannot recursively use its cache")
                self._condition.wait()

        try:
            body = json.dumps(
                builder(), ensure_ascii=False, separators=(",", ":"), allow_nan=False
            ).encode("utf-8")
            response = SidebarResponse(
                body=body,
                gzip_body=gzip.compress(body, compresslevel=5, mtime=0),
                etag=f'W/"{hashlib.sha256(body).hexdigest()}"',
            )
            replacement = _Entry(
                key, response, built_at, min(built_at + max_age, deadline)
            )
        except BaseException:
            with self._condition:
                self._building_thread = None
                self._condition.notify_all()
            raise

        with self._condition:
            self._entry = replacement
            self._building_thread = None
            self._condition.notify_all()
            return response
