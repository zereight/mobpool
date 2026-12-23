"""Reserving, booting, reusing and waiting for a device (`mobpool acquire`)."""

from __future__ import annotations

from dataclasses import replace
import argparse
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

from mobpool.claims import (
    STATE_BOOTING,
    claim_path,
    prune_expired_claims,
    read_active_claim,
    renew_claim,
    resolve_owner,
    write_claim,
)
from mobpool.cli import parse_duration
from mobpool.events import EVENT_ACQUIRE, append_event, read_events
from mobpool.platforms.android import AndroidAdapter
from mobpool.platforms.base import DeviceInfo, DeviceListError
from mobpool.platforms.ios import IOSAdapter
from mobpool.pool_store import save_pools
from mobpool.procs import current_boot_session, process_start_time
from mobpool.service import acquire_device, release_device, renew_device, slim_device
from mobpool.stale import collect_stale
from tests.test_claims import make_cfg
from tests.test_cli import FakeAdapter

DEAD_PID = 99_999_999


class Adapter(FakeAdapter):
    """FakeAdapter with scripted boots and the optional safety checks."""

    def __init__(self, platform: str, devices: list[DeviceInfo]) -> None:
        super().__init__(platform, devices)
        self.boot_errors: dict[str, BaseException] = {}
        self.boot_hook = lambda device_id: None
        self.booted: list[str] = []
        self.app_state: bool | None = False
        self.started: float | None = None
        self.ready = True

    def boot_and_slim(self, device_id: str) -> str:
        self.booted.append(device_id)
        target = super().boot_and_slim(device_id)
        self.boot_hook(device_id)
        if device_id in self.boot_errors:
            raise self.boot_errors[device_id]
        return target

    def app_running_state(self, _device_id: str) -> bool | None:
        return self.app_state

    def started_at(self, _device_id: str) -> float | None:
        return self.started

    def is_ready(self, _device_id: str) -> bool:
        return self.ready


