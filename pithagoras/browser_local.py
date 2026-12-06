"""The same browser, without a container — port of extensions/browser-local.ts.

For deployments with no Docker socket — most often the portal run straight
from source, where a Chrome is already installed. Nothing is downloaded and
nothing is added to the image: if a browser is on the machine it is used, and
if it is not, this says so rather than pretending.

The profile lives on the data volume exactly as the container's does, so the
agent's logins survive restarts either way.
"""

from __future__ import annotations

import os
import shutil
import subprocess
from typing import Optional

CANDIDATES = [
    name
    for name in (
        os.environ.get("BROWSER_BINARY"),
        "google-chrome-stable",
        "google-chrome",
        "chromium-browser",
        "chromium",
        "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
        "/Applications/Chromium.app/Contents/MacOS/Chromium",
    )
    if name
]

PROFILE = os.path.join(os.environ.get("DATA_DIR", "./data"), "browser-profile")

_child: Optional[subprocess.Popen] = None


def find_binary() -> Optional[str]:
    """The first candidate that exists, resolving bare names against PATH."""
    for candidate in CANDIDATES:
        if "/" in candidate:
            if os.path.exists(candidate):
                return candidate
            continue
        full = shutil.which(candidate)
        if full:
            return full
    return None


def running() -> bool:
    return _child is not None and _child.poll() is None


def status() -> dict:
    binary = find_binary()
    return {
        "available": bool(binary),
        "binary": binary,
        "running": running(),
        # Headful when there is a display to put it on, which is the case worth
        # having: a headless browser is frequently refused by sign-in pages, and
        # signing in is the entire point of this.
        "headless": not os.environ.get("DISPLAY"),
        "profile": PROFILE,
    }


def start() -> None:
    global _child
    if running():
        return
    binary = find_binary()
    if not binary:
        raise Exception("No Chrome or Chromium found on this machine")

    os.makedirs(PROFILE, exist_ok=True)
    args = [
        f"--user-data-dir={PROFILE}",
        # Bound to loopback by default, and left that way: the port is
        # unauthenticated and whoever reaches it owns every account signed in.
        "--remote-debugging-port=9222",
        "--no-first-run",
        "--no-default-browser-check",
    ]
    if not os.environ.get("DISPLAY"):
        args.append("--headless=new")

    _child = subprocess.Popen(
        [binary, *args],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )


def stop() -> None:
    global _child
    if _child is not None:
        try:
            _child.terminate()
        except OSError:
            pass
    _child = None
