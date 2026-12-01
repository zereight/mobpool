from __future__ import annotations

from contextlib import redirect_stderr
import importlib.util
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

SCRIPT = Path(__file__).resolve().parent.parent / "scripts" / "check_no_device_ids.py"
_spec = importlib.util.spec_from_file_location("check_no_device_ids", SCRIPT)
check = importlib.util.module_from_spec(_spec)
sys.modules[_spec.name] = check
_spec.loader.exec_module(check)

LOCAL_UDID = "ABCDEF12-3456-4789-8ABC-DEF012345678"
LOCAL_AVD = "Fake_Pixel_Bot"
LOCAL_SERIAL = "R5CTFAKE001"
INVENTORY = {
    LOCAL_UDID: check.IOS_UDID,
    LOCAL_AVD: check.AVD_NAME,
    LOCAL_SERIAL: check.ADB_SERIAL,
}


def lines(*texts: str) -> list[check.AddedLine]:
    return [check.AddedLine("README.md", index + 1, text) for index, text in enumerate(texts)]


class TestFindDeviceIds(unittest.TestCase):
    def test_local_udid_is_found_in_any_case(self) -> None:
        findings = check.find_device_ids(
            lines(f"  [ios] {LOCAL_UDID}  iPhone 17", f"udid={LOCAL_UDID.lower()}"),
            INVENTORY,
        )
        self.assertEqual([(f.lineno, f.kind, f.device_id) for f in findings], [
            (1, check.IOS_UDID, LOCAL_UDID),
            (2, check.IOS_UDID, LOCAL_UDID),
        ])

    def test_example_udid_passes(self) -> None:
        self.assertEqual(
            check.find_device_ids(lines(f"# → {check.EXAMPLE_UDID}", "C3D4E5F6 · Copy"), INVENTORY),
            [],
        )

    def test_avd_name_matches_only_as_a_whole_token(self) -> None:
        findings = check.find_device_ids(
            lines(
                f"emulator -avd {LOCAL_AVD} -no-audio",
                f"~/.android/avd/{LOCAL_AVD}.avd",
                f"{LOCAL_AVD}_2 and My{LOCAL_AVD} and {LOCAL_AVD}-copy",
            ),
            INVENTORY,
        )
        self.assertEqual([f.lineno for f in findings], [1, 2])

    def test_udid_inside_simulator_path_is_found(self) -> None:
        findings = check.find_device_ids(
            lines(f"~/Library/Developer/CoreSimulator/Devices/{LOCAL_UDID}/data"),
            INVENTORY,
        )
        self.assertEqual(len(findings), 1)

    def test_empty_inventory_finds_nothing(self) -> None:
        self.assertEqual(check.find_device_ids(lines(LOCAL_UDID), {}), [])

    def test_mask_hides_most_of_the_id(self) -> None:
        self.assertEqual(check.mask(LOCAL_UDID), "ABCD…")
        self.assertEqual(check.mask("ab"), "a…")


class TestInventory(unittest.TestCase):
    def test_simctl_udids_include_every_runtime(self) -> None:
        output = json.dumps({
            "devices": {
                "com.apple.CoreSimulator.SimRuntime.iOS-26-2": [{"udid": LOCAL_UDID, "isAvailable": True}],
                "com.apple.CoreSimulator.SimRuntime.iOS-17-0": [{"udid": "AAAAAAAA-0000-4000-8000-000000000000", "isAvailable": False}],
                "broken": "not-a-list",
            }
        })
        self.assertEqual(
            check.parse_simctl_udids(output),
            {LOCAL_UDID, "AAAAAAAA-0000-4000-8000-000000000000"},
        )
        self.assertEqual(check.parse_simctl_udids("not json"), set())

    def test_adb_serials_skip_shared_emulator_serials_and_noise(self) -> None:
        output = (
            "* daemon not running; starting now at tcp:5037\n"
            "* daemon started successfully\n"
            "List of devices attached\n"
            "emulator-5554\tdevice\n"
            f"{LOCAL_SERIAL}\tunauthorized\n"
            "192.168.0.10:5555\toffline\n"
            "\n"
        )
        self.assertEqual(check.parse_adb_serials(output), {LOCAL_SERIAL, "192.168.0.10:5555"})

    def test_avd_names_skip_emulator_log_lines(self) -> None:
        output = f"INFO    | Storing crashdata in: /tmp/android/emu-crash.db\n{LOCAL_AVD}\nMedium.Phone-2\n"
        self.assertEqual(check.parse_avd_names(output), {LOCAL_AVD, "Medium.Phone-2"})

    def test_missing_tools_are_skipped(self) -> None:
        calls: list[list[str]] = []
        inventory = check.local_device_inventory(
            run=lambda argv: calls.append(argv) or "",
            find=lambda name, subdir: None,
        )
        self.assertEqual(inventory, {})
        self.assertEqual(calls, [])

    def test_failed_tools_are_skipped(self) -> None:
        inventory = check.local_device_inventory(
            run=lambda argv: None,
            find=lambda name, subdir: f"/fake/{name}",
        )
        self.assertEqual(inventory, {})

    def test_inventory_combines_all_three_sources(self) -> None:
        outputs = {
            "xcrun": json.dumps({"devices": {"r": [{"udid": LOCAL_UDID}]}}),
            "adb": f"List of devices attached\nemulator-5556\tdevice\n{LOCAL_SERIAL}\tdevice\n",
            "emulator": f"{LOCAL_AVD}\n",
        }
        inventory = check.local_device_inventory(
            run=lambda argv: outputs[Path(argv[0]).name],
            find=lambda name, subdir: f"/fake/{name}",
        )
        self.assertEqual(inventory, INVENTORY)

    def test_hanging_tool_is_skipped_with_a_note(self) -> None:
        stderr = io.StringIO()
        with patch.object(check.subprocess, "run", side_effect=subprocess.TimeoutExpired("adb", 20)):
            with redirect_stderr(stderr):
                self.assertIsNone(check.run_tool(["adb", "devices"]))
        self.assertIn("skipped `adb devices`", stderr.getvalue())

    def test_missing_binary_is_skipped(self) -> None:
        self.assertIsNone(check.run_tool(["/nonexistent/mobpool-test-tool"]))


