"""Choosing a device by OS, form and tags, and per-lease services."""

from __future__ import annotations

from contextlib import redirect_stderr, redirect_stdout
from dataclasses import replace
import io
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest import mock

from mobpool.claims import read_active_claim, write_claim
from mobpool.cli import run_cli
from mobpool.platforms.avd_files import avd_traits
from mobpool.platforms.base import DeviceInfo
from mobpool.platforms.ios import IOSAdapter
from mobpool.queue import new_ticket, remove_ticket, write_ticket
from mobpool.selection import Wanted, load_tags
from mobpool.service import tag_device
from tests.test_acquire import AcquireCase, Adapter
from tests.test_claims import make_cfg


def device(os_key: str = "27.2", form: str = "phone") -> DeviceInfo:
    return DeviceInfo("ios", "SIM", "iPhone", "Shutdown", os_key=os_key, form=form)


class TestWanted(unittest.TestCase):
    def test_versions_match_by_component(self) -> None:
        for wanted, has, fits in (
            ("27", "27.2", True),
            ("27.2", "27.2", True),
            ("27.2", "27.2.iPhone19.4", True),
            ("27.2", "27.20", False),
            ("27.2", "27", False),
            ("2", "27.2", False),
            ("27", "", False),
        ):
            with self.subTest(wanted=wanted, has=has):
                self.assertEqual(Wanted(os=wanted).accepts(device(has), []), fits)

    def test_form_and_every_tag_must_fit(self) -> None:
        self.assertFalse(Wanted(form="tablet").accepts(device(), []))
        self.assertFalse(Wanted(form="phone").accepts(device(form=""), []))
        self.assertTrue(Wanted(tags=("a", "b")).accepts(device(), ["b", "c", "a"]))
        self.assertFalse(Wanted(tags=("a", "b")).accepts(device(), ["a"]))


class TestAvdTraits(unittest.TestCase):
    def traits(self, **config: str) -> tuple[str, str]:
        values = {
            "hw.lcd.width": "1080",
            "hw.lcd.height": "2400",
            "hw.lcd.density": "420",
            "image.sysdir.1": "system-images/android-37.1/google_apis/arm64-v8a/",
            **{key.replace("_", "."): value for key, value in config.items()},
        }
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp) / "Example.avd"
            folder.mkdir()
            text = "".join(f"{key} = {value}\n" for key, value in values.items())
            (folder / "config.ini").write_text(text, encoding="utf-8")
            with mock.patch.dict(os.environ, {"ANDROID_AVD_HOME": tmp}):
                self.assertEqual(avd_traits("Missing"), ("", ""))
                return avd_traits("Example")

    def test_forms(self) -> None:
        self.assertEqual(self.traits(), ("phone", "37.1"))
        self.assertEqual(self.traits(hw_sensor_hinge="yes")[0], "foldable")
        self.assertEqual(
            self.traits(hw_lcd_width="2560", hw_lcd_height="1600", hw_lcd_density="320")[0],
            "tablet",
        )
        self.assertEqual(self.traits(tag_id="android-wear")[0], "")
        self.assertEqual(self.traits(hw_lcd_density="0")[0], "")


