"""Bundle assembly for mobpool.app (pure parts; swiftc/codesign are darwin-only).

The Swift compile and ad-hoc signing run in the macOS CI workflow smoke
test. Everything that decides the bundle layout — version parsing,
Python discovery, zipapp creation, Info.plist, entrypoint separation —
is exercised here on any platform.
"""

from __future__ import annotations

import importlib.util
import os
from pathlib import Path
import plistlib
import shutil
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "build_macos_app.py"
_spec = importlib.util.spec_from_file_location("build_macos_app", SCRIPT)
build = importlib.util.module_from_spec(_spec)
sys.modules[_spec.name] = build
_spec.loader.exec_module(build)


def _executable(directory: Path, name: str) -> Path:
    path = directory / name
    path.write_text("#!/bin/sh\n", encoding="utf-8")
    path.chmod(0o755)
    return path


class TestBuildHelpers(unittest.TestCase):
    def test_read_version_from_real_pyproject(self) -> None:
        self.assertEqual(build.read_version(ROOT / "pyproject.toml"), "0.1.0")

    def test_read_version_from_fixture_and_missing(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "pyproject.toml"
            path.write_text(
                '[build-system]\nrequires = ["setuptools>=61"]\n'
                '[project]\nname = "demo"\nversion = "1.2.3"\n',
                encoding="utf-8",
            )
            self.assertEqual(build.read_version(path), "1.2.3")
            path.write_text('[project]\nname = "demo"\n', encoding="utf-8")
            with self.assertRaises(ValueError):
                build.read_version(path)

    def test_parse_version_tuple(self) -> None:
        self.assertEqual(build.parse_version_tuple("3.13.1"), (3, 13, 1))
        self.assertEqual(build.parse_version_tuple("Python 3.9\n"), (3, 9, 0))
        self.assertIsNone(build.parse_version_tuple("no version here"))
        self.assertIsNone(build.parse_version_tuple(""))

    def test_python_candidates_order_env_first_system_last(self) -> None:
        candidates = build.python_candidates(
            env={"MOBPOOL_PYTHON": "/custom/python3"},
            which=lambda name: "/opt/homebrew/bin/python3",
        )
        self.assertEqual(candidates[0], "/custom/python3")
        self.assertEqual(candidates[1], "/opt/homebrew/bin/python3")
        self.assertEqual(candidates[-1], "/usr/bin/python3")
        self.assertEqual(len(candidates), len(set(candidates)), "duplicates")

    def test_python_candidates_without_override_or_path_python(self) -> None:
        candidates = build.python_candidates(env={}, which=lambda name: None)
        self.assertEqual(candidates[0], "/opt/homebrew/bin/python3")
        self.assertNotIn("", candidates)

    def test_select_python_skips_missing_old_and_nonexecutable(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp)
            old = _executable(directory, "python-old")
            new = _executable(directory, "python-new")
            not_executable = directory / "python-noexec"
            not_executable.write_text("#!/bin/sh\n", encoding="utf-8")
            versions = {
                str(old): (3, 9, 6),
                str(new): (3, 13, 0),
                str(not_executable): (3, 13, 0),
            }
            selected = build.select_python(
                [str(directory / "missing"), str(not_executable), str(old), str(new)],
                probe=lambda candidate: versions.get(candidate),
            )
            self.assertEqual(selected, str(new))

    def test_select_python_returns_none_when_all_old(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            old = _executable(Path(tmp), "python-old")
            selected = build.select_python(
                [str(old)], probe=lambda candidate: (3, 9, 6)
            )
            self.assertIsNone(selected)

    def test_info_plist_names_gui_binary_not_cli_wrapper(self) -> None:
        plist = plistlib.loads(build.build_info_plist("9.9.9"))
        self.assertEqual(plist["CFBundleExecutable"], "Mobpool")
        self.assertNotEqual(plist["CFBundleExecutable"], "mobpool")
        self.assertTrue(
            plist["NSAppTransportSecurity"]["NSAllowsLocalNetworking"]
        )
        self.assertEqual(plist["CFBundleShortVersionString"], "9.9.9")


class TestZipappAndBundleAssembly(unittest.TestCase):
    def test_build_zipapp_runs_cli_help(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            out = build.build_zipapp(ROOT / "src", Path(tmp) / "mobpool.pyz")
            self.assertTrue(out.read_bytes().startswith(b"#!/usr/bin/env python3"))
            self.assertTrue(os.access(out, os.X_OK))
            proc = subprocess.run(
                [sys.executable, str(out), "--help"],
                capture_output=True,
                text=True,
                timeout=30,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertIn("mobpool", proc.stdout)

    def test_assemble_app_structure(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            app = build.assemble_app(
                ROOT, Path(tmp) / "dist", compile_swift=False, sign=False
            )
            contents = app / "Contents"
            # GUI binary slot exists (filled by swiftc in the real build);
            # the CLI lives separately under Resources/bin.
            self.assertTrue((contents / "MacOS").is_dir())
            self.assertFalse((contents / "MacOS" / "Mobpool").exists())
            self.assertTrue((contents / "Resources" / "mobpool.pyz").is_file())
            wrapper = contents / "Resources" / "bin" / "mobpool"
            self.assertTrue(wrapper.is_file())
            self.assertTrue(os.access(wrapper, os.X_OK))
            plist = plistlib.loads((contents / "Info.plist").read_bytes())
            self.assertEqual(
                plist["CFBundleShortVersionString"],
                build.read_version(ROOT / "pyproject.toml"),
            )

    @unittest.skipUnless(shutil.which("sh"), "requires POSIX sh")
    def test_cli_wrapper_runs_bundled_help(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            app = build.assemble_app(
                ROOT, Path(tmp) / "dist", compile_swift=False, sign=False
            )
            wrapper = app / "Contents" / "Resources" / "bin" / "mobpool"
            env = dict(os.environ)
            env["MOBPOOL_PYTHON"] = sys.executable
            proc = subprocess.run(
                [str(wrapper), "--help"],
                capture_output=True,
                text=True,
                timeout=30,
                env=env,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertIn("mobpool", proc.stdout)


class TestMacosWorkflows(unittest.TestCase):
    def test_release_workflow_publishes_tagged_app_zip(self) -> None:
        workflow = (ROOT / ".github" / "workflows" / "macos-release.yml").read_text(
            encoding="utf-8"
        )
        for needle in (
            'tags: ["v*"]',
            "contents: write",
            "scripts/build_macos_app.py",
            "scripts/smoke_macos_app.sh",
            "mobpool-macos-${GITHUB_REF_NAME}.zip",
            "gh release create",
            "gh release upload",
            "--clobber",
        ):
            self.assertIn(needle, workflow)

    def test_ci_workflow_uses_shared_smoke_script(self) -> None:
        workflow = (ROOT / ".github" / "workflows" / "macos-app.yml").read_text(
            encoding="utf-8"
        )
        self.assertIn("bash scripts/smoke_macos_app.sh", workflow)
        script = (ROOT / "scripts" / "smoke_macos_app.sh").read_text(encoding="utf-8")
        for needle in ("codesign --verify", "MOBPOOL_GUI_WATCH_STDIN", "kill -TERM"):
            self.assertIn(needle, script)


class TestMacosSources(unittest.TestCase):
    def test_swift_app_covers_startup_contract(self) -> None:
        swift = (ROOT / "macos" / "MobpoolApp.swift").read_text(encoding="utf-8")
        for needle in (
            "WKWebView",
            "NSMenu",
            "applicationShouldHandleReopen",
            "MOBPOOL_GUI_WATCH_STDIN",
            "/opt/homebrew/bin",
            "mobpool GUI running at ",
        ):
            self.assertIn(needle, swift)

    def test_cli_wrapper_source_discovers_python_and_forwards_args(self) -> None:
        wrapper = (ROOT / "macos" / "mobpool-cli.sh").read_text(encoding="utf-8")
        for needle in ("MOBPOOL_PYTHON", "mobpool.pyz", '"$@"', "(3, 10)"):
            self.assertIn(needle, wrapper)


if __name__ == "__main__":
    unittest.main()
