#!/usr/bin/env python3
"""Block commits that stage this machine's simulator and emulator IDs.

mobpool is a public repo, and audit output pasted into docs or tests can carry
the UDID of a local simulator. This check collects the IDs that exist on this
machine (``xcrun simctl`` UDIDs, ``adb devices`` serials, ``emulator
-list-avds`` names) and looks for them, as whole tokens, in the paths and lines
added by the staged diff. Example IDs pass because no local device has them.
A missing tool is skipped. ``.githooks/pre-commit`` runs this file.
"""

from __future__ import annotations

from dataclasses import dataclass
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
from typing import Callable, Iterable, Optional

TOOL_TIMEOUT_SEC = 20

IOS_UDID = "iOS simulator UDID"
ADB_SERIAL = "adb serial"
AVD_NAME = "AVD name"

EXAMPLE_UDID = "A1B2C3D4-1111-4000-8000-000000000001"

_TOKEN_CHARS = "A-Za-z0-9_-"
_HUNK_RE = re.compile(r"^@@ -\d+(?:,\d+)? \+(\d+)(?:,\d+)? @@")
_ADB_LINE_RE = re.compile(r"^(\S+)\t")
_GENERIC_EMULATOR_SERIAL_RE = re.compile(r"^emulator-\d+$")
_AVD_NAME_RE = re.compile(r"^[A-Za-z0-9._-]+$")

Runner = Callable[[list[str]], Optional[str]]
ToolFinder = Callable[[str, Optional[str]], Optional[str]]


@dataclass(frozen=True)
class AddedLine:
    path: str
    lineno: int
    text: str


@dataclass(frozen=True)
class Finding:
    path: str
    lineno: int
    kind: str
    device_id: str


def find_tool(name: str, sdk_subdir: str | None = None) -> str | None:
    """Resolve a tool from PATH, then from the Android SDK like mobpool does."""
    found = shutil.which(name)
    if found or sdk_subdir is None:
        return found
    for root in (
        os.environ.get("ANDROID_HOME", ""),
        os.environ.get("ANDROID_SDK_ROOT", ""),
        str(Path.home() / "Library" / "Android" / "sdk"),
    ):
        if not root:
            continue
        candidate = Path(root) / sdk_subdir / name
        if candidate.is_file() and os.access(candidate, os.X_OK):
            return str(candidate)
    return None


def run_tool(argv: list[str]) -> str | None:
    """Return stdout, or None when the tool fails, is missing, or hangs."""
    try:
        proc = subprocess.run(
            argv,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=TOOL_TIMEOUT_SEC,
        )
    except subprocess.TimeoutExpired:
        print(
            f"check_no_device_ids: skipped `{' '.join(argv)}` (no answer in {TOOL_TIMEOUT_SEC}s)",
            file=sys.stderr,
        )
        return None
    except OSError:
        return None
    if proc.returncode != 0:
        return None
    return proc.stdout


def parse_simctl_udids(output: str) -> set[str]:
    """UDIDs from `xcrun simctl list devices --json`, unavailable runtimes included."""
    try:
        data = json.loads(output or "{}")
    except json.JSONDecodeError:
        return set()
    devices = data.get("devices") if isinstance(data, dict) else None
    if not isinstance(devices, dict):
        return set()
    udids: set[str] = set()
    for entries in devices.values():
        for entry in entries if isinstance(entries, list) else []:
            udid = entry.get("udid") if isinstance(entry, dict) else None
            if isinstance(udid, str) and udid.strip():
                udids.add(udid.strip())
    return udids


def parse_adb_serials(output: str) -> set[str]:
    """Serials from `adb devices`, minus the port-based emulator-NNNN ones every machine shares."""
    serials: set[str] = set()
    for line in output.splitlines():
        match = _ADB_LINE_RE.match(line)
        if match and not _GENERIC_EMULATOR_SERIAL_RE.match(match.group(1)):
            serials.add(match.group(1))
    return serials


def parse_avd_names(output: str) -> set[str]:
    """AVD names from `emulator -list-avds`, ignoring the emulator's INFO/WARNING lines."""
    names: set[str] = set()
    for line in output.splitlines():
        name = line.strip()
        if name and _AVD_NAME_RE.match(name):
            names.add(name)
    return names


