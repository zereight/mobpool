#!/usr/bin/env python3
"""Build ``dist/mobpool.app``: the GUI app plus a separate CLI wrapper.

The bundle has two entrypoints on purpose:

- ``Contents/MacOS/Mobpool`` — the Swift/AppKit GUI binary (no arguments;
  it launches the bundled Python GUI server as a child process).
- ``Contents/Resources/bin/mobpool`` — a shell wrapper that runs the CLI
  from the bundled ``mobpool.pyz``. Symlink this onto PATH for agents;
  never symlink the GUI binary, because bare ``mobpool`` must keep its
  existing meaning (``audit``) and Finder launches pass ``-psn_*`` args.

Python is not bundled: both entrypoints discover a Python 3.10+
interpreter at launch (see ``python_candidates``). The app is ad-hoc
signed (no Developer ID, no notarization) and built for the host
architecture only (Apple Silicon on current Macs).
"""

from __future__ import annotations

import argparse
import os
from pathlib import Path
import plistlib
import platform
import re
import shutil
import subprocess
import sys
import tempfile
from typing import Callable, Mapping, Sequence
import zipapp

ROOT = Path(__file__).resolve().parents[1]
APP_NAME = "mobpool.app"
GUI_EXECUTABLE_NAME = "Mobpool"
CLI_WRAPPER_NAME = "mobpool"
BUNDLE_ID = "com.github.zereight.mobpool"
MIN_PYTHON = (3, 10)
# Fixed install locations first, PATH (`python3`) next, and the system
# /usr/bin/python3 last: on macOS that is often 3.9.x, so it is only
# accepted when it actually reports >= MIN_PYTHON.
FIXED_PYTHON_CANDIDATES: tuple[str, ...] = (
    "/opt/homebrew/bin/python3",
    "/usr/local/bin/python3",
    "/Library/Frameworks/Python.framework/Versions/Current/bin/python3",
)
SYSTEM_PYTHON = "/usr/bin/python3"
_VERSION_RE = re.compile(r'^\s*version\s*=\s*"([^"]+)"', re.MULTILINE)
_VERSION_TEXT_RE = re.compile(r"(\d+)\.(\d+)(?:\.(\d+))?")


def read_version(pyproject_path: Path) -> str:
    """Read the ``[project] version`` without tomllib (absent in 3.10)."""
    match = _VERSION_RE.search(pyproject_path.read_text(encoding="utf-8"))
    if not match:
        raise ValueError(f"no version found in {pyproject_path}")
    return match.group(1)


def parse_version_tuple(text: str) -> tuple[int, int, int] | None:
    match = _VERSION_TEXT_RE.search(text or "")
    if not match:
        return None
    return (int(match.group(1)), int(match.group(2)), int(match.group(3) or 0))


def python_candidates(
    env: Mapping[str, str] | None = None,
    which: Callable[[str], str | None] = shutil.which,
) -> list[str]:
    """Ordered Python candidates: env override, fixed paths, PATH, system."""
    resolved_env = os.environ if env is None else env
    ordered: list[str] = []
    override = resolved_env.get("MOBPOOL_PYTHON", "").strip()
    if override:
        ordered.append(override)
    ordered.extend(FIXED_PYTHON_CANDIDATES)
    path_python = which("python3")
    if path_python:
        ordered.append(path_python)
    ordered.append(SYSTEM_PYTHON)
    seen: set[str] = set()
    unique: list[str] = []
    for candidate in ordered:
        if candidate not in seen:
            seen.add(candidate)
            unique.append(candidate)
    return unique