class AcquireCase(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.cfg = make_cfg(self.root)

    def pool(self, count: int = 1, state: str = "Shutdown") -> Adapter:
        ids = [f"SIM-{n}" for n in range(1, count + 1)]
        self.ios = Adapter(
            "ios", [DeviceInfo("ios", i, f"iPhone {i}", state, "27.2") for i in ids]
        )
        self.adapters = {"ios": self.ios, "android": Adapter("android", [])}
        save_pools(self.cfg, {"ios": ids, "android": []})
        return self.ios

    def acquire(self, **kwargs):
        cfg = kwargs.pop("cfg", self.cfg)
        owner = kwargs.pop("owner", "me")
        free = kwargs.pop("free", 60)
        return acquire_device(
            cfg, self.adapters, "ios", 600, owner, lambda: free, **kwargs
        )

    def events(self, name: str) -> list[dict]:
        return [e for e in read_events(self.cfg) if e["event"] == name]


class TestBootFailures(AcquireCase):
    def test_next_device_is_tried_and_failed_one_is_switched_off(self) -> None:
        ios = self.pool(2)
        ios.boot_errors["SIM-1"] = subprocess.TimeoutExpired("simslim boot", 120)
        result = self.acquire()
        self.assertTrue(result.ok, result.message)
        self.assertEqual(result.data["device_id"], "SIM-2")
        # Shut down only: apps and keychain are never touched by a cleanup.
        self.assertEqual(ios.released, [("SIM-1", True)])
        self.assertIsNone(read_active_claim(self.cfg, "SIM-1"))
        self.assertTrue(self.events("boot_fail")[0]["stopped"])

    def test_gives_up_after_three_devices(self) -> None:
        ios = self.pool(5)
        for device_id in ios.devices:
            ios.boot_errors[device_id] = RuntimeError(f"broken {device_id}")
        result = self.acquire(wait_sec=30)
        self.assertFalse(result.ok)
        self.assertEqual(ios.booted, ["SIM-1", "SIM-2", "SIM-3"])
        self.assertIn("broken SIM-3", result.message)

    def test_interrupt_cleans_up_and_propagates(self) -> None:
        ios = self.pool()
        ios.boot_errors["SIM-1"] = KeyboardInterrupt()
        with self.assertRaises(KeyboardInterrupt):
            self.acquire()
        self.assertEqual(ios.released, [("SIM-1", True)])
        self.assertIsNone(read_active_claim(self.cfg, "SIM-1"))

    def test_device_taken_over_during_boot_is_left_alone(self) -> None:
        for error in (None, RuntimeError("late failure")):
            with self.subTest(error=error):
                ios = self.pool()
                if error:
                    ios.boot_errors["SIM-1"] = error
                ios.boot_hook = lambda d: write_claim(self.cfg, d, "ios", owner="thief")
                result = self.acquire()
                self.assertFalse(result.ok)
                self.assertEqual(ios.released, [])
                claim = read_active_claim(self.cfg, "SIM-1")
                assert claim is not None
                self.assertEqual(claim.owner, "thief")
                claim_path(self.cfg, "SIM-1").unlink()


class TestBootingReservation(AcquireCase):
    def test_reservation_is_visible_and_protected_while_booting(self) -> None:
        ios = self.pool()
        seen: dict[str, object] = {}

        def _during_boot(device_id: str) -> None:
            claim = read_active_claim(self.cfg, device_id)
            assert claim is not None
            seen["state"] = claim.state
            seen["lock_free"] = not self.cfg.lock_dir.exists()
            seen["renew"] = renew_device(self.cfg, self.adapters, device_id, None)
            seen["release"] = release_device(
                self.cfg, self.adapters, device_id, False, False
            )
            seen["slim"] = slim_device(self.cfg, self.adapters, device_id)

        ios.boot_hook = _during_boot
        result = self.acquire()
        self.assertTrue(result.ok, result.message)
        self.assertEqual(seen["state"], STATE_BOOTING)
        self.assertTrue(seen["lock_free"])
        for command in ("renew", "release", "slim"):
            self.assertEqual(seen[command].data["code"], "booting", command)  # type: ignore[attr-defined]
        claim = read_active_claim(self.cfg, "SIM-1")
        assert claim is not None
        self.assertEqual((claim.state, claim.ttl_sec), ("active", 600))

    def test_booting_device_counts_once_towards_the_cap(self) -> None:
        ios = self.pool(3)
        cfg = replace(self.cfg, starts_at_once=4)
        write_claim(cfg, "SIM-1", "ios", owner="other", state=STATE_BOOTING)
        self.assertTrue(self.acquire(cfg=cfg).ok)
        blocked = self.acquire(cfg=cfg)
        self.assertEqual(blocked.data["code"], "no_capacity")
        self.assertIn("2/2", blocked.message)
        # The same device showing up as booted must not count twice.
        ios.devices["SIM-1"] = replace(ios.devices["SIM-1"], state="Booted")
        self.assertIn("2/2", self.acquire(cfg=cfg).message)

    def test_starts_at_once(self) -> None:
        self.pool(2)
        write_claim(self.cfg, "SIM-1", "ios", owner="other", state=STATE_BOOTING)
        with mock.patch("mobpool.service._START_GRACE_SEC", 0):
            blocked = self.acquire()
        self.assertEqual(blocked.data["code"], "starting")
        allowed = self.acquire(cfg=replace(self.cfg, starts_at_once=2))
        self.assertTrue(allowed.ok, allowed.message)

    def test_reservation_of_a_dead_process_ends_at_once(self) -> None:
        self.pool()
        write_claim(self.cfg, "SIM-1", "ios", owner="other", state=STATE_BOOTING)
        path = claim_path(self.cfg, "SIM-1")
        data = json.loads(path.read_text(encoding="utf-8"))
        path.write_text(json.dumps({**data, "booting_pid": DEAD_PID}), encoding="utf-8")
        self.assertIsNone(read_active_claim(self.cfg, "SIM-1"))
        self.assertTrue(self.acquire().ok)

    def test_lease_from_before_a_restart_ends(self) -> None:
        with mock.patch("mobpool.claims.current_boot_session", return_value="first"):
            write_claim(self.cfg, "SIM-1", "ios", owner="me")
        with mock.patch("mobpool.claims.current_boot_session", return_value="later"):
            self.assertIsNone(read_active_claim(self.cfg, "SIM-1"))
        with mock.patch("mobpool.claims.current_boot_session", return_value=""):
            self.assertIsNotNone(read_active_claim(self.cfg, "SIM-1"))

    def test_prune_keeps_a_lease_renewed_meanwhile(self) -> None:
        now = time.time()
        write_claim(self.cfg, "SIM-1", "ios", ttl_sec=60, now=now - 100)
        from mobpool import claims

        real_lock = claims.state_lock

        def _renew_first(*args, **kwargs):
            renew_claim(self.cfg, "SIM-1", ttl_sec=600, now=now - 50)
            return real_lock(*args, **kwargs)

        with mock.patch("mobpool.claims.state_lock", _renew_first):
            self.assertEqual(prune_expired_claims(self.cfg, now=now), 0)
        self.assertIsNotNone(read_active_claim(self.cfg, "SIM-1"))


class TestWaiting(AcquireCase):
    def test_wait_gets_a_device_released_meanwhile(self) -> None:
        self.pool()
        self.assertTrue(self.acquire(owner="first").ok)
        self.assertFalse(self.acquire(owner="second").ok)
        timer = threading.Timer(
            0.3, release_device, (self.cfg, self.adapters, "SIM-1", True, True)
        )
        timer.start()
        self.addCleanup(timer.join)
        lines: list[str] = []
        with mock.patch("mobpool.service._WAIT_POLL_SEC", 0.05):
            result = self.acquire(owner="second", wait_sec=10, on_log=lines.append)
        self.assertTrue(result.ok, result.message)
        self.assertEqual(sum(line.startswith("WAIT") for line in lines), 1)

    def test_wait_runs_out_and_never_waits_for_a_missing_pool(self) -> None:
        self.pool(state="Shutdown")
        with mock.patch("mobpool.service._WAIT_POLL_SEC", 0.05):
            low = self.acquire(free=5, wait_sec=0.2)
        self.assertEqual(low.data["code"], "no_capacity")
        save_pools(self.cfg, {"ios": [], "android": []})
        begun = time.monotonic()
        self.assertFalse(self.acquire(wait_sec=30).ok)
        self.assertLess(time.monotonic() - begun, 5)

    def test_duration_format(self) -> None:
        self.assertEqual(
            [parse_duration(t) for t in ("90", "90s", "5m", "1h", "7d")],
            [90, 90, 300, 3600, 604800],
        )
        for bad in ("", "-5", "5 m", "1w"):
            with self.assertRaises(argparse.ArgumentTypeError):
                parse_duration(bad)


class DeadSessionCase(AcquireCase):
    """One running pool device whose last lease may be long over."""

    def setUp(self) -> None:
        super().setUp()
        self.pool(state="Booted")
        self.now = time.time()
        self.ios.started = self.now - 9000

    def lease_event(self, pid: int = DEAD_PID, **fields) -> None:
        append_event(
            self.cfg,
            EVENT_ACQUIRE,
            device_id="SIM-1",
            platform="ios",
            owner="gone",
            **{
                "expires_at": self.now - 7200,
                "ancestors": [{"pid": pid, "start_time": self.start_of(pid), "command": "/bin/agent"}],
                "boot_session": current_boot_session(),
                **fields,
            },
        )

    def start_of(self, pid: int) -> float:
        from mobpool.procs import read_process_table

        row = read_process_table().get(pid)
        return row.start_time if row else 1.0


class TestReuse(DeadSessionCase):
    def test_device_of_a_dead_session_is_taken_back_even_at_the_cap(self) -> None:
        self.lease_event()
        cfg = replace(self.cfg, ios_cap=1, total_cap=1)
        result = self.acquire(cfg=cfg, free=5)
        self.assertTrue(result.ok, result.message)
        self.assertTrue(result.data["reused"])
        self.assertEqual(self.ios.booted, [])
        claim = read_active_claim(self.cfg, "SIM-1")
        assert claim is not None
        self.assertEqual(claim.owner, "me")

    def refused(self, text: str, **kwargs) -> None:
        result = self.acquire(**kwargs)
        self.assertFalse(result.ok, result.message)
        self.assertIn(text, result.message)
        self.assertIsNone(read_active_claim(self.cfg, "SIM-1"))

    def test_devices_that_may_be_in_use_are_never_taken(self) -> None:
        self.lease_event()
        for explicit in (False, True):
            with self.subTest(explicit=explicit):
                self.ios.app_state = True
                self.refused("in use by app:", reuse_booted=explicit)
                self.ios.app_state = None
                self.refused("could not check the target app", reuse_booted=explicit)
                self.ios.app_state = False
                self.ios.ready = False
                self.refused("not responding", reuse_booted=explicit)
                self.ios.ready = True
                owner = self.cfg.rb_claims_dir / "SIM-1" / "owner"
                owner.parent.mkdir(parents=True, exist_ok=True)
                owner.write_text(str(self.root), encoding="utf-8")
                self.refused("in use by rb:", reuse_booted=explicit)
                owner.unlink()
                with mock.patch("mobpool.stale.read_process_table", return_value={}):
                    self.refused("process list", reuse_booted=explicit)

    def test_live_session_keeps_its_device(self) -> None:
        self.lease_event(pid=os.getpid())
        self.refused("ancestor alive")
        self.refused("still alive", reuse_booted=True)

    def test_unknown_origin_needs_the_explicit_flag(self) -> None:
        self.refused("no history")
        self.assertTrue(self.acquire(reuse_booted=True).ok)

    def test_device_started_again_by_someone_else_is_not_taken(self) -> None:
        self.lease_event()
        self.ios.started = self.now + 60
        self.refused("started again outside mobpool")
        self.ios.started = None
        self.refused("could not tell who started it")

    def test_device_running_after_a_mac_restart_is_not_taken(self) -> None:
        self.lease_event(boot_session="an-earlier-boot")
        with mock.patch("mobpool.stale.current_boot_session", return_value="now"):
            self.refused("Mac restarted")
            self.assertEqual(
                collect_stale(self.cfg, self.adapters)[0].reason_code, "mac restarted"
            )

    def test_boot_left_behind_by_a_killed_process_is_taken_back(self) -> None:
        append_event(
            self.cfg,
            "boot_start",
            device_id="SIM-1",
            platform="ios",
            owner="gone",
            expires_at=self.now - 7200,
            ancestors=[{"pid": DEAD_PID, "start_time": 1.0, "command": "/bin/agent"}],
            boot_session=current_boot_session(),
        )
        self.assertTrue(self.acquire().ok)

    def test_unreadable_lease_means_unknown_owner(self) -> None:
        self.lease_event()
        path = claim_path(self.cfg, "SIM-1")
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("{broken", encoding="utf-8")
        owner = resolve_owner(self.cfg, "SIM-1")
        assert owner is not None
        self.assertFalse(owner.is_self)
        self.refused("unreadable lease", reuse_booted=True)


class TestAdapters(AcquireCase):
    def done(self, stdout: str = "", returncode: int = 0) -> subprocess.CompletedProcess:
        return subprocess.CompletedProcess([], returncode, stdout, "")

    def android(self) -> AndroidAdapter:
        with mock.patch(
            "mobpool.platforms.android.find_tool", side_effect=lambda name, **_: f"/fake/{name}"
        ):
            return AndroidAdapter(self.cfg)

    def test_failed_listing_stops_acquire_instead_of_reading_as_idle(self) -> None:
        with mock.patch(
            "mobpool.platforms.ios.subprocess.run",
            side_effect=subprocess.TimeoutExpired("simctl", 25),
        ), self.assertRaises(DeviceListError):
            IOSAdapter(self.cfg).list_available_strict()
        with mock.patch(
            "mobpool.platforms.android.subprocess.run", return_value=self.done(returncode=1)
        ), self.assertRaises(DeviceListError):
            self.android().list_available_strict()
        ios = self.pool()
        ios.list_available_strict = mock.Mock(side_effect=DeviceListError("no answer"))  # type: ignore[attr-defined]
        result = self.acquire(wait_sec=30)
        self.assertIn("no answer", result.message)
        self.assertEqual(ios.booted, [])

    def test_app_state_tells_stopped_from_unknown(self) -> None:
        android = self.android()
        for output, expected in (("done\n", False), ("4242\ndone\n", True), ("", None)):
            with mock.patch(
                "mobpool.platforms.android.subprocess.run", return_value=self.done(output)
            ):
                self.assertIs(android.app_running_state("emulator-5554"), expected)
        with mock.patch(
            "mobpool.platforms.ios.subprocess.run", return_value=self.done(returncode=1)
        ):
            self.assertIsNone(IOSAdapter(self.cfg).app_running_state("SIM-1"))

    def test_android_boot_timeout_stops_the_emulator_it_started(self) -> None:
        android = self.android()
        child = subprocess.Popen(
            [sys.executable, "-c", "import time; time.sleep(60)"], start_new_session=True
        )
        self.addCleanup(child.wait)
        with mock.patch.object(android, "_booted_serial_map", return_value={}), mock.patch(
            "mobpool.platforms.android.subprocess.Popen", return_value=child
        ), mock.patch("mobpool.platforms.android.time.sleep"):
            with self.assertRaisesRegex(RuntimeError, "Timed out"):
                android.boot_and_slim("Example_AVD_1", timeout_sec=0.2)
        self.assertIsNotNone(child.poll())

    def test_process_start_time_matches_full_command(self) -> None:
        listing = "01:40 /x/qemu-system-aarch64 -avd Pixel_9 -no-audio\n10:00 /x/other Pixel_9\n"
        run = mock.Mock(return_value=self.done(listing))
        with mock.patch(
            "mobpool.platforms.android.process_start_time",
            side_effect=lambda matches: process_start_time(matches, run),
        ):
            started = self.android().started_at("Pixel_9")
            self.assertIsNone(self.android().started_at("Pixel"))
        assert started is not None
        self.assertAlmostEqual(time.time() - started, 100, delta=3)


if __name__ == "__main__":
    unittest.main()
