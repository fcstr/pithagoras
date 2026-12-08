"""Channel supervisor — port of channels/supervisor.ts.

Runs enabled channels from SQLite, routes incoming messages through
SessionManager (with stranger filtering, primary user approval replies,
role ratcheting, interrupt commands, and extension UI dialog relaying),
and lets routines speak first via `send()`.

Supports both native Python channel modules and existing Node/ESM channel
packages (via a lightweight stdio JSON-lines bridge subprocess).
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import threading
import time
from datetime import datetime, timezone
from typing import Any, Callable, Optional

from .agent import resolve_channel_session, scope_key
from .channel_loader import load_channels
from .db import (
    _row,
    _rows,
    add_grant,
    add_note,
    add_tool_rule,
    find_channel_session,
    get_db,
    get_default_report_to,
    list_tool_rules,
    record_audit,
    take_deliveries,
    take_notes,
)
from .executors import EXECUTOR_KIND
from .live_events import nanoid
from .people import (
    get_person,
    has_primary,
    lower,
    mark_announced,
    person_key,
    primary_name,
    seen,
    sender_framing,
)
from .questions import read_answer, record_answer
from .session_manager import sessions, strip_thinking_markers

MAX_LOG = 50

INTERRUPTS = {
    "wait",
    "stop",
    "halt",
    "cancel",
    "abort",
    "hold on",
    "nevermind",
    "never mind",
}


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _is_interrupt(text: str) -> bool:
    return re.sub(r"[.!?]+$", "", text.strip().lower()) in INTERRUPTS


def _parse_config(raw: str) -> dict[str, Any]:
    try:
        parsed = json.loads(raw)
        return parsed if isinstance(parsed, dict) else {}
    except Exception:
        return {}


def _signature(row: dict[str, Any]) -> str:
    return f"{row['slug']}|{row['kind']}|{row['config']}|{row['updated_at']}"


def describe_ui(request: dict[str, Any]) -> Optional[str]:
    title = str(request.get("title") or "").strip()
    message = str(request.get("message") or "").strip()
    head = "\n".join(p for p in (title, message) if p)
    method = request.get("method")

    if method == "select":
        options = request.get("options") if isinstance(request.get("options"), list) else []
        if not options:
            return f"{head or 'Choose'}\n(no options offered)"
        listing = "\n".join(f"{i + 1}. {o}" for i, o in enumerate(options))
        return f"{head or 'Choose one'}\n{listing}\n\nReply with a number. Anything else cancels."
    if method == "confirm":
        return f'{head or "Confirm"}\n\nReply "yes" or "no". Anything else cancels.'
    if method in ("input", "editor"):
        hint = str(request.get("placeholder") or request.get("defaultValue") or "").strip()
        suffix = f"\n({hint})" if hint else ""
        return f'{head or "Enter a value"}{suffix}\n\nReply with the value, or "cancel".'
    return None


def interpret_answer(open_ui: dict[str, Any], text: str) -> Optional[dict[str, Any]]:
    answer = text.strip()
    method = open_ui.get("method")
    if method == "select":
        options = open_ui.get("options") or []
        try:
            n = int(answer)
            if 1 <= n <= len(options):
                return {"value": options[n - 1]}
        except ValueError:
            pass
        for opt in options:
            if str(opt).lower() == answer.lower():
                return {"value": opt}
        return None
    if method == "confirm":
        if re.match(r"^(y|yes|ok|okay|sure|do it)$", answer, re.IGNORECASE):
            return {"value": True}
        if re.match(r"^(n|no|nope|don't|dont)$", answer, re.IGNORECASE):
            return {"value": False}
        return None
    return {"value": answer} if answer else None


def with_instructions(
    text: str,
    instructions: str,
    person: Optional[dict[str, Any]] = None,
    notes: Optional[list[str]] = None,
) -> str:
    parts = [text]
    if notes:
        parts.append(
            "<sent-since-you-last-spoke>\n"
            "You sent these into this conversation while it was idle — a routine's report, or an "
            "answer passed back. They are yours and the other person has already read them.\n\n"
            + "\n\n---\n\n".join(notes)
            + "\n</sent-since-you-last-spoke>"
        )
    if person:
        rules = [
            f"{r['tool']}: {r['pattern']}"
            for r in list_tool_rules()
            if r.get("role") in (person.get("role"), "all")
        ]
        who = sender_framing(person, primary_name(), bool(get_default_report_to()), rules)
        if who:
            parts.append(f"<speaker>\n{who}\n</speaker>")
    extra = (instructions or "").strip()
    if extra:
        parts.append(f"<channel-instructions>\n{extra}\n</channel-instructions>")
    return "\n\n".join(parts)


_NODE_CHANNEL_BRIDGE = r"""
const { pathToFileURL } = require("node:url");
const readline = require("node:readline");

