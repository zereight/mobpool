"""Maintenance switch: no new leases while the running ones finish."""

from __future__ import annotations

import json
import time

from mobpool.config import MobpoolConfig
from mobpool.jsonfile import write_json


def drain_reason(cfg: MobpoolConfig) -> str | None:
    """The reason given to `mobpool drain`, or None when leasing is open."""
    path = cfg.config_dir / "drain.json"
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return str(data.get("reason") or "no reason given")
    except FileNotFoundError:
        return None
    except Exception:
        # Somebody meant to stop new leases; a damaged file still says so.
        return "unreadable drain file"


def set_drain(cfg: MobpoolConfig, reason: str) -> None:
    write_json(cfg.config_dir / "drain.json", {"reason": reason, "since": time.time()})


def clear_drain(cfg: MobpoolConfig) -> bool:
    try:
        (cfg.config_dir / "drain.json").unlink()
        return True
    except FileNotFoundError:
        return False
