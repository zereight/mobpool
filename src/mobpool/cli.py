"""Unified CLI for mobpool (iOS simulators + Android emulators)."""

from __future__ import annotations

import argparse
from contextlib import contextmanager
from dataclasses import replace
import json
import re
import signal
import sys
import threading
import time
from typing import Callable, Iterator, Sequence

from mobpool.claims import prune_expired_claims
from mobpool.config import LoadedConfig, MobpoolConfig, load_config, load_settings
from mobpool.doctor import ERROR, diagnose
from mobpool.drain import clear_drain, set_drain
from mobpool.memory import mac_free_memory_pct
from mobpool.platforms.base import PlatformAdapter
from mobpool.queue import PRIORITY_LIMIT
from mobpool.runner import RUN_FAILED, run_with_device
from mobpool.selection import FORMS, OS_RE, TAG_RE, Wanted
from mobpool.service import (
    ServiceResult,
    acquire_device,
    collect_audit,
    default_adapters,
    evaluate_preflight_report,
    init_pools,
    list_clones,
    list_pool,
    platforms_for,
    prune_clones,
    reclaim_stale,
    release_device,
    renew_device,
    resolve_device_owner,
    slim_device,
    tag_device,
)
from mobpool.stale import collect_stale, format_stale_report, stale_summary
from mobpool.stats import collect_stats, format_stats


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
    waiters = report["waiting"]
    assert isinstance(waiters, list)
    if waiters:
        names = ", ".join(f"{w['owner'] or 'session'} ({w['platform']})" for w in waiters)
        print(f"Waiting: {names}")
    if report["draining"]:
        print(f"Draining: no new leases ({report['draining']}). Run: mobpool resume")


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


def parse_priority(text: str) -> int:
    value = int(text)
    if abs(value) > PRIORITY_LIMIT:
        raise argparse.ArgumentTypeError(
            f"priority must be from -{PRIORITY_LIMIT} to {PRIORITY_LIMIT}"
        )
    return value


def parse_duration(text: str) -> int:
    """Seconds from ``90``, ``90s``, ``5m``, ``1h`` or ``7d``."""
    match = re.fullmatch(r"(\d+)([smhd]?)", text.strip())
    if not match:
        raise argparse.ArgumentTypeError(
            f"{text!r} is not a duration such as 90s, 5m, 1h or 7d"
        )
    unit = {"": 1, "s": 1, "m": 60, "h": 3600, "d": 86400}[match.group(2)]
    return int(match.group(1)) * unit


def parse_os(text: str) -> str:
    if not OS_RE.fullmatch(text):
        raise argparse.ArgumentTypeError(f"{text!r} is not a version such as 27 or 27.2")
    return text


def parse_tag(text: str) -> str:
    if not TAG_RE.fullmatch(text):
        raise argparse.ArgumentTypeError(
            f"{text!r} is not a tag: lower-case letters, digits, '.', '_' or '-'"
        )
    return text


def parse_names(text: str) -> tuple[str, ...]:
    names = tuple(part.strip() for part in text.split(",") if part.strip())
    if not names:
        raise argparse.ArgumentTypeError("expected names such as push,photos")
    return names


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


def _lease_from_args(
    cfg: MobpoolConfig,
    adapters: dict[str, PlatformAdapter],
    args: argparse.Namespace,
    free_pct_fn: Callable[[], int | None],
    on_log: Callable[[str], None],
    request_id: str = "",
) -> ServiceResult:
    """The lease that the options shared by `acquire` and `run` ask for."""
    with _sigterm_as_exit():
        return acquire_device(
            cfg,
            adapters,
            platform=args.platform,
            ttl_sec=args.ttl,
            owner=args.owner,
            free_pct_fn=free_pct_fn,
            wait_sec=args.wait,
            reuse_booted=args.reuse_booted,
            request_id=request_id,
            priority=args.priority,
            clone_of=args.clone_of,
            wanted=Wanted(args.os or "", args.form or "", tuple(args.tag)),
            keep=args.keep,
            on_log=on_log,
        )


def cmd_acquire(
    cfg: MobpoolConfig,
    adapters: dict[str, PlatformAdapter],
    args: argparse.Namespace,
    free_pct_fn: Callable[[], int | None],
) -> int:
    as_json = args.as_json

    def _log(line: str) -> None:
        if as_json or line.startswith(("SKIP ", "WAIT ")):
            print(line, file=sys.stderr)
        else:
            print(line)

    result = _lease_from_args(cfg, adapters, args, free_pct_fn, _log, args.request_id)
    return _finish(result, as_json)


