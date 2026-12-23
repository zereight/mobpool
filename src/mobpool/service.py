"""Service layer behind the mobpool CLI."""

from __future__ import annotations

from dataclasses import dataclass, field, replace
import os
import subprocess
import time
from typing import Any, Callable

from mobpool.claims import (
    ClaimRecord,
    STATE_BOOTING,
    OwnerInfo,
    activate_claim,
    active_claims,
    booting_claims,
    is_own_lease,
    lease_ttl,
    prune_expired_claims,
    read_active_claim,
    remove_claim,
    renew_claim,
    resolve_owner,
    write_claim,
)
from mobpool.clones import (
    CLONE_PREFIX,
    CloneRecord,
    deletion_refusal,
    find_clone,
    forget_clone,
    load_clones,
    new_clone_name,
    register_clone,
    update_clone,
)
from mobpool.config import MobpoolConfig
from mobpool.events import (
    EVENT_ACQUIRE,
    EVENT_BOOT_FAIL,
    EVENT_BOOT_START,
    EVENT_REFUSED,
    EVENT_RELEASE,
    EVENT_RENEW,
    EVENT_RENEW_MISS,
    append_event,
)
from mobpool.drain import drain_reason
from mobpool.host import HostRoom, read_host_room, room_reasons
from mobpool.lock import LockTimeoutError, acquire_lock, state_lock
from mobpool.memory import mac_free_memory_pct
from mobpool.notify import LONG_WAIT, LOW_MEMORY, notify
from mobpool.platforms.android import AndroidAdapter
from mobpool.platforms.base import DeviceInfo, PlatformAdapter
from mobpool.platforms.ios import IOSAdapter
from mobpool.pool_store import load_pools, save_pools
from mobpool.procs import AncestorProcess, capture_ancestors
from mobpool.queue import (
    Ticket,
    new_ticket,
    remove_ticket,
    waiting,
    waiting_before,
    write_ticket,
)
from mobpool.selection import Wanted, change_tags, load_tags
from mobpool.stale import VERDICT_CANDIDATE, StaleRow, reuse_refusal


@dataclass(frozen=True)
class ServiceResult:
    ok: bool
    exit_code: int
    message: str
    data: dict[str, Any] = field(default_factory=dict)

    @property
    def code(self) -> str:
        """Stable name of the outcome, for programs."""
        default = "ok" if self.ok else ("invalid_request" if self.exit_code == 2 else "failed")
        return str(self.data.get("code", default))

    def to_dict(self) -> dict[str, Any]:
        """The ``--json`` shape shared by every command."""
        return {
            "retryable": False,
            **self.data,
            "ok": self.ok,
            "code": self.code,
            "exit_code": self.exit_code,
            "message": self.message,
        }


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
    stopped_leases: list[dict[str, object]] = []

    for plat in platforms_for(platform_sel):
        adapter = adapters[plat]
        ok, reason = adapter.is_available()
        if not ok:
            unavailable[plat] = reason
            continue
        booted = adapter.list_booted()
        counts[plat] = len(booted)
        running = {dev.device_id for dev in booted}
        stopped_leases.extend(
            {
                "platform": plat,
                "device_id": claim.device_id,
                "owner": claim.owner,
                "expires_in_sec": claim.remaining_sec(),
            }
            for claim in active_claims(cfg)
            if claim.platform == plat
            and claim.state != STATE_BOOTING
            and claim.device_id not in running
        )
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
            elif find_clone(cfg, dev.device_id) is not None:
                tag = "clone, see: mobpool clones"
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
        "stopped_leases": stopped_leases,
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
        "host": read_host_room().to_dict(),
        "draining": drain_reason(cfg),
        "waiting": [
            {"platform": item.platform, "owner": item.owner, "since": item.since}
            for item in waiting(cfg)
        ],
        "unavailable": unavailable,
    }


def _preflight_reasons(
    cfg: MobpoolConfig,
    platform: str,
    *,
    counts: dict[str, int],
    unavailable: dict[str, str],
    free_pct: int | None,
    room: HostRoom,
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
    return reasons + room_reasons(cfg, room, platform, counts)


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
        room=read_host_room(),
    )
    draining = report.get("draining")
    if draining:
        reasons.append(f"draining: {draining}")
    return len(reasons) == 0, reasons


_RUNNING_STATES = frozenset({"Booted", "Booting"})

# Devices one acquire may try before it gives up; each can take minutes.
MAX_BOOT_ATTEMPTS = 3
# How long an acquire without --wait still queues behind another boot.
_START_GRACE_SEC = 10.0
_WAIT_POLL_SEC = 2.0
# Longest time copying a device may take, as the adapters bound it.
_COPY_LIMIT_SEC = 600
# How long a stopped device may take to be really gone.
_OFF_LIMIT_SEC = 60.0
# Refusals that pass quickly, so even an acquire without --wait sits them out.
_SHORT_WAITS = frozenset({"starting", "queued"})
# Refusals that would hit any other waiter too. A waiter held back by
# something else lets the ones behind it pass.
_SHARED_WAITS = frozenset(
    {"no_capacity", "starting", "queued", "no_device", "draining", "lock_timeout"}
)
_TOOL_ERRORS = (RuntimeError, OSError, subprocess.SubprocessError)


