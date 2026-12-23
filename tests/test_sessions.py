"""Who holds a lease, and what programs read from each command."""

from __future__ import annotations

from contextlib import redirect_stderr, redirect_stdout
from dataclasses import replace
import io
import json
import os
import subprocess
import sys
import threading
import unittest
from unittest import mock

from mobpool.claims import (
    lease_ttl,
    read_active_claim,
    renew_claim,
    resolve_owner,
    write_claim,
)
from mobpool.cli import run_cli
from mobpool.config import detect_session
from mobpool.platforms.base import DeviceListError
from mobpool.procs import AncestorProcess, capture_ancestors, read_process_table
from mobpool.service import collect_audit, release_device, renew_device
from tests.test_acquire import DEAD_PID, AcquireCase


class TestLeaseHolder(AcquireCase):
    """Every case runs in the same workspace, which used to be enough."""

    def setUp(self) -> None:
        super().setUp()
        self.cfg = replace(self.cfg, owner_label="")
        patcher = mock.patch.dict(os.environ)
        patcher.start()
        self.addCleanup(patcher.stop)
        os.environ.pop("MOBPOOL_SESSION", None)

    def is_self(self, theirs: str, mine: str, ancestors=(), **labels) -> bool:
        write_claim(
            replace(self.cfg, owner_label=labels.get("their_label", "")),
            "SIM-1",
            "ios",
            owner="task",
            session=theirs,
            ancestors=ancestors,
        )
        owner = resolve_owner(
            replace(self.cfg, session=mine, owner_label=labels.get("my_label", "")), "SIM-1"
        )
        assert owner is not None
        return owner.is_self

    def test_explicit_sessions_decide(self) -> None:
        self.assertTrue(self.is_self("one", "one"))
        self.assertFalse(self.is_self("one", "two"))
        # The same MOBPOOL_OWNER does not make two named sessions one.
        self.assertFalse(self.is_self("one", "two", my_label="task"))

    def test_same_session_from_another_folder(self) -> None:
        write_claim(self.cfg, "SIM-1", "ios", session="one")
        elsewhere = replace(self.cfg, session="one", workspace=self.root / "elsewhere")
        owner = resolve_owner(elsewhere, "SIM-1")
        assert owner is not None
        self.assertTrue(owner.is_self)

    def test_detected_session_blocks_only_while_the_other_one_runs(self) -> None:
        other = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
        self.addCleanup(other.wait)
        self.addCleanup(other.kill)
        row = read_process_table()[other.pid]
        running = (AncestorProcess(row.pid, row.start_time, row.command),)
        gone = (AncestorProcess(DEAD_PID, 1.0, "agent"),)
        shared = capture_ancestors()[1:]
        self.assertTrue(shared)
        self.assertFalse(self.is_self("auto:pi:1", "auto:pi:2", running + shared))
        # A resumed conversation has a new id but its old process is gone.
        self.assertTrue(self.is_self("auto:pi:1", "auto:pi:2", gone + shared))

    def test_without_sessions_labels_then_workspace_decide(self) -> None:
        self.assertTrue(self.is_self("", ""))
        self.assertTrue(self.is_self("one", ""))
        self.assertFalse(self.is_self("", "", their_label="a", my_label="b"))
        self.assertTrue(self.is_self("", "", their_label="a"))

    def test_other_session_cannot_release_or_renew(self) -> None:
        ios = self.pool()
        mine = replace(self.cfg, session="one")
        self.assertTrue(self.acquire(cfg=mine).ok)
        other = replace(self.cfg, session="two")
        for result in (
            release_device(other, self.adapters, "SIM-1", False, False),
            renew_device(other, self.adapters, "SIM-1", 600),
        ):
            self.assertEqual(result.code, "not_owner")
        self.assertEqual(ios.released, [])
        self.assertTrue(release_device(mine, self.adapters, "SIM-1", False, False).ok)

    def test_detect_session(self) -> None:
        with mock.patch.dict(os.environ, {"PI_SESSION_ID": "p"}, clear=True):
            self.assertEqual(detect_session(), "auto:pi:p")
            os.environ["MOBPOOL_SESSION"] = "named"
            self.assertEqual(detect_session(), "named")
        with mock.patch.dict(os.environ, {}, clear=True):
            self.assertEqual(detect_session(), "")


