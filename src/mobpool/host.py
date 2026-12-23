"""What the Mac has left: memory pressure, disk space and a memory budget."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
import shutil
import subprocess

from mobpool.config import MobpoolConfig

GB = 1_000_000_000
PRESSURE_NAMES = {1: "normal", 2: "warning", 4: "critical"}


@dataclass(frozen=True)
class HostRoom:
    """Readings of this moment; ``None`` where the system does not say."""

    pressure: int | None = None
    free_disk_bytes: int | None = None
    total_memory_bytes: int | None = None

    def to_dict(self) -> dict[str, object]:
        return {
            "memory_pressure": PRESSURE_NAMES.get(self.pressure or 0),
            "free_disk_bytes": self.free_disk_bytes,
            "total_memory_bytes": self.total_memory_bytes,
        }


def _sysctl_int(name: str) -> int | None:
    try:
        proc = subprocess.run(
            ["sysctl", "-n", name], capture_output=True, text=True, timeout=5
        )
        return int(proc.stdout.strip()) if proc.returncode == 0 else None
    except (OSError, ValueError, subprocess.SubprocessError):
        return None


def read_host_room() -> HostRoom:
    try:
        free_disk: int | None = shutil.disk_usage(Path.home()).free
    except OSError:
        free_disk = None
    return HostRoom(
        pressure=_sysctl_int("kern.memorystatus_vm_pressure_level"),
        free_disk_bytes=free_disk,
        total_memory_bytes=_sysctl_int("hw.memsize"),
    )


def room_reasons(
    cfg: MobpoolConfig, room: HostRoom, platform: str, counts: dict[str, int]
) -> list[str]:
    """Why the Mac has no room for one more device of ``platform``."""
    reasons: list[str] = []
    limit = {"warning": 2, "critical": 4}.get(cfg.pressure_block)
    if limit is not None and room.pressure is not None and room.pressure >= limit:
        name = PRESSURE_NAMES.get(room.pressure, str(room.pressure))
        reasons.append(f"macOS reports memory pressure: {name}")
    if (
        room.free_disk_bytes is not None
        and room.free_disk_bytes < cfg.min_free_disk_gb * GB
    ):
        reasons.append(
            f"free disk {room.free_disk_bytes / GB:.1f} GB is below floor "
            f"{cfg.min_free_disk_gb} GB"
        )
    if cfg.reserve_memory_gb > 0 and room.total_memory_bytes is not None:
        each = {"ios": cfg.ios_device_gb, "android": cfg.android_device_gb}
        wanted = each[platform] + sum(each[p] * n for p, n in counts.items())
        budget = room.total_memory_bytes / GB - cfg.reserve_memory_gb
        if wanted > budget:
            reasons.append(
                f"memory budget: devices would need about {wanted:g} GB of "
                f"{max(0.0, budget):.1f} GB ({cfg.reserve_memory_gb} GB kept free)"
            )
    return reasons
