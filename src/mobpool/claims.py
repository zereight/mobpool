"""TTL-based ownership leases and external owner detection."""

from __future__ import annotations

from dataclasses import dataclass, replace
import glob
import json
import os
from pathlib import Path
import re
import tempfile
import time
from typing import Callable
import uuid

from mobpool.config import AUTO_SESSION_PREFIX, MobpoolConfig
from mobpool.events import EVENT_EXPIRE, append_event
from mobpool.lock import LockTimeoutError, state_lock
from mobpool.procs import (
    AncestorProcess,
    current_boot_session,
    separate_process_alive,
)

STATE_ACTIVE = "active"
STATE_BOOTING = "booting"


_SAFE_FILENAME_RE = re.compile(r"[^A-Za-z0-9._-]+")


@dataclass(frozen=True)
class ClaimRecord:
    device_id: str
    platform: str
    owner: str
    workspace: str
    created_at: float
    updated_at: float
    expires_at: float
    ttl_sec: int
    session: str = ""
    ancestors: tuple[AncestorProcess, ...] = ()
    state: str = STATE_ACTIVE
    lease_id: str = ""
    boot_session: str = ""
    # The mobpool process doing the boot; only meaningful while booting.
    booting_pid: int = 0
    # MOBPOOL_OWNER of the session, as opposed to the label of this lease.
    owner_label: str = ""
    request_id: str = ""

    def ended(self, now: float) -> bool:
        """Whether this lease no longer protects its device.

        Besides running out, a lease ends when the Mac restarted (nothing it
        described is still running) and a booting reservation ends as soon as
        the process that was booting the device is gone.
        """
        if self.expires_at <= now:
            return True
        if self.boot_session:
            current = current_boot_session()
            if current and current != self.boot_session:
                return True
        return (
            self.state == STATE_BOOTING
            and self.booting_pid > 0
            and not _pid_alive(self.booting_pid)
        )

    def remaining_sec(self, now: float | None = None) -> int:
        current = time.time() if now is None else now
        return max(0, int(self.expires_at - current))

    def to_dict(self) -> dict[str, object]:
        return {
            "device_id": self.device_id,
            "platform": self.platform,
            "owner": self.owner,
            "workspace": self.workspace,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
            "expires_at": self.expires_at,
            "ttl_sec": self.ttl_sec,
            "session": self.session,
            "ancestors": [ancestor.to_dict() for ancestor in self.ancestors],
            "state": self.state,
            "lease_id": self.lease_id,
            "boot_session": self.boot_session,
            "booting_pid": self.booting_pid,
            "owner_label": self.owner_label,
            "request_id": self.request_id,
        }

    @classmethod
    def from_dict(cls, data: dict[str, object]) -> "ClaimRecord":
        raw_ancestors = data.get("ancestors")
        ancestors: list[AncestorProcess] = []
        if isinstance(raw_ancestors, list):
            for item in raw_ancestors:
                parsed = AncestorProcess.from_dict(item)
                if parsed is not None:
                    ancestors.append(parsed)
        return cls(
            device_id=str(data["device_id"]),
            platform=str(data.get("platform", "unknown")),
            owner=str(data.get("owner", "session")),
            workspace=str(data.get("workspace", "")),
            created_at=float(data.get("created_at", 0.0)),
            updated_at=float(data.get("updated_at", 0.0)),
            expires_at=float(data.get("expires_at", 0.0)),
            ttl_sec=int(data.get("ttl_sec", 0)),
            session=str(data.get("session", "") or ""),
            ancestors=tuple(ancestors),
            state=str(data.get("state", "") or STATE_ACTIVE),
            lease_id=str(data.get("lease_id", "") or ""),
            boot_session=str(data.get("boot_session", "") or ""),
            booting_pid=int(data.get("booting_pid", 0) or 0),
            owner_label=str(data.get("owner_label", "") or ""),
            request_id=str(data.get("request_id", "") or ""),
        )


