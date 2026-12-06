"""Skills discovery, editing, toggling, and git import — port of api/skills.ts.

Skills are markdown files (`SKILL.md`) in directories under:
  1. The portal's builtin `skills/` directory (read-only),
  2. The agent's own `<pi_agent_dir>/skills/` directory (editable), and
  3. Any installed package skill directories.

Only skills under the agent directory can be edited, toggled, or deleted here.
A disabled skill is renamed to `SKILL.md.disabled` so pi stops loading it while
keeping everything else in the directory intact.
"""

from __future__ import annotations

import json
import os
import re
import shutil
from typing import Any, Optional

from .httpd import App, error_response
from .pi_settings import pi_agent_dir
from .skills_github import import_from_git, preview_from_git, read_source
from .slug import is_valid_slug, slugify

DISABLED = "SKILL.md.disabled"


def skills_root() -> str:
    root = os.path.join(pi_agent_dir(), "skills")
    os.makedirs(root, exist_ok=True)
    return os.path.abspath(root)


def builtin_skills_dir() -> Optional[str]:
    here = os.path.dirname(os.path.abspath(__file__))
    for candidate in (
        os.path.abspath(os.path.join(here, "..", "skills")),
        os.path.abspath(os.path.join(os.getcwd(), "skills")),
    ):
        if os.path.isdir(candidate):
            return candidate
    return None


def _is_editable(file_path: str) -> bool:
    root = skills_root()
    resolved = os.path.abspath(file_path)
    return resolved.startswith(root + os.sep)


def _safe_skill_dir(name: str) -> Optional[str]:
    """Confine a user-supplied skill directory name strictly under skills_root()."""
    if not isinstance(name, str) or not name or "/" in name or "\\" in name or name in (".", ".."):
        return None
    root = skills_root()
    target = os.path.abspath(os.path.join(root, name))
    if not target.startswith(root + os.sep):
        return None
    return target


def _read_body(file_path: str) -> str:
    try:
        with open(file_path, encoding="utf8") as f:
            return f.read()
    except OSError:
        return ""


def _parse_frontmatter(text: str) -> Optional[dict[str, Any]]:
    """Parse YAML frontmatter from SKILL.md without external dependencies."""
    block = re.match(r"^---\r?\n([\s\S]*?)\r?\n---", text)
    if not block:
        return None
    raw_block = block.group(1)

    def read_str(key: str) -> Optional[str]:
        m = re.search(rf"^{key}\s*:\s*(.*)$", raw_block, re.MULTILINE)
        if not m:
            return None
        val = m.group(1).strip()
        if re.match(r"^[|>][+-]?$", val):
            after = raw_block[m.end():].splitlines()
            lines: list[str] = []
            for nxt in after:
                if not nxt.strip():
                    if lines:
                        lines.append("")
                    continue
                if not re.match(r"^\s", nxt):
                    break
                lines.append(nxt.strip())
            return " ".join(lines).strip()
        if val.startswith('"') and val.endswith('"'):
            try:
                parsed = json.loads(val)
                return str(parsed) if parsed is not None else ""
            except ValueError:
                return val[1:-1]
        return re.sub(r"^'|'$", "", val)

    name = read_str("name")
    description = read_str("description")
    disable_inv = (
        read_str("disable-model-invocation")
        or read_str("disableModelInvocation")
        or ""
    ).lower() in ("true", "yes", "1")
    return {
        "name": name,
        "description": description,
        "disableModelInvocation": disable_inv,
    }


def _scan_dir(root: str, scope: str) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    loaded: list[dict[str, Any]] = []
    diagnostics: list[dict[str, Any]] = []
    if not root or not os.path.isdir(root):
        return loaded, diagnostics

    try:
        entries = sorted(os.listdir(root))
    except OSError:
        return loaded, diagnostics

    for entry in entries:
        if entry.startswith("."):
            continue
        skill_dir = os.path.join(root, entry)
        if not os.path.isdir(skill_dir):
            continue
        if os.path.exists(os.path.join(skill_dir, DISABLED)):
            continue
        skill_file = os.path.join(skill_dir, "SKILL.md")
        if not os.path.isfile(skill_file):
            continue
        content = _read_body(skill_file)
        meta = _parse_frontmatter(content)
        if not meta or not (meta.get("name") or "").strip() or not (meta.get("description") or "").strip():
            diagnostics.append({
                "type": "warning",
                "message": f'Skill "{entry}" is missing required frontmatter (name and description)',
                "path": skill_file,
            })
            continue
        loaded.append({
            "name": meta["name"].strip(),
            "description": meta["description"].strip(),
            "filePath": os.path.abspath(skill_file),
            "baseDir": os.path.abspath(skill_dir),
            "disableModelInvocation": bool(meta.get("disableModelInvocation")),
            "scope": scope,
        })
    return loaded, diagnostics


