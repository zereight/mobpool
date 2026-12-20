"""Long-lived AXe helpers: `axe serve` input sessions and the live screen stream."""

from __future__ import annotations

import json
import os
from pathlib import Path
import stat
import subprocess
import sys
import tempfile
import textwrap
import threading
import time
import unittest
from unittest import mock

from mobpool.claims import write_claim
from mobpool.gui import SCREEN_STREAM_WAIT_SEC, create_gui_server, serve_gui
from mobpool.gui_assets import APP_JS
from mobpool.platforms import axe_session
from mobpool.platforms.axe_session import (
    AxeServeSession,
    AxeSessionError,
    AxeSessionPool,
    AxeSessionUnavailable,
    AxeVideoStream,
)
from mobpool.platforms.base import DeviceInfo
from mobpool.platforms.ios import IOSAdapter
from tests.test_claims import make_cfg
from tests.test_cli import FakeAdapter
from tests.test_gui import FAKE_JPEG_1206X2622, InputAdapter, _request

# A stand-in for the `axe` binary. FAKE_AXE_MODE picks how it misbehaves.
FAKE_AXE = textwrap.dedent(
    '''\
    import json, os, struct, sys, time

    mode = os.environ.get("FAKE_AXE_MODE", "ok")
    log = os.environ.get("FAKE_AXE_LOG")

    def note(text):
        if log:
            with open(log, "a") as fh:
                fh.write(text + "\\n")

    def say(obj):
        sys.stdout.write(json.dumps(obj) + "\\n")
        sys.stdout.flush()

    args = sys.argv[1:]
    note("start " + " ".join(args))
    if args[0] == "serve":
        if mode == "noready":
            sys.exit(1)
        say({"command": "serve", "data": {"result": {"ready": True}}, "didError": False})
        for line in sys.stdin:
            line = line.strip()
            if not line:
                continue
            note("cmd " + line)
            if mode == "hang":
                time.sleep(30)
            if mode == "die":
                sys.exit(3)
            if mode == "garbage":
                sys.stdout.write("not json\\n")
                sys.stdout.flush()
                continue
            if line == "button nope":
                say({"command": "button", "didError": True, "error": {"message": "no such button"}})
                continue
            say({"command": line.split()[0], "data": {}, "didError": False})
        note("eof")
    elif args[0] == "stream-video":
        out = sys.stdout.buffer
        frame = bytes.fromhex(os.environ["FAKE_AXE_FRAME"])
        if mode == "badframe":
            frame = b"oops" + frame
        count = 0
        while True:
            out.write(struct.pack(">I", len(frame)) + frame)
            out.flush()
            count += 1
            if mode == "oneframe":
                time.sleep(30)
            if mode == "exit" and count >= 2:
                sys.exit(0)
            time.sleep(0.02)
    '''
)


def wait_until(predicate, timeout: float = 5.0) -> bool:  # type: ignore[no-untyped-def]
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.02)
    return bool(predicate())


