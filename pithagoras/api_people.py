"""The roster — port of api/people.ts.

Everyone who has ever spoken to the agent, including the ones it turned away
— that is the point. A stranger's id is recorded so you can promote them from
a list, rather than having to go and find their id on the platform.
"""

from __future__ import annotations

import re

from .db import (
    add_tool_rule,
    delete_tool_rule,
    get_db,
    list_audit,
    list_tool_rules,
)
from .httpd import App, error_response
from .live_events import nanoid
from .people import forget_person, get_person, list_people, set_role

ROLES = ("primary", "colleague", "guest", "unknown")


def people_routes(app: App) -> None:
    @app.get("/api/people")
    def people_get(req):
        return {"people": list_people()}

    @app.patch("/api/people/:key")
    def people_patch(req):
        key = req.params["key"]
        if not get_person(key):
            return error_response(404, "Not found")

        body = req.json or {}
        role, name, notes = body.get("role"), body.get("name"), body.get("notes")
        if role is not None and role not in ROLES:
            return error_response(400, f'Role must be one of {", ".join(ROLES)}')
        db = get_db()
        # One primary. Promoting somebody demotes whoever held it, rather than
        # leaving two people the agent treats as its owner.
        if role == "primary":
            db.execute(
                "UPDATE people SET role = 'colleague' WHERE role = 'primary' AND key != ?",
                (key,),
            )
        if isinstance(notes, str):
            db.execute("UPDATE people SET notes = ? WHERE key = ?", (notes.strip(), key))
        if role:
            set_role(key, role, name if isinstance(name, str) else None)
        elif isinstance(name, str) and name.strip():
            db.execute("UPDATE people SET name = ? WHERE key = ?", (name.strip(), key))
        return {"person": get_person(key)}

    @app.get("/api/audit")
    def audit_get(req):
        """What the guard has been deciding.

        Names are joined in rather than stored, so renaming somebody in the
        roster renames them through the history too — the log records who, not
        what they were called that week.
        """
        try:
            limit = min(int(req.query.get("limit") or 200), 1000)
        except ValueError:
            limit = 200
        names = {p["key"]: p["name"] for p in list_people()}
        return {
            "entries": [
                {
                    **entry,
                    "person_name": (
                        names.get(entry["person_key"], entry["person_key"])
                        if entry.get("person_key")
                        else None
                    ),
                }
                for entry in list_audit(limit)
            ]
        }

    @app.get("/api/tool-rules")
    def tool_rules_get(req):
        """Exceptions: what a non-primary role is allowed to run despite the default."""
        # Names come from the roster: a rule showing a raw key is a rule
        # nobody can decide about.
        names = {p["key"]: p["name"] for p in list_people()}
        return {
            "rules": [
                {
                    **rule,
                    "person_name": (
                        names.get(rule["person_key"], rule["person_key"])
                        if rule.get("person_key")
                        else None
                    ),
                }
                for rule in list_tool_rules()
            ]
        }

    @app.post("/api/tool-rules")
    def tool_rules_post(req):
        body = req.json or {}
        role, tool, pattern, note = (
            body.get("role"),
            body.get("tool"),
            body.get("pattern"),
            body.get("note"),
        )
        if role not in ("colleague", "guest", "all"):
            return error_response(400, "Role must be colleague, guest or all")
        if not isinstance(tool, str) or not re.match(r"^[a-z_][a-z0-9_]*$", tool, re.IGNORECASE):
            return error_response(400, "Tool must be a tool name, e.g. bash")
        if not isinstance(pattern, str) or not pattern.strip():
            return error_response(400, "A pattern is required")
        # A bare "*" is not a rule, it is switching the whole thing off by
        # accident.
        if pattern.strip() == "*":
            return error_response(
                400,
                "That allows everything — write the command you mean, with * only where it varies",
            )
        add_tool_rule(
            {
                "id": nanoid(10),
                "role": role,
                "tool": tool,
                "pattern": pattern.strip(),
                "note": note.strip() if isinstance(note, str) else "",
                "person_key": body.get("personKey") if isinstance(body.get("personKey"), str) else None,
            }
        )
        return {"rules": list_tool_rules()}

    @app.delete("/api/tool-rules/:id")
    def tool_rules_delete(req):
        delete_tool_rule(req.params["id"])
        return {"rules": list_tool_rules()}

    @app.delete("/api/people/:key")
    def people_delete(req):
        """Forgetting somebody is not the same as blocking them: the next
        message makes them unknown again, which is refused and announced.
        Blocking is what "unknown" already does.
        """
        forget_person(req.params["key"])
        return {"ok": True}
