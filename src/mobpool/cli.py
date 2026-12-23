"""Unified CLI for mobpool (iOS simulators + Android emulators)."""

from __future__ import annotations

import argparse
from contextlib import contextmanager
import json
import re
import signal
import sys
import threading
import time
from typing import Callable, Iterator, Sequence

from mobpool.claims import prune_expired_claims
from mobpool.config import MobpoolConfig, load_config
from mobpool.memory import mac_free_memory_pct
from mobpool.platforms.base import PlatformAdapter
from mobpool.service import (
    ServiceResult,
    acquire_device,
    collect_audit,
    default_adapters,
    evaluate_preflight_report,
    init_pools,
    platforms_for,
    release_device,
    renew_device,
    resolve_device_owner,
    slim_device,
)
from mobpool.stale import collect_stale, format_stale_report, stale_summary


def _finish(result: ServiceResult, as_json: bool) -> int:
    """Print a command's outcome: one line for people, one object for programs."""
    if as_json:
        print(json.dumps(result.to_dict(), indent=2))
    elif result.message:
        print(result.message)
    return result.exit_code


def cmd_init(
    cfg: MobpoolConfig,
    adapters: dict[str, PlatformAdapter],
    platform_sel: str,
    count: int | None,
    as_json: bool = False,
) -> int:
    printed: list[str] = []

    def _log(line: str) -> None:
        printed.append(line)
        print(line, file=sys.stderr if as_json else sys.stdout)

    result = init_pools(cfg, adapters, platform_sel, count, on_log=_log)
    if as_json:
        return _finish(result, True)
    if (
        not result.ok
        and result.message
        and result.message not in printed
        and result.message != "\n".join(printed)
    ):
        # init_pools streams progress through on_log; only surface failures
        # it did not emit (e.g. a lock timeout while saving pools) without
        # repeating lines that were already shown.
        print(result.message)
    return result.exit_code


def cmd_audit(
    cfg: MobpoolConfig,
    adapters: dict[str, PlatformAdapter],
    platform_sel: str,
    as_json: bool,
    free_pct_fn: Callable[[], int | None],
) -> int:
    report = collect_audit(cfg, adapters, platform_sel, free_pct_fn)
    if as_json:
        print(json.dumps(report, indent=2))
        return 0
    _print_audit_report(cfg, platform_sel, report)
    return 0


def _print_audit_report(
    cfg: MobpoolConfig,
    platform_sel: str,
    report: dict[str, object],
) -> None:
    rows = report["devices"]
    assert isinstance(rows, list)
    total_ram = sum(int(item["ram_bytes"]) for item in rows)
    counts = report["counts"]
    assert isinstance(counts, dict)
    print(
        f"Booted devices: {report['total_booted']}/{cfg.total_cap} "
        f"(iOS {counts['ios']}/{cfg.ios_cap}, Android {counts['android']}/{cfg.android_cap}), "
        f"total RAM {total_ram / 1e9:.2f} GB"
    )

    unavailable = report["unavailable"]
    assert isinstance(unavailable, dict)
    for plat, reason in unavailable.items():
        print(f"  [{plat}] unavailable: {reason}")

    pools = report["pools"]
    assert isinstance(pools, dict)
    for plat in platforms_for(platform_sel):
        if plat not in unavailable and not pools.get(plat):
            print(f"  [{plat}] no pool yet. Run: mobpool init --platform {plat}")

    orphans: list[dict[str, object]] = []
    for item in rows:
        ram_gb = int(item["ram_bytes"]) / 1e9
        target_note = (
            f" ({item['target_id']})"
            if item["target_id"] != item["device_id"]
            else ""
        )
        print(
            f"  [{item['platform']:<7}] {item['device_id']}{target_note}  "
            f"{str(item['name']):<18} {str(item['os_version']):<11} "
            f"{ram_gb:5.2f} GB  cpu {float(item['cpu_pct']):4.1f}%  "
            f"{item['slim_status']}  [{item['tag']}]"
        )
        if item["is_orphan"]:
            orphans.append(item)

    if orphans:
        print("Orphans (not in pool, not claimed). Verify no live agent uses them, then:")
        for item in orphans:
            print(f"  {item['shutdown_hint']}")

    stopped = report["stopped_leases"]
    assert isinstance(stopped, list)
    for item in stopped:
        print(
            f"  [{item['platform']}] {item['device_id']} is leased by {item['owner']} "
            f"but not running. Its owner can run: mobpool release {item['device_id']}"
        )

    free_pct = report["free_memory_pct"]
    free_label = f"{free_pct}%" if free_pct is not None else "unknown"
    print(f"Mac memory free: {free_label} (floor {cfg.min_free_pct}%)")


