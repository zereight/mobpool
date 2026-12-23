"""Configuration and environment defaults for mobpool."""

from __future__ import annotations

from dataclasses import dataclass
import json
import os
from pathlib import Path
import sys
from typing import Any


@dataclass(frozen=True)
class Setting:
    """One resolved setting and where its value came from."""

    key: str
    env: str
    value: Any
    source: str  # "env", "file" or "default"


class _Loader:
    """Reads settings from the environment, then the file, then defaults.

    It remembers where each value came from and what was wrong on the way.
    """

    def __init__(self, path: Path) -> None:
        self.problems: list[str] = []
        self.settings: list[Setting] = []
        self.file = self._read(path)

    def _read(self, path: Path) -> dict[str, Any]:
        if not path.is_file():
            return {}
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            self.problems.append(f"ignoring invalid config file {path}: {exc}")
            return {}
        if not isinstance(data, dict):
            self.problems.append(f"ignoring config file {path}: expected a JSON object.")
            return {}
        return data

    def unknown_keys(self) -> list[str]:
        return sorted(set(self.file) - {item.key for item in self.settings})

    def note(self, key: str, env: str, value: Any, source: str) -> Any:
        self.settings.append(Setting(key, env, value, source))
        return value

    def _raw(self, env: str, key: str) -> tuple[Any, str]:
        """The value as written, blank meaning unset, and its source."""
        raw = os.environ.get(env, "").strip()
        if raw:
            return raw, "env"
        value = self.file.get(key)
        if isinstance(value, str):
            value = value.strip()
        return (None, "default") if value in (None, "") else (value, "file")

    def _invalid(self, env: str, key: str, raw: Any, source: str, why: str) -> None:
        where = f"{env}={raw!r}" if source == "env" else f"{key}={raw!r} in config file"
        self.problems.append(f"ignoring invalid {where}: {why}")

    def integer(
        self,
        env: str,
        key: str,
        default: int,
        low: int | None = None,
        high: int | None = None,
    ) -> int:
        raw, source = self._raw(env, key)
        value = default
        if raw is not None:
            try:
                if isinstance(raw, (bool, float)):
                    raise ValueError
                value = int(raw)
            except (TypeError, ValueError):
                self._invalid(
                    env, key, raw, source, f"not an integer; using default {default}."
                )
                source = "default"
        if low is not None and high is not None and not low <= value <= high:
            bounded = max(low, min(high, value))
            self.problems.append(
                f"{key}={value} is outside {low}-{high}; using {bounded}."
            )
            value = bounded
        return self.note(key, env, value, source)

    def gigabytes(self, env: str, key: str, default: float) -> float:
        raw, source = self._raw(env, key)
        value = default
        if raw is not None:
            try:
                value = float(raw)
            except (TypeError, ValueError):
                value = -1.0
            if not 0 < value < 1024:
                self._invalid(
                    env, key, raw, source, f"expected a size in GB; using {default}."
                )
                value, source = default, "default"
        return self.note(key, env, value, source)

    def text(self, env: str, key: str, default: str) -> str:
        raw, source = self._raw(env, key)
        if raw is not None and not isinstance(raw, str):
            self._invalid(env, key, raw, source, "expected text.")
            raw, source = None, "default"
        return self.note(key, env, default if raw is None else raw, source)

    def choice(self, env: str, key: str, choices: tuple[str, ...]) -> str:
        """One of ``choices``; the first is the default."""
        raw, source = self._raw(env, key)
        value = choices[0] if raw is None else str(raw).lower()
        if value not in choices:
            self._invalid(
                env, key, raw, source, f"expected one of {', '.join(choices)}."
            )
            value, source = choices[0], "default"
        return self.note(key, env, value, source)

    def url(self, env: str, key: str) -> str:
        raw, source = self._raw(env, key)
        value = "" if raw is None else str(raw)
        if value and not value.startswith(("https://", "http://")):
            # The value itself may hold a secret, so it is not repeated.
            self.problems.append(f"ignoring invalid {key}: expected an http(s) URL.")
            value, source = "", "default"
        return self.note(key, env, value, source)

    def path(self, env: str, default: Path | str) -> Path:
        """A location that only the environment can change."""
        raw = os.environ.get(env)
        value = Path(default if raw is None else raw).expanduser()
        return self.note("", env, value, "default" if raw is None else "env")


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
    # "on" keeps slimmed services off; "auto" starts them when an app asks.
    ios_slim_mode: str = "on"
    notify: str = "off"
    notify_webhook: str = ""
    notify_wait_min: int = 5
    # Which agent session is calling; see current_session().
    session: str = ""


@dataclass(frozen=True)
class LoadedConfig:
    config: MobpoolConfig
    config_file: Path
    settings: tuple[Setting, ...]
    # Values that were ignored or changed, as shown by every command.
    problems: tuple[str, ...]
    # Keys of the config file that mean nothing to mobpool.
    unknown_keys: tuple[str, ...]


def load_config() -> MobpoolConfig:
    loaded = load_settings()
    for problem in loaded.problems:
        print(f"mobpool: warning: {problem}", file=sys.stderr)
    return loaded.config


