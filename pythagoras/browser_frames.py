"""Keeps the agent's browser rendering when nobody has the panel open — port
of extensions/browser-frames.ts.

Somebody has to be watching, or the browser stops rendering.

The image composites with labwc and streams with selkies, and selkies stops
the capture loop when the last viewer disconnects. With nothing consuming
frames the compositor stops presenting, so Chrome gets no BeginFrames — and
every Playwright action that waits for an element to be "visible, enabled and
stable" waits for a frame that never comes. Clicking, typing, filling a form
and screenshotting all timed out; navigating and reading the page carried on
working, because those need no frames. The agent's browser worked only while
a human happened to have the panel open.

So the portal watches it when nobody else is. The stream is damage-based, so
a still page costs almost nothing to encode.
"""

from __future__ import annotations

import base64
import os
import socket
import struct
import threading
import time
from typing import Callable, Optional

from .browser_service import status

# selkies' own websocket, reachable directly because the container shares the
# host's network.
STREAM_PORT = os.environ.get("BROWSER_STREAM_PORT", "8082")

# Low, because these frames are thrown away. Playwright needs two consecutive
# frames with the same bounding box, not a smooth picture.
FRAMERATE = 10

POLL_SECONDS = 15
# After being displaced, long enough not to fight over the display.
BACKOFF_SECONDS = 60

_viewers = 0
_backoff_until = 0.0
_socket: Optional["_WsClient"] = None
_timer: Optional[threading.Thread] = None
_state_lock = threading.Lock()
_stop = threading.Event()


class _WsClient:
    """Just enough RFC 6455 to hold the selkies stream open.

    Client frames are masked, as the standard requires; server frames are
    read and discarded, except text frames (the KILL notice rides one) and
    pings, which are answered.
    """

    def __init__(self, host: str, port: int, path: str, on_text: Callable[[str], None],
                 on_close: Callable[[], None]) -> None:
        self._on_text = on_text
        self._on_close = on_close
        self._closed = threading.Event()
        self.sock = socket.create_connection((host, port), timeout=5)
        key = base64.b64encode(os.urandom(16)).decode()
        request = (
            f"GET {path} HTTP/1.1\r\nHost: {host}:{port}\r\n"
            "Upgrade: websocket\r\nConnection: Upgrade\r\n"
            f"Sec-WebSocket-Key: {key}\r\nSec-WebSocket-Version: 13\r\n\r\n"
        )
        self.sock.sendall(request.encode())
        response = b""
        while b"\r\n\r\n" not in response:
            chunk = self.sock.recv(4096)
            if not chunk:
                raise ConnectionError("websocket handshake failed")
            response += chunk
        if not response.startswith(b"HTTP/1.1 101"):
            raise ConnectionError(f"websocket refused: {response.splitlines()[0]!r}")
        self.sock.settimeout(None)

    def send_text(self, text: str) -> None:
        payload = text.encode()
        mask = os.urandom(4)
        header = bytearray([0x81])
        length = len(payload)
        if length < 126:
            header.append(0x80 | length)
        elif length < 65536:
            header.append(0x80 | 126)
            header += struct.pack(">H", length)
        else:
            header.append(0x80 | 127)
            header += struct.pack(">Q", length)
        header += mask
        masked = bytes(byte ^ mask[i % 4] for i, byte in enumerate(payload))
        self.sock.sendall(bytes(header) + masked)

    def _read_exact(self, count: int) -> bytes:
        data = b""
        while len(data) < count:
            chunk = self.sock.recv(count - len(data))
            if not chunk:
                raise ConnectionError("websocket closed")
            data += chunk
        return data

    def reader(self) -> None:
        try:
            while not self._closed.is_set():
                first, second = self._read_exact(2)
                opcode = first & 0x0F
                length = second & 0x7F
                if length == 126:
                    (length,) = struct.unpack(">H", self._read_exact(2))
                elif length == 127:
                    (length,) = struct.unpack(">Q", self._read_exact(8))
                if second & 0x80:
                    self._read_exact(4)  # a masked server frame; mask unused here
                payload = self._read_exact(length) if length else b""
                if opcode == 0x1:
                    self._on_text(payload.decode("utf8", "replace"))
                elif opcode == 0x8:
                    break
                elif opcode == 0x9:
                    self._send_pong(payload)
        except (ConnectionError, OSError):
            pass
        finally:
            self._closed.set()
            self._on_close()

    def _send_pong(self, payload: bytes) -> None:
        try:
            mask = os.urandom(4)
            header = bytes([0x8A, 0x80 | len(payload)]) + mask
            masked = bytes(b ^ mask[i % 4] for i, b in enumerate(payload))
            self.sock.sendall(header + masked)
        except OSError:
            pass

    def close(self) -> None:
        self._closed.set()
        try:
            self.sock.close()
        except OSError:
            pass


