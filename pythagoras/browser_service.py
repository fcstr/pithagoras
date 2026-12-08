"""The agent's browser, as something the portal installs — port of
extensions/browser-service.ts.

It used to be a service in docker-compose.yml, which meant everyone who never
wanted a browser still had it in their file, still had to know why it was
there, and — for a while — could not start the portal without setting its
password. Installed from the UI instead: nothing exists until somebody asks,
and removing it leaves no trace but the profile.
"""

from __future__ import annotations

import json
import os
import secrets
import threading
import urllib.request

from . import browser_local as local
from .db import get_db, get_stored_settings
from .docker_sock import container_state, docker_available, image_present, pull_image, request

IMAGE = "lscr.io/linuxserver/chromium:latest"
CONTAINER = "pythagoras-browser"
# The name compose used, so an existing profile — and its logins — carries over.
VOLUME = os.environ.get("BROWSER_VOLUME", "pythagoras_browser-profile")


def config() -> dict:
    """Settings first, environment second.

    The environment is how the compose version was configured, and a deployment
    upgrading from it should not have to retype anything.
    """
    stored = get_stored_settings()
    return {
        "user": stored.get("browser_user") or os.environ.get("BROWSER_USER") or "agent",
        "password": stored.get("browser_password") or os.environ.get("BROWSER_PASSWORD") or "",
        "port": stored.get("browser_port") or os.environ.get("BROWSER_PORT") or "3010",
        "httpsPort": stored.get("browser_https_port") or os.environ.get("BROWSER_HTTPS_PORT") or "3011",
    }


def save_config(patch: dict) -> dict:
    upsert = (
        "INSERT INTO settings (key, value) VALUES (?, ?) "
        "ON CONFLICT(key) DO UPDATE SET value = excluded.value"
    )
    mapping = {
        "user": "browser_user",
        "password": "browser_password",
        "port": "browser_port",
        "httpsPort": "browser_https_port",
    }
    for key, value in patch.items():
        setting = mapping.get(key)
        if setting and isinstance(value, str) and value:
            get_db().execute(upsert, (setting, value))
    return config()


# Progress of a pull in flight, so a multi-gigabyte download is not silence.
_pulling = {"active": False, "line": "", "error": None}
_pull_lock = threading.Lock()


def pull_state() -> dict:
    with _pull_lock:
        return dict(_pulling)


def _external() -> bool:
    return os.environ.get("BROWSER_EXTERNAL") == "true"


def _external_running() -> bool:
    url = os.environ.get("BROWSER_CDP_URL", "http://127.0.0.1:9222")
    try:
        with urllib.request.urlopen(url + "/json/version", timeout=4) as response:
            return isinstance(json.loads(response.read()).get("Browser"), str)
    except Exception:
        # An externally managed browser can be stopped independently.
        return False


def status() -> dict:
    """Which of the two ways this deployment can run a browser.

    Docker first where it is available: a container costs nothing to anyone who
    does not install it, and gives a real headful browser whatever the host
    looks like. A local Chrome is the fallback for deployments with no socket,
    and uses what is already on the machine rather than adding to the image.
    """
    if _external():
        return {
            "available": False,
            "mode": "external",
            "image": True,
            "container": "running" if _external_running() else "stopped",
            "pulling": pull_state(),
        }
    if not docker_available():
        local_status = local.status()
        return {
            "available": local_status["available"],
            "mode": "local",
            "image": local_status["available"],
            "container": (
                "running"
                if local_status["running"]
                else "stopped" if local_status["available"] else "unavailable"
            ),
            "binary": local_status["binary"],
            "headless": local_status["headless"],
            "pulling": pull_state(),
        }
    image = image_present(IMAGE)
    state = container_state(CONTAINER)
    return {
        "available": True,
        "mode": "docker",
        "image": image,
        "container": (
            "absent" if not state["exists"] else "running" if state["running"] else "stopped"
        ),
        "pulling": pull_state(),
    }


