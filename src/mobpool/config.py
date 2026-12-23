"""Configuration and environment defaults for mobpool."""

from __future__ import annotations

from dataclasses import dataclass
import json
import os
from pathlib import Path
import sys
from typing import Any


def _warn(message: str) -> None:
    print(f"mobpool: warning: {message}", file=sys.stderr)


def _load_local_file(path: Path) -> dict[str, Any]:
    if not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        _warn(f"ignoring invalid config file {path}: {exc}")
        return {}
    if not isinstance(data, dict):
        _warn(f"ignoring config file {path}: expected a JSON object.")
        return {}
    return data


def _resolve_int(name: str, file_cfg: dict[str, Any], key: str, default: int) -> int:
    raw = os.environ.get(name, "").strip()
    if raw:
        try:
            return int(raw)
        except ValueError:
            _warn(
                f"ignoring invalid {name}={raw!r}: not an integer; "
                f"using default {default}."
            )
            return default
    val = file_cfg.get(key)
    if isinstance(val, int) and not isinstance(val, bool):
        return val
    if isinstance(val, str) and val.strip():
        try:
            return int(val.strip())
        except ValueError:
            _warn(
                f"ignoring invalid {key}={val!r} in config file: "
                f"not an integer; using default {default}."
            )
            return default
    if val is not None and not (isinstance(val, str) and not val.strip()):
        _warn(
            f"ignoring invalid {key}={val!r} in config file: "
            f"expected an integer; using default {default}."
        )
    return default


# Agent runtimes that tell their shell commands which session they are in.
_SESSION_VARS: tuple[tuple[str, str], ...] = (
    ("CLAUDE_CODE_SESSION_ID", "claude"),
    ("CODEX_THREAD_ID", "codex"),
    ("PI_SESSION_ID", "pi"),
)
AUTO_SESSION_PREFIX = "auto:"


def detect_session() -> str:
    """The caller's session: MOBPOOL_SESSION, else its agent runtime's id."""
    explicit = os.environ.get("MOBPOOL_SESSION", "").strip()
    if explicit:
        return explicit
    for name, runtime in _SESSION_VARS:
        value = os.environ.get(name, "").strip()
        if value:
            return f"{AUTO_SESSION_PREFIX}{runtime}:{value}"
    return ""


def _clamp(key: str, value: int, low: int, high: int) -> int:
    bounded = max(low, min(high, value))
    if bounded != value:
        _warn(f"{key}={value} is outside {low}-{high}; using {bounded}.")
    return bounded


def _resolve_str(name: str, file_cfg: dict[str, Any], key: str, default: str) -> str:
    raw = os.environ.get(name, "").strip()
    if raw:
        return raw
    val = file_cfg.get(key)
    if isinstance(val, str) and val.strip():
        return val.strip()
    return default


def _resolve_choice(
    name: str, file_cfg: dict[str, Any], key: str, choices: tuple[str, ...]
) -> str:
    """One of ``choices``; the first is the default."""
    value = _resolve_str(name, file_cfg, key, choices[0]).lower()
    if value in choices:
        return value
    _warn(f"ignoring invalid {key}={value!r}: expected one of {', '.join(choices)}.")
    return choices[0]


def _resolve_float(name: str, file_cfg: dict[str, Any], key: str, default: float) -> float:
    raw = os.environ.get(name, "").strip() or file_cfg.get(key)
    if raw is None or raw == "":
        return default
    try:
        value = float(raw)
    except (TypeError, ValueError):
        value = -1.0
    if not 0 < value < 1024:
        _warn(f"ignoring invalid {key}={raw!r}: expected a size in GB; using {default}.")
        return default
    return value


@dataclass(frozen=True)
class MobpoolConfig:
    config_dir: Path
    claims_dir: Path
    lock_dir: Path
    pool_file: Path
    ios_cap: int
    android_cap: int
    total_cap: int
    min_free_pct: int
    default_ttl_sec: int
    simslim_except: str
    android_flags: tuple[str, ...]
    app_id: str
    workspace: Path
    owner_label: str
    rb_claims_dir: Path | None
    legacy_sg_claims_dir: Path
    legacy_ad_claims_dir: Path
    legacy_sg_pool_file: Path
    events_file: Path | None = None
    stale_after_min: int = 60
    starts_at_once: int = 1
    ios_boot_timeout_sec: int = 120
    android_boot_timeout_sec: int = 120
    max_ttl_sec: int = 43200
    pressure_block: str = "warning"
    min_free_disk_gb: int = 4
    # The budget is off while nothing is reserved; the device sizes are
    # estimates of a running device, not measurements.
    reserve_memory_gb: int = 0
    ios_device_gb: float = 3.0
    android_device_gb: float = 4.0
    owner_cap: int = 0
    # Which agent session is calling; see current_session().
    session: str = ""