def _list_strict(adapter: PlatformAdapter) -> list[DeviceInfo]:
    """The installed devices, or an error when the tools do not answer."""
    return list(getattr(adapter, "list_available_strict", adapter.list_available)())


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
        # A failed query must not read as "nothing is running": that would
        # let every cap through.
        devices = _list_strict(adapter)
        available_by_platform[plat] = devices
        counts[plat] = sum(1 for dev in devices if dev.state in _RUNNING_STATES)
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
            if dev.state == "Booted" or dev.name.startswith(CLONE_PREFIX):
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
            return _lock_timeout(exc)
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
        data={"code": "no_device", "updated": {}},
    )


def _record_lease_event(
    cfg: MobpoolConfig,
    event: str,
    record: ClaimRecord,
    ancestors: tuple[AncestorProcess, ...],
    **fields: Any,
) -> None:
    """Append an event that starts a lease cycle (`boot_start`, `acquire`)."""
    append_event(
        cfg,
        event,
        device_id=record.device_id,
        platform=record.platform,
        owner=record.owner,
        workspace=record.workspace,
        ttl_sec=record.ttl_sec,
        expires_at=record.expires_at,
        session=record.session,
        ancestors=[ancestor.to_dict() for ancestor in ancestors],
        lease_id=record.lease_id,
        boot_session=record.boot_session,
        **fields,
    )


@dataclass(frozen=True)
class _Reservation:
    """A device this process may boot, recorded as a booting lease."""

    record: ClaimRecord
    ancestors: tuple[AncestorProcess, ...]
    in_pool: bool
    # Set when `record` holds a source device that is still to be copied.
    clone: bool = False
    os: str = ""
    waited_sec: float = 0.0


def _lock_timeout(exc: LockTimeoutError) -> ServiceResult:
    return ServiceResult(
        ok=False,
        exit_code=1,
        message=str(exc),
        data={"code": "lock_timeout", "retryable": True},
    )


def _tool_error(exc: Exception) -> ServiceResult:
    return ServiceResult(
        ok=False, exit_code=1, message=f"ERROR: {exc}", data={"code": "tool_failed"}
    )


def _blocked(code: str, message: str, *, retryable: bool = True, **data: Any) -> ServiceResult:
    return ServiceResult(
        ok=False,
        exit_code=1,
        message=f"BLOCKED: {message}",
        data={"code": code, "retryable": retryable, **data},
    )


def _acquired(
    record: ClaimRecord,
    target_id: str,
    *,
    in_pool: bool,
    reused: bool,
    repeated: bool = False,
) -> ServiceResult:
    notes = {"already running": reused, "same request": repeated}
    note = "".join(f" [{text}]" for text, applies in notes.items() if applies)
    return ServiceResult(
        ok=True,
        exit_code=0,
        message=(
            f"CLAIMED {record.device_id} by {record.owner} "
            f"(ttl {record.ttl_sec}s){note}\nACQUIRED {target_id}"
        ),
        data={
            "platform": record.platform,
            "device_id": record.device_id,
            "target_id": target_id,
            "owner": record.owner,
            "ttl_sec": record.ttl_sec,
            "in_pool": in_pool,
            "reused": reused,
            "repeated": repeated,
            "expires_at": record.expires_at,
            "lease_id": record.lease_id,
        },
    )


def acquire_device(
    cfg: MobpoolConfig,
    adapters: dict[str, PlatformAdapter],
    platform: str,
    ttl_sec: int | None,
    owner: str | None,
    free_pct_fn: Callable[[], int | None] = mac_free_memory_pct,
    **options: Any,
) -> ServiceResult:
    """Lease one device; see :func:`_acquire` for the options.

    A refusal is recorded once, however long the request waited for it.
    """
    started = time.monotonic()
    result = _acquire(cfg, adapters, platform, ttl_sec, owner, free_pct_fn, **options)
    if not result.ok:
        append_event(
            cfg,
            EVENT_REFUSED,
            platform=platform,
            owner=(owner or "").strip() or cfg.owner_label,
            workspace=str(cfg.workspace),
            code=result.code,
            waited_sec=round(time.monotonic() - started, 1),
        )
    return result