def cmd_run(
    cfg: MobpoolConfig,
    adapters: dict[str, PlatformAdapter],
    args: argparse.Namespace,
    command: list[str],
    free_pct_fn: Callable[[], int | None],
) -> int:
    """Lease a device, run a command on it, release the device."""

    def _log(line: str) -> None:
        print(line, file=sys.stderr)

    lease = _lease_from_args(cfg, adapters, args, free_pct_fn, _log)
    _log(lease.message)
    if not lease.ok:
        return RUN_FAILED
    return run_with_device(
        cfg,
        adapters,
        lease,
        command,
        keep_apps=args.keep_apps,
        allow_sleep=args.allow_sleep,
    )


def cmd_clones(
    cfg: MobpoolConfig,
    adapters: dict[str, PlatformAdapter],
    prune: bool,
    include_kept: bool,
    as_json: bool,
) -> int:
    try:
        removed = prune_clones(cfg, adapters, include_kept=include_kept) if prune else []
        rows = list_clones(cfg, adapters)
    except RuntimeError as exc:
        return _finish(
            ServiceResult(False, 1, f"ERROR: {exc}", {"code": "tool_failed"}), as_json
        )
    if as_json:
        print(json.dumps({"ok": True, "code": "ok", "clones": rows, "pruned": removed}, indent=2))
        return 0
    for item in removed:
        result = "DELETED" if item["deleted"] else f"LEFT ({item['reason']})"
        print(f"{result} {item['name']} {item['device_id']}")
    for row in rows:
        holder = row["owner"]["display"] if row["owner"] else "no lease"
        kept = ", kept" if row["kept"] else ""
        print(
            f"[{row['platform']}] {row['device_id'] or '-'} {row['name']} "
            f"{row['state']}, copy of {row['source_id']}, {holder}{kept}"
        )
    if not rows and not removed:
        print("No clones.")
    return 0


def cmd_tag(
    cfg: MobpoolConfig, adapters: dict[str, PlatformAdapter], args: argparse.Namespace
) -> int:
    """Change a device's tags, or list what `acquire` can choose from."""
    if args.device_id:
        return _finish(
            tag_device(cfg, adapters, args.device_id, args.tags, args.remove), args.as_json
        )
    rows = list_pool(cfg, adapters)
    if args.as_json:
        print(json.dumps({"ok": True, "code": "ok", "devices": rows}, indent=2))
        return 0
    for row in rows:
        about = (
            f"os {row['os'] or '?'}, {row['form'] or 'unknown form'}"
            if row["installed"]
            else "not installed"
        )
        tags = f"  [{', '.join(row['tags'])}]" if row["tags"] else ""
        name = f" ({row['name']})" if row["name"] not in ("", row["device_id"]) else ""
        print(f"[{row['platform']}] {row['device_id']}{name}  {about}{tags}")
    if not rows:
        print("No pool devices. Run: mobpool init")
    return 0


def cmd_stats(
    cfg: MobpoolConfig, platform_sel: str, since_sec: int, as_json: bool
) -> int:
    report = collect_stats(cfg, platforms_for(platform_sel), since_sec)
    if as_json:
        print(
            json.dumps(
                {"ok": True, "code": "ok", "since_sec": since_sec, "platforms": report},
                indent=2,
            )
        )
        return 0
    for line in format_stats(report):
        print(line)
    return 0


def cmd_config(loaded: LoadedConfig, action: str, as_json: bool) -> int:
    problems = [*loaded.problems]
    problems += [f"unknown key {key!r} in {loaded.config_file}" for key in loaded.unknown_keys]
    if action == "check":
        text = "\n".join(problems) or f"Settings are fine ({loaded.config_file})."
        return _finish(
            ServiceResult(
                not problems,
                1 if problems else 0,
                text,
                {
                    "code": "invalid_config" if problems else "ok",
                    "problems": problems,
                    "config_file": str(loaded.config_file),
                },
            ),
            as_json,
        )
    rows: list[dict[str, object]] = []
    for item in loaded.settings:
        value = item.value
        if item.key == "notify_webhook" and value:
            value = "(set)"  # The address may hold a secret.
        elif isinstance(value, tuple):
            value = list(value)
        elif value is not None and not isinstance(value, (bool, int, float)):
            value = str(value)
        rows.append({"env": item.env, "key": item.key, "value": value, "source": item.source})
    if as_json:
        print(json.dumps({"ok": True, "code": "ok", "settings": rows}, indent=2))
        return 0
    for row in rows:
        value = row["value"]
        shown = " ".join(value) if isinstance(value, list) else value
        print(
            f"{row['key'] or '-':<25} {'-' if shown in ('', None) else shown}  "
            f"({row['source']}, {row['env']})"
        )
    return 0