def cmd_preflight(
    cfg: MobpoolConfig,
    adapters: dict[str, PlatformAdapter],
    platform: str,
    free_pct_fn: Callable[[], int | None],
    as_json: bool = False,
) -> int:
    report = collect_audit(cfg, adapters, "all", free_pct_fn)
    ok, reasons = evaluate_preflight_report(cfg, platform, report)
    if as_json:
        blocked = ServiceResult(
            ok=ok,
            exit_code=0 if ok else 1,
            message="BLOCKED: " + "; ".join(reasons),
            data={"code": "no_capacity", "retryable": True, "reasons": reasons},
        )
        free = ServiceResult(True, 0, f"OK to boot one more {platform} device.")
        return _finish(free if ok else blocked, True)
    _print_audit_report(cfg, "all", report)
    if ok:
        print(f"OK to boot one more {platform} device.")
    else:
        print("BLOCKED: " + "; ".join(reasons))
    return 0 if ok else 1


def parse_duration(text: str) -> int:
    """Seconds from ``90``, ``90s``, ``5m`` or ``1h``."""
    match = re.fullmatch(r"(\d+)([smh]?)", text.strip())
    if not match:
        raise argparse.ArgumentTypeError(
            f"{text!r} is not a duration such as 90s, 5m or 1h"
        )
    return int(match.group(1)) * {"": 1, "s": 1, "m": 60, "h": 3600}[match.group(2)]


@contextmanager
def _sigterm_as_exit() -> Iterator[None]:
    """Let a killed acquire run its cleanup instead of leaving a device on."""
    if threading.current_thread() is not threading.main_thread():
        yield
        return

    def _exit(_signum: int, _frame: object) -> None:
        raise SystemExit(143)

    previous = signal.signal(signal.SIGTERM, _exit)
    try:
        yield
    finally:
        signal.signal(signal.SIGTERM, previous)


def cmd_acquire(
    cfg: MobpoolConfig,
    adapters: dict[str, PlatformAdapter],
    platform: str,
    ttl_sec: int | None,
    owner: str | None,
    free_pct_fn: Callable[[], int | None],
    wait_sec: float = 0.0,
    reuse_booted: bool = False,
    request_id: str = "",
    as_json: bool = False,
) -> int:
    def _log(line: str) -> None:
        if as_json or line.startswith(("SKIP ", "WAIT ")):
            print(line, file=sys.stderr)
        else:
            print(line)

    with _sigterm_as_exit():
        result = acquire_device(
            cfg,
            adapters,
            platform=platform,
            ttl_sec=ttl_sec,
            owner=owner,
            free_pct_fn=free_pct_fn,
            wait_sec=wait_sec,
            reuse_booted=reuse_booted,
            request_id=request_id,
            on_log=_log,
        )
    return _finish(result, as_json)


def cmd_renew(
    cfg: MobpoolConfig,
    adapters: dict[str, PlatformAdapter],
    device_or_runtime_id: str,
    ttl_sec: int | None,
    force: bool = False,
    as_json: bool = False,
) -> int:
    result = renew_device(cfg, adapters, device_or_runtime_id, ttl_sec, force)
    return _finish(result, as_json)