def _android_flags(load: _Loader) -> tuple[str, ...]:
    """Unlike elsewhere an empty value counts: it means "no flags"."""
    env, key = "MOBPOOL_ANDROID_FLAGS", "android_flags"
    raw, source = os.environ.get(env), "env"
    if raw is None:
        raw, source = load.file.get(key), "file"
    if isinstance(raw, list):
        flags = tuple(str(x).strip() for x in raw if str(x).strip())
    elif isinstance(raw, str):
        flags = tuple(raw.split())
    else:
        flags = ("-no-audio", "-no-boot-anim", "-gpu", "host", "-no-snapshot-save")
        source = "default"
    return load.note(key, env, flags, source)


def _worktree_claims(load: _Loader) -> Path | None:
    env = "MOBPOOL_WORKTREE_CLAIMS_DIR"
    if not os.environ.get(env) and os.environ.get("RB_CLAIMS"):
        env = "RB_CLAIMS"
    raw = load.text(env, "worktree_claims_dir", "")
    return Path(raw).expanduser() if raw else None


def load_settings() -> LoadedConfig:
    config_dir = Path(
        os.environ.get("MOBPOOL_CONFIG_DIR", "~/.config/mobpool")
    ).expanduser()
    config_file = Path(
        os.environ.get("MOBPOOL_CONFIG_FILE", str(config_dir / "config.json"))
    ).expanduser()
    load = _Loader(config_file)
    load.path("MOBPOOL_CONFIG_DIR", config_dir)
    load.path("MOBPOOL_CONFIG_FILE", config_file)
    config = MobpoolConfig(
        config_dir=config_dir,
        claims_dir=load.path("MOBPOOL_CLAIMS_DIR", config_dir / "claims"),
        lock_dir=load.path("MOBPOOL_LOCK_DIR", config_dir / "acquire.lock"),
        pool_file=load.path("MOBPOOL_POOL_FILE", config_dir / "pools.json"),
        events_file=load.path("MOBPOOL_EVENTS_FILE", config_dir / "events.jsonl"),
        legacy_sg_claims_dir=load.path("SG_CLAIMS", "~/.config/sim-guard/claims"),
        legacy_ad_claims_dir=load.path("AD_CLAIMS", "~/.agent-device/device-claims"),
        legacy_sg_pool_file=load.path("SIM_GUARD_CONFIG", "~/.config/sim-guard/pool"),
        workspace=Path(os.environ.get("MOBPOOL_WORKSPACE") or os.getcwd()).resolve(),
        session=detect_session(),
        ios_cap=load.integer("MOBPOOL_IOS_CAP", "ios_cap", 2),
        android_cap=load.integer("MOBPOOL_ANDROID_CAP", "android_cap", 1),
        total_cap=load.integer("MOBPOOL_TOTAL_CAP", "total_cap", 2),
        owner_cap=load.integer("MOBPOOL_OWNER_CAP", "owner_cap", 0),
        min_free_pct=load.integer("MOBPOOL_MIN_FREE_PCT", "min_free_pct", 25),
        pressure_block=load.choice(
            "MOBPOOL_PRESSURE_BLOCK", "pressure_block", ("warning", "critical", "off")
        ),
        min_free_disk_gb=load.integer("MOBPOOL_MIN_FREE_DISK_GB", "min_free_disk_gb", 4),
        reserve_memory_gb=load.integer(
            "MOBPOOL_RESERVE_MEMORY_GB", "reserve_memory_gb", 0
        ),
        ios_device_gb=load.gigabytes("MOBPOOL_IOS_DEVICE_GB", "ios_device_gb", 3.0),
        android_device_gb=load.gigabytes(
            "MOBPOOL_ANDROID_DEVICE_GB", "android_device_gb", 4.0
        ),
        default_ttl_sec=load.integer("MOBPOOL_CLAIM_TTL", "default_ttl_sec", 3600),
        max_ttl_sec=load.integer(
            "MOBPOOL_MAX_TTL", "max_ttl_sec", 43200, 60, 7 * 86400
        ),
        stale_after_min=load.integer("MOBPOOL_STALE_AFTER_MIN", "stale_after_min", 60),
        starts_at_once=load.integer("MOBPOOL_STARTS_AT_ONCE", "starts_at_once", 1, 1, 4),
        ios_boot_timeout_sec=load.integer(
            "MOBPOOL_IOS_BOOT_TIMEOUT", "ios_boot_timeout_sec", 120, 30, 900
        ),
        android_boot_timeout_sec=load.integer(
            "MOBPOOL_ANDROID_BOOT_TIMEOUT", "android_boot_timeout_sec", 120, 30, 900
        ),
        ios_slim_mode=load.choice(
            "MOBPOOL_IOS_SLIM_MODE", "ios_slim_mode", ("on", "auto")
        ),
        simslim_except=load.text("SIMSLIM_EXCEPT", "simslim_except", "store,web"),
        android_flags=_android_flags(load),
        app_id=load.text("MOBPOOL_APP_ID", "app_id", ""),
        owner_label=load.text("MOBPOOL_OWNER", "owner_label", ""),
        rb_claims_dir=_worktree_claims(load),
        notify=load.choice("MOBPOOL_NOTIFY", "notify", ("off", "macos")),
        notify_webhook=load.url("MOBPOOL_NOTIFY_WEBHOOK", "notify_webhook"),
        notify_wait_min=load.integer(
            "MOBPOOL_NOTIFY_WAIT_MIN", "notify_wait_min", 5, 1, 1440
        ),
    )
    return LoadedConfig(
        config=config,
        config_file=config_file,
        settings=tuple(load.settings),
        problems=tuple(load.problems),
        unknown_keys=tuple(load.unknown_keys()),
    )
