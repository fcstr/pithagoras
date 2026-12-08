"""Channel package discovery and installation — port of channels/loader.ts.

Loads builtin channel packages from the repository's `channels/` directory and
third-party channel packages installed under `CHANNELS_DIR`. Supports both
Python channel modules (`channel.py` / `__init__.py` exporting `manifest` and
`start`) and existing Node/ESM channel packages (`package.json` + `index.js`).
"""

from __future__ import annotations

import importlib.util
import json
import os
import re
import shutil
import subprocess
import threading
from typing import Any, Optional

_ID_RE = re.compile(r"^[a-z0-9][\w-]*$", re.IGNORECASE)
_FIELD_KEY_RE = re.compile(r"^[A-Za-z_$][\w$]*$")
_PKG_NAME_RE = re.compile(r"^(?:@[a-z0-9-~][a-z0-9-._~]*/)?[a-z0-9-~][a-z0-9-._~]*$", re.IGNORECASE)

_lock = threading.RLock()
_cache: Optional[dict[str, list[dict[str, Any]]]] = None


def channels_dir() -> str:
    directory = os.path.abspath(os.environ.get("CHANNELS_DIR", "./data/channels"))
    os.makedirs(directory, exist_ok=True)
    return directory


def _builtin_dir() -> str:
    here = os.path.dirname(os.path.abspath(__file__))
    for candidate in (
        os.path.abspath(os.path.join(here, "..", "channels")),
        os.path.abspath(os.path.join(os.getcwd(), "channels")),
    ):
        if os.path.isdir(candidate):
            return candidate
    return os.path.abspath(os.path.join(os.getcwd(), "channels"))


def _is_channel_package(meta: dict[str, Any]) -> bool:
    pyth = meta.get("pythagoras")
    if isinstance(pyth, dict) and pyth.get("channel"):
        return True
    name = meta.get("name") or ""
    return isinstance(name, str) and name.startswith("pythagoras-channel-")


def _candidate_dirs() -> list[tuple[str, bool]]:
    out: list[tuple[str, bool]] = []

    def scan(root: str, builtin: bool) -> None:
        try:
            entries = sorted(os.listdir(root))
        except OSError:
            return
        for name in entries:
            if name.startswith("."):
                continue
            full = os.path.join(root, name)
            if not os.path.isdir(full):
                continue
            if name.startswith("@"):
                scan(full, builtin)
                continue
            if os.path.isfile(os.path.join(full, "package.json")) or os.path.isfile(
                os.path.join(full, "channel.py")
            ):
                out.append((full, builtin))

    scan(_builtin_dir(), True)
    scan(os.path.join(channels_dir(), "node_modules"), False)
    return out


def _validate_manifest(manifest: Any, package_name: str) -> dict[str, Any]:
    if not isinstance(manifest, dict):
        raise ValueError("no manifest export")
    cid = manifest.get("id")
    label = manifest.get("label")
    blurb = manifest.get("blurb")
    fields = manifest.get("fields")
    if not isinstance(cid, str) or not _ID_RE.match(cid):
        raise ValueError(f"manifest.id must be a simple identifier (got {cid!r})")
    if not isinstance(label, str) or not label:
        raise ValueError("manifest.label is required")
    if not isinstance(fields, list):
        raise ValueError("manifest.fields must be an array")

    for f in fields:
        if not isinstance(f, dict) or not isinstance(f.get("key"), str) or not _FIELD_KEY_RE.match(f["key"]):
            raise ValueError(f"field key must be an identifier (in {package_name})")
        if not isinstance(f.get("label"), str) or not f["label"]:
            raise ValueError(f'field "{f["key"]}" needs a label (in {package_name})')

    return {"id": cid, "label": label, "blurb": blurb or "", "fields": fields}


def _inspect_js_entry(entry: str) -> dict[str, Any]:
    """Read manifest and whether start() exists from a JS/ESM channel module."""
    script = (
        "const { pathToFileURL } = require('node:url');"
        "(async () => {"
        "  const mod = await import(pathToFileURL(process.argv[1]).href);"
        "  const manifest = mod.manifest ?? mod.default?.manifest;"
        "  const start = mod.start ?? mod.default?.start;"
        "  process.stdout.write(JSON.stringify({ manifest, hasStart: typeof start === 'function' }));"
        "})().catch((e) => { process.stderr.write(String(e?.message || e)); process.exit(1); });"
    )
    proc = subprocess.run(
        ["node", "-e", script, entry],
        capture_output=True,
        text=True,
        timeout=15,
    )
    if proc.returncode != 0:
        raise RuntimeError((proc.stderr or proc.stdout or "Failed to load JS channel module").strip())
    return json.loads(proc.stdout)


