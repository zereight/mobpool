"""iOS Simulator adapter wrapping xcrun simctl and simslim."""

from __future__ import annotations

import json
import re
import shutil
import subprocess

from mobpool.config import MobpoolConfig
from mobpool.platforms.base import DeviceInfo, DeviceListError, find_tool
from mobpool.procs import process_start_time

# From this version on, repeating `simslim auto` does not reboot the device.
_AUTO_SINCE = (0, 19, 0)
# Names people use for what simslim files under another category.
_KEEP_ALIASES = {"push": "store", "links": "web"}


def find_simslim() -> str | None:
    """Locate simslim on PATH or in standard Homebrew dirs (Finder PATH)."""
    return find_tool("simslim")


_IOS_RUNTIME_RE = re.compile(
    r"^com\.apple\.CoreSimulator\.SimRuntime\.iOS-(\d+)-(\d+)(.*)$"
)


def parse_ios_runtime_rank(runtime_key: str) -> tuple[int, int, int, str] | None:
    """Rank iOS runtimes: newest version first, plain iOS-X-Y ahead of suffixed."""
    match = _IOS_RUNTIME_RE.match(runtime_key)
    if not match:
        return None
    major, minor, suffix = int(match.group(1)), int(match.group(2)), match.group(3)
    return (major, minor, 1 if suffix == "" else 0, suffix)


def format_slim_status(disabled: int, total: int) -> str:
    if total <= 0:
        return "unknown (0/0)"
    label = "slim" if (disabled / total) > 0.5 else "NOT slim"
    return f"{label} ({disabled}/{total})"


def select_ios_pool_candidates(
    devices_by_runtime: dict[str, list[dict[str, object]]],
    count: int,
    owned_ids: set[str],
) -> list[str]:
    ranked = sorted(
        (
            (rank, runtime_key, devs)
            for runtime_key, devs in devices_by_runtime.items()
            if (rank := parse_ios_runtime_rank(runtime_key)) is not None
        ),
        key=lambda item: item[0],
        reverse=True,
    )
    picks: list[str] = []
    for _rank, _runtime_key, devs in ranked:
        iphones = [
            dev
            for dev in devs
            if "iPhone" in str(dev.get("name", ""))
            and dev.get("isAvailable", True)
            and str(dev.get("udid", "")) not in owned_ids
        ]
        if not iphones:
            continue
        for dev in iphones:
            udid = str(dev["udid"])
            if udid not in picks:
                picks.append(udid)
            if len(picks) >= count:
                return picks
    return picks