def _acquire(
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
    wait_sec: float = 0.0,
    reuse_booted: bool = False,
    request_id: str = "",
    priority: int = 0,
    clone_of: str | None = None,
    wanted: Wanted = Wanted(),
    keep: tuple[str, ...] = (),
    on_log: Callable[[str], None] | None = None,
) -> ServiceResult:
    """Lease one device: reserve it under the lock, then boot it outside.

    The reservation is a lease in state ``booting``. It holds the device and
    its place under the caps, so other sessions never wait for the lock while
    a device boots, and it names who was booting if this process dies.
    """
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
            data={"code": "unavailable"},
        )

    try:
        refusal = getattr(adapter, "boot_refusal", lambda: None)()
        if refusal is not None:
            return ServiceResult(
                ok=False,
                exit_code=2,
                message=f"BLOCKED: {refusal}.",
                data={"code": "unavailable"},
            )
        if keep:
            resolve_keep = getattr(adapter, "resolve_keep", None)
            if resolve_keep is None:
                raise ValueError(f"--keep does not apply to {platform}")
            keep = resolve_keep(keep)
    except ValueError as exc:
        return ServiceResult(ok=False, exit_code=2, message=f"ERROR: {exc}")
    except _TOOL_ERRORS as exc:
        return _tool_error(exc)

    def _emit(line: str) -> None:
        if on_log is not None:
            on_log(line)

    if clone_of is not None:
        # The source is reserved like a device to boot, then copied.
        device_id, allow_non_pool = clone_of, True

    started = time.monotonic()
    failures: list[str] = []
    failed_ids: set[str] = set()
    said_waiting = ""
    ticket = new_ticket(
        platform,
        (owner or "").strip() or cfg.owner_label,
        priority,
        choosy=bool(wanted or keep),
    )
    try:
        while True:
            try:
                with acquire_lock(cfg.lock_dir):
                    outcome = _reserve_device(
                        cfg,
                        adapters,
                        platform,
                        ttl_sec,
                        owner,
                        free_pct_fn,
                        device_id=device_id,
                        clone=clone_of is not None,
                        allow_non_pool=allow_non_pool,
                        match_workspace=match_workspace,
                        self_owners=self_owners,
                        claim_workspace=claim_workspace,
                        reuse_booted=reuse_booted,
                        request_id=request_id,
                        ticket=ticket,
                        exclude=failed_ids,
                        wanted=wanted,
                        needs_boot=bool(keep),
                        emit=_emit,
                    )
            except LockTimeoutError as exc:
                outcome = _lock_timeout(exc)
            except _TOOL_ERRORS as exc:
                return _tool_error(exc)

            if isinstance(outcome, _Reservation):
                remove_ticket(cfg, ticket)
                result = _boot_reserved(cfg, adapter, outcome, ttl_sec, _emit, keep)
                if result.ok:
                    return result
                failures.append(result.message)
                failed_ids.add(outcome.record.device_id)
                if device_id is not None or len(failures) >= MAX_BOOT_ATTEMPTS:
                    return _boot_failure(failures)
                _emit(f"SKIP {outcome.record.device_id}: {result.message}")
                continue

            if outcome.ok:
                return outcome
            waited = time.monotonic() - started
            _send_notices(cfg, platform, outcome, waited)
            budget = wait_sec
            if outcome.code in _SHORT_WAITS:
                budget = max(budget, _START_GRACE_SEC)
            remaining = budget - (time.monotonic() - started)
            if not outcome.data.get("retryable") or remaining <= 0:
                return _boot_failure(failures) if failures else outcome
            if outcome.message != said_waiting:
                said_waiting = outcome.message
                _emit(f"WAIT up to {int(remaining)}s: {outcome.message}")
            if wait_sec > 0:
                # Waiting for one kind of device keeps nobody from another.
                picky = outcome.code == "no_device" and ticket.choosy
                write_ticket(
                    cfg, ticket, blocking=outcome.code in _SHARED_WAITS and not picky
                )
            time.sleep(min(_WAIT_POLL_SEC, remaining))
    finally:
        remove_ticket(cfg, ticket)


def _send_notices(
    cfg: MobpoolConfig, platform: str, refusal: ServiceResult, waited_sec: float
) -> None:
    """Tell the person about a shortage, if they asked for that."""
    # Every reason that is about memory says so; caps and disk do not.
    short = [text for text in refusal.data.get("reasons", ()) if "memory" in text]
    if short:
        notify(cfg, LOW_MEMORY, platform, f"No {platform} device can boot: {short[0]}")
    if waited_sec >= cfg.notify_wait_min * 60:
        notify(
            cfg,
            LONG_WAIT,
            platform,
            f"A request for an {platform} device has waited "
            f"{int(waited_sec // 60)} min ({refusal.code})",
        )


def _boot_failure(failures: list[str]) -> ServiceResult:
    return ServiceResult(
        ok=False,
        exit_code=1,
        message="ERROR: " + "; ".join(failures),
        data={"code": "boot_failed", "retryable": False, "failures": failures},
    )


