"""iOS Simulator adapter wrapping xcrun simctl and simslim."""

from __future__ import annotations

import json
from pathlib import Path
import plistlib
import re
import shutil
import subprocess
import tempfile

from mobpool.config import MobpoolConfig
from mobpool.platforms.axe_session import AxeSessionPool
from mobpool.platforms.base import DeviceInfo, find_tool


def find_simslim() -> str | None:
    """Locate simslim on PATH or in standard Homebrew dirs (Finder PATH)."""
    return find_tool("simslim")


def find_axe() -> str | None:
    """Locate the optional AXe CLI used to forward input to simulators."""
    return find_tool("axe")


# Keys the viewer can press on a simulator. iOS has no Back or Recents.
IOS_INPUT_KEYS = frozenset({"home", "enter", "delete"})
# USB HID usage ids taken by `axe key`.
_AXE_HID_KEYCODES: dict[str, int] = {"enter": 40, "delete": 42}


def parse_screen_scale(capabilities: object) -> float | None:
    """Pixels per point from a device type's capabilities.plist content."""
    if not isinstance(capabilities, dict):
        return None
    caps = capabilities.get("capabilities")
    if not isinstance(caps, dict):
        return None
    candidates: list[object] = []
    dims = caps.get("ScreenDimensionsCapability")
    if isinstance(dims, dict):
        candidates.append(dims.get("main-screen-scale"))
    displays = caps.get("displays")
    if isinstance(displays, list) and displays and isinstance(displays[0], dict):
        candidates.append(displays[0].get("scale"))
    for value in candidates:
        if isinstance(value, bool):
            continue
        try:
            scale = float(value)  # type: ignore[arg-type]
        except (TypeError, ValueError):
            continue
        if 1.0 <= scale <= 4.0:
            return scale
    return None


