from __future__ import annotations

import json
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest import mock
from unittest.mock import patch

from mobpool.platforms.android import (
    AndroidAdapter,
    build_input_commands,
    parse_adb_emulators,
    parse_avd_name_output,
    parse_qemu_metrics,
    select_android_pool_candidates,
)
from mobpool.platforms.ios import (
    IOSAdapter,
    build_axe_commands,
    format_slim_status,
    parse_screen_scale,
    parse_ios_runtime_rank,
    select_ios_pool_candidates,
)
from mobpool.platforms.base import DeviceInfo, find_tool
from tests.test_claims import make_cfg


class TestPlatformHelpers(unittest.TestCase):
    def test_ios_runtime_prefers_plain_over_suffixed(self) -> None:
        plain = parse_ios_runtime_rank("com.apple.CoreSimulator.SimRuntime.iOS-27-2")
        suffixed = parse_ios_runtime_rank(
            "com.apple.CoreSimulator.SimRuntime.iOS-27-2-iPhone19-4"
        )
        self.assertIsNotNone(plain)
        self.assertIsNotNone(suffixed)
        assert plain is not None and suffixed is not None
        self.assertGreater(plain, suffixed)

    def test_ios_pool_skips_owned_and_picks_plain_runtime(self) -> None:
        devices = {
            "com.apple.CoreSimulator.SimRuntime.iOS-27-2-iPhone19-4": [
                {"udid": "U-DUO", "name": "iPhone Duo", "isAvailable": True}
            ],
            "com.apple.CoreSimulator.SimRuntime.iOS-27-2": [
                {"udid": "U-OWNED", "name": "iPhone 17", "isAvailable": True},
                {"udid": "U-FREE1", "name": "iPhone 18 Pro", "isAvailable": True},
                {"udid": "U-FREE2", "name": "iPhone 18 Pro Max", "isAvailable": True},
            ],
        }
        picks = select_ios_pool_candidates(devices, count=2, owned_ids={"U-OWNED"})
        self.assertEqual(picks, ["U-FREE1", "U-FREE2"])

    def test_ios_slim_status_ratio(self) -> None:
        self.assertEqual(format_slim_status(30, 32), "slim (30/32)")
        self.assertEqual(format_slim_status(5, 32), "NOT slim (5/32)")

    def test_android_parsing_and_selection(self) -> None:
        adb_out = "List of devices attached\nemulator-5554\tdevice\nemulator-5556\toffline\n"
        self.assertEqual(
            parse_adb_emulators(adb_out),
            [("emulator-5554", "device"), ("emulator-5556", "offline")],
        )
        self.assertEqual(parse_avd_name_output("Example_AVD_1\r\nOK\r\n"), "Example_AVD_1")
        picks = select_android_pool_candidates(
            ["Example_Fold_AVD_2", "Example_AVD_1", "Example_AVD_3"],
            count=2,
            owned_ids={"Example_AVD_3"},
        )
        self.assertEqual(picks, ["Example_AVD_1", "Example_Fold_AVD_2"])

        ps_out = "  2048000  12.5 /path/qemu-system-aarch64 -avd Example_AVD_1 -no-audio\n"
        rss, cpu = parse_qemu_metrics(ps_out, "Example_AVD_1")
        self.assertEqual(rss, 2048000 * 1024)
        self.assertAlmostEqual(cpu, 12.5)

    def test_find_tool_falls_back_to_extra_dirs(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tool = Path(tmp) / "faketool"
            tool.write_text("#!/bin/sh\n", encoding="utf-8")
            tool.chmod(0o755)
            self.assertEqual(
                find_tool("faketool", which=lambda name: None, fallback_dirs=(tmp,)),
                str(tool),
            )
            tool.chmod(0o644)
            self.assertIsNone(
                find_tool("faketool", which=lambda name: None, fallback_dirs=(tmp,))
            )
            self.assertEqual(
                find_tool(
                    "faketool",
                    which=lambda name: "/from/path/faketool",
                    fallback_dirs=(tmp,),
                ),
                "/from/path/faketool",
            )

    def test_ios_adapter_uses_resolved_simslim_path(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = make_cfg(Path(tmp))
            adapter = IOSAdapter(cfg)
            with patch(
                "mobpool.platforms.ios.find_simslim", return_value="/fake/bin/simslim"
            ), patch("mobpool.platforms.ios.shutil.which", return_value="/usr/bin/xcrun"):
                ok, _ = adapter.is_available()
                self.assertTrue(ok)
                self.assertEqual(adapter._simslim_cmd(), "/fake/bin/simslim")
                capable, _ = adapter.slim_capability()
                self.assertTrue(capable)

    def test_android_adapter_uses_fallback_tool_resolution(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = make_cfg(Path(tmp))
            with patch(
                "mobpool.platforms.android.find_tool",
                side_effect=lambda name, **kwargs: f"/fake/{name}",
            ):
                adapter = AndroidAdapter(cfg)
            self.assertEqual(adapter.adb, "/fake/adb")
            self.assertEqual(adapter.avdslim, "/fake/avdslim")
            capable, _ = adapter.slim_capability()
            self.assertTrue(capable)

    def test_ios_slim_device_auto_preserves_boot_state_for_shutdown(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = make_cfg(Path(tmp))
            adapter = IOSAdapter(cfg)
            devices = [
                DeviceInfo("ios", "SIM-OFF", "iPhone 18 Pro", "Shutdown", "27.2"),
                DeviceInfo("ios", "SIM-ON", "iPhone 17", "Booted", "27.2", runtime_id="SIM-ON"),
            ]
            captured_cmds: list[list[str]] = []

            def fake_run(cmd, **kwargs):  # type: ignore[no-untyped-def]
                captured_cmds.append(list(cmd))
                return subprocess.CompletedProcess(cmd, 0, stdout="ok", stderr="")

            with patch.object(adapter, "list_available", return_value=devices), patch(
                "mobpool.platforms.ios.subprocess.run", side_effect=fake_run
            ):
                adapter.slim_device("SIM-OFF")
                adapter.slim_device("SIM-ON")

            self.assertIn("--preserve-boot-state", captured_cmds[0])
            self.assertNotIn("--preserve-boot-state", captured_cmds[1])

    def test_ios_capture_screenshot_reads_jpeg_via_private_temp_file(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            adapter = IOSAdapter(make_cfg(Path(tmp)))
            calls: list[tuple[list[str], dict[str, object]]] = []

            def fake_run(cmd, **kwargs):  # type: ignore[no-untyped-def]
                calls.append((list(cmd), kwargs))
                Path(cmd[-1]).write_bytes(b"\xff\xd8jpeg")
                return subprocess.CompletedProcess(cmd, 0, stdout=b"", stderr=b"")

            with patch("mobpool.platforms.ios.subprocess.run", side_effect=fake_run):
                data, mime = adapter.capture_screenshot("SIM-ON")
            self.assertEqual((data, mime), (b"\xff\xd8jpeg", "image/jpeg"))
            cmd, kwargs = calls[0]
            self.assertEqual(cmd[:6], ["xcrun", "simctl", "io", "SIM-ON", "screenshot", "--type=jpeg"])
            # Never "-": Xcode 27.2 writes a file literally named "-" into the cwd.
            out_path = Path(cmd[-1])
            self.assertTrue(out_path.is_absolute())
            self.assertEqual(out_path.suffix, ".jpg")
            self.assertFalse(out_path.parent.exists(), "temporary frame directory must be removed")
            self.assertEqual(kwargs["timeout"], 5.0)

            failed = subprocess.CompletedProcess([], 1, stdout=b"", stderr=b"Invalid device")
            with patch("mobpool.platforms.ios.subprocess.run", return_value=failed):
                with self.assertRaisesRegex(RuntimeError, "Invalid device"):
                    adapter.capture_screenshot("SIM-GONE")

            # Exit 0 without an image file is still a failure.
            empty = subprocess.CompletedProcess([], 0, stdout=b"", stderr=b"")
            with patch("mobpool.platforms.ios.subprocess.run", return_value=empty):
                with self.assertRaises(RuntimeError):
                    adapter.capture_screenshot("SIM-ON")

    def test_android_capture_screenshot_requires_png_output(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            with patch(
                "mobpool.platforms.android.find_tool",
                side_effect=lambda name, **kwargs: f"/fake/{name}",
            ):
                adapter = AndroidAdapter(make_cfg(Path(tmp)))
            adapter.adb = "/fake/adb"
            png = b"\x89PNG\r\n\x1a\n" + b"data"
            calls: list[list[str]] = []

            def fake_run(cmd, **kwargs):  # type: ignore[no-untyped-def]
                calls.append(list(cmd))
                return subprocess.CompletedProcess(cmd, 0, stdout=png, stderr=b"")

            with patch("mobpool.platforms.android.subprocess.run", side_effect=fake_run):
                data, mime = adapter.capture_screenshot("emulator-5554")
            self.assertEqual((data, mime), (png, "image/png"))
            self.assertEqual(
                calls[0], ["/fake/adb", "-s", "emulator-5554", "exec-out", "screencap", "-p"]
            )

            # adb prints errors on stdout with exit 0 for exec-out; never serve that as an image.
            garbage = subprocess.CompletedProcess([], 0, stdout=b"error: device offline", stderr=b"")
            with patch("mobpool.platforms.android.subprocess.run", return_value=garbage):
                with self.assertRaises(RuntimeError):
                    adapter.capture_screenshot("emulator-5554")

            adapter.adb = None
            with self.assertRaisesRegex(RuntimeError, "adb not found"):
                adapter.capture_screenshot("emulator-5554")

    def test_android_input_commands_never_reach_the_device_shell_unquoted(self) -> None:
        self.assertEqual(
            build_input_commands({"type": "tap", "x": 540, "y": 1200}), ["input tap 540 1200"]
        )
        self.assertEqual(
            build_input_commands(
                {"type": "swipe", "x": 1, "y": 2, "x2": 3, "y2": 4, "duration_ms": 300}
            ),
            ["input swipe 1 2 3 4 300"],
        )
        self.assertEqual(
            build_input_commands({"type": "key", "key": "back"}), ["input keyevent KEYCODE_BACK"]
        )
        # Shell metacharacters stay inside single quotes; spaces become %s.
        self.assertEqual(
            build_input_commands({"type": "text", "text": "a b; $(id) `x` \"q\""}),
            ["input text 'a%sb;%s$(id)%s`x`%s\"q\"'"],
        )
        self.assertEqual(
            build_input_commands({"type": "text", "text": "it's"}),
            ["input text 'it'\\''s'"],
        )
        # A literal "%s" must not turn into a space: it is split in two.
        self.assertEqual(
            build_input_commands({"type": "text", "text": "100%s"}),
            ["input text '100%'", "input text 's'"],
        )
        for bad in (
            {"type": "text", "text": "한글"},
            {"type": "text", "text": "line\nbreak"},
            {"type": "text", "text": ""},
            {"type": "key", "key": "power; reboot"},
            {"type": "tap", "x": "1; reboot", "y": 2},
            {"type": "shell"},
        ):
            with self.assertRaises(ValueError, msg=str(bad)):
                build_input_commands(bad)

    def test_android_swipe_timeout_covers_its_duration(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            with patch(
                "mobpool.platforms.android.find_tool",
                side_effect=lambda name, **kwargs: f"/fake/{name}",
            ):
                adapter = AndroidAdapter(make_cfg(Path(tmp)))
            timeouts: list[object] = []

            def fake_run(cmd, **kwargs):  # type: ignore[no-untyped-def]
                timeouts.append(kwargs.get("timeout"))
                return subprocess.CompletedProcess(cmd, 0, b"", b"")

            with patch("mobpool.platforms.android.subprocess.run", side_effect=fake_run):
                swipe = {"type": "swipe", "x": 1, "y": 2, "x2": 3, "y2": 4}
                adapter.send_input("emulator-5554", {**swipe, "duration_ms": 300})
                adapter.send_input("emulator-5554", {**swipe, "duration_ms": 5000})
            self.assertEqual(timeouts, [5.0, 8.0])

    def test_ios_screen_scale_from_capabilities(self) -> None:
        self.assertEqual(
            parse_screen_scale(
                {"capabilities": {"ScreenDimensionsCapability": {"main-screen-scale": 3}}}
            ),
            3.0,
        )
        # Older device types only describe the scale per display.
        self.assertEqual(
            parse_screen_scale({"capabilities": {"displays": [{"scale": 2.0}, {"scale": 1.0}]}}),
            2.0,
        )
        for bad in (None, {}, {"capabilities": {}}, {"capabilities": {"displays": []}},
                    {"capabilities": {"ScreenDimensionsCapability": {"main-screen-scale": 0}}},
                    {"capabilities": {"ScreenDimensionsCapability": {"main-screen-scale": "x"}}}):
            self.assertIsNone(parse_screen_scale(bad), msg=str(bad))

    def test_ios_axe_commands_use_points_and_stdin_text(self) -> None:
        self.assertEqual(
            build_axe_commands({"type": "tap", "x": 1020, "y": 1275}, 3.0),
            [(["tap", "-x", "340.0", "-y", "425.0"], None)],
        )
        self.assertEqual(
            build_axe_commands({"type": "tap", "x": 751, "y": 1}, 2.0),
            [(["tap", "-x", "375.5", "-y", "0.5"], None)],
        )
        self.assertEqual(
            build_axe_commands(
                {"type": "swipe", "x": 300, "y": 1800, "x2": 300, "y2": 600, "duration_ms": 250}, 3.0
            ),
            [(["swipe", "--start-x", "100.0", "--start-y", "600.0", "--end-x", "100.0",
               "--end-y", "200.0", "--duration", "0.25"], None)],
        )
        self.assertEqual(build_axe_commands({"type": "key", "key": "home"}, 3.0), [(["button", "home"], None)])
        self.assertEqual(build_axe_commands({"type": "key", "key": "enter"}, 3.0), [(["key", "40"], None)])
        self.assertEqual(build_axe_commands({"type": "key", "key": "delete"}, 3.0), [(["key", "42"], None)])
        # Text never becomes an argument, so "--udid x" cannot act as an option.
        self.assertEqual(
            build_axe_commands({"type": "text", "text": "--udid x; $(id)"}, 3.0),
            [(["type", "--stdin"], "--udid x; $(id)")],
        )
        for bad in ({"type": "key", "key": "back"}, {"type": "key", "key": "recents"},
                    {"type": "text", "text": "\ud55c"}, {"type": "text", "text": ""}, {"type": "shell"}):
            with self.assertRaises(ValueError, msg=str(bad)):
                build_axe_commands(bad, 3.0)
        with self.assertRaises(ValueError):
            build_axe_commands({"type": "tap", "x": 1, "y": 1}, 0)

    def test_ios_send_input_runs_axe_with_udid_and_scaled_timeout(self) -> None:
        adapter = IOSAdapter(make_cfg(Path(tempfile.gettempdir()) / "mobpool-unused"))
        calls: list[tuple[list[str], dict[str, object]]] = []

        def fake_run(cmd: list[str], **kwargs: object) -> subprocess.CompletedProcess[bytes]:
            calls.append((cmd, kwargs))
            return subprocess.CompletedProcess(cmd, 0, b"", b"")

        with mock.patch("mobpool.platforms.ios.find_axe", return_value="/fake/axe"), \
                mock.patch.object(adapter, "_screen_scale", return_value=3.0) as scale, \
                mock.patch("mobpool.platforms.ios.subprocess.run", side_effect=fake_run):
            adapter.send_input("UDID-1", {"type": "tap", "x": 30, "y": 60})
            adapter.send_input("UDID-1", {"type": "text", "text": "hi"})
            adapter.send_input(
                "UDID-1",
                {"type": "swipe", "x": 0, "y": 0, "x2": 3, "y2": 3, "duration_ms": 5000},
            )
        scale.assert_called_with("UDID-1")
        self.assertEqual(calls[0][0], ["/fake/axe", "tap", "-x", "10.0", "-y", "20.0", "--udid", "UDID-1"])
        self.assertEqual(calls[0][1]["timeout"], 5.0)
        self.assertEqual(calls[1][0], ["/fake/axe", "type", "--stdin", "--udid", "UDID-1"])
        self.assertEqual(calls[1][1]["input"], b"hi")
        # A 5s swipe must not be killed by the 5s default timeout.
        self.assertEqual(calls[2][1]["timeout"], 8.0)

        failed = subprocess.CompletedProcess([], 1, b"", b"SimulatorKit not found")
        with mock.patch("mobpool.platforms.ios.find_axe", return_value="/fake/axe"), \
                mock.patch.object(adapter, "_screen_scale", return_value=3.0), \
                mock.patch("mobpool.platforms.ios.subprocess.run", return_value=failed):
            with self.assertRaisesRegex(RuntimeError, "SimulatorKit not found"):
                adapter.send_input("UDID-1", {"type": "key", "key": "home"})

        with mock.patch("mobpool.platforms.ios.find_axe", return_value=None):
            self.assertEqual(adapter.input_capability()[0], False)
            with self.assertRaisesRegex(RuntimeError, "not installed"):
                adapter.send_input("UDID-1", {"type": "key", "key": "home"})
        with mock.patch("mobpool.platforms.ios.find_axe", return_value="/fake/axe"):
            self.assertEqual(adapter.input_capability(), (True, "axe"))

    def test_ios_screen_scale_reads_device_type_plist_once(self) -> None:
        import plistlib

        adapter = IOSAdapter(make_cfg(Path(tempfile.gettempdir()) / "mobpool-unused"))
        with tempfile.TemporaryDirectory() as tmp:
            res = Path(tmp) / "X.simdevicetype" / "Contents" / "Resources"
            res.mkdir(parents=True)
            (res / "capabilities.plist").write_bytes(
                plistlib.dumps({"capabilities": {"ScreenDimensionsCapability": {"main-screen-scale": 2}}})
            )
            types = {"devicetypes": [{"identifier": "type.X", "bundlePath": str(Path(tmp) / "X.simdevicetype")}]}
            devices = {"devices": {"rt": [
                {"udid": "UDID-1", "deviceTypeIdentifier": "type.X"},
                {"udid": "UDID-2", "deviceTypeIdentifier": "type.missing"},
            ]}}
            proc = subprocess.CompletedProcess([], 0, json.dumps(types), "")
            with mock.patch.object(adapter, "_simctl_json", return_value=devices) as listed, \
                    mock.patch("mobpool.platforms.ios.subprocess.run", return_value=proc):
                self.assertEqual(adapter._screen_scale("UDID-1"), 2.0)
                self.assertEqual(adapter._screen_scale("UDID-1"), 2.0)
                self.assertEqual(listed.call_count, 1)
                for unknown in ("UDID-2", "UDID-none"):
                    with self.assertRaisesRegex(RuntimeError, "screen scale"):
                        adapter._screen_scale(unknown)

    def test_android_send_input_runs_one_adb_shell_per_command(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            adapter = AndroidAdapter(make_cfg(Path(tmp)))
            adapter.adb = "/fake/adb"
            calls: list[tuple[list[str], dict[str, object]]] = []

            def fake_run(cmd, **kwargs):  # type: ignore[no-untyped-def]
                calls.append((list(cmd), kwargs))
                return subprocess.CompletedProcess(cmd, 0, stdout=b"", stderr=b"")

            with patch("mobpool.platforms.android.subprocess.run", side_effect=fake_run):
                adapter.send_input("emulator-5554", {"type": "text", "text": "a%sb"})
            self.assertEqual(
                [cmd for cmd, _ in calls],
                [
                    ["/fake/adb", "-s", "emulator-5554", "shell", "input text 'a%'"],
                    ["/fake/adb", "-s", "emulator-5554", "shell", "input text 'sb'"],
                ],
            )
            self.assertEqual(calls[0][1]["timeout"], 5.0)

            failed = subprocess.CompletedProcess([], 1, stdout=b"", stderr=b"device offline")
            with patch("mobpool.platforms.android.subprocess.run", return_value=failed):
                with self.assertRaisesRegex(RuntimeError, "device offline"):
                    adapter.send_input("emulator-5554", {"type": "key", "key": "home"})

            adapter.adb = None
            with self.assertRaisesRegex(RuntimeError, "adb not found"):
                adapter.send_input("emulator-5554", {"type": "key", "key": "home"})


if __name__ == "__main__":
    unittest.main()
