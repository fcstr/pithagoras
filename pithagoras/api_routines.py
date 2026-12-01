"""Scheduled work: a standing instruction, a cron expression, and a record of
how the last run went — port of api/routines.ts.
"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Optional, Union

from .db import (
    _row,
    _rows,
    get_db,
    get_default_report_to,
    list_routine_sessions,
    set_default_report_to,
)
from .httpd import App, error_response
from .live_events import nanoid
from .routine_cron import is_valid_cron, next_run, parse_cron
from .routine_supervisor import is_one_off, routine_supervisor, when_next
from .slug import is_valid_slug, slugify


def _can_send(channel_slug: str) -> bool:
    """Whether a channel can speak first.

    The channel supervisor (which runs the transports) is JS-only for now —
    see channel_loader/channel_supervisor in the deferred list — so this
    consults the supervisor when it is available and otherwise answers for
    the channels the portal can configure. A wrong "yes" only means a report
    destination that fails at send time; a wrong "no" hides a valid one.
    """
    try:
        from .channel_supervisor import channel_supervisor  # not yet ported

        return channel_supervisor.can_send(channel_slug)
    except ImportError:
        return False


def _to_api(row: dict) -> dict:
    return {
        "id": row["id"],
        "slug": row["slug"],
        "name": row["name"],
        "enabled": bool(row["enabled"]),
        "schedule": row["schedule"],
        "runAt": row["run_at"],
        # "once" or "repeats" — the two are mutually exclusive.
        "mode": "once" if is_one_off(row) else "repeats",
        # A one-off that has already run. Kept so its result stays readable.
        "done": is_one_off(row) and bool(row["last_run"]),
        "instructions": row["instructions"],
        "freshSession": bool(row["fresh_session"]),
        "guard": row["guard"] == 1,
        "browser": row["browser"] == 1,
        # None inherits the portal default; "" is an explicit "never report".
        "reportChannel": row["report_channel"],
        "reportTarget": row["report_target"],
        "lastReportAt": row["last_report_at"],
        "lastRun": row["last_run"],
        "lastStatus": (
            "running" if routine_supervisor.is_running(row["slug"]) else row["last_status"]
        ),
        "lastOutput": row["last_output"],
        "lastMs": row["last_ms"],
        "nextRun": row["next_run"],
        "createdAt": row["created_at"],
        "updatedAt": row["updated_at"],
    }


def _read_timing(schedule: object, run_at: object) -> Union[dict, str]:
    """A routine either repeats on a schedule or happens once at a moment. Both
    or neither is not a thing, and saying so beats guessing which was meant.

    Returns {"schedule": str, "runAt": str|None} or an error string.
    """
    schedule_text = schedule.strip() if isinstance(schedule, str) else ""
    run_at_text = run_at.strip() if isinstance(run_at, str) else ""

    if schedule_text and run_at_text:
        return "Give a schedule or a time to run once, not both"
    if not schedule_text and not run_at_text:
        return "Needs a schedule, or a time to run once"

    if schedule_text:
        bad = is_valid_cron(schedule_text)
        if bad:
            return bad
        return {"schedule": schedule_text, "runAt": None}

    try:
        parsed = datetime.fromisoformat(run_at_text.replace("Z", "+00:00"))
    except ValueError:
        return f'"{run_at_text}" is not a time I can read'
    return {"schedule": "", "runAt": parsed.isoformat()}


def _read_report(body: dict) -> dict:
    """A destination, as three states rather than two.

    Absent or null inherits the portal default; the empty string is an
    explicit "this one stays quiet" that a later change to the default must
    not override.
    """
    channel = body.get("reportChannel")
    if channel == "":
        return {"channel": "", "target": ""}
    if isinstance(channel, str) and channel and isinstance(body.get("reportTarget"), str):
        return {"channel": channel, "target": body["reportTarget"]}
    return {"channel": None, "target": None}


def _free_slug(desired: str, except_id: Optional[str] = None) -> str:
    """Slugs own the sessions, so two routines must never share one."""
    base = slugify(desired) or "routine"
    taken = {
        r["slug"]
        for r in _rows(get_db().execute("SELECT id, slug FROM routines"))
        if r["id"] != except_id
    }
    if base not in taken:
        return base
    for n in range(2, 500):
        if f"{base}-{n}" not in taken:
            return f"{base}-{n}"
    raise Exception(f'Could not find a free slug for "{desired}"')


def _report_targets() -> list[dict]:
    """Somewhere a report could be sent.

    Built from conversations that already exist rather than asked for as a
    chat id: you pick "Telegram — Anirban Kar", and a channel that can only
    answer (a webhook) never appears, because it cannot speak first.
    """
    rows = _rows(
        get_db().execute(
            "SELECT channel_slug, channel_key, title FROM sessions "
            "WHERE kind = 'agent' AND channel_slug IS NOT NULL AND channel_key IS NOT NULL "
            "ORDER BY updated_at DESC"
        )
    )
    seen: set[tuple] = set()
    out: list[dict] = []
    for row in rows:
        if not _can_send(row["channel_slug"]):
            continue
        # The key is stored scoped by channel; the package expects its own
        # key back.
        prefix = row["channel_slug"] + ":"
        target = (
            row["channel_key"][len(prefix):]
            if row["channel_key"].startswith(prefix)
            else row["channel_key"]
        )
        marker = (row["channel_slug"], target)
        if marker in seen:
            continue
        seen.add(marker)
        out.append({"channel": row["channel_slug"], "target": target, "label": row["title"]})
    return out


def routines_routes(app: App) -> None:
    @app.get("/api/routines/report-targets")
    def report_targets_get(req):
        """Destinations a routine can report to, and the portal-wide default."""
        return {"targets": _report_targets(), "default": get_default_report_to()}

    @app.put("/api/routines/report-default")
    def report_default_put(req):
        body = req.json or {}
        channel, target = body.get("channel"), body.get("target")
        if not channel or not target:
            set_default_report_to(None)
            return {"default": None}
        if not isinstance(channel, str) or not isinstance(target, str):
            return error_response(400, "channel and target must be strings")
        set_default_report_to({"channel": channel, "target": target})
        return {"default": get_default_report_to()}

    def row_by_id(routine_id: str) -> Optional[dict]:
        return _row(get_db().execute("SELECT * FROM routines WHERE id = ?", (routine_id,)))

    @app.get("/api/routines")
    def routines_get(req):
        rows = _rows(get_db().execute("SELECT * FROM routines ORDER BY created_at ASC"))
        return {"routines": [_to_api(row) for row in rows]}

    @app.post("/api/routines")
    def routines_post(req):
        body = req.json or {}
        name = body.get("name")
        report = _read_report(body)
        if not isinstance(name, str) or not name.strip():
            return error_response(400, "name required")

        timing = _read_timing(body.get("schedule"), body.get("runAt"))
        if isinstance(timing, str):
            return error_response(400, timing)

        routine_id = nanoid(10)
        slug = _free_slug(body["slug"] if isinstance(body.get("slug"), str) and body["slug"] else name)
        if timing["schedule"]:
            firing = next_run(parse_cron(timing["schedule"]))
            next_fire = (
                firing.astimezone(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")
                if firing
                else None
            )
        else:
            next_fire = timing["runAt"]
        get_db().execute(
            "INSERT INTO routines "
            "(id, slug, name, schedule, run_at, instructions, fresh_session, next_run, "
            " report_channel, report_target) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                routine_id,
                slug,
                name.strip(),
                timing["schedule"],
                timing["runAt"],
                body["instructions"].strip() if isinstance(body.get("instructions"), str) else "",
                1 if body.get("freshSession") else 0,
                next_fire,
                report["channel"],
                report["target"],
            ),
        )
        return _to_api(row_by_id(routine_id))

    @app.patch("/api/routines/:id")
    def routines_patch(req):
        row = row_by_id(req.params["id"])
        if not row:
            return error_response(404, "Not found")

        body = req.json or {}
        sets: list[str] = []
        values: list = []

        slug = body.get("slug")
        if isinstance(slug, str) and slug.strip() and slug.strip() != row["slug"]:
            next_slug = slugify(slug)
            if not is_valid_slug(next_slug):
                return error_response(400, f'"{slug}" is not a usable slug')
            clash = get_db().execute(
                "SELECT id FROM routines WHERE slug = ? AND id != ?", (next_slug, row["id"])
            ).fetchone()
            if clash:
                return error_response(409, f'Another routine already uses "{next_slug}"')
            sets.append("slug = ?")
            values.append(next_slug)
        if isinstance(body.get("name"), str) and body["name"].strip():
            sets.append("name = ?")
            values.append(body["name"].strip())
        # Setting one clears the other: a routine either repeats or happens
        # once.
        if isinstance(body.get("schedule"), str) or isinstance(body.get("runAt"), str):
            timing = _read_timing(body.get("schedule"), body.get("runAt"))
            if isinstance(timing, str):
                return error_response(400, timing)
            sets += ["schedule = ?", "run_at = ?"]
            values += [timing["schedule"], timing["runAt"]]
            # Re-arming a one-off that already ran: forget the old outcome, or
            # it would look done the moment it was saved.
            if timing["runAt"] and timing["runAt"] != row["run_at"]:
                sets += ["last_run = NULL", "last_status = NULL", "last_output = NULL"]
        if isinstance(body.get("instructions"), str):
            sets.append("instructions = ?")
            values.append(body["instructions"].strip())
        if isinstance(body.get("guard"), bool):
            sets.append("guard = ?")
            values.append(1 if body["guard"] else 0)
        if isinstance(body.get("browser"), bool):
            sets.append("browser = ?")
            values.append(1 if body["browser"] else 0)
        if "reportChannel" in body:
            report = _read_report(body)
            sets += ["report_channel = ?", "report_target = ?"]
            values += [report["channel"], report["target"]]
        if isinstance(body.get("enabled"), bool):
            sets.append("enabled = ?")
            values.append(1 if body["enabled"] else 0)
        if isinstance(body.get("freshSession"), bool):
            sets.append("fresh_session = ?")
            values.append(1 if body["freshSession"] else 0)

        if sets:
            sets.append("updated_at = datetime('now')")
            get_db().execute(
                f"UPDATE routines SET {', '.join(sets)} WHERE id = ?", (*values, row["id"])
            )
            routine_supervisor.refresh_schedules()
        return _to_api(row_by_id(row["id"]))

    @app.delete("/api/routines/:id")
    def routines_delete(req):
        row = row_by_id(req.params["id"])
        if not row:
            return {"ok": True}
        # Its sessions are left alone: they are the record of what it did, and
        # deleting the schedule is not the same as wanting that gone.
        get_db().execute("DELETE FROM routines WHERE id = ?", (row["id"],))
        return {"ok": True, "keptSessions": len(list_routine_sessions(row["slug"]))}

    @app.post("/api/routines/:id/run")
    def routines_run(req):
        """Run it now. Returns once the run finishes, which can be a while."""
        row = row_by_id(req.params["id"])
        if not row:
            return error_response(404, "Not found")
        try:
            return _to_api(routine_supervisor.run(row, "manual"))
        except Exception as error:
            return error_response(409, str(error))

    @app.post("/api/routines/preview")
    def routines_preview(req):
        """What a schedule would do next, without saving it."""
        schedule = (req.json or {}).get("schedule")
        if not isinstance(schedule, str):
            return error_response(400, "schedule required")
        bad = is_valid_cron(schedule)
        if bad:
            return error_response(400, bad)

        cron = parse_cron(schedule)
        runs: list[str] = []
        at: Optional[datetime] = None
        for _ in range(5):
            firing = next_run(cron, at)
            if firing is None:
                break
            runs.append(
                firing.astimezone(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")
            )
            at = firing
        return {"expression": cron.expression, "runs": runs}

    @app.get("/api/routines/:id/sessions")
    def routines_sessions(req):
        row = row_by_id(req.params["id"])
        if not row:
            return error_response(404, "Not found")
        return {"sessions": list_routine_sessions(row["slug"])}