class IOSAdapter:
    platform = "ios"

    def __init__(self, cfg: MobpoolConfig) -> None:
        self.cfg = cfg

    def _simslim_cmd(self) -> str:
        return find_simslim() or "simslim"

    def is_available(self) -> tuple[bool, str]:
        if not shutil.which("xcrun"):
            return False, "missing xcrun (install Xcode)"
        if not find_simslim():
            return False, "missing simslim (brew install mobai-app/tap/simslim)"
        return True, "ok"

    def _simctl_json(self, *args: str) -> dict[str, object]:
        try:
            proc = subprocess.run(
                ["xcrun", "simctl", "list", "devices", *args, "--json"],
                capture_output=True,
                text=True,
                timeout=25,
            )
            return json.loads(proc.stdout or "{}")
        except Exception:
            return {}

    def _simslim_snapshot(self) -> dict[str, dict[str, object]]:
        if not find_simslim():
            return {}
        try:
            proc = subprocess.run(
                [self._simslim_cmd(), "top", "--json"],
                capture_output=True,
                text=True,
                timeout=25,
            )
            data = json.loads(proc.stdout or "{}")
            return {
                str(item["udid"]): item
                for item in data.get("sims", [])
                if item.get("udid")
            }
        except Exception:
            return {}

    def list_available_strict(self) -> list[DeviceInfo]:
        """Like list_available, but a failed query is an error, not "none"."""
        listing = self._simctl_json("available")
        if not isinstance(listing.get("devices"), dict):
            raise DeviceListError("xcrun simctl could not list the iOS simulators")
        return self._parse_devices(listing)

    def list_available(self) -> list[DeviceInfo]:
        return self._parse_devices(self._simctl_json("available"))

    def _parse_devices(self, listing: dict[str, object]) -> list[DeviceInfo]:
        devs_map = listing.get("devices", {})
        if not isinstance(devs_map, dict):
            return []
        result: list[DeviceInfo] = []
        for runtime_key, devs in devs_map.items():
            if "iOS" not in runtime_key or not isinstance(devs, list):
                continue
            os_ver = runtime_key.rsplit("iOS-", 1)[-1].replace("-", ".")
            for dev in devs:
                udid = str(dev.get("udid", ""))
                if not udid:
                    continue
                result.append(
                    DeviceInfo(
                        platform="ios",
                        device_id=udid,
                        name=str(dev.get("name", udid)),
                        state=str(dev.get("state", "Shutdown")),
                        os_version=os_ver,
                        runtime_id=udid,
                        form=(
                            "tablet"
                            if "iPad" in str(dev.get("deviceTypeIdentifier", ""))
                            else "phone"
                        ),
                        os_key=os_ver,
                    )
                )
        return result

    def missing_reason(self, device_id: str) -> str:
        """Why simctl knows a device but does not offer it, such as no runtime."""
        devices = self._simctl_json().get("devices")
        for group in devices.values() if isinstance(devices, dict) else ():
            for dev in group:
                if dev.get("udid") == device_id:
                    return str(dev.get("availabilityError") or "not available")
        return ""

    def list_all_with_metrics(self) -> list[DeviceInfo]:
        available = self.list_available()
        has_booted = any(dev.state == "Booted" for dev in available)
        snap = self._simslim_snapshot() if has_booted else {}
        enriched: list[DeviceInfo] = []
        for dev in available:
            if dev.state != "Booted":
                enriched.append(dev)
                continue
            metric = snap.get(dev.device_id, {})
            mem = metric.get("memory") or {}
            disabled = int(metric.get("managedDisabled", 0) or 0)
            total = int(metric.get("managedTotal", 0) or 0)
            enriched.append(
                DeviceInfo(
                    platform="ios",
                    device_id=dev.device_id,
                    name=str(metric.get("name") or dev.name),
                    state="Booted",
                    os_version=str(metric.get("osVersion") or dev.os_version),
                    runtime_id=dev.device_id,
                    ram_bytes=int(mem.get("bytes", 0) or 0),
                    processes=int(mem.get("processes", 0) or 0),
                    cpu_pct=float(mem.get("cpu", 0.0) or 0.0),
                    slim_status=format_slim_status(disabled, total),
                )
            )
        return enriched

    def list_booted(self) -> list[DeviceInfo]:
        return [dev for dev in self.list_all_with_metrics() if dev.state == "Booted"]

    def _device_state(self, device_id: str) -> str | None:
        for dev in self.list_available():
            if dev.device_id == device_id:
                return dev.state
        return None

    def select_pool(self, count: int, owned_ids: set[str]) -> list[str]:
        devs_map = self._simctl_json("available").get("devices", {})
        if not isinstance(devs_map, dict):
            return []
        return select_ios_pool_candidates(devs_map, count=count, owned_ids=owned_ids)

    def boot_refusal(self) -> str | None:
        """Why no boot can work with the current settings, or None."""
        if self.cfg.ios_slim_mode != "auto":
            return None
        done = subprocess.run(
            [self._simslim_cmd(), "version"], capture_output=True, text=True, timeout=10
        )
        found = re.search(r"(\d+)\.(\d+)\.(\d+)", done.stdout)
        if found and tuple(int(part) for part in found.groups()) >= _AUTO_SINCE:
            return None
        return (
            f"ios_slim_mode=auto needs simslim {'.'.join(map(str, _AUTO_SINCE))} or newer, "
            f"found {found.group(0) if found else 'an unknown version'} "
            "(brew upgrade simslim)"
        )

    def resolve_keep(self, names: tuple[str, ...]) -> tuple[str, ...]:
        """simslim's names for the services an acquire wants to keep."""
        done = subprocess.run(
            [self._simslim_cmd(), "profiles", "--json"],
            capture_output=True,
            text=True,
            timeout=15,
        )
        try:
            profiles = json.loads(done.stdout)
            groups = [str(item["id"]) for item in profiles]
            labels = {str(label) for item in profiles for label in item["labels"]}
        except (ValueError, KeyError, TypeError) as exc:
            raise RuntimeError(f"simslim profiles failed: {exc}") from exc
        wanted = tuple(dict.fromkeys(_KEEP_ALIASES.get(name, name) for name in names))
        for name in wanted:
            if name not in groups and name not in labels:
                raise ValueError(
                    f"unknown service {name!r}; choose from "
                    f"{', '.join(sorted([*_KEEP_ALIASES, *groups]))} or a daemon's label"
                )
        return wanted

    def _profile(self, keep: tuple[str, ...] = ()) -> list[str]:
        """The services that stay on, as simslim options."""
        labels = [name for name in keep if "." in name]
        groups = [name for name in keep if "." not in name]
        base = self.cfg.simslim_except
        extra = [name for name in groups if name not in base.split(",")]
        options = ["--except", ",".join([*([base] if base else []), *extra])]
        return [*options, "--keep", ",".join(labels)] if labels else options

    def _slim_command(self, device_id: str, keep: tuple[str, ...] = ()) -> list[str]:
        mode = self.cfg.ios_slim_mode
        return [self._simslim_cmd(), mode, device_id, *self._profile(keep)]

    def prepare_pool_device(self, device_id: str) -> None:
        subprocess.run(
            [*self._slim_command(device_id), "--preserve-boot-state"],
            check=False,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=120,
        )

    def slim_device(
        self,
        device_id: str,
        *,
        preserve_boot_state: bool | None = None,
        keep: tuple[str, ...] = (),
    ) -> str:
        if preserve_boot_state is None:
            state = self._device_state(device_id)
            preserve_boot_state = state is not None and state != "Booted"
        cmd = self._slim_command(device_id, keep)
        if preserve_boot_state:
            cmd.append("--preserve-boot-state")
        proc = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=self.cfg.ios_boot_timeout_sec,
        )
        if proc.returncode != 0:
            raise RuntimeError(proc.stderr.strip() or f"simslim {cmd[1]} failed for {device_id}")
        return proc.stdout.strip() or f"slimmed {device_id}"

    def boot_and_slim(self, device_id: str, keep: tuple[str, ...] = ()) -> str:
        """Boot with the usual services off, except the ones in ``keep``.

        The next boot compares with its own profile again, so what one lease
        kept on does not stay on for the next.
        """
        if self.cfg.ios_slim_mode == "auto":
            # Boots the device itself, and only once if it is set up already.
            self.slim_device(device_id, preserve_boot_state=False, keep=keep)
            return device_id
        boot = subprocess.run(
            [self._simslim_cmd(), "boot", device_id],
            capture_output=True,
            text=True,
            timeout=self.cfg.ios_boot_timeout_sec,
        )
        if boot.returncode != 0:
            raise RuntimeError(boot.stderr.strip() or f"simslim boot failed for {device_id}")
        verify = subprocess.run(
            [self._simslim_cmd(), "verify", device_id, *self._profile(keep)],
            capture_output=True,
            text=True,
            timeout=60,
        )
        if verify.returncode != 0:
            self.slim_device(device_id, preserve_boot_state=False, keep=keep)
        return device_id

    def release_device(self, device_id: str, keep_apps: bool = False) -> bool:
        if not keep_apps:
            self._uninstall_user_apps(device_id)
            subprocess.run(
                ["xcrun", "simctl", "keychain", device_id, "reset"],
                check=False,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=30,
            )
        proc = subprocess.run(
            [self._simslim_cmd(), "shutdown", device_id],
            capture_output=True,
            text=True,
            timeout=60,
        )
        return proc.returncode == 0

    def clone_device(self, source_id: str, name: str) -> str:
        """Copy a shut down simulator; returns the UDID of the copy.

        Not plain `simctl clone`: its copies keep links into the source's
        folder. simslim repairs those, and starts the source for a moment to
        read which services it runs.
        """
        before = {dev.device_id for dev in self.list_available_strict()}
        done = subprocess.run(
            [self._simslim_cmd(), "clone", source_id, name],
            capture_output=True,
            text=True,
            timeout=600,
        )
        made = [
            dev.device_id
            for dev in self.list_available_strict()
            if dev.name == name and dev.device_id not in before
        ]
        if done.returncode != 0 or len(made) != 1:
            detail = (done.stderr or done.stdout).strip() or "no copy appeared"
            raise RuntimeError(f"simslim clone of {source_id} failed: {detail}")
        return made[0]

    def delete_clone(self, device_id: str) -> None:
        """Callers must have asked clones.deletion_refusal first."""
        done = subprocess.run(
            ["xcrun", "simctl", "delete", device_id],
            capture_output=True,
            text=True,
            timeout=120,
        )
        if done.returncode != 0:
            raise RuntimeError(done.stderr.strip() or f"could not delete {device_id}")

    def _uninstall_user_apps(self, device_id: str) -> None:
        try:
            listed = subprocess.run(
                ["xcrun", "simctl", "listapps", device_id],
                capture_output=True,
                timeout=20,
            )
            if listed.returncode != 0 or not listed.stdout:
                return
            converted = subprocess.run(
                ["plutil", "-convert", "json", "-o", "-", "-"],
                input=listed.stdout,
                capture_output=True,
                timeout=15,
            )
            apps = json.loads(converted.stdout.decode("utf-8", errors="ignore") or "{}")
        except Exception:
            return
        for bundle_id, meta in apps.items():
            if isinstance(meta, dict) and meta.get("ApplicationType") == "User":
                subprocess.run(
                    ["xcrun", "simctl", "uninstall", device_id, bundle_id],
                    check=False,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    timeout=30,
                )

    def app_running_state(self, device_id: str) -> bool | None:
        """Whether the target app runs there; None when it cannot be told."""
        if not self.cfg.app_id:
            return False
        try:
            proc = subprocess.run(
                ["xcrun", "simctl", "spawn", device_id, "launchctl", "list"],
                capture_output=True,
                text=True,
                timeout=20,
            )
        except Exception:
            return None
        if proc.returncode != 0:
            return None
        return f"UIKitApplication:{self.cfg.app_id}" in proc.stdout

    def is_app_running(self, device_id: str) -> bool:
        return self.app_running_state(device_id) is True

    def started_at(self, device_id: str) -> float | None:
        """When this simulator's own launchd started."""
        return process_start_time(
            lambda command: "launchd_sim" in command and device_id in command
        )

    def shutdown_hint(self, device: DeviceInfo) -> str:
        return f"simslim shutdown {device.device_id}"
