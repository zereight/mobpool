"""Zero-dependency local web GUI server for unified iOS & Android management."""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass, field
import errno
import hmac
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
import secrets
import signal
import socket
import sys
import threading
import time
from typing import Any, Callable
from urllib.parse import parse_qs, urlparse
import uuid
import webbrowser

from mobpool.config import MobpoolConfig
from mobpool.gui_assets import APP_JS, STYLES_CSS, render_index_html
from mobpool.memory import mac_free_memory_pct
from mobpool.platforms.base import PlatformAdapter
from mobpool.service import (
    DeviceInputError,
    ScreenCaptureError,
    ServiceResult,
    acquire_device,
    adopt_device,
    find_device_by_id,
    capture_device_screen,
    collect_dashboard_state,
    default_adapters,
    ensure_device_controllable,
    ensure_screen_viewable,
    init_pools,
    normalize_input_event,
    image_size,
    release_device,
    renew_device,
    resolve_device_owner,
    send_device_input,
    set_pool_membership,
    slim_device,
)

ALLOWED_BIND_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})
MAX_BODY_BYTES = 65536
CSP_HEADER = (
    "default-src 'self'; script-src 'self'; style-src 'self'; "
    "img-src 'self' data: blob:; object-src 'none'; base-uri 'none'; frame-ancestors 'none'"
)

# Screen viewer: a frame younger than this is shared between requests, and a
# request waits at most this long for the device's in-flight capture.
SCREEN_FRAME_TTL_SEC = 0.4
SCREEN_WAIT_TIMEOUT_SEC = 6.0
# With a live stream, a request that names the frame it already has waits
# up to this long for a newer one (long poll).
SCREEN_STREAM_WAIT_SEC = 1.0
# Collecting the device list can take seconds with many devices booted, so
# frames reuse a dashboard snapshot up to this old (the page refreshes it
# every 8s anyway). Lease ownership is still re-read for every frame.
SCREEN_STATE_MAX_AGE_SEC = 20.0
SCREEN_ERROR_STATUS = {
    "not_found": HTTPStatus.NOT_FOUND,
    "not_running": HTTPStatus.CONFLICT,
    "not_owner": HTTPStatus.FORBIDDEN,
    "unsupported": HTTPStatus.NOT_IMPLEMENTED,
    "busy": HTTPStatus.TOO_MANY_REQUESTS,
    "failed": HTTPStatus.BAD_GATEWAY,
    "invalid": HTTPStatus.BAD_REQUEST,
}


class JobConflictError(RuntimeError):
    """Raised when a conflicting mutating job is already in flight."""


@dataclass
class JobRecord:
    id: str
    action: str
    label: str
    platform: str
    device_id: str
    conflict_keys: tuple[str, ...]
    status: str = "running"
    started_at: float = field(default_factory=time.time)
    finished_at: float | None = None
    message: str = ""
    exit_code: int | None = None
    data: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "action": self.action,
            "label": self.label,
            "platform": self.platform,
            "device_id": self.device_id,
            "status": self.status,
            "started_at": self.started_at,
            "finished_at": self.finished_at,
            "message": self.message,
            "exit_code": self.exit_code,
            "data": self.data,
        }


@dataclass
class ScreenFrame:
    """One frame for the viewer. `seq` is set only for live stream frames."""

    body: bytes
    content_type: str
    seq: int | None = None


@dataclass
class _ScreenSlot:
    """Per-device capture gate: one capture subprocess at a time."""

    lock: threading.Lock = field(default_factory=threading.Lock)
    frame: tuple[bytes, str] | None = None
    captured_at: float = 0.0
    # Full-resolution pixel size of the screen in the last frame the viewer
    # saw; clicks are mapped onto it. A scaled-down stream frame is recorded
    # at its full size, so stream and screenshot frames share one space.
    size: tuple[int, int] | None = None
    input_lock: threading.Lock = field(default_factory=threading.Lock)


def validate_bind_host(host: str) -> str:
    cleaned = host.strip()
    if cleaned not in ALLOWED_BIND_HOSTS:
        allowed = ", ".join(sorted(ALLOWED_BIND_HOSTS))
        raise ValueError(
            f"Refusing to bind non-loopback host '{host}'. "
            f"Only loopback hosts are allowed: {allowed}."
        )
    return cleaned


def _format_url_host(host: str) -> str:
    return f"[{host}]" if ":" in host else host


def _allowed_hosts_and_origins(host: str, port: int) -> tuple[frozenset[str], frozenset[str]]:
    if host == "::1":
        hosts = frozenset({f"[::1]:{port}", f"localhost:{port}"})
    else:
        hosts = frozenset({f"127.0.0.1:{port}", f"localhost:{port}"})
    origins = frozenset({f"http://{item}" for item in hosts})
    return hosts, origins