class TestAcquireByKind(AcquireCase):
    def setUp(self) -> None:
        super().setUp()
        self.cfg = replace(self.cfg, ios_cap=9, total_cap=9)
        self.pool(3)
        for number, (os_key, form) in enumerate(
            (("26.4", "phone"), ("27.2", "tablet"), ("27.2", "phone")), start=1
        ):
            name = f"SIM-{number}"
            self.ios.devices[name] = replace(self.ios.devices[name], os_key=os_key, form=form)

    def test_boots_the_first_that_fits(self) -> None:
        self.assertEqual(self.acquire(wanted=Wanted(os="27")).data["device_id"], "SIM-2")
        self.assertEqual(
            self.acquire(wanted=Wanted(os="27", form="phone")).data["device_id"], "SIM-3"
        )

    def test_running_device_is_reused_only_if_it_fits(self) -> None:
        self.ios.devices["SIM-1"] = replace(self.ios.devices["SIM-1"], state="Booted")
        result = self.acquire(wanted=Wanted(os="27"), reuse_booted=True)
        self.assertEqual((result.data["device_id"], result.data["reused"]), ("SIM-2", False))
        result = self.acquire(wanted=Wanted(os="26"), reuse_booted=True)
        self.assertEqual((result.data["device_id"], result.data["reused"]), ("SIM-1", True))

    def test_nothing_fits_is_final_even_with_wait(self) -> None:
        result = self.acquire(wanted=Wanted(form="foldable"), wait_sec=60)
        self.assertEqual((result.code, result.data["retryable"]), ("no_match", False))
        self.assertEqual(self.ios.booted, [])

    def test_waiting_for_one_kind_holds_nobody_up(self) -> None:
        write_claim(self.cfg, "SIM-2", "ios", owner="other", session="other")
        self.ios.devices["SIM-2"] = replace(self.ios.devices["SIM-2"], state="Booted")
        with mock.patch(
            "mobpool.service.write_ticket", side_effect=KeyboardInterrupt
        ) as written, self.assertRaises(KeyboardInterrupt):
            self.acquire(wanted=Wanted(form="tablet"), wait_sec=60)
        self.assertFalse(written.call_args.kwargs["blocking"])

    def test_running_device_is_free_to_take_past_a_choosy_waiter(self) -> None:
        cfg = replace(self.cfg, ios_cap=1)
        self.ios.devices["SIM-1"] = replace(self.ios.devices["SIM-1"], state="Booted")
        choosy = new_ticket("ios", "tablet-test", 0, choosy=True)
        write_ticket(cfg, choosy, blocking=True)
        plain = new_ticket("ios", "first", 0)
        write_ticket(cfg, plain, blocking=True)
        with mock.patch("mobpool.service._START_GRACE_SEC", 0):
            self.assertEqual(self.acquire(cfg=cfg, reuse_booted=True).code, "queued")
            remove_ticket(cfg, plain)
            # Nothing may boot before the choosy one, whatever the caps say.
            self.assertEqual(self.acquire().code, "queued")
            result = self.acquire(cfg=cfg, reuse_booted=True)
        self.assertEqual((result.data["device_id"], result.data["reused"]), ("SIM-1", True))

    def test_tags(self) -> None:
        self.assertTrue(tag_device(self.cfg, self.adapters, "SIM-3", ["ci", "pay"], []).ok)
        self.assertEqual(self.acquire(wanted=Wanted(tags=("ci",))).data["device_id"], "SIM-3")
        tag_device(self.cfg, self.adapters, "SIM-3", [], ["ci"])
        self.assertEqual(load_tags(self.cfg), {"SIM-3": ["pay"]})
        self.assertEqual(self.acquire(wanted=Wanted(tags=("ci",))).code, "no_match")
        self.assertEqual(
            tag_device(self.cfg, self.adapters, "GONE", ["ci"], []).code, "unknown_device"
        )

    def test_damaged_tags_are_an_error_not_no_tags(self) -> None:
        (self.cfg.config_dir / "tags.json").write_text("{", encoding="utf-8")
        self.assertEqual(self.acquire(wanted=Wanted(tags=("ci",))).code, "tool_failed")
        self.assertTrue(self.acquire().ok, "a request without tags does not need the file")

    def test_command_line(self) -> None:
        out = io.StringIO()
        with redirect_stdout(out):
            status = run_cli(
                ["acquire", "--os", "27", "--form", "phone", "--json"],
                self.cfg, self.adapters, lambda: 60,
            )
        self.assertEqual((status, json.loads(out.getvalue())["device_id"]), (0, "SIM-3"))
        for bad in (
            ["acquire", "--os", "latest"],
            ["acquire", "--clone-of", "SIM-1", "--tag", "ci"],
            ["tag", "SIM-1"],
            ["tag", "SIM-1", "Not A Tag"],
        ):
            with self.subTest(bad), redirect_stderr(io.StringIO()):
                with self.assertRaises(SystemExit) as raised:
                    run_cli(bad, self.cfg, self.adapters)
                self.assertEqual(raised.exception.code, 2)


