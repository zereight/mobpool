"""Shared service layer for mobpool CLI and GUI."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
import os
import struct
import subprocess
import time
from typing import Any, Callable, Mapping

from mobpool.claims import (
    ClaimRecord,
    OwnerInfo,
    prune_expired_claims,
    read_active_claim,
    remove_claim,
    renew_claim,
    resolve_owner,
    write_claim,
)
from mobpool.config import MobpoolConfig
from mobpool.events import (
    EVENT_ACQUIRE,
    EVENT_RELEASE,
    EVENT_RENEW,
    EVENT_RENEW_MISS,
    append_event,
)
from mobpool.lock import LockTimeoutError, acquire_lock, state_lock
from mobpool.memory import mac_free_memory_pct
from mobpool.platforms.android import AndroidAdapter
from mobpool.platforms.base import DeviceInfo, PlatformAdapter
from mobpool.platforms.ios import IOSAdapter
from mobpool.pool_store import load_pools, save_pools
from mobpool.procs import AncestorProcess, ProcessRow, capture_ancestors
from mobpool.stale import previous_lease_holder


@dataclass(frozen=True)
class ServiceResult:
    ok: bool
    exit_code: int
    message: str
    data: dict[str, Any] = field(default_factory=dict)


def default_adapters(cfg: MobpoolConfig) -> dict[str, PlatformAdapter]:
    return {
        "ios": IOSAdapter(cfg),
        "android": AndroidAdapter(cfg),
    }


def platforms_for(selection: str) -> list[str]:
    if selection == "all":
        return ["ios", "android"]
    return [selection]


def cap_for(cfg: MobpoolConfig, platform: str) -> int:
    return cfg.ios_cap if platform == "ios" else cfg.android_cap


def adapter_slim_capability(adapter: PlatformAdapter) -> tuple[bool, str]:
    cap_fn = getattr(adapter, "slim_capability", None)
    if callable(cap_fn):
        try:
            result = cap_fn()
            if isinstance(result, tuple) and len(result) == 2:
                return bool(result[0]), str(result[1])
        except Exception:
            pass
    ok, reason = adapter.is_available()
    return ok, ("available" if ok else reason)


def list_platform_devices(adapter: PlatformAdapter) -> list[DeviceInfo]:
    combined_fn = getattr(adapter, "list_all_with_metrics", None)
    if callable(combined_fn):
        return list(combined_fn())
    available = list(adapter.list_available())
    booted_by_id = {dev.device_id: dev for dev in adapter.list_booted()}
    merged: list[DeviceInfo] = []
    seen: set[str] = set()
    for dev in available:
        seen.add(dev.device_id)
        merged.append(booted_by_id.get(dev.device_id, dev))
    for device_id, dev in booted_by_id.items():
        if device_id not in seen:
            merged.append(dev)
    return merged


def resolve_device_owner(
    cfg: MobpoolConfig,
    adapter: PlatformAdapter,
    device_id: str,
    check_app: bool = True,
    *,
    match_workspace: bool = True,
    self_owners: set[str] | None = None,
) -> OwnerInfo | None:
    app_fn = adapter.is_app_running if check_app else None
    return resolve_owner(
        cfg,
        device_id,
        app_running_fn=app_fn,
        match_workspace=match_workspace,
        self_owners=self_owners,
    )


def find_device_by_id(
    adapters: dict[str, PlatformAdapter],
    device_or_runtime_id: str,
    preferred_platform: str | None = None,
) -> tuple[PlatformAdapter | None, DeviceInfo | None]:
    order = [preferred_platform] if preferred_platform else ["ios", "android"]
    for plat in order:
        adapter = adapters.get(plat)
        if adapter is None:
            continue
        ok, _ = adapter.is_available()
        if not ok:
            continue
        for dev in adapter.list_available():
            if device_or_runtime_id in (dev.device_id, dev.runtime_id):
                return adapter, dev
    return None, None


class ScreenCaptureError(RuntimeError):
    """Screen capture refused or failed; `code` names the reason."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


def ensure_screen_viewable(row: dict[str, Any]) -> None:
    """Refuse devices that are not running or belong to another session."""
    name = str(row.get("name") or row.get("device_id") or "device")
    if row.get("state") != "Booted":
        raise ScreenCaptureError("not_running", f"{name} is not running.")
    owner = row.get("owner")
    if isinstance(owner, dict) and not owner.get("is_self"):
        label = str(owner.get("label") or "another session")
        raise ScreenCaptureError(
            "not_owner", f"{name} is in use by {label}; its screen is hidden."
        )


def capture_device_screen(
    adapters: dict[str, PlatformAdapter],
    row: dict[str, Any],
) -> tuple[bytes, str]:
    """Capture one frame of the device described by a dashboard state row.

    Read-only: takes no boot or state lock. Devices owned by another
    session are refused so their screen contents stay private.
    """
    ensure_screen_viewable(row)
    name = str(row.get("name") or row.get("device_id") or "device")
    adapter = adapters.get(str(row.get("platform") or ""))
    capture_fn = getattr(adapter, "capture_screenshot", None)
    if not callable(capture_fn):
        raise ScreenCaptureError(
            "unsupported", "Screen capture is not supported for this platform."
        )
    target_id = str(row.get("target_id") or row.get("device_id") or "")
    try:
        result = capture_fn(target_id)
    except subprocess.TimeoutExpired as exc:
        raise ScreenCaptureError(
            "failed", f"Screen capture timed out for {name}."
        ) from exc
    except Exception as exc:
        raise ScreenCaptureError(
            "failed", f"Screen capture failed for {name}: {exc}"
        ) from exc
    if (
        not isinstance(result, tuple)
        or len(result) != 2
        or not isinstance(result[0], (bytes, bytearray))
        or not result[0]
    ):
        raise ScreenCaptureError("failed", f"Screen capture returned no image for {name}.")
    return bytes(result[0]), str(result[1])