def cmd_doctor(
    loaded: LoadedConfig,
    adapters: dict[str, PlatformAdapter],
    platform_sel: str,
    as_json: bool,
) -> int:
    found = diagnose(loaded, adapters, platforms_for(platform_sel))
    failed = any(item.level == ERROR for item in found)
    lines = [
        f"{item.level.upper():<7} [{item.area}] {item.text}"
        + (f"\n        fix: {item.fix}" if item.fix else "")
        for item in found
    ]
    return _finish(
        ServiceResult(
            not failed,
            1 if failed else 0,
            "\n".join(lines) or "Everything fits together.",
            {
                "code": "problems_found" if failed else "ok",
                "findings": [item.to_dict() for item in found],
            },
        ),
        as_json,
    )


def cmd_drain(cfg: MobpoolConfig, reason: str, as_json: bool) -> int:
    set_drain(cfg, reason)
    return _finish(
        ServiceResult(
            True, 0, "DRAINING: no new leases; running ones are not touched.", {"reason": reason}
        ),
        as_json,
    )


def cmd_resume(cfg: MobpoolConfig, as_json: bool) -> int:
    was_draining = clear_drain(cfg)
    text = "RESUMED: new leases are allowed." if was_draining else "Not draining."
    return _finish(ServiceResult(True, 0, text, {"was_draining": was_draining}), as_json)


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
    apply: bool = False,
    clean: bool = False,
) -> int:
    """Report booted pool devices whose session died.

    Read-only unless ``apply`` is set, which shuts the candidates down.
    """
    rows = collect_stale(cfg, adapters, platform_sel)
    applied = reclaim_stale(cfg, adapters, rows, clean=clean) if apply else []
    status = 0 if all(item["ok"] for item in applied) else 1
    if as_json:
        print(
            json.dumps(
                {
                    "generated_at": time.time(),
                    "stale_after_min": cfg.stale_after_min,
                    "read_only": not apply,
                    "applied": applied,
                    "counts": stale_summary(rows),
                    "rows": [row.to_dict() for row in rows],
                },
                indent=2,
            )
        )
        return status
    for line in format_stale_report(rows, cfg.stale_after_min, read_only=not apply):
        print(line)
    for item in applied:
        result = "SHUT DOWN" if item["ok"] else f"LEFT ALONE ({item['reason']})"
        print(f"  {result} [{item['platform']}] {item['device_id']}")
    if apply and not applied:
        print("Nothing to shut down.")
    return status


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


