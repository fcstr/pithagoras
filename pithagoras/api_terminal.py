"""A shell, in the portal — port of api/terminal.ts.

Over a real pty rather than plain pipes, because a shell without one lies
about being interactive: no prompt, no colours, no job control. `script` from
util-linux allocates one and is already in the image, which beats a native
dependency for a feature this small.

Output goes out over SSE and input comes back as POSTs — the same shape as
the session event stream, and no websocket library to add.

This is shell access to the container for anyone holding the portal
password. That is already true of every session — the agent has bash — so it
grants nothing new, but it is worth being clear that it is not a lesser
thing than the chat box beside it.
"""

from __future__ import annotations

import json
import os
import signal
import subprocess
import threading
import uuid
from typing import Callable, Optional

from .db import get_session
from .httpd import App, error_response

MAX_SCROLLBACK = 200_000


class _Term:
    def __init__(self, term_id: str, proc: subprocess.Popen) -> None:
        self.id = term_id
        self.proc = proc
        # Replayed to a client that connects late, so a reload keeps the screen.
        self.buffer = ""
        self.listeners: set[Callable[[str], None]] = set()
        self.exited = False
        self.lock = threading.Lock()


_terms: dict[str, _Term] = {}
_terms_lock = threading.Lock()


def _create(cwd: str) -> _Term:
    term_id = uuid.uuid4().hex[:8]
    # -q quiet, -f flush on every write so output is not held back, -e return
    # the command's exit status, and /dev/null because we want the pty, not a
    # log.
    proc = subprocess.Popen(
        ["script", "-qfec", os.environ.get("SHELL", "bash -il"), "/dev/null"],
        cwd=cwd,
        env={**os.environ, "TERM": "xterm-256color"},
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        bufsize=0,
    )
    term = _Term(term_id, proc)

    def push(chunk: bytes) -> None:
        text = chunk.decode("utf8", "replace")
        with term.lock:
            term.buffer = (term.buffer + text)[-MAX_SCROLLBACK:]
            listeners = list(term.listeners)
        for listener in listeners:
            listener(text)

    def pump() -> None:
        assert proc.stdout is not None
        stream = proc.stdout
        # bufsize=0 pipes are raw FileIO with no read1.
        read_chunk = stream.read1 if hasattr(stream, "read1") else stream.read
        while True:
            chunk = read_chunk(65536)
            if not chunk:
                break
            push(chunk)

    def watch() -> None:
        proc.wait()
        term.exited = True
        with term.lock:
            listeners = list(term.listeners)
        for listener in listeners:
            listener("\r\n[session ended]\r\n")

    threading.Thread(target=pump, daemon=True).start()
    threading.Thread(target=watch, daemon=True).start()
    with _terms_lock:
        _terms[term_id] = term
    return term


def _get(term_id: str) -> Optional[_Term]:
    with _terms_lock:
        return _terms.get(term_id)


def terminal_routes(app: App) -> None:
    @app.post("/api/terminal")
    def terminal_open(req):
        body = req.json or {}
        session_id = body.get("sessionId")
        session_id = session_id if isinstance(session_id, str) else ""
        workspace = (get_session(session_id) or {}).get("workspace") if session_id else None
        cwd = workspace or os.environ.get("HOME") or "/"
        term = _create(cwd)
        return {"id": term.id, "cwd": cwd}

    @app.get("/api/terminal/:id/stream")
    def terminal_stream(req):
        term = _get(req.params["id"])
        if term is None:
            return error_response(404, "Not found")

        req.handler.send_response(200)
        for key, value in {
            "Content-Type": "text/event-stream",
            "Cache-Control": "no-cache, no-transform",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        }.items():
            req.handler.send_header(key, value)
        req.handler.end_headers()

        def send(chunk: str) -> None:
            req.write(f"data: {json.dumps(chunk)}\n\n".encode())

        # What is already on screen, so reconnecting does not show an empty
        # shell.
        with term.lock:
            backlog = term.buffer
            term.listeners.add(send)
        try:
            if backlog:
                send(backlog)
            while not req.client_gone:
                # The SSE keepalive, and the way a dead client is noticed.
                if not req.write(b": keepalive\n\n"):
                    break
                import time

                time.sleep(15)
        finally:
            with term.lock:
                term.listeners.discard(send)
        return None

    @app.post("/api/terminal/:id/input")
    def terminal_input(req):
        term = _get(req.params["id"])
        if term is None or term.exited:
            return error_response(404, "No such terminal")
        data = (req.json or {}).get("data")
        if isinstance(data, str) and term.proc.stdin is not None:
            try:
                term.proc.stdin.write(data.encode())
                term.proc.stdin.flush()
            except (BrokenPipeError, OSError):
                pass
        return {"ok": True}

    @app.post("/api/terminal/:id/resize")
    def terminal_resize(req):
        """Tell the pty its new size.

        Written as a command rather than an ioctl: there is no pty handle here
        to resize, but there is a real tty on the other end, and stty is how
        you tell one how big it is.
        """
        term = _get(req.params["id"])
        body = req.json or {}
        try:
            rows = int(body.get("rows")) or 24
            cols = int(body.get("cols")) or 80
        except (TypeError, ValueError):
            rows, cols = 24, 80
        if term is None or term.exited:
            return error_response(404, "No such terminal")
        if term.proc.stdin is not None:
            try:
                term.proc.stdin.write(f"stty rows {rows} cols {cols} 2>/dev/null\n".encode())
                term.proc.stdin.flush()
            except (BrokenPipeError, OSError):
                pass
        return {"ok": True}

    @app.delete("/api/terminal/:id")
    def terminal_close(req):
        with _terms_lock:
            term = _terms.pop(req.params["id"], None)
        if term is not None:
            try:
                term.proc.send_signal(signal.SIGHUP)
            except OSError:
                pass
        return {"ok": True}
