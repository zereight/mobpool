"""`mobpool run -- <command>`: a device for exactly as long as a command runs."""

from __future__ import annotations

import os
import shutil
import signal
import subprocess
import sys
import threading
from typing import Callable

from mobpool.claims import read_active_claim, renew_claim
from mobpool.config import MobpoolConfig
from mobpool.events import EVENT_RENEW, append_event
from mobpool.lock import LockTimeoutError, state_lock
from mobpool.platforms.base import PlatformAdapter
from mobpool.service import ServiceResult, release_device

# How long a command may take to end after it was asked to stop.
_STOP_GRACE_SEC = 10.0
# Exit status when mobpool, not the command, failed.
RUN_FAILED = 125


def _holds(cfg: MobpoolConfig, device_id: str, lease_id: str) -> bool:
    claim = read_active_claim(cfg, device_id)
    return claim is not None and claim.lease_id == lease_id


def _extend(cfg: MobpoolConfig, device_id: str, lease_id: str) -> bool:
    """Renew our lease; False only when it is certain that we lost it."""
    try:
        with state_lock(cfg.config_dir):
            if not _holds(cfg, device_id, lease_id):
                return False
            record = renew_claim(cfg, device_id)
    except (LockTimeoutError, OSError):
        return True  # Tried again at the next beat, well before the lease ends.
    if record is None:
        return False
    append_event(
        cfg,
        EVENT_RENEW,
        device_id=record.device_id,
        platform=record.platform,
        owner=record.owner,
        workspace=record.workspace,
        ttl_sec=record.ttl_sec,
        expires_at=record.expires_at,
        session=record.session,
    )
    return True


def _stop(child: subprocess.Popen) -> None:
    if child.poll() is not None:
        return
    child.terminate()
    try:
        child.wait(timeout=_STOP_GRACE_SEC)
    except subprocess.TimeoutExpired:
        child.kill()


def run_with_device(
    cfg: MobpoolConfig,
    adapters: dict[str, PlatformAdapter],
    lease: ServiceResult,
    command: list[str],
    *,
    keep_apps: bool = False,
    allow_sleep: bool = False,
    beat_sec: float | None = None,
    warn: Callable[[str], None] = lambda line: print(line, file=sys.stderr),
) -> int:
    """Run ``command`` on the leased device, then release the device.

    Returns the command's own status (128 + n when signal n ended it), or 125
    when mobpool itself failed: the command did not start or the lease was lost.
    """
    device_id = str(lease.data["device_id"])
    lease_id = str(lease.data["lease_id"])
    env = {
        **os.environ,
        "MOBPOOL_DEVICE_ID": device_id,
        "MOBPOOL_TARGET_ID": str(lease.data["target_id"]),
        "MOBPOOL_PLATFORM": str(lease.data["platform"]),
    }
    if lease.data["platform"] == "android":
        env["ANDROID_SERIAL"] = str(lease.data["target_id"])

    child: subprocess.Popen | None = None
    awake: subprocess.Popen | None = None
    done = threading.Event()
    lost = threading.Event()
    asked_to_stop: list[int] = []

    def _on_signal(signum: int, _frame: object) -> None:
        asked_to_stop.append(signum)
        # Ctrl-C reaches the command through the terminal already.
        if signum != signal.SIGINT and child is not None and child.poll() is None:
            child.send_signal(signum)

    def _beat(process: subprocess.Popen) -> None:
        every = beat_sec or max(20.0, float(lease.data["ttl_sec"]) / 3)
        while not done.wait(every):
            if not _extend(cfg, device_id, lease_id):
                lost.set()
                warn(f"mobpool: the lease on {device_id} was lost; stopping the command.")
                _stop(process)
                return

    handled = (signal.SIGINT, signal.SIGTERM, signal.SIGHUP)
    in_main = threading.current_thread() is threading.main_thread()
    previous = {s: signal.signal(s, _on_signal) for s in handled} if in_main else {}
    beat: threading.Thread | None = None
    try:
        if asked_to_stop:
            return 128 + asked_to_stop[0]
        try:
            child = subprocess.Popen(command, env=env)
        except OSError as exc:
            warn(f"mobpool: could not run {command[0]}: {exc}")
            return RUN_FAILED
        caffeinate = None if allow_sleep else shutil.which("caffeinate")
        if caffeinate:
            # -w: ends with us, whatever way we end.
            awake = subprocess.Popen(
                [caffeinate, "-i", "-w", str(os.getpid())],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
        beat = threading.Thread(target=_beat, args=(child,), daemon=True)
        beat.start()
        status = child.wait()
        if lost.is_set():
            return RUN_FAILED
        return status if status >= 0 else 128 - status
    finally:
        done.set()
        if child is not None:
            _stop(child)
        if beat is not None:
            beat.join()
        if awake is not None:
            awake.terminate()
            awake.wait()
        # Only our own lease: after a loss the device is someone else's.
        if _holds(cfg, device_id, lease_id):
            result = release_device(cfg, adapters, device_id, keep_apps, force=True)
            warn(result.message)
        for signum, handler in previous.items():
            signal.signal(signum, handler)
