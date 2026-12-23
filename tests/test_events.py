"""Tests for the lease event log and the recorded process ancestry."""

from __future__ import annotations

import io
import json
import os
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
import tempfile
import unittest
from unittest import mock

from mobpool.claims import prune_expired_claims, write_claim
from mobpool.cli import run_cli
from mobpool.events import (
    EVENT_ACQUIRE,
    EVENT_EXPIRE,
    EVENT_RELEASE,
    EVENT_RENEW,
    EVENT_RENEW_MISS,
    append_event,
    events_path,
    read_events,
)
from mobpool.platforms.base import DeviceInfo
from mobpool.procs import (
    AncestorProcess,
    ProcessRow,
    alive_ancestors,
    capture_ancestors,
    parse_elapsed_seconds,
)
from tests.test_claims import make_cfg
from tests.test_cli import FakeAdapter


def make_adapters() -> dict[str, FakeAdapter]:
    return {
        "ios": FakeAdapter(
            "ios",
            [DeviceInfo("ios", "SIM-1", "iPhone 18 Pro", "Shutdown", "27.2")],
        ),
        "android": FakeAdapter("android", []),
    }


class TestEventLog(unittest.TestCase):
    def test_acquire_event_records_owner_workspace_session_and_ancestors(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg = make_cfg(root, owner_label="agent-a", workspace=root / "ws-a")
            adapters = make_adapters()

            with redirect_stdout(io.StringIO()):
                self.assertEqual(
                    run_cli(
                        ["init", "--platform", "ios"],
                        cfg=cfg,
                        adapters=adapters,
                        free_pct_fn=lambda: 60,
                    ),
                    0,
                )
                with mock.patch.dict(os.environ, {"MOBPOOL_SESSION": "sess-42"}):
                    self.assertEqual(
                        run_cli(
                            ["acquire", "--platform", "ios", "--owner", "agent-a"],
                            cfg=cfg,
                            adapters=adapters,
                            free_pct_fn=lambda: 60,
                        ),
                        0,
                    )

            events = read_events(cfg)
            acquires = [e for e in events if e["event"] == EVENT_ACQUIRE]
            self.assertEqual(len(acquires), 1)
            event = acquires[0]
            self.assertEqual(event["device_id"], "SIM-1")
            self.assertEqual(event["platform"], "ios")
            self.assertEqual(event["owner"], "agent-a")
            self.assertEqual(event["workspace"], str(cfg.workspace))
            self.assertEqual(event["session"], "sess-42")
            self.assertEqual(event["ttl_sec"], cfg.default_ttl_sec)
            self.assertGreater(event["expires_at"], event["ts"])
            self.assertTrue(event["ancestors"])
            first = event["ancestors"][0]
            self.assertIn("pid", first)
            self.assertIn("start_time", first)
            self.assertIn("command", first)

            # The lease file carries the same optional fields and stays readable.
            claim = json.loads(
                (cfg.claims_dir / "SIM-1.json").read_text(encoding="utf-8")
            )
            self.assertEqual(claim["session"], "sess-42")
            self.assertTrue(claim["ancestors"])

    def test_renew_and_renew_miss_events(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg = make_cfg(root, owner_label="agent-a", workspace=root / "ws-a")
            adapters = make_adapters()
            adapters["ios"].boot_and_slim("SIM-1")
            write_claim(cfg, "SIM-1", "ios", owner="agent-a", ttl_sec=600)

            with redirect_stdout(io.StringIO()):
                rc = run_cli(
                    ["renew", "SIM-1", "--ttl", "900"],
                    cfg=cfg,
                    adapters=adapters,
                    free_pct_fn=lambda: 60,
                )
            self.assertEqual(rc, 0)

            # Renewing a device without a lease is a miss, and says so.
            with redirect_stdout(io.StringIO()):
                rc = run_cli(
                    ["renew", "SIM-UNKNOWN", "--ttl", "900"],
                    cfg=cfg,
                    adapters=adapters,
                    free_pct_fn=lambda: 60,
                )
            self.assertEqual(rc, 1)

            events = read_events(cfg)
            renews = [e for e in events if e["event"] == EVENT_RENEW]
            misses = [e for e in events if e["event"] == EVENT_RENEW_MISS]
            self.assertEqual(len(renews), 1)
            self.assertEqual(renews[0]["device_id"], "SIM-1")
            self.assertEqual(renews[0]["owner"], "agent-a")
            self.assertEqual(renews[0]["ttl_sec"], 900)
            self.assertEqual(len(misses), 1)
            self.assertEqual(misses[0]["device_id"], "SIM-UNKNOWN")

    def test_release_event_records_force_flag(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg = make_cfg(root, owner_label="agent-a", workspace=root / "ws-a")
            adapters = make_adapters()
            adapters["ios"].devices["SIM-1"] = DeviceInfo(
                "ios", "SIM-1", "iPhone 18 Pro", "Booted", "27.2"
            )
            write_claim(cfg, "SIM-1", "ios", owner="agent-a", ttl_sec=600)

            with redirect_stdout(io.StringIO()):
                rc = run_cli(
                    ["release", "SIM-1", "--force"],
                    cfg=cfg,
                    adapters=adapters,
                    free_pct_fn=lambda: 60,
                )
            self.assertEqual(rc, 0)

            events = read_events(cfg)
            releases = [e for e in events if e["event"] == EVENT_RELEASE]
            self.assertEqual(len(releases), 1)
            self.assertEqual(releases[0]["device_id"], "SIM-1")
            self.assertTrue(releases[0]["force"])
            self.assertEqual(releases[0]["owner"], "agent-a")

    def test_prune_writes_expire_event_with_the_deleted_record(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg = make_cfg(root)
            write_claim(cfg, "SIM-1", "ios", owner="agent-a", ttl_sec=600, now=1000.0)

            removed = prune_expired_claims(cfg, now=1700.0)
            self.assertEqual(removed, 1)

            events = read_events(cfg)
            expires = [e for e in events if e["event"] == EVENT_EXPIRE]
            self.assertEqual(len(expires), 1)
            event = expires[0]
            self.assertEqual(event["device_id"], "SIM-1")
            self.assertEqual(event["owner"], "agent-a")
            self.assertEqual(event["observed_at"], 1700.0)
            self.assertEqual(event["record"]["device_id"], "SIM-1")
            self.assertEqual(event["record"]["expires_at"], 1600.0)

    def test_broken_event_log_does_not_change_the_command_result(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            blocker = root / "not-a-dir"
            blocker.write_text("x", encoding="utf-8")
            cfg = make_cfg(root, events_file=blocker / "events.jsonl")
            adapters = make_adapters()

            stderr = io.StringIO()
            with redirect_stdout(io.StringIO()):
                with redirect_stderr(stderr):
                    self.assertEqual(
                        run_cli(
                            ["init", "--platform", "ios"],
                            cfg=cfg,
                            adapters=adapters,
                            free_pct_fn=lambda: 60,
                        ),
                        0,
                    )
                    rc = run_cli(
                        ["acquire", "--platform", "ios", "--owner", "agent-a"],
                        cfg=cfg,
                        adapters=adapters,
                        free_pct_fn=lambda: 60,
                    )
            self.assertEqual(rc, 0)
            self.assertIn("could not write event log", stderr.getvalue())
            # The lease itself was still written: only the log failed.
            self.assertTrue((cfg.claims_dir / "SIM-1.json").is_file())
            self.assertEqual(read_events(cfg), [])

    def test_append_event_reports_failure_without_raising(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            blocker = root / "not-a-dir"
            blocker.write_text("x", encoding="utf-8")
            cfg = make_cfg(root, events_file=blocker / "events.jsonl")

            stderr = io.StringIO()
            with redirect_stderr(stderr):
                ok = append_event(cfg, "acquire", device_id="SIM-1")
            self.assertFalse(ok)
            self.assertIn("could not write event log", stderr.getvalue())

    def test_events_path_defaults_to_the_config_directory(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg = make_cfg(root)
            self.assertEqual(events_path(cfg), root / "config" / "events.jsonl")

    def test_a_new_event_log_is_private(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg = make_cfg(root)
            self.assertTrue(append_event(cfg, "acquire", device_id="SIM-1"))
            mode = events_path(cfg).stat().st_mode & 0o777
            self.assertEqual(mode, 0o600)

    def test_an_existing_event_log_keeps_its_permissions(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg = make_cfg(root)
            path = events_path(cfg)
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text("", encoding="utf-8")
            os.chmod(path, 0o644)
            self.assertTrue(append_event(cfg, "acquire", device_id="SIM-1"))
            self.assertEqual(path.stat().st_mode & 0o777, 0o644)


class TestProcessAncestry(unittest.TestCase):
    def test_parse_elapsed_seconds_handles_ps_formats(self) -> None:
        self.assertEqual(
            parse_elapsed_seconds("03-10:02:33"), 3 * 86400 + 10 * 3600 + 2 * 60 + 33
        )
        self.assertEqual(parse_elapsed_seconds("00:02:30"), 150.0)
        self.assertEqual(parse_elapsed_seconds("02:30"), 150.0)
        self.assertIsNone(parse_elapsed_seconds(""))
        self.assertIsNone(parse_elapsed_seconds("nope"))

    def test_capture_ancestors_stops_before_launchd(self) -> None:
        table = {
            100: ProcessRow(100, 50, 1000.0, "/usr/bin/mobpool"),
            50: ProcessRow(50, 1, 900.0, "/bin/zsh"),
            1: ProcessRow(1, 0, 10.0, "/sbin/launchd"),
        }
        chain = capture_ancestors(table=table, pid=100)
        self.assertEqual([a.pid for a in chain], [100, 50])
        self.assertEqual(chain[0].command, "/usr/bin/mobpool")

    def test_same_pid_with_a_different_start_time_counts_as_dead(self) -> None:
        ancestor = AncestorProcess(pid=100, start_time=1000.0, command="mobpool")
        same = {100: ProcessRow(100, 1, 1000.5, "mobpool")}
        reused = {100: ProcessRow(100, 1, 5000.0, "something-else")}

        self.assertEqual(alive_ancestors([ancestor], table=same), (1, 1))
        self.assertEqual(alive_ancestors([ancestor], table=reused), (0, 1))
        self.assertEqual(alive_ancestors([ancestor], table={}), (0, 1))


if __name__ == "__main__":
    unittest.main()