@dataclass(frozen=True)
class OwnerInfo:
    source: str
    label: str
    is_self: bool
    expires_in_sec: int | None = None
    state: str = STATE_ACTIVE

    def display(self) -> str:
        suffix = ""
        if self.expires_in_sec is not None:
            mins = max(1, (self.expires_in_sec + 59) // 60)
            suffix += f" ({mins}m left)"
        if self.state == STATE_BOOTING:
            suffix += " (booting)"
        if self.is_self:
            suffix += " (self)"
        return f"{self.source}:{self.label}{suffix}"


def _pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


def _safe_id(device_id: str) -> str:
    return _SAFE_FILENAME_RE.sub("_", device_id)


def claim_path(cfg: MobpoolConfig, device_id: str) -> Path:
    return cfg.claims_dir / f"{_safe_id(device_id)}.json"


def _default_owner_label(cfg: MobpoolConfig) -> str:
    if cfg.owner_label:
        return cfg.owner_label
    name = cfg.workspace.name.strip()
    return name or "session"


def _workspace_matches(cfg: MobpoolConfig, path_str: str) -> bool:
    if not path_str:
        return False
    try:
        target = Path(path_str).resolve()
    except OSError:
        return False
    current = cfg.workspace
    return current == target or target in current.parents


def _atomic_write_json(target: Path, data: dict[str, object]) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    raw = json.dumps(data, indent=2) + "\n"
    tmp_path: str | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=target.parent,
            prefix=f".{target.name}.",
            suffix=".tmp",
            delete=False,
        ) as fh:
            tmp_path = fh.name
            fh.write(raw)
        os.replace(tmp_path, target)
    except Exception:
        if tmp_path:
            try:
                os.unlink(tmp_path)
            except OSError:
                pass
        raise


def lease_ttl(cfg: MobpoolConfig, ttl_sec: int | None) -> int:
    """The TTL a lease gets: at least a minute, at most ``max_ttl_sec``."""
    wanted = cfg.default_ttl_sec if ttl_sec is None else int(ttl_sec)
    return min(max(60, wanted), cfg.max_ttl_sec)


def current_session(cfg: MobpoolConfig) -> str:
    return os.environ.get("MOBPOOL_SESSION", "").strip() or cfg.session


def _is_own_lease(cfg: MobpoolConfig, record: ClaimRecord) -> bool:
    """Whether the calling session is the one that holds this lease.

    A session id decides when both sides have one. An id taken from the agent
    runtime changes when a conversation is resumed, so such a mismatch only
    counts while the other session's own process still runs. Without ids the
    owner labels and then the workspace decide.
    """
    mine = current_session(cfg)
    theirs = record.session
    if mine and theirs:
        if mine == theirs:
            return True
        detected = AUTO_SESSION_PREFIX
        if not mine.startswith(detected) and not theirs.startswith(detected):
            return False
        if separate_process_alive(record.ancestors):
            return False
    if cfg.owner_label:
        if record.owner == cfg.owner_label:
            return True
        if record.owner_label and record.owner_label != cfg.owner_label:
            return False
    return _workspace_matches(cfg, record.workspace)


def write_claim(
    cfg: MobpoolConfig,
    device_id: str,
    platform: str,
    owner: str | None = None,
    ttl_sec: int | None = None,
    now: float | None = None,
    workspace: str | None = None,
    session: str | None = None,
    ancestors: tuple[AncestorProcess, ...] | None = None,
    state: str = STATE_ACTIVE,
    request_id: str = "",
) -> ClaimRecord:
    current = time.time() if now is None else now
    ttl = lease_ttl(cfg, ttl_sec)
    label = (owner or "").strip() or _default_owner_label(cfg)
    resolved_workspace = str(cfg.workspace) if workspace is None else workspace
    if session is None:
        session = current_session(cfg)
    record = ClaimRecord(
        device_id=device_id,
        platform=platform,
        owner=label,
        workspace=resolved_workspace,
        created_at=current,
        updated_at=current,
        expires_at=current + ttl,
        ttl_sec=ttl,
        session=str(session or "").strip(),
        ancestors=tuple(ancestors or ()),
        state=state,
        lease_id=uuid.uuid4().hex,
        boot_session=current_boot_session(),
        booting_pid=os.getpid() if state == STATE_BOOTING else 0,
        owner_label=cfg.owner_label,
        request_id=request_id,
    )
    target = claim_path(cfg, device_id)
    _atomic_write_json(target, record.to_dict())
    return record