class MobpoolDashboardController:
    """Coordinates single-flight state snapshots, async jobs, and GUI ownership."""

    def __init__(
        self,
        cfg: MobpoolConfig,
        adapters: dict[str, PlatformAdapter] | None = None,
        free_pct_fn: Callable[[], int | None] = mac_free_memory_pct,
        *,
        cache_ttl_sec: float = 3.0,
        csrf_token: str | None = None,
    ) -> None:
        self.cfg = cfg
        self.adapters = adapters or default_adapters(cfg)
        self.free_pct_fn = free_pct_fn
        self.cache_ttl_sec = max(0.0, float(cache_ttl_sec))
        self.csrf_token = csrf_token or secrets.token_urlsafe(32)
        self.default_owner = cfg.owner_label or "mobpool-gui"

        self._state_lock = threading.Lock()
        self._cached_state: dict[str, Any] | None = None
        self._cached_at: float = 0.0
        self._collecting_event: threading.Event | None = None

        self._jobs_lock = threading.Lock()
        self._jobs_by_id: dict[str, JobRecord] = {}
        self._in_flight: dict[str, JobRecord] = {}
        self._recent_jobs: deque[JobRecord] = deque(maxlen=30)
        self._self_owners: set[str] = {self.default_owner}

        self._screen_slots_lock = threading.Lock()
        self._screen_slots: dict[str, _ScreenSlot] = {}

    def snapshot_self_owners(self) -> set[str]:
        with self._jobs_lock:
            return set(self._self_owners)

    def register_self_owner(self, owner: str) -> None:
        cleaned = owner.strip()
        if not cleaned:
            return
        with self._jobs_lock:
            self._self_owners.add(cleaned)

    def invalidate_cache(self) -> None:
        with self._state_lock:
            self._cached_state = None
            self._cached_at = 0.0

    def get_state(self, force_refresh: bool = False) -> dict[str, Any]:
        while True:
            wait_event: threading.Event | None = None
            is_leader = False
            with self._state_lock:
                now = time.monotonic()
                if (
                    not force_refresh
                    and self._cached_state is not None
                    and (now - self._cached_at) < self.cache_ttl_sec
                ):
                    base = dict(self._cached_state)
                    break
                if self._collecting_event is not None:
                    wait_event = self._collecting_event
                else:
                    self._collecting_event = threading.Event()
                    is_leader = True

            if wait_event is not None:
                wait_event.wait(timeout=30.0)
                force_refresh = False
                continue

            if is_leader:
                try:
                    fresh = collect_dashboard_state(
                        self.cfg,
                        self.adapters,
                        self.free_pct_fn,
                        match_workspace=False,
                        self_owners=self.snapshot_self_owners(),
                    )
                    with self._state_lock:
                        self._cached_state = fresh
                        self._cached_at = time.monotonic()
                        ev = self._collecting_event
                        self._collecting_event = None
                        if ev is not None:
                            ev.set()
                    base = dict(fresh)
                    break
                except Exception:
                    with self._state_lock:
                        ev = self._collecting_event
                        self._collecting_event = None
                        if ev is not None:
                            ev.set()
                    raise

        with self._jobs_lock:
            base["in_flight"] = [job.to_dict() for job in self._in_flight.values()]
            base["recent_jobs"] = [job.to_dict() for job in self._recent_jobs]
            base["gui_owner"] = self.default_owner
        return base

    def _screen_row(self, device_id: str) -> tuple[dict[str, Any], _ScreenSlot]:
        """Find a device in a recent snapshot and refresh its lease owner.

        The snapshot may be stale, so the lease is re-read from the claim
        files (no subprocess) on every call: a device another session just
        leased is hidden, and stops accepting input, on the next request.
        """
        cleaned = device_id.strip()
        if not cleaned:
            raise ValueError("device_id is required.")
        with self._state_lock:
            state = self._cached_state
            if (
                state is not None
                and (time.monotonic() - self._cached_at) >= SCREEN_STATE_MAX_AGE_SEC
            ):
                state = None
        if state is None:
            state = self.get_state()
        row = next(
            (
                dev
                for dev in state["devices"]
                if cleaned in (dev.get("device_id"), dev.get("runtime_id"))
            ),
            None,
        )
        if row is None:
            raise ScreenCaptureError("not_found", f"Device not found: {cleaned}")
        key = str(row["device_id"])
        adapter = self.adapters.get(str(row.get("platform") or ""))
        if adapter is not None:
            lease = resolve_device_owner(
                self.cfg,
                adapter,
                key,
                check_app=False,
                match_workspace=False,
                self_owners=self.snapshot_self_owners(),
            )
            if lease is not None:
                row = {**row, "owner": {"is_self": lease.is_self, "label": lease.label}}
            elif isinstance(row.get("owner"), dict) and row["owner"].get("is_self"):
                # The snapshot's own lease has since expired or been released.
                row = {**row, "owner": None}
        with self._screen_slots_lock:
            slot = self._screen_slots.setdefault(key, _ScreenSlot())
        return row, slot

    def close(self) -> None:
        """Stop helper processes the adapters keep for the screen viewer."""
        for adapter in self.adapters.values():
            self._close_sessions(adapter, None)

    @staticmethod
    def _close_sessions(adapter: PlatformAdapter | None, target_id: str | None) -> None:
        close_fn = getattr(adapter, "close_sessions", None)
        if callable(close_fn):
            try:
                close_fn(target_id)
            except Exception:
                pass

    def _stream_frame(
        self, row: dict[str, Any], slot: _ScreenSlot, after: int | None
    ) -> ScreenFrame | None:
        """A frame from the platform's live stream, when it has one."""
        adapter = self.adapters.get(str(row.get("platform") or ""))
        stream_fn = getattr(adapter, "stream_frame", None)
        if not callable(stream_fn):
            return None
        target_id = str(row.get("target_id") or row.get("device_id") or "")
        try:
            got = stream_fn(target_id, after, SCREEN_STREAM_WAIT_SEC)
        except Exception:
            return None
        if not isinstance(got, tuple) or len(got) != 4:
            return None
        body, content_type, seq, scale = got
        if not isinstance(body, (bytes, bytearray)) or not body:
            return None
        size = image_size(bytes(body))
        if size is None or not isinstance(scale, (int, float)) or not 0 < scale <= 1:
            return None
        # Set together with the frame it describes, so a later screenshot
        # frame can never be read with a stream frame's scale.
        slot.size = (round(size[0] / scale), round(size[1] / scale))
        return ScreenFrame(bytes(body), str(content_type), int(seq))

    def capture_screen(self, device_id: str) -> tuple[bytes, str]:
        frame = self.screen_frame(device_id)
        return frame.body, frame.content_type

    def screen_frame(self, device_id: str, after: int | None = None) -> ScreenFrame:
        """Return one screen frame of a running device this GUI may view.

        The device is looked up in a recent dashboard snapshot, so a polling
        viewer never re-lists devices per frame. A platform with a live
        stream answers from it, waiting briefly for a frame newer than
        `after`. Otherwise captures are single-flight per device: concurrent
        requests wait for and share one frame.
        """
        row, slot = self._screen_row(device_id)
        # Checked on every request, before any frame can be returned.
        try:
            ensure_screen_viewable(row)
        except ScreenCaptureError:
            self._close_sessions(
                self.adapters.get(str(row.get("platform") or "")),
                str(row.get("target_id") or row.get("device_id") or ""),
            )
            raise
        # The stream has its own wait; the capture lock is not held for it.
        live = self._stream_frame(row, slot, after)
        if live is not None:
            return live
        if not slot.lock.acquire(timeout=SCREEN_WAIT_TIMEOUT_SEC):
            raise ScreenCaptureError(
                "busy", "A screen capture for this device is still running."
            )
        try:
            if (
                slot.frame is not None
                and (time.monotonic() - slot.captured_at) < SCREEN_FRAME_TTL_SEC
            ):
                return ScreenFrame(*slot.frame)
            slot.frame = None
            frame = capture_device_screen(self.adapters, row)
            slot.frame = frame
            slot.captured_at = time.monotonic()
            slot.size = image_size(frame[0])
            return ScreenFrame(*frame)
        finally:
            slot.lock.release()

    def action_input(self, payload: dict[str, Any]) -> None:
        """Forward a tap, swipe, key or text to a device this GUI leases.

        Positions arrive as 0..1 fractions of the frame the viewer shows and
        are mapped onto that frame's pixel size. Inputs for one device run
        one at a time, in arrival order.
        """
        row, slot = self._screen_row(str(payload.get("device_id") or ""))
        ensure_device_controllable(self.adapters, row)
        if not slot.input_lock.acquire(timeout=SCREEN_WAIT_TIMEOUT_SEC):
            raise DeviceInputError("busy", "A previous input is still running.")
        try:
            size = slot.size
            if size is None and payload.get("type") in ("tap", "swipe"):
                raise DeviceInputError(
                    "unsupported", "Open the device screen before sending touches."
                )
            event = normalize_input_event(payload, size or (1, 1))
            send_device_input(self.adapters, row, event)
        finally:
            slot.input_lock.release()

    def get_job(self, job_id: str) -> dict[str, Any] | None:
        with self._jobs_lock:
            job = self._jobs_by_id.get(job_id)
            return job.to_dict() if job is not None else None

    def _has_conflict_locked(self, keys: tuple[str, ...]) -> JobRecord | None:
        key_set = set(keys)
        for running in self._in_flight.values():
            running_keys = set(running.conflict_keys)
            if "global:init" in key_set or "global:init" in running_keys:
                return running
            if key_set & running_keys:
                return running
        return None

    def start_job(
        self,
        *,
        action: str,
        label: str,
        platform: str,
        device_id: str,
        conflict_keys: tuple[str, ...],
        runner: Callable[[], ServiceResult],
        on_success: Callable[[ServiceResult], None] | None = None,
    ) -> dict[str, Any]:
        job = JobRecord(
            id=uuid.uuid4().hex[:12],
            action=action,
            label=label,
            platform=platform,
            device_id=device_id,
            conflict_keys=conflict_keys,
        )
        with self._jobs_lock:
            conflict = self._has_conflict_locked(conflict_keys)
            if conflict is not None:
                raise JobConflictError(
                    f"Another operation is already running: {conflict.label}"
                )
            self._in_flight[job.id] = job
            self._jobs_by_id[job.id] = job
            self._recent_jobs.appendleft(job)

        self.invalidate_cache()

        def _worker() -> None:
            try:
                result = runner()
                if result.ok and on_success is not None:
                    on_success(result)
                with self._jobs_lock:
                    job.status = "succeeded" if result.ok else "failed"
                    job.message = result.message
                    job.exit_code = result.exit_code
                    job.data = dict(result.data)
                    job.finished_at = time.time()
                    self._in_flight.pop(job.id, None)
            except Exception as exc:
                with self._jobs_lock:
                    job.status = "failed"
                    job.message = f"ERROR: {exc}"
                    job.exit_code = 1
                    job.finished_at = time.time()
                    self._in_flight.pop(job.id, None)
            finally:
                self.invalidate_cache()

        thread = threading.Thread(
            target=_worker, name=f"mobpool-job-{job.id}", daemon=True
        )
        thread.start()
        return job.to_dict()

    def record_sync_event(
        self,
        *,
        action: str,
        label: str,
        platform: str,
        device_id: str,
        result: ServiceResult,
    ) -> None:
        now = time.time()
        job = JobRecord(
            id=uuid.uuid4().hex[:12],
            action=action,
            label=label,
            platform=platform,
            device_id=device_id,
            conflict_keys=(),
            status="succeeded" if result.ok else "failed",
            started_at=now,
            finished_at=now,
            message=result.message,
            exit_code=result.exit_code,
            data=dict(result.data),
        )
        with self._jobs_lock:
            self._jobs_by_id[job.id] = job
            self._recent_jobs.appendleft(job)
        self.invalidate_cache()

    def action_acquire(self, payload: dict[str, Any]) -> dict[str, Any]:
        platform = str(payload.get("platform", "")).strip()
        if platform not in ("ios", "android"):
            raise ValueError("platform must be 'ios' or 'android'.")
        device_id_raw = payload.get("device_id")
        device_id = str(device_id_raw).strip() if device_id_raw else None
        allow_non_pool = bool(payload.get("allow_non_pool", False))
        owner_raw = str(payload.get("owner") or "").strip()
        owner = owner_raw or self.default_owner
        ttl_raw = payload.get("ttl_sec")
        ttl_sec: int | None = None
        if ttl_raw is not None and ttl_raw != "":
            if isinstance(ttl_raw, bool) or not isinstance(ttl_raw, int):
                raise ValueError("ttl_sec must be an integer.")
            ttl_sec = max(60, ttl_raw)

        keys = [f"acquire:{platform}"]
        if device_id:
            keys.append(f"device:{device_id}")
        plat_label = "iOS" if platform == "ios" else "Android"
        if device_id and allow_non_pool:
            label = f"First-time slim setup & starting {device_id}"
        elif device_id:
            label = f"Starting {device_id}"
        else:
            label = f"Starting {plat_label}"

        def _run() -> ServiceResult:
            return acquire_device(
                self.cfg,
                self.adapters,
                platform=platform,
                ttl_sec=ttl_sec,
                owner=owner,
                free_pct_fn=self.free_pct_fn,
                device_id=device_id,
                allow_non_pool=allow_non_pool,
                match_workspace=False,
                self_owners=self.snapshot_self_owners(),
                claim_workspace="",
            )

        def _on_ok(res: ServiceResult) -> None:
            claimed_owner = str(res.data.get("owner") or owner)
            self.register_self_owner(claimed_owner)

        return self.start_job(
            action="acquire",
            label=label,
            platform=platform,
            device_id=device_id or "",
            conflict_keys=tuple(keys),
            runner=_run,
            on_success=_on_ok,
        )

    def action_renew(self, payload: dict[str, Any]) -> ServiceResult:
        device_id = str(payload.get("device_id") or "").strip()
        if not device_id:
            raise ValueError("device_id is required.")
        ttl_raw = payload.get("ttl_sec")
        ttl_sec: int | None = None
        if ttl_raw is not None and ttl_raw != "":
            if isinstance(ttl_raw, bool) or not isinstance(ttl_raw, int):
                raise ValueError("ttl_sec must be an integer.")
            ttl_sec = max(60, ttl_raw)

        with self._jobs_lock:
            conflict = self._has_conflict_locked((f"device:{device_id}",))
            if conflict is not None:
                raise JobConflictError(
                    f"Another operation is already running: {conflict.label}"
                )

        result = renew_device(
            self.cfg,
            self.adapters,
            device_id,
            ttl_sec,
            match_workspace=False,
            self_owners=self.snapshot_self_owners(),
        )
        self.record_sync_event(
            action="renew",
            label=f"Renew {device_id}",
            platform="",
            device_id=device_id,
            result=result,
        )
        return result

    def action_adopt(self, payload: dict[str, Any]) -> ServiceResult:
        """Reserve an already running, unowned device for this dashboard."""
        device_id = str(payload.get("device_id") or "").strip()
        if not device_id:
            raise ValueError("device_id is required.")
        force = bool(payload.get("force", False))
        # A runtime id (emulator-5554) must lock the same key as the device id.
        _adapter, found = find_device_by_id(self.adapters, device_id)
        if found is not None:
            device_id = found.device_id

        with self._jobs_lock:
            conflict = self._has_conflict_locked((f"device:{device_id}",))
            if conflict is not None:
                raise JobConflictError(
                    f"Another operation is already running: {conflict.label}"
                )

        result = adopt_device(
            self.cfg,
            self.adapters,
            device_id,
            ttl_sec=None,
            owner=self.default_owner,
            force=force,
            match_workspace=False,
            self_owners=self.snapshot_self_owners(),
            claim_workspace="",
        )
        if result.data.get("code") == "previous_holder_alive":
            # Not a failure yet: the dashboard asks once more, then retries.
            return result
        self.record_sync_event(
            action="adopt",
            label=f"Reserve {device_id}",
            platform=str(result.data.get("platform") or ""),
            device_id=str(result.data.get("device_id") or device_id),
            result=result,
        )
        return result

    def action_release(self, payload: dict[str, Any]) -> dict[str, Any]:
        device_id = str(payload.get("device_id") or "").strip()
        if not device_id:
            raise ValueError("device_id is required.")
        keep_apps = bool(payload.get("keep_apps", False))
        force = bool(payload.get("force", False))
        label = f"{'Force stopping' if force else 'Stopping'} {device_id}"

        return self.start_job(
            action="release",
            label=label,
            platform="",
            device_id=device_id,
            conflict_keys=(f"device:{device_id}",),
            runner=lambda: release_device(
                self.cfg,
                self.adapters,
                device_id,
                keep_apps=keep_apps,
                force=force,
                match_workspace=False,
                self_owners=self.snapshot_self_owners(),
            ),
        )

    def action_slim(self, payload: dict[str, Any]) -> dict[str, Any]:
        device_id = str(payload.get("device_id") or "").strip()
        if not device_id:
            raise ValueError("device_id is required.")
        plat_raw = payload.get("platform")
        platform = str(plat_raw).strip() if plat_raw else None
        if platform is not None and platform not in ("ios", "android"):
            raise ValueError("platform must be 'ios' or 'android'.")
        force = bool(payload.get("force", False))
        label = f"{'Force optimizing' if force else 'Optimizing'} {device_id}"

        return self.start_job(
            action="slim",
            label=label,
            platform=platform or "",
            device_id=device_id,
            conflict_keys=(f"device:{device_id}",),
            runner=lambda: slim_device(
                self.cfg,
                self.adapters,
                device_id,
                platform=platform,
                force=force,
                match_workspace=False,
                self_owners=self.snapshot_self_owners(),
            ),
        )

    def action_pool(self, payload: dict[str, Any]) -> dict[str, Any]:
        platform = str(payload.get("platform") or "").strip()
        if platform not in ("ios", "android"):
            raise ValueError("platform must be 'ios' or 'android'.")
        device_id = str(payload.get("device_id") or "").strip()
        if not device_id:
            raise ValueError("device_id is required.")
        if "in_pool" not in payload or not isinstance(payload["in_pool"], bool):
            raise ValueError("in_pool must be a boolean.")
        in_pool = payload["in_pool"]
        prepare = bool(payload.get("prepare", True))
        label = (
            f"Pinning {device_id} to Quick-start"
            if in_pool
            else f"Removing {device_id} from Quick-start"
        )
        conflict_keys = [f"device:{device_id}", f"pool:{platform}"]
        if in_pool and prepare:
            conflict_keys.append(f"acquire:{platform}")
        return self.start_job(
            action="pool",
            label=label,
            platform=platform,
            device_id=device_id,
            conflict_keys=tuple(conflict_keys),
            runner=lambda: set_pool_membership(
                self.cfg,
                self.adapters,
                platform=platform,
                device_or_runtime_id=device_id,
                in_pool=in_pool,
                prepare=prepare,
                match_workspace=False,
                self_owners=self.snapshot_self_owners(),
            ),
        )

    def action_init(self, payload: dict[str, Any]) -> dict[str, Any]:
        platform = str(payload.get("platform") or "all").strip()
        if platform not in ("ios", "android", "all"):
            raise ValueError("platform must be 'ios', 'android', or 'all'.")
        count_raw = payload.get("count")
        count: int | None = None
        if count_raw is not None and count_raw != "":
            if isinstance(count_raw, bool) or not isinstance(count_raw, int) or count_raw < 1:
                raise ValueError("count must be a positive integer.")
            count = count_raw
        return self.start_job(
            action="init",
            label=f"Auto-picking Quick-start devices ({platform})",
            platform=platform,
            device_id="",
            conflict_keys=("global:init",),
            runner=lambda: init_pools(
                self.cfg,
                self.adapters,
                platform_sel=platform,
                count=count,
                match_workspace=False,
                self_owners=self.snapshot_self_owners(),
            ),
        )


