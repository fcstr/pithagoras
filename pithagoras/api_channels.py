"""Channels API router — port of api/channels.ts.

Manages configured channels, strips secrets before returning configs to the
browser, preserves stored secrets across partial updates, and installs or
removes channel packages.
"""

from __future__ import annotations

import json
import threading
from typing import Any, Optional

from .agent import agent_home
from .channel_loader import (
    channels_dir,
    install_channel_package,
    load_channels,
    remove_channel_package,
)
from .channel_supervisor import channel_supervisor
from .db import _row, _rows, count_channel_sessions, get_db
from .httpd import App, error_response
from .live_events import nanoid
from .slug import is_valid_slug, slugify


def _kind_by_id(kind_id: str) -> Optional[dict[str, Any]]:
    for k in load_channels()["channels"]:
        if k["id"] == kind_id:
            return k
    return None


def _kind_to_api(kind: dict[str, Any]) -> dict[str, Any]:
    return {
        "id": kind["id"],
        "label": kind["label"],
        "blurb": kind.get("blurb") or "",
        "fields": kind["fields"],
        "packageName": kind["packageName"],
        "version": kind.get("version"),
        "builtin": bool(kind.get("builtin")),
        "runnable": bool(kind.get("runnable")),
    }


def _parse_config(raw: str) -> dict[str, Any]:
    try:
        parsed = json.loads(raw)
        return parsed if isinstance(parsed, dict) else {}
    except Exception:
        return {}


def _to_api(row: dict[str, Any], kind: Optional[dict[str, Any]] = None) -> dict[str, Any]:
    cfg = _parse_config(row.get("config") or "{}")
    visible: dict[str, Any] = {}
    secrets_set: list[str] = []

    for field in (kind or {}).get("fields", []):
        key = field["key"]
        if field.get("secret"):
            if cfg.get(key):
                secrets_set.append(key)
        else:
            visible[key] = cfg.get(key, "")

    return {
        "id": row["id"],
        "slug": row["slug"],
        "kind": row["kind"],
        "name": row["name"],
        "enabled": bool(row["enabled"]),
        "config": visible,
        "secretsSet": secrets_set,
        "instructions": row.get("instructions") or "",
        "relayProgress": bool(row.get("relay_progress")),
        "relayTools": bool(row.get("relay_tools")),
        "sessionCount": count_channel_sessions(row["slug"]),
        **channel_supervisor.status(row["id"]),
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
    }


def _free_slug(desired: str, except_id: Optional[str] = None) -> str:
    base = slugify(desired) or "channel"
    taken = {
        r["slug"]
        for r in _rows(get_db().execute("SELECT id, slug FROM channels"))
        if r["id"] != except_id
    }
    if base not in taken:
        return base
    for n in range(2, 500):
        candidate = f"{base}-{n}"
        if candidate not in taken:
            return candidate
    raise RuntimeError(f'Could not find a free slug for "{desired}"')


def _missing_required(kind: dict[str, Any], cfg: dict[str, Any]) -> list[str]:
    return [f["label"] for f in kind["fields"] if f.get("required") and not cfg.get(f["key"])]


def _sanitise(kind: dict[str, Any], incoming: Any, existing: dict[str, Any]) -> dict[str, Any]:
    data = incoming if isinstance(incoming, dict) else {}
    out: dict[str, Any] = {}
    for field in kind["fields"]:
        key = field["key"]
        value = data.get(key)
        if field.get("secret"):
            if isinstance(value, str) and value.strip():
                out[key] = value.strip()
            elif key in data and value is None:
                continue  # explicit clear
            elif existing.get(key):
                out[key] = existing[key]
        elif isinstance(value, str):
            if value.strip():
                out[key] = value.strip()
        elif key in existing:
            out[key] = existing[key]
    return out


def _sync_async() -> None:
    threading.Thread(target=channel_supervisor.sync, daemon=True).start()


