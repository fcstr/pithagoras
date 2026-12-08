"""Runs routines when they are due — port of routines/supervisor.ts.

A routine is a standing instruction and a schedule: when it fires the agent
is given the instruction, does the work, and goes quiet again. Nothing is
waiting on the other end the way a chat is, so a run is allowed to take as
long as it takes and its outcome is recorded rather than replied to.
"""

from __future__ import annotations

import threading
from datetime import datetime, timezone
from typing import Optional

from .agent import agent_home
from .db import _row, _rows, create_session, find_routine_session, get_db, utcnow_iso
from .executors import EXECUTOR_KIND
from .live_events import nanoid
from .pi_report import report_framing, report_to_for
from .routine_cron import is_due, next_run, parse_cron
from .session_manager import sessions

# How long a single run may take before it is abandoned.
RUN_TIMEOUT_MS = 60 * 60_000

# Enough of the outcome to see what happened without storing a transcript.
MAX_OUTPUT = 4000

TICK_SECONDS = 20


def _parse_instant(text: str) -> datetime:
    """A stored ISO instant; stored values are UTC ('Z'), bare ones assumed local."""
    parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    if parsed.tzinfo is None:
        return parsed.astimezone()
    return parsed


class RoutineSupervisor:
    def __init__(self) -> None:
        # Routines with a run in flight — a slow one must not stack on itself.
        self._running: set[str] = set()
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None

    @staticmethod
    def _rows() -> list[dict]:
        return _rows(get_db().execute("SELECT * FROM routines"))

    def start(self) -> None:
        if self._thread is not None:
            return
        self.refresh_schedules()
        self._thread = threading.Thread(target=self._loop, daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join()
            self._thread = None

    def _loop(self) -> None:
        while not self._stop.wait(TICK_SECONDS):
            try:
                self._tick()
            except Exception:
                # The supervisor must outlive a single bad tick.
                import traceback

                traceback.print_exc()

    def refresh_schedules(self) -> None:
        """Recompute when each routine fires next. Cheap, and keeps the UI honest."""
        for row in self._rows():
            get_db().execute(
                "UPDATE routines SET next_run = ? WHERE id = ?", (when_next(row), row["id"])
            )

    def is_running(self, slug: str) -> bool:
        with self._lock:
            return slug in self._running

    def _tick(self) -> None:
        now = datetime.now(timezone.utc)
        for row in self._rows():
            if not row["enabled"] or self.is_running(row["slug"]):
                continue

            if is_one_off(row):
                # Deliberately catches up: a one-off whose moment passed while
                # the server was down should still happen, unlike a recurring
                # one which simply waits for its next slot.
                if row["last_run"] or _parse_instant(row["run_at"]) > now:
                    continue
                self._start_run(row, "schedule")
                continue

            try:
                cron = parse_cron(row["schedule"])
            except Exception:
                continue
            since = _parse_instant(row["last_run"]) if row["last_run"] else None
            if not is_due(cron, now, since):
                continue
            self._start_run(row, "schedule")

    def _start_run(self, row: dict, trigger: str) -> None:
        # Not joined by the tick: a routine that takes twenty minutes must not
        # hold up every other one, and the next tick skips it because it is
        # still marked as running.
        threading.Thread(target=self._run_guarded, args=(row, trigger), daemon=True).start()

    def _run_guarded(self, row: dict, trigger: str) -> None:
        try:
            self.run(row, trigger)
        except Exception:
            import traceback

            traceback.print_exc()

    def run(self, row: dict, trigger: str) -> dict:
        """Run one routine. `trigger` is "schedule" or "manual"."""
        with self._lock:
            if row["slug"] in self._running:
                raise Exception(f'"{row["name"]}" is already running')
            self._running.add(row["slug"])

        started = datetime.now(timezone.utc)
        # Written before the work, so a crash mid-run cannot make it fire again
        # the moment the server comes back.
        get_db().execute(
            "UPDATE routines SET last_run = ?, last_status = 'running' WHERE id = ?",
            (utcnow_iso(), row["id"]),
        )

        try:
            session = self._session_for(row)
            output = sessions.ask(
                session["id"], _prompt(row, trigger), timeout_ms=RUN_TIMEOUT_MS
            )
            self._finish(row["id"], "ok", output, _elapsed_ms(started))
        except Exception as error:
            self._finish(row["id"], "error", str(error), _elapsed_ms(started))
        finally:
            with self._lock:
                self._running.discard(row["slug"])
            # A one-off has nothing left to do. Disabled rather than deleted,
            # so the result stays readable and it can be re-armed by giving it
            # a new time.
            if is_one_off(row):
                get_db().execute(
                    "UPDATE routines SET enabled = 0 WHERE id = ?", (row["id"],)
                )
            self.refresh_schedules()

        return _row(get_db().execute("SELECT * FROM routines WHERE id = ?", (row["id"],)))

    @staticmethod
    def _finish(routine_id: str, status: str, output: str, ms: int) -> None:
        get_db().execute(
            "UPDATE routines SET last_status = ?, last_output = ?, last_ms = ? WHERE id = ?",
            (status, (output or "")[:MAX_OUTPUT], ms, routine_id),
        )

    @staticmethod
    def _session_for(row: dict) -> dict:
        """The session a run happens in.

        By default a routine keeps one, so a run can see what the last one did
        — "nothing new since yesterday" needs yesterday. `fresh_session` gives
        each run a clean one instead, for work where history is only noise.
        """
        if not row["fresh_session"]:
            existing = find_routine_session(row["slug"])
            if existing:
                return existing

        session_id = nanoid(12)
        stamp = utcnow_iso()[:16].replace("T", " ")
        create_session(
            {
                "id": session_id,
                "title": f'{row["name"]} — {stamp}' if row["fresh_session"] else row["name"],
                "workspace": agent_home(),
                "executor": EXECUTOR_KIND,
                "kind": "routine",
                "routine_slug": row["slug"],
            }
        )
        return _row(get_db().execute("SELECT * FROM sessions WHERE id = ?", (session_id,)))


def _elapsed_ms(started: datetime) -> int:
    return round((datetime.now(timezone.utc) - started).total_seconds() * 1000)


def _prompt(row: dict, trigger: str) -> str:
    """What the agent is actually asked.

    The instruction is given verbatim, with a line of context around it: an
    agent that does not know it was woken by a schedule tends to answer as if
    somebody is waiting, and asks a follow-up question nobody will ever read.
    """
    if trigger == "manual":
        how = "run by hand"
    elif is_one_off(row):
        how = "at the time it was scheduled for"
    else:
        how = f'on its schedule ({row["schedule"]})'
    reporting = report_framing(report_to_for(row["slug"]))
    return "\n".join(
        [
            f'<routine name="{row["name"]}" trigger="{how}">',
            "This is a scheduled task. Nobody is waiting on a reply — do the work, then",
            "finish with a short account of what you did and anything that needs a human.",
            "Do not ask questions; there is nobody to answer them.",
            *(["", reporting] if reporting else []),
            "</routine>",
            "",
            row["instructions"].strip(),
        ]
    )


def is_one_off(row: dict) -> bool:
    """A routine with a moment rather than a pattern."""
    return bool(row["run_at"]) and not row["schedule"].strip()


def when_next(row: dict) -> Optional[str]:
    """When it fires next, or None if it never will again."""
    if not row["enabled"]:
        return None
    if is_one_off(row):
        return None if row["last_run"] else row["run_at"]
    try:
        firing = next_run(parse_cron(row["schedule"]))
    except Exception:
        # An unparseable schedule is reported by the API on save; here it
        # simply never fires.
        return None
    if firing is None:
        return None
    return (
        firing.astimezone(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")
    )


routine_supervisor = RoutineSupervisor()
