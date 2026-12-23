"""Copying and deleting the files of an Android virtual device."""

from __future__ import annotations

import os
from pathlib import Path
import re
import shutil
import struct
import subprocess

# Written at each start; they name the original device or belong to its run.
_RUN_FILES = (
    "hardware-qemu.ini",
    "snapshots",
    "tmpAdbCmds",
    "emu-launch-params.txt",
    "read-snapshot.txt",
    "bootcompleted.ini",
)
_SAFE_NAME_RE = re.compile(r"[A-Za-z0-9._-]+")


def avd_home() -> Path:
    """Where the emulator keeps its devices."""
    direct = os.environ.get("ANDROID_AVD_HOME")
    if direct:
        return Path(direct).expanduser()
    for name in ("ANDROID_USER_HOME", "ANDROID_EMULATOR_HOME"):
        root = os.environ.get(name)
        if root:
            return Path(root).expanduser() / "avd"
    return Path.home() / ".android" / "avd"


def _own_files(name: str) -> tuple[Path, Path]:
    """The ini file and folder of a device, both directly in the AVD home."""
    if not _SAFE_NAME_RE.fullmatch(name) or name in (".", ".."):
        raise RuntimeError(f"unsafe Android device name: {name}")
    home = avd_home()
    return home / f"{name}.ini", home / f"{name}.avd"


def avd_traits(name: str) -> tuple[str, str]:
    """(form, API level) of a device, empty where its config does not say."""
    try:
        text = (_own_files(name)[1] / "config.ini").read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError, RuntimeError):
        return "", ""
    pairs = (line.partition("=") for line in text.splitlines())
    config = {key.strip(): value.strip() for key, _, value in pairs}
    level = re.search(
        r"android-(\d+(?:\.\d+)*)",
        config.get("image.sysdir.1", "") + " " + config.get("target", ""),
    )
    return _form(config), level.group(1) if level else ""


def _form(config: dict[str, str]) -> str:
    if re.search(r"wear|tv|automotive|desktop|xr", config.get("tag.id", "")):
        return ""
    if config.get("hw.sensor.hinge") == "yes":
        return "foldable"
    try:
        shorter = min(int(config["hw.lcd.width"]), int(config["hw.lcd.height"]))
        # Android itself calls a screen from 600 dp on a tablet.
        return "tablet" if shorter * 160 / int(config["hw.lcd.density"]) >= 600 else "phone"
    except (KeyError, ValueError, ZeroDivisionError):
        return ""


def _backing_file(image: Path) -> str:
    """The base image a qcow2 file builds on, as written in its header."""
    with image.open("rb") as handle:
        header = handle.read(20)
        if len(header) < 20 or header[:4] != b"QFI\xfb":
            return ""
        offset, size = struct.unpack(">QI", header[8:20])
        if not offset:
            return ""
        handle.seek(offset)
        return handle.read(size).decode("utf-8", "replace")


def copy_avd(source: str, name: str) -> None:
    """Copy a shut down device under a new name.

    Refuses anything that would leave the copy tied to the original's files.
    """
    source_ini, source_dir = _own_files(source)
    target_ini, target_dir = _own_files(name)
    if not source_ini.is_file() or source_dir.is_symlink() or not source_dir.is_dir():
        raise RuntimeError(f"{source} does not keep its files in {source_dir}")
    if target_ini.exists() or target_dir.exists():
        raise RuntimeError(f"{name} already exists")
    for path in source_dir.rglob("*"):
        if path.is_symlink():
            raise RuntimeError(f"cannot copy {source}: {path.name} is a link")
        if path.suffix == ".qcow2" and "/" in _backing_file(path):
            raise RuntimeError(f"cannot copy {source}: {path.name} builds on another folder")

    try:
        # -c: on APFS the copy shares its blocks until something changes.
        done = subprocess.run(
            ["cp", "-cR", str(source_dir), str(target_dir)],
            capture_output=True,
            text=True,
            timeout=600,
        )
        if done.returncode != 0:
            raise RuntimeError(f"copying {source} failed: {done.stderr.strip()}")
        for leftover in [*_RUN_FILES, *(p.name for p in target_dir.glob("*.lock"))]:
            path = target_dir / leftover
            if path.is_dir():
                shutil.rmtree(path)
            else:
                path.unlink(missing_ok=True)

        config = target_dir / "config.ini"
        config.write_text(
            _with_keys(
                config.read_text(encoding="utf-8"),
                {"AvdId": name, "avd.ini.displayname": name},
            ),
            encoding="utf-8",
        )
        # Written last: the emulator only sees a device that has its ini file.
        target_ini.write_text(
            _with_keys(
                source_ini.read_text(encoding="utf-8"),
                {"path": str(target_dir), "path.rel": f"avd/{name}.avd"},
            ),
            encoding="utf-8",
        )
    except BaseException:
        delete_avd(name)
        raise


def _with_keys(text: str, values: dict[str, str]) -> str:
    left = dict(values)
    lines: list[str] = []
    for line in text.splitlines():
        key = line.partition("=")[0].strip()
        lines.append(f"{key}={left.pop(key)}" if key in left else line)
    lines.extend(f"{key}={value}" for key, value in left.items())
    return "\n".join(lines) + "\n"


def delete_avd(name: str) -> None:
    """Delete a device by its name alone.

    The folder is never taken from the ini file: a wrong ``path=`` there could
    name another device's data.
    """
    ini, folder = _own_files(name)
    if folder.is_symlink():
        raise RuntimeError(f"{folder} is a link; not deleting it")
    ini.unlink(missing_ok=True)
    if folder.exists():
        shutil.rmtree(folder)