def _add_lease_options(parser: argparse.ArgumentParser) -> None:
    """What `acquire` and `run` have in common."""
    parser.add_argument("--platform", choices=("ios", "android"), default="ios")
    parser.add_argument("--ttl", type=int, default=None, help="Lease TTL in seconds.")
    parser.add_argument("--owner", type=str, default=None, help="Owner label for this lease.")
    parser.add_argument(
        "--wait",
        type=parse_duration,
        default=0,
        metavar="TIME",
        help="Wait up to TIME (90s, 5m, 1h) for a free slot or device.",
    )
    parser.add_argument(
        "--reuse-booted",
        action="store_true",
        help="Also lease a running pool device mobpool has no record of, if it shows no sign of use.",
    )

    parser.add_argument(
        "--priority",
        type=parse_priority,
        default=0,
        metavar="N",
        help="Place among waiting requests, -1000 to 1000; waiting raises it over time.",
    )
    parser.add_argument(
        "--clone-of",
        metavar="DEVICE",
        help="Lease a throwaway copy of this shut down device; release deletes the copy.",
    )
    parser.add_argument(
        "--os",
        type=parse_os,
        metavar="VERSION",
        help="Only a device with this iOS version or Android API level (27 also accepts 27.2).",
    )
    parser.add_argument("--form", choices=FORMS, help="Only a device of this form factor.")
    parser.add_argument(
        "--tag",
        type=parse_tag,
        action="append",
        default=[],
        help="Only a device with this tag (see `mobpool tag`); repeat to ask for several.",
    )
    parser.add_argument(
        "--keep",
        type=parse_names,
        default=(),
        metavar="NAMES",
        help="iOS: services this lease needs although slimming turns them off, such as push,photos.",
    )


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
    _add_lease_options(p_acq)
    p_acq.add_argument(
        "--request-id",
        default="",
        metavar="ID",
        help="Repeating an acquire with the same ID returns the same device while its lease lasts.",
    )

    p_run = sub.add_parser(
        "run",
        help="Lease a device, run a command on it, then release it.",
        usage="mobpool run [options] -- command [args...]",
    )
    _add_lease_options(p_run)
    p_run.add_argument("--keep-apps", action="store_true")
    p_run.add_argument(
        "--allow-sleep",
        action="store_true",
        help="Do not keep the Mac awake while the command runs.",
    )

    p_clones = sub.add_parser("clones", help="List or clean up copies made by --clone-of.")
    p_clones.add_argument(
        "--prune", action="store_true", help="Delete copies that no lease uses any more."
    )
    p_clones.add_argument(
        "--include-kept",
        action="store_true",
        help="With --prune: also delete copies released with --keep-apps.",
    )

    p_tag = sub.add_parser("tag", help="Tag a device, or list the pool with OS, form and tags.")
    p_tag.add_argument("device_id", nargs="?")
    p_tag.add_argument("tags", nargs="*", type=parse_tag, help="Tags to add.")
    p_tag.add_argument("--remove", type=parse_tag, action="append", default=[], metavar="TAG")

    p_stats = sub.add_parser("stats", help="Wait and boot times, failures and refusals.")
    p_stats.add_argument("--platform", choices=("ios", "android", "all"), default="all")
    p_stats.add_argument(
        "--since", type=parse_duration, default=7 * 86400, metavar="TIME", help="Default 7d."
    )

    p_doctor = sub.add_parser(
        "doctor", help="Find what does not fit together, with the fix. Changes nothing."
    )
    p_doctor.add_argument("--platform", choices=("ios", "android", "all"), default="all")

    p_config = sub.add_parser("config", help="Show settings and their source, or check them.")
    p_config.add_argument("action", choices=("list", "check"))

    p_drain = sub.add_parser("drain", help="Stop handing out devices; running leases go on.")
    p_drain.add_argument("--reason", default="maintenance")
    p_resume = sub.add_parser("resume", help="Hand out devices again after a drain.")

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
        help="Report booted pool devices whose session died.",
    )
    p_stale.add_argument(
        "--platform", choices=("ios", "android", "all"), default="all"
    )
    p_stale.add_argument("--json", action="store_true", dest="as_json")
    p_stale.add_argument(
        "--apply",
        action="store_true",
        help="Shut the candidates down. Apps and data stay unless --clean is given.",
    )
    p_stale.add_argument(
        "--clean",
        action="store_true",
        help="With --apply: also remove user apps and reset the iOS keychain.",
    )

    p_slim = sub.add_parser("slim", help="Apply slimming profile to a device.")
    p_slim.add_argument("device_id")
    p_slim.add_argument("--platform", choices=("ios", "android"), default=None)
    p_slim.add_argument(
        "--force",
        action="store_true",
        help="Bypass ownership protection when slimming a booted device.",
    )

    for command in (
        p_init, p_pre, p_acq, p_ren, p_rel, p_own, p_slim, p_clones, p_drain, p_resume,
        p_tag, p_stats, p_doctor, p_config,
    ):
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
    words = list(sys.argv[1:] if argv is None else argv)
    run_command: list[str] = []
    if words[:1] == ["run"] and "--" in words:
        split = words.index("--")
        words, run_command = words[:split], words[split + 1 :]
    args = parser.parse_args(words)
    if args.command == "run" and not run_command:
        parser.error("run needs a command: mobpool run [options] -- command [args...]")
    if args.command == "stale" and args.clean and not args.apply:
        parser.error("--clean needs --apply")
    if args.command in ("acquire", "run") and args.clone_of and (
        args.os or args.form or args.tag
    ):
        parser.error("--clone-of already names the device; drop --os, --form and --tag")
    if args.command == "tag" and args.device_id and not (args.tags or args.remove):
        parser.error("say which tags to add, or use --remove TAG")
    if args.command in ("config", "doctor"):
        # These report the settings' problems themselves.
        loaded = load_settings()
        if cfg is not None:
            loaded = replace(loaded, config=cfg)
        if args.command == "config":
            return cmd_config(loaded, args.action, args.as_json)
        return cmd_doctor(
            loaded, adapters or default_adapters(loaded.config), args.platform, args.as_json
        )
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
        return cmd_acquire(config, resolved_adapters, args, free_pct_fn)
    if command == "run":
        return cmd_run(config, resolved_adapters, args, run_command, free_pct_fn)
    if command == "clones":
        return cmd_clones(
            config, resolved_adapters, args.prune, args.include_kept, args.as_json
        )
    if command == "tag":
        return cmd_tag(config, resolved_adapters, args)
    if command == "stats":
        return cmd_stats(config, args.platform, args.since, args.as_json)
    if command == "drain":
        return cmd_drain(config, args.reason, args.as_json)
    if command == "resume":
        return cmd_resume(config, args.as_json)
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
        return cmd_stale(
            config, resolved_adapters, platform, as_json, args.apply, args.clean
        )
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
    try:
        return run_cli(argv)
    except RuntimeError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
