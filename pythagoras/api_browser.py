"""The agent's browser: whether it is up, who may drive it, and where to —
port of api/browser.ts.

The browser itself runs in its own container with its own profile — a human
logs into it once and every later run finds itself already signed in. The
portal owns none of that; it owns the question of which sessions may reach it.
"""

from __future__ import annotations

import json
import os
import urllib.request
from typing import Optional

from . import browser_service as service
from .api_mcp import read_mcp_file, write_mcp_file
from .db import _rows, browser_allowlist, get_db, set_browser_allowlist
from .httpd import App, error_response

CDP = os.environ.get("BROWSER_CDP_URL", "http://127.0.0.1:9222")

# How the agent reaches the browser: an MCP server attached over the debugging
# protocol. `--cdp-endpoint` is the whole point — without it the Playwright
# server launches its own throwaway Chromium, signed into nothing.
MCP_NAME = "browser"

# The tools worth putting in the prompt, and the one worth hiding.
#
# Behind the adapter's proxy a tool's schema is not in context, so the agent
# has to guess its arguments — it called navigate twice with no url before
# working out that it needed one. These carry their signatures instead, at
# roughly 200 tokens each; the remaining dozen stay behind the proxy, where
# they are discoverable but cost nothing until asked for.
DIRECT_TOOLS = [
    "browser_navigate",
    "browser_navigate_back",
    "browser_snapshot",
    "browser_find",
    "browser_click",
    "browser_type",
    "browser_fill_form",
    "browser_select_option",
    "browser_press_key",
    "browser_wait_for",
    "browser_take_screenshot",
]

# Arbitrary JavaScript in a browser signed into the agent's accounts is a
# different thing from arbitrary JavaScript in a blank one. Hidden rather than
# merely unregistered, so the proxy cannot reach it either.
EXCLUDE_TOOLS = ["browser_run_code_unsafe"]

# Pinned, not `@latest`.
#
# The tool signatures changed underneath a working setup: click and type took
# `{element, ref}` and now take `{target}`. The agent went on calling the old
# shape, every interaction failed, and nothing here had changed. A browser the
# agent depends on is not the place for a silent upgrade.
MCP_VERSION = "0.0.79"


def _mcp_entry() -> dict:
    return {
        "command": "npx",
        "args": [
            "-y",
            f"@playwright/mcp@{MCP_VERSION}",
            "--cdp-endpoint",
            CDP,
            "--snapshot-mode",
            "none",
        ],
        "lifecycle": "lazy",
        "directTools": DIRECT_TOOLS,
        "excludeTools": EXCLUDE_TOOLS,
    }


def _find_connection() -> Optional[str]:
    """Is some MCP server pointed at our browser, whatever it is called?"""
    state = read_mcp_file()
    for name, entry in state["config"]["mcpServers"].items():
        args = entry.get("args")
        if isinstance(args, list) and "--cdp-endpoint" in args and CDP in args:
            return name
    return None


def pin_connection() -> None:
    """Pin existing connections and enable on-demand snapshots.

    The pin only reaches a config the portal writes, and nobody rewrites
    theirs — an install from before this would go on tracking whatever npm
    publishes next. Migrate only our package and debugging endpoint.
    Suppressing automatic snapshots avoids repeating a whole page after every
    click or keystroke; explicit snapshot and find calls still return their
    requested content.
    """
    state = read_mcp_file()
    if state.get("error"):
        return
    config = state["config"]
    changed = False
    for entry in config["mcpServers"].values():
        args = entry.get("args")
        if not isinstance(args, list) or "--cdp-endpoint" not in args or CDP not in args:
            continue
        pinned = f"@playwright/mcp@{MCP_VERSION}"
        try:
            at = next(
                i
                for i, arg in enumerate(args)
                if isinstance(arg, str) and arg.startswith("@playwright/mcp@")
            )
        except StopIteration:
            continue
        if args[at] != pinned:
            args[at] = pinned
            changed = True
        if "--snapshot-mode" not in args:
            args += ["--snapshot-mode", "none"]
            changed = True
        else:
            mode = args.index("--snapshot-mode")
            if mode + 1 >= len(args) or args[mode + 1] != "none":
                if mode + 1 < len(args):
                    args[mode + 1] = "none"
                else:
                    args.append("none")
                changed = True
    if changed:
        write_mcp_file(config)
        print(
            f"[portal] configured browser MCP @playwright/mcp@{MCP_VERSION} with on-demand snapshots"
        )


def _ui_port() -> str:
    """The HTTPS port, not the HTTP one.

    KasmVNC refuses to run outside a secure context — it needs clipboard and
    pointer-lock, which browsers only expose over HTTPS or on localhost. Over
    plain HTTP from a LAN address it renders one error and nothing else.
    """
    return service.config()["httpsPort"]