def _reserve_device(
    cfg: MobpoolConfig,
    adapters: dict[str, PlatformAdapter],
    platform: str,
    ttl_sec: int | None,
    owner: str | None,
    free_pct_fn: Callable[[], int | None],
    *,
    device_id: str | None,
    clone: bool,
    allow_non_pool: bool,
    match_workspace: bool,
    self_owners: set[str] | None,
    claim_workspace: str | None,
    reuse_booted: bool,
    request_id: str,
    ticket: Ticket,
    exclude: set[str],
    wanted: Wanted,
    needs_boot: bool,
    emit: Callable[[str], None],
) -> _Reservation | ServiceResult:
    """Pick a device while holding the acquire lock.

    Returns a finished lease for a device that is already running, a
    reservation for one that has to boot, or the reason there is none.
    """
    adapter = adapters[platform]
    prune_expired_claims(cfg)
    counts, unavailable, available = _collect_boot_snapshot(adapters)
    devices = {dev.device_id: dev for dev in available[platform]}
    pool_ids = load_pools(cfg).get(platform, [])

    if request_id:
        earlier = _earlier_request(cfg, request_id, platform, devices, pool_ids)
        if earlier is not None:
            return earlier

    draining = drain_reason(cfg)
    if draining is not None:
        return _blocked("draining", f"no new leases for now ({draining}).")
    if cfg.owner_cap > 0:
        held = [item.device_id for item in active_claims(cfg) if is_own_lease(cfg, item)]
        if len(held) >= cfg.owner_cap:
            return _blocked(
                "owner_limit",
                f"you already hold {len(held)}/{cfg.owner_cap} devices "
                f"({', '.join(held)}). Release one first.",
            )
    ahead = waiting_before(cfg, ticket)

    def _queued(first: Ticket) -> ServiceResult:
        return _blocked(
            "queued", f"{first.owner or 'another session'} is waiting for {platform} first."
        )

    for other in ahead:
        if not other.choosy:
            return _queued(other)

    def _owner_of(candidate_id: str) -> OwnerInfo | None:
        return resolve_device_owner(
            cfg,
            adapter,
            candidate_id,
            check_app=False,
            match_workspace=match_workspace,
            self_owners=self_owners,
        )

    if device_id is not None:
        target = devices.get(device_id)
        if target is None:
            return ServiceResult(
                ok=False, exit_code=2, message=f"Unknown {platform} device: {device_id}",
                data={"code": "unknown_device"},
            )
        if target.state != "Shutdown":
            detail = "; only a device that is shut down can be copied" if clone else ""
            return _blocked("device_busy", f"{device_id} is already booted{detail}.")
        if device_id not in pool_ids and not allow_non_pool:
            return _blocked(
                "not_in_pool",
                f"{device_id} is not in the {platform} pool. "
                "Add it to the pool first or confirm non-pool boot.",
                retryable=False,
                requires_non_pool_confirm=True,
            )
        holder = _owner_of(device_id)
        if holder is not None and (clone or not holder.is_self):
            return _blocked(
                "device_busy",
                f"{device_id} is owned by {holder.display()}.",
                owner=_owner_to_dict(holder),
            )
        candidates = [device_id]
    else:
        if not pool_ids:
            return ServiceResult(
                ok=False,
                exit_code=1,
                message=(
                    f"No {platform} pool yet. Run: mobpool init --platform {platform}"
                ),
                data={"code": "no_pool"},
            )
        matching = pool_ids
        if wanted:
            tags = load_tags(cfg)
            matching = [
                item
                for item in pool_ids
                if item in devices and wanted.accepts(devices[item], tags.get(item, []))
            ]
            if not matching:
                return _blocked(
                    "no_match",
                    f"no {platform} pool device matches {wanted.describe()}. "
                    "See what there is: mobpool tag",
                    retryable=False,
                )
        candidates = [item for item in matching if item not in exclude]

    # A running device needs no new slot and no more memory, so it comes
    # before the caps are looked at.
    kept: list[str] = []
    for candidate_id in candidates:
        dev = devices.get(candidate_id)
        if dev is None or dev.state != "Booted":
            continue
        if needs_boot:
            refusal: str | None = "--keep needs a fresh boot"
        else:
            refusal = reuse_refusal(cfg, adapter, candidate_id, explicit=reuse_booted)
        if refusal is not None:
            kept.append(f"{candidate_id}: {refusal}")
            continue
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
                request_id=request_id,
            )
        _record_lease_event(
            cfg,
            EVENT_ACQUIRE,
            record,
            ancestors,
            reused=True,
            os=dev.os_key,
            waited_sec=round(time.time() - ticket.since, 1),
        )
        return _acquired(record, dev.target_id, in_pool=True, reused=True)

    if ahead:
        return _queued(ahead[0])
    booting = booting_claims(cfg)
    for claim in booting:
        listed = next(
            (d for d in available.get(claim.platform, []) if d.device_id == claim.device_id),
            None,
        )
        if listed is None or listed.state not in _RUNNING_STATES:
            counts[claim.platform] = counts.get(claim.platform, 0) + 1
    reasons = _preflight_reasons(
        cfg,
        platform,
        counts=counts,
        unavailable=unavailable,
        free_pct=free_pct_fn(),
        room=read_host_room(),
    )
    if reasons:
        detail = f" Running pool devices left alone: {'; '.join(kept)}." if kept else ""
        return _blocked("no_capacity", "; ".join(reasons) + detail, reasons=reasons)
    if len(booting) >= cfg.starts_at_once:
        names = ", ".join(f"{item.device_id} by {item.owner}" for item in booting)
        return _blocked("starting", f"another device is starting ({names}).")

    skipped: list[str] = []
    for candidate_id in candidates:
        dev = devices.get(candidate_id)
        if dev is None:
            emit(f"SKIP {candidate_id}: no longer installed.")
            continue
        if dev.state != "Shutdown":
            continue
        holder = _owner_of(candidate_id)
        if holder is not None and device_id is None:
            emit(f"SKIP {candidate_id}: owned by {holder.display()}.")
            skipped.append(candidate_id)
            continue
        ancestors = capture_ancestors()
        with state_lock(cfg.config_dir):
            record = write_claim(
                cfg,
                device_id=candidate_id,
                platform=platform,
                owner=owner,
                ttl_sec=_booting_ttl(cfg, platform) + (_COPY_LIMIT_SEC if clone else 0),
                workspace=claim_workspace,
                ancestors=ancestors,
                state=STATE_BOOTING,
                request_id=request_id,
            )
        if not clone:
            # A source is never started, so its history must not say so.
            _record_lease_event(cfg, EVENT_BOOT_START, record, ancestors)
        return _Reservation(
            record,
            ancestors,
            in_pool=candidate_id in pool_ids,
            clone=clone,
            os=dev.os_key,
            waited_sec=round(time.time() - ticket.since, 1),
        )

    if skipped:
        return _blocked(
            "no_device",
            "every free pool device is owned by another session "
            f"({', '.join(skipped)}).",
        )
    if kept:
        return _blocked(
            "no_device",
            f"every {platform} pool device is already booted. Reuse one you own, "
            f"wait, or pass --reuse-booted for one nobody uses. ({'; '.join(kept)})",
        )
    return _blocked(
        "no_device", f"no {platform} pool device can be booted.", retryable=False
    )


