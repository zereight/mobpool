"""Room on the Mac, waiting order, drain, stale --apply and `mobpool run`."""

from __future__ import annotations

from contextlib import redirect_stderr, redirect_stdout
from dataclasses import replace
import io
import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import threading
import time
import unittest
from unittest import mock

from mobpool.claims import read_active_claim, write_claim
from mobpool.cli import run_cli
from mobpool.config import load_config
from mobpool.drain import clear_drain, drain_reason, set_drain
from mobpool.host import GB, HostRoom, read_host_room, room_reasons
from mobpool.queue import new_ticket, waiting, waiting_before, write_ticket
from mobpool.runner import RUN_FAILED, run_with_device
from mobpool.stale import collect_stale
from mobpool.service import reclaim_stale
from tests.test_acquire import DEAD_PID, AcquireCase, DeadSessionCase

ROOT = Path(__file__).resolve().parents[1]


class TestRoom(AcquireCase):
    def reasons(self, room: HostRoom, counts=None, **settings) -> list[str]:
        cfg = replace(self.cfg, **settings)
        return room_reasons(cfg, room, "ios", counts or {"ios": 0, "android": 0})

    def test_pressure_and_disk(self) -> None:
        warning = HostRoom(pressure=2)
        self.assertIn("warning", self.reasons(warning, pressure_block="warning")[0])
        self.assertEqual(self.reasons(warning, pressure_block="critical"), [])
        self.assertTrue(self.reasons(HostRoom(pressure=4), pressure_block="critical"))
        self.assertEqual(self.reasons(HostRoom(pressure=4), pressure_block="off"), [])
        self.assertTrue(self.reasons(HostRoom(free_disk_bytes=3 * GB), min_free_disk_gb=4))
        self.assertEqual(self.reasons(HostRoom(free_disk_bytes=4 * GB), min_free_disk_gb=4), [])
        # A system that says nothing blocks nothing.
        self.assertEqual(
            self.reasons(HostRoom(), pressure_block="warning", reserve_memory_gb=8), []
        )

    def test_memory_budget_counts_running_devices(self) -> None:
        room = HostRoom(total_memory_bytes=20 * GB)
        limits = {"reserve_memory_gb": 10, "ios_device_gb": 3.0, "android_device_gb": 4.0}
        self.assertEqual(self.reasons(room, {"ios": 1, "android": 1}, **limits), [])
        self.assertIn("10 GB", self.reasons(room, {"ios": 1, "android": 2}, **limits)[0])
        self.assertEqual(self.reasons(room, {"ios": 9, "android": 9}), [])

    def test_blocks_acquire_and_preflight(self) -> None:
        self.pool()
        cfg = replace(self.cfg, pressure_block="warning")
        with mock.patch("mobpool.service.read_host_room", return_value=HostRoom(pressure=4)):
            result = self.acquire(cfg=cfg)
            self.assertEqual((result.code, result.data["retryable"]), ("no_capacity", True))
            with redirect_stdout(io.StringIO()) as out:
                self.assertEqual(run_cli(["preflight"], cfg, self.adapters, lambda: 60), 1)
        self.assertIn("memory pressure: critical", out.getvalue())
        self.assertIsNotNone(read_host_room().free_disk_bytes)

    def test_settings(self) -> None:
        env = {
            "MOBPOOL_CONFIG_DIR": str(self.root),
            "MOBPOOL_PRESSURE_BLOCK": "loud",
            "MOBPOOL_IOS_DEVICE_GB": "1.5",
            "MOBPOOL_ANDROID_DEVICE_GB": "-2",
        }
        err = io.StringIO()
        with mock.patch.dict(os.environ, env, clear=True), redirect_stderr(err):
            cfg = load_config()
        self.assertEqual(
            (cfg.pressure_block, cfg.ios_device_gb, cfg.android_device_gb), ("warning", 1.5, 4.0)
        )
        self.assertEqual(err.getvalue().count("ignoring invalid"), 2)