class TestParseAddedLines(unittest.TestCase):
    def test_only_added_lines_with_new_line_numbers(self) -> None:
        diff = (
            "diff --git a/README.md b/README.md\n"
            "index 1111111..2222222 100644\n"
            "--- a/README.md\n"
            "+++ b/README.md\n"
            "@@ -10 +10,2 @@ heading\n"
            "-old line\n"
            "+new line\n"
            "++ starts with a plus\n"
            "@@ -40,0 +42 @@\n"
            "--- a removed line that looks like a header\n"
            "+last\n"
            "\\ No newline at end of file\n"
            "diff --git a/docs/new.txt b/docs/new.txt\n"
            "new file mode 100644\n"
            "--- /dev/null\n"
            "+++ b/docs/new.txt\n"
            "@@ -0,0 +1 @@\n"
            "+hello\n"
        )
        self.assertEqual(
            [(a.path, a.lineno, a.text) for a in check.parse_added_lines(diff)],
            [
                ("README.md", 10, "new line"),
                ("README.md", 11, "+ starts with a plus"),
                ("README.md", 42, "last"),
                ("docs/new.txt", 1, "hello"),
            ],
        )


class TestStagedChanges(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.repo = tmp.name
        clean_env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
        env_patch = patch.dict(os.environ, clean_env, clear=True)
        env_patch.start()
        self.addCleanup(env_patch.stop)
        self.git("init", "-q")

    def git(self, *args: str) -> None:
        subprocess.run(
            ["git", "-c", "core.hooksPath=/dev/null", "-c", "user.name=test", "-c", "user.email=test@example.com", *args],
            cwd=self.repo,
            check=True,
            capture_output=True,
        )

    def write(self, name: str, text: str) -> None:
        path = Path(self.repo) / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")

    def run_check(self) -> tuple[int, str]:
        stderr = io.StringIO()
        with redirect_stderr(stderr):
            code = check.main(inventory=INVENTORY, cwd=self.repo)
        return code, stderr.getvalue()

    def test_staged_local_udid_blocks_and_output_is_masked(self) -> None:
        self.write("README.md", f"intro\n  [ios] {LOCAL_UDID}  iPhone 17\n")
        self.git("add", "README.md")
        code, output = self.run_check()
        self.assertEqual(code, 1)
        self.assertIn(f"README.md:2: {check.IOS_UDID} ABCD…", output)
        self.assertNotIn(LOCAL_UDID, output)

    def test_staged_example_udid_passes(self) -> None:
        self.write("README.md", f"# → {check.EXAMPLE_UDID}\n")
        self.git("add", "README.md")
        self.assertEqual(self.run_check(), (0, ""))

    def test_unstaged_local_udid_is_ignored(self) -> None:
        self.write("README.md", "clean\n")
        self.git("add", "README.md")
        self.write("README.md", f"clean\n{LOCAL_UDID}\n")
        self.assertEqual(self.run_check(), (0, ""))

    def test_removing_a_local_id_is_allowed(self) -> None:
        self.write("notes.txt", f"keep\n{LOCAL_SERIAL}\n")
        self.git("add", "notes.txt")
        self.git("commit", "-q", "-m", "seed")
        self.write("notes.txt", "keep\n")
        self.git("add", "notes.txt")
        self.assertEqual(self.run_check(), (0, ""))

    def test_local_avd_name_in_a_new_file_name_blocks(self) -> None:
        self.write(f"logs/{LOCAL_AVD}.txt", "")
        self.git("add", ".")
        code, output = self.run_check()
        self.assertEqual(code, 1)
        self.assertIn(f"(file name): {check.AVD_NAME}", output)

    def test_nothing_staged_skips_the_device_lookup(self) -> None:
        stderr = io.StringIO()
        with patch.object(check, "local_device_inventory") as lookup, redirect_stderr(stderr):
            self.assertEqual(check.main(cwd=self.repo), 0)
        lookup.assert_not_called()

    def test_not_a_git_repo_fails_closed(self) -> None:
        with tempfile.TemporaryDirectory() as outside:
            stderr = io.StringIO()
            with redirect_stderr(stderr):
                code = check.main(inventory=INVENTORY, cwd=outside)
        self.assertEqual(code, 2)
        self.assertIn("could not read the staged diff", stderr.getvalue())


if __name__ == "__main__":
    unittest.main()
