"""Common device model and platform adapter interface."""

from __future__ import annotations

from dataclasses import dataclass
import os
from pathlib import Path
import shutil
from typing import Callable, Protocol

# Finder/Spotlight launches get a minimal PATH (no Homebrew), so tools
# installed by Homebrew must still be found by absolute path.
TOOL_FALLBACK_DIRS: tuple[str, ...] = ("/opt/homebrew/bin", "/usr/local/bin")


def find_tool(
    name: str,
    *,
    which: Callable[[str], str | None] = shutil.which,
    fallback_dirs: tuple[str, ...] = TOOL_FALLBACK_DIRS,
) -> str | None:
    """Resolve `name` on PATH, falling back to standard Homebrew dirs."""
    direct = which(name)
    if direct:
        return direct
    for directory in fallback_dirs:
        candidate = Path(directory) / name
        if candidate.is_file() and os.access(candidate, os.X_OK):
            return str(candidate)
    return None


class DeviceListError(RuntimeError):
    """The platform tools could not say which devices are running."""


@dataclass(frozen=True)
class DeviceInfo:
    platform: str
    device_id: str
    name: str
    state: str
    os_version: str = ""
    runtime_id: str = ""
    ram_bytes: int = 0
    processes: int = 0
    cpu_pct: float = 0.0
    slim_status: str = ""
    # What an acquire can ask for: "phone", "tablet" or "foldable", and the
    # version `--os` compares with (iOS version, Android API level).
    form: str = ""
    os_key: str = ""

    @property
    def target_id(self) -> str:
        """Identifier passed to Argent / adb / simctl when booted."""
        return self.runtime_id or self.device_id


class PlatformAdapter(Protocol):
    platform: str

    def is_available(self) -> tuple[bool, str]: ...

    def list_available(self) -> list[DeviceInfo]: ...

    def list_booted(self) -> list[DeviceInfo]: ...

    def select_pool(self, count: int, owned_ids: set[str]) -> list[str]: ...

    def prepare_pool_device(self, device_id: str) -> None: ...

    def boot_and_slim(self, device_id: str) -> str: ...

    def slim_device(self, device_id: str) -> str: ...

    def release_device(self, device_id: str, keep_apps: bool = False) -> bool: ...

    def is_app_running(self, device_id: str) -> bool: ...

    def shutdown_hint(self, device: DeviceInfo) -> str: ...

    # Optional; callers go through the helpers in service.py, which fall
    # back to the safe answer when an adapter lacks one of these:
    #   list_available_strict() -> list[DeviceInfo]   raises DeviceListError
    #   app_running_state(device_id) -> bool | None   None = could not tell
    #   started_at(device_id) -> float | None         None = could not tell
    #   is_ready(device_id) -> bool
    #   boot_refusal() -> str | None                  why no boot can work
    #   resolve_keep(names) -> tuple[str, ...]        raises ValueError
    #   missing_reason(device_id) -> str              why it is not listed