class TestQueue(AcquireCase):
    def ticket(self, owner: str, priority: int = 0, age: float = 0, **fields):
        made = new_ticket("ios", owner, priority)
        made = replace(made, since=made.since - age, **fields)
        write_ticket(self.cfg, made, blocking=True)
        return made

    def test_priority_then_age(self) -> None:
        self.ticket("late")
        self.ticket("early", age=30)
        self.ticket("urgent", priority=50)
        # Two full minutes of waiting almost make up for a priority of -160.
        self.ticket("patient", priority=-160, age=125)
        self.assertEqual(
            [item.owner for item in waiting(self.cfg, "ios")],
            ["urgent", "patient", "early", "late"],
        )
        self.assertEqual(waiting(self.cfg, "android"), [])

    def test_dead_waiters_and_own_limits_hold_nobody_up(self) -> None:
        mine = new_ticket("ios", "me", 0)
        self.ticket("dead", age=60, pid=DEAD_PID)
        self.assertEqual(waiting_before(self.cfg, mine), [])
        capped = self.ticket("capped", age=60)
        self.assertEqual(len(waiting_before(self.cfg, mine)), 1)
        write_ticket(self.cfg, capped, blocking=False)
        self.assertEqual(waiting_before(self.cfg, mine), [])

    def test_newcomer_does_not_pass_a_waiting_request(self) -> None:
        self.pool()
        waiter = self.ticket("first", age=5)
        with mock.patch("mobpool.service._START_GRACE_SEC", 0):
            blocked = self.acquire()
            self.assertEqual(blocked.code, "queued")
            self.assertIn("first", blocked.message)
            self.assertTrue(self.acquire(priority=10).ok)
        self.assertEqual([t.ticket_id for t in waiting(self.cfg)], [waiter.ticket_id])

    def test_ticket_is_gone_after_success_failure_and_interrupt(self) -> None:
        self.pool()
        with mock.patch("mobpool.service._WAIT_POLL_SEC", 0.05):
            self.assertFalse(self.acquire(free=1, wait_sec=0.2).ok)
            self.assertEqual(waiting(self.cfg), [])
            with mock.patch("mobpool.service.time.sleep", side_effect=KeyboardInterrupt):
                with self.assertRaises(KeyboardInterrupt):
                    self.acquire(free=1, wait_sec=5)
        self.assertEqual(waiting(self.cfg), [])

    def test_owner_cap(self) -> None:
        self.pool(3)
        cfg = replace(self.cfg, owner_cap=1, ios_cap=3, total_cap=3, session="one")
        self.assertTrue(self.acquire(cfg=cfg).ok)
        self.assertEqual(self.acquire(cfg=cfg).code, "owner_limit")
        with mock.patch.dict(os.environ, {"MOBPOOL_SESSION": ""}):
            self.assertTrue(self.acquire(cfg=replace(cfg, session="two")).ok)


class TestDrain(AcquireCase):
    def cli(self, *args: str) -> tuple[int, str]:
        out = io.StringIO()
        with redirect_stdout(out), redirect_stderr(io.StringIO()):
            return run_cli(list(args), self.cfg, self.adapters, lambda: 60), out.getvalue()

    def test_stops_new_leases_only(self) -> None:
        self.pool(2)
        self.assertEqual(self.cli("acquire")[0], 0)
        self.assertEqual(self.cli("drain", "--reason", "Xcode update")[0], 0)
        self.assertEqual(self.acquire().code, "draining")
        self.assertIn("Xcode update", self.cli("audit")[1])
        self.assertEqual(self.cli("preflight")[0], 1)
        self.assertEqual(self.cli("renew", "SIM-1")[0], 0)
        self.assertEqual(self.cli("release", "SIM-1")[0], 0)
        self.assertEqual(self.cli("resume")[0], 0)
        self.assertTrue(self.acquire().ok)
        self.assertFalse(clear_drain(self.cfg))

    def test_damaged_file_still_drains(self) -> None:
        set_drain(self.cfg, "x")
        (self.cfg.config_dir / "drain.json").write_text("{", encoding="utf-8")
        self.assertIsNotNone(drain_reason(self.cfg))


class TestStaleApply(DeadSessionCase):
    """Runs on the same dead-session device as the reuse tests."""

    def apply(self, clean: bool = False) -> list[dict]:
        rows = collect_stale(self.cfg, self.adapters)
        return reclaim_stale(self.cfg, self.adapters, rows, clean=clean)

    def test_shuts_down_and_keeps_apps(self) -> None:
        self.lease_event()
        self.assertTrue(self.apply()[0]["ok"])
        self.assertEqual(self.ios.released, [("SIM-1", True)])
        self.assertIsNone(read_active_claim(self.cfg, "SIM-1"))
        self.assertEqual(self.apply(), [])

    def test_clean_is_a_choice(self) -> None:
        self.lease_event()
        self.apply(clean=True)
        self.assertEqual(self.ios.released, [("SIM-1", False)])
        with redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
            run_cli(["stale", "--clean"], self.cfg, self.adapters)

    def test_judges_again_before_acting(self) -> None:
        self.lease_event()
        rows = collect_stale(self.cfg, self.adapters)
        for change in ("leased", "app", "restarted"):
            with self.subTest(change=change):
                self.ios.app_state = change == "app"
                self.ios.started = self.now + (60 if change == "restarted" else -9000)
                if change == "leased":
                    write_claim(self.cfg, "SIM-1", "ios", owner="new")
                outcome = reclaim_stale(self.cfg, self.adapters, rows)[0]
                self.assertFalse(outcome["ok"])
                self.assertEqual(self.ios.released, [])
                if change == "leased":
                    os.unlink(self.cfg.claims_dir / "SIM-1.json")

    def test_plain_stale_changes_nothing(self) -> None:
        self.lease_event()
        with redirect_stdout(io.StringIO()) as out:
            self.assertEqual(run_cli(["stale"], self.cfg, self.adapters), 0)
        self.assertEqual(self.ios.released, [])
        self.assertIn("--apply", out.getvalue())


