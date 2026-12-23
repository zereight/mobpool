"""stats, doctor, config and notices."""

from __future__ import annotations

from contextlib import redirect_stderr, redirect_stdout
from dataclasses import replace
import http.client
from http.server import BaseHTTPRequestHandler, HTTPServer
import io
import json
import os
import subprocess
import threading
from unittest import mock

from mobpool.claims import claim_path, write_claim
from mobpool.cli import run_cli
from mobpool.clones import register_clone
from mobpool.config import load_settings
from mobpool.doctor import diagnose
from mobpool.drain import set_drain
from mobpool.events import EVENT_ACQUIRE, append_event, read_events
from mobpool.notify import LONG_WAIT, LOW_MEMORY, notify
from mobpool.platforms.base import DeviceListError
from mobpool.stats import collect_stats, percentile
from tests.test_acquire import AcquireCase


class TestStats(AcquireCase):
    def test_percentile_is_a_measured_value(self) -> None:
        self.assertIsNone(percentile([], 0.5))
        self.assertEqual(percentile([3.0], 0.9), 3.0)
        values = [float(n) for n in range(10, 0, -1)]
        self.assertEqual((percentile(values, 0.5), percentile(values, 0.9)), (5.0, 9.0))

    def test_counts_leases_failures_and_refusals(self) -> None:
        ios = self.pool(2)
        ios.boot_errors["SIM-1"] = RuntimeError("broken")
        self.assertTrue(self.acquire().ok)
        self.assertFalse(self.acquire(free=5).ok)
        # Written before times were recorded, and too old to count.
        append_event(self.cfg, EVENT_ACQUIRE, platform="ios")
        append_event(self.cfg, EVENT_ACQUIRE, platform="ios", ts=1.0, boot_sec=999)
        report = collect_stats(self.cfg, ["ios"], 3600)["ios"]
        self.assertEqual((report["leases"], report["boot_failures"]), (2, 1))
        self.assertEqual(report["boot_sec"]["count"], 1)
        self.assertLess(report["boot_sec"]["p90"], 999)
        self.assertEqual(report["refused"], {"no_capacity": 1})

    def test_empty_log(self) -> None:
        self.pool()
        out = io.StringIO()
        with redirect_stdout(out):
            self.assertEqual(run_cli(["stats"], self.cfg, self.adapters), 0)
        self.assertIn("not measured yet", out.getvalue())


class TestDoctor(AcquireCase):
    def setUp(self) -> None:
        super().setUp()
        patcher = mock.patch.dict(os.environ, {"MOBPOOL_CONFIG_DIR": str(self.root)}, clear=True)
        patcher.start()
        self.addCleanup(patcher.stop)

    def findings(self) -> dict[str, str]:
        loaded = replace(load_settings(), config=self.cfg)
        return {
            item.text: item.level for item in diagnose(loaded, self.adapters, ["ios"])
        }

    def find(self, words: str) -> str:
        found = self.findings()
        matches = [level for text, level in found.items() if words in text]
        self.assertEqual(len(matches), 1, found)
        return matches[0]

    def test_healthy(self) -> None:
        self.pool()
        self.assertEqual(self.findings(), {})

    def test_pool_devices(self) -> None:
        ios = self.pool(3)
        ios.missing_reason = lambda _device_id: "runtime profile not found"  # type: ignore[attr-defined]
        del ios.devices["SIM-1"]
        ios.devices["SIM-2"] = replace(ios.devices["SIM-2"], os_key="27.2")
        append_event(self.cfg, EVENT_ACQUIRE, device_id="SIM-2", os="26.4")
        ios.devices["SIM-3"] = replace(ios.devices["SIM-3"], state="Booted")
        self.assertEqual(self.find("runtime profile not found"), "error")
        self.assertEqual(self.find("now runs 27.2, it had 26.4"), "warning")
        self.assertEqual(self.find("SIM-3 runs without a lease"), "warning")

    def test_leases_clones_and_drain(self) -> None:
        self.pool(2)
        write_claim(self.cfg, "SIM-1", "ios", owner="gone")
        claim_path(self.cfg, "SIM-2").write_text("{", encoding="utf-8")
        register_clone(self.cfg, "mobpool-clone-1", "ios", "SIM-1")
        set_drain(self.cfg, "update")
        self.assertEqual(self.find("SIM-1, which is not running"), "warning")
        self.assertEqual(self.find("unreadable lease"), "error")
        self.assertEqual(self.find("mobpool-clone-1 (missing) has no lease"), "warning")
        self.assertEqual(self.find("no new leases (update)"), "warning")

    def test_tools_and_files(self) -> None:
        ios = self.pool()
        with mock.patch.object(ios, "is_available", lambda: (False, "missing simslim")):
            self.assertEqual(self.find("missing simslim"), "error")
        with mock.patch.object(ios, "list_available", side_effect=DeviceListError("no answer")):
            self.assertEqual(self.find("ios: no answer"), "error")
        self.cfg.pool_file.write_text("[", encoding="utf-8")
        self.assertEqual(self.find("cannot read"), "error")

    def test_changes_nothing(self) -> None:
        self.pool()
        write_claim(self.cfg, "SIM-1", "ios", ttl_sec=60, now=1000.0)
        before = sorted(self.root.rglob("*"))
        out = io.StringIO()
        with redirect_stdout(out):
            self.assertEqual(run_cli(["doctor", "--json"], self.cfg, self.adapters), 0)
        self.assertTrue(json.loads(out.getvalue())["ok"])
        self.assertEqual(sorted(self.root.rglob("*")), before)


