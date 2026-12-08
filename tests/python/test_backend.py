"""End-to-end and unit tests for the Pythagoras Python backend."""

from __future__ import annotations

import http.client
import json
import os
import shutil
import tempfile
import threading
import unittest

# Configure isolated temp directories BEFORE importing pythagoras modules
# because db.py / auth.py / app.py read several env vars at import time.
_TMP_ROOT = tempfile.mkdtemp(prefix="pythagoras-test-")
os.environ["DATA_DIR"] = os.path.join(_TMP_ROOT, "data")
os.environ["WORKSPACE_ROOT"] = os.path.join(_TMP_ROOT, "workspaces")
os.environ["AGENT_HOME"] = os.path.join(_TMP_ROOT, "agent-home")
os.environ["PI_CODING_AGENT_DIR"] = os.path.join(_TMP_ROOT, "pi-agent")
os.environ["CHANNELS_DIR"] = os.path.join(_TMP_ROOT, "channels")
os.environ["PORTAL_PASSWORD"] = "test-secret-pass"
os.environ["PORTAL_SECRET"] = "test-signing-key-1234567890"
os.environ["HOME"] = os.path.join(_TMP_ROOT, "home")
os.makedirs(os.environ["HOME"], exist_ok=True)

from pythagoras.app import build_app  # noqa: E402
from pythagoras.channel_supervisor import channel_supervisor  # noqa: E402
from pythagoras.httpd import make_server  # noqa: E402


