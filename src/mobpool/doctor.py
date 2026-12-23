"""`mobpool doctor`: what does not fit together, and the command that fixes it.

Read-only: it removes no lease, not even an expired one, and starts nothing.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass
import json
import os
import subprocess
from typing import Any

from mobpool.claims import (
    STATE_BOOTING,
    active_claims,
    claim_path,
    claim_unreadable,
    resolve_owner,
)
from mobpool.config import LoadedConfig, MobpoolConfig
from mobpool.drain import drain_reason
from mobpool.events import EVENT_ACQUIRE, read_events
from mobpool.host import read_host_room, room_reasons
from mobpool.platforms.base import DeviceInfo, PlatformAdapter
from mobpool.pool_store import load_pools
from mobpool.selection import load_tags
from mobpool.service import list_clones

ERROR = "error"
WARNING = "warning"


@dataclass(frozen=True)
class Finding:
    level: str
    area: str
    text: str
    fix: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _check_files(cfg: MobpoolConfig) -> list[Finding]:
    found: list[Finding] = []
    folder = cfg.config_dir
    while not folder.exists() and folder != folder.parent:
        folder = folder.parent
    if not os.access(folder, os.W_OK):
        found.append(Finding(ERROR, "files", f"{folder} is not writable"))
    if cfg.pool_file.is_file():
        try:
            if not isinstance(json.loads(cfg.pool_file.read_text(encoding="utf-8")), dict):
                raise ValueError("expected a JSON object")
        except (OSError, ValueError) as exc:
            found.append(
                Finding(ERROR, "files", f"cannot read {cfg.pool_file}: {exc}", "mobpool init")
            )
    try:
        load_tags(cfg)
    except RuntimeError as exc:
        found.append(Finding(ERROR, "files", str(exc), "repair or delete the file"))
    for path in sorted(cfg.claims_dir.glob("*.json")):
        if claim_unreadable(cfg, path.stem):
            found.append(
                Finding(
                    ERROR,
                    "leases",
                    f"unreadable lease {path}; its device counts as in use",
                    "check that nobody uses the device, then delete the file",
                )
            )
    return found


def _last_os(cfg: MobpoolConfig) -> dict[str, str]:
    """The OS each device had when it was last leased."""
    return {
        str(row.get("device_id")): str(row["os"])
        for row in read_events(cfg)
        if row.get("event") == EVENT_ACQUIRE and row.get("os")
    }


def _check_pool(
    cfg: MobpoolConfig,
    adapter: PlatformAdapter,
    pool: list[str],
    devices: dict[str, DeviceInfo],
) -> list[Finding]:
    platform = adapter.platform
    if not pool:
        return [
            Finding(
                WARNING, "pool", f"no {platform} pool yet", f"mobpool init --platform {platform}"
            )
        ]
    found: list[Finding] = []
    before = _last_os(cfg)
    why_missing = getattr(adapter, "missing_reason", lambda _device_id: "")
    for device_id in pool:
        dev = devices.get(device_id)
        if dev is None:
            reason = why_missing(device_id) or "no longer installed"
            found.append(
                Finding(
                    ERROR,
                    "pool",
                    f"{platform} pool device {device_id}: {reason}",
                    f"remove it from {cfg.pool_file}, or choose a new pool: "
                    f"mobpool init --platform {platform}",
                )
            )
            continue
        if dev.os_key and before.get(device_id, dev.os_key) != dev.os_key:
            found.append(
                Finding(
                    WARNING,
                    "pool",
                    f"{platform} pool device {device_id} now runs {dev.os_key}, "
                    f"it had {before[device_id]} at its last lease",
                )
            )
        if dev.state == "Booted" and resolve_owner(cfg, device_id) is None:
            found.append(
                Finding(
                    WARNING,
                    "pool",
                    f"{platform} pool device {device_id} runs without a lease",
                    "mobpool stale",
                )
            )
    return found


def _check_leases(
    cfg: MobpoolConfig, platform: str, devices: dict[str, DeviceInfo]
) -> list[Finding]:
    found: list[Finding] = []
    for claim in active_claims(cfg):
        if claim.platform != platform or claim.state == STATE_BOOTING:
            continue
        dev = devices.get(claim.device_id)
        if dev is None:
            found.append(
                Finding(
                    WARNING,
                    "leases",
                    f"{claim.owner} leases {claim.device_id}, which does not exist",
                    f"delete {claim_path(cfg, claim.device_id)}",
                )
            )
        elif dev.state == "Shutdown":
            found.append(
                Finding(
                    WARNING,
                    "leases",
                    f"{claim.owner} leases {claim.device_id}, which is not running",
                    f"its owner: mobpool release {claim.device_id}",
                )
            )
    return found


def _check_platform(
    cfg: MobpoolConfig, adapter: PlatformAdapter, pool: list[str]
) -> list[Finding]:
    platform = adapter.platform
    ok, reason = adapter.is_available()
    if not ok:
        # Only a pool shows that this platform is meant to work here.
        level = ERROR if pool else WARNING
        return [Finding(level, "tools", f"{platform}: {reason}")]
    found: list[Finding] = []
    refusal = getattr(adapter, "boot_refusal", lambda: None)()
    if refusal is not None:
        found.append(Finding(ERROR, "tools", f"{platform}: {refusal}"))
    listing = getattr(adapter, "list_available_strict", adapter.list_available)
    try:
        devices = {dev.device_id: dev for dev in listing()}
    except (RuntimeError, OSError, subprocess.SubprocessError) as exc:
        return [*found, Finding(ERROR, "tools", f"{platform}: {exc}")]
    counts = {platform: sum(1 for dev in devices.values() if dev.state != "Shutdown")}
    return [
        *found,
        *_check_pool(cfg, adapter, pool, devices),
        *_check_leases(cfg, platform, devices),
        *(
            Finding(WARNING, "host", f"nothing new boots: {text}")
            for text in room_reasons(cfg, read_host_room(), platform, counts)
        ),
    ]


def _check_clones(
    cfg: MobpoolConfig, adapters: dict[str, PlatformAdapter]
) -> list[Finding]:
    try:
        rows = list_clones(cfg, adapters)
    except (RuntimeError, OSError, subprocess.SubprocessError) as exc:
        return [Finding(ERROR, "clones", str(exc))]
    return [
        Finding(
            WARNING,
            "clones",
            f"copy {row['name']} ({row['state'].lower()}) has no lease",
            "mobpool clones --prune",
        )
        for row in rows
        if row["owner"] is None and not row["kept"]
    ]


def diagnose(
    loaded: LoadedConfig, adapters: dict[str, PlatformAdapter], platforms: list[str]
) -> list[Finding]:
    cfg = loaded.config
    found = [Finding(ERROR, "config", text, "mobpool config list") for text in loaded.problems]
    found += [
        Finding(WARNING, "config", f"unknown key {key!r} in {loaded.config_file}")
        for key in loaded.unknown_keys
    ]
    found += _check_files(cfg)
    pools = load_pools(cfg)
    for platform in platforms:
        found += _check_platform(cfg, adapters[platform], pools[platform])
    found += _check_clones(cfg, {name: adapters[name] for name in adapters})
    draining = drain_reason(cfg)
    if draining is not None:
        found.append(Finding(WARNING, "drain", f"no new leases ({draining})", "mobpool resume"))
    # The same shortage of the Mac shows up once per platform.
    return list(dict.fromkeys(found))