def probe_python_version(candidate: str) -> tuple[int, int, int] | None:
    try:
        proc = subprocess.run(
            [
                candidate,
                "-c",
                "import sys; print('%d.%d.%d' % sys.version_info[:3])",
            ],
            capture_output=True,
            text=True,
            timeout=10,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if proc.returncode != 0:
        return None
    return parse_version_tuple(proc.stdout)


def select_python(
    candidates: Sequence[str],
    probe: Callable[[str], tuple[int, int, int] | None] = probe_python_version,
    minimum: tuple[int, int] = MIN_PYTHON,
) -> str | None:
    """First candidate that exists, is executable, and reports >= minimum."""
    for candidate in candidates:
        resolved = candidate
        if "/" not in candidate:
            found = shutil.which(candidate)
            if not found:
                continue
            resolved = found
        elif not (Path(resolved).is_file() and os.access(resolved, os.X_OK)):
            continue
        version = probe(resolved)
        if version is not None and version[:2] >= minimum:
            return resolved
    return None


def build_info_plist(version: str) -> bytes:
    return plistlib.dumps(
        {
            "CFBundleName": "mobpool",
            "CFBundleDisplayName": "Mobpool",
            "CFBundleIdentifier": BUNDLE_ID,
            "CFBundleExecutable": GUI_EXECUTABLE_NAME,
            "CFBundlePackageType": "APPL",
            "CFBundleShortVersionString": version,
            "CFBundleVersion": version,
            "LSMinimumSystemVersion": "13.0",
            "NSHighResolutionCapable": True,
            "NSAppTransportSecurity": {"NSAllowsLocalNetworking": True},
        },
        sort_keys=True,
    )


def build_zipapp(src_dir: Path, out_path: Path) -> Path:
    """Package ``src/mobpool`` as an executable zipapp with a __main__."""
    with tempfile.TemporaryDirectory() as tmp:
        staging = Path(tmp)
        shutil.copytree(
            src_dir / "mobpool",
            staging / "mobpool",
            ignore=shutil.ignore_patterns("__pycache__", "*.pyc"),
        )
        (staging / "__main__.py").write_text(
            "from mobpool.cli import main\n"
            "\n"
            'if __name__ == "__main__":\n'
            "    raise SystemExit(main())\n",
            encoding="utf-8",
        )
        out_path.parent.mkdir(parents=True, exist_ok=True)
        if out_path.exists():
            out_path.unlink()
        zipapp.create_archive(
            staging, out_path, interpreter="/usr/bin/env python3"
        )
    out_path.chmod(0o755)
    return out_path


def compile_swift_app(source: Path, out_path: Path) -> Path:
    # -parse-as-library: the source uses @main, which swiftc rejects when
    # a directly compiled file is treated as top-level script code.
    cmd = ["swiftc", "-parse-as-library"]
    arch = platform.machine()
    if arch in ("arm64", "x86_64"):
        cmd += ["-target", f"{arch}-apple-macosx13.0"]
    cmd += [str(source), "-o", str(out_path)]
    subprocess.run(cmd, check=True)
    out_path.chmod(0o755)
    return out_path


def assemble_app(
    root: Path = ROOT,
    dist_dir: Path | None = None,
    *,
    version: str | None = None,
    compile_swift: bool = True,
    sign: bool = True,
) -> Path:
    """Assemble mobpool.app under `dist_dir` (default: `<root>/dist`)."""
    dist = Path(dist_dir) if dist_dir is not None else root / "dist"
    app = dist / APP_NAME
    if app.exists():
        shutil.rmtree(app)
    contents = app / "Contents"
    macos_dir = contents / "MacOS"
    resources = contents / "Resources"
    cli_bin = resources / "bin"
    for directory in (macos_dir, cli_bin):
        directory.mkdir(parents=True, exist_ok=True)

    build_zipapp(root / "src", resources / "mobpool.pyz")

    wrapper = cli_bin / CLI_WRAPPER_NAME
    shutil.copyfile(root / "macos" / "mobpool-cli.sh", wrapper)
    wrapper.chmod(0o755)

    bundle_version = version or read_version(root / "pyproject.toml")
    (contents / "Info.plist").write_bytes(build_info_plist(bundle_version))

    if compile_swift:
        compile_swift_app(root / "macos" / "MobpoolApp.swift", macos_dir / GUI_EXECUTABLE_NAME)

    if sign:
        # Ad-hoc, no --deep (deprecated; nothing nested to seal). Prevents
        # the binary from being treated as unsigned/tampered locally;
        # downloaded copies still need quarantine removal (see README).
        subprocess.run(["codesign", "--force", "--sign", "-", str(app)], check=True)
    return app


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Build dist/mobpool.app (macOS only).")
    parser.add_argument("--dist-dir", default=None, help="Output directory (default: <repo>/dist).")
    parser.add_argument("--no-sign", action="store_true", help="Skip ad-hoc codesign.")
    args = parser.parse_args(list(argv) if argv is not None else None)

    if sys.platform != "darwin":
        print("error: mobpool.app must be built on macOS", file=sys.stderr)
        return 2
    if select_python(python_candidates()) is None:
        minimum = ".".join(str(part) for part in MIN_PYTHON)
        print(
            f"error: no Python {minimum}+ found (looked in MOBPOOL_PYTHON, "
            "Homebrew paths, PATH, and the system Python). Install one, e.g. "
            "`brew install python`, then retry.",
            file=sys.stderr,
        )
        return 1

    dist_dir = Path(args.dist_dir).expanduser() if args.dist_dir else None
    app = assemble_app(ROOT, dist_dir, sign=not args.no_sign)
    print(f"Built {app}")
    print(f"GUI binary:  {app / 'Contents' / 'MacOS' / GUI_EXECUTABLE_NAME}")
    print(f"CLI wrapper: {app / 'Contents' / 'Resources' / 'bin' / CLI_WRAPPER_NAME}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