def cmd_release(
    cfg: MobpoolConfig,
    adapters: dict[str, PlatformAdapter],
    device_or_runtime_id: str,
    keep_apps: bool,
    force: bool,
    as_json: bool = False,
) -> int:
    result = release_device(cfg, adapters, device_or_runtime_id, keep_apps, force)
    return _finish(result, as_json)


def cmd_owners(
    cfg: MobpoolConfig,
    adapters: dict[str, PlatformAdapter],
    platform_sel: str,
    as_json: bool = False,
) -> int:
    prune_expired_claims(cfg)
    found: list[dict[str, object]] = []
    for plat in platforms_for(platform_sel):
        adapter = adapters[plat]
        ok, _ = adapter.is_available()
        if not ok:
            continue
        for dev in adapter.list_available():
            owner = resolve_device_owner(
                cfg, adapter, dev.device_id, check_app=(dev.state == "Booted")
            )
            if owner is not None:
                found.append(
                    {
                        "platform": plat,
                        "device_id": dev.device_id,
                        "source": owner.source,
                        "owner": owner.label,
                        "is_self": owner.is_self,
                        "state": owner.state,
                        "expires_in_sec": owner.expires_in_sec,
                    }
                )
                if not as_json:
                    print(f"{plat}\t{dev.device_id}\t{owner.display()}")
    if as_json:
        print(json.dumps({"ok": True, "code": "ok", "owners": found}, indent=2))
    elif not found:
        print("No claimed devices.")
    return 0


def cmd_stale(
    cfg: MobpoolConfig,
    adapters: dict[str, PlatformAdapter],
    platform_sel: str,
    as_json: bool,
) -> int:
    """Report booted pool devices that look safe to shut down later.

    Read-only: no device is booted, shut down or re-claimed here.
    """
    rows = collect_stale(cfg, adapters, platform_sel)
    if as_json:
        print(
            json.dumps(
                {
                    "generated_at": time.time(),
                    "stale_after_min": cfg.stale_after_min,
                    "read_only": True,
                    "counts": stale_summary(rows),
                    "rows": [row.to_dict() for row in rows],
                },
                indent=2,
            )
        )
        return 0
    for line in format_stale_report(rows, cfg.stale_after_min):
        print(line)
    return 0


def cmd_slim(
    cfg: MobpoolConfig,
    adapters: dict[str, PlatformAdapter],
    device_or_runtime_id: str,
    platform: str | None,
    force: bool = False,
    as_json: bool = False,
) -> int:
    result = slim_device(
        cfg, adapters, device_or_runtime_id, platform=platform, force=force
    )
    return _finish(result, as_json)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="mobpool",
        description="Unified iOS simulator & Android emulator pool, lease, and slimming manager.",
    )
    sub = parser.add_subparsers(dest="command")

    p_init = sub.add_parser("init", help="Select and prepare pool devices.")
    p_init.add_argument(
        "--platform", choices=("ios", "android", "all"), default="all"
    )
    p_init.add_argument("--count", type=int, default=None)

    p_audit = sub.add_parser("audit", help="Show booted devices, RAM/CPU, slim status, and owners.")
    p_audit.add_argument(
        "--platform", choices=("ios", "android", "all"), default="all"
    )
    p_audit.add_argument("--json", action="store_true", dest="as_json")

    p_pre = sub.add_parser("preflight", help="Audit and check caps + free memory before booting.")
    p_pre.add_argument("--platform", choices=("ios", "android"), default="ios")

    p_acq = sub.add_parser("acquire", help="Boot a free pool device (slim) and write a TTL lease.")
    p_acq.add_argument("--platform", choices=("ios", "android"), default="ios")
    p_acq.add_argument("--ttl", type=int, default=None, help="Lease TTL in seconds.")
    p_acq.add_argument("--owner", type=str, default=None, help="Owner label for this lease.")
    p_acq.add_argument(
        "--wait",
        type=parse_duration,
        default=0,
        metavar="TIME",
        help="Wait up to TIME (90s, 5m, 1h) for a free slot or device.",
    )
    p_acq.add_argument(
        "--reuse-booted",
        action="store_true",
        help="Also lease a running pool device mobpool has no record of, if it shows no sign of use.",
    )

    p_acq.add_argument(
        "--request-id",
        default="",
        metavar="ID",
        help="Repeating an acquire with the same ID returns the same device while its lease lasts.",
    )

    p_ren = sub.add_parser("renew", help="Extend an active TTL lease (heartbeat).")
    p_ren.add_argument("device_id")
    p_ren.add_argument("--ttl", type=int, default=None)
    p_ren.add_argument(
        "--force",
        action="store_true",
        help="Renew a lease owned by another session.",
    )

    p_rel = sub.add_parser("release", help="Clean apps, shut down device, and drop its lease.")
    p_rel.add_argument("device_id")
    p_rel.add_argument("--keep-apps", action="store_true")
    p_rel.add_argument("--force", action="store_true")

    p_own = sub.add_parser("owners", help="List claimed devices and their owners.")
    p_own.add_argument(
        "--platform", choices=("ios", "android", "all"), default="all"
    )

    p_stale = sub.add_parser(
        "stale",
        help="Report booted pool devices whose session died (read-only).",
    )
    p_stale.add_argument(
        "--platform", choices=("ios", "android", "all"), default="all"
    )
    p_stale.add_argument("--json", action="store_true", dest="as_json")

    p_slim = sub.add_parser("slim", help="Apply slimming profile to a device.")
    p_slim.add_argument("device_id")
    p_slim.add_argument("--platform", choices=("ios", "android"), default=None)
    p_slim.add_argument(
        "--force",
        action="store_true",
        help="Bypass ownership protection when slimming a booted device.",
    )

    for command in (p_init, p_pre, p_acq, p_ren, p_rel, p_own, p_slim):
        command.add_argument(
            "--json",
            action="store_true",
            dest="as_json",
            help="Print one JSON object; progress goes to stderr.",
        )

    return parser


