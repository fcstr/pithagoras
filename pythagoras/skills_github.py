"""Importing skills from a git repository — port of skills/github.ts.

A skill is markdown, so this is a shallow clone and a copy — nothing is
executed, unlike a package install. What it *is* is a set of instructions the
agent will follow, which is its own kind of risk: only import from somewhere
you would take instructions from.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import tempfile
from datetime import datetime, timezone
from typing import Callable, Optional

# Written beside SKILL.md so the origin survives a restart.
SOURCE_FILE = ".source.json"


def read_source(skill_dir: str) -> Optional[dict]:
    try:
        with open(os.path.join(skill_dir, SOURCE_FILE), encoding="utf8") as handle:
            return json.load(handle)
    except Exception:
        return None


def parse_spec(input: str) -> dict:  # noqa: A002 - TS name
    """Work out what to clone.

    Accepts what someone would actually paste: a shorthand, a repository URL,
    or the URL of a subdirectory copied straight from the browser's address
    bar — which carries `/tree/<branch>/<path>` and has to be taken apart.
    """
    spec = re.sub(r"\.git$", "", input.strip())

    # https://github.com/user/repo/tree/main/skills/foo
    tree = re.match(
        r"^https?://(?:www\.)?github\.com/([^/]+)/([^/]+)/tree/([^/]+)(?:/(.*))?$", spec
    )
    if tree:
        return {
            "url": f"https://github.com/{tree[1]}/{tree[2]}.git",
            "ref": tree[3],
            "subpath": tree[4] or None,
        }

    # Any other URL: clone as given.
    if re.match(r"^(https?://|git@|ssh://|git://)", spec):
        url, _, ref = spec.partition("#")
        return {"url": url if url.endswith(".git") else url + ".git", "ref": ref or None}

    # user/repo, user/repo#branch, user/repo/sub/dir
    shorthand = re.match(r"^([\w.-]+)/([\w.-]+)(?:/(.*?))?(?:#(.+))?$", spec)
    if shorthand:
        return {
            "url": f"https://github.com/{shorthand[1]}/{shorthand[2]}.git",
            "ref": shorthand[4] or None,
            "subpath": shorthand[3] or None,
        }

    raise Exception(f'Cannot tell what "{input}" points at. Try "user/repo" or a GitHub URL.')


def _find_skill_dirs(root: str, depth: int = 0) -> list[str]:
    """Directories holding a SKILL.md, found without descending into one."""
    if depth > 4:
        return []
    if os.path.exists(os.path.join(root, "SKILL.md")):
        return [root]
    out: list[str] = []
    try:
        entries = os.listdir(root)
    except OSError:
        return out
    for name in entries:
        if name.startswith(".") or name == "node_modules":
            continue
        full = os.path.join(root, name)
        if os.path.isdir(full):
            out.extend(_find_skill_dirs(full, depth + 1))
    return out


def _frontmatter(file: str) -> dict:
    """Just enough frontmatter to describe a skill before importing it."""
    try:
        with open(file, encoding="utf8") as handle:
            text = handle.read()
    except OSError:
        return {}
    block = re.match(r"^---\r?\n([\s\S]*?)\r?\n---", text)
    if not block:
        return {}

    def read(key: str) -> Optional[str]:
        line = re.search(rf"^{key}\s*:\s*(.*)$", block[1], re.MULTILINE)
        if not line:
            return None
        raw = line[1].strip()

        # A block scalar — "description: |-" with the text indented
        # underneath. Common in longer descriptions, and reading only the
        # marker showed "|-" where the description should be.
        if re.match(r"^[|>][+-]?$", raw):
            after = block[1][line.end():].splitlines()
            body: list[str] = []
            for nxt in after:
                if not nxt.strip():
                    if body:
                        body.append("")
                    continue
                if not re.match(r"^\s", nxt):
                    break  # dedented: the block ended
                body.append(nxt.strip())
            # Folded scalars join with spaces; literal ones keep their line
            # breaks, but a description is shown as one line either way.
            return " ".join(body).strip()

        # Quoted values are the common case now, since a description contains
        # colons; unquoted ones still have to work for hand-written skills.
        if raw.startswith('"') and raw.endswith('"'):
            try:
                return json.loads(raw)
            except ValueError:
                return raw[1:-1]
        return re.sub(r"^'|'$", "", raw)

    return {"name": read("name"), "description": read("description")}


def _with_clone(spec: str, use: Callable[[dict], object]) -> object:
    """Clone into a temporary directory, hand over what is inside, clean up."""
    parsed = parse_spec(spec)
    tmp = tempfile.mkdtemp(prefix="pythagoras-skill-")
    try:
        args = ["git", "clone", "--depth", "1", "--quiet"]
        if parsed.get("ref"):
            args += ["--branch", parsed["ref"]]
        args += [parsed["url"], tmp]
        try:
            subprocess.run(args, timeout=120, capture_output=True, check=True)
        except subprocess.CalledProcessError as error:
            detail = (error.stderr or b"").decode("utf8", "replace").strip()
            raise Exception(" ".join(detail.split("\n")[-2:]) or f'Could not clone {parsed["url"]}')
        except subprocess.TimeoutExpired:
            raise Exception(f'Could not clone {parsed["url"]}')

        base = os.path.join(tmp, parsed["subpath"]) if parsed.get("subpath") else tmp
        if not os.path.exists(base):
            raise Exception(f'"{parsed["subpath"]}" is not in that repository')

        found = _find_skill_dirs(base)
        if not found:
            raise Exception("No SKILL.md found there — a skill is a directory containing one")
        return use({"base": base, "found": found, **parsed})
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def preview_from_git(spec: str, dest_root: str) -> list[dict]:
    """Clone and report what is in there, without installing anything."""

    def describe(ctx: dict) -> list[dict]:
        out = []
        for directory in ctx["found"]:
            meta = _frontmatter(os.path.join(directory, "SKILL.md"))
            name = (meta.get("name") or "").strip() or os.path.basename(directory)
            out.append(
                {
                    "name": name,
                    "description": (meta.get("description") or "").strip(),
                    "installed": os.path.exists(os.path.join(dest_root, name)),
                    "from": os.path.relpath(directory, ctx["base"]),
                }
            )
        return out

    return _with_clone(spec, describe)  # type: ignore[return-value]


def import_from_git(
    spec: str, dest_root: str, overwrite: bool = False, only: Optional[list[str]] = None
) -> dict:
    """Copy the skills found into `dest_root`.

    Existing ones are skipped rather than overwritten unless asked — an import
    that silently replaced something you had edited would be a bad surprise.
    """

    def copy(ctx: dict) -> dict:
        result = {"imported": [], "skipped": []}
        wanted = set(only) if only else None
        for directory in ctx["found"]:
            meta = _frontmatter(os.path.join(directory, "SKILL.md"))
            name = (meta.get("name") or "").strip() or os.path.basename(directory)
            if wanted and name not in wanted:
                continue
            dest = os.path.join(dest_root, name)

            if os.path.exists(dest) and not overwrite:
                result["skipped"].append({"name": name, "reason": "already installed"})
                continue
            if os.path.exists(dest):
                shutil.rmtree(dest, ignore_errors=True)

            # The repository's own git metadata must not come along.
            shutil.copytree(directory, dest, ignore=shutil.ignore_patterns(".git"))

            relative = os.path.relpath(directory, ctx["base"])
            subpath = ctx.get("subpath")
            source = {
                "spec": spec,
                "url": ctx["url"],
                "ref": ctx.get("ref"),
                "subpath": (
                    "/".join(part for part in (subpath, relative) if part and part != ".")
                    or None
                ),
                "importedAt": datetime.now(timezone.utc)
                .isoformat(timespec="milliseconds")
                .replace("+00:00", "Z"),
            }
            with open(os.path.join(dest, SOURCE_FILE), "w", encoding="utf8") as handle:
                handle.write(json.dumps(source, indent=2) + "\n")
            result["imported"].append(name)
        return result

    return _with_clone(spec, copy)  # type: ignore[return-value]