def _cdp_get(path: str) -> object:
    with urllib.request.urlopen(CDP + path, timeout=4) as response:
        return json.loads(response.read())


def browser_routes(app: App) -> None:
    @app.get("/api/browser")
    def browser_get(req):
        version = None
        pages: list[dict] = []
        try:
            version = _cdp_get("/json/version").get("Browser")
            pages = [
                {"title": target.get("title"), "url": target.get("url")}
                for target in _cdp_get("/json/list")
                if target.get("type") == "page"
            ]
        except Exception:
            # Not running is a normal state rather than an error: the sidecar
            # is optional, and the portal works without it.
            pass

        sessions = _rows(
            get_db().execute("SELECT * FROM sessions WHERE browser = 1 ORDER BY updated_at DESC")
        )
        routines = _rows(get_db().execute("SELECT slug, name FROM routines WHERE browser = 1"))

        return {
            "running": bool(version),
            # An unauthenticated browser holding live logins is the worst
            # outcome here, and nothing else would tell you: the UI simply
            # opens.
            "unprotected": bool(version) and not service.config()["password"],
            "version": version,
            "pages": pages,
            "uiPort": _ui_port(),
            "allowlist": "\n".join(browser_allowlist()),
            # Two separate things that each look fine alone: a browser nobody
            # can drive, and tools pointed at a browser that is gone.
            "connectedAs": _find_connection(),
            # The container itself, which the portal installs rather than
            # compose.
            "install": service.status(),
            "config": {
                "user": service.config()["user"],
                "hasPassword": bool(service.config()["password"]),
            },
            "sessions": [
                {"id": s["id"], "title": s["title"], "kind": s["kind"]} for s in sessions
            ],
            "routines": routines,
        }

    @app.post("/api/browser/connect")
    def browser_connect(req):
        """Wire the agent to the browser.

        Separate from starting the container on purpose — they are separate
        machines to the portal — but not separate enough to leave to memory,
        which is how the agent ended up holding tools for a browser that had
        been removed.
        """
        state = read_mcp_file()
        if state.get("error"):
            return error_response(409, f'Fix mcp.json first: {state["error"]}')
        state["config"]["mcpServers"][MCP_NAME] = _mcp_entry()
        write_mcp_file(state["config"])
        return {"connectedAs": MCP_NAME}

    @app.delete("/api/browser/connect")
    def browser_disconnect(req):
        state = read_mcp_file()
        if state.get("error"):
            return error_response(409, f'Fix mcp.json first: {state["error"]}')
        name = _find_connection()
        if name:
            state["config"]["mcpServers"].pop(name, None)
        write_mcp_file(state["config"])
        return {"connectedAs": None}

    @app.post("/api/browser/install")
    def browser_install(req):
        try:
            service.install()
            return {"ok": True}
        except Exception as error:
            return error_response(400, str(error))

    def _lifecycle(fn):
        def handler(req):
            try:
                fn()
                return {"ok": True}
            except Exception as error:
                return error_response(400, str(error))

        return handler

    app.add("POST", "/api/browser/start", _lifecycle(service.start))
    app.add("POST", "/api/browser/stop", _lifecycle(service.stop))

    @app.delete("/api/browser/install")
    def browser_uninstall(req):
        """Removes the container. `?profile=forget` also drops the logins."""
        try:
            if req.query.get("profile") == "forget":
                service.forget_profile()
            else:
                service.remove()
            return {"ok": True}
        except Exception as error:
            return error_response(400, str(error))

    @app.put("/api/browser/config")
    def browser_config_put(req):
        body = req.json or {}
        saved = service.save_config(
            {
                key: body.get(key)
                for key in ("user", "password", "port", "httpsPort")
                if key in body
            }
        )
        return {"user": saved["user"], "hasPassword": bool(saved["password"])}

    @app.get("/api/browser/suggest-password")
    def browser_suggest_password(req):
        return {"password": service.suggest_password()}

    @app.put("/api/browser/allowlist")
    def browser_allowlist_put(req):
        """Domains the browser may be pointed at. Empty means no restriction."""
        domains = (req.json or {}).get("domains")
        if not isinstance(domains, str):
            return error_response(400, "domains required")
        set_browser_allowlist(domains)
        return {"allowlist": "\n".join(browser_allowlist())}

    @app.put("/api/sessions/:id/browser")
    def session_browser_put(req):
        """Turn the browser on or off for one session. Takes effect on its next
        launch: the tool list is fixed when pi starts.
        """
        on = bool((req.json or {}).get("enabled"))
        row = get_db().execute("SELECT id FROM sessions WHERE id = ?", (req.params["id"],)).fetchone()
        if not row:
            return error_response(404, "Not found")
        get_db().execute("UPDATE sessions SET browser = ? WHERE id = ?", (1 if on else 0, req.params["id"]))
        return {"enabled": on}