def _spec(cfg: dict) -> dict:
    """The container, as validated by hand before any of this was automated.

    seccomp:unconfined is chromium's own sandbox needing room; the alternative
    is --no-sandbox, which is worse. Host networking is what puts the debugging
    port on the same loopback as the portal without publishing it anywhere.
    """
    return {
        "Image": IMAGE,
        "Env": [
            "PUID=0",
            "PGID=0",
            f'TZ={os.environ.get("TZ", "Etc/UTC")}',
            f'CUSTOM_USER={cfg["user"]}',
            f'PASSWORD={cfg["password"]}',
            f'CUSTOM_PORT={cfg["port"]}',
            f'CUSTOM_HTTPS_PORT={cfg["httpsPort"]}',
            "CHROME_CLI=--remote-debugging-port=9222",
            # The image restarts the app when it exits; without this, closing
            # the window leaves a healthy container with no browser in it.
            "RESTART_APP=true",
        ],
        "HostConfig": {
            "NetworkMode": "host",
            "SecurityOpt": ["seccomp=unconfined"],
            "ShmSize": 1024 * 1024 * 1024,
            "RestartPolicy": {"Name": "unless-stopped"},
            "Binds": [f"{VOLUME}:/config"],
        },
    }


def install() -> None:
    if _external():
        raise Exception("This browser is managed outside the portal")
    # Nothing to install without Docker: the local runner uses a browser that
    # is already there, so installing is just starting it.
    if not docker_available():
        return local.start()

    cfg = config()
    if not cfg["password"]:
        # Refused rather than defaulted: an unauthenticated browser holding
        # live logins is the one outcome worth failing over.
        raise Exception(
            "Set a password before installing — it guards a browser holding live logins"
        )

    if not image_present(IMAGE):
        with _pull_lock:
            _pulling.update(active=True, line="starting", error=None)
        try:
            pull_image(IMAGE, lambda line: _pulling.update(active=True, line=line))
            with _pull_lock:
                _pulling.update(active=False, line="done")
        except Exception as error:
            with _pull_lock:
                _pulling.update(active=False, line="", error=str(error))
            raise

    request("POST", "/volumes/create", {"Name": VOLUME})

    existing = container_state(CONTAINER)
    if existing["exists"]:
        remove()

    status_code, body = request("POST", f"/containers/create?name={CONTAINER}", _spec(cfg))
    if status_code >= 400:
        raise Exception((body or {}).get("message") or f"Create failed ({status_code})")
    start()


def start() -> None:
    if _external():
        raise Exception("This browser is managed outside the portal")
    if not docker_available():
        return local.start()
    status_code, body = request("POST", f"/containers/{CONTAINER}/start")
    # 304 is "already running", which is the state being asked for.
    if status_code >= 400 and status_code != 304:
        raise Exception((body or {}).get("message") or f"Start failed ({status_code})")


def stop() -> None:
    if _external():
        raise Exception("This browser is managed outside the portal")
    if not docker_available():
        return local.stop()
    status_code, body = request("POST", f"/containers/{CONTAINER}/stop?t=10")
    if status_code >= 400 and status_code != 304:
        raise Exception((body or {}).get("message") or f"Stop failed ({status_code})")


def remove() -> None:
    """Removes the container. The profile volume is left alone — that is the logins."""
    if _external():
        raise Exception("This browser is managed outside the portal")
    if not docker_available():
        return local.stop()
    try:
        request("POST", f"/containers/{CONTAINER}/stop?t=10")
    except Exception:
        pass
    status_code, body = request("DELETE", f"/containers/{CONTAINER}?force=true")
    if status_code >= 400 and status_code != 404:
        raise Exception((body or {}).get("message") or f"Remove failed ({status_code})")


def forget_profile() -> None:
    """Forgets the logins as well. Separate on purpose, and not undoable."""
    if _external():
        raise Exception("This browser is managed outside the portal")
    remove()
    status_code, body = request("DELETE", f"/volumes/{VOLUME}")
    if status_code >= 400 and status_code != 404:
        raise Exception(
            (body or {}).get("message") or f"Could not remove the profile ({status_code})"
        )


def suggest_password() -> str:
    return secrets.token_hex(12)
