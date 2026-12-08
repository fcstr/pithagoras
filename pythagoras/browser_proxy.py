"""The agent's browser, served through the portal — port of browser-proxy.ts.

Two reasons this is a proxy rather than a link to port 3011:

The VNC client refuses to run outside a secure context, and a secure context
needs every ancestor to be trustworthy — so an HTTPS iframe inside the portal
is only secure if the portal itself is. Same-origin means it inherits
whatever the portal has instead of needing its own.

And it removes a second credential and a second certificate: the portal has
already decided who you are, so it holds the browser's password rather than
asking you for it again.
"""

from __future__ import annotations

import base64
import os
import ssl
import threading

from .browser_frames import viewer_connected, viewer_disconnected
from .browser_service import config
from .httpd import HANDLED, App

UPSTREAM_HOST = os.environ.get("BROWSER_HOST", "127.0.0.1")
PREFIX = "/browser-ui"

# Self-signed upstream on loopback: verifying it would mean pinning our own cert.
_SSL = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
_SSL.check_hostname = False
_SSL.verify_mode = ssl.CERT_NONE


def _upstream_port() -> int:
    return int(config()["httpsPort"])


def _auth() -> str:
    cfg = config()
    return "Basic " + base64.b64encode(f'{cfg["user"]}:{cfg["password"]}'.encode()).decode()


def _upstream_path(url: str) -> str:
    return url[len(PREFIX):] or "/"


def mount_browser_proxy(app: App) -> None:
    """The route half. Registered with the other routes, before the SPA
    fallback — that fallback answers everything outside /api, so a proxy
    mounted after it quietly served the portal's own index.html instead.
    """

    def proxy(req):
        import http.client

        path = _upstream_path(req.handler.path)  # raw path, query included
        headers = {
            key: value
            for key, value in req.headers.items()
            if key.lower() not in ("host", "authorization", "content-length", "connection")
        }
        headers["Host"] = f"{UPSTREAM_HOST}:{_upstream_port()}"
        headers["Authorization"] = _auth()
        body = req.body or None
        if body:
            headers["Content-Length"] = str(len(body))

        connection = http.client.HTTPSConnection(
            UPSTREAM_HOST, _upstream_port(), context=_SSL, timeout=30
        )
        try:
            connection.request(req.method, path, body=body, headers=headers)
            upstream = connection.getresponse()
        except Exception as error:
            connection.close()
            from .httpd import error_response

            return error_response(502, f"The browser is not answering: {error}")

        req.handler.send_response(upstream.status)
        for key, value in upstream.getheaders():
            # The handler speaks close-delimited responses; framing headers
            # from the upstream would lie about the delimiters.
            if key.lower() not in ("connection", "keep-alive", "transfer-encoding", "content-length"):
                req.handler.send_header(key, value)
        # Close-delimited: the stream's length is not known up front, and the
        # handler speaks HTTP/1.1 where a body without framing never ends.
        req.handler.send_header("Connection", "close")
        req.handler.end_headers()
        req.handler.close_connection = True
        try:
            while True:
                chunk = upstream.read1(65536)
                if not chunk:
                    break
                if not req.write(chunk):
                    break
        finally:
            connection.close()
        return HANDLED

    app.use(PREFIX, proxy)

    app.on_upgrade(PREFIX, _upgrade)


def _upgrade(handler) -> None:
    """The stream half, which needs the server rather than the app. The router
    never sees an upgrade, so without this the page loads and then sits blank.
    """
    import http.client

    socket = handler.connection
    try:
        connection = http.client.HTTPSConnection(
            UPSTREAM_HOST, _upstream_port(), context=_SSL, timeout=30
        )
        connection.connect()
        upstream_socket = connection.sock

        headers = {
            key: value
            for key, value in handler.headers.items()
            if key.lower() not in ("host", "authorization", "connection")
        }
        headers["Host"] = f"{UPSTREAM_HOST}:{_upstream_port()}"
        headers["Authorization"] = _auth()
        request = (
            f"GET {_upstream_path(handler.path)} HTTP/1.1\r\n"
            + "".join(f"{key}: {value}\r\n" for key, value in headers.items())
            + "Connection: Upgrade\r\n\r\n"
        )
        upstream_socket.sendall(request.encode())

        # From here both sockets are spliced: the upstream's 101, the
        # websocket frames and any buffered bytes flow verbatim in both
        # directions.
        _splice(handler, socket, upstream_socket)
    except Exception:
        try:
            socket.close()
        except OSError:
            pass


def _splice(handler, client_socket, upstream_socket) -> None:
    # Somebody is watching now, so the portal's own stream gets out of the
    # way — only one client may hold the display, and the newer one wins.
    viewer_connected()
    counted = True
    done = threading.Event()

    def pipe(source, target) -> None:
        try:
            while not done.is_set():
                chunk = source.recv(65536)
                if not chunk:
                    break
                target.sendall(chunk)
        except OSError:
            pass
        finally:
            done.set()

    threads = [
        threading.Thread(target=pipe, args=(client_socket, upstream_socket), daemon=True),
        threading.Thread(target=pipe, args=(upstream_socket, client_socket), daemon=True),
    ]
    for thread in threads:
        thread.start()
    done.wait()
    if counted:
        counted = False
        viewer_disconnected()
    for sock in (client_socket, upstream_socket):
        try:
            sock.close()
        except OSError:
            pass