def _earlier_request(
    cfg: MobpoolConfig,
    request_id: str,
    platform: str,
    devices: dict[str, DeviceInfo],
    pool_ids: list[str],
) -> ServiceResult | None:
    """The answer an acquire with this request id already got, if any.

    An agent that lost the reply can repeat the command without ending up
    with a second device.
    """
    for claim in active_claims(cfg):
        if claim.request_id != request_id:
            continue
        if claim.platform != platform:
            return _blocked(
                "request_id_conflict",
                f"request id {request_id} already leased {claim.platform} device "
                f"{claim.device_id}.",
                retryable=False,
            )
        if claim.state == STATE_BOOTING:
            return _blocked(
                "starting", f"request {request_id} is still booting {claim.device_id}."
            )
        dev = devices.get(claim.device_id)
        if dev is None or dev.state != "Booted":
            return _stopped_result(claim.device_id)
        return _acquired(
            claim,
            dev.target_id,
            in_pool=claim.device_id in pool_ids,
            reused=True,
            repeated=True,
        )
    return None


def _stopped_result(device_id: str) -> ServiceResult:
    return ServiceResult(
        ok=False,
        exit_code=1,
        message=(
            f"BLOCKED: {device_id} is leased but no longer running. "
            f"Run: mobpool release {device_id}, then acquire again."
        ),
        data={"code": "device_stopped", "device_id": device_id},
    )


def _booting_ttl(cfg: MobpoolConfig, platform: str) -> int:
    """Longer than any boot can take; a dead booter ends it at once anyway."""
    timeout = (
        cfg.ios_boot_timeout_sec if platform == "ios" else cfg.android_boot_timeout_sec
    )
    return 2 * timeout + 240


def _boot_reserved(
    cfg: MobpoolConfig,
    adapter: PlatformAdapter,
    reservation: _Reservation,
    ttl_sec: int | None,
    emit: Callable[[str], None],
    keep: tuple[str, ...] = (),
) -> ServiceResult:
    if reservation.clone:
        try:
            emit(f"Copying {reservation.record.device_id}...")
            reservation = _clone_reserved(cfg, adapter, reservation)
        except _TOOL_ERRORS as exc:
            return ServiceResult(ok=False, exit_code=1, message=str(exc))
    record = reservation.record
    device_id = record.device_id
    is_clone = find_clone(cfg, device_id) is not None
    try:
        if not reservation.in_pool and not is_clone:
            emit(f"Preparing non-pool {record.platform} device {device_id}...")
            adapter.prepare_pool_device(device_id)
        kind = "pool device" if reservation.in_pool else "device"
        emit(f"Booting {record.platform} {kind} {device_id}...")
        started = time.monotonic()
        if keep:
            target_id = adapter.boot_and_slim(device_id, keep=keep)  # type: ignore[call-arg]
        else:
            target_id = adapter.boot_and_slim(device_id)
        boot_sec = round(time.monotonic() - started, 1)
        with state_lock(cfg.config_dir):
            lease = activate_claim(
                cfg,
                device_id,
                record.lease_id,
                lease_ttl(cfg, ttl_sec),
            )
    except BaseException as exc:
        _abort_boot(cfg, adapter, record, exc)
        if isinstance(exc, _TOOL_ERRORS):
            return ServiceResult(ok=False, exit_code=1, message=str(exc))
        raise
    if lease is None:
        return ServiceResult(
            ok=False,
            exit_code=1,
            message=f"{device_id} was taken over while it was booting; left as it is",
        )
    _record_lease_event(
        cfg,
        EVENT_ACQUIRE,
        lease,
        reservation.ancestors,
        os=reservation.os,
        waited_sec=reservation.waited_sec,
        boot_sec=boot_sec,
    )
    return _acquired(lease, target_id, in_pool=reservation.in_pool, reused=False)