class BackendApiTestCase(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.app = build_app()
        cls.server = make_server(cls.app, 0, "127.0.0.1")
        cls.port = cls.server.server_address[1]
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()

    @classmethod
    def tearDownClass(cls) -> None:
        channel_supervisor.shutdown()
        cls.server.shutdown()
        cls.server.server_close()
        shutil.rmtree(_TMP_ROOT, ignore_errors=True)

    def _request(
        self,
        method: str,
        path: str,
        body: dict | None = None,
        headers: dict[str, str] | None = None,
    ) -> tuple[int, dict[str, str], dict | str]:
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        hdrs = dict(headers or {})
        raw_body = None
        if body is not None:
            raw_body = json.dumps(body).encode("utf-8")
            hdrs.setdefault("Content-Type", "application/json")
        conn.request(method, path, body=raw_body, headers=hdrs)
        resp = conn.getresponse()
        data = resp.read().decode("utf-8", errors="replace")
        resp_headers = {k.lower(): v for k, v in resp.getheaders()}
        conn.close()
        try:
            parsed = json.loads(data) if data else {}
        except ValueError:
            parsed = data
        return resp.status, resp_headers, parsed

    def _login_cookie(self, extra_headers: dict[str, str] | None = None) -> tuple[str, str]:
        status, headers, payload = self._request(
            "POST",
            "/api/auth/login",
            {"password": "test-secret-pass"},
            headers=extra_headers,
        )
        self.assertEqual(status, 200, f"login failed: {payload}")
        set_cookie = headers.get("set-cookie", "")
        cookie_pair = set_cookie.split(";", 1)[0]
        return cookie_pair, set_cookie

    def test_01_auth_and_cookies_and_csrf(self) -> None:
        # Unauthenticated status check
        status, _, payload = self._request("GET", "/api/auth/status")
        self.assertEqual(status, 200)
        self.assertTrue(payload["authRequired"])
        self.assertFalse(payload["authed"])

        # Protected endpoint rejects unauthenticated requests
        status, _, _ = self._request("GET", "/api/sessions")
        self.assertEqual(status, 401)

        # Wrong password rejected
        status, _, _ = self._request("POST", "/api/auth/login", {"password": "wrong"})
        self.assertEqual(status, 401)

        # HTTP localhost login sets SameSite=Lax without Secure
        cookie, raw_cookie = self._login_cookie()
        self.assertIn("HttpOnly", raw_cookie)
        self.assertIn("SameSite=Lax", raw_cookie)
        self.assertNotIn("Secure", raw_cookie)

        # HTTPS proxy login (iframe preview) sets SameSite=None; Secure; Partitioned
        _, https_cookie = self._login_cookie({"X-Forwarded-Proto": "https"})
        self.assertIn("SameSite=None", https_cookie)
        self.assertIn("Secure", https_cookie)
        self.assertIn("Partitioned", https_cookie)

        # Authenticated GET succeeds
        status, _, payload = self._request("GET", "/api/auth/status", headers={"Cookie": cookie})
        self.assertEqual(status, 200)
        self.assertTrue(payload["authed"])

        # Cross-origin cookie-authenticated mutation is rejected (CSRF protection)
        status, _, _ = self._request(
            "POST",
            "/api/workspaces",
            {"name": "evil-ws"},
            headers={"Cookie": cookie, "Origin": "https://evil.example.com"},
        )
        self.assertEqual(status, 403)

        # Sec-Fetch-Site: cross-site is always rejected
        status, _, _ = self._request(
            "POST",
            "/api/workspaces",
            {"name": "evil-ws-2"},
            headers={"Cookie": cookie, "Sec-Fetch-Site": "cross-site"},
        )
        self.assertEqual(status, 403)

        # Reverse-proxy same-origin request (Origin differs from localhost Host, Sec-Fetch-Site: same-origin) succeeds
        status, _, proxy_ws = self._request(
            "POST",
            "/api/workspaces",
            {"name": "proxy-ws"},
            headers={
                "Cookie": cookie,
                "Origin": "https://preview.example.run.app",
                "Sec-Fetch-Site": "same-origin",
            },
        )
        self.assertEqual(status, 200, proxy_ws)

    def test_02_workspaces_sessions_canvases(self) -> None:
        cookie, _ = self._login_cookie()
        auth = {"Cookie": cookie}

        # Create workspace
        status, _, ws = self._request("POST", "/api/workspaces", {"name": "alpha"}, headers=auth)
        self.assertEqual(status, 200, ws)
        self.assertEqual(ws["name"], "alpha")

        # Reject path traversal in workspace name
        status, _, _ = self._request("POST", "/api/workspaces", {"name": "../escape"}, headers=auth)
        self.assertEqual(status, 400)

        # List workspaces
        status, _, data = self._request("GET", "/api/workspaces", headers=auth)
        self.assertEqual(status, 200)
        self.assertTrue(any(w["name"] == "alpha" for w in data["workspaces"]))

        # Create session
        status, _, sess = self._request(
            "POST",
            "/api/sessions",
            {"workspace": ws["path"], "title": "First task"},
            headers=auth,
        )
        self.assertEqual(status, 200, sess)
        sid = sess["id"]

        # Pin and rename session
        status, _, updated = self._request(
            "PATCH",
            f"/api/sessions/{sid}",
            {"pinned": True, "title": "Renamed task"},
            headers=auth,
        )
        self.assertEqual(status, 200)
        self.assertEqual(updated["title"], "Renamed task")
        self.assertEqual(updated["pinned"], 1)

        # Canvas create, read, update
        status, _, canvas = self._request(
            "POST",
            f"/api/sessions/{sid}/canvases",
            {"title": "Notes", "content": "hello"},
            headers=auth,
        )
        self.assertEqual(status, 200, canvas)
        cid = canvas["id"]

        status, _, canvas_upd = self._request(
            "PUT",
            f"/api/sessions/{sid}/canvases/{cid}",
            {"title": "Notes", "content": "hello world", "revision": canvas["revision"]},
            headers=auth,
        )
        self.assertEqual(status, 200, canvas_upd)
        self.assertEqual(canvas_upd["content"], "hello world")

        # Session commands and models endpoints fall back cleanly without 500 when pi binary is absent
        status, _, cmds = self._request("GET", f"/api/sessions/{sid}/commands", headers=auth)
        self.assertEqual(status, 200, cmds)
        self.assertTrue(any(c["name"] == "compact" for c in cmds["commands"]))

        status, _, models = self._request("GET", f"/api/sessions/{sid}/models", headers=auth)
        self.assertEqual(status, 200, models)
        self.assertIn("models", models)

        # Cleanup session
        status, _, _ = self._request("DELETE", f"/api/sessions/{sid}", headers=auth)
        self.assertEqual(status, 200)

    def test_03_skills_api(self) -> None:
        cookie, _ = self._login_cookie()
        auth = {"Cookie": cookie}

        # Built-in skill-creator should be discovered
        status, _, data = self._request("GET", "/api/skills", headers=auth)
        self.assertEqual(status, 200, data)
        names = [s["name"] for s in data["skills"]]
        self.assertIn("skill-creator", names)

        # Create a custom skill
        status, _, created = self._request(
            "POST",
            "/api/skills",
            {
                "name": "my-demo-skill",
                "description": "A demo skill for unit testing",
                "body": "Follow these instructions carefully.",
            },
            headers=auth,
        )
        self.assertEqual(status, 200, created)
        self.assertTrue(created["ok"])
        self.assertEqual(created["name"], "my-demo-skill")

        # Reject invalid/traversal skill names
        status, _, _ = self._request(
            "POST",
            "/api/skills",
            {"name": "../bad", "description": "nope"},
            headers=auth,
        )
        self.assertEqual(status, 400)

        # Disable and re-enable the skill
        status, _, toggled = self._request(
            "POST",
            "/api/skills/my-demo-skill/enabled",
            {"enabled": False},
            headers=auth,
        )
        self.assertEqual(status, 200, toggled)
        self.assertFalse(toggled["enabled"])

        status, _, toggled = self._request(
            "POST",
            "/api/skills/my-demo-skill/enabled",
            {"enabled": True},
            headers=auth,
        )
        self.assertEqual(status, 200, toggled)
        self.assertTrue(toggled["enabled"])

        # Edit skill body
        status, _, edited = self._request(
            "PUT",
            "/api/skills/my-demo-skill",
            {"content": "---\nname: my-demo-skill\ndescription: Updated desc\n---\n\nUpdated body.\n"},
            headers=auth,
        )
        self.assertEqual(status, 200, edited)
        self.assertTrue(edited["ok"])

        status, _, listed = self._request("GET", "/api/skills", headers=auth)
        self.assertEqual(status, 200)
        matched = [s for s in listed["skills"] if s["name"] == "my-demo-skill"]
        self.assertEqual(len(matched), 1)
        self.assertEqual(matched[0]["description"], "Updated desc")

        # Delete custom skill
        status, _, deleted = self._request("DELETE", "/api/skills/my-demo-skill", headers=auth)
        self.assertEqual(status, 200, deleted)
        self.assertTrue(deleted["ok"])

    def test_04_channels_api_and_secret_redaction(self) -> None:
        cookie, _ = self._login_cookie()
        auth = {"Cookie": cookie}

        # Discover built-in channel kinds
        status, _, data = self._request("GET", "/api/channels", headers=auth)
        self.assertEqual(status, 200, data)
        kinds = {k["id"] for k in data["kinds"]}
        self.assertTrue({"discord", "slack", "telegram", "webhook"}.issubset(kinds), kinds)

        # Create webhook channel (disabled so no port bind side-effect) with a secret
        status, _, ch = self._request(
            "POST",
            "/api/channels",
            {
                "kind": "webhook",
                "name": "Test Hook",
                "enabled": False,
                "config": {"port": 0, "secret": "super-secret-token"},
            },
            headers=auth,
        )
        self.assertEqual(status, 200, ch)
        self.assertEqual(ch["slug"], "test-hook")
        # Secret must NOT be returned in config; only its key appears in secretsSet
        self.assertNotIn("secret", ch["config"])
        self.assertIn("secret", ch["secretsSet"])

        # Partial update without touching secret preserves it
        status, _, ch2 = self._request(
            "PATCH",
            f"/api/channels/{ch['id']}",
            {"name": "Renamed Hook", "config": {"port": 4999}},
            headers=auth,
        )
        self.assertEqual(status, 200, ch2)
        self.assertEqual(ch2["name"], "Renamed Hook")
        self.assertNotIn("secret", ch2["config"])
        self.assertIn("secret", ch2["secretsSet"])

        # Delete channel
        status, _, deleted = self._request("DELETE", f"/api/channels/{ch['id']}", headers=auth)
        self.assertEqual(status, 200, deleted)
        self.assertTrue(deleted["ok"])

    def test_05_routines_people_settings_and_subsystems(self) -> None:
        cookie, _ = self._login_cookie()
        auth = {"Cookie": cookie}

        for endpoint in (
            "/api/routines",
            "/api/routines/report-targets",
            "/api/people",
            "/api/settings",
            "/api/mcp",
            "/api/extensions",
            "/api/packages",
            "/api/browser",
            "/api/voice",
            "/api/voice/presets",
            "/api/pi-settings",
            "/api/agent/sessions",
        ):
            status, _, payload = self._request("GET", endpoint, headers=auth)
            self.assertEqual(status, 200, f"{endpoint} returned {status}: {payload}")

        # Create & delete a routine
        status, _, routine = self._request(
            "POST",
            "/api/routines",
            {
                "name": "Morning Digest",
                "schedule": "0 9 * * *",
                "instructions": "Summarize recent changes",
            },
            headers=auth,
        )
        self.assertEqual(status, 200, routine)
        self.assertEqual(routine["slug"], "morning-digest")

        status, _, _ = self._request("DELETE", f"/api/routines/{routine['id']}", headers=auth)
        self.assertEqual(status, 200)

    def test_06_gemini_provider_key_detection(self) -> None:
        from pythagoras.executors import (
            has_real_gemini_key,
            has_real_openrouter_key,
            resolve_gemini_key,
        )

        # Placeholder GEMINI_API_KEY + Google key pasted into OPENROUTER_API_KEY
        env1 = {
            "GEMINI_API_KEY": "MY_GEMINI_API_KEY",
            "OPENROUTER_API_KEY": "AQ.example-google-key-1234567890",
        }
        self.assertTrue(has_real_gemini_key(env1))
        self.assertFalse(has_real_openrouter_key(env1))
        self.assertEqual(resolve_gemini_key(env1), "AQ.example-google-key-1234567890")

        # Real GEMINI_API_KEY + real OpenRouter key
        env2 = {
            "GEMINI_API_KEY": "AIzaSyExampleKey1234567890",
            "OPENROUTER_API_KEY": "sk-or-v1-real-openrouter-key",
        }
        self.assertTrue(has_real_gemini_key(env2))
        self.assertTrue(has_real_openrouter_key(env2))
        self.assertEqual(resolve_gemini_key(env2), "AIzaSyExampleKey1234567890")


if __name__ == "__main__":
    unittest.main()