def channels_routes(app: App) -> None:
    def row_by_id(channel_id: str) -> Optional[dict[str, Any]]:
        return _row(get_db().execute("SELECT * FROM channels WHERE id = ?", (channel_id,)))

    @app.get("/api/channels")
    def channels_get(req):
        try:
            loaded = load_channels()
            kinds = loaded["channels"]
            by_id = {k["id"]: k for k in kinds}
            rows = _rows(get_db().execute("SELECT * FROM channels ORDER BY created_at ASC"))
            return {
                "channels": [_to_api(r, by_id.get(r["kind"])) for r in rows],
                "kinds": [_kind_to_api(k) for k in kinds],
                "broken": loaded["broken"],
                "agentHome": agent_home(),
                "channelsDir": channels_dir(),
            }
        except Exception as e:
            return error_response(500, str(e))

    @app.post("/api/channels")
    def channels_post(req):
        body = req.json or {}
        kind_id = body.get("kind")
        kind = _kind_by_id(kind_id) if isinstance(kind_id, str) else None
        if not kind:
            return error_response(400, "Unknown channel type")

        clean = _sanitise(kind, body.get("config"), {})
        missing = _missing_required(kind, clean)
        if missing:
            return error_response(400, f"Missing: {', '.join(missing)}")

        name = body.get("name")
        label = name.strip() if isinstance(name, str) and name.strip() else kind["label"]
        wanted = body["slug"] if isinstance(body.get("slug"), str) and body["slug"].strip() else label
        slug = _free_slug(wanted)

        cid = nanoid(10)
        enabled = 0 if body.get("enabled") is False else 1
        get_db().execute(
            "INSERT INTO channels (id, slug, kind, name, enabled, config) VALUES (?, ?, ?, ?, ?, ?)",
            (cid, slug, kind["id"], label, enabled, json.dumps(clean)),
        )
        _sync_async()
        return _to_api(row_by_id(cid), kind)

    @app.patch("/api/channels/:id")
    def channels_patch(req):
        row = row_by_id(req.params["id"])
        if not row:
            return error_response(404, "Not found")
        kind = _kind_by_id(row["kind"])
        if not kind:
            return error_response(
                400,
                f'No package provides "{row["kind"]}" — it may have been uninstalled',
            )

        body = req.json or {}
        sets: list[str] = []
        values: list[Any] = []

        slug = body.get("slug")
        if isinstance(slug, str) and slug.strip() and slug.strip() != row["slug"]:
            nxt = slugify(slug)
            if not is_valid_slug(nxt):
                return error_response(400, f'"{slug}" is not a usable slug')
            clash = get_db().execute(
                "SELECT id FROM channels WHERE slug = ? AND id != ?", (nxt, row["id"])
            ).fetchone()
            if clash:
                return error_response(409, f'Another channel already uses "{nxt}"')
            sets.append("slug = ?")
            values.append(nxt)

        name = body.get("name")
        if isinstance(name, str) and name.strip():
            sets.append("name = ?")
            values.append(name.strip())

        if isinstance(body.get("instructions"), str):
            sets.append("instructions = ?")
            values.append(body["instructions"].strip())

        if isinstance(body.get("relayProgress"), bool):
            sets.append("relay_progress = ?")
            values.append(1 if body["relayProgress"] else 0)

        if isinstance(body.get("relayTools"), bool):
            sets.append("relay_tools = ?")
            values.append(1 if body["relayTools"] else 0)

        if isinstance(body.get("enabled"), bool):
            sets.append("enabled = ?")
            values.append(1 if body["enabled"] else 0)

        if isinstance(body.get("config"), dict):
            merged = _sanitise(kind, body["config"], _parse_config(row["config"]))
            missing = _missing_required(kind, merged)
            if missing:
                return error_response(400, f"Missing: {', '.join(missing)}")
            sets.append("config = ?")
            values.append(json.dumps(merged))

        if sets:
            sets.append("updated_at = datetime('now')")
            get_db().execute(
                f"UPDATE channels SET {', '.join(sets)} WHERE id = ?", (*values, row["id"])
            )
        channel_supervisor.sync()
        return _to_api(row_by_id(row["id"]), kind)

    @app.delete("/api/channels/:id")
    def channels_delete(req):
        row = row_by_id(req.params["id"])
        if not row:
            return {"ok": True, "stranded": 0, "deleted": 0}

        count = count_channel_sessions(row["slug"])
        deleted = 0
        if req.query.get("sessions") == "delete":
            ids = _rows(
                get_db().execute("SELECT id FROM sessions WHERE channel_slug = ?", (row["slug"],))
            )
            for s in ids:
                get_db().execute("DELETE FROM events WHERE session_id = ?", (s["id"],))
                get_db().execute("DELETE FROM sessions WHERE id = ?", (s["id"],))
            deleted = len(ids)

        get_db().execute("DELETE FROM channels WHERE id = ?", (row["id"],))
        _sync_async()
        return {"ok": True, "slug": row["slug"], "stranded": 0 if deleted else count, "deleted": deleted}

    @app.post("/api/channel-packages")
    def channel_packages_post(req):
        spec = (req.json or {}).get("spec")
        if not isinstance(spec, str) or not spec.strip():
            return error_response(400, "spec required")
        try:
            output = install_channel_package(spec.strip())
            loaded = load_channels(True)
            return {
                "ok": True,
                "output": output,
                "kinds": [_kind_to_api(k) for k in loaded["channels"]],
                "broken": loaded["broken"],
            }
        except Exception as e:
            return error_response(500, str(e))

    @app.delete("/api/channel-packages/:name")
    def channel_packages_delete(req):
        name = req.params["name"]
        for k in load_channels()["channels"]:
            if k["packageName"] == name and k.get("builtin"):
                return error_response(400, "Builtin channels ship with the portal")
        try:
            remove_channel_package(name)
            loaded = load_channels(True)
            return {
                "ok": True,
                "kinds": [_kind_to_api(k) for k in loaded["channels"]],
                "broken": loaded["broken"],
            }
        except Exception as e:
            return error_response(500, str(e))