class DeviceInputError(RuntimeError):
    """Input refused or failed; `code` names the reason."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


INPUT_KEYS = frozenset({"back", "home", "recents", "enter", "delete"})
INPUT_TEXT_MAX_CHARS = 500


def png_size(data: bytes) -> tuple[int, int] | None:
    """Width and height from a PNG's IHDR chunk, or None if not a PNG."""
    if len(data) < 24 or data[:8] != b"\x89PNG\r\n\x1a\n" or data[12:16] != b"IHDR":
        return None
    width, height = struct.unpack(">II", data[16:24])
    if width <= 0 or height <= 0:
        return None
    return width, height


def jpeg_size(data: bytes) -> tuple[int, int] | None:
    """Width and height from a JPEG's frame header, or None if not a JPEG.

    Walks the marker segments by their declared length, so a thumbnail
    embedded in EXIF/APPn data is never mistaken for the image itself.
    """
    if len(data) < 4 or data[:2] != b"\xff\xd8":
        return None
    pos = 2
    end = len(data)
    while pos + 4 <= end:
        if data[pos] != 0xFF:
            return None
        marker = data[pos + 1]
        if marker == 0xFF:  # fill byte
            pos += 1
            continue
        if marker == 0x01 or 0xD0 <= marker <= 0xD7:  # no payload
            pos += 2
            continue
        if marker in (0xD9, 0xDA):  # end of image / start of scan: no frame header
            return None
        length = struct.unpack(">H", data[pos + 2 : pos + 4])[0]
        if length < 2:
            return None
        # SOF0..SOF15, except DHT (C4), JPG (C8) and DAC (CC).
        if 0xC0 <= marker <= 0xCF and marker not in (0xC4, 0xC8, 0xCC):
            if length < 7 or pos + 9 > end:
                return None
            height, width = struct.unpack(">HH", data[pos + 5 : pos + 9])
            if width <= 0 or height <= 0:
                return None
            return width, height
        pos += 2 + length
    return None


def image_size(data: bytes) -> tuple[int, int] | None:
    """Pixel size of a PNG or JPEG screen frame."""
    return png_size(data) or jpeg_size(data)


def adapter_input_capability(
    adapter: PlatformAdapter | None,
) -> tuple[bool, str, list[str]]:
    """Whether the viewer can control this platform, why not, and which keys."""
    if not callable(getattr(adapter, "send_input", None)):
        return False, "Controlling this platform from mobpool is not supported yet.", []
    ok, note = True, "ok"
    cap_fn = getattr(adapter, "input_capability", None)
    if callable(cap_fn):
        try:
            result = cap_fn()
            ok, note = bool(result[0]), str(result[1])
        except Exception as exc:
            ok, note = False, str(exc)
    keys = getattr(adapter, "input_keys", INPUT_KEYS)
    return ok, note, (sorted(str(k) for k in keys if k in INPUT_KEYS) if ok else [])


def _fraction(payload: dict[str, Any], name: str) -> float:
    value = payload.get(name)
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise DeviceInputError("invalid", f"{name} must be a number between 0 and 1.")
    number = float(value)
    if not (0.0 <= number <= 1.0):  # also rejects NaN
        raise DeviceInputError("invalid", f"{name} must be a number between 0 and 1.")
    return number


def normalize_input_event(
    payload: dict[str, Any], frame_size: tuple[int, int]
) -> dict[str, Any]:
    """Validate a GUI input payload and map 0..1 positions to device pixels."""
    width, height = frame_size

    def _px(name: str, extent: int) -> int:
        return min(extent - 1, int(_fraction(payload, name) * extent))

    kind = payload.get("type")
    if kind == "tap":
        return {"type": "tap", "x": _px("x", width), "y": _px("y", height)}
    if kind == "swipe":
        duration = payload.get("duration_ms", 300)
        if isinstance(duration, bool) or not isinstance(duration, int):
            raise DeviceInputError("invalid", "duration_ms must be an integer.")
        return {
            "type": "swipe",
            "x": _px("x", width),
            "y": _px("y", height),
            "x2": _px("x2", width),
            "y2": _px("y2", height),
            "duration_ms": max(50, min(5000, duration)),
        }
    if kind == "key":
        key = payload.get("key")
        if key not in INPUT_KEYS:
            raise DeviceInputError("invalid", f"Unsupported key: {key}")
        return {"type": "key", "key": key}
    if kind == "text":
        text = payload.get("text")
        if not isinstance(text, str) or not text:
            raise DeviceInputError("invalid", "text is required.")
        if len(text) > INPUT_TEXT_MAX_CHARS:
            raise DeviceInputError(
                "invalid", f"text is limited to {INPUT_TEXT_MAX_CHARS} characters."
            )
        if any(not (" " <= ch <= "~") for ch in text):
            raise DeviceInputError(
                "invalid",
                "Only printable ASCII text can be typed (no Korean, emoji or line breaks).",
            )
        return {"type": "text", "text": text}
    raise DeviceInputError("invalid", "type must be tap, swipe, key or text.")


def ensure_device_controllable(
    adapters: dict[str, PlatformAdapter], row: dict[str, Any]
) -> Callable[[str, dict[str, Any]], None]:
    """Return the adapter's input function, or refuse.

    Stricter than viewing: the device must be running and leased by this
    session. Unowned devices stay view-only.
    """
    name = str(row.get("name") or row.get("device_id") or "device")
    if row.get("state") != "Booted":
        raise DeviceInputError("not_running", f"{name} is not running.")
    owner = row.get("owner")
    if not isinstance(owner, dict):
        raise DeviceInputError(
            "not_owner",
            f"{name} is not reserved by you; reserve it in View screen to control it.",
        )
    if not owner.get("is_self"):
        label = str(owner.get("label") or "another session")
        raise DeviceInputError("not_owner", f"{name} is in use by {label}.")
    adapter = adapters.get(str(row.get("platform") or ""))
    can_input, note, _keys = adapter_input_capability(adapter)
    if not can_input:
        raise DeviceInputError("unsupported", f"Cannot control {name}: {note}")
    return getattr(adapter, "send_input")


