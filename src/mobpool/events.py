"""Append-only event log for the lease lifecycle.

Every state change of a lease is appended as one JSON object per line to
``<config_dir>/events.jsonl``.  The log is the only place where the
history of a device survives its lease file: expired lease files are
deleted, so without this log "the session died and never came back"
cannot be told apart from "nobody ever used this device".

Writing is best effort.  A failing log must never change what a command
does, so every write failure is reported as a warning on stderr and
otherwise ignored.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
import sys
import time
from typing import Any

from mobpool.config import MobpoolConfig

EVENT_BOOT_START = "boot_start"
EVENT_BOOT_FAIL = "boot_fail"
EVENT_ACQUIRE = "acquire"
EVENT_RENEW = "renew"
EVENT_RENEW_MISS = "renew_miss"
EVENT_RELEASE = "release"
EVENT_EXPIRE = "expire"
EVENT_STALE_SEEN = "stale_seen"
EVENT_REFUSED = "refused"

EVENT_NAMES: tuple[str, ...] = (
    EVENT_BOOT_START,
    EVENT_BOOT_FAIL,
    EVENT_ACQUIRE,
    EVENT_RENEW,
    EVENT_RENEW_MISS,
    EVENT_RELEASE,
    EVENT_EXPIRE,
    EVENT_STALE_SEEN,
    EVENT_REFUSED,
)


def events_path(cfg: MobpoolConfig) -> Path:
    """Path of the JSONL event log for this configuration."""
    if cfg.events_file is not None:
        return cfg.events_file
    return cfg.config_dir / "events.jsonl"


def append_event(
    cfg: MobpoolConfig,
    event: str,
    device_id: str = "",
    platform: str = "",
    owner: str = "",
    workspace: str = "",
    **fields: Any,
) -> bool:
    """Append one event line.  Returns False when the write failed.

    Never raises: a broken event log only produces a warning, so the
    calling command keeps its own exit code and output.
    """
    payload: dict[str, Any] = {
        "ts": time.time(),
        "event": event,
        "device_id": device_id,
        "platform": platform,
        "owner": owner,
        "workspace": workspace,
    }
    payload.update(fields)
    path = events_path(cfg)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        # A new log is private (0600): it names workspaces and processes.
        # An existing file keeps the permissions it already has.
        created = not path.exists()
        fd = os.open(path, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
        if created:
            try:
                os.chmod(path, 0o600)
            except OSError:
                pass
        with os.fdopen(fd, "a", encoding="utf-8") as handle:
            handle.write(json.dumps(payload, sort_keys=True) + "\n")
    except Exception as exc:  # noqa: BLE001 - the log must never break a command
        print(
            f"mobpool: warning: could not write event log {path}: {exc}",
            file=sys.stderr,
        )
        return False
    return True


def read_events(
    cfg: MobpoolConfig, device_id: str | None = None
) -> list[dict[str, Any]]:
    """Read the event log, optionally filtered to one device."""
    path = events_path(cfg)
    try:
        raw = path.read_text(encoding="utf-8")
    except OSError:
        return []
    rows: list[dict[str, Any]] = []
    for line in raw.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            data = json.loads(line)
        except json.JSONDecodeError:
            continue
        if not isinstance(data, dict):
            continue
        if device_id is not None and str(data.get("device_id", "")) != device_id:
            continue
        rows.append(data)
    return rows
