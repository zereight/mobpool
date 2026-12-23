"""Throwaway copies of a device somebody set up once.

`mobpool acquire --clone-of <device>` gives a lease its own copy of a shut
down device, with the apps, accounts and settings in it. Releasing the lease
deletes the copy.

Deleting a device cannot be undone, so mobpool deletes only what it created:
every copy is written to a registry before it exists, and
:func:`deletion_refusal` has to agree right before each deletion.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass, replace
import json
from pathlib import Path
import time
from typing import Iterable
import uuid

from mobpool.config import MobpoolConfig
from mobpool.jsonfile import write_json
from mobpool.platforms.base import DeviceInfo
from mobpool.pool_store import load_pools

CLONE_PREFIX = "mobpool-clone-"


@dataclass(frozen=True)
class CloneRecord:
    name: str
    platform: str
    source_id: str
    created_at: float
    # Empty until the copy exists; iOS only then says which UDID it has.
    device_id: str = ""
    # Released with --keep-apps: somebody still wants what is on it.
    kept: bool = False


def new_clone_name() -> str:
    return f"{CLONE_PREFIX}{uuid.uuid4().hex[:8]}"


def _path(cfg: MobpoolConfig) -> Path:
    return cfg.config_dir / "clones.json"


def load_clones(cfg: MobpoolConfig) -> dict[str, CloneRecord]:
    """Registered copies by name. A damaged file is an error, never "none"."""
    try:
        raw = _path(cfg).read_text(encoding="utf-8")
    except FileNotFoundError:
        return {}
    try:
        return {name: CloneRecord(**item) for name, item in json.loads(raw).items()}
    except (ValueError, TypeError, AttributeError) as exc:
        raise RuntimeError(f"cannot read {_path(cfg)}: {exc}") from exc


def _save(cfg: MobpoolConfig, clones: dict[str, CloneRecord]) -> None:
    write_json(_path(cfg), {name: asdict(item) for name, item in clones.items()})


# The functions below change the registry; call them with the state lock held.


def register_clone(cfg: MobpoolConfig, name: str, platform: str, source_id: str) -> None:
    clones = load_clones(cfg)
    clones[name] = CloneRecord(name, platform, source_id, time.time())
    _save(cfg, clones)


def update_clone(cfg: MobpoolConfig, name: str, **changes: object) -> None:
    clones = load_clones(cfg)
    clones[name] = replace(clones[name], **changes)  # type: ignore[arg-type]
    _save(cfg, clones)


def forget_clone(cfg: MobpoolConfig, name: str) -> None:
    clones = load_clones(cfg)
    if clones.pop(name, None) is not None:
        _save(cfg, clones)


def find_clone(cfg: MobpoolConfig, device_id: str) -> CloneRecord | None:
    for record in load_clones(cfg).values():
        if device_id and record.device_id == device_id:
            return record
    return None


def deletion_refusal(
    cfg: MobpoolConfig, record: CloneRecord, devices: Iterable[DeviceInfo]
) -> str | None:
    """Why this copy must not be deleted, or None.

    ``devices`` is a fresh listing of the platform.
    """
    registered = load_clones(cfg).get(record.name)
    if registered is None or registered != record:
        return "not registered as a mobpool clone"
    if not record.name.startswith(CLONE_PREFIX) or not record.device_id:
        return "not named like a mobpool clone"
    if record.device_id == record.source_id:
        return "it is the source device"
    if any(record.device_id in ids for ids in load_pools(cfg).values()):
        return "it is in the pool"
    if any(other.source_id == record.device_id for other in load_clones(cfg).values()):
        return "another clone names it as its source"
    found = next((dev for dev in devices if dev.device_id == record.device_id), None)
    if found is None:
        return "the device no longer exists"
    if found.name != record.name:
        return f"the device is now called {found.name}"
    if found.state != "Shutdown":
        return f"the device is {found.state.lower()}"
    return None