class KeepAdapter(Adapter):
    kept: tuple[str, ...] = ()

    def resolve_keep(self, names: tuple[str, ...]) -> tuple[str, ...]:
        if "nonsense" in names:
            raise ValueError("unknown service 'nonsense'")
        return names

    def boot_and_slim(self, device_id: str, keep: tuple[str, ...] = ()) -> str:
        self.kept = keep
        return super().boot_and_slim(device_id)


class TestKeep(AcquireCase):
    def setUp(self) -> None:
        super().setUp()
        self.pool(2)
        self.ios = KeepAdapter("ios", list(self.ios.devices.values()))
        self.adapters["ios"] = self.ios

    def test_reaches_the_boot_and_never_a_running_device(self) -> None:
        self.ios.devices["SIM-1"] = replace(self.ios.devices["SIM-1"], state="Booted")
        result = self.acquire(keep=("photos",), reuse_booted=True)
        self.assertEqual(result.data["device_id"], "SIM-2")
        self.assertEqual(self.ios.kept, ("photos",))

    def test_wrong_name_touches_no_device(self) -> None:
        result = self.acquire(keep=("nonsense",))
        self.assertEqual((result.exit_code, result.code), (2, "invalid_request"))
        self.assertEqual(self.ios.booted, [])
        self.assertIsNone(read_active_claim(self.cfg, "SIM-1"))

    def test_android_refuses_it(self) -> None:
        with redirect_stdout(io.StringIO()):
            status = run_cli(
                ["acquire", "--platform", "android", "--keep", "photos"],
                self.cfg, self.adapters, lambda: 60,
            )
        self.assertEqual(status, 2)


PROFILES = json.dumps(
    [
        {"id": "store", "labels": ["com.apple.apsd"]},
        {"id": "photos", "labels": ["com.apple.photoanalysisd"]},
    ]
)


class TestSimslimCommands(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.cfg = make_cfg(Path(tmp.name))
        self.commands: list[list[str]] = []
        self.version = "0.19.0"
        self.verified = True
        patcher = mock.patch("mobpool.platforms.ios.subprocess.run", self.run_tool)
        patcher.start()
        self.addCleanup(patcher.stop)

    def run_tool(self, cmd: list[str], **_kwargs: object) -> subprocess.CompletedProcess:
        words = cmd[1:]
        self.commands.append(words)
        out = {"version": f"simslim {self.version}", "profiles": PROFILES}.get(words[0], "")
        status = 1 if words[0] == "verify" and not self.verified else 0
        return subprocess.CompletedProcess(cmd, status, out, "")

    def test_names_are_translated_and_checked(self) -> None:
        ios = IOSAdapter(self.cfg)
        names = ("push", "photos", "com.apple.photoanalysisd", "store")
        self.assertEqual(
            ios.resolve_keep(names), ("store", "photos", "com.apple.photoanalysisd")
        )
        for bad in ("fotos", "com.example.unknown"):
            with self.assertRaises(ValueError):
                ios.resolve_keep((bad,))

    def test_keep_lasts_for_one_boot(self) -> None:
        self.verified = False
        ios = IOSAdapter(self.cfg)
        ios.boot_and_slim("SIM", keep=("store", "photos", "com.apple.photoanalysisd"))
        kept = ["--except", "store,web,photos", "--keep", "com.apple.photoanalysisd"]
        self.assertEqual(self.commands[1:], [["verify", "SIM", *kept], ["on", "SIM", *kept]])
        self.commands.clear()
        ios.boot_and_slim("SIM")
        usual = ["--except", "store,web"]
        self.assertEqual(self.commands[1:], [["verify", "SIM", *usual], ["on", "SIM", *usual]])

    def test_auto_mode_is_one_command_and_needs_a_new_simslim(self) -> None:
        ios = IOSAdapter(replace(self.cfg, ios_slim_mode="auto"))
        self.assertIsNone(ios.boot_refusal())
        self.commands.clear()
        ios.boot_and_slim("SIM")
        self.assertEqual(self.commands, [["auto", "SIM", "--except", "store,web"]])
        self.version = "0.16.0"
        self.assertIn("found 0.16.0", ios.boot_refusal() or "")
        self.assertIsNone(IOSAdapter(self.cfg).boot_refusal())


if __name__ == "__main__":
    unittest.main()
