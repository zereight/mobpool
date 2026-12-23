"""Read-only staleness report for booted pool devices.

A session that ends without releasing its lease leaves a booted device
holding pool capacity.  This module answers the question "could this
device have been shut down?" with numbers instead of guesses, using the
event log written by :mod:`mobpool.events`:

* the lease expired long enough ago,
* every process recorded when the lease was taken is gone (pid *and*
  start time must match, so a reused pid does not count),
* nobody owns the device any more and the target app is not running.

Only the most recent lease counts: the events from the last ``acquire``
on.  A lease that was released on purpose leaves no open lease to
expire, so such a device is kept even when it was booted again outside
mobpool afterwards.

Nothing here changes a device, a lease or a pool.  The report only
labels devices; acting on it is a separate, explicit step.
"""

from __future__ import annotations

from dataclasses import dataclass
import time
from typing import Any, Mapping

from mobpool.claims import resolve_owner
from mobpool.config import MobpoolConfig
from mobpool.events import (
    EVENT_ACQUIRE,
    EVENT_BOOT_FAIL,
    EVENT_BOOT_START,
    EVENT_RELEASE,
    EVENT_STALE_SEEN,
    append_event,
    read_events,
)
from mobpool.platforms.base import PlatformAdapter
from mobpool.pool_store import load_pools
from mobpool.procs import (
    AncestorProcess,
    ProcessRow,
    alive_ancestor_commands,
    alive_ancestors,
    current_boot_session,
    read_process_table,
)

VERDICT_CANDIDATE = "candidate"
VERDICT_KEEP = "keep"

REASON_NO_HISTORY = "no history"
REASON_CLAIM_ACTIVE = "claim active"
REASON_APP_RUNNING = "app running"
REASON_FOREIGN_OWNER = "owned by another session"
REASON_NO_EXPIRY = "no expiry record"
REASON_NOT_EXPIRED = "lease not expired"
REASON_NO_ANCESTORS = "no ancestor record"
REASON_ANCESTOR_ALIVE = "ancestor alive"
REASON_RELEASED = "released"
REASON_APP_UNKNOWN = "app state unknown"
REASON_MAC_RESTARTED = "mac restarted"

# A device is up a moment before its lease is logged, and `ps` rounds to
# whole seconds.
_STARTED_TOLERANCE_SEC = 5.0


def _platforms_for(selection: str) -> list[str]:
    return ["ios", "android"] if selection == "all" else [selection]


@dataclass(frozen=True)
class StaleRow:
    """One device as judged by the stale check."""

    platform: str
    device_id: str
    name: str
    verdict: str
    reason_code: str
    reason: str
    last_event: str = ""
    last_event_age_sec: float | None = None
    last_owner: str = ""
    last_workspace: str = ""
    expired_ago_min: float | None = None
    ancestors_alive: int | None = None
    ancestors_total: int | None = None
    ancestors_alive_commands: tuple[str, ...] = ()
    app_running: bool = False
    owner_source: str = ""
    owner_label: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "platform": self.platform,
            "device_id": self.device_id,
            "name": self.name,
            "verdict": self.verdict,
            "reason_code": self.reason_code,
            "reason": self.reason,
            "last_event": self.last_event,
            "last_event_age_sec": self.last_event_age_sec,
            "last_owner": self.last_owner,
            "last_workspace": self.last_workspace,
            "expired_ago_min": self.expired_ago_min,
            "ancestors_alive": self.ancestors_alive,
            "ancestors_total": self.ancestors_total,
            "ancestors_alive_commands": list(self.ancestors_alive_commands),
            "app_running": self.app_running,
            "owner_source": self.owner_source,
            "owner_label": self.owner_label,
        }


def _ancestors_from_event(event: Mapping[str, Any]) -> tuple[AncestorProcess, ...]:
    raw = event.get("ancestors")
    if not isinstance(raw, list):
        return ()
    parsed: list[AncestorProcess] = []
    for item in raw:
        ancestor = AncestorProcess.from_dict(item)
        if ancestor is not None:
            parsed.append(ancestor)
    return tuple(parsed)


