"""Installed pi packages and their settings — port of api/extensions.ts."""

from __future__ import annotations

import json
import os
import re
import subprocess
from typing import Optional

from .executors import resolve_pi_bin
from .httpd import App, error_response
from .pi_settings import pi_settings_path


def _read_settings() -> dict:
    try:
        with open(pi_settings_path(), encoding="utf8") as handle:
            parsed = json.load(handle)
        return parsed if isinstance(parsed, dict) else {}
    except Exception:
        return {}


def _write_settings(next_settings: dict) -> None:
    file = pi_settings_path()
    os.makedirs(os.path.dirname(file), exist_ok=True)
    with open(file, "w", encoding="utf8") as handle:
        handle.write(json.dumps(next_settings, indent=2) + "\n")


def _parse_list(output: str) -> list[dict]:
    """`pi list` nests by indentation: a scope heading, each package spec, then
    the directory it was installed into.
    """
    out: list[dict] = []
    scope: Optional[str] = None
    for line in output.split("\n"):
        if not line.strip():
            continue
        indent = len(line) - len(line.lstrip())
        text = line.strip()
        if indent == 0:
            scope = re.sub(r"packages:?$", "", text, flags=re.IGNORECASE).strip() or None
        elif indent <= 2:
            out.append({"spec": text, "scope": scope})
        else:
            if out and not out[-1].get("path"):
                out[-1]["path"] = text
    return out


_SKIP_KEYS = {"length", "constructor", "default", "prototype"}
_DESTRUCTURE_RE = re.compile(r"\{([^{}]{0,300}?)\}\s*=\s*(?:\w*[sS]ettings)\b")
_ACCESS_RE = re.compile(r"\b\w*[sS]ettings(?:\.(\w+)|\[['\"](\w+)['\"]\])")
_IDENTIFIER_RE = re.compile(r"^[A-Za-z_$][\w$]*$")


def _detect_setting_keys(pkg_path: str) -> list[str]:
    """Find the settings keys an extension reads.

    pi has no schema for extension configuration — extensions simply pull keys
    off the settings object (`const { llamaServerUrl } = settings`). So the
    keys are recovered from the source, which is a heuristic: it can miss a
    key built dynamically, and the UI says so rather than implying this list
    is complete.
    """
    keys: set[str] = set()

    def scan(directory: str, depth: int = 0) -> None:
        if depth > 4:
            return
        try:
            entries = os.listdir(directory)
        except OSError:
            return
        for name in entries:
            if name == "node_modules" or name.startswith("."):
                continue
            full = os.path.join(directory, name)
            if os.path.isdir(full):
                scan(full, depth + 1)
                continue
            if not re.search(r"\.(ts|js|mjs|cjs)$", name):
                continue
            try:
                if os.path.getsize(full) > 512 * 1024:
                    continue
                with open(full, encoding="utf8") as handle:
                    src = handle.read()
            except OSError:
                continue
            # const { a, b = x } = settings
            for match in _DESTRUCTURE_RE.finditer(src):
                for part in match[1].split(","):
                    key = re.split(r"[:=]", part)[0].strip()
                    if _IDENTIFIER_RE.match(key) and key not in _SKIP_KEYS:
                        keys.add(key)
            # settings.foo / settings["foo"]
            for match in _ACCESS_RE.finditer(src):
                key = match[1] or match[2]
                if key and key not in _SKIP_KEYS and not re.match(r"^(get|set)[A-Z]", key):
                    keys.add(key)

    scan(pkg_path)
    return sorted(keys)


def extensions_routes(app: App) -> None:
    @app.get("/api/extensions")
    def extensions_get(req):
        try:
            result = subprocess.run(
                [resolve_pi_bin(), "list"], timeout=60, capture_output=True, text=True, check=True
            )
            settings = _read_settings()
            infos = []
            for pkg in _parse_list(result.stdout):
                info = {
                    "spec": pkg["spec"],
                    "name": re.sub(r"^(npm:|git:)", "", pkg["spec"]),
                    "path": pkg.get("path"),
                    "scope": pkg.get("scope"),
                    "settings": [],
                }
                pkg_path = pkg.get("path")
                if pkg_path and os.path.exists(os.path.join(pkg_path, "package.json")):
                    try:
                        with open(os.path.join(pkg_path, "package.json"), encoding="utf8") as handle:
                            meta = json.load(handle)
                        info["name"] = meta.get("name") or info["name"]
                        info["description"] = meta.get("description")
                        info["homepage"] = meta.get("homepage")
                        info["version"] = meta.get("version")
                    except Exception:
                        # metadata is a nicety; keep going without it
                        pass
                    # The MCP adapter keeps its settings in mcp.json, not pi's
                    # settings.json. The key scanner finds them all the same,
                    # and a form built from them would write keys the adapter
                    # never reads — so it gets no config page here. Settings →
                    # MCP edits the real file.
                    keys = [] if info["name"] == "pi-mcp-adapter" else _detect_setting_keys(pkg_path)
                    for key in keys:
                        info["settings"].append(
                            {
                                "key": key,
                                "value": settings.get(key, ""),
                                "configured": key in settings,
                            }
                        )
                infos.append(info)
            return {"extensions": infos, "settingsPath": pi_settings_path()}
        except FileNotFoundError:
            return {"extensions": [], "settingsPath": pi_settings_path()}
        except Exception as error:
            return error_response(500, str(error))

    @app.put("/api/extensions/settings")
    def extensions_settings_put(req):
        """Write one settings key. Empty string removes it, so a field can be cleared."""
        body = req.json or {}
        key, value = body.get("key"), body.get("value")
        if not isinstance(key, str) or not _IDENTIFIER_RE.match(key):
            return error_response(400, "Invalid settings key")
        try:
            settings = _read_settings()
            if value in ("", None):
                settings.pop(key, None)
            else:
                settings[key] = value
            _write_settings(settings)
            return {"ok": True, "settings": settings}
        except OSError as error:
            return error_response(500, str(error))