def local_device_inventory(run: Runner = run_tool, find: ToolFinder = find_tool) -> dict[str, str]:
    """Map every device ID found on this machine to its kind. Missing tools are skipped."""
    inventory: dict[str, str] = {}
    xcrun = find("xcrun", None)
    if xcrun:
        for udid in parse_simctl_udids(run([xcrun, "simctl", "list", "devices", "--json"]) or ""):
            inventory[udid] = IOS_UDID
    adb = find("adb", "platform-tools")
    if adb:
        for serial in parse_adb_serials(run([adb, "devices"]) or ""):
            inventory[serial] = ADB_SERIAL
    emulator = find("emulator", "emulator")
    if emulator:
        for name in parse_avd_names(run([emulator, "-list-avds"]) or ""):
            inventory[name] = AVD_NAME
    return inventory


def parse_added_lines(diff: str) -> list[AddedLine]:
    """Lines added by a `git diff -U0` patch, with their new line numbers."""
    added: list[AddedLine] = []
    path = ""
    lineno = 0
    in_hunk = False
    for raw in diff.splitlines():
        if raw.startswith("diff --git "):
            path, lineno, in_hunk = "", 0, False
            continue
        if not in_hunk:
            if raw.startswith("+++ "):
                target = raw[4:].strip('"')
                path = target[2:] if target.startswith("b/") else target
                continue
            hunk = _HUNK_RE.match(raw)
            if hunk:
                in_hunk, lineno = True, int(hunk.group(1))
            continue
        hunk = _HUNK_RE.match(raw)
        if hunk:
            lineno = int(hunk.group(1))
        elif raw.startswith("+"):
            added.append(AddedLine(path, lineno, raw[1:]))
            lineno += 1
        elif raw.startswith(" "):
            lineno += 1
    return added


def find_device_ids(lines: Iterable[AddedLine], inventory: dict[str, str]) -> list[Finding]:
    """Report each local device ID that appears in a line as a whole token, any case."""
    if not inventory:
        return []
    by_lower = {device_id.lower(): device_id for device_id in inventory}
    alternatives = "|".join(re.escape(device_id) for device_id in sorted(inventory, key=len, reverse=True))
    pattern = re.compile(
        rf"(?<![{_TOKEN_CHARS}])({alternatives})(?![{_TOKEN_CHARS}])",
        re.IGNORECASE,
    )
    findings: list[Finding] = []
    for line in lines:
        for match in pattern.finditer(line.text):
            device_id = by_lower[match.group(1).lower()]
            findings.append(Finding(line.path, line.lineno, inventory[device_id], device_id))
    return findings


def mask(device_id: str) -> str:
    return device_id[: min(4, len(device_id) // 2)] + "…"


def staged_lines(cwd: str | None = None) -> list[AddedLine]:
    """Paths and added lines of the staged changes (the index git commit will use)."""
    base = ["git", "-c", "core.quotePath=false"]
    names = subprocess.run(
        [*base, "diff", "--cached", "--name-only", "-z", "--no-renames", "--diff-filter=ACMR"],
        cwd=cwd,
        capture_output=True,
        check=True,
    ).stdout.decode("utf-8", errors="replace")
    diff = subprocess.run(
        [
            *base,
            "diff",
            "--cached",
            "--no-color",
            "--no-ext-diff",
            "--no-renames",
            "--text",
            "--unified=0",
            "--src-prefix=a/",
            "--dst-prefix=b/",
            "--diff-filter=ACMR",
        ],
        cwd=cwd,
        capture_output=True,
        check=True,
    ).stdout.decode("utf-8", errors="replace")
    paths = [AddedLine(name, 0, name) for name in names.split("\0") if name]
    return paths + parse_added_lines(diff)


def main(inventory: dict[str, str] | None = None, cwd: str | None = None) -> int:
    try:
        lines = staged_lines(cwd)
    except (OSError, subprocess.CalledProcessError) as exc:
        print(f"check_no_device_ids: could not read the staged diff: {exc}", file=sys.stderr)
        return 2
    if not lines:
        return 0
    if inventory is None:
        inventory = local_device_inventory()
    findings = find_device_ids(lines, inventory)
    if not findings:
        return 0
    print("BLOCKED: staged changes contain device IDs from this machine (mobpool is public).", file=sys.stderr)
    for item in findings:
        where = f"{item.path} (file name)" if item.lineno == 0 else f"{item.path}:{item.lineno}"
        print(f"  {where}: {item.kind} {mask(item.device_id)}", file=sys.stderr)
    print(
        f"Replace them with example IDs such as {EXAMPLE_UDID}, then stage again.",
        file=sys.stderr,
    )
    return 1


if __name__ == "__main__":
    sys.exit(main())