def _load_skills() -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Discover agent skills and builtin skills, reporting name collisions."""
    skills: list[dict[str, Any]] = []
    diagnostics: list[dict[str, Any]] = []
    seen: dict[str, str] = {}

    sources: list[tuple[Optional[str], str]] = [
        (skills_root(), "agent"),
        (builtin_skills_dir(), "builtin"),
    ]
    for directory, scope in sources:
        if not directory:
            continue
        found, diags = _scan_dir(directory, scope)
        diagnostics.extend(diags)
        for item in found:
            if item["name"] in seen:
                diagnostics.append({
                    "type": "collision",
                    "message": f'Skill "{item["name"]}" is already defined by {seen[item["name"]]}',
                    "path": item["filePath"],
                })
                continue
            seen[item["name"]] = item["filePath"]
            skills.append(item)
    return skills, diagnostics


def _to_api(skill: dict[str, Any]) -> dict[str, Any]:
    file_path = skill["filePath"]
    editable = _is_editable(file_path)
    return {
        "name": skill["name"],
        "description": skill["description"],
        "path": file_path,
        "scope": skill.get("scope", "agent"),
        "editable": editable,
        "manualOnly": bool(skill.get("disableModelInvocation")),
        "broken": False,
        "enabled": True,
        "source": read_source(os.path.dirname(file_path)) if editable else None,
        "content": _read_body(file_path) if editable else "",
    }


def _broken_skills(loaded: list[dict[str, Any]]) -> list[dict[str, Any]]:
    known = {os.path.abspath(s["filePath"]) for s in loaded}
    root = skills_root()
    out: list[dict[str, Any]] = []
    try:
        entries = sorted(os.listdir(root))
    except OSError:
        return out

    for name in entries:
        skill_dir = os.path.join(root, name)
        skill_file = os.path.abspath(os.path.join(skill_dir, "SKILL.md"))
        if os.path.exists(os.path.join(skill_dir, DISABLED)):
            continue
        if not os.path.isfile(skill_file) or skill_file in known:
            continue
        out.append({
            "name": name,
            "description": "",
            "path": skill_file,
            "scope": "agent",
            "editable": True,
            "manualOnly": False,
            "broken": True,
            "enabled": True,
            "source": read_source(skill_dir),
            "content": _read_body(skill_file),
        })
    return out


def _disabled_skills() -> list[dict[str, Any]]:
    root = skills_root()
    out: list[dict[str, Any]] = []
    try:
        entries = sorted(os.listdir(root))
    except OSError:
        return out

    for name in entries:
        skill_dir = os.path.join(root, name)
        disabled_file = os.path.abspath(os.path.join(skill_dir, DISABLED))
        if not os.path.isfile(disabled_file):
            continue
        content = _read_body(disabled_file)
        described = re.search(r"^description\s*:\s*(.+)$", content, re.MULTILINE)
        desc = re.sub(r'^["\']|["\']$', "", described.group(1).strip()) if described else ""
        out.append({
            "name": name,
            "description": desc,
            "path": disabled_file,
            "scope": "agent",
            "editable": True,
            "manualOnly": False,
            "broken": False,
            "enabled": False,
            "source": read_source(skill_dir),
            "content": content,
        })
    return out


def _template(name: str, description: str, body: str) -> str:
    default_body = (
        f"# {name}\n\n"
        "What to do, step by step. The description above is what the model reads\n"
        "when deciding whether this applies, so make it say when to use it."
    )
    return (
        "---\n"
        f"name: {json.dumps(name)}\n"
        f"description: {json.dumps(description)}\n"
        "---\n\n"
        f"{body.strip() or default_body}\n"
    )


def _locate(name: str) -> Optional[dict[str, Any]]:
    skills, _ = _load_skills()
    for skill in skills:
        if skill["name"] == name:
            return {"file": skill["filePath"], "editable": _is_editable(skill["filePath"])}
    safe_dir = _safe_skill_dir(name)
    if not safe_dir:
        return None
    for candidate in ("SKILL.md", DISABLED):
        file_path = os.path.join(safe_dir, candidate)
        if os.path.isfile(file_path):
            return {"file": file_path, "editable": True}
    return None


def skills_routes(app: App) -> None:
    @app.get("/api/skills")
    def skills_get(req):
        try:
            loaded, diagnostics = _load_skills()
            return {
                "root": skills_root(),
                "skills": [*(_to_api(s) for s in loaded), *_broken_skills(loaded), *_disabled_skills()],
                "diagnostics": [
                    {"type": d.get("type"), "message": d.get("message"), "path": d.get("path")}
                    for d in diagnostics
                ],
            }
        except Exception as e:
            return error_response(500, str(e))

    @app.post("/api/skills")
    def skills_post(req):
        body = req.json or {}
        name = body.get("name")
        description = body.get("description")
        if not isinstance(name, str) or not name.strip():
            return error_response(400, "name required")
        if not isinstance(description, str) or not description.strip():
            return error_response(
                400,
                "A description is required — it is what the model reads to decide if the skill applies",
            )
        if "/" in name or "\\" in name or ".." in name:
            return error_response(400, f'"{name}" is not a usable name')
        slug = slugify(name)
        if not is_valid_slug(slug):
            return error_response(400, f'"{name}" is not a usable name')

        skill_dir = _safe_skill_dir(slug)
        if not skill_dir:
            return error_response(400, f'"{name}" is not a usable name')
        if os.path.exists(skill_dir):
            return error_response(409, f'"{slug}" already exists')

        try:
            os.makedirs(skill_dir, exist_ok=True)
            skill_file = os.path.join(skill_dir, "SKILL.md")
            text = _template(slug, description.strip(), body.get("body") if isinstance(body.get("body"), str) else "")
            with open(skill_file, "w", encoding="utf8") as f:
                f.write(text)
            return {"ok": True, "name": slug, "path": skill_file}
        except Exception as e:
            return error_response(500, str(e))

    @app.post("/api/skills/preview-import")
    def skills_preview_import(req):
        spec = (req.json or {}).get("spec")
        if not isinstance(spec, str) or not spec.strip():
            return error_response(400, "spec required")
        try:
            return {"spec": spec.strip(), "found": preview_from_git(spec.strip(), skills_root())}
        except Exception as e:
            return error_response(400, str(e))

    @app.post("/api/skills/import")
    def skills_import(req):
        body = req.json or {}
        spec = body.get("spec")
        if not isinstance(spec, str) or not spec.strip():
            return error_response(400, "spec required")
        try:
            only = body.get("only")
            result = import_from_git(
                spec.strip(),
                skills_root(),
                overwrite=bool(body.get("overwrite")),
                only=[str(x) for x in only] if isinstance(only, list) else None,
            )
            return {"ok": True, **result}
        except Exception as e:
            return error_response(400, str(e))

    @app.post("/api/skills/:name/enabled")
    def skills_enabled(req):
        enabled = (req.json or {}).get("enabled")
        if not isinstance(enabled, bool):
            return error_response(400, "enabled required")
        skill_dir = _safe_skill_dir(req.params["name"])
        if not skill_dir:
            return error_response(400, "Invalid skill name")
        live = os.path.join(skill_dir, "SKILL.md")
        off = os.path.join(skill_dir, DISABLED)
        if not os.path.exists(live) and not os.path.exists(off):
            return error_response(
                404,
                "Not found here — a skill from a package is switched off by removing the package",
            )
        try:
            if enabled and os.path.exists(off):
                os.replace(off, live)
            if not enabled and os.path.exists(live):
                os.replace(live, off)
            return {"ok": True, "enabled": enabled}
        except Exception as e:
            return error_response(500, str(e))

    @app.post("/api/skills/:name/update")
    def skills_update(req):
        skill_dir = _safe_skill_dir(req.params["name"])
        if not skill_dir:
            return error_response(400, "Invalid skill name")
        source = read_source(skill_dir)
        if not source:
            return error_response(400, "That skill was not imported, so there is nothing to update from")
        try:
            result = import_from_git(
                source["spec"],
                skills_root(),
                overwrite=True,
                only=[req.params["name"]],
            )
            return {"ok": True, **result}
        except Exception as e:
            return error_response(400, str(e))

    @app.put("/api/skills/:name")
    def skills_put(req):
        content = (req.json or {}).get("content")
        if not isinstance(content, str):
            return error_response(400, "content required")
        try:
            found = _locate(req.params["name"])
            if not found:
                return error_response(404, "Not found")
            if not found["editable"]:
                return error_response(
                    400,
                    "That skill came from a package — editing it here would be lost on its next update",
                )
            with open(found["file"], "w", encoding="utf8") as f:
                f.write(content if content.endswith("\n") else content + "\n")
            return {"ok": True}
        except Exception as e:
            return error_response(500, str(e))

    @app.delete("/api/skills/:name")
    def skills_delete(req):
        try:
            found = _locate(req.params["name"])
            if not found:
                return {"ok": True}
            if not found["editable"]:
                return error_response(400, "That skill belongs to a package; remove the package")
            target_dir = os.path.dirname(os.path.abspath(found["file"]))
            root = skills_root()
            if not target_dir.startswith(root + os.sep):
                return error_response(400, "Invalid skill path")
            shutil.rmtree(target_dir, ignore_errors=True)
            return {"ok": True}
        except Exception as e:
            return error_response(500, str(e))