class TestRun(AcquireCase):
    def run_it(self, code: str, **kwargs) -> int:
        self.warnings: list[str] = []
        lease = self.acquire()
        self.assertTrue(lease.ok, lease.message)
        return run_with_device(
            self.cfg,
            self.adapters,
            lease,
            [sys.executable, "-c", code],
            allow_sleep=True,
            warn=self.warnings.append,
            **kwargs,
        )

    def test_command_sees_its_device_and_status_is_passed_on(self) -> None:
        ios = self.pool()
        out = self.root / "env.json"
        code = (
            "import json,os,sys; json.dump(dict(os.environ), open(%r,'w')); sys.exit(7)" % str(out)
        )
        self.assertEqual(self.run_it(code), 7)
        env = json.loads(out.read_text(encoding="utf-8"))
        self.assertEqual((env["MOBPOOL_DEVICE_ID"], env["MOBPOOL_PLATFORM"]), ("SIM-1", "ios"))
        self.assertEqual(ios.released, [("SIM-1", False)])
        self.assertIsNone(read_active_claim(self.cfg, "SIM-1"))

    def test_lease_is_renewed_while_running(self) -> None:
        self.pool()
        self.assertEqual(self.run_it("import time; time.sleep(0.5)", beat_sec=0.1), 0)
        self.assertGreaterEqual(len(self.events("renew")), 2)

    def test_lost_lease_stops_the_command_and_spares_the_device(self) -> None:
        ios = self.pool()
        timer = threading.Timer(
            0.3, lambda: write_claim(self.cfg, "SIM-1", "ios", owner="thief")
        )
        timer.start()
        self.addCleanup(timer.join)
        begun = time.monotonic()
        self.assertEqual(self.run_it("import time; time.sleep(30)", beat_sec=0.1), RUN_FAILED)
        self.assertLess(time.monotonic() - begun, 15)
        self.assertEqual(ios.released, [])
        claim = read_active_claim(self.cfg, "SIM-1")
        assert claim is not None
        self.assertEqual(claim.owner, "thief")

    def test_missing_program_and_no_device_release_nothing_twice(self) -> None:
        ios = self.pool()
        with redirect_stderr(io.StringIO()), redirect_stdout(io.StringIO()):
            missing = ["run", "--", "/no/such/program"]
            self.assertEqual(run_cli(missing, self.cfg, self.adapters, lambda: 60), RUN_FAILED)
            self.assertEqual(len(ios.released), 1)
            self.assertEqual(run_cli(missing, self.cfg, self.adapters, lambda: 1), RUN_FAILED)
            self.assertEqual(len(ios.released), 1)
            with self.assertRaises(SystemExit):
                run_cli(["run", "--platform", "ios"], self.cfg, self.adapters)

    def test_sigterm_reaches_the_command_and_the_device_is_released(self) -> None:
        script = f"""
import sys
sys.path[:0] = [{str(ROOT / 'src')!r}, {str(ROOT)!r}]
from pathlib import Path
from mobpool.cli import run_cli
from mobpool.platforms.base import DeviceInfo
from mobpool.pool_store import save_pools
from tests.test_acquire import Adapter
from tests.test_claims import make_cfg
cfg = make_cfg(Path({str(self.root)!r}))
save_pools(cfg, {{"ios": ["SIM-1"], "android": []}})
ios = Adapter("ios", [DeviceInfo("ios", "SIM-1", "iPhone", "Shutdown", "27.2")])
child = "import time; print('up', flush=True); time.sleep(60)"
rc = run_cli(["run", "--allow-sleep", "--", sys.executable, "-c", child], cfg, {{"ios": ios, "android": Adapter("android", [])}}, lambda: 60)
print("released", ios.released, flush=True)
sys.exit(rc)
"""
        proc = subprocess.Popen(
            [sys.executable, "-c", script], stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True
        )
        assert proc.stdout is not None
        self.assertEqual(proc.stdout.readline().strip(), "up")
        proc.send_signal(signal.SIGTERM)
        out, err = proc.communicate(timeout=30)
        self.assertEqual(proc.returncode, 128 + signal.SIGTERM, err)
        self.assertIn("released [('SIM-1', False)]", out)


if __name__ == "__main__":
    unittest.main()