class MobpoolHTTPServer(ThreadingHTTPServer):
    allow_reuse_address = True
    daemon_threads = True

    def __init__(
        self,
        server_address: tuple[str, int],
        controller: MobpoolDashboardController,
        bind_host: str,
    ) -> None:
        self.address_family = socket.AF_INET6 if ":" in bind_host else socket.AF_INET
        self.controller = controller
        self.bind_host = bind_host
        super().__init__(server_address, _MobpoolRequestHandler)
        actual_port = int(self.server_address[1])
        self.actual_port = actual_port
        self.allowed_hosts, self.allowed_origins = _allowed_hosts_and_origins(
            bind_host, actual_port
        )
        self.url = f"http://{_format_url_host(bind_host)}:{actual_port}/"


class _MobpoolRequestHandler(BaseHTTPRequestHandler):
    server: MobpoolHTTPServer

    def log_message(self, format: str, *args: object) -> None:  # noqa: A002
        return

    def _send_bytes(
        self,
        status: int,
        body: bytes,
        content_type: str,
        *,
        include_csp: bool = False,
        extra_headers: dict[str, str] | None = None,
    ) -> None:
        self.send_response(status)
        for name, value in (extra_headers or {}).items():
            self.send_header(name, value)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        if include_csp:
            self.send_header("Content-Security-Policy", CSP_HEADER)
        self.end_headers()
        try:
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError):
            return

    def _send_json(self, status: int, payload: dict[str, Any]) -> None:
        raw = json.dumps(payload).encode("utf-8")
        self._send_bytes(status, raw, "application/json; charset=utf-8")

    def _verify_host(self) -> bool:
        host = (self.headers.get("Host") or "").strip().lower()
        if host not in self.server.allowed_hosts:
            self._send_json(
                HTTPStatus.FORBIDDEN,
                {"error": "Forbidden Host header."},
            )
            return False
        return True

    def _verify_read_token(self) -> bool:
        """Guard for GET endpoints that expose device contents.

        A custom header cannot be sent cross-origin without a CORS preflight
        (which this server never approves), so the token doubles as a
        same-origin proof for reads.
        """
        token = (self.headers.get("X-Mobpool-Token") or "").strip()
        if not token or not hmac.compare_digest(token, self.server.controller.csrf_token):
            self._send_json(
                HTTPStatus.FORBIDDEN,
                {"error": "Missing or invalid CSRF token."},
            )
            return False
        sec_fetch = (self.headers.get("Sec-Fetch-Site") or "").strip().lower()
        if sec_fetch and sec_fetch != "same-origin":
            self._send_json(
                HTTPStatus.FORBIDDEN,
                {"error": "Cross-site requests are not allowed."},
            )
            return False
        return True

    def _verify_mutation_security(self) -> dict[str, Any] | None:
        if not self._verify_host():
            return None

        token = (self.headers.get("X-Mobpool-Token") or "").strip()
        if not token or not hmac.compare_digest(token, self.server.controller.csrf_token):
            self._send_json(
                HTTPStatus.FORBIDDEN,
                {"error": "Missing or invalid CSRF token."},
            )
            return None

        origin = (self.headers.get("Origin") or "").strip().lower()
        if origin not in self.server.allowed_origins:
            self._send_json(
                HTTPStatus.FORBIDDEN,
                {"error": "Forbidden Origin header."},
            )
            return None

        sec_fetch = (self.headers.get("Sec-Fetch-Site") or "").strip().lower()
        if sec_fetch and sec_fetch != "same-origin":
            self._send_json(
                HTTPStatus.FORBIDDEN,
                {"error": "Cross-site requests are not allowed."},
            )
            return None

        content_type = (self.headers.get("Content-Type") or "").strip().lower()
        if not content_type.startswith("application/json"):
            self._send_json(
                HTTPStatus.UNSUPPORTED_MEDIA_TYPE,
                {"error": "Content-Type must be application/json."},
            )
            return None

        raw_len = (self.headers.get("Content-Length") or "").strip()
        if not raw_len:
            length = 0
        else:
            try:
                length = int(raw_len)
            except ValueError:
                self._send_json(
                    HTTPStatus.BAD_REQUEST,
                    {"error": "Invalid Content-Length header."},
                )
                return None
            if length < 0:
                self._send_json(
                    HTTPStatus.BAD_REQUEST,
                    {"error": "Invalid Content-Length header."},
                )
                return None
            if length > MAX_BODY_BYTES:
                self._send_json(
                    HTTPStatus.REQUEST_ENTITY_TOO_LARGE,
                    {"error": f"Request body exceeds {MAX_BODY_BYTES} bytes."},
                )
                return None

        raw_body = self.rfile.read(length) if length > 0 else b"{}"
        try:
            parsed = json.loads(raw_body.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            self._send_json(
                HTTPStatus.BAD_REQUEST,
                {"error": "Request body must be valid JSON."},
            )
            return None
        if not isinstance(parsed, dict):
            self._send_json(
                HTTPStatus.BAD_REQUEST,
                {"error": "Request body must be a JSON object."},
            )
            return None
        return parsed

    def do_GET(self) -> None:
        if not self._verify_host():
            return
        parsed = urlparse(self.path)
        path = parsed.path

        if path == "/":
            html_body = render_index_html(
                self.server.controller.csrf_token,
                self.server.controller.default_owner,
            ).encode("utf-8")
            self._send_bytes(
                HTTPStatus.OK,
                html_body,
                "text/html; charset=utf-8",
                include_csp=True,
            )
            return

        if path == "/styles.css":
            self._send_bytes(
                HTTPStatus.OK,
                STYLES_CSS.encode("utf-8"),
                "text/css; charset=utf-8",
            )
            return

        if path == "/app.js":
            self._send_bytes(
                HTTPStatus.OK,
                APP_JS.encode("utf-8"),
                "application/javascript; charset=utf-8",
            )
            return

        if path == "/favicon.ico":
            self.send_response(HTTPStatus.NO_CONTENT)
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", "0")
            self.end_headers()
            return

        if path == "/api/state":
            qs = parse_qs(parsed.query)
            force = qs.get("refresh", ["0"])[0] in ("1", "true", "yes")
            try:
                state = self.server.controller.get_state(force_refresh=force)
            except Exception as exc:
                self._send_json(
                    HTTPStatus.INTERNAL_SERVER_ERROR,
                    {"error": f"Failed to collect state: {exc}"},
                )
                return
            self._send_json(HTTPStatus.OK, state)
            return

        if path == "/api/screen":
            if not self._verify_read_token():
                return
            query = parse_qs(parsed.query)
            device_id = query.get("device_id", [""])[0]
            after_raw = query.get("after", [""])[0]
            after = int(after_raw) if after_raw.isascii() and after_raw.isdigit() else None
            try:
                frame = self.server.controller.screen_frame(device_id, after)
            except ValueError as exc:
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
                return
            except ScreenCaptureError as exc:
                self._send_json(
                    SCREEN_ERROR_STATUS.get(exc.code, HTTPStatus.BAD_GATEWAY),
                    {"error": str(exc), "code": exc.code},
                )
                return
            except Exception as exc:
                self._send_json(
                    HTTPStatus.INTERNAL_SERVER_ERROR,
                    {"error": f"Failed to capture screen: {exc}"},
                )
                return
            # The number tells the page this is a live stream: it asks
            # again at once for a newer frame instead of polling on a timer.
            self._send_bytes(
                HTTPStatus.OK,
                frame.body,
                frame.content_type,
                extra_headers=(
                    {"X-Mobpool-Frame-Seq": str(frame.seq)}
                    if frame.seq is not None
                    else None
                ),
            )
            return

        if path.startswith("/api/jobs/"):
            job_id = path.removeprefix("/api/jobs/").strip()
            job = self.server.controller.get_job(job_id)
            if job is None:
                self._send_json(HTTPStatus.NOT_FOUND, {"error": "Job not found."})
                return
            self._send_json(HTTPStatus.OK, {"job": job})
            return

        self._send_json(HTTPStatus.NOT_FOUND, {"error": "Not found."})

    def do_POST(self) -> None:
        payload = self._verify_mutation_security()
        if payload is None:
            return
        path = urlparse(self.path).path
        controller = self.server.controller

        try:
            if path == "/api/acquire":
                job = controller.action_acquire(payload)
                self._send_json(HTTPStatus.ACCEPTED, {"job": job})
                return
            if path == "/api/renew":
                result = controller.action_renew(payload)
                status = HTTPStatus.OK if result.ok else HTTPStatus.BAD_REQUEST
                self._send_json(
                    status,
                    {
                        "ok": result.ok,
                        "message": result.message,
                        "data": result.data,
                        **({} if result.ok else {"error": result.message}),
                    },
                )
                return
            if path == "/api/adopt":
                result = controller.action_adopt(payload)
                if result.ok:
                    status = HTTPStatus.OK
                elif result.data.get("code") in ("owned", "previous_holder_alive"):
                    status = HTTPStatus.CONFLICT
                else:
                    status = HTTPStatus.BAD_REQUEST
                self._send_json(
                    status,
                    {
                        "ok": result.ok,
                        "message": result.message,
                        "data": result.data,
                        **({} if result.ok else {"error": result.message}),
                    },
                )
                return
            if path == "/api/release":
                job = controller.action_release(payload)
                self._send_json(HTTPStatus.ACCEPTED, {"job": job})
                return
            if path == "/api/slim":
                job = controller.action_slim(payload)
                self._send_json(HTTPStatus.ACCEPTED, {"job": job})
                return
            if path == "/api/pool":
                job = controller.action_pool(payload)
                self._send_json(HTTPStatus.ACCEPTED, {"job": job})
                return
            if path == "/api/input":
                try:
                    controller.action_input(payload)
                except (DeviceInputError, ScreenCaptureError) as exc:
                    self._send_json(
                        SCREEN_ERROR_STATUS.get(exc.code, HTTPStatus.BAD_GATEWAY),
                        {"error": str(exc), "code": exc.code},
                    )
                    return
                self._send_json(HTTPStatus.OK, {"ok": True})
                return
            if path == "/api/init":
                job = controller.action_init(payload)
                self._send_json(HTTPStatus.ACCEPTED, {"job": job})
                return
        except ValueError as exc:
            self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
            return
        except JobConflictError as exc:
            self._send_json(HTTPStatus.CONFLICT, {"error": str(exc)})
            return

        self._send_json(HTTPStatus.NOT_FOUND, {"error": "Not found."})


def create_gui_server(
    cfg: MobpoolConfig,
    adapters: dict[str, PlatformAdapter] | None = None,
    free_pct_fn: Callable[[], int | None] = mac_free_memory_pct,
    *,
    host: str = "127.0.0.1",
    port: int = 8765,
    cache_ttl_sec: float = 3.0,
) -> MobpoolHTTPServer:
    bind_host = validate_bind_host(host)
    if port < 0 or port > 65535:
        raise ValueError("port must be between 0 and 65535.")
    controller = MobpoolDashboardController(
        cfg,
        adapters=adapters,
        free_pct_fn=free_pct_fn,
        cache_ttl_sec=cache_ttl_sec,
    )
    return MobpoolHTTPServer((bind_host, port), controller, bind_host=bind_host)


# Set to "1" by the macOS app wrapper: the GUI exits when its stdin pipe
# reaches EOF, which happens when the parent app dies for any reason
# (including SIGKILL, where no termination handler can run).
GUI_WATCH_STDIN_ENV = "MOBPOOL_GUI_WATCH_STDIN"


def _watch_stdin_until_eof(stream: Any, on_eof: Callable[[], None]) -> None:
    """Read `stream` until EOF, then invoke `on_eof` exactly once.

    Reads go through the raw file descriptor when one is available:
    nothing else in mobpool reads stdin, and bypassing the buffered
    reader keeps this daemon thread from holding the stdin lock while
    the interpreter shuts down after a SIGTERM-driven exit.
    """
    try:
        fileno = stream.fileno()
    except (AttributeError, OSError, ValueError):
        fileno = None
    try:
        if fileno is not None and fileno >= 0:
            while os.read(fileno, 4096):
                pass
        else:
            while stream.readline():
                pass
    except (OSError, ValueError):
        pass
    on_eof()


def serve_gui(
    cfg: MobpoolConfig,
    adapters: dict[str, PlatformAdapter] | None = None,
    free_pct_fn: Callable[[], int | None] = mac_free_memory_pct,
    *,
    host: str = "127.0.0.1",
    port: int = 8765,
    open_browser: bool = True,
) -> int:
    try:
        server = create_gui_server(
            cfg,
            adapters=adapters,
            free_pct_fn=free_pct_fn,
            host=host,
            port=port,
        )
    except ValueError as exc:
        print(f"ERROR: {exc}")
        return 2
    except OSError as exc:
        if exc.errno == errno.EADDRINUSE:
            print(
                f"ERROR: port {port} on {host} is already in use. "
                "Try another port (e.g. --port 8766) or --port 0 for an automatic free port."
            )
            return 1
        print(f"ERROR: failed to bind {host}:{port}: {exc}")
        return 1

    print(f"mobpool GUI running at {server.url}", flush=True)
    print("Press Ctrl+C to stop.", flush=True)
    if open_browser:
        try:
            webbrowser.open(server.url)
        except Exception:
            pass

    shutdown_started = threading.Event()

    def _stop() -> None:
        # shutdown() must run outside the serve_forever thread.
        if shutdown_started.is_set():
            return
        shutdown_started.set()
        threading.Thread(target=server.shutdown, daemon=True).start()

    previous_sigterm: Any = None
    if threading.current_thread() is threading.main_thread():

        def _handle_sigterm(signum: int, frame: Any) -> None:
            print("\nStopping mobpool GUI...", flush=True)
            _stop()

        try:
            previous_sigterm = signal.signal(signal.SIGTERM, _handle_sigterm)
        except (OSError, ValueError):
            previous_sigterm = None

    stdin_stream = getattr(sys, "stdin", None)
    isatty = getattr(stdin_stream, "isatty", None)
    if (
        os.environ.get(GUI_WATCH_STDIN_ENV) == "1"
        and stdin_stream is not None
        and not (callable(isatty) and isatty())
    ):
        watch_stream = getattr(stdin_stream, "buffer", stdin_stream)
        threading.Thread(
            target=_watch_stdin_until_eof,
            args=(watch_stream, _stop),
            daemon=True,
        ).start()

    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nStopping mobpool GUI...")
    finally:
        if previous_sigterm is not None:
            try:
                signal.signal(signal.SIGTERM, previous_sigterm)
            except (OSError, ValueError):
                pass
        # Helper processes go first; this also wakes requests that are
        # waiting for a stream frame.
        server.controller.close()
        server.server_close()
    return 0