def read_active_claim(
    cfg: MobpoolConfig,
    device_id: str,
    now: float | None = None,
) -> ClaimRecord | None:
    target = claim_path(cfg, device_id)
    if not target.is_file():
        return None
    try:
        data = json.loads(target.read_text(encoding="utf-8"))
        record = ClaimRecord.from_dict(data)
    except Exception:
        return None
    current = time.time() if now is None else now
    if record.ended(current):
        return None
    return record


def claim_unreadable(cfg: MobpoolConfig, device_id: str) -> bool:
    """Whether a lease file exists that cannot be understood.

    Such a device has an unknown owner; treating it as free could hand a
    device in use to someone else.
    """
    target = claim_path(cfg, device_id)
    try:
        ClaimRecord.from_dict(json.loads(target.read_text(encoding="utf-8")))
    except FileNotFoundError:
        return False
    except Exception:
        return True
    return False


def activate_claim(
    cfg: MobpoolConfig, device_id: str, lease_id: str, ttl_sec: int
) -> ClaimRecord | None:
    """Turn our booting reservation into a lease.

    Call with the state lock held. Returns None when the reservation is no
    longer ours, in which case the device must be left alone.
    """
    record = read_active_claim(cfg, device_id)
    if record is None or record.lease_id != lease_id:
        return None
    current = time.time()
    updated = replace(
        record,
        state=STATE_ACTIVE,
        booting_pid=0,
        updated_at=current,
        expires_at=current + ttl_sec,
        ttl_sec=ttl_sec,
    )
    _atomic_write_json(claim_path(cfg, device_id), updated.to_dict())
    return updated


def active_claims(cfg: MobpoolConfig, now: float | None = None) -> list[ClaimRecord]:
    """Every lease that protects a device right now, reservations included."""
    current = time.time() if now is None else now
    found: list[ClaimRecord] = []
    for path in cfg.claims_dir.glob("*.json"):
        try:
            record = ClaimRecord.from_dict(json.loads(path.read_text(encoding="utf-8")))
        except Exception:
            continue
        if not record.ended(current):
            found.append(record)
    return found


def booting_claims(cfg: MobpoolConfig, now: float | None = None) -> list[ClaimRecord]:
    """Every reservation whose device is being booted right now."""
    return [item for item in active_claims(cfg, now) if item.state == STATE_BOOTING]


def renew_claim(
    cfg: MobpoolConfig,
    device_id: str,
    ttl_sec: int | None = None,
    now: float | None = None,
) -> ClaimRecord | None:
    existing = read_active_claim(cfg, device_id, now=now)
    if existing is None:
        return None
    current = time.time() if now is None else now
    ttl = lease_ttl(cfg, existing.ttl_sec if ttl_sec is None else ttl_sec)
    updated = replace(
        existing, updated_at=current, expires_at=current + ttl, ttl_sec=ttl
    )
    target = claim_path(cfg, device_id)
    _atomic_write_json(target, updated.to_dict())
    return updated


def remove_claim(cfg: MobpoolConfig, device_id: str) -> bool:
    target = claim_path(cfg, device_id)
    try:
        target.unlink()
        return True
    except OSError:
        return False


def prune_expired_claims(cfg: MobpoolConfig, now: float | None = None) -> int:
    if not cfg.claims_dir.is_dir():
        return 0
    current = time.time() if now is None else now

    def _ended(path: Path) -> ClaimRecord | None:
        try:
            record = ClaimRecord.from_dict(json.loads(path.read_text(encoding="utf-8")))
        except Exception:
            return None
        return record if record.ended(current) else None

    ended = [path for path in cfg.claims_dir.glob("*.json") if _ended(path)]
    if not ended:
        return 0
    try:
        # Judge again under the lock: a renew may have replaced the file.
        with state_lock(cfg.config_dir):
            return _remove_ended(cfg, ended, _ended, current)
    except LockTimeoutError:
        return 0


