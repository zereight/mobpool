"""Asking for a kind of device: OS version, form factor and tags."""

from __future__ import annotations

from dataclasses import dataclass
import json
import re

from mobpool.config import MobpoolConfig
from mobpool.jsonfile import write_json
from mobpool.platforms.base import DeviceInfo

FORMS = ("phone", "tablet", "foldable")
OS_RE = re.compile(r"\d+(\.\d+){0,2}")
TAG_RE = re.compile(r"[a-z0-9][a-z0-9._-]{0,31}")


@dataclass(frozen=True)
class Wanted:
    """What an acquire asks for; empty fields accept anything."""

    os: str = ""
    form: str = ""
    tags: tuple[str, ...] = ()

    def __bool__(self) -> bool:
        return bool(self.os or self.form or self.tags)

    def describe(self) -> str:
        parts = [f"os {self.os}" if self.os else "", self.form]
        parts += [f"tag {tag}" for tag in self.tags]
        return ", ".join(part for part in parts if part)

    def accepts(self, dev: DeviceInfo, tags: list[str]) -> bool:
        if self.os:
            # 27 accepts 27.2, but 27.2 does not accept 27.20.
            wanted = self.os.split(".")
            if re.findall(r"\d+", dev.os_key)[: len(wanted)] != wanted:
                return False
        if self.form and dev.form != self.form:
            return False
        return set(self.tags) <= set(tags)


def load_tags(cfg: MobpoolConfig) -> dict[str, list[str]]:
    """Tags by device id. A damaged file is an error, never "no tags"."""
    path = cfg.config_dir / "tags.json"
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return {str(key): [str(tag) for tag in tags] for key, tags in data.items()}
    except FileNotFoundError:
        return {}
    except (OSError, ValueError, TypeError, AttributeError) as exc:
        raise RuntimeError(f"cannot read {path}: {exc}") from exc


def change_tags(
    cfg: MobpoolConfig, device_id: str, add: list[str], remove: list[str]
) -> list[str]:
    """Call with the state lock held. Returns the device's tags afterwards."""
    tags = load_tags(cfg)
    left = sorted((set(tags.pop(device_id, [])) | set(add)) - set(remove))
    if left:
        tags[device_id] = left
    write_json(cfg.config_dir / "tags.json", tags)
    return left
