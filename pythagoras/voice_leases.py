"""Voice model leases — port of extensions/voice-leases.ts.

Each tab owns a short lease; abandoned tabs expire without pinning GPU memory.
"""

from __future__ import annotations

import threading
import time
from typing import Callable

LEASE_MS = 75_000


class VoiceLeases:
    def __init__(
        self,
        load: Callable[[], None],
        unload: Callable[[], None],
        now: Callable[[], float] = lambda: time.time() * 1000,
    ) -> None:
        self._leases: dict[str, float] = {}
        self._load = load
        self._unload = unload
        self._now = now
        self._loaded = False
        # Every operation runs inside the serial lane: load and unload must
        # never interleave with each other or with a sweep.
        self._serial = threading.Lock()

    def acquire(self, key: str) -> None:
        self._leases[key] = self._now() + LEASE_MS
        with self._serial:
            try:
                self._load()
                self._loaded = True
            except Exception:
                del self._leases[key]
                raise

    def release(self, key: str, lazy: bool = True) -> None:
        self._leases.pop(key, None)
        self.sweep(lazy)

    def sweep(self, lazy: bool) -> None:
        with self._serial:
            for key in [k for k, expires in self._leases.items() if expires <= self._now()]:
                del self._leases[key]
            if not lazy:
                self._load()
                self._loaded = True
                return
            if not self._leases and self._loaded:
                self._unload()
                self._loaded = False