def send_device_input(
    adapters: dict[str, PlatformAdapter],
    row: dict[str, Any],
    event: dict[str, Any],
) -> None:
    """Forward one normalized input event to a device this session leases."""
    input_fn = ensure_device_controllable(adapters, row)
    name = str(row.get("name") or row.get("device_id") or "device")
    target_id = str(row.get("target_id") or row.get("device_id") or "")
    if event.get("type") == "key":
        adapter = adapters.get(str(row.get("platform") or ""))
        keys = adapter_input_capability(adapter)[2]
        if event.get("key") not in keys:
            raise DeviceInputError(
                "invalid", f"{name} has no {event.get('key')} key."
            )
    try:
        input_fn(target_id, event)
    except subprocess.TimeoutExpired as exc:
        raise DeviceInputError("failed", f"Input timed out for {name}.") from exc
    except Exception as exc:
        raise DeviceInputError("failed", f"Input failed for {name}: {exc}") from exc


def _owner_to_dict(owner: OwnerInfo | None) -> dict[str, Any] | None:
    if owner is None:
        return None
    return {
        "source": owner.source,
        "label": owner.label,
        "is_self": owner.is_self,
        "expires_in_sec": owner.expires_in_sec,
        "display": owner.display(),
    }


def collect_audit(
    cfg: MobpoolConfig,
    adapters: dict[str, PlatformAdapter],
    platform_sel: str,
    free_pct_fn: Callable[[], int | None] = mac_free_memory_pct,
    *,
    match_workspace: bool = True,
    self_owners: set[str] | None = None,
) -> dict[str, object]:
    prune_expired_claims(cfg)
    pools = load_pools(cfg)
    rows: list[dict[str, object]] = []
    counts: dict[str, int] = {"ios": 0, "android": 0}
    unavailable: dict[str, str] = {}

    for plat in platforms_for(platform_sel):
        adapter = adapters[plat]
        ok, reason = adapter.is_available()
        if not ok:
            unavailable[plat] = reason
            continue
        booted = adapter.list_booted()
        counts[plat] = len(booted)
        pool_set = set(pools.get(plat, []))
        for dev in booted:
            owner = resolve_device_owner(
                cfg,
                adapter,
                dev.device_id,
                check_app=True,
                match_workspace=match_workspace,
                self_owners=self_owners,
            )
            if owner is not None:
                tag = f"claimed:{owner.display()}"
                if dev.device_id in pool_set:
                    tag += " (pool)"
                is_orphan = False
            elif dev.device_id in pool_set:
                tag = "pool"
                is_orphan = False
            else:
                tag = "orphan"
                is_orphan = True
            rows.append(
                {
                    "platform": plat,
                    "device_id": dev.device_id,
                    "target_id": dev.target_id,
                    "name": dev.name,
                    "os_version": dev.os_version,
                    "ram_bytes": dev.ram_bytes,
                    "processes": dev.processes,
                    "cpu_pct": dev.cpu_pct,
                    "slim_status": dev.slim_status,
                    "tag": tag,
                    "is_orphan": is_orphan,
                    "shutdown_hint": adapter.shutdown_hint(dev),
                }
            )

    return {
        "devices": rows,
        "counts": counts,
        "total_booted": sum(counts.values()),
        "caps": {
            "ios": cfg.ios_cap,
            "android": cfg.android_cap,
            "total": cfg.total_cap,
        },
        "pools": pools,
        "free_memory_pct": free_pct_fn(),
        "min_free_pct": cfg.min_free_pct,
        "unavailable": unavailable,
    }