def viewer_connected() -> None:
    """A real viewer arrived.

    Only one client may own the primary display — a second one takes it and
    the first is killed. So the portal's own stream stands down for as long
    as somebody is actually looking, and picks up again when they leave.
    """
    global _viewers
    with _state_lock:
        _viewers += 1
    _disconnect()


def viewer_disconnected() -> None:
    global _viewers
    with _state_lock:
        _viewers = max(0, _viewers - 1)


def _disconnect() -> None:
    global _socket
    with _state_lock:
        open_socket = _socket
        _socket = None
    if open_socket is not None:
        open_socket.close()


def _connect() -> None:
    global _socket

    def on_text(message: str) -> None:
        global _backoff_until
        # KILL means a real viewer took the display. Stay away for a while
        # rather than reconnecting into a fight over it.
        if message.startswith("KILL"):
            with _state_lock:
                _backoff_until = time.time() + BACKOFF_SECONDS
            _disconnect()

    def on_close() -> None:
        global _socket
        with _state_lock:
            _socket = None

    client = _WsClient("127.0.0.1", int(STREAM_PORT), "/websocket", on_text, on_close)
    with _state_lock:
        _socket = client
    # Claiming the primary display is what makes selkies capture at all; a
    # client that never says which display it is watching is treated as a
    # bystander and the capture loop stays stopped. No resolution is sent
    # with it, so the desktop a person set up is left as it is.
    client.send_text(f'SETTINGS,{{"displayId":"primary","framerate":{FRAMERATE}}}')
    threading.Thread(target=client.reader, daemon=True).start()

    def start_video() -> None:
        time.sleep(0.5)
        with _state_lock:
            current = _socket
        if current is client and not client._closed.is_set():
            try:
                client.send_text("START_VIDEO")
            except OSError:
                pass

    threading.Thread(target=start_video, daemon=True).start()


def _tick() -> None:
    with _state_lock:
        if _socket is not None or _viewers > 0 or time.time() < _backoff_until:
            return
    # Only the container runtime needs this. A local Chrome is presented by a
    # real desktop, which never stops drawing.
    state = status()
    if state["mode"] == "local" or state["container"] != "running":
        return
    try:
        _connect()
    except (ConnectionError, OSError):
        # The container may be on its way up. The next tick tries again.
        pass


def watch_browser_frames() -> None:
    """Started once, with the portal. Does nothing until the browser is installed."""
    global _timer
    if _timer is not None:
        return
    _stop.clear()

    def loop() -> None:
        while not _stop.wait(POLL_SECONDS):
            try:
                _tick()
            except Exception:
                pass

    _timer = threading.Thread(target=loop, daemon=True)
    _timer.start()
    try:
        _tick()
    except Exception:
        pass


def stop_watching_browser_frames() -> None:
    global _timer
    _stop.set()
    if _timer is not None:
        _timer.join(timeout=2)
        _timer = None
    _disconnect()
