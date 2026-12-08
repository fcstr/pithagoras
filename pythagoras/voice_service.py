"""The managed voice add-on — port of extensions/voice-service.ts.

Whisper (speech-to-text) and Breeze (text-to-speech) run in one GPU container
the portal installs and supervises, sharing loopback with the portal so
nothing is published anywhere. The models are gigabytes; the volume they land
in survives container replacement, so an update never re-downloads them.
"""

from __future__ import annotations

import json
import os
import re
import threading
import urllib.error
import urllib.parse
import urllib.request
from typing import Any

from .docker_sock import container_state, docker_available, image_present, pull_image, request

CONTAINER = "pythagoras-voice"
IMAGE = "nvidia/cuda:12.4.1-devel-ubuntu22.04"
VOLUME = "pythagoras_voice-models"
WHISPER_URL = "http://127.0.0.1:8188/inference"
BREEZE_URL = "http://127.0.0.1:7862/v1/audio/speech"

_pending = False
_progress = ""
_error = ""
_state_lock = threading.Lock()


def _checked(method: str, path: str, body: Any = None) -> tuple[int, Any]:
    status, parsed = request(method, path, body)
    if status >= 400:
        raise Exception((parsed or {}).get("message") or f"Docker returned {status}")
    return status, parsed


def _healthy(url: str) -> bool:
    try:
        with urllib.request.urlopen(url, timeout=1.5):
            return True
    except Exception:
        return False


def status() -> dict:
    if not docker_available():
        return {
            "available": False,
            "state": "unavailable",
            "busy": False,
            "progress": "",
            "error": "Automatic voice setup requires Docker with NVIDIA GPU support.",
        }
    state = container_state(CONTAINER)
    with _state_lock:
        pending, progress, error = _pending, _progress, _error
    if state["running"] and not pending:
        _, detail = request("GET", f"/containers/{CONTAINER}/json")
        labels = ((detail or {}).get("Config") or {}).get("Labels") or {}
        if labels.get("pythagoras.addon") == "voice":
            target = voice_network_mode()
            host_config = (detail or {}).get("HostConfig") or {}
            if (
                labels.get("pythagoras.voice-network") != "shared-v1"
                or host_config.get("NetworkMode") != target
            ):
                install()
                return {
                    "available": True,
                    "state": "installing",
                    "busy": True,
                    "progress": "Updating managed voice networking; keeping downloaded models",
                    "error": "",
                }
    logs = ""
    if state["exists"]:
        # Tty=true in the container spec makes logs plain text, without Docker
        # multiplex frames.
        status_code, body = request(
            "GET", f"/containers/{CONTAINER}/logs?stdout=1&stderr=1&tail=25"
        )
        if status_code == 200:
            logs = re.sub(r"\x1b\[[0-9;]*[a-zA-Z]", "", str(body or ""))[-6000:]
    ready = state["running"] and _healthy("http://127.0.0.1:8188/health") and _healthy(
        "http://127.0.0.1:7862/health"
    )
    detail = request("GET", f"/containers/{CONTAINER}/json")[1] if state["exists"] else None
    state_info = ((detail or {}).get("State") or {}) if detail else {}
    failed = not state["running"] and bool(state_info.get("ExitCode"))
    if pending:
        phase = "installing"
    elif ready:
        phase = "running"
    elif state["running"]:
        phase = "starting"
    elif failed:
        phase = "failed"
    elif state["exists"]:
        phase = "stopped"
    else:
        phase = "absent"
    return {
        "available": True,
        "state": phase,
        "busy": pending,
        "progress": progress if pending else logs,
        "error": error
        or (
            state_info.get("Error")
            or "Voice setup or service exited. Review the log, then retry."
            if failed
            else ""
        ),
    }


def voice_network_mode() -> str:
    """Share loopback with the portal; no published host ports or gateway lookup."""
    import platform

    if not os.path.exists("/.dockerenv") and not os.environ.get("PORTAL_CONTAINER_NAME"):
        if platform.system() != "Linux":
            raise Exception(
                "Native managed voice requires Linux. Run the portal in Docker on this platform."
            )
        return "host"
    name = os.environ.get("PORTAL_CONTAINER_NAME") or os.environ.get("HOSTNAME")
    if not name:
        raise Exception("Set PORTAL_CONTAINER_NAME to the portal Docker container name.")
    status_code, detail = request(
        "GET", f"/containers/{urllib.parse.quote(name)}/json"
    )
    if status_code != 200 or not (detail or {}).get("Id") or not (
        (detail or {}).get("State") or {}
    ).get("Running"):
        raise Exception(
            "Cannot identify the running portal container. "
            "Set PORTAL_CONTAINER_NAME to its Docker name."
        )
    return f"container:{detail['Id']}"