def collect_dashboard_state(
    cfg: MobpoolConfig,
    adapters: dict[str, PlatformAdapter],
    free_pct_fn: Callable[[], int | None] = mac_free_memory_pct,
    *,
    match_workspace: bool = False,
    self_owners: set[str] | None = None,
) -> dict[str, Any]:
    prune_expired_claims(cfg)
    pools = load_pools(cfg)

    def _collect_platform(plat: str) -> tuple[dict[str, Any], list[dict[str, Any]]]:
        adapter = adapters[plat]
        ok, reason = adapter.is_available()
        can_slim, slim_note = adapter_slim_capability(adapter)
        can_input, input_note, input_keys = adapter_input_capability(adapter)
        pool_list = pools.get(plat, [])
        pool_set = set(pool_list)
        if not ok:
            return (
                {
                    "available": False,
                    "reason": reason,
                    "booted_count": 0,
                    "installed_count": 0,
                    "cap": cap_for(cfg, plat),
                    "pool_count": len(pool_list),
                    "can_slim": False,
                    "slim_note": reason,
                    "can_input": False,
                    "input_note": reason,
                    "input_keys": [],
                },
                [],
            )

        devices = list_platform_devices(adapter)
        rows: list[dict[str, Any]] = []
        booted_count = 0
        for dev in devices:
            is_booted = dev.state == "Booted"
            if is_booted:
                booted_count += 1
            owner = resolve_device_owner(
                cfg,
                adapter,
                dev.device_id,
                check_app=is_booted,
                match_workspace=match_workspace,
                self_owners=self_owners,
            )
            in_pool = dev.device_id in pool_set
            if owner is not None:
                tag = f"claimed:{owner.display()}"
                if in_pool:
                    tag += " (pool)"
                is_orphan = False
            elif is_booted and not in_pool:
                tag = "orphan"
                is_orphan = True
            elif in_pool:
                tag = "pool"
                is_orphan = False
            else:
                tag = "available"
                is_orphan = False

            rows.append(
                {
                    "platform": plat,
                    "device_id": dev.device_id,
                    "runtime_id": dev.runtime_id,
                    "target_id": dev.target_id,
                    "name": dev.name,
                    "os_version": dev.os_version,
                    "state": dev.state,
                    "in_pool": in_pool,
                    "is_orphan": is_orphan,
                    "ram_bytes": dev.ram_bytes,
                    "processes": dev.processes,
                    "cpu_pct": dev.cpu_pct,
                    "slim_status": dev.slim_status,
                    "owner": _owner_to_dict(owner),
                    "tag": tag,
                    "shutdown_hint": adapter.shutdown_hint(dev),
                    "can_slim": can_slim,
                    "slim_note": slim_note,
                    "can_input": can_input,
                    "input_note": input_note,
                    "input_keys": input_keys,
                }
            )

        meta = {
            "available": True,
            "reason": "ok",
            "booted_count": booted_count,
            "installed_count": len(devices),
            "cap": cap_for(cfg, plat),
            "pool_count": len(pool_list),
            "can_slim": can_slim,
            "slim_note": slim_note,
            "can_input": can_input,
            "input_note": input_note,
            "input_keys": input_keys,
        }
        return meta, rows

    with ThreadPoolExecutor(max_workers=3) as executor:
        ios_future = executor.submit(_collect_platform, "ios")
        android_future = executor.submit(_collect_platform, "android")
        mem_future = executor.submit(free_pct_fn)

        ios_meta, ios_rows = ios_future.result()
        android_meta, android_rows = android_future.result()
        free_pct = mem_future.result()

    all_rows = [*ios_rows, *android_rows]
    all_rows.sort(
        key=lambda row: (
            0 if row["state"] == "Booted" else 1,
            0 if row["in_pool"] else 1,
            0 if row["platform"] == "ios" else 1,
            str(row["name"]).lower(),
            str(row["device_id"]),
        )
    )

    counts = {
        "ios": int(ios_meta["booted_count"]),
        "android": int(android_meta["booted_count"]),
    }
    total_booted = counts["ios"] + counts["android"]
    total_ram_bytes = sum(
        int(row["ram_bytes"]) for row in all_rows if row["state"] == "Booted"
    )

    return {
        "timestamp": time.time(),
        "counts": counts,
        "total_booted": total_booted,
        "total_ram_bytes": total_ram_bytes,
        "caps": {
            "ios": cfg.ios_cap,
            "android": cfg.android_cap,
            "total": cfg.total_cap,
        },
        "free_memory_pct": free_pct,
        "min_free_pct": cfg.min_free_pct,
        "platforms": {
            "ios": ios_meta,
            "android": android_meta,
        },
        "pools": pools,
        "devices": all_rows,
        "config": {
            "config_dir": str(cfg.config_dir),
            "pool_file": str(cfg.pool_file),
            "default_ttl_sec": cfg.default_ttl_sec,
            "app_id": cfg.app_id,
            "owner_label": cfg.owner_label,
            "simslim_except": cfg.simslim_except,
            "android_flags": list(cfg.android_flags),
        },
    }


def _preflight_reasons(
    cfg: MobpoolConfig,
    platform: str,
    *,
    counts: dict[str, int],
    unavailable: dict[str, str],
    free_pct: int | None,
) -> list[str]:
    reasons: list[str] = []
    if platform in unavailable:
        reasons.append(f"{platform} backend unavailable: {unavailable[platform]}")

    total_booted = sum(counts.values())
    plat_booted = int(counts.get(platform, 0))
    plat_cap = cap_for(cfg, platform)

    if total_booted >= cfg.total_cap:
        reasons.append(
            f"total cap reached ({total_booted}/{cfg.total_cap} booted across iOS + Android)"
        )
    if plat_booted >= plat_cap:
        reasons.append(f"{platform} cap reached ({plat_booted}/{plat_cap} booted)")

    if isinstance(free_pct, int) and free_pct < cfg.min_free_pct:
        reasons.append(
            f"Mac free memory {free_pct}% is below floor {cfg.min_free_pct}%"
        )

    return reasons


def evaluate_preflight_report(
    cfg: MobpoolConfig,
    platform: str,
    report: dict[str, object],
) -> tuple[bool, list[str]]:
    """Evaluate preflight reasons from an existing collect_audit() report."""
    unavailable = report["unavailable"]
    assert isinstance(unavailable, dict)
    counts_raw = report["counts"]
    assert isinstance(counts_raw, dict)
    counts = {str(key): int(value) for key, value in counts_raw.items()}  # type: ignore[arg-type]
    free_pct = report["free_memory_pct"]
    reasons = _preflight_reasons(
        cfg,
        platform,
        counts=counts,
        unavailable={str(key): str(value) for key, value in unavailable.items()},
        free_pct=free_pct if isinstance(free_pct, int) else None,  # type: ignore[arg-type]
    )
    return len(reasons) == 0, reasons


def _collect_boot_snapshot(
    adapters: dict[str, PlatformAdapter],
) -> tuple[dict[str, int], dict[str, str], dict[str, list[DeviceInfo]]]:
    """Boot counts from list_available() only, without any metrics snapshot.

    Both adapters report state="Booted" from list_available() (simctl for
    iOS, the ADB booted-serial map for Android), so callers that only need
    boot counts do not pay for simslim top / ps metric collection.
    """
    counts: dict[str, int] = {"ios": 0, "android": 0}
    unavailable: dict[str, str] = {}
    available_by_platform: dict[str, list[DeviceInfo]] = {}
    for plat in ("ios", "android"):
        adapter = adapters[plat]
        ok, reason = adapter.is_available()
        if not ok:
            unavailable[plat] = reason
            available_by_platform[plat] = []
            continue
        devices = list(adapter.list_available())
        available_by_platform[plat] = devices
        counts[plat] = sum(1 for dev in devices if dev.state == "Booted")
    return counts, unavailable, available_by_platform