const entry = process.argv[1];
const config = JSON.parse(process.argv[2] || "{}");
const ac = new AbortController();
let handle = null;
let seq = 0;
const pendingAsk = new Map();

function emit(obj) {
  process.stdout.write(JSON.stringify(obj) + "\n");
}

const rl = readline.createInterface({ input: process.stdin, crlfDelay: Infinity });
rl.on("line", async (line) => {
  if (!line.trim()) return;
  let msg;
  try { msg = JSON.parse(line); } catch { return; }
  if (msg.type === "ask_result") {
    const p = pendingAsk.get(msg.id);
    if (!p) return;
    pendingAsk.delete(msg.id);
    if (msg.error) p.reject(new Error(msg.error));
    else p.resolve(msg.reply || "");
  } else if (msg.type === "ask_reply") {
    const p = pendingAsk.get(msg.id);
    if (p && p.onReply) {
      try { await p.onReply(msg.text); } catch {}
    }
  } else if (msg.type === "send") {
    try {
      if (!handle || !handle.send) throw new Error("Channel cannot send");
      await handle.send(msg.target, msg.text, msg.options);
      emit({ type: "rpc_result", id: msg.id, ok: true });
    } catch (e) {
      emit({ type: "rpc_result", id: msg.id, error: String(e?.message || e) });
    }
  } else if (msg.type === "prompt") {
    try {
      if (!handle || !handle.prompt) {
        emit({ type: "rpc_result", id: msg.id, result: null });
        return;
      }
      const result = await handle.prompt(msg.target, msg.request);
      emit({ type: "rpc_result", id: msg.id, result: result ?? null });
    } catch (e) {
      emit({ type: "rpc_result", id: msg.id, error: String(e?.message || e) });
    }
  } else if (msg.type === "stop") {
    ac.abort();
    try { if (handle && handle.stop) await handle.stop(); } catch {}
    process.exit(0);
  }
});

