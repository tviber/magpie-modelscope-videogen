"""本机 Chrome / Chromium 探测与空闲 CDP 端口分配。"""

from __future__ import annotations

import os
import shutil
import socket
import sys
from pathlib import Path

from .validation import ServiceError


def _browser_executable():
    candidates = []
    if sys.platform == "darwin":
        candidates.extend((
            Path("/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"),
            Path.home() / "Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
            Path("/Applications/Chromium.app/Contents/MacOS/Chromium"),
        ))
    elif os.name == "nt":
        for variable in ("PROGRAMFILES", "PROGRAMFILES(X86)", "LOCALAPPDATA"):
            base = os.environ.get(variable)
            if base:
                candidates.append(Path(base) / "Google/Chrome/Application/chrome.exe")
                candidates.append(Path(base) / "Chromium/Application/chrome.exe")
    for name in ("google-chrome", "google-chrome-stable", "chromium", "chromium-browser", "chrome"):
        found = shutil.which(name)
        if found:
            candidates.append(Path(found))
    return next((path for path in candidates if path.is_file()), None)


def _free_cdp_port(start=9223, excluded=()):
    excluded = {int(port) for port in excluded}
    for port in range(start, min(start + 1000, 65536)):
        if port in excluded:
            continue
        with socket.socket() as probe:
            try:
                probe.bind(("127.0.0.1", port))
            except OSError:
                continue
            return port
    raise ServiceError("No free local browser debugging port is available", 503, "browser_port_unavailable")