def check_preflight(
    cfg: MobpoolConfig,
    adapters: dict[str, PlatformAdapter],
    platform: str,
    free_pct_fn: Callable[[], int | None] = mac_free_memory_pct,
    *,
    match_workspace: bool = True,
    self_owners: set[str] | None = None,
) -> tuple[bool, list[str], dict[str, object]]:
    report = collect_audit(
        cfg,
        adapters,
        "all",
        free_pct_fn,
        match_workspace=match_workspace,
        self_owners=self_owners,
    )
    ok, reasons = evaluate_preflight_report(cfg, platform, report)
    return ok, reasons, report


def init_pools(
    cfg: MobpoolConfig,
    adapters: dict[str, PlatformAdapter],
    platform_sel: str,
    count: int | None,
    *,
    match_workspace: bool = True,
    self_owners: set[str] | None = None,
    on_log: Callable[[str], None] | None = None,
) -> ServiceResult:
    prune_expired_claims(cfg)
    updated: dict[str, list[str]] = {}
    messages: list[str] = []

    def _emit(line: str) -> None:
        messages.append(line)
        if on_log is not None:
            on_log(line)

    for plat in platforms_for(platform_sel):
        adapter = adapters[plat]
        ok, reason = adapter.is_available()
        if not ok:
            _emit(f"[{plat}] skipped: {reason}")
            continue
        target_n = count if count is not None else cap_for(cfg, plat)
        excluded: set[str] = set()
        for dev in adapter.list_available():
            if dev.state == "Booted":
                excluded.add(dev.device_id)
                continue
            owner = resolve_device_owner(
                cfg,
                adapter,
                dev.device_id,
                check_app=False,
                match_workspace=match_workspace,
                self_owners=self_owners,
            )
            if owner is not None:
                excluded.add(dev.device_id)
        picks = adapter.select_pool(target_n, owned_ids=excluded)
        if not picks:
            _emit(f"[{plat}] no free devices found to add to pool.")
            continue
        for device_id in picks:
            _emit(f"[{plat}] preparing pool device {device_id}...")
            adapter.prepare_pool_device(device_id)
        updated[plat] = picks
        _emit(f"[{plat}] pool saved ({len(picks)}): {', '.join(picks)}")

    if updated:
        try:
            with state_lock(cfg.config_dir):
                pools = load_pools(cfg)
                for plat, picks in updated.items():
                    pools[plat] = picks
                save_pools(cfg, pools)
        except LockTimeoutError as exc:
            return ServiceResult(ok=False, exit_code=1, message=str(exc))
        _emit(f"Pool config: {cfg.pool_file}")
        return ServiceResult(
            ok=True,
            exit_code=0,
            message="\n".join(messages),
            data={"pools": pools, "updated": updated},
        )

    return ServiceResult(
        ok=False,
        exit_code=1,
        message="\n".join(messages) or "No pool devices updated.",
        data={"updated": {}},
    )


def set_pool_membership(
    cfg: MobpoolConfig,
    adapters: dict[str, PlatformAdapter],
    platform: str,
    device_or_runtime_id: str,
    in_pool: bool,
    *,
    prepare: bool = True,
    match_workspace: bool = True,
    self_owners: set[str] | None = None,
) -> ServiceResult:
    adapter = adapters.get(platform)
    if adapter is None:
        return ServiceResult(
            ok=False, exit_code=2, message=f"Unknown platform: {platform}"
        )
    ok, reason = adapter.is_available()
    if not ok:
        return ServiceResult(
            ok=False, exit_code=1, message=f"BLOCKED: {platform} unavailable ({reason})"
        )
    _, dev = find_device_by_id(
        adapters, device_or_runtime_id, preferred_platform=platform
    )
    if dev is None or dev.platform != platform:
        return ServiceResult(
            ok=False, exit_code=2, message=f"Unknown {platform} device: {device_or_runtime_id}"
        )
    canonical_id = dev.device_id
    is_booted = dev.state == "Booted"
    prepared = False

    if in_pool:
        prune_expired_claims(cfg)
        owner = resolve_device_owner(
            cfg,
            adapter,
            canonical_id,
            check_app=is_booted,
            match_workspace=match_workspace,
            self_owners=self_owners,
        )
        if owner is not None and not owner.is_self:
            return ServiceResult(
                ok=False,
                exit_code=1,
                message=(
                    f"BLOCKED: {canonical_id} is currently in use by {owner.display()}. "
                    "Wait until it is released before adding to pool."
                ),
                data={"owner": _owner_to_dict(owner), "prepared": False},
            )
        existing_pools = load_pools(cfg)
        already_in_pool = canonical_id in existing_pools.get(platform, [])
        if prepare and not is_booted and not already_in_pool:
            try:
                with acquire_lock(cfg.lock_dir):
                    adapter.prepare_pool_device(canonical_id)
                    prepared = True
            except LockTimeoutError as exc:
                return ServiceResult(ok=False, exit_code=1, message=str(exc))

    try:
        with state_lock(cfg.config_dir):
            pools = load_pools(cfg)
            current = list(pools.get(platform, []))
            if in_pool:
                if canonical_id not in current:
                    current.append(canonical_id)
            else:
                current = [item for item in current if item != canonical_id]
            pools[platform] = current
            save_pools(cfg, pools)
    except LockTimeoutError as exc:
        return ServiceResult(ok=False, exit_code=1, message=str(exc))

    verb = "Added" if in_pool else "Removed"
    prep = "to" if in_pool else "from"
    return ServiceResult(
        ok=True,
        exit_code=0,
        message=f"{verb} {canonical_id} {prep} {platform} pool.",
        data={
            "platform": platform,
            "device_id": canonical_id,
            "in_pool": in_pool,
            "prepared": prepared,
            "pools": pools,
        },
    )