def _stop_source(
    cfg: MobpoolConfig, adapter: PlatformAdapter, source: ClaimRecord
) -> None:
    """Switch the source off again if copying it was cut short.

    `simslim clone` starts an iOS source for a moment. It was off when we
    reserved it, and our reservation has kept everyone else away since.
    """
    held = read_active_claim(cfg, source.device_id)
    if held is None or held.lease_id != source.lease_id:
        return
    try:
        if any(
            dev.device_id == source.device_id and dev.state != "Shutdown"
            for dev in _list_strict(adapter)
        ):
            adapter.release_device(source.device_id, keep_apps=True)
    except _TOOL_ERRORS:
        pass


def _clone_reserved(
    cfg: MobpoolConfig, adapter: PlatformAdapter, reservation: _Reservation
) -> _Reservation:
    """Copy the reserved source and move the reservation over to the copy.

    The name is registered before the copy exists, so whatever a killed
    process leaves behind can still be found by `mobpool clones`.
    """
    source = reservation.record
    make = getattr(adapter, "clone_device", None)
    name = new_clone_name()
    try:
        if make is None:
            raise RuntimeError(f"{source.platform} devices cannot be copied")
        with state_lock(cfg.config_dir):
            register_clone(cfg, name, source.platform, source.device_id)
        try:
            clone_id = make(source.device_id, name)
        except _TOOL_ERRORS:
            if not any(dev.name == name for dev in _list_strict(adapter)):
                with state_lock(cfg.config_dir):
                    forget_clone(cfg, name)
            raise
        with state_lock(cfg.config_dir):
            update_clone(cfg, name, device_id=clone_id)
            record = write_claim(
                cfg,
                device_id=clone_id,
                platform=source.platform,
                owner=source.owner,
                ttl_sec=source.ttl_sec,
                workspace=source.workspace,
                session=source.session,
                ancestors=source.ancestors,
                state=STATE_BOOTING,
                request_id=source.request_id,
            )
    except BaseException:
        _stop_source(cfg, adapter, source)
        raise
    finally:
        with state_lock(cfg.config_dir):
            held = read_active_claim(cfg, source.device_id)
            if held is not None and held.lease_id == source.lease_id:
                remove_claim(cfg, source.device_id)
    _record_lease_event(
        cfg, EVENT_BOOT_START, record, source.ancestors, clone_of=source.device_id
    )
    return replace(reservation, record=record, in_pool=False, clone=False)


def _wait_until_off(adapter: PlatformAdapter, device_id: str) -> None:
    """Wait for a stopped device's own process, which still writes its files."""
    started_at = getattr(adapter, "started_at", lambda _device_id: None)
    deadline = time.monotonic() + _OFF_LIMIT_SEC
    while time.monotonic() < deadline:
        running = any(
            dev.device_id == device_id and dev.state != "Shutdown"
            for dev in _list_strict(adapter)
        )
        if not running and started_at(device_id) is None:
            return
        time.sleep(0.5)
    raise RuntimeError(f"{device_id} did not stop within {_OFF_LIMIT_SEC:.0f}s")


def _delete_clone(
    cfg: MobpoolConfig, adapter: PlatformAdapter, clone: CloneRecord
) -> str | None:
    """Delete a copy we hold the lease of. Returns why it was left, or None."""
    _wait_until_off(adapter, clone.device_id)
    refusal = deletion_refusal(cfg, clone, _list_strict(adapter))
    if refusal is not None:
        return refusal
    adapter.delete_clone(clone.device_id)  # type: ignore[attr-defined]
    with state_lock(cfg.config_dir):
        forget_clone(cfg, clone.name)
    return None


def _abort_boot(
    cfg: MobpoolConfig,
    adapter: PlatformAdapter,
    record: ClaimRecord,
    cause: BaseException,
) -> None:
    """Undo a failed boot: stop the device we started, then let go of it.

    Only while the reservation is still ours, and without touching apps or
    data. The device was off when we reserved it.
    """

    def _is_ours() -> bool:
        current = read_active_claim(cfg, record.device_id)
        return current is not None and current.lease_id == record.lease_id

    stopped = False
    if _is_ours():
        try:
            stopped = bool(adapter.release_device(record.device_id, keep_apps=True))
            clone = find_clone(cfg, record.device_id)
            if clone is not None:
                _delete_clone(cfg, adapter, clone)
        except _TOOL_ERRORS:
            pass  # A copy that is left over shows up in `mobpool clones`.
        try:
            with state_lock(cfg.config_dir):
                if _is_ours():
                    remove_claim(cfg, record.device_id)
        except LockTimeoutError:
            pass  # The reservation ends by itself once this process is gone.
    append_event(
        cfg,
        EVENT_BOOT_FAIL,
        device_id=record.device_id,
        platform=record.platform,
        owner=record.owner,
        workspace=record.workspace,
        lease_id=record.lease_id,
        reason=str(cause) or type(cause).__name__,
        stopped=stopped,
    )