def run_cli(
    argv: Sequence[str] | None = None,
    cfg: MobpoolConfig | None = None,
    adapters: dict[str, PlatformAdapter] | None = None,
    free_pct_fn: Callable[[], int | None] = mac_free_memory_pct,
) -> int:
    parser = build_parser()
    args = parser.parse_args(list(argv) if argv is not None else None)
    config = cfg or load_config()
    resolved_adapters = adapters or default_adapters(config)

    command = args.command or "audit"
    if command == "init":
        return cmd_init(config, resolved_adapters, args.platform, args.count, args.as_json)
    if command == "audit":
        as_json = getattr(args, "as_json", False)
        platform = getattr(args, "platform", "all")
        return cmd_audit(config, resolved_adapters, platform, as_json, free_pct_fn)
    if command == "preflight":
        return cmd_preflight(
            config, resolved_adapters, args.platform, free_pct_fn, args.as_json
        )
    if command == "acquire":
        return cmd_acquire(
            config,
            resolved_adapters,
            args.platform,
            args.ttl,
            args.owner,
            free_pct_fn,
            wait_sec=args.wait,
            reuse_booted=args.reuse_booted,
            request_id=args.request_id,
            as_json=args.as_json,
        )
    if command == "renew":
        return cmd_renew(
            config, resolved_adapters, args.device_id, args.ttl, args.force, args.as_json
        )
    if command == "release":
        return cmd_release(
            config,
            resolved_adapters,
            args.device_id,
            args.keep_apps,
            args.force,
            args.as_json,
        )
    if command == "owners":
        return cmd_owners(config, resolved_adapters, args.platform, args.as_json)
    if command == "stale":
        as_json = getattr(args, "as_json", False)
        platform = getattr(args, "platform", "all")
        return cmd_stale(config, resolved_adapters, platform, as_json)
    if command == "slim":
        return cmd_slim(
            config,
            resolved_adapters,
            args.device_id,
            args.platform,
            args.force,
            args.as_json,
        )
    parser.print_help()
    return 2


def main(argv: Sequence[str] | None = None) -> int:
    return run_cli(argv)


if __name__ == "__main__":
    raise SystemExit(main())
