"""Who waits for a device, and who is next.

Each `acquire --wait` leaves a small ticket file while it waits. A ticket
counts only while its process lives and keeps touching it, so a killed waiter
never holds up the others.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass, replace
import json
import os
from pathlib import Path
import time
import uuid

from mobpool.config import MobpoolConfig
from mobpool.jsonfile import pid_alive, write_json

# A waiter gains this much priority per full minute, so that a low priority
# delays a request but never starves it.
AGING_PER_MINUTE = 100
PRIORITY_LIMIT = 1000
# Longer than one round of polling, slow device listings included.
_SILENT_AFTER_SEC = 120.0


@dataclass(frozen=True)
class Ticket:
    ticket_id: str
    platform: str
    owner: str
    priority: int
    since: float
    pid: int
    seen: float
    # False when only this waiter's own limits or wishes hold it back; others
    # may then pass it.
    blocking: bool = True
    # True for a request that takes only certain devices. Others may take a
    # running device past it, because it had its chance and did not want it.
    choosy: bool = False

    def rank(self, now: float) -> tuple[float, float, str]:
        """Sort key: the smallest is served first."""
        aged = self.priority + AGING_PER_MINUTE * int(max(0.0, now - self.since) // 60)
        return (-aged, self.since, self.ticket_id)


def new_ticket(
    platform: str, owner: str, priority: int, choosy: bool = False
) -> Ticket:
    now = time.time()
    return Ticket(uuid.uuid4().hex, platform, owner, priority, now, os.getpid(), now, choosy=choosy)


def _folder(cfg: MobpoolConfig) -> Path:
    return cfg.config_dir / "queue"


def write_ticket(cfg: MobpoolConfig, ticket: Ticket, *, blocking: bool) -> None:
    current = replace(ticket, seen=time.time(), blocking=blocking)
    write_json(_folder(cfg) / f"{ticket.ticket_id}.json", asdict(current))


def remove_ticket(cfg: MobpoolConfig, ticket: Ticket) -> None:
    (_folder(cfg) / f"{ticket.ticket_id}.json").unlink(missing_ok=True)


def waiting(cfg: MobpoolConfig, platform: str | None = None) -> list[Ticket]:
    """Live tickets, next one first. Leftovers of dead waiters are removed."""
    now = time.time()
    found: list[Ticket] = []
    for path in _folder(cfg).glob("*.json"):
        try:
            ticket = Ticket(**json.loads(path.read_text(encoding="utf-8")))
        except (OSError, ValueError, TypeError):
            continue
        if not pid_alive(ticket.pid) or now - ticket.seen > _SILENT_AFTER_SEC:
            path.unlink(missing_ok=True)
        elif platform is None or ticket.platform == platform:
            found.append(ticket)
    return sorted(found, key=lambda item: item.rank(now))


def waiting_before(cfg: MobpoolConfig, mine: Ticket) -> list[Ticket]:
    """The waiters that have to be served before ``mine``, next one first."""
    now = time.time()
    return [
        ticket
        for ticket in waiting(cfg, mine.platform)
        if ticket.blocking
        and ticket.ticket_id != mine.ticket_id
        and ticket.rank(now) < mine.rank(now)
    ]