def container_spec(script: str, network_mode: str) -> dict:
    return {
        "Image": IMAGE,
        "Tty": True,
        "Cmd": ["bash", "-c", script],
        "Labels": {"pythagoras.addon": "voice", "pythagoras.voice-network": "shared-v1"},
        "HostConfig": {
            "Binds": [f"{VOLUME}:/voice"],
            "NetworkMode": network_mode,
            "DeviceRequests": [{"Driver": "nvidia", "Count": 1, "Capabilities": [["gpu"]]}],
            "RestartPolicy": {"Name": "no"},
            "LogConfig": {"Type": "json-file", "Config": {"max-size": "10m", "max-file": "2"}},
        },
    }


def _ensure_container(script: str) -> None:
    network_mode = voice_network_mode()
    status_code, existing = request("GET", f"/containers/{CONTAINER}/json")
    if status_code != 404:
        if status_code >= 400:
            raise Exception(f"Cannot inspect voice container: Docker {status_code}")
        labels = ((existing or {}).get("Config") or {}).get("Labels") or {}
        if labels.get("pythagoras.addon") != "voice":
            raise Exception(
                "The pythagoras-voice container is not a managed voice add-on. "
                "Rename it before installing."
            )
        host_config = (existing or {}).get("HostConfig") or {}
        current = (
            labels.get("pythagoras.voice-network") == "shared-v1"
            and host_config.get("NetworkMode") == network_mode
        )
        if current:
            _checked("POST", f"/containers/{CONTAINER}/start")
            return
        # Container config is immutable. Retain /voice and the cached
        # model/build files while replacing the old published-port container
        # or stale namespace.
        if (((existing or {}).get("State") or {}).get("Running")):
            _checked("POST", f"/containers/{CONTAINER}/stop?t=10")
        _checked("DELETE", f"/containers/{CONTAINER}")
    _checked("POST", "/volumes/create", {"Name": VOLUME})
    _checked("POST", f"/containers/create?name={CONTAINER}", container_spec(script, network_mode))
    _checked("POST", f"/containers/{CONTAINER}/start")


def _setup_script() -> str:
    """The install script shipped with the portal, resolved like the TS
    ../../../deploy/voice/setup.sh relative to the compiled file."""
    here = os.path.dirname(os.path.abspath(__file__))
    for candidate in (
        os.path.join(here, "..", "deploy", "voice", "setup.sh"),
        os.path.join(os.getcwd(), "deploy", "voice", "setup.sh"),
    ):
        candidate = os.path.abspath(candidate)
        if os.path.exists(candidate):
            with open(candidate, encoding="utf8") as handle:
                return handle.read()
    raise Exception("deploy/voice/setup.sh is missing from this install")


def install() -> None:
    global _pending, _progress, _error
    with _state_lock:
        if _pending:
            raise Exception("Voice setup is already in progress")
        if not docker_available():
            raise Exception("Docker is unavailable")
        _pending = True
        _error = ""
        _progress = "Preparing voice setup"
    # Read before returning so a packaging error is reported immediately.
    try:
        script = _setup_script()
    except Exception:
        with _state_lock:
            _pending = False
        raise

    def work() -> None:
        global _pending, _progress, _error
        try:
            if not image_present(IMAGE):
                def on_line(line: str) -> None:
                    global _progress
                    with _state_lock:
                        _progress = line

                pull_image(IMAGE, on_line)
            _ensure_container(script)
        except Exception as error:
            with _state_lock:
                _error = str(error)
        finally:
            with _state_lock:
                _pending = False

    threading.Thread(target=work, daemon=True).start()


def start() -> None:
    install()


def stop() -> None:
    global _error
    with _state_lock:
        if _pending:
            raise Exception("Wait for the image download to finish before stopping")
    _checked("POST", f"/containers/{CONTAINER}/stop?t=10")
    with _state_lock:
        _error = ""


_MANAGED_MODEL = {
    "id": "breeze",
    "family": "breeze_tts",
    "path": "/voice/models/breeze-q8_0.gguf",
    "task": "tts",
    "mode": "streaming",
    "session_options": {"breeze_tts.reference_cache_slots": "1"},
}


def model_action(action: str) -> None:
    """action is 'load' or 'unload'."""
    body = _MANAGED_MODEL if action == "load" else {"id": "breeze"}
    req = urllib.request.Request(
        f"http://127.0.0.1:7862/v1/models/{action}",
        data=json.dumps(body).encode(),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=120):
            return
    except urllib.error.HTTPError as error:
        detail = error.read()[:300].decode("utf8", "replace")
        raise Exception(f"Voice model {action} failed ({error.code}): {detail}")