def _booting_result(device_id: str) -> ServiceResult:
    return ServiceResult(
        ok=False,
        exit_code=1,
        message=f"BLOCKED: {device_id} is still booting; wait for its acquire to finish.",
        data={"code": "booting", "retryable": True},
    )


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
                    data={"code": "not_owner", "requires_force": True, "owner": _owner_to_dict(owner)},
                )
            if owner is not None and owner.state == STATE_BOOTING:
                return _booting_result(canonical_id)
            if (
                dev is not None
                and dev.state == "Shutdown"
                and read_active_claim(cfg, canonical_id) is not None
            ):
                # Extending it would hide that the device is gone.
                return _stopped_result(canonical_id)
            record = renew_claim(cfg, canonical_id, ttl_sec=ttl_sec)
    except LockTimeoutError as exc:
        return _lock_timeout(exc)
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
            data={"code": "no_lease"},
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
            ok=False, exit_code=2, message=f"Unknown device: {device_or_runtime_id}",
            data={"code": "unknown_device"},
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
            data={"code": "not_owner", "requires_force": True, "owner": _owner_to_dict(owner)},
        )

    if (
        owner is not None
        and owner.state == STATE_BOOTING
        and not (force or force_env)
    ):
        return _booting_result(canonical_id)

    # A device that is already off has nothing to clean or shut down.
    clone = find_clone(cfg, canonical_id)
    ok = (dev is not None and dev.state == "Shutdown") or adapter.release_device(
        canonical_id, keep_apps=keep_apps or clone is not None
    )
    if not ok:
        return ServiceResult(
            ok=False,
            exit_code=1,
            message=f"ERROR: failed to shut down {canonical_id}.",
            data={"code": "tool_failed"},
        )
    note = ""
    if clone is not None and keep_apps:
        with state_lock(cfg.config_dir):
            update_clone(cfg, clone.name, kept=True)
        note = " (clone kept with its apps and data)"
    elif clone is not None:
        try:
            left = _delete_clone(cfg, adapter, clone)
        except _TOOL_ERRORS as exc:
            left = str(exc)
        note = " (clone deleted)" if left is None else f" (clone not deleted: {left})"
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
        message=f"RELEASED {canonical_id}{note}",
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
            ok=False, exit_code=2, message=f"Unknown device: {device_or_runtime_id}",
            data={"code": "unknown_device"},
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
            data={"code": "not_owner", "requires_force": True, "owner": _owner_to_dict(owner)},
        )
    if (
        owner is not None
        and owner.state == STATE_BOOTING
        and not (force or force_env)
    ):
        return _booting_result(canonical_id)
    try:
        output = adapter.slim_device(canonical_id)
        return ServiceResult(
            ok=True,
            exit_code=0,
            message=output,
            data={"device_id": canonical_id, "platform": adapter.platform},
        )
    except RuntimeError as exc:
        return _tool_error(exc)


def list_pool(
    cfg: MobpoolConfig, adapters: dict[str, PlatformAdapter]
) -> list[dict[str, Any]]:
    """The pool devices with everything an acquire can choose them by."""
    tags = load_tags(cfg)
    rows: list[dict[str, Any]] = []
    for platform, ids in load_pools(cfg).items():
        adapter = adapters[platform]
        if not ids or not adapter.is_available()[0]:
            continue
        devices = {dev.device_id: dev for dev in _list_strict(adapter)}
        for device_id in ids:
            dev = devices.get(device_id)
            rows.append(
                {
                    "platform": platform,
                    "device_id": device_id,
                    "name": dev.name if dev else "",
                    "os": dev.os_key if dev else "",
                    "form": dev.form if dev else "",
                    "tags": tags.get(device_id, []),
                    "installed": dev is not None,
                }
            )
    return rows


def tag_device(
    cfg: MobpoolConfig,
    adapters: dict[str, PlatformAdapter],
    device_or_runtime_id: str,
    add: list[str],
    remove: list[str],
) -> ServiceResult:
    _adapter, dev = find_device_by_id(adapters, device_or_runtime_id)
    # The tags of a deleted device can still be removed by its id.
    if dev is None and add:
        return ServiceResult(
            ok=False, exit_code=2, message=f"Unknown device: {device_or_runtime_id}",
            data={"code": "unknown_device"},
        )
    device_id = dev.device_id if dev else device_or_runtime_id
    try:
        with state_lock(cfg.config_dir):
            tags = change_tags(cfg, device_id, add, remove)
    except LockTimeoutError as exc:
        return _lock_timeout(exc)
    return ServiceResult(
        ok=True,
        exit_code=0,
        message=f"{device_id}: {', '.join(tags) or 'no tags'}",
        data={"device_id": device_id, "tags": tags},
    )


