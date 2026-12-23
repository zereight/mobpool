"""Optional notices about long waits and low memory. Off by default.

A notice never changes what a command does: failures are warnings, and each
kind is sent at most once per ten minutes, whoever triggers it.
"""

from __future__ import annotations

import http.client
import json
from pathlib import Path
import subprocess
import sys
import time
import urllib.request

from mobpool.config import MobpoolConfig

LONG_WAIT = "long_wait"
LOW_MEMORY = "low_memory"
_QUIET_SEC = 600.0
_TIMEOUT_SEC = 5.0
# The text is passed as an argument, so nothing in it is run as a script.
_SCRIPT = (
    "on run argv",
    'display notification (item 1 of argv) with title "mobpool"',
    "end run",
)


def _due(stamp: Path) -> bool:
    try:
        if time.time() - stamp.stat().st_mtime < _QUIET_SEC:
            return False
    except FileNotFoundError:
        pass
    stamp.parent.mkdir(parents=True, exist_ok=True)
    stamp.touch()
    return True


def notify(cfg: MobpoolConfig, kind: str, platform: str, text: str) -> None:
    if cfg.notify == "off" and not cfg.notify_webhook:
        return
    try:
        if not _due(cfg.config_dir / "notices" / kind):
            return
    except OSError as exc:
        print(f"mobpool: warning: no notice sent: {exc}", file=sys.stderr)
        return
    if cfg.notify == "macos":
        try:
            subprocess.run(
                ["osascript", *(part for line in _SCRIPT for part in ("-e", line)), text],
                capture_output=True,
                timeout=_TIMEOUT_SEC,
                check=True,
            )
        except (OSError, subprocess.SubprocessError) as exc:
            print(f"mobpool: warning: notification failed: {exc}", file=sys.stderr)
    if cfg.notify_webhook:
        body = json.dumps({"event": kind, "platform": platform, "text": text})
        try:
            request = urllib.request.Request(
                cfg.notify_webhook,
                data=body.encode("utf-8"),
                headers={"Content-Type": "application/json", "User-Agent": "mobpool"},
            )
            with urllib.request.urlopen(request, timeout=_TIMEOUT_SEC):
                pass
        except (OSError, ValueError, http.client.HTTPException) as exc:
            # The address may hold a secret; the error type is enough.
            print(
                f"mobpool: warning: webhook failed: {type(exc).__name__}", file=sys.stderr
            )
