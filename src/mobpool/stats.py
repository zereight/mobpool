"""Numbers from the event log (`mobpool stats`)."""

from __future__ import annotations

from collections import Counter
import math
import time
from typing import Any

from mobpool.config import MobpoolConfig
from mobpool.events import (
    EVENT_ACQUIRE,
    EVENT_BOOT_FAIL,
    EVENT_REFUSED,
    read_events,
)


def percentile(values: list[float], share: float) -> float | None:
    """The nearest-rank percentile: always a value that was measured."""
    if not values:
        return None
    return sorted(values)[max(0, math.ceil(share * len(values)) - 1)]


def _spread(rows: list[dict[str, Any]], field: str) -> dict[str, Any]:
    # Events from before these fields existed say nothing about time.
    values = [float(row[field]) for row in rows if isinstance(row.get(field), (int, float))]
    return {
        "count": len(values),
        "p50": percentile(values, 0.5),
        "p90": percentile(values, 0.9),
    }


def collect_stats(
    cfg: MobpoolConfig, platforms: list[str], since_sec: int, now: float | None = None
) -> dict[str, Any]:
    start = (time.time() if now is None else now) - since_sec
    recent = [
        row
        for row in read_events(cfg)
        if isinstance(row.get("ts"), (int, float)) and row["ts"] >= start
    ]
    report: dict[str, Any] = {}
    for platform in platforms:
        rows = [row for row in recent if row.get("platform") == platform]
        leases = [row for row in rows if row.get("event") == EVENT_ACQUIRE]
        report[platform] = {
            "leases": len(leases),
            "reused": sum(1 for row in leases if row.get("reused")),
            "wait_sec": _spread(leases, "waited_sec"),
            "boot_sec": _spread(leases, "boot_sec"),
            "boot_failures": sum(1 for row in rows if row.get("event") == EVENT_BOOT_FAIL),
            "refused": dict(
                Counter(
                    str(row.get("code")) for row in rows if row.get("event") == EVENT_REFUSED
                ).most_common()
            ),
        }
    return report


def format_stats(report: dict[str, Any]) -> list[str]:
    def _times(spread: dict[str, Any]) -> str:
        if not spread["count"]:
            return "not measured yet"
        return f"p50 {spread['p50']:.1f}s, p90 {spread['p90']:.1f}s (of {spread['count']})"

    lines: list[str] = []
    for platform, item in report.items():
        refused = ", ".join(f"{code} {n}" for code, n in item["refused"].items())
        lines += [
            f"[{platform}] {item['leases']} leases, {item['reused']} without a boot, "
            f"{item['boot_failures']} failed boots",
            f"  wait  {_times(item['wait_sec'])}",
            f"  boot  {_times(item['boot_sec'])}",
            f"  refused  {refused or 'none'}",
        ]
    return lines
