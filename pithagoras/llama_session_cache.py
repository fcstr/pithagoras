"""KV-cache save/restore for llama.cpp — port of llama-session-cache.ts.

llama-server can snapshot a session's KV cache to disk (`/slots/0?action=save`)
and load it back (`action=restore`), skipping prefill for a prompt it has
already processed. Cortex uses one model slot, so save/restore has to be
serialized with the inference it belongs to: each (origin, model) lane runs
one `run` at a time, in arrival order.
"""

from __future__ import annotations

import hashlib
import json
import threading
import urllib.request
from typing import Callable


class Cancelled(Exception):
    """Raised by CancelToken.throw_if_cancelled, mirroring AbortSignal.throwIfAborted."""


class CancelToken:
    """Threading equivalent of the AbortSignal the TS proxy passes around."""

    def __init__(self) -> None:
        self._event = threading.Event()

    @property
    def cancelled(self) -> bool:
        return self._event.is_set()

    def cancel(self) -> None:
        self._event.set()

    def throw_if_cancelled(self) -> None:
        if self._event.is_set():
            raise Cancelled()


class LlamaSessionCache:
    """Serialize save/restore with inference because Cortex uses one model slot."""

    def __init__(self) -> None:
        self._mutex = threading.Lock()
        self._tails: dict[str, threading.Event] = {}
        self._resident: dict[str, str] = {}

    def run(
        self,
        origin: str,
        model: str,
        session: str,
        signal: CancelToken,
        work: Callable[[], bool],
    ) -> None:
        lane = f"{origin}/{model}"
        with self._mutex:
            previous = self._tails.get(lane)
            gate = threading.Event()
            self._tails[lane] = gate
        filename = hashlib.sha256(f"{model}\0{session}".encode()).hexdigest() + ".bin"

        def action(name: str) -> bool:
            request = urllib.request.Request(
                f"{origin}/slots/0?action={name}",
                data=json.dumps({"model": model, "filename": filename}).encode(),
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            try:
                with urllib.request.urlopen(request, timeout=30) as response:
                    result = json.loads(response.read())
            except Exception:
                return False
            return (result.get("n_saved" if name == "save" else "n_restored") or 0) > 0

        try:
            if previous is not None:
                previous.wait()
            signal.throw_if_cancelled()
            with self._mutex:
                resident = self._resident.get(lane)
            if resident != session:
                # Missing or incompatible caches fall back to normal prompt evaluation.
                action("restore")
            signal.throw_if_cancelled()
            completed = work()
            with self._mutex:
                self._resident.pop(lane, None)
            if completed and not signal.cancelled and action("save"):
                with self._mutex:
                    self._resident[lane] = session
        finally:
            gate.set()
            with self._mutex:
                if self._tails.get(lane) is gate:
                    del self._tails[lane]