def _lease_history(history: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Drop the report's own records, so a verdict never reads itself.

    ``stale_seen`` lines are written by this very command; counting them
    would make every device look like its last lease event was a report.
    """
    return [
        event
        for event in history
        if str(event.get("event", "")) != EVENT_STALE_SEEN
    ]


def _last_lease_cycle(history: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """The events of the most recent lease, from its ``acquire`` on.

    A boot that never became a lease counts too: its ``boot_start`` names the
    session that left the device running.  A device that was released and booted again outside mobpool still
    carries the expired lease of the cycle before it, so only the last
    cycle may decide the verdict.
    """
    for index in range(len(history) - 1, -1, -1):
        if str(history[index].get("event", "")) in (EVENT_ACQUIRE, EVENT_BOOT_START):
            return list(history[index:])
    return list(history)


def _history_facts(history: list[dict[str, Any]]) -> dict[str, Any]:
    """Pull the facts the verdict needs out of one device's event history.

    Only the most recent lease cycle counts (see :func:`_last_lease_cycle`):
    its expiry, its recorded ancestors and whether it was released.
    """
    facts: dict[str, Any] = {
        "last_event": "",
        "last_ts": None,
        "last_owner": "",
        "last_workspace": "",
        "expires_at": None,
        "ancestors": (),
        "released": False,
        "has_acquire": False,
        "boot_session": "",
        "booted_by": None,
    }
    expires_at: float | None = None
    for event in _last_lease_cycle(history):
        name = str(event.get("event", ""))
        ts = event.get("ts")
        if isinstance(ts, (int, float)):
            facts["last_ts"] = float(ts)
            facts["last_event"] = name
        if name in (EVENT_ACQUIRE, EVENT_BOOT_START):
            facts["boot_session"] = str(event.get("boot_session", "") or "")
            # Latest moment at which this lease can have started the device.
            facts["booted_by"] = event.get(
                "ts" if name == EVENT_ACQUIRE else "expires_at"
            )
            facts["has_acquire"] = True
            facts["last_owner"] = str(event.get("owner", "") or "")
            facts["last_workspace"] = str(event.get("workspace", "") or "")
            facts["ancestors"] = _ancestors_from_event(event)
        elif name == EVENT_RELEASE or (
            name == EVENT_BOOT_FAIL and event.get("stopped") is True
        ):
            facts["released"] = True
        raw_expiry = event.get("expires_at")
        if isinstance(raw_expiry, (int, float)):
            expires_at = float(raw_expiry)
    facts["expires_at"] = expires_at
    return facts


def app_running_state(adapter: PlatformAdapter, device_id: str) -> bool | None:
    """Tri-state app check: None when the device could not be asked."""
    strict = getattr(adapter, "app_running_state", None)
    try:
        if callable(strict):
            return strict(device_id)
        return bool(adapter.is_app_running(device_id))
    except Exception:
        return None


def reuse_refusal(
    cfg: MobpoolConfig,
    adapter: PlatformAdapter,
    device_id: str,
    *,
    explicit: bool = False,
    now: float | None = None,
    process_table: Mapping[int, ProcessRow] | None = None,
) -> str | None:
    """Why a running device must not be leased again, or None if it may be.

    By itself mobpool only takes back what its own dead session left behind:
    the stale verdict must be ``candidate`` and the device must not have been
    started again since.  ``explicit`` (``--reuse-booted``) also accepts a
    device mobpool knows nothing about, but never one that shows any sign of
    use.
    """
    current = time.time() if now is None else now
    app_state = app_running_state(adapter, device_id)
    owner = resolve_owner(
        cfg,
        device_id,
        app_running_fn=lambda _device_id: app_state is True,
        match_workspace=False,
    )
    if owner is not None:
        return f"in use by {owner.display()}"
    if app_state is None:
        return "could not check the target app"

    table = process_table if process_table is not None else read_process_table()
    if not table:
        return "could not read the process list"
    history = _lease_history(read_events(cfg, device_id=device_id))
    facts = _history_facts(history)
    if explicit:
        alive, _total = alive_ancestors(facts["ancestors"], table)
        if alive and not facts["released"]:
            return "the session that leased it is still alive"
    else:
        row = _evaluate_device(
            cfg,
            adapter,
            adapter.platform,
            device_id,
            "",
            history,
            table,
            current,
            cfg.stale_after_min,
        )
        if row.verdict != VERDICT_CANDIDATE:
            return row.reason
        started_fn = getattr(adapter, "started_at", None)
        started = started_fn(device_id) if callable(started_fn) else None
        booted_by = facts["booted_by"]
        if started is None or not isinstance(booted_by, (int, float)):
            return "could not tell who started it"
        if started > booted_by + _STARTED_TOLERANCE_SEC:
            return "started again outside mobpool"

    ready_fn = getattr(adapter, "is_ready", None)
    if callable(ready_fn) and not ready_fn(device_id):
        return "not responding"
    return None


def _evaluate_device(
    cfg: MobpoolConfig,
    adapter: PlatformAdapter,
    platform: str,
    device_id: str,
    name: str,
    history: list[dict[str, Any]],
    table: Mapping[int, ProcessRow],
    current: float,
    threshold_min: int,
) -> StaleRow:
    def _keep(code: str, reason: str, **kwargs: Any) -> StaleRow:
        return StaleRow(
            platform=platform,
            device_id=device_id,
            name=name,
            verdict=VERDICT_KEEP,
            reason_code=code,
            reason=reason,
            **kwargs,
        )

    facts = _history_facts(history)
    last_ts = facts["last_ts"]
    age = None if last_ts is None else max(0.0, current - last_ts)
    common: dict[str, Any] = {
        "last_event": facts["last_event"],
        "last_event_age_sec": age,
        "last_owner": facts["last_owner"],
        "last_workspace": facts["last_workspace"],
    }

    if not history:
        return _keep(REASON_NO_HISTORY, "no history", **common)

    app_state = app_running_state(adapter, device_id)
    app_running = app_state is True
    common["app_running"] = app_running

    owner = resolve_owner(
        cfg,
        device_id,
        app_running_fn=(lambda _device_id: app_running),
        match_workspace=False,
    )
    if owner is not None:
        common["owner_source"] = owner.source
        common["owner_label"] = owner.label
        if owner.source == "app":
            return _keep(REASON_APP_RUNNING, "app running", **common)
        if owner.source == "mobpool":
            return _keep(
                REASON_CLAIM_ACTIVE, f"claim active ({owner.label})", **common
            )
        return _keep(
            REASON_FOREIGN_OWNER,
            f"owned by another session ({owner.source}:{owner.label})",
            **common,
        )

    if facts["released"] and facts["has_acquire"]:
        # The lease of this cycle was handed back on purpose, so there is
        # no open lease left to expire.  A device booted again outside
        # mobpool after that is not a stale lease, it is a free device.
        return _keep(REASON_RELEASED, "released (no open lease)", **common)

    if app_state is None:
        return _keep(REASON_APP_UNKNOWN, "could not check the target app", **common)

    if facts["boot_session"] and current_boot_session() not in (
        "",
        facts["boot_session"],
    ):
        # The lease's own device went down with the Mac; whatever runs now
        # was started by someone else.
        return _keep(
            REASON_MAC_RESTARTED, "started after the Mac restarted", **common
        )

    expires_at = facts["expires_at"]
    if expires_at is None:
        return _keep(REASON_NO_EXPIRY, "no expiry record", **common)

    expired_min = (current - expires_at) / 60.0
    common["expired_ago_min"] = expired_min
    if expired_min < 0:
        return _keep(REASON_NOT_EXPIRED, "lease not expired", **common)
    if expired_min < threshold_min:
        return _keep(
            REASON_NOT_EXPIRED,
            f"expired {int(expired_min)}m ago (under {threshold_min}m)",
            **common,
        )

    ancestors = facts["ancestors"]
    if not ancestors:
        return _keep(REASON_NO_ANCESTORS, "no ancestor record", **common)
    alive, total = alive_ancestors(ancestors, table)
    alive_commands = alive_ancestor_commands(ancestors, table)
    common["ancestors_alive"] = alive
    common["ancestors_total"] = total
    common["ancestors_alive_commands"] = alive_commands
    if alive > 0:
        detail = f": {', '.join(alive_commands)}" if alive_commands else ""
        return _keep(
            REASON_ANCESTOR_ALIVE,
            f"ancestor alive ({alive}/{total}{detail})",
            **common,
        )

    return StaleRow(
        platform=platform,
        device_id=device_id,
        name=name,
        verdict=VERDICT_CANDIDATE,
        reason_code=VERDICT_CANDIDATE,
        reason=(
            f"expired {int(expired_min)}m ago, no live ancestors ({alive}/{total})"
        ),
        **common,
    )


def collect_stale(
    cfg: MobpoolConfig,
    adapters: dict[str, PlatformAdapter],
    platform_sel: str = "all",
    *,
    now: float | None = None,
    stale_after_min: int | None = None,
    process_table: Mapping[int, ProcessRow] | None = None,
    record_events: bool = True,
) -> list[StaleRow]:
    """Report every booted pool device with a staleness verdict.

    Read-only: no device is booted, shut down, released or re-claimed.
    """
    current = time.time() if now is None else now
    threshold = cfg.stale_after_min if stale_after_min is None else stale_after_min
    table = process_table if process_table is not None else read_process_table()
    pools = load_pools(cfg)
    rows: list[StaleRow] = []

    for platform in _platforms_for(platform_sel):
        adapter = adapters.get(platform)
        if adapter is None:
            continue
        try:
            ok, _reason = adapter.is_available()
        except Exception:
            continue
        if not ok:
            continue
        pool_set = set(pools.get(platform, []))
        try:
            booted = adapter.list_booted()
        except Exception:
            continue
        for device in booted:
            if device.device_id not in pool_set:
                continue
            history = _lease_history(read_events(cfg, device_id=device.device_id))
            row = _evaluate_device(
                cfg,
                adapter,
                platform,
                device.device_id,
                device.name,
                history,
                table,
                current,
                threshold,
            )
            rows.append(row)

    if record_events:
        # Every judgement is recorded, keep and candidate alike, so the
        # log holds the denominator (how many devices were looked at and
        # why each one was kept) and not only the interesting half.
        for row in rows:
            append_event(
                cfg,
                EVENT_STALE_SEEN,
                device_id=row.device_id,
                platform=row.platform,
                owner=row.last_owner,
                workspace=row.last_workspace,
                expired_ago_min=row.expired_ago_min,
                ancestors_alive=row.ancestors_alive,
                ancestors_total=row.ancestors_total,
                ancestors_alive_commands=list(row.ancestors_alive_commands),
                app_running=row.app_running,
                verdict=row.verdict,
                reason_code=row.reason_code,
                reason=row.reason,
            )
    return rows


def stale_summary(rows: list[StaleRow]) -> dict[str, int]:
    counts = {VERDICT_CANDIDATE: 0, VERDICT_KEEP: 0}
    for row in rows:
        counts[row.verdict] = counts.get(row.verdict, 0) + 1
    return counts


def format_age(seconds: float | None) -> str:
    if seconds is None:
        return "unknown"
    minutes = int(seconds // 60)
    if minutes < 60:
        return f"{minutes}m ago"
    hours = minutes // 60
    return f"{hours}h {minutes % 60}m ago"


def format_stale_report(
    rows: list[StaleRow], stale_after_min: int, *, read_only: bool = True
) -> list[str]:
    """Render the report as plain lines for the CLI."""
    counts = stale_summary(rows)
    lines = [
        (
            f"Stale check{' (read-only)' if read_only else ''}: {counts[VERDICT_CANDIDATE]} candidate, "
            f"{counts[VERDICT_KEEP]} keep "
            f"(lease expired > {stale_after_min}m, no live ancestor, no owner)"
        )
    ]
    for row in rows:
        details = [row.reason]
        if (
            row.expired_ago_min is not None
            and row.expired_ago_min >= 0
            and "expired" not in row.reason
        ):
            details.append(f"lease expired {int(row.expired_ago_min)}m ago")
        if row.ancestors_total and "ancestor" not in row.reason:
            alive = row.ancestors_alive or 0
            details.append(f"ancestors {alive}/{row.ancestors_total} alive")
        if "app" not in row.reason:
            details.append("app running" if row.app_running else "app not running")
        if row.last_event:
            details.append(
                f"last {row.last_event} {format_age(row.last_event_age_sec)}"
            )
        if row.last_owner:
            workspace = row.last_workspace or "unknown"
            details.append(f"last owner {row.last_owner} @{workspace}")
        lines.append(
            f"  {row.verdict.upper():<9} [{row.platform}] {row.device_id} "
            f"({row.name}) - " + ", ".join(details)
        )
    if not rows:
        lines.append("  No booted pool devices.")
    if read_only:
        lines.append(
            "No device was changed. To shut the candidates down: mobpool stale --apply"
            if counts[VERDICT_CANDIDATE]
            else "No device was changed; this command only reports."
        )
    return lines