class TestConfigCommand(AcquireCase):
    def run_config(self, action: str, settings: object, **env: str) -> tuple[int, dict]:
        (self.root / "config.json").write_text(json.dumps(settings), encoding="utf-8")
        out = io.StringIO()
        with mock.patch.dict(
            os.environ, {"MOBPOOL_CONFIG_DIR": str(self.root), **env}, clear=True
        ), redirect_stdout(out):
            status = run_cli(["config", action, "--json"])
        return status, json.loads(out.getvalue())

    def test_list_names_the_source(self) -> None:
        status, report = self.run_config(
            "list",
            {"ios_cap": 5, "total_cap": 9, "notify_webhook": "https://example.com/secret"},
            MOBPOOL_TOTAL_CAP="3",
            RB_CLAIMS="/tmp/claims",
        )
        self.assertEqual(status, 0)
        rows = {row["key"]: (row["value"], row["source"]) for row in report["settings"]}
        self.assertEqual(rows["ios_cap"], (5, "file"))
        self.assertEqual(rows["total_cap"], (3, "env"))
        self.assertEqual(rows["android_cap"], (1, "default"))
        self.assertEqual(rows["worktree_claims_dir"], ("/tmp/claims", "env"))
        self.assertNotIn("secret", json.dumps(report))

    def test_check(self) -> None:
        self.assertEqual(self.run_config("check", {"ios_cap": 5})[0], 0)
        status, report = self.run_config(
            "check",
            {"ios_capp": 5, "starts_at_once": 9, "notify_webhook": "ftp://token@example.com"},
        )
        self.assertEqual((status, report["code"]), (1, "invalid_config"))
        self.assertEqual(len(report["problems"]), 3, report)
        self.assertNotIn("token", json.dumps(report))


class TestNotices(AcquireCase):
    def test_off_by_default(self) -> None:
        with mock.patch("mobpool.notify.subprocess.run") as run:
            notify(self.cfg, LONG_WAIT, "ios", "text")
        run.assert_not_called()
        self.assertFalse((self.cfg.config_dir / "notices").exists())

    def test_text_is_an_argument_and_each_kind_is_rare(self) -> None:
        cfg = replace(self.cfg, notify="macos")
        with mock.patch("mobpool.notify.subprocess.run") as run:
            for kind in (LONG_WAIT, LONG_WAIT, LOW_MEMORY):
                notify(cfg, kind, "ios", '" & do shell script "x')
        self.assertEqual(run.call_count, 2)
        self.assertEqual(run.call_args.args[0][-1], '" & do shell script "x')

    def test_webhook_says_nothing_about_the_owner(self) -> None:
        bodies: list[dict] = []

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self) -> None:
                size = int(self.headers["Content-Length"])
                bodies.append(json.loads(self.rfile.read(size)))
                self.send_response(204)
                self.end_headers()

            def log_message(self, *_args: object) -> None:
                pass

        server = HTTPServer(("127.0.0.1", 0), Handler)
        self.addCleanup(server.server_close)
        thread = threading.Thread(target=server.handle_request)
        thread.start()
        self.pool()
        cfg = replace(
            self.cfg, notify_webhook=f"http://127.0.0.1:{server.server_port}/hook"
        )
        self.assertFalse(self.acquire(cfg=cfg, owner="secret-task", free=5).ok)
        thread.join(5)
        self.assertEqual([body["event"] for body in bodies], [LOW_MEMORY])
        self.assertNotIn("secret-task", json.dumps(bodies))
        self.assertNotIn(str(self.root), json.dumps(bodies))

    def test_failure_does_not_change_the_answer(self) -> None:
        self.pool()
        cfg = replace(
            self.cfg, notify="macos", notify_webhook="http://127.0.0.1:1/token"
        )
        err = io.StringIO()
        with mock.patch(
            "mobpool.notify.subprocess.run", side_effect=subprocess.TimeoutExpired("x", 5)
        ), redirect_stderr(err):
            result = self.acquire(cfg=cfg, free=5)
        self.assertEqual(result.code, "no_capacity")
        self.assertEqual(err.getvalue().count("warning"), 2)
        self.assertNotIn("token", err.getvalue())

    def test_broken_webhook_is_only_a_warning(self) -> None:
        for number, error in enumerate(
            (http.client.BadStatusLine("x"), http.client.InvalidURL("token"))
        ):
            cfg = replace(self.cfg, notify_webhook="https://example.com/token")
            err = io.StringIO()
            with self.subTest(error), mock.patch(
                "mobpool.notify.urllib.request.urlopen", side_effect=error
            ), redirect_stderr(err):
                notify(cfg, f"kind-{number}", "ios", "text")
            self.assertIn("webhook failed", err.getvalue())
            self.assertNotIn("token", err.getvalue())
        err = io.StringIO()
        with redirect_stderr(err):
            notify(replace(self.cfg, notify_webhook="https://[token/"), "kind", "ios", "text")
        self.assertIn("webhook failed", err.getvalue())

    def test_long_wait(self) -> None:
        self.pool()
        clock = [0.0]

        def _sleep(seconds: float) -> None:
            clock[0] += seconds

        cfg = replace(self.cfg, ios_cap=0)
        with mock.patch("mobpool.service.time.monotonic", lambda: clock[0]), mock.patch(
            "mobpool.service.time.sleep", _sleep
        ), mock.patch("mobpool.service.notify") as sent:
            self.acquire(cfg=cfg, wait_sec=290)
            sent.assert_not_called()
            clock[0] = 0.0
            self.acquire(cfg=cfg, wait_sec=310)
        self.assertEqual(sent.call_args.args[1], LONG_WAIT)


class TestRefusedEvent(AcquireCase):
    def test_one_event_per_refusal(self) -> None:
        self.pool()
        self.acquire(cfg=replace(self.cfg, ios_cap=0))
        refused = [row for row in read_events(self.cfg) if row["event"] == "refused"]
        self.assertEqual([row["code"] for row in refused], ["no_capacity"])