def _record_acquire_event(
    cfg: MobpoolConfig,
    record: ClaimRecord,
    ancestors: tuple[AncestorProcess, ...],
    *,
    adopted: bool = False,
) -> None:
    """Append the `acquire` event for a freshly written lease.

    A lease taken on an already running device is the same event with
    ``adopted`` set, so it starts a new lease cycle like any other acquire.
    """
    extra: dict[str, Any] = {"adopted": True} if adopted else {}
    append_event(
        cfg,
        EVENT_ACQUIRE,
        device_id=record.device_id,
        platform=record.platform,
        owner=record.owner,
        workspace=record.workspace,
        ttl_sec=record.ttl_sec,
        expires_at=record.expires_at,
        session=record.session,
        ancestors=[ancestor.to_dict() for ancestor in ancestors],
        **extra,
    )


def acquire_device(
    cfg: MobpoolConfig,
    adapters: dict[str, PlatformAdapter],
    platform: str,
    ttl_sec: int | None,
    owner: str | None,
    free_pct_fn: Callable[[], int | None] = mac_free_memory_pct,
    *,
    device_id: str | None = None,
    allow_non_pool: bool = False,
    match_workspace: bool = True,
    self_owners: set[str] | None = None,
    claim_workspace: str | None = None,
    on_log: Callable[[str], None] | None = None,
) -> ServiceResult:
    adapter = adapters.get(platform)
    if adapter is None:
        return ServiceResult(
            ok=False, exit_code=2, message=f"Unknown platform: {platform}"
        )
    ok, reason = adapter.is_available()
    if not ok:
        return ServiceResult(
            ok=False,
            exit_code=2,
            message=f"BLOCKED: {platform} backend unavailable ({reason}).",
        )

    def _emit(line: str) -> None:
        if on_log is not None:
            on_log(line)

    try:
        with acquire_lock(cfg.lock_dir):
            # Lightweight preflight under the lock: boot counts only, no
            # metrics snapshot (state comes from list_available()).
            prune_expired_claims(cfg)
            boot_counts, unavailable, available_by_platform = (
                _collect_boot_snapshot(adapters)
            )
            reasons = _preflight_reasons(
                cfg,
                platform,
                counts=boot_counts,
                unavailable=unavailable,
                free_pct=free_pct_fn(),
            )
            if reasons:
                return ServiceResult(
                    ok=False,
                    exit_code=1,
                    message="BLOCKED: " + "; ".join(reasons),
                    data={"reasons": reasons},
                )

            pools = load_pools(cfg)
            pool_ids = pools.get(platform, [])
            target_available = available_by_platform[platform]
            booted_ids = {
                d.device_id for d in target_available if d.state == "Booted"
            }

            if device_id is not None:
                available = {d.device_id: d for d in target_available}
                target_dev = available.get(device_id)
                if target_dev is None:
                    return ServiceResult(
                        ok=False,
                        exit_code=2,
                        message=f"Unknown {platform} device: {device_id}",
                    )
                if target_dev.device_id in booted_ids or target_dev.state == "Booted":
                    return ServiceResult(
                        ok=False,
                        exit_code=1,
                        message=f"BLOCKED: {target_dev.device_id} is already booted.",
                    )
                in_pool = target_dev.device_id in set(pool_ids)
                if not in_pool and not allow_non_pool:
                    return ServiceResult(
                        ok=False,
                        exit_code=1,
                        message=(
                            f"BLOCKED: {target_dev.device_id} is not in the {platform} pool. "
                            "Add it to the pool first or confirm non-pool boot."
                        ),
                        data={"requires_non_pool_confirm": True},
                    )
                existing_owner = resolve_device_owner(
                    cfg,
                    adapter,
                    target_dev.device_id,
                    check_app=False,
                    match_workspace=match_workspace,
                    self_owners=self_owners,
                )
                if existing_owner is not None and not existing_owner.is_self:
                    return ServiceResult(
                        ok=False,
                        exit_code=1,
                        message=(
                            f"BLOCKED: {target_dev.device_id} is owned by "
                            f"{existing_owner.display()}."
                        ),
                        data={"owner": _owner_to_dict(existing_owner)},
                    )
                if not in_pool:
                    _emit(f"Preparing non-pool {platform} device {target_dev.device_id}...")
                    adapter.prepare_pool_device(target_dev.device_id)
                _emit(f"Booting {platform} device {target_dev.device_id}...")
                target_id = adapter.boot_and_slim(target_dev.device_id)
                ancestors = capture_ancestors()
                with state_lock(cfg.config_dir):
                    record = write_claim(
                        cfg,
                        device_id=target_dev.device_id,
                        platform=platform,
                        owner=owner,
                        ttl_sec=ttl_sec,
                        workspace=claim_workspace,
                        ancestors=ancestors,
                    )
                _record_acquire_event(cfg, record, ancestors)
                return ServiceResult(
                    ok=True,
                    exit_code=0,
                    message=(
                        f"CLAIMED {target_dev.device_id} by {record.owner} "
                        f"(ttl {record.ttl_sec}s)\nACQUIRED {target_id}"
                    ),
                    data={
                        "platform": platform,
                        "device_id": target_dev.device_id,
                        "target_id": target_id,
                        "owner": record.owner,
                        "ttl_sec": record.ttl_sec,
                        "in_pool": in_pool,
                    },
                )

            if not pool_ids:
                return ServiceResult(
                    ok=False,
                    exit_code=1,
                    message=(
                        f"No {platform} pool yet. "
                        f"Run: mobpool init --platform {platform}"
                    ),
                )

            skipped: list[str] = []
            for candidate_id in pool_ids:
                if candidate_id in booted_ids:
                    continue
                existing_owner = resolve_device_owner(
                    cfg,
                    adapter,
                    candidate_id,
                    check_app=False,
                    match_workspace=match_workspace,
                    self_owners=self_owners,
                )
                if existing_owner is not None:
                    _emit(f"SKIP {candidate_id}: owned by {existing_owner.display()}.")
                    skipped.append(candidate_id)
                    continue

                _emit(f"Booting {platform} pool device {candidate_id}...")
                target_id = adapter.boot_and_slim(candidate_id)
                ancestors = capture_ancestors()
                with state_lock(cfg.config_dir):
                    record = write_claim(
                        cfg,
                        device_id=candidate_id,
                        platform=platform,
                        owner=owner,
                        ttl_sec=ttl_sec,
                        workspace=claim_workspace,
                        ancestors=ancestors,
                    )
                _record_acquire_event(cfg, record, ancestors)
                return ServiceResult(
                    ok=True,
                    exit_code=0,
                    message=(
                        f"CLAIMED {candidate_id} by {record.owner} "
                        f"(ttl {record.ttl_sec}s)\nACQUIRED {target_id}"
                    ),
                    data={
                        "platform": platform,
                        "device_id": candidate_id,
                        "target_id": target_id,
                        "owner": record.owner,
                        "ttl_sec": record.ttl_sec,
                        "in_pool": True,
                    },
                )

            if skipped:
                return ServiceResult(
                    ok=False,
                    exit_code=1,
                    message=(
                        "BLOCKED: every free pool device is owned by another session "
                        f"({', '.join(skipped)})."
                    ),
                )
            return ServiceResult(
                ok=False,
                exit_code=1,
                message=(
                    f"BLOCKED: every {platform} pool device is already booted. "
                    "Reuse one you own, or wait."
                ),
            )
    except LockTimeoutError as exc:
        return ServiceResult(ok=False, exit_code=1, message=str(exc))
    except RuntimeError as exc:
        return ServiceResult(ok=False, exit_code=1, message=f"ERROR: {exc}")


