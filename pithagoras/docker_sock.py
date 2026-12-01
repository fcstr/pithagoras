"""Just enough of the Docker API to run one container — port of extensions/docker.ts.

Over the socket rather than the CLI: the portal image has no docker binary,
and shelling out would mean shipping one. No client library either — this is
five endpoints, and a dependency for five endpoints is a dependency to
upgrade forever.
"""

from __future__ import annotations

import http.client
import json
import os
import urllib.parse
from typing import Any, Callable, Optional

SOCKET = os.environ.get("DOCKER_SOCKET", "/var/run/docker.sock")


def docker_available() -> bool:
    """Is the socket there?"""
    return os.path.exists(SOCKET)


class _UnixConnection(http.client.HTTPConnection):
    def __init__(self, socket_path: str, timeout: Optional[float] = None):
        super().__init__("localhost", timeout=timeout)
        self._socket_path = socket_path

    def connect(self) -> None:
        import socket

        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        if self.timeout is not None:
            self.sock.settimeout(self.timeout)
        self.sock.connect(self._socket_path)


def request(method: str, path: str, body: Any = None, timeout: Optional[float] = None) -> tuple[int, Any]:
    payload = None if body is None else json.dumps(body).encode()
    headers = (
        {"Content-Type": "application/json", "Content-Length": str(len(payload))}
        if payload is not None
        else {}
    )
    connection = _UnixConnection(SOCKET, timeout=timeout)
    try:
        connection.request(method, path, body=payload, headers=headers)
        response = connection.getresponse()
        raw = response.read()
    finally:
        connection.close()
    parsed: Any = raw
    try:
        parsed = json.loads(raw) if raw else None
    except (ValueError, UnicodeDecodeError):
        # Some endpoints answer with newline-delimited JSON or nothing.
        pass
    return response.status, parsed


def pull_image(image: str, on_progress: Callable[[str], None]) -> None:
    """A pull, reported as it goes.

    The image is measured in gigabytes, so a request that simply blocks until
    it finishes looks identical to one that has hung. on_progress is called
    with whatever the daemon last said.
    """
    name, _, tag = image.partition(":")
    query = urllib.parse.urlencode({"fromImage": name, "tag": tag or "latest"})
    connection = _UnixConnection(SOCKET)
    try:
        connection.request("POST", f"/images/create?{query}")
        response = connection.getresponse()
        if response.status >= 400:
            response.read()
            raise Exception(f"Pull failed with {response.status}")
        buffer = b""
        while True:
            chunk = response.read1(65536)
            if not chunk:
                break
            buffer += chunk
            lines = buffer.split(b"\n")
            buffer = lines.pop()
            for raw in lines:
                if not raw.strip():
                    continue
                try:
                    progress = json.loads(raw)
                except ValueError:
                    # A partial line; the next chunk completes it.
                    continue
                if progress.get("error"):
                    raise Exception(progress["error"])
                if progress.get("status"):
                    detail = progress.get("progress") or ""
                    on_progress(
                        progress["status"] + (" " + detail if detail else "")
                    )
    finally:
        connection.close()


def image_present(image: str) -> bool:
    status, _ = request("GET", f"/images/{urllib.parse.quote(image, safe='')}/json")
    return status == 200


def container_state(name: str) -> dict:
    status, body = request("GET", f"/containers/{name}/json")
    if status != 200:
        return {"exists": False, "running": False}
    return {
        "exists": True,
        "running": bool((body or {}).get("State", {}).get("Running")),
        "id": (body or {}).get("Id"),
    }
