"""Process ancestry capture and liveness checks.

A lease says who owns a device but not whether that session is still
running.  This module records the ancestor process chain of the `mobpool`
process that took the lease, so a later read-only audit can tell whether
the borrowing session is still alive.

A pid on its own is not identity: the kernel reuses pids, so a recorded
pid only names the same process when its start time matches too.  Every
recorded entry therefore carries the process start time.
"""

from __future__ import annotations

from dataclasses import dataclass
from functools import lru_cache
import os
import subprocess
import time
from typing import Callable, Mapping

# `ps` reports elapsed whole seconds, so two start times computed from it
# can differ by up to one second each way.
START_TIME_TOLERANCE_SEC = 2.0


@dataclass(frozen=True)
class ProcessRow:
    """One live process as seen by the snapshot."""

    pid: int
    ppid: int
    start_time: float
    command: str


@dataclass(frozen=True)
class AncestorProcess:
    """A process recorded when a lease was taken."""

    pid: int
    start_time: float
    command: str

    def to_dict(self) -> dict[str, object]:
        return {
            "pid": self.pid,
            "start_time": self.start_time,
            "command": self.command,
        }

    @classmethod
    def from_dict(cls, data: object) -> "AncestorProcess | None":
        if not isinstance(data, Mapping):
            return None
        try:
            pid = int(data["pid"])  # type: ignore[index]
            start_time = float(data["start_time"])  # type: ignore[index]
        except (KeyError, TypeError, ValueError):
            return None
        return cls(
            pid=pid,
            start_time=start_time,
            command=str(data.get("command", "") or ""),
        )


def parse_elapsed_seconds(text: str) -> float | None:
    """Parse a `ps` elapsed-time field (``[[dd-]hh:]mm:ss``) into seconds."""
    raw = text.strip()
    if not raw:
        return None
    days = 0.0
    if "-" in raw:
        day_part, _, raw = raw.partition("-")
        try:
            days = float(day_part)
        except ValueError:
            return None
    parts = raw.split(":")
    if not 1 <= len(parts) <= 3:
        return None
    seconds = 0.0
    for part in parts:
        try:
            seconds = seconds * 60.0 + float(part)
        except ValueError:
            return None
    return days * 86400.0 + seconds


@lru_cache(maxsize=1)
def current_boot_session() -> str:
    """Id of this run of the Mac; it changes on every restart.

    Empty when the platform cannot say, which callers treat as "unknown",
    never as "restarted".
    """
    try:
        proc = subprocess.run(
            ["sysctl", "-n", "kern.bootsessionuuid"],
            capture_output=True,
            text=True,
            timeout=5,
        )
    except Exception:
        return ""
    return proc.stdout.strip() if proc.returncode == 0 else ""


def process_start_time(
    matches: Callable[[str], bool],
    run: Callable[..., subprocess.CompletedProcess] = subprocess.run,
) -> float | None:
    """Start time of the newest process whose full command line matches."""
    try:
        proc = run(
            ["ps", "-axww", "-o", "etime=,command="],
            capture_output=True,
            text=True,
            timeout=10,
        )
    except Exception:
        return None
    if proc.returncode != 0:
        return None
    now = time.time()
    starts: list[float] = []
    for line in proc.stdout.splitlines():
        etime, _, command = line.strip().partition(" ")
        elapsed = parse_elapsed_seconds(etime)
        if elapsed is not None and matches(command):
            starts.append(now - elapsed)
    return max(starts) if starts else None


def read_process_table(
    run: Callable[..., subprocess.CompletedProcess] = subprocess.run,
) -> dict[int, ProcessRow]:
    """Snapshot every live process as ``pid -> ProcessRow``.

    Returns an empty mapping when the platform tools cannot answer; a
    missing snapshot only means "no ancestry known", never a failure.
    """
    try:
        result = run(
            ["ps", "-axo", "pid=,ppid=,etime=,comm="],
            capture_output=True,
            text=True,
            timeout=10,
        )
    except Exception:
        return {}
    if getattr(result, "returncode", 1) != 0:
        return {}
    now = time.time()
    table: dict[int, ProcessRow] = {}
    for line in (getattr(result, "stdout", "") or "").splitlines():
        parts = line.strip().split(None, 3)
        if len(parts) < 3:
            continue
        try:
            pid = int(parts[0])
            ppid = int(parts[1])
        except ValueError:
            continue
        elapsed = parse_elapsed_seconds(parts[2])
        command = parts[3] if len(parts) > 3 else ""
        start_time = now - elapsed if elapsed is not None else now
        table[pid] = ProcessRow(
            pid=pid, ppid=ppid, start_time=start_time, command=command
        )
    return table


def alive_ancestor_commands(
    ancestors: tuple[AncestorProcess, ...] | list[AncestorProcess],
    table: Mapping[int, ProcessRow] | None = None,
) -> tuple[str, ...]:
    """Names of the recorded ancestors that are still the same live process.

    The recorded order is kept (nearest process first) and only the last
    element of the command path is returned, so a report says
    ``OpenMausBot`` instead of a long absolute path.
    """
    rows = table if table is not None else read_process_table()
    names: list[str] = []
    for ancestor in ancestors:
        row = rows.get(ancestor.pid)
        if row is None:
            continue
        if abs(row.start_time - ancestor.start_time) > START_TIME_TOLERANCE_SEC:
            continue
        name = os.path.basename(ancestor.command or "")
        if name:
            names.append(name)
    return tuple(names)


def capture_ancestors(
    table: Mapping[int, ProcessRow] | None = None,
    now: float | None = None,
    pid: int | None = None,
) -> tuple[AncestorProcess, ...]:
    """Record the process chain of ``pid`` up to (but not including) launchd.

    The chain starts at the calling `mobpool` process, so the session that
    launched it shows up as an ancestor further up.
    """
    rows = table if table is not None else read_process_table()
    current = os.getpid() if pid is None else pid
    chain: list[AncestorProcess] = []
    seen: set[int] = set()
    while current and current > 1 and current not in seen:
        seen.add(current)
        row = rows.get(current)
        if row is None:
            break
        chain.append(
            AncestorProcess(
                pid=row.pid,
                start_time=row.start_time,
                command=row.command,
            )
        )
        current = row.ppid
    return tuple(chain)


def separate_process_alive(
    ancestors: tuple[AncestorProcess, ...],
    table: Mapping[int, ProcessRow] | None = None,
    own: tuple[AncestorProcess, ...] | None = None,
) -> bool:
    """Whether a recorded process that is not above us is still running.

    Processes shared with the caller, such as the terminal or the app both
    sessions run in, say nothing about the other session.
    """
    rows = table if table is not None else read_process_table()
    mine = {item.pid for item in (capture_ancestors(rows) if own is None else own)}
    alive, _total = alive_ancestors(
        [item for item in ancestors if item.pid not in mine], rows
    )
    return alive > 0


def alive_ancestors(
    ancestors: tuple[AncestorProcess, ...] | list[AncestorProcess],
    table: Mapping[int, ProcessRow] | None = None,
) -> tuple[int, int]:
    """Count recorded ancestors that are still the same live process.

    A recorded pid counts as alive only when the pid exists *and* its
    start time matches, so a reused pid is not mistaken for the original
    process.  Returns ``(alive, recorded)``.
    """
    rows = table if table is not None else read_process_table()
    alive = 0
    for ancestor in ancestors:
        row = rows.get(ancestor.pid)
        if row is None:
            continue
        if abs(row.start_time - ancestor.start_time) <= START_TIME_TOLERANCE_SEC:
            alive += 1
    return alive, len(ancestors)