def load_config() -> MobpoolConfig:
    config_dir = Path(
        os.environ.get("MOBPOOL_CONFIG_DIR", "~/.config/mobpool")
    ).expanduser()
    config_file = Path(
        os.environ.get("MOBPOOL_CONFIG_FILE", str(config_dir / "config.json"))
    ).expanduser()
    file_cfg = _load_local_file(config_file)
    claims_dir = Path(
        os.environ.get("MOBPOOL_CLAIMS_DIR", str(config_dir / "claims"))
    ).expanduser()
    lock_dir = Path(
        os.environ.get("MOBPOOL_LOCK_DIR", str(config_dir / "acquire.lock"))
    ).expanduser()
    pool_file = Path(
        os.environ.get("MOBPOOL_POOL_FILE", str(config_dir / "pools.json"))
    ).expanduser()
    events_file = Path(
        os.environ.get("MOBPOOL_EVENTS_FILE", str(config_dir / "events.jsonl"))
    ).expanduser()

    default_flags = "-no-audio -no-boot-anim -gpu host -no-snapshot-save"
    raw_env_flags = os.environ.get("MOBPOOL_ANDROID_FLAGS")
    if raw_env_flags is not None:
        android_flags = tuple(raw_env_flags.strip().split()) if raw_env_flags.strip() else ()
    elif isinstance(file_cfg.get("android_flags"), list):
        android_flags = tuple(str(x).strip() for x in file_cfg["android_flags"] if str(x).strip())
    elif isinstance(file_cfg.get("android_flags"), str):
        raw_file_flags = file_cfg["android_flags"].strip()
        android_flags = tuple(raw_file_flags.split()) if raw_file_flags else ()
    else:
        android_flags = tuple(default_flags.split())

    workspace = Path(os.environ.get("MOBPOOL_WORKSPACE") or os.getcwd()).resolve()
    owner_label = _resolve_str("MOBPOOL_OWNER", file_cfg, "owner_label", "")

    raw_rb = (
        os.environ.get("MOBPOOL_WORKTREE_CLAIMS_DIR")
        or os.environ.get("RB_CLAIMS")
        or (file_cfg.get("worktree_claims_dir") if isinstance(file_cfg.get("worktree_claims_dir"), str) else "")
        or ""
    ).strip()
    return MobpoolConfig(
        config_dir=config_dir,
        claims_dir=claims_dir,
        lock_dir=lock_dir,
        pool_file=pool_file,
        ios_cap=_resolve_int("MOBPOOL_IOS_CAP", file_cfg, "ios_cap", 2),
        android_cap=_resolve_int("MOBPOOL_ANDROID_CAP", file_cfg, "android_cap", 1),
        total_cap=_resolve_int("MOBPOOL_TOTAL_CAP", file_cfg, "total_cap", 2),
        min_free_pct=_resolve_int("MOBPOOL_MIN_FREE_PCT", file_cfg, "min_free_pct", 25),
        default_ttl_sec=_resolve_int("MOBPOOL_CLAIM_TTL", file_cfg, "default_ttl_sec", 3600),
        simslim_except=_resolve_str("SIMSLIM_EXCEPT", file_cfg, "simslim_except", "store,web"),
        android_flags=android_flags,
        app_id=_resolve_str("MOBPOOL_APP_ID", file_cfg, "app_id", ""),
        workspace=workspace,
        owner_label=owner_label,
        rb_claims_dir=Path(raw_rb).expanduser() if raw_rb else None,
        legacy_sg_claims_dir=Path(
            os.environ.get("SG_CLAIMS", "~/.config/sim-guard/claims")
        ).expanduser(),
        legacy_ad_claims_dir=Path(
            os.environ.get("AD_CLAIMS", "~/.agent-device/device-claims")
        ).expanduser(),
        legacy_sg_pool_file=Path(
            os.environ.get("SIM_GUARD_CONFIG", "~/.config/sim-guard/pool")
        ).expanduser(),
        events_file=events_file,
        stale_after_min=_resolve_int(
            "MOBPOOL_STALE_AFTER_MIN", file_cfg, "stale_after_min", 60
        ),
        max_ttl_sec=_clamp(
            "max_ttl_sec",
            _resolve_int("MOBPOOL_MAX_TTL", file_cfg, "max_ttl_sec", 43200),
            60,
            7 * 86400,
        ),
        session=detect_session(),
        pressure_block=_resolve_choice(
            "MOBPOOL_PRESSURE_BLOCK",
            file_cfg,
            "pressure_block",
            ("warning", "critical", "off"),
        ),
        min_free_disk_gb=_resolve_int(
            "MOBPOOL_MIN_FREE_DISK_GB", file_cfg, "min_free_disk_gb", 4
        ),
        reserve_memory_gb=_resolve_int(
            "MOBPOOL_RESERVE_MEMORY_GB", file_cfg, "reserve_memory_gb", 0
        ),
        ios_device_gb=_resolve_float(
            "MOBPOOL_IOS_DEVICE_GB", file_cfg, "ios_device_gb", 3.0
        ),
        android_device_gb=_resolve_float(
            "MOBPOOL_ANDROID_DEVICE_GB", file_cfg, "android_device_gb", 4.0
        ),
        owner_cap=_resolve_int("MOBPOOL_OWNER_CAP", file_cfg, "owner_cap", 0),
        starts_at_once=_clamp(
            "starts_at_once",
            _resolve_int("MOBPOOL_STARTS_AT_ONCE", file_cfg, "starts_at_once", 1),
            1,
            4,
        ),
        ios_boot_timeout_sec=_clamp(
            "ios_boot_timeout_sec",
            _resolve_int(
                "MOBPOOL_IOS_BOOT_TIMEOUT", file_cfg, "ios_boot_timeout_sec", 120
            ),
            30,
            900,
        ),
        android_boot_timeout_sec=_clamp(
            "android_boot_timeout_sec",
            _resolve_int(
                "MOBPOOL_ANDROID_BOOT_TIMEOUT",
                file_cfg,
                "android_boot_timeout_sec",
                120,
            ),
            30,
            900,
        ),
    )