(async () => {
  try {
    const mod = await import(pathToFileURL(entry).href);
    const start = mod.start ?? mod.default?.start;
    if (typeof start !== "function") throw new Error("No start() export");
    handle = await start({
      config,
      signal: ac.signal,
      log: (text) => emit({ type: "log", text: String(text) }),
      ask: (text, meta = {}) => new Promise((resolve, reject) => {
        const id = "a" + (++seq);
        const onReply = typeof meta.onReply === "function" ? meta.onReply : null;
        pendingAsk.set(id, { resolve, reject, onReply });
        emit({
          type: "ask",
          id,
          text: String(text ?? ""),
          meta: {
            session: meta.session,
            title: meta.title,
            from: meta.from,
            hasOnReply: Boolean(onReply),
          },
        });
      }),
    });
    emit({
      type: "started",
      canSend: Boolean(handle && typeof handle.send === "function"),
      canPrompt: Boolean(handle && typeof handle.prompt === "function"),
    });
  } catch (e) {
    emit({ type: "start_error", error: String(e?.message || e) });
    process.exit(1);
  }
})();
"""


class _NodeChannelHandle:
    """Bridges an ESM JS channel package into the Python ChannelSupervisor."""

    def __init__(
        self,
        entry: str,
        config: dict[str, Any],
        log_fn: Callable[[str], None],
        ask_fn: Callable[[str, dict[str, Any]], str],
    ):
        self._log = log_fn
        self._ask = ask_fn
        self._write_lock = threading.Lock()
        self._rpc_lock = threading.Lock()
        self._rpc_seq = 0
        self._rpc_pending: dict[str, tuple[threading.Event, dict[str, Any]]] = {}
        self._started = threading.Event()
        self._start_error: Optional[str] = None
        self.can_send = False
        self.can_prompt = False

        self._proc = subprocess.Popen(
            ["node", "-e", _NODE_CHANNEL_BRIDGE, entry, json.dumps(config)],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            bufsize=1,
        )
        threading.Thread(target=self._read_stdout, daemon=True).start()
        threading.Thread(target=self._read_stderr, daemon=True).start()

        if not self._started.wait(20):
            self.stop()
            raise TimeoutError("Channel timed out while starting")
        if self._start_error:
            self.stop()
            raise RuntimeError(self._start_error)

    def _emit(self, payload: dict[str, Any]) -> None:
        with self._write_lock:
            if self._proc.stdin and self._proc.poll() is None:
                try:
                    self._proc.stdin.write(json.dumps(payload) + "\n")
                    self._proc.stdin.flush()
                except OSError:
                    pass

    def _read_stderr(self) -> None:
        if not self._proc.stderr:
            return
        for line in self._proc.stderr:
            text = line.strip()
            if text:
                self._log(text)

    def _read_stdout(self) -> None:
        if not self._proc.stdout:
            self._start_error = "No stdout from channel worker"
            self._started.set()
            return
        for line in self._proc.stdout:
            line = line.strip()
            if not line:
                continue
            try:
                msg = json.loads(line)
            except ValueError:
                continue
            mtype = msg.get("type")
            if mtype == "started":
                self.can_send = bool(msg.get("canSend"))
                self.can_prompt = bool(msg.get("canPrompt"))
                self._started.set()
            elif mtype == "start_error":
                self._start_error = str(msg.get("error") or "Channel failed to start")
                self._started.set()
            elif mtype == "log":
                self._log(str(msg.get("text") or ""))
            elif mtype == "ask":
                threading.Thread(target=self._handle_ask, args=(msg,), daemon=True).start()
            elif mtype == "rpc_result":
                rid = str(msg.get("id") or "")
                with self._rpc_lock:
                    entry = self._rpc_pending.pop(rid, None)
                if entry:
                    ev, box = entry
                    box["msg"] = msg
                    ev.set()
        if not self._started.is_set():
            self._start_error = "Channel exited before reporting ready"
            self._started.set()

    def _handle_ask(self, msg: dict[str, Any]) -> None:
        aid = msg.get("id")
        meta = dict(msg.get("meta") or {})
        if meta.pop("hasOnReply", False):
            meta["onReply"] = lambda chunk: self._emit({"type": "ask_reply", "id": aid, "text": chunk})
        try:
            reply = self._ask(str(msg.get("text") or ""), meta)
            self._emit({"type": "ask_result", "id": aid, "reply": reply})
        except Exception as e:
            self._emit({"type": "ask_result", "id": aid, "error": str(e)})

    def _rpc(self, payload: dict[str, Any], timeout: float = 30.0) -> dict[str, Any]:
        with self._rpc_lock:
            self._rpc_seq += 1
            rid = f"r{self._rpc_seq}"
            ev = threading.Event()
            box: dict[str, Any] = {}
            self._rpc_pending[rid] = (ev, box)
        self._emit({**payload, "id": rid})
        if not ev.wait(timeout):
            with self._rpc_lock:
                self._rpc_pending.pop(rid, None)
            raise TimeoutError("Channel request timed out")
        res = box.get("msg") or {}
        if res.get("error"):
            raise RuntimeError(str(res["error"]))
        return res

    def send(self, target: str, text: str, options: Optional[list[dict[str, str]]] = None) -> None:
        self._rpc({"type": "send", "target": target, "text": text, "options": options})

    def prompt(self, target: str, request: dict[str, Any]) -> Optional[dict[str, Any]]:
        res = self._rpc({"type": "prompt", "target": target, "request": request}, timeout=300.0)
        return res.get("result")

    def stop(self) -> None:
        self._emit({"type": "stop"})
        try:
            self._proc.wait(timeout=3)
        except subprocess.TimeoutExpired:
            self._proc.terminate()
            try:
                self._proc.wait(timeout=2)
            except subprocess.TimeoutExpired:
                self._proc.kill()


class ChannelSupervisor:
    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._sync_lock = threading.Lock()
        self._running: dict[str, dict[str, Any]] = {}
        self._pending_ui: dict[str, dict[str, Any]] = {}

    def _rows(self) -> list[dict[str, Any]]:
        return _rows(get_db().execute("SELECT * FROM channels"))

    def status(self, channel_id: str) -> dict[str, Any]:
        with self._lock:
            live = self._running.get(channel_id)
            if not live:
                return {"state": "stopped", "log": []}
            return {
                "state": live["state"],
                "error": live.get("error"),
                "since": live.get("since"),
                "log": list(live["log"]),
            }

    def sync(self) -> None:
        with self._sync_lock:
            self._sync_now()

    def _sync_now(self) -> None:
        kinds = load_channels()["channels"]
        by_kind = {k["id"]: k for k in kinds}
        rows = self._rows()
        wanted = {r["id"]: r for r in rows if r.get("enabled")}

        with self._lock:
            current_ids = list(self._running.items())

        for cid, live in current_ids:
            row = wanted.get(cid)
            if not row or _signature(row) != live["signature"]:
                self._stop_channel(cid)

        for cid, row in wanted.items():
            with self._lock:
                if cid in self._running:
                    continue
            kind = by_kind.get(row["kind"])
            if not kind or not kind.get("runnable"):
                with self._lock:
                    self._running[cid] = {
                        "signature": _signature(row),
                        "slug": row["slug"],
                        "state": "error",
                        "error": (
                            f"{kind['packageName']} has no start(), so it cannot run"
                            if kind
                            else f'No installed package provides "{row["kind"]}"'
                        ),
                        "since": _now_iso(),
                        "stop_event": threading.Event(),
                        "log": [],
                    }
                continue
            self._start_channel(row, kind)

    def _start_channel(self, row: dict[str, Any], kind: dict[str, Any]) -> None:
        stop_event = threading.Event()
        live: dict[str, Any] = {
            "signature": _signature(row),
            "slug": row["slug"],
            "state": "starting",
            "since": _now_iso(),
            "stop_event": stop_event,
            "log": [],
        }
        with self._lock:
            self._running[row["id"]] = live

        def log(text: str) -> None:
            entry = {"at": _now_iso(), "text": str(text)}
            with self._lock:
                live["log"].append(entry)
                if len(live["log"]) > MAX_LOG:
                    live["log"].pop(0)
            print(f"[channel {row['slug']}] {text}")

        def ask_cb(text: str, meta: Optional[dict[str, Any]] = None) -> str:
            return self._ask(row["id"], text, meta or {})

        try:
            cfg = _parse_config(row["config"])
            if kind.get("runtime") == "python" and callable(kind.get("start")):
                handle = kind["start"]({
                    "config": cfg,
                    "log": log,
                    "stop_event": stop_event,
                    "ask": ask_cb,
                })
                live["stop"] = handle.get("stop") if isinstance(handle, dict) else getattr(handle, "stop", None)
                live["send"] = handle.get("send") if isinstance(handle, dict) else getattr(handle, "send", None)
                live["prompt"] = handle.get("prompt") if isinstance(handle, dict) else getattr(handle, "prompt", None)
            else:
                bridge = _NodeChannelHandle(kind["entry"], cfg, log, ask_cb)
                live["stop"] = bridge.stop
                live["send"] = bridge.send if bridge.can_send else None
                live["prompt"] = bridge.prompt if bridge.can_prompt else None
            live["state"] = "running"
            log("started")
        except Exception as e:
            live["state"] = "error"
            live["error"] = str(e)
            log(f"failed to start: {e}")

    def _live_by_slug(self, slug: str) -> Optional[dict[str, Any]]:
        with self._lock:
            for live in self._running.values():
                if live["slug"] == slug and live["state"] == "running":
                    return live
        return None

    def can_send(self, slug: str) -> bool:
        live = self._live_by_slug(slug)
        return bool(live and callable(live.get("send")))

    def send(
        self,
        slug: str,
        target: str,
        text: str,
        options: Optional[list[dict[str, str]]] = None,
    ) -> str:
        if not text.strip():
            return "sent"
        live = self._live_by_slug(slug)
        session = find_channel_session(scope_key(slug, target))

        if not live or not callable(live.get("send")):
            if not session:
                raise RuntimeError(
                    f'"{slug}" cannot be spoken to, and there is no conversation to hold this for'
                    if live
                    else f'Channel "{slug}" is not running'
                )
            add_note(session["id"], text, True)
            return "queued"

        live["send"](target, text, options)
        if session:
            add_note(session["id"], text)
        return "sent"

    def _resume(self, session_id: str, question: dict[str, Any], answer: str, approves: bool) -> None:
        who = primary_name()
        if approves and question.get("action"):
            detail = (
                f"That is an approval. You may run `{question['action']}` once, now — exactly as "
                f"written. Do it, then tell {question['person_name']} what came of it."
            )
        elif approves:
            detail = f"Carry on with what you were asked, then tell {question['person_name']}."
        else:
            detail = (
                f"That is not an approval. Tell {question['person_name']} what {who} said and do not "
                "attempt it. Do not ask again."
            )
        prompt = "\n".join([
            "<answer-from-primary>",
            f"{who} has answered the question you put to them: {answer}",
            detail,
            f"Reply to {question['person_name']}, not to {who} — this is their conversation.",
            "</answer-from-primary>",
        ])
        pending = take_notes(session_id)
        if pending:
            prompt += "\n\n<sent-since-you-last-spoke>\n" + "\n\n---\n\n".join(pending) + "\n</sent-since-you-last-spoke>"
        try:
            reply = strip_thinking_markers(sessions.ask(session_id, prompt) or "")
            if reply:
                self.send(question["channel_slug"], question["channel_key"], reply)
        except Exception as e:
            print(f"[portal] could not resume {session_id}: {e}")

    def _announce(self, person: dict[str, Any], slug: str) -> None:
        if person.get("announced_at"):
            return
        mark_announced(person["key"])
        to = get_default_report_to()
        if not to:
            return
        try:
            self.send(
                to["channel"],
                to["target"],
                f"{person['name']} messaged me on {slug} and I do not know them, so I said no. "
                "Add them in Settings → People if they should get through.",
            )
        except Exception:
            pass

    def _stop_channel(self, channel_id: str) -> None:
        with self._lock:
            live = self._running.pop(channel_id, None)
        if not live:
            return
        try:
            live["stop_event"].set()
            stop_fn = live.get("stop")
            if callable(stop_fn):
                stop_fn()
        except Exception as e:
            print(f"[channel {live['slug']}] stop failed: {e}")

    def _ask(self, channel_id: str, text: str, meta: dict[str, Any]) -> str:
        row = _row(get_db().execute("SELECT * FROM channels WHERE id = ?", (channel_id,)))
        if not row:
            raise RuntimeError("This channel has been removed")

        sender = meta.get("from") if isinstance(meta.get("from"), dict) else None
        sender_id = sender.get("id") if sender and isinstance(sender.get("id"), str) and sender.get("id") else None
        person = (
            seen(person_key(row["slug"], sender_id), sender.get("name") if isinstance(sender.get("name"), str) else "")
            if sender_id
            else None
        )

        if person and person.get("role") == "unknown" and has_primary():
            record_audit({
                "kind": "stranger",
                "reason": f"Turned away on {row['slug']}",
                "subject": text[:200],
                "personKey": person["key"],
            })
            self._announce(person, row["slug"])
            return (
                "I only talk to people I have been introduced to. I have let my primary user know you "
                "got in touch — if they add you, try again."
            )

        if person and person.get("role") == "primary":
            pending = read_answer(text)
            if pending:
                question = pending["question"]
                answer = pending["answer"]
                approves = pending["approves"]
                always = pending["always"]
                asking = find_channel_session(scope_key(question["channel_slug"], question["channel_key"]))
                if approves and question.get("action") and asking:
                    add_grant(nanoid(10), asking["id"], question.get("action_tool") or "bash", question["action"])
                if always and question.get("action"):
                    asker = get_person(question["person_key"])
                    add_tool_rule({
                        "id": nanoid(10),
                        "role": (asker or {}).get("role") or "colleague",
                        "tool": question.get("action_tool") or "bash",
                        "pattern": question["action"],
                        "person_key": question["person_key"],
                        "note": f"Approved for {question['person_name']}",
                    })
                try:
                    suffix = (
                        f"\n\n(Approved: you may now run `{question['action']}` once.)"
                        if approves and question.get("action")
                        else ""
                    )
                    how = self.send(
                        question["channel_slug"],
                        question["channel_key"],
                        f"{primary_name()} says: {answer}{suffix}",
                    )
                except Exception as e:
                    return f"Could not get that back to {question['person_name']}: {e}"
                record_audit({
                    "kind": "answered",
                    "tool": question.get("action_tool") or "",
                    "subject": question.get("action") or question["question"][:200],
                    "reason": (
                        f"Always allowed for {question['person_name']}"
                        if always
                        else f"Approved once for {question['person_name']}"
                        if approves
                        else f"Refused for {question['person_name']}"
                    ),
                    "personKey": question["person_key"],
                    "sessionId": asking["id"] if asking else None,
                })
                record_answer(question["id"], answer)
                if asking:
                    threading.Thread(
                        target=self._resume,
                        args=(asking["id"], question, answer, approves),
                        daemon=True,
                    ).start()
                if approves and question.get("action"):
                    scope = (
                        f"{question['person_name']} may run that from now on — revoke it in Settings → People."
                        if always
                        else "it may run that once."
                    )
                    return (
                        f"Approved — passed to {question['person_name']}, and {scope}"
                        if how == "sent"
                        else f"Approved. {question['person_name']} will see it the next time they write."
                    )
                return (
                    f"Passed on to {question['person_name']}."
                    if how == "sent"
                    else f"Saved for {question['person_name']} — they will see it the next time they write."
                )

        key = meta.get("session") if isinstance(meta.get("session"), str) else ""
        if not key:
            raise ValueError("ask() needs meta.session — the key identifying which conversation this message belongs to")

        session, _ = resolve_channel_session(
            channel_slug=row["slug"],
            key=key,
            title=meta.get("title") if isinstance(meta.get("title"), str) else None,
            executor=EXECUTOR_KIND,
        )

        if person and has_primary():
            settled = lower(session["role"], person["role"])
            if settled != session["role"]:
                get_db().execute("UPDATE sessions SET role = ? WHERE id = ?", (settled, session["id"]))
                sessions.shutdown_session(session["id"])
            sessions.set_speaker(session["id"], person)
            get_db().execute(
                "UPDATE sessions SET last_person_key = ? WHERE id = ?",
                (person["key"], session["id"]),
            )

        with self._lock:
            open_ui = self._pending_ui.get(session["id"])

        if _is_interrupt(text):
            if open_ui:
                with self._lock:
                    self._pending_ui.pop(session["id"], None)
                sessions.respond_ui(session["id"], open_ui["id"], {"cancelled": True})
                return "Cancelled."
            if not sessions.is_busy(session["id"]):
                return "Nothing running."
            sessions.abort(session["id"])
            return "Stopped."

        if open_ui:
            with self._lock:
                self._pending_ui.pop(session["id"], None)
            answer = interpret_answer(open_ui, text)
            if not sessions.respond_ui(session["id"], open_ui["id"], answer or {"cancelled": True}):
                return "That question had already expired."
            return "" if answer else "Cancelled."

        package_reply = meta.get("onReply") if callable(meta.get("onReply")) else None
        wants_progress = bool(row.get("relay_progress"))
        wants_tools = bool(row.get("relay_tools"))
        relaying = bool(package_reply and (wants_progress or wants_tools))

        owed = take_deliveries(session["id"])
        if owed and package_reply:
            package_reply("\n\n".join(owed))

        def on_ui(request: dict[str, Any]) -> None:
            if request.get("cancelled"):
                with self._lock:
                    self._pending_ui.pop(session["id"], None)
                if package_reply:
                    package_reply("That question timed out.")
                return
            question_text = describe_ui(request)
            if not question_text:
                return
            if not package_reply:
                sessions.respond_ui(session["id"], request["id"], {"cancelled": True})
                return
            with self._lock:
                live = self._running.get(row["id"])
                native = live.get("prompt") if live else None
            if callable(native):
                def run_native() -> None:
                    try:
                        res = native(key, {
                            "id": request["id"],
                            "method": request.get("method"),
                            "question": question_text,
                            "options": request.get("options"),
                        })
                        if res:
                            sessions.respond_ui(session["id"], request["id"], res)
                            return
                    except Exception:
                        pass
                    with self._lock:
                        self._pending_ui[session["id"]] = {
                            "id": request["id"],
                            "method": request.get("method"),
                            "options": request.get("options"),
                        }
                    package_reply(question_text)

                threading.Thread(target=run_native, daemon=True).start()
                return
            with self._lock:
                self._pending_ui[session["id"]] = {
                    "id": request["id"],
                    "method": request.get("method"),
                    "options": request.get("options"),
                }
            package_reply(question_text)

        prompt_text = with_instructions(text, row.get("instructions") or "", person, take_notes(session["id"]))
        reply = sessions.ask(
            session["id"],
            prompt_text,
            on_reply=(lambda chunk: package_reply(strip_thinking_markers(chunk))) if relaying and package_reply else None,
            stream_text=wants_progress,
            on_ui=on_ui,
        )
        clean = strip_thinking_markers(reply or "")
        return "\n\n".join([*owed, clean]) if owed and not package_reply else clean

    def summary(self) -> str:
        with self._lock:
            all_live = list(self._running.values())
        if not all_live:
            return "none enabled"
        running_count = sum(1 for c in all_live if c["state"] == "running")
        failed = [c for c in all_live if c["state"] == "error"]
        parts = [f"{running_count} running"]
        if failed:
            parts.append(f"{len(failed)} failed ({', '.join(c['slug'] for c in failed)})")
        return ", ".join(parts)

    def shutdown(self) -> None:
        with self._lock:
            ids = list(self._running.keys())
        for cid in ids:
            self._stop_channel(cid)


channel_supervisor = ChannelSupervisor()
