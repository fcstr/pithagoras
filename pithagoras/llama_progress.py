"""llama.cpp prefill progress proxy — port of llama-progress.ts.

What llama.cpp is doing before the first token arrives.

A long prompt on a local server spends most of a turn in prefill, and until
the first token there is nothing to show for it — the portal said "working"
for two minutes and left you guessing whether it had hung. llama-server knows
exactly where it is: ask for `return_progress` and the stream carries a
`prompt_progress` object every batch, which is what its own web UI draws.

pi has no hook for that, so the portal sits in the middle: each session's
model is pointed at a loopback proxy that adds the flag on the way out and
reads the progress on the way back. The chunks are forwarded untouched — they
are ordinary empty deltas with one extra field, and pi ignores what it does
not recognise.
"""

from __future__ import annotations

import http.client
import json
import os
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Callable, Optional
from urllib.parse import urlsplit

from .llama_session_cache import CancelToken, LlamaSessionCache

PREFIX = "/s/"

# Upstream origin per session, captured when the model is rewritten.
_upstreams: dict[str, str] = {}
_upstreams_lock = threading.Lock()

_server: Optional[ThreadingHTTPServer] = None
_port = 0
_notify: Callable[[str, dict], None] = lambda session_id, prefill: None

_disk_cache = LlamaSessionCache()

# Framing headers are stripped from the upstream response: the handler speaks
# HTTP/1.0 and delimits the body by closing the connection instead.
_SKIPPED_RESPONSE_HEADERS = {"connection", "keep-alive", "transfer-encoding", "content-length"}


def _read_progress(text: str, session_id: str) -> None:
    # SSE frames, one JSON object per `data:` line. Anything unparseable is not
    # ours to worry about — this is an observer, not the client.
    for line in text.split("\n"):
        if not line.startswith("data:"):
            continue
        body = line[5:].strip()
        if not body or body == "[DONE]" or "prompt_progress" not in body:
            continue
        try:
            chunk = json.loads(body)
            progress = chunk.get("prompt_progress")
            if not isinstance(progress, dict) or not isinstance(
                progress.get("total"), (int, float)
            ):
                continue
            _notify(
                session_id,
                {
                    "total": progress["total"],
                    "cache": progress.get("cache") or 0,
                    "processed": progress.get("processed") or 0,
                    "timeMs": progress.get("time_ms") or 0,
                },
            )
        except Exception:
            # A frame split across two packets. The next one carries the same
            # running total, so nothing is lost by skipping it.
            pass


def _with_progress(body: bytes) -> bytes:
    """Add `return_progress` to a streaming completion, leaving anything else alone."""
    try:
        parsed = json.loads(body.decode("utf8"))
        if not isinstance(parsed, dict) or parsed.get("stream") is not True:
            return body
        parsed["return_progress"] = True
        return json.dumps(parsed).encode()
    except Exception:
        return body


def _handle(handler: BaseHTTPRequestHandler) -> None:
    url = handler.path
    if not url.startswith(PREFIX):
        handler.send_response(404)
        handler.end_headers()
        return
    rest = url[len(PREFIX):]
    slash = rest.find("/")
    session_id = rest if slash == -1 else rest[:slash]
    path = "/" if slash == -1 else rest[slash:]
    with _upstreams_lock:
        upstream = _upstreams.get(session_id)
    if upstream is None:
        handler.send_response(502)
        handler.end_headers()
        handler.wfile.write(b"unknown session")
        return

    target = urlsplit(upstream)
    target_path = urlsplit(path)
    length = int(handler.headers.get("Content-Length") or 0)
    raw = handler.rfile.read(length) if length else b""
    body = _with_progress(raw) if handler.command == "POST" and raw else raw

    headers = {
        key: value
        for key, value in handler.headers.items()
        if key.lower() not in ("host", "content-length", "connection")
    }
    headers["Host"] = target.netloc
    if body:
        headers["Content-Length"] = str(len(body))

    token = CancelToken()

    def forward() -> bool:
        connection_class = (
            http.client.HTTPSConnection if target.scheme == "https" else http.client.HTTPConnection
        )
        connection = connection_class(target.hostname, target.port)
        try:
            connection.request(
                handler.command,
                target_path.path + (("?" + target_path.query) if target_path.query else ""),
                body=body if body else None,
                headers=headers,
            )
            upstream_response = connection.getresponse()
            handler.send_response(upstream_response.status)
            for key, value in upstream_response.getheaders():
                if key.lower() not in _SKIPPED_RESPONSE_HEADERS:
                    handler.send_header(key, value)
            handler.end_headers()
            streaming = "event-stream" in (upstream_response.getheader("content-type") or "")
            progress_buffer = ""
            while True:
                try:
                    chunk = upstream_response.read1(65536)
                except AttributeError:
                    chunk = upstream_response.read(65536)
                if not chunk:
                    break
                if streaming:
                    progress_buffer += chunk.decode("utf8", "replace")
                    end = progress_buffer.rfind("\n")
                    if end >= 0:
                        _read_progress(progress_buffer[:end], session_id)
                        progress_buffer = progress_buffer[end + 1:]
                handler.wfile.write(chunk)
                handler.wfile.flush()
            return upstream_response.status == 200
        finally:
            connection.close()

    model = ""
    try:
        model = json.loads(body.decode()).get("model") or ""
    except Exception:
        pass  # Non-completion route.
    enabled = (
        bool(model)
        and model in (os.environ.get("LLAMA_DISK_CACHE_MODELS") or "").split(",")
        and target_path.path.endswith("/chat/completions")
    )
    try:
        if enabled:
            _disk_cache.run(upstream, model, session_id, token, forward)
        else:
            forward()
    except (BrokenPipeError, ConnectionResetError):
        # The pi process went away mid-stream; nothing to answer to.
        token.cancel()
    except Exception as error:
        handler.send_response(502)
        handler.end_headers()
        try:
            handler.wfile.write(str(error).encode())
        except (BrokenPipeError, ConnectionResetError):
            pass


class _Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.0"  # close-delimited responses, no chunked framing

    def _proxy(self) -> None:
        try:
            _handle(self)
        except (BrokenPipeError, ConnectionResetError):
            pass

    do_GET = _proxy
    do_POST = _proxy
    do_PUT = _proxy
    do_DELETE = _proxy
    do_PATCH = _proxy
    do_OPTIONS = _proxy

    def log_message(self, format: str, *args) -> None:  # noqa: A002 - stdlib signature
        pass


def start_llama_proxy(on_progress: Callable[[str, dict], None]) -> None:
    """Loopback only: this exists for the pi process in front of it, nobody else."""
    global _server, _port, _notify
    if _server is not None:
        return
    _notify = on_progress
    server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    server.daemon_threads = True
    _server = server
    _port = server.server_address[1]
    threading.Thread(target=server.serve_forever, daemon=True).start()


def proxy_base_url(session_id: str, model_base_url: str) -> Optional[str]:
    """Point one session's model at the proxy.

    Returns the rewritten base URL, or None when there is nothing to do —
    no proxy yet, or a URL that is not a plain http(s) endpoint.
    """
    if not _port:
        return None
    try:
        parsed = urlsplit(model_base_url)
    except Exception:
        return None
    if parsed.scheme not in ("http", "https"):
        return None
    origin = f"{parsed.scheme}://{parsed.netloc}"
    with _upstreams_lock:
        _upstreams[session_id] = origin
    return f"http://127.0.0.1:{_port}{PREFIX}{session_id}{parsed.path.rstrip('/')}"


def forget_session(session_id: str) -> None:
    with _upstreams_lock:
        _upstreams.pop(session_id, None)