def build_axe_commands(
    event: dict[str, object], scale: float
) -> list[tuple[list[str], str | None]]:
    """Translate one validated input event into `axe` argument lists.

    Event positions are screenshot pixels; AXe takes points, so they are
    divided by `scale`. Text travels on stdin, never as an argument, so
    text starting with "-" cannot be read as an option.
    """
    if scale <= 0:
        raise ValueError("scale must be positive")

    def _pt(name: str) -> str:
        return f"{int(event[name]) / scale:.1f}"  # type: ignore[call-overload]

    kind = event.get("type")
    if kind == "tap":
        return [(["tap", "-x", _pt("x"), "-y", _pt("y")], None)]
    if kind == "swipe":
        seconds = int(event["duration_ms"]) / 1000.0  # type: ignore[call-overload]
        return [
            (
                [
                    "swipe",
                    "--start-x", _pt("x"),
                    "--start-y", _pt("y"),
                    "--end-x", _pt("x2"),
                    "--end-y", _pt("y2"),
                    "--duration", f"{seconds:.2f}",
                ],
                None,
            )
        ]
    if kind == "key":
        key = str(event.get("key"))
        if key == "home":
            return [(["button", "home"], None)]
        keycode = _AXE_HID_KEYCODES.get(key)
        if keycode is None:
            raise ValueError(f"Unsupported key: {event.get('key')}")
        return [(["key", str(keycode)], None)]
    if kind == "text":
        text = str(event.get("text") or "")
        if not text or any(not (" " <= ch <= "~") for ch in text):
            raise ValueError("Only printable ASCII text can be typed.")
        return [(["type", "--stdin"], text)]
    raise ValueError(f"Unsupported input type: {kind}")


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

    input_keys = IOS_INPUT_KEYS

    def __init__(self, cfg: MobpoolConfig) -> None:
        self.cfg = cfg
        self._scale_by_device: dict[str, float] = {}
        # Long-lived axe helpers for the GUI viewer; nothing starts until a
        # viewer asks for a stream frame or sends a touch.
        self._axe_pool = AxeSessionPool(lambda: find_axe())

    def stream_frame(
        self, device_id: str, after: int | None = None, timeout_sec: float = 1.0
    ) -> tuple[bytes, str, int, float] | None:
        """Newest frame of a live screen stream: (jpeg, mime, number, scale).

        `scale` is the frame's size relative to a full screenshot. Waits up
        to `timeout_sec` for a frame newer than `after`. None means there is
        no usable stream and the caller should use `capture_screenshot`.
        """
        got = self._axe_pool.frame(device_id, after, timeout_sec)
        if got is None:
            return None
        return got[0], "image/jpeg", got[1], got[2]

    def close_sessions(self, device_id: str | None = None) -> None:
        """Stop the viewer's helper processes for one device, or for good."""
        if device_id is None:
            self._axe_pool.close()
        else:
            self._axe_pool.close_device(device_id)

    def _simslim_cmd(self) -> str:
        return find_simslim() or "simslim"

    def is_available(self) -> tuple[bool, str]:
        if not shutil.which("xcrun"):
            return False, "missing xcrun (install Xcode)"
        if not find_simslim():
            return False, "missing simslim (brew install mobai-app/tap/simslim)"
        return True, "ok"

    def slim_capability(self) -> tuple[bool, str]:
        if find_simslim():
            return True, "simslim"
        return False, "simslim not installed"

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

    def list_available(self) -> list[DeviceInfo]:
        devs_map = self._simctl_json("available").get("devices", {})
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
                    )
                )
        return result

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

    def capture_screenshot(
        self, device_id: str, timeout_sec: float = 5.0
    ) -> tuple[bytes, str]:
        """Return one JPEG frame of a booted simulator's screen.

        simctl documents "-" as stdout, but some Xcode versions (seen on
        27.2) write a file literally named "-" instead, so the frame goes
        through a private temporary file.
        """
        with tempfile.TemporaryDirectory(prefix="mobpool-screen-") as tmp:
            out_path = Path(tmp) / "frame.jpg"
            proc = subprocess.run(
                [
                    "xcrun",
                    "simctl",
                    "io",
                    device_id,
                    "screenshot",
                    "--type=jpeg",
                    str(out_path),
                ],
                capture_output=True,
                timeout=timeout_sec,
            )
            data = out_path.read_bytes() if out_path.is_file() else b""
        if proc.returncode != 0 or not data:
            detail = proc.stderr.decode("utf-8", "replace").strip()
            raise RuntimeError(detail or f"simctl screenshot failed for {device_id}")
        return data, "image/jpeg"

    def input_capability(self) -> tuple[bool, str]:
        """Only checks that AXe exists; a broken install surfaces on first use."""
        if find_axe():
            return True, "axe"
        return False, "install AXe to control iOS simulators (brew install cameroncooke/axe/axe)"

    def _screen_scale(self, device_id: str) -> float:
        """Pixels per point of a simulator, read once from its device type."""
        cached = self._scale_by_device.get(device_id)
        if cached is not None:
            return cached
        type_id = ""
        for devs in self._simctl_json().get("devices", {}).values():  # type: ignore[union-attr]
            for dev in devs:
                if dev.get("udid") == device_id:
                    type_id = str(dev.get("deviceTypeIdentifier") or "")
        scale: float | None = None
        if type_id:
            try:
                proc = subprocess.run(
                    ["xcrun", "simctl", "list", "devicetypes", "--json"],
                    capture_output=True,
                    text=True,
                    timeout=25,
                )
                for entry in json.loads(proc.stdout or "{}").get("devicetypes", []):
                    if entry.get("identifier") != type_id:
                        continue
                    plist_path = (
                        Path(str(entry.get("bundlePath") or ""))
                        / "Contents"
                        / "Resources"
                        / "capabilities.plist"
                    )
                    scale = parse_screen_scale(plistlib.loads(plist_path.read_bytes()))
            except Exception:
                scale = None
        if scale is None:
            raise RuntimeError(f"cannot determine the screen scale of {device_id}")
        self._scale_by_device[device_id] = scale
        return scale

    def send_input(
        self, device_id: str, event: dict[str, object], timeout_sec: float = 5.0
    ) -> None:
        """Forward one validated input event to a booted simulator via AXe.

        Coordinates arrive as screenshot pixels in the current orientation
        and are converted to the points AXe expects.
        """
        axe = find_axe()
        if not axe:
            raise RuntimeError("AXe is not installed")
        commands = build_axe_commands(event, self._screen_scale(device_id))
        if event.get("type") == "swipe":
            # A swipe runs for its whole duration before axe returns.
            timeout_sec = max(timeout_sec, int(event["duration_ms"]) / 1000.0 + 3.0)  # type: ignore[call-overload]
        for args, stdin_text in commands:
            # Touches and keys reuse one `axe serve` process per simulator.
            # Text stays one-shot: it must travel on stdin, which serve
            # uses for its commands.
            if stdin_text is None and self._axe_pool.send(device_id, args, timeout_sec):
                continue
            proc = subprocess.run(
                [axe, *args, "--udid", device_id],
                input=stdin_text.encode("ascii") if stdin_text is not None else None,
                stdin=subprocess.DEVNULL if stdin_text is None else None,
                capture_output=True,
                timeout=timeout_sec,
            )
            if proc.returncode != 0:
                detail = (proc.stderr or proc.stdout).decode("utf-8", "replace").strip()
                raise RuntimeError(detail or f"axe input failed for {device_id}")

    def prepare_pool_device(self, device_id: str) -> None:
        subprocess.run(
            [
                self._simslim_cmd(),
                "on",
                device_id,
                "--except",
                self.cfg.simslim_except,
                "--preserve-boot-state",
            ],
            check=False,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=120,
        )

    def slim_device(
        self, device_id: str, *, preserve_boot_state: bool | None = None
    ) -> str:
        if preserve_boot_state is None:
            state = self._device_state(device_id)
            preserve_boot_state = state is not None and state != "Booted"
        cmd = [self._simslim_cmd(), "on", device_id, "--except", self.cfg.simslim_except]
        if preserve_boot_state:
            cmd.append("--preserve-boot-state")
        proc = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=120,
        )
        if proc.returncode != 0:
            raise RuntimeError(proc.stderr.strip() or f"simslim on failed for {device_id}")
        return proc.stdout.strip() or f"slimmed {device_id}"

    def boot_and_slim(self, device_id: str) -> str:
        boot = subprocess.run(
            [self._simslim_cmd(), "boot", device_id],
            capture_output=True,
            text=True,
            timeout=120,
        )
        if boot.returncode != 0:
            raise RuntimeError(boot.stderr.strip() or f"simslim boot failed for {device_id}")
        verify = subprocess.run(
            [self._simslim_cmd(), "verify", device_id, "--except", self.cfg.simslim_except],
            capture_output=True,
            text=True,
            timeout=60,
        )
        if verify.returncode != 0:
            self.slim_device(device_id, preserve_boot_state=False)
        return device_id

    def release_device(self, device_id: str, keep_apps: bool = False) -> bool:
        self.close_sessions(device_id)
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

    def is_app_running(self, device_id: str) -> bool:
        if not self.cfg.app_id:
            return False
        try:
            proc = subprocess.run(
                ["xcrun", "simctl", "spawn", device_id, "launchctl", "list"],
                capture_output=True,
                text=True,
                timeout=20,
            )
            return f"UIKitApplication:{self.cfg.app_id}" in proc.stdout
        except Exception:
            return False

    def shutdown_hint(self, device: DeviceInfo) -> str:
        return f"simslim shutdown {device.device_id}"