def reclaim_stale(
    cfg: MobpoolConfig,
    adapters: dict[str, PlatformAdapter],
    rows: list[StaleRow],
    *,
    clean: bool = False,
) -> list[dict[str, Any]]:
    """Shut down the candidates of a stale report (`mobpool stale --apply`).

    Each one is judged again under the acquire lock and leased for the time
    it takes, so nobody can be handed a device that is about to go off. Apps
    and data stay unless ``clean`` is set.
    """
    outcomes: list[dict[str, Any]] = []
    for row in rows:
        if row.verdict != VERDICT_CANDIDATE:
            continue
        adapter = adapters[row.platform]
        outcome: dict[str, Any] = {
            "platform": row.platform,
            "device_id": row.device_id,
            "ok": False,
        }
        outcomes.append(outcome)
        try:
            with acquire_lock(cfg.lock_dir):
                refusal = reuse_refusal(cfg, adapter, row.device_id)
                if refusal is not None:
                    outcome["reason"] = refusal
                    continue
                with state_lock(cfg.config_dir):
                    claim = write_claim(
                        cfg,
                        device_id=row.device_id,
                        platform=row.platform,
                        owner="stale-reclaim",
                        ttl_sec=300,
                    )
            try:
                outcome["ok"] = bool(
                    adapter.release_device(row.device_id, keep_apps=not clean)
                )
            finally:
                with state_lock(cfg.config_dir):
                    current = read_active_claim(cfg, row.device_id)
                    if current is not None and current.lease_id == claim.lease_id:
                        remove_claim(cfg, row.device_id)
        except _TOOL_ERRORS as exc:
            outcome["reason"] = str(exc)
            continue
        if not outcome["ok"]:
            outcome["reason"] = "shutdown failed"
            continue
        append_event(
            cfg,
            EVENT_RELEASE,
            device_id=row.device_id,
            platform=row.platform,
            owner=row.last_owner,
            workspace=row.last_workspace,
            keep_apps=not clean,
            reclaimed=True,
        )
    return outcomes


def list_clones(
    cfg: MobpoolConfig, adapters: dict[str, PlatformAdapter]
) -> list[dict[str, Any]]:
    """Every registered copy with its state and lease."""
    listings: dict[str, list[DeviceInfo]] = {}
    rows: list[dict[str, Any]] = []
    for clone in load_clones(cfg).values():
        adapter = adapters[clone.platform]
        if clone.platform not in listings:
            listings[clone.platform] = _list_strict(adapter)
        found = next(
            (
                dev
                for dev in listings[clone.platform]
                if dev.device_id == clone.device_id or dev.name == clone.name
            ),
            None,
        )
        owner = resolve_device_owner(
            cfg, adapter, clone.device_id, check_app=False
        ) if clone.device_id else None
        rows.append(
            {
                "name": clone.name,
                "platform": clone.platform,
                "device_id": found.device_id if found else clone.device_id,
                "source_id": clone.source_id,
                "state": found.state if found else "missing",
                "kept": clone.kept,
                "created_at": clone.created_at,
                "owner": _owner_to_dict(owner),
            }
        )
    return rows


def prune_clones(
    cfg: MobpoolConfig,
    adapters: dict[str, PlatformAdapter],
    *,
    include_kept: bool = False,
) -> list[dict[str, Any]]:
    """Delete copies that no lease uses any more (`mobpool clones --prune`)."""
    outcomes: list[dict[str, Any]] = []
    for row in list_clones(cfg, adapters):
        outcome = {"name": row["name"], "device_id": row["device_id"], "deleted": False}
        outcomes.append(outcome)
        if row["owner"] is not None:
            outcome["reason"] = f"in use by {row['owner']['display']}"
            continue
        if row["kept"] and not include_kept:
            outcome["reason"] = "kept on purpose; add --include-kept to delete it"
            continue
        try:
            outcome["reason"] = _prune_one(cfg, adapters[row["platform"]], row)
        except _TOOL_ERRORS as exc:
            outcome["reason"] = str(exc)
        outcome["deleted"] = outcome["reason"] is None
    return outcomes


def _prune_one(
    cfg: MobpoolConfig, adapter: PlatformAdapter, row: dict[str, Any]
) -> str | None:
    """Judge again under the lock, hold the copy, then delete it."""
    name, device_id = row["name"], row["device_id"]
    with acquire_lock(cfg.lock_dir):
        clone = load_clones(cfg).get(name)
        if clone is None:
            return "already gone"
        if any(
            held.device_id in (clone.source_id, device_id) for held in booting_claims(cfg)
        ):
            return "being created right now"
        if row["state"] == "missing":
            if time.time() - clone.created_at < _COPY_LIMIT_SEC:
                # The system may still finish a copy whose creator was killed.
                return "not there yet; try again in ten minutes"
            if clone.platform == "android":
                # A copy that was cut short has files but is no device yet.
                adapter.delete_clone(clone.name)  # type: ignore[attr-defined]
            with state_lock(cfg.config_dir):
                forget_clone(cfg, name)
            return None
        if row["state"] != "Shutdown":
            refusal = reuse_refusal(cfg, adapter, device_id)
            if refusal is not None:
                return f"still running: {refusal}"
        with state_lock(cfg.config_dir):
            if read_active_claim(cfg, device_id) is not None:
                return "in use"
            if not clone.device_id:
                # Its creator died before noting the id; the name is ours.
                update_clone(cfg, name, device_id=device_id)
                clone = load_clones(cfg)[name]
            write_claim(cfg, device_id, clone.platform, owner="clone-cleanup", ttl_sec=600)
    try:
        if row["state"] != "Shutdown" and not adapter.release_device(
            device_id, keep_apps=True
        ):
            return "shutdown failed"
        return _delete_clone(cfg, adapter, clone)
    finally:
        with state_lock(cfg.config_dir):
            remove_claim(cfg, device_id)