def renew_device(
    cfg: MobpoolConfig,
    adapters: dict[str, PlatformAdapter],
    device_or_runtime_id: str,
    ttl_sec: int | None,
    force: bool = False,
    *,
    match_workspace: bool = True,
    self_owners: set[str] | None = None,
) -> ServiceResult:
    _adapter, dev = find_device_by_id(adapters, device_or_runtime_id)
    canonical_id = dev.device_id if dev else device_or_runtime_id
    try:
        with state_lock(cfg.config_dir):
            owner = resolve_owner(
                cfg,
                canonical_id,
                match_workspace=match_workspace,
                self_owners=self_owners,
            )
            if (
                owner is not None
                and owner.source == "mobpool"
                and not owner.is_self
                and not force
            ):
                return ServiceResult(
                    ok=False,
                    exit_code=1,
                    message=(
                        f"BLOCKED: {canonical_id} is owned by {owner.display()}. "
                        "Renew it from the session that acquired it."
                    ),
                    data={"requires_force": True, "owner": _owner_to_dict(owner)},
                )
            record = renew_claim(cfg, canonical_id, ttl_sec=ttl_sec)
    except LockTimeoutError as exc:
        return ServiceResult(ok=False, exit_code=1, message=str(exc))
    if record is None:
        append_event(
            cfg,
            EVENT_RENEW_MISS,
            device_id=canonical_id,
            platform=(dev.platform if dev is not None else ""),
        )
        return ServiceResult(
            ok=False,
            exit_code=1,
            message=f"No active claim found for {canonical_id}.",
        )
    remaining = record.remaining_sec()
    append_event(
        cfg,
        EVENT_RENEW,
        device_id=record.device_id,
        platform=record.platform,
        owner=record.owner,
        workspace=record.workspace,
        ttl_sec=record.ttl_sec,
        expires_at=record.expires_at,
        remaining_sec=remaining,
        session=record.session,
    )
    return ServiceResult(
        ok=True,
        exit_code=0,
        message=(
            f"RENEWED {record.device_id} by {record.owner} "
            f"(ttl {record.ttl_sec}s, {remaining}s left)"
        ),
        data={
            "device_id": record.device_id,
            "owner": record.owner,
            "ttl_sec": record.ttl_sec,
            "remaining_sec": remaining,
        },
    )


def adopt_device(
    cfg: MobpoolConfig,
    adapters: dict[str, PlatformAdapter],
    device_or_runtime_id: str,
    ttl_sec: int | None,
    owner: str | None,
    force: bool = False,
    *,
    match_workspace: bool = True,
    self_owners: set[str] | None = None,
    claim_workspace: str | None = None,
    process_table: Mapping[int, ProcessRow] | None = None,
) -> ServiceResult:
    """Lease a device that is already running and has no owner.

    Nothing is booted, so caps and free memory are not checked.  A device
    any other session owns is refused outright.  A device whose previous
    lease was never released and whose recorded processes are still alive
    is refused unless ``force`` is set: that session may still be using it.
    """
    adapter, dev = find_device_by_id(adapters, device_or_runtime_id)
    if adapter is None or dev is None:
        return ServiceResult(
            ok=False, exit_code=2, message=f"Unknown device: {device_or_runtime_id}"
        )
    canonical_id = dev.device_id
    if dev.state != "Booted":
        return ServiceResult(
            ok=False,
            exit_code=1,
            message=f"{canonical_id} is not running; start it instead.",
            data={"code": "not_running"},
        )
    try:
        with state_lock(cfg.config_dir):
            existing = resolve_device_owner(
                cfg,
                adapter,
                canonical_id,
                check_app=True,
                match_workspace=match_workspace,
                self_owners=self_owners,
            )
            if existing is not None:
                if existing.source == "mobpool" and existing.is_self:
                    return ServiceResult(
                        ok=True,
                        exit_code=0,
                        message=f"{canonical_id} is already reserved by you.",
                        data={
                            "device_id": canonical_id,
                            "owner": existing.label,
                            "already_reserved": True,
                        },
                    )
                return ServiceResult(
                    ok=False,
                    exit_code=1,
                    message=(
                        f"BLOCKED: {canonical_id} is in use by {existing.display()}."
                    ),
                    data={"code": "owned", "owner": _owner_to_dict(existing)},
                )
            if not force:
                previous = previous_lease_holder(cfg, canonical_id, process_table)
                own_labels = (
                    self_owners
                    if self_owners is not None
                    else ({cfg.owner_label} if cfg.owner_label else set())
                )
                if previous is not None and previous["owner"] not in own_labels:
                    names = ", ".join(previous["commands"]) or "unknown process"
                    return ServiceResult(
                        ok=False,
                        exit_code=1,
                        message=(
                            f"BLOCKED: the reservation of {canonical_id} by "
                            f"{previous['owner'] or 'another session'} ran out, "
                            f"but its session still looks alive ({names})."
                        ),
                        data={
                            "code": "previous_holder_alive",
                            "requires_force": True,
                            "previous": previous,
                        },
                    )
            ancestors = capture_ancestors(process_table)
            record = write_claim(
                cfg,
                device_id=canonical_id,
                platform=dev.platform,
                owner=owner,
                ttl_sec=ttl_sec,
                workspace=claim_workspace,
                ancestors=ancestors,
            )
    except LockTimeoutError as exc:
        return ServiceResult(ok=False, exit_code=1, message=str(exc))
    _record_acquire_event(cfg, record, ancestors, adopted=True)
    return ServiceResult(
        ok=True,
        exit_code=0,
        message=f"RESERVED {canonical_id} by {record.owner} (ttl {record.ttl_sec}s)",
        data={
            "device_id": canonical_id,
            "platform": dev.platform,
            "owner": record.owner,
            "ttl_sec": record.ttl_sec,
            "forced": bool(force),
        },
    )