def _remove_ended(
    cfg: MobpoolConfig,
    paths: list[Path],
    read_ended: Callable[[Path], ClaimRecord | None],
    current: float,
) -> int:
    removed = 0
    for path in paths:
        record = read_ended(path)
        if record is not None:
            try:
                path.unlink()
                removed += 1
            except OSError:
                continue
            append_event(
                cfg,
                EVENT_EXPIRE,
                device_id=record.device_id,
                platform=record.platform,
                owner=record.owner,
                workspace=record.workspace,
                observed_at=current,
                expires_at=record.expires_at,
                ttl_sec=record.ttl_sec,
                session=record.session,
                record=record.to_dict(),
            )
    return removed


def _rb_owner(
    cfg: MobpoolConfig, device_id: str, *, match_workspace: bool = True
) -> OwnerInfo | None:
    if cfg.rb_claims_dir is None:
        return None
    owner_file = cfg.rb_claims_dir / device_id / "owner"
    try:
        owner_path = owner_file.read_text(encoding="utf-8").strip()
    except OSError:
        return None
    if not owner_path or not os.path.isdir(owner_path):
        return None
    return OwnerInfo(
        source="rb",
        label=Path(owner_path).name or owner_path,
        is_self=_workspace_matches(cfg, owner_path) if match_workspace else False,
    )


def _legacy_sg_owner(
    cfg: MobpoolConfig, device_id: str, now: float, *, match_workspace: bool = True
) -> OwnerInfo | None:
    path = cfg.legacy_sg_claims_dir / f"{device_id}.json"
    if not path.is_file():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return None
    pid = int(data.get("ownerPid", 0) or 0)
    ts = float(data.get("ts", 0.0) or 0.0)
    if not pid or not _pid_alive(pid) or (now - ts) > 86400:
        return None
    workspace = str(data.get("workspace", ""))
    label = f"{Path(workspace).name or 'session'}@{pid}"
    return OwnerInfo(
        source="sg",
        label=label,
        is_self=_workspace_matches(cfg, workspace) if match_workspace else False,
    )


def _legacy_ad_owner(
    cfg: MobpoolConfig, device_id: str, *, match_workspace: bool = True
) -> OwnerInfo | None:
    if not cfg.legacy_ad_claims_dir.is_dir():
        return None
    for raw_path in sorted(glob.glob(str(cfg.legacy_ad_claims_dir / "*.json"))):
        try:
            data = json.loads(Path(raw_path).read_text(encoding="utf-8"))
        except Exception:
            continue
        pid = int(data.get("ownerPid", 0) or 0)
        did = (data.get("device") or {}).get("id")
        if did == device_id and pid and _pid_alive(pid):
            workspace = str(data.get("workspace", ""))
            return OwnerInfo(
                source="agent-device",
                label=Path(workspace).name or "session",
                is_self=_workspace_matches(cfg, workspace) if match_workspace else False,
            )
    return None


def resolve_owner(
    cfg: MobpoolConfig,
    device_id: str,
    app_running_fn: Callable[[str], bool] | None = None,
    now: float | None = None,
    match_workspace: bool = True,
    self_owners: set[str] | None = None,
) -> OwnerInfo | None:
    current = time.time() if now is None else now

    record = read_active_claim(cfg, device_id, now=current)
    if record is not None:
        if self_owners is not None or not match_workspace:
            is_self = (
                record.owner in self_owners
                if self_owners is not None
                else bool(cfg.owner_label) and record.owner == cfg.owner_label
            ) or (match_workspace and _workspace_matches(cfg, record.workspace))
        else:
            is_self = _is_own_lease(cfg, record)
        return OwnerInfo(
            source="mobpool",
            label=record.owner,
            is_self=is_self,
            expires_in_sec=record.remaining_sec(current),
            state=record.state,
        )
    if claim_unreadable(cfg, device_id):
        return OwnerInfo(source="mobpool", label="unreadable lease", is_self=False)

    for detector in (
        lambda: _rb_owner(cfg, device_id, match_workspace=match_workspace),
        lambda: _legacy_sg_owner(cfg, device_id, current, match_workspace=match_workspace),
        lambda: _legacy_ad_owner(cfg, device_id, match_workspace=match_workspace),
    ):
        found = detector()
        if found is not None:
            return found

    if cfg.app_id and app_running_fn is not None:
        try:
            if app_running_fn(device_id):
                return OwnerInfo(source="app", label=cfg.app_id, is_self=False)
        except Exception:
            pass

    return None