def _inspect_py_entry(entry: str, package_name: str) -> dict[str, Any]:
    spec = importlib.util.spec_from_file_location(f"pythagoras_ext_channel_{re.sub(r'[^a-zA-Z0-9_]', '_', package_name)}", entry)
    if not spec or not spec.loader:
        raise RuntimeError(f"Cannot load Python channel module at {entry}")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    manifest = getattr(mod, "manifest", None)
    start = getattr(mod, "start", None)
    return {"manifest": manifest, "start": start if callable(start) else None}


def load_channels(force: bool = False) -> dict[str, list[dict[str, Any]]]:
    global _cache
    with _lock:
        if _cache is not None and not force:
            return _cache

        channels: list[dict[str, Any]] = []
        broken: list[dict[str, Any]] = []
        seen: dict[str, str] = {}

        for directory, builtin in _candidate_dirs():
            py_entry = os.path.join(directory, "channel.py")
            pkg_json = os.path.join(directory, "package.json")

            meta: dict[str, Any] = {}
            if os.path.isfile(pkg_json):
                try:
                    with open(pkg_json, encoding="utf8") as f:
                        meta = json.load(f)
                except Exception:
                    if not os.path.isfile(py_entry):
                        continue

            if not os.path.isfile(py_entry) and not _is_channel_package(meta):
                continue

            package_name = str(meta.get("name") or os.path.basename(directory))
            try:
                if os.path.isfile(py_entry):
                    info = _inspect_py_entry(py_entry, package_name)
                    manifest = _validate_manifest(info.get("manifest"), package_name)
                    runtime = "python"
                    entry = os.path.abspath(py_entry)
                    start_fn = info.get("start")
                    runnable = callable(start_fn)
                else:
                    entry = os.path.abspath(os.path.join(directory, str(meta.get("main") or "index.js")))
                    info = _inspect_js_entry(entry)
                    manifest = _validate_manifest(info.get("manifest"), package_name)
                    runtime = "node"
                    start_fn = None
                    runnable = bool(info.get("hasStart"))

                clash = seen.get(manifest["id"])
                if clash:
                    raise ValueError(f'channel id "{manifest["id"]}" is already provided by {clash}')
                seen[manifest["id"]] = package_name

                channels.append({
                    **manifest,
                    "packageName": package_name,
                    "version": meta.get("version"),
                    "builtin": builtin,
                    "dir": os.path.abspath(directory),
                    "entry": entry,
                    "runtime": runtime,
                    "runnable": runnable,
                    "start": start_fn,
                })
            except Exception as e:
                broken.append({
                    "packageName": package_name,
                    "dir": os.path.abspath(directory),
                    "builtin": builtin,
                    "error": str(e),
                })

        _cache = {"channels": channels, "broken": broken}
        return _cache


def invalidate() -> None:
    global _cache
    with _lock:
        _cache = None


def install_channel_package(spec: str) -> str:
    directory = channels_dir()
    pkg_file = os.path.join(directory, "package.json")
    if not os.path.exists(pkg_file):
        os.makedirs(directory, exist_ok=True)
        with open(pkg_file, "w", encoding="utf8") as f:
            json.dump({"name": "pythagoras-channels", "private": True, "dependencies": {}}, f, indent=2)
            f.write("\n")

    proc = subprocess.run(
        ["npm", "install", "--omit=dev", "--no-audit", "--no-fund", spec],
        cwd=directory,
        capture_output=True,
        text=True,
        timeout=180,
    )
    if proc.returncode != 0:
        raise RuntimeError((proc.stderr or proc.stdout or "npm install failed").strip())
    invalidate()
    return (proc.stdout or proc.stderr or "").strip()


def remove_channel_package(package_name: str) -> None:
    if not _PKG_NAME_RE.match(package_name):
        raise ValueError("Invalid package name")
    directory = channels_dir()
    subprocess.run(
        ["npm", "remove", package_name],
        cwd=directory,
        capture_output=True,
        text=True,
        timeout=120,
    )
    node_modules = os.path.abspath(os.path.join(directory, "node_modules"))
    target = os.path.abspath(os.path.join(node_modules, package_name))
    if target.startswith(node_modules + os.sep) and os.path.exists(target):
        shutil.rmtree(target, ignore_errors=True)
    invalidate()