def release_device(
    cfg: MobpoolConfig,
    adapters: dict[str, PlatformAdapter],
    device_or_runtime_id: str,
    keep_apps: bool,
    force: bool,
    *,
    match_workspace: bool = True,
    self_owners: set[str] | None = None,
) -> ServiceResult:
    adapter, dev = find_device_by_id(adapters, device_or_runtime_id)
    if adapter is None:
        return ServiceResult(
            ok=False, exit_code=2, message=f"Unknown device: {device_or_runtime_id}"
        )
    canonical_id = dev.device_id if dev else device_or_runtime_id
    force_env = os.environ.get("MOBPOOL_FORCE_RELEASE", "0") == "1"
    owner = resolve_device_owner(
        cfg,
        adapter,
        canonical_id,
        check_app=True,
        match_workspace=match_workspace,
        self_owners=self_owners,
    )
    if owner is not None and not owner.is_self and not (force or force_env):
        return ServiceResult(
            ok=False,
            exit_code=1,
            message=(
                f"BLOCKED: {canonical_id} is owned by {owner.display()}. "
                "Let that session release it (or pass --force)."
            ),
            data={"requires_force": True, "owner": _owner_to_dict(owner)},
        )

    ok = adapter.release_device(canonical_id, keep_apps=keep_apps)
    if not ok:
        return ServiceResult(
            ok=False,
            exit_code=1,
            message=f"ERROR: failed to shut down {canonical_id}.",
        )
    try:
        with state_lock(cfg.config_dir):
            claim = read_active_claim(cfg, canonical_id)
            remove_claim(cfg, canonical_id)
    except LockTimeoutError:
        claim = read_active_claim(cfg, canonical_id)
        remove_claim(cfg, canonical_id)
    append_event(
        cfg,
        EVENT_RELEASE,
        device_id=canonical_id,
        platform=(dev.platform if dev is not None else adapter.platform),
        owner=(
            claim.owner
            if claim is not None
            else (owner.label if owner is not None else "")
        ),
        workspace=(claim.workspace if claim is not None else ""),
        session=(claim.session if claim is not None else ""),
        force=bool(force or force_env),
        keep_apps=bool(keep_apps),
        owner_source=(owner.source if owner is not None else ""),
    )
    return ServiceResult(
        ok=True,
        exit_code=0,
        message=f"RELEASED {canonical_id}",
        data={"device_id": canonical_id, "keep_apps": keep_apps},
    )


def slim_device(
    cfg: MobpoolConfig,
    adapters: dict[str, PlatformAdapter],
    device_or_runtime_id: str,
    platform: str | None = None,
    *,
    force: bool = False,
    match_workspace: bool = True,
    self_owners: set[str] | None = None,
) -> ServiceResult:
    adapter, dev = find_device_by_id(
        adapters, device_or_runtime_id, preferred_platform=platform
    )
    if adapter is None:
        return ServiceResult(
            ok=False, exit_code=2, message=f"Unknown device: {device_or_runtime_id}"
        )
    canonical_id = dev.device_id if dev else device_or_runtime_id
    is_booted = dev is not None and dev.state == "Booted"
    force_env = os.environ.get("MOBPOOL_FORCE_RELEASE", "0") == "1"
    owner = resolve_device_owner(
        cfg,
        adapter,
        canonical_id,
        check_app=is_booted,
        match_workspace=match_workspace,
        self_owners=self_owners,
    )
    if owner is not None and not owner.is_self and not (force or force_env):
        return ServiceResult(
            ok=False,
            exit_code=1,
            message=(
                f"BLOCKED: {canonical_id} is owned by {owner.display()}. "
                "Slimming may boot or reboot the device (pass --force to override)."
            ),
            data={"requires_force": True, "owner": _owner_to_dict(owner)},
        )
    try:
        output = adapter.slim_device(canonical_id)
        return ServiceResult(
            ok=True,
            exit_code=0,
            message=output,
            data={"device_id": canonical_id, "platform": adapter.platform},
        )
    except RuntimeError as exc:
        return ServiceResult(ok=False, exit_code=1, message=f"ERROR: {exc}")
