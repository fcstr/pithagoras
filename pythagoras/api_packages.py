"""pi packages — port of api/packages.ts.

pi packages (extensions, skills, prompts, themes) are managed by the pi CLI
rather than the RPC protocol, so these shell out.

They install under $HOME/.pi/agent, which the image points at a persistent
volume — otherwise every rebuild would silently wipe installed packages.
"""

from __future__ import annotations

import json
import os
import re
import subprocess

from .executors import resolve_pi_bin
from .httpd import App, error_response
from .pi_settings import pi_settings_path


def _pi(args: list[str]) -> tuple[str, str]:
    try:
        result = subprocess.run(
            [resolve_pi_bin(), *args], timeout=120, capture_output=True, text=True, check=True
        )
        return result.stdout, result.stderr
    except subprocess.CalledProcessError as error:
        raise Exception((error.stderr or error.stdout or str(error)).strip())
    except (subprocess.TimeoutExpired, OSError) as error:
        raise Exception(str(error))


# A package spec is passed to the CLI as a single argument (never a shell
# string), but keep it to shapes pi documents so typos fail fast and nothing
# odd reaches the process.
SPEC_RE = re.compile(r"^(npm:|git:|https://|\.{0,2}/)[\w@./:+-]+$")


def packages_routes(app: App) -> None:
    @app.get("/api/packages")
    def packages_get(req):
        try:
            stdout, _ = _pi(["list"])
            return {"output": stdout.strip()}
        except Exception as error:
            if "No such file or directory" in str(error):
                return {"output": ""}
            return error_response(500, str(error))

    @app.post("/api/packages")
    def packages_post(req):
        spec = (req.json or {}).get("spec")
        if not isinstance(spec, str) or not SPEC_RE.match(spec):
            return error_response(
                400,
                "Spec must look like npm:pkg@1.0.0, git:github.com/user/repo, https://…, or a path",
            )
        try:
            stdout, stderr = _pi(["install", spec])
            return {"ok": True, "output": (stdout + stderr).strip()}
        except Exception as error:
            return error_response(500, str(error))

    @app.delete("/api/packages")
    def packages_delete(req):
        spec = (req.json or {}).get("spec")
        if not isinstance(spec, str) or not SPEC_RE.match(spec):
            return error_response(400, "Invalid package spec")
        try:
            stdout, stderr = _pi(["remove", spec])
            return {"ok": True, "output": (stdout + stderr).strip()}
        except Exception as error:
            return error_response(500, str(error))

    @app.post("/api/packages/update")
    def packages_update(req):
        try:
            stdout, stderr = _pi(["update", "--all"])
            return {"ok": True, "output": (stdout + stderr).strip()}
        except Exception as error:
            return error_response(500, str(error))

    @app.get("/api/pi-settings")
    def pi_settings_get(req):
        """Raw pi settings file.

        Extensions configure themselves through settings.json and pi exposes no
        schema for that over RPC, so the honest option is to let you edit the
        file directly rather than pretend to generate a form for it.
        """
        file = pi_settings_path()
        try:
            content = open(file, encoding="utf8").read() if os.path.exists(file) else "{}\n"
            return {"path": file, "content": content}
        except OSError as error:
            return error_response(500, str(error))

    @app.put("/api/pi-settings")
    def pi_settings_put(req):
        content = (req.json or {}).get("content")
        if not isinstance(content, str):
            return error_response(400, "content required")
        # Refuse to write anything pi could not parse — a broken settings.json
        # stops every future session from starting.
        try:
            json.loads(content)
        except ValueError as error:
            return error_response(400, f"Not valid JSON: {error}")
        file = pi_settings_path()
        try:
            os.makedirs(os.path.dirname(file), exist_ok=True)
            with open(file, "w", encoding="utf8") as handle:
                handle.write(content)
            return {"ok": True, "path": file, "note": "Applies to newly started sessions"}
        except OSError as error:
            return error_response(500, str(error))