class TestLeaseLimits(AcquireCase):
    def test_ttl_is_bounded_on_acquire_and_renew(self) -> None:
        cfg = replace(self.cfg, max_ttl_sec=900)
        self.assertEqual([lease_ttl(cfg, t) for t in (None, 5, 700, 10**9)], [900, 60, 700, 900])
        self.assertEqual(write_claim(cfg, "SIM-1", "ios", ttl_sec=10**9).ttl_sec, 900)
        renewed = renew_claim(cfg, "SIM-1", ttl_sec=10**9)
        assert renewed is not None
        self.assertEqual(renewed.ttl_sec, 900)

    def test_lease_of_a_stopped_device_is_reported_not_extended(self) -> None:
        ios = self.pool()
        claim = write_claim(self.cfg, "SIM-1", "ios", owner="me")
        result = renew_device(self.cfg, self.adapters, "SIM-1", 1700)
        self.assertEqual(result.code, "device_stopped")
        after = read_active_claim(self.cfg, "SIM-1")
        assert after is not None
        self.assertEqual(after.expires_at, claim.expires_at)
        report = collect_audit(self.cfg, self.adapters, "ios", lambda: 60)
        self.assertEqual(report["stopped_leases"][0]["device_id"], "SIM-1")  # type: ignore[index]
        # Letting go works although there is nothing to shut down.
        self.assertTrue(release_device(self.cfg, self.adapters, "SIM-1", False, False).ok)
        self.assertEqual(ios.released, [])
        self.assertIsNone(read_active_claim(self.cfg, "SIM-1"))


class TestRequestId(AcquireCase):
    def test_repeat_returns_the_same_device(self) -> None:
        ios = self.pool(2)
        first = self.acquire(request_id="r1")
        again = self.acquire(request_id="r1")
        self.assertTrue(again.ok, again.message)
        self.assertEqual(again.data["device_id"], first.data["device_id"])
        self.assertTrue(again.data["repeated"])
        self.assertEqual(ios.booted, ["SIM-1"])
        other = self.acquire(request_id="r2")
        self.assertEqual(other.data["device_id"], "SIM-2")

    def test_repeat_during_the_boot_waits_for_it(self) -> None:
        ios = self.pool(2)
        booting, go_on = threading.Event(), threading.Event()

        def _slow(_device_id: str) -> None:
            booting.set()
            go_on.wait(10)

        ios.boot_hook = _slow
        cfg = replace(self.cfg, starts_at_once=2)
        worker = threading.Thread(target=self.acquire, kwargs={"cfg": cfg, "request_id": "r1"})
        worker.start()
        self.assertTrue(booting.wait(5))
        threading.Timer(0.2, go_on.set).start()
        with mock.patch("mobpool.service._WAIT_POLL_SEC", 0.05):
            again = self.acquire(cfg=cfg, request_id="r1")
        worker.join()
        self.assertTrue(again.data.get("repeated"), again.message)
        self.assertEqual(ios.booted, ["SIM-1"])

    def test_conflict_and_stopped_device(self) -> None:
        self.pool()
        write_claim(self.cfg, "AVD", "android", request_id="r1")
        self.assertEqual(self.acquire(request_id="r1").code, "request_id_conflict")
        write_claim(self.cfg, "SIM-1", "ios", request_id="r2")
        self.assertEqual(self.acquire(request_id="r2").code, "device_stopped")


class TestJson(AcquireCase):
    def run_json(self, *args: str, free: int = 60) -> tuple[int, dict]:
        out = io.StringIO()
        with redirect_stdout(out), redirect_stderr(io.StringIO()):
            rc = run_cli([*args, "--json"], self.cfg, self.adapters, lambda: free)
        return rc, json.loads(out.getvalue())

    def test_every_command_prints_one_object(self) -> None:
        self.pool()
        steps = [
            (("init", "--platform", "ios"), 0, "ok"),
            (("preflight", "--platform", "ios"), 0, "ok"),
            (("acquire", "--platform", "ios"), 0, "ok"),
            (("owners",), 0, "ok"),
            (("renew", "SIM-1"), 0, "ok"),
            (("slim", "SIM-1"), 0, "ok"),
            (("release", "SIM-1"), 0, "ok"),
            (("renew", "SIM-1"), 1, "no_lease"),
            (("release", "NOPE"), 2, "unknown_device"),
        ]
        for args, want_rc, want_code in steps:
            with self.subTest(args=args):
                rc, body = self.run_json(*args)
                self.assertEqual((rc, body["code"]), (want_rc, want_code), body)
                self.assertEqual(body["ok"], want_rc == 0)

    def test_retryable_tells_waiting_from_giving_up(self) -> None:
        self.pool()
        for command in ("acquire", "preflight"):
            rc, body = self.run_json(command, "--platform", "ios", free=5)
            self.assertEqual((rc, body["code"], body["retryable"]), (1, "no_capacity", True))
        rc, body = self.run_json("acquire", "--platform", "android")
        self.assertEqual((rc, body["code"], body["retryable"]), (1, "no_pool", False))
        self.ios.list_available_strict = mock.Mock(side_effect=DeviceListError("x"))  # type: ignore[attr-defined]
        rc, body = self.run_json("acquire", "--platform", "ios")
        self.assertEqual((rc, body["code"]), (1, "tool_failed"))


if __name__ == "__main__":
    unittest.main()