class FakeAxeCase(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        script = self.tmp / "fake_axe.py"
        script.write_text(FAKE_AXE)
        self.axe = self.tmp / "axe"
        self.axe.write_text(f'#!/bin/sh\nexec "{sys.executable}" "{script}" "$@"\n')
        self.axe.chmod(self.axe.stat().st_mode | stat.S_IXUSR)
        self.log = self.tmp / "axe.log"
        env = mock.patch.dict(
            os.environ,
            {
                "FAKE_AXE_LOG": str(self.log),
                "FAKE_AXE_FRAME": FAKE_JPEG_1206X2622.hex(),
                "FAKE_AXE_MODE": "ok",
            },
        )
        env.start()
        self.addCleanup(env.stop)

    def set_mode(self, mode: str) -> None:
        os.environ["FAKE_AXE_MODE"] = mode

    def log_lines(self, prefix: str = "") -> list[str]:
        if not self.log.exists():
            return []
        return [ln for ln in self.log.read_text().splitlines() if ln.startswith(prefix)]

    def pool(self, **kwargs: object) -> AxeSessionPool:
        pool = AxeSessionPool(lambda: str(self.axe), **kwargs)  # type: ignore[arg-type]
        self.addCleanup(pool.close)
        return pool


class AxeServeSessionTests(FakeAxeCase):
    def test_commands_reuse_one_process_in_order(self) -> None:
        pool = self.pool()
        self.assertTrue(pool.send("SIM-1", ["tap", "-x", "10.0", "-y", "20.0"], 5.0))
        self.assertTrue(pool.send("SIM-1", ["key", "40"], 5.0))
        self.assertTrue(pool.send("SIM-2", ["key", "42"], 5.0))
        self.assertEqual(
            self.log_lines("start"),
            ["start serve --udid SIM-1", "start serve --udid SIM-2"],
        )
        self.assertEqual(
            self.log_lines("cmd"), ["cmd tap -x 10.0 -y 20.0", "cmd key 40", "cmd key 42"]
        )
        self.assertEqual(pool.active()["serve"], ["SIM-1", "SIM-2"])

    def test_command_error_keeps_the_session(self) -> None:
        pool = self.pool()
        with self.assertRaisesRegex(AxeSessionError, "no such button"):
            pool.send("SIM-1", ["button", "nope"], 5.0)
        self.assertTrue(pool.send("SIM-1", ["key", "40"], 5.0))
        self.assertEqual(len(self.log_lines("start")), 1)

    def test_timeout_discards_the_process_and_never_resends(self) -> None:
        # Replies have no id: a late answer must not pair with the next command.
        self.set_mode("hang")
        pool = self.pool()
        with self.assertRaisesRegex(AxeSessionError, "did not answer"):
            pool.send("SIM-1", ["tap", "-x", "1.0", "-y", "1.0"], 0.3)
        self.assertEqual(pool.active()["serve"], [])
        self.assertEqual(self.log_lines("cmd"), ["cmd tap -x 1.0 -y 1.0"])
        # The next input gets a fresh process.
        self.set_mode("ok")
        self.assertTrue(pool.send("SIM-1", ["key", "40"], 5.0))
        self.assertEqual(len(self.log_lines("start")), 2)

    def test_unreadable_answer_or_exit_mid_command_discards(self) -> None:
        for mode, pattern in (("garbage", "unreadable"), ("die", "exited")):
            with self.subTest(mode=mode):
                self.set_mode(mode)
                pool = self.pool()
                with self.assertRaisesRegex(AxeSessionError, pattern):
                    pool.send("SIM-1", ["key", "40"], 5.0)
                self.assertEqual(pool.active()["serve"], [])

    def test_dead_process_before_a_command_means_not_sent(self) -> None:
        session = AxeServeSession(str(self.axe), "SIM-1")
        self.addCleanup(session.close)
        session._proc.kill()
        session._proc.wait(timeout=5)
        with self.assertRaises(AxeSessionUnavailable):
            session.request(["key", "40"], 5.0)
        self.assertEqual(self.log_lines("cmd"), [])

    def test_start_failure_falls_back_and_is_not_retried_at_once(self) -> None:
        self.set_mode("noready")
        pool = self.pool()
        self.assertFalse(pool.send("SIM-1", ["key", "40"], 5.0))
        self.assertFalse(pool.send("SIM-1", ["key", "40"], 5.0))
        self.assertEqual(len(self.log_lines("start")), 1)
        missing = AxeSessionPool(lambda: None)
        self.assertFalse(missing.send("SIM-1", ["key", "40"], 5.0))
        gone = AxeSessionPool(lambda: str(self.tmp / "no-such-axe"))
        self.assertFalse(gone.send("SIM-1", ["key", "40"], 5.0))

    def test_arguments_with_whitespace_are_refused(self) -> None:
        pool = self.pool()
        for bad in (["type", "a b"], ["key", "40\ntap"], ["key", ""]):
            with self.assertRaises(ValueError):
                pool.send("SIM-1", bad, 5.0)
        self.assertEqual(self.log_lines("cmd"), [])

    def test_idle_session_is_closed_and_close_stops_everything(self) -> None:
        pool = self.pool(serve_idle_sec=0.2, stream_idle_sec=0.2)
        self.assertTrue(pool.send("SIM-1", ["key", "40"], 5.0))
        self.assertIsNotNone(pool.frame("SIM-1", None, 2.0))
        self.assertTrue(wait_until(lambda: pool.active() == {"serve": [], "stream": []}))
        self.assertTrue(wait_until(lambda: self.log_lines("eof") == ["eof"]))

        other = self.pool()
        self.assertTrue(other.send("SIM-2", ["key", "40"], 5.0))
        proc = other._serves["SIM-2"]._proc
        other.close()
        self.assertIsNotNone(proc.poll())
        # A closed pool starts nothing.
        self.assertFalse(other.send("SIM-2", ["key", "40"], 5.0))
        self.assertIsNone(other.frame("SIM-2", None, 0.2))


class AxeVideoStreamTests(FakeAxeCase):
    def test_frames_are_numbered_and_wait_for_a_newer_one(self) -> None:
        pool = self.pool()
        first = pool.frame("SIM-1", None, 2.0)
        assert first is not None
        body, seq, scale = first
        self.assertEqual(body, FAKE_JPEG_1206X2622)
        self.assertEqual(scale, 0.5)
        newer = pool.frame("SIM-1", seq, 2.0)
        assert newer is not None
        self.assertGreater(newer[1], seq)
        start = self.log_lines("start")
        self.assertEqual(len(start), 1)
        self.assertIn("stream-video --udid SIM-1 --format raw --fps 8 --scale 0.5 --quality 65", start[0])

    def test_no_newer_frame_returns_the_latest_after_the_wait(self) -> None:
        self.set_mode("oneframe")
        pool = self.pool()
        first = pool.frame("SIM-1", None, 2.0)
        assert first is not None
        started = time.monotonic()
        again = pool.frame("SIM-1", first[1], 0.3)
        self.assertGreaterEqual(time.monotonic() - started, 0.25)
        self.assertEqual(again, first)

    def test_stuck_stream_is_dropped_for_screenshots(self) -> None:
        self.set_mode("oneframe")
        pool = self.pool()
        first = pool.frame("SIM-1", None, 2.0)
        assert first is not None
        with mock.patch.object(axe_session, "STREAM_STALE_SEC", 0.1):
            time.sleep(0.15)
            self.assertIsNone(pool.frame("SIM-1", first[1], 0.1))
        self.assertEqual(pool.active()["stream"], [])
        # Not restarted right away: screenshots take over for a while.
        self.assertIsNone(pool.frame("SIM-1", None, 0.1))
        self.assertEqual(len(self.log_lines("start")), 1)

    def test_broken_or_ended_stream_falls_back(self) -> None:
        for mode in ("badframe", "exit"):
            with self.subTest(mode=mode):
                self.set_mode(mode)
                stream = AxeVideoStream(str(self.axe), "SIM-1", fps=8, scale=0.5, quality=65)
                self.addCleanup(stream.close)
                self.assertTrue(wait_until(lambda: not stream.alive))
                self.assertIsNone(stream.frame(None, 0.2))
                self.assertIsNotNone(stream._proc.poll())

    def test_stream_count_is_capped_and_oldest_is_closed(self) -> None:
        pool = self.pool(max_streams=2)
        for udid in ("SIM-1", "SIM-2"):
            self.assertIsNotNone(pool.frame(udid, None, 2.0))
        time.sleep(0.05)
        self.assertIsNotNone(pool.frame("SIM-2", None, 2.0))
        self.assertIsNotNone(pool.frame("SIM-3", None, 2.0))
        self.assertEqual(pool.active()["stream"], ["SIM-2", "SIM-3"])

    def test_close_wakes_a_waiting_reader(self) -> None:
        self.set_mode("oneframe")
        pool = self.pool()
        first = pool.frame("SIM-1", None, 2.0)
        assert first is not None
        got: list[object] = []
        waiter = threading.Thread(target=lambda: got.append(pool.frame("SIM-1", first[1], 10.0)))
        waiter.start()
        time.sleep(0.1)
        pool.close_device("SIM-1")
        waiter.join(timeout=3.0)
        self.assertFalse(waiter.is_alive())
        self.assertEqual(got, [None])


class IOSAdapterSessionTests(FakeAxeCase):
    def adapter(self) -> IOSAdapter:
        adapter = IOSAdapter(make_cfg(self.tmp / "cfg"))
        self.addCleanup(adapter.close_sessions)
        return adapter

    def test_touches_use_serve_and_text_stays_one_shot_on_stdin(self) -> None:
        adapter = self.adapter()
        runs: list[tuple[list[str], dict[str, object]]] = []

        def fake_run(cmd: list[str], **kwargs: object) -> subprocess.CompletedProcess[bytes]:
            runs.append((cmd, kwargs))
            return subprocess.CompletedProcess(cmd, 0, b"", b"")

        with mock.patch("mobpool.platforms.ios.find_axe", return_value=str(self.axe)), \
                mock.patch.object(adapter, "_screen_scale", return_value=3.0), \
                mock.patch("mobpool.platforms.ios.subprocess.run", side_effect=fake_run):
            adapter.send_input("SIM-1", {"type": "tap", "x": 30, "y": 60})
            adapter.send_input("SIM-1", {"type": "key", "key": "home"})
            adapter.send_input("SIM-1", {"type": "text", "text": "--udid x; $(id)"})
        self.assertEqual(self.log_lines("cmd"), ["cmd tap -x 10.0 -y 20.0", "cmd button home"])
        self.assertEqual(len(runs), 1)
        self.assertEqual(runs[0][0], [str(self.axe), "type", "--stdin", "--udid", "SIM-1"])
        self.assertEqual(runs[0][1]["input"], b"--udid x; $(id)")

    def test_serve_failure_after_sending_is_an_error_not_a_second_tap(self) -> None:
        self.set_mode("die")
        adapter = self.adapter()
        with mock.patch("mobpool.platforms.ios.find_axe", return_value=str(self.axe)), \
                mock.patch.object(adapter, "_screen_scale", return_value=3.0), \
                mock.patch("mobpool.platforms.ios.subprocess.run") as run:
            with self.assertRaises(RuntimeError):
                adapter.send_input("SIM-1", {"type": "tap", "x": 30, "y": 60})
        run.assert_not_called()

    def test_serve_that_cannot_start_falls_back_to_one_shot(self) -> None:
        self.set_mode("noready")
        adapter = self.adapter()
        done = subprocess.CompletedProcess([], 0, b"", b"")
        with mock.patch("mobpool.platforms.ios.find_axe", return_value=str(self.axe)), \
                mock.patch.object(adapter, "_screen_scale", return_value=3.0), \
                mock.patch("mobpool.platforms.ios.subprocess.run", return_value=done) as run:
            adapter.send_input("SIM-1", {"type": "tap", "x": 30, "y": 60})
        self.assertEqual(
            run.call_args[0][0],
            [str(self.axe), "tap", "-x", "10.0", "-y", "20.0", "--udid", "SIM-1"],
        )

    def test_stream_frame_and_release_closes_helpers(self) -> None:
        adapter = self.adapter()
        done = subprocess.CompletedProcess([], 0, "", "")
        with mock.patch("mobpool.platforms.ios.find_axe", return_value=str(self.axe)), \
                mock.patch.object(adapter, "_screen_scale", return_value=3.0), \
                mock.patch("mobpool.platforms.ios.subprocess.run", return_value=done):
            got = adapter.stream_frame("SIM-1", None, 2.0)
            assert got is not None
            self.assertEqual((got[0], got[1], got[3]), (FAKE_JPEG_1206X2622, "image/jpeg", 0.5))
            adapter.send_input("SIM-1", {"type": "key", "key": "enter"})
            self.assertEqual(adapter._axe_pool.active(), {"serve": ["SIM-1"], "stream": ["SIM-1"]})
            adapter.release_device("SIM-1", keep_apps=True)
        self.assertEqual(adapter._axe_pool.active(), {"serve": [], "stream": []})

    def test_no_axe_means_no_stream(self) -> None:
        adapter = self.adapter()
        with mock.patch("mobpool.platforms.ios.find_axe", return_value=None):
            self.assertIsNone(adapter.stream_frame("SIM-1", None, 0.1))


# A half-size stream frame of the 1206x2622 screen.
STREAM_JPEG_603X1311 = (
    b"\xff\xd8\xff\xe0\x00\x07JFIF\x00"
    + b"\xff\xc0\x00\x11\x08"
    + (1311).to_bytes(2, "big")
    + (603).to_bytes(2, "big")
    + b"\x03stream-components"
)


class StreamAdapter(InputAdapter):
    """Fake iOS adapter with a live stream that can be switched off."""

    input_keys = frozenset({"home", "enter", "delete"})

    def __init__(self, platform: str, devices: list[DeviceInfo]) -> None:
        super().__init__(platform, devices)
        self.stream_on = True
        self.seq = 100
        self.stream_calls: list[tuple[str, int | None, float]] = []
        self.closed: list[str | None] = []
        self.wait = threading.Event()

    def input_capability(self) -> tuple[bool, str]:
        return True, "axe"

    def capture_screenshot(self, device_id: str) -> tuple[bytes, str]:
        self.capture_calls.append(device_id)
        return FAKE_JPEG_1206X2622, "image/jpeg"

    def stream_frame(self, device_id: str, after: int | None, timeout_sec: float):  # type: ignore[no-untyped-def]
        self.stream_calls.append((device_id, after, timeout_sec))
        if not self.stream_on:
            return None
        if after is not None and after >= self.seq:
            self.wait.wait(timeout=timeout_sec)
        return STREAM_JPEG_603X1311, "image/jpeg", self.seq, 0.5

    def close_sessions(self, device_id: str | None = None) -> None:
        self.closed.append(device_id)
        self.wait.set()


class ScreenStreamEndpointTests(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.cfg = make_cfg(Path(tmp.name), owner_label="gui-test")
        self.ios = StreamAdapter(
            "ios",
            [
                DeviceInfo("ios", "SIM-MINE", "iPhone 17", "Booted", "27.2", runtime_id="SIM-MINE"),
                DeviceInfo("ios", "SIM-OTHER", "iPhone 16", "Booted", "27.2", runtime_id="SIM-OTHER"),
            ],
        )
        self.android = InputAdapter(
            "android",
            [DeviceInfo("android", "Pixel_9", "Pixel 9", "Booted", "16", runtime_id="emulator-5554")],
        )
        write_claim(self.cfg, "SIM-MINE", "ios", owner="gui-test", ttl_sec=600)
        write_claim(self.cfg, "SIM-OTHER", "ios", owner="someone-else", ttl_sec=600)
        self.server = create_gui_server(
            self.cfg,
            adapters={"ios": self.ios, "android": self.android},
            free_pct_fn=lambda: 70,
            port=0,
        )
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        self.port = self.server.actual_port
        self.token = self.server.controller.csrf_token

    def get_screen(self, query: str) -> tuple[int, dict[str, str], bytes]:
        return _request(
            self.port, "GET", "/api/screen?" + query, headers={"X-Mobpool-Token": self.token}
        )

    def tap_center(self, device_id: str = "SIM-MINE") -> int:
        status, _, _ = _request(
            self.port, "POST", "/api/input",
            headers={
                "Origin": f"http://127.0.0.1:{self.port}",
                "Content-Type": "application/json",
                "X-Mobpool-Token": self.token,
            },
            body=json.dumps({"device_id": device_id, "type": "tap", "x": 0.5, "y": 0.5}).encode(),
        )
        return status

    def test_stream_frame_carries_its_number_and_no_screenshot_is_taken(self) -> None:
        status, headers, body = self.get_screen("device_id=SIM-MINE")
        self.assertEqual(status, 200)
        self.assertEqual(body, STREAM_JPEG_603X1311)
        self.assertEqual(headers["x-mobpool-frame-seq"], "100")
        self.assertEqual(headers["content-type"], "image/jpeg")
        self.assertEqual(self.ios.capture_calls, [])
        self.assertEqual(self.ios.stream_calls, [("SIM-MINE", None, SCREEN_STREAM_WAIT_SEC)])

    def test_after_is_passed_through_and_bad_values_are_ignored(self) -> None:
        self.ios.seq = 101
        self.get_screen("device_id=SIM-MINE&after=100")
        self.get_screen("device_id=SIM-MINE&after=-5")
        self.get_screen("device_id=SIM-MINE&after=abc")
        self.assertEqual([call[1] for call in self.ios.stream_calls], [100, None, None])

    def test_click_on_a_half_size_stream_frame_maps_to_full_pixels(self) -> None:
        self.get_screen("device_id=SIM-MINE")
        self.assertEqual(self.tap_center(), 200)
        # Stream died: the next frame is a full-size screenshot without a
        # number, and the same click still lands on the same spot.
        self.ios.stream_on = False
        status, headers, body = self.get_screen("device_id=SIM-MINE")
        self.assertEqual((status, body), (200, FAKE_JPEG_1206X2622))
        self.assertNotIn("x-mobpool-frame-seq", headers)
        self.assertEqual(self.tap_center(), 200)
        tap = ("SIM-MINE", {"type": "tap", "x": 603, "y": 1311})
        self.assertEqual(self.ios.inputs, [tap, tap])

    def test_platform_without_a_stream_keeps_screenshots(self) -> None:
        status, headers, _ = self.get_screen("device_id=Pixel_9")
        self.assertEqual(status, 200)
        self.assertNotIn("x-mobpool-frame-seq", headers)
        self.assertEqual(len(self.android.capture_calls), 1)

    def test_other_sessions_device_gets_no_stream_and_helpers_are_closed(self) -> None:
        status, _, raw = self.get_screen("device_id=SIM-OTHER")
        self.assertEqual((status, json.loads(raw)["code"]), (403, "not_owner"))
        self.assertEqual(self.ios.stream_calls, [])
        self.assertEqual(self.ios.closed, ["SIM-OTHER"])

    def test_lease_is_checked_on_every_stream_request(self) -> None:
        self.assertEqual(self.get_screen("device_id=SIM-MINE")[0], 200)
        write_claim(self.cfg, "SIM-MINE", "ios", owner="someone-else", ttl_sec=600)
        self.assertEqual(self.get_screen("device_id=SIM-MINE&after=100")[0], 403)
        self.assertEqual(len(self.ios.stream_calls), 1)
        self.assertEqual(self.tap_center(), 403)

    def test_broken_stream_answer_falls_back_to_a_screenshot(self) -> None:
        for bad in (("x", "image/jpeg", 1), (b"", "image/jpeg", 1, 0.5),
                    (b"not-an-image", "image/jpeg", 1, 0.5),
                    (STREAM_JPEG_603X1311, "image/jpeg", 1, 0)):
            with self.subTest(bad=bad), mock.patch.object(
                self.ios, "stream_frame", return_value=bad
            ):
                status, headers, body = self.get_screen("device_id=SIM-MINE")
                self.assertEqual((status, body), (200, FAKE_JPEG_1206X2622))
                self.assertNotIn("x-mobpool-frame-seq", headers)
                time.sleep(0.45)  # let the shared screenshot frame expire
        with mock.patch.object(self.ios, "stream_frame", side_effect=RuntimeError("boom")):
            self.assertEqual(self.get_screen("device_id=SIM-MINE")[0], 200)

    def test_controller_close_stops_helpers_and_wakes_a_waiting_request(self) -> None:
        result: list[int] = []
        waiter = threading.Thread(
            target=lambda: result.append(self.get_screen("device_id=SIM-MINE&after=100")[0])
        )
        started = time.monotonic()
        waiter.start()
        self.assertTrue(wait_until(lambda: len(self.ios.stream_calls) == 1))
        self.server.controller.close()
        waiter.join(timeout=3.0)
        self.assertEqual(result, [200])
        self.assertLess(time.monotonic() - started, SCREEN_STREAM_WAIT_SEC)
        self.assertEqual(self.ios.closed, [None])

    def test_serve_gui_closes_helpers_on_shutdown(self) -> None:
        ios = StreamAdapter("ios", [])
        with mock.patch("mobpool.gui.MobpoolHTTPServer.serve_forever"), \
                mock.patch("builtins.print"):
            rc = serve_gui(
                self.cfg,
                adapters={"ios": ios, "android": FakeAdapter("android", [])},
                port=0,
                open_browser=False,
            )
        self.assertEqual(rc, 0)
        self.assertEqual(ios.closed, [None])


class StreamAssetTests(unittest.TestCase):
    def test_page_polls_live_only_for_numbered_frames(self) -> None:
        start = APP_JS.index("async function loadScreenFrame")
        load_frame = APP_JS[start:APP_JS.index("function sendScreenInput", start)]
        self.assertIn('"&after=" + session.frameSeq', load_frame)
        self.assertIn('resp.headers.get("X-Mobpool-Frame-Seq")', load_frame)
        # The fast loop is entered only when the frame carried a number, so
        # screenshot platforms keep the one-second timer.
        self.assertIn("let retryMs = SCREEN_POLL_MS;", load_frame)
        self.assertIn("if (session.frameSeq !== null) retryMs = SCREEN_LIVE_MS;", load_frame)
        self.assertEqual(load_frame.count("SCREEN_LIVE_MS"), 1)
        self.assertIn("const SCREEN_POLL_MS = 1000;", APP_JS)

    def test_inputs_are_queued_in_order_not_dropped(self) -> None:
        start = APP_JS.index("function sendScreenInput")
        send = APP_JS[start:APP_JS.index("function screenPointFromEvent", start)]
        self.assertIn("session.inputChain.then(() => deliverScreenInput(session, payload))", send)
        self.assertIn("session.inputPending >= SCREEN_INPUT_QUEUE_MAX", send)
        self.assertNotIn("session.sending", APP_JS)
        self.assertIn("session.frameSeq === null && !document.hidden", send)
        self.assertIn("Math.min(SCREEN_SWIPE_MAX_MS,", APP_JS)


if __name__ == "__main__":
    unittest.main()
