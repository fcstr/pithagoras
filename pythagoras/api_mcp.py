"""MCP servers, as configured for `pi-mcp-adapter` — port of api/mcp.ts.

The adapter reads several files in precedence order; the portal edits the
pi-global one at `<agentDir>/mcp.json`, because every session here shares an
agent home and a project-local `.mcp.json` would only reach one workspace.

The shape is the adapter's, not ours — entries are stored as given rather
than filtered through a whitelist, so a field a newer adapter understands
survives a round trip through this API.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
from typing import Optional

from .httpd import App, error_response
from .pi_settings import pi_agent_dir


def mcp_config_path() -> str:
    return os.path.join(pi_agent_dir(), "mcp.json")


ADAPTER = "pi-mcp-adapter"
NAME_RE = re.compile(r"^[A-Za-z0-9][\w.-]*$")


def _strip_comments(text: str) -> str:
    """The adapter parses its config with strip-json-comments, so a hand-written
    file may carry comments and still be valid to it. Refusing to read one
    would make the panel wrong about a working setup.
    """
    out: list[str] = []
    in_string = False
    quote = ""
    i = 0
    while i < len(text):
        char = text[i]
        nxt = text[i + 1] if i + 1 < len(text) else ""
        if in_string:
            out.append(char)
            if char == "\\":
                out.append(nxt)
                i += 1
            elif char == quote:
                in_string = False
            i += 1
            continue
        if char in ("'", '"'):
            in_string = True
            quote = char
            out.append(char)
            i += 1
            continue
        if char == "/" and nxt == "/":
            while i < len(text) and text[i] != "\n":
                i += 1
            i += 1  # past the newline itself
            out.append("\n")
            continue
        if char == "/" and nxt == "*":
            i += 2
            while i < len(text) and not (text[i] == "*" and i + 1 < len(text) and text[i + 1] == "/"):
                i += 1
            i += 2  # past the closing */
            continue
        out.append(char)
        i += 1
    return "".join(out)


def read_mcp_file() -> dict:
    file = mcp_config_path()
    if not os.path.exists(file):
        return {"config": {"mcpServers": {}}, "raw": ""}
    with open(file, encoding="utf8") as handle:
        raw = handle.read()
    try:
        parsed = json.loads(_strip_comments(raw))
        config = parsed if isinstance(parsed, dict) else {"mcpServers": {}}
        if not isinstance(config.get("mcpServers"), dict):
            config["mcpServers"] = {}
        return {"config": config, "raw": raw}
    except ValueError as error:
        # Hand it back unparsed rather than silently starting from scratch —
        # the raw editor is how a broken file gets fixed, and overwriting it
        # would destroy the servers someone already configured.
        return {"config": {"mcpServers": {}}, "raw": raw, "error": str(error)}


def write_mcp_file(config: dict) -> None:
    file = mcp_config_path()
    os.makedirs(os.path.dirname(file), exist_ok=True)
    with open(file, "w", encoding="utf8") as handle:
        handle.write(json.dumps(config, indent=2) + "\n")


def _adapter_installed() -> bool:
    """Is the adapter installed? Without it, none of this configuration does anything."""
    try:
        result = subprocess.run(
            ["pi", "list"], timeout=60, capture_output=True, text=True, check=True
        )
        return ADAPTER in result.stdout
    except Exception:
        return False


def _transport_of(entry: dict) -> str:
    """stdio, http and socket are mutually exclusive in the adapter."""
    if isinstance(entry.get("command"), str) and entry["command"]:
        return "stdio"
    if isinstance(entry.get("url"), str) and entry["url"]:
        return "http"
    if isinstance(entry.get("socket"), str) and entry["socket"]:
        return "socket"
    return "unknown"


def _validate_entry(entry: object) -> Optional[str]:
    if not isinstance(entry, dict):
        return "Server must be an object"
    transports = [
        key for key in ("command", "url", "socket")
        if isinstance(entry.get(key), str) and entry[key].strip()
    ]
    if not transports:
        return "Needs a command, a url or a socket path"
    if len(transports) > 1:
        return f'Only one of command, url or socket — got {", ".join(transports)}'
    if "args" in entry and not isinstance(entry["args"], list):
        return "args must be a list"
    return None


def mcp_routes(app: App) -> None:
    @app.get("/api/mcp")
    def mcp_get(req):
        try:
            state = read_mcp_file()
            config = state["config"]
            servers = [
                {
                    "name": name,
                    "entry": entry,
                    "transport": _transport_of(entry),
                    "disabled": entry.get("disabled") is True,
                }
                for name, entry in config["mcpServers"].items()
            ]
            return {
                "path": mcp_config_path(),
                "exists": os.path.exists(mcp_config_path()),
                "adapterInstalled": _adapter_installed(),
                "adapterSpec": f"npm:{ADAPTER}",
                "servers": servers,
                "settings": config.get("settings") or {},
                "raw": state["raw"],
                "parseError": state.get("error"),
            }
        except Exception as error:
            return error_response(500, str(error))

    @app.put("/api/mcp/servers/:name")
    def mcp_server_put(req):
        """Create or replace one server. `from` renames an existing entry."""
        name = req.params["name"]
        body = req.json or {}
        from_name = body.get("from") if isinstance(body.get("from"), str) else None
        if not NAME_RE.match(name):
            return error_response(400, "Name must be letters, digits, dot, dash or underscore")
        problem = _validate_entry(body.get("entry"))
        if problem:
            return error_response(400, problem)

        state = read_mcp_file()
        if state.get("error"):
            return error_response(409, f'Fix the file first: {state["error"]}')
        config = state["config"]
        if from_name and from_name != name:
            config["mcpServers"].pop(from_name, None)
        config["mcpServers"][name] = body["entry"]
        try:
            write_mcp_file(config)
            return {"ok": True}
        except OSError as error:
            return error_response(500, str(error))

    @app.delete("/api/mcp/servers/:name")
    def mcp_server_delete(req):
        state = read_mcp_file()
        if state.get("error"):
            return error_response(409, f'Fix the file first: {state["error"]}')
        state["config"]["mcpServers"].pop(req.params["name"], None)
        try:
            write_mcp_file(state["config"])
            return {"ok": True}
        except OSError as error:
            return error_response(500, str(error))

    @app.put("/api/mcp/settings")
    def mcp_settings_put(req):
        """Adapter-wide settings — the `settings` object beside `mcpServers`."""
        settings = (req.json or {}).get("settings")
        if not isinstance(settings, dict):
            return error_response(400, "settings must be an object")
        state = read_mcp_file()
        if state.get("error"):
            return error_response(409, f'Fix the file first: {state["error"]}')
        config = state["config"]
        if not settings:
            config.pop("settings", None)
        else:
            config["settings"] = settings
        try:
            write_mcp_file(config)
            return {"ok": True}
        except OSError as error:
            return error_response(500, str(error))

    @app.post("/api/mcp/import")
    def mcp_import(req):
        """Merge a pasted config. Every MCP server's README hands out the same
        blob, so accepting it directly beats retyping it into a form field by
        field.
        """
        text = (req.json or {}).get("text")
        if not isinstance(text, str) or not text.strip():
            return error_response(400, "Nothing to import")

        try:
            parsed = json.loads(_strip_comments(text))
        except ValueError as error:
            return error_response(400, f"Not valid JSON: {error}")
        if not isinstance(parsed, dict):
            return error_response(400, "Expected a JSON object")

        # Either the whole file, or just the servers map, or a single entry.
        incoming = (
            parsed["mcpServers"] if isinstance(parsed.get("mcpServers"), dict) else parsed
        )

        state = read_mcp_file()
        if state.get("error"):
            return error_response(409, f'Fix the file first: {state["error"]}')
        config = state["config"]

        added: list[str] = []
        skipped: list[dict] = []
        for name, entry in incoming.items():
            if name in ("settings", "imports"):
                continue
            if not NAME_RE.match(name):
                skipped.append({"name": name, "reason": "Unusable name"})
                continue
            problem = _validate_entry(entry)
            if problem:
                skipped.append({"name": name, "reason": problem})
                continue
            config["mcpServers"][name] = entry
            added.append(name)
        if not added and not skipped:
            return error_response(400, "No servers found in that JSON")
        try:
            if added:
                write_mcp_file(config)
            return {"ok": True, "added": added, "skipped": skipped}
        except OSError as error:
            return error_response(500, str(error))

    @app.put("/api/mcp/raw")
    def mcp_raw_put(req):
        """The escape hatch: the file itself, for anything the forms do not cover."""
        content = (req.json or {}).get("content")
        if not isinstance(content, str):
            return error_response(400, "content required")
        try:
            json.loads(_strip_comments(content))
        except ValueError as error:
            return error_response(400, f"Not valid JSON: {error}")
        try:
            file = mcp_config_path()
            os.makedirs(os.path.dirname(file), exist_ok=True)
            with open(file, "w", encoding="utf8") as handle:
                handle.write(content if content.endswith("\n") else content + "\n")
            return {"ok": True}
        except OSError as error:
            return error_response(500, str(error))
