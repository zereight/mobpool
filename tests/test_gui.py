from __future__ import annotations

import http.client
import io
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from contextlib import redirect_stdout
from unittest.mock import patch

from mobpool.claims import claim_path, write_claim
from mobpool.gui import (
    CSP_HEADER,
    SCREEN_FRAME_TTL_SEC,
    GUI_WATCH_STDIN_ENV,
    _watch_stdin_until_eof,
    create_gui_server,
    serve_gui,
    validate_bind_host,
)
from mobpool.gui_assets import APP_JS, STYLES_CSS, render_index_html
from mobpool.platforms.base import DeviceInfo
from tests.test_claims import make_cfg
from tests.test_cli import FakeAdapter


class SlowBootAdapter(FakeAdapter):
    def __init__(self, platform: str, devices: list[DeviceInfo], gate: threading.Event) -> None:
        super().__init__(platform, devices)
        self.gate = gate
        self.started = threading.Event()

    def boot_and_slim(self, device_id: str) -> str:
        self.started.set()
        self.gate.wait(timeout=5.0)
        return super().boot_and_slim(device_id)


class CountingAdapter(FakeAdapter):
    def __init__(self, platform: str, devices: list[DeviceInfo]) -> None:
        super().__init__(platform, devices)
        self.list_calls = 0

    def list_available(self) -> list[DeviceInfo]:
        self.list_calls += 1
        return super().list_available()


class ScreenAdapter(FakeAdapter):
    """FakeAdapter that can capture a (fake) screen frame."""

    def __init__(self, platform: str, devices: list[DeviceInfo]) -> None:
        super().__init__(platform, devices)
        self.capture_calls: list[str] = []
        self.gate: threading.Event | None = None
        self.started = threading.Event()
        self.error: Exception | None = None

    def capture_screenshot(self, device_id: str) -> tuple[bytes, str]:
        self.capture_calls.append(device_id)
        self.started.set()
        if self.gate is not None:
            self.gate.wait(timeout=5.0)
        if self.error is not None:
            raise self.error
        return b"\xff\xd8frame-%d" % len(self.capture_calls), "image/jpeg"


FAKE_PNG_1080X2400 = (
    b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR"
    + (1080).to_bytes(4, "big")
    + (2400).to_bytes(4, "big")
    + b"fake-pixels"
)

FAKE_JPEG_1206X2622 = (
    b"\xff\xd8\xff\xe0\x00\x07JFIF\x00"
    + b"\xff\xc0\x00\x11\x08"
    + (2622).to_bytes(2, "big")
    + (1206).to_bytes(2, "big")
    + b"\x03fake-components"
)


class InputAdapter(ScreenAdapter):
    """ScreenAdapter that serves PNG frames and records forwarded input."""

    def __init__(self, platform: str, devices: list[DeviceInfo]) -> None:
        super().__init__(platform, devices)
        self.inputs: list[tuple[str, dict[str, object]]] = []

    def capture_screenshot(self, device_id: str) -> tuple[bytes, str]:
        self.capture_calls.append(device_id)
        return FAKE_PNG_1080X2400, "image/png"

    def send_input(self, device_id: str, event: dict[str, object]) -> None:
        self.inputs.append((device_id, event))


def _request(
    port: int,
    method: str,
    path: str,
    *,
    headers: dict[str, str] | None = None,
    body: bytes | None = None,
) -> tuple[int, dict[str, str], bytes]:
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
    try:
        req_headers = {"Host": f"127.0.0.1:{port}"}
        if headers:
            req_headers.update(headers)
        conn.request(method, path, body=body, headers=req_headers)
        resp = conn.getresponse()
        raw = resp.read()
        resp_headers = {k.lower(): v for k, v in resp.getheaders()}
        return resp.status, resp_headers, raw
    finally:
        conn.close()


def _wait_job(port: int, job_id: str, timeout: float = 5.0) -> dict[str, object]:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        status, _, raw = _request(port, "GET", f"/api/jobs/{job_id}")
        if status == 200:
            job = json.loads(raw.decode("utf-8"))["job"]
            if job["status"] != "running":
                return job
        time.sleep(0.02)
    raise AssertionError(f"Job {job_id} did not finish within {timeout}s")


class TestGUI(unittest.TestCase):
    def test_app_js_element_ids_exist_in_html(self) -> None:
        html_text = render_index_html("token", "mobpool-gui")
        html_ids = set(re.findall(r'\bid="([^"]+)"', html_text))
        js_ids = set(re.findall(r'getElementById\("([^"]+)"\)', APP_JS))
        self.assertTrue(js_ids)
        self.assertEqual(js_ids - html_ids, set())

    def test_app_js_reads_state_keys_the_server_sends(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = make_cfg(Path(tmp))
            ios = FakeAdapter(
                "ios",
                [DeviceInfo("ios", "SIM-A", "iPhone 17", "Booted", "27.2", runtime_id="SIM-A")],
            )
            write_claim(cfg, "SIM-A", "ios", owner="someone", ttl_sec=600)
            server = create_gui_server(
                cfg,
                adapters={"ios": ios, "android": FakeAdapter("android", [])},
                free_pct_fn=lambda: 70,
                port=0,
            )
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                status, _, raw = _request(server.actual_port, "GET", "/api/state")
            finally:
                server.shutdown()
                server.server_close()
            self.assertEqual(status, 200)
            state = json.loads(raw.decode("utf-8"))
            self.assertIsInstance(state["in_flight"], list)
            self.assertIsInstance(state["recent_jobs"], list)
            self.assertIn("default_ttl_sec", state["config"])
            owner = {d["device_id"]: d for d in state["devices"]}["SIM-A"]["owner"]
            self.assertIsInstance(owner["expires_in_sec"], int)

        for needed in ("state.in_flight", "recent_jobs", "owner.expires_in_sec", "config.default_ttl_sec"):
            self.assertTrue(needed in APP_JS, f"APP_JS does not read {needed}")
        for stale in ("state.jobs", "owner.remaining_sec"):
            self.assertFalse(stale in APP_JS, f"APP_JS still reads {stale}, which the server never sends")

    def test_fetch_state_clears_error_banner_and_shows_refresh_feedback(self) -> None:
        html_text = render_index_html("token", "mobpool-gui")
        self.assertIn('id="refresh-time"', html_text)
        self.assertIn(".refresh-time", STYLES_CSS)

        start = APP_JS.index("async function fetchState")
        end = APP_JS.index("async function copyTargetId", start)
        fetch_state = APP_JS[start:end]
        # A successful fetch clears a banner left by an earlier failure.
        success_at = fetch_state.index("const data = await apiGet(url);")
        clear_at = fetch_state.index('showErrorBanner("")', success_at)
        self.assertLess(success_at, clear_at)
        # Forced refreshes show progress; background polls do not toggle it.
        self.assertIn("if (forceRefresh) setRefreshLoading(true);", fetch_state)
        self.assertIn("if (forceRefresh) setRefreshLoading(false);", fetch_state)
        self.assertIn('"Refreshing..."', APP_JS)
        self.assertIn('"Updated "', APP_JS)

    def test_validate_bind_host_allows_loopback_only(self) -> None:
        self.assertEqual(validate_bind_host("127.0.0.1"), "127.0.0.1")
        self.assertEqual(validate_bind_host("localhost"), "localhost")
        self.assertEqual(validate_bind_host("::1"), "::1")
        with self.assertRaises(ValueError):
            validate_bind_host("0.0.0.0")
        with self.assertRaises(ValueError):
            validate_bind_host("192.168.1.10")

    def test_static_assets_csp_and_security_rejections(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg = make_cfg(root, owner_label="gui-test")
            adapters = {
                "ios": FakeAdapter("ios", [DeviceInfo("ios", "SIM-1", "iPhone 18 Pro", "Shutdown", "27.2")]),
                "android": FakeAdapter("android", [DeviceInfo("android", "Pixel_9", "Pixel_9", "Shutdown", "Android 15")]),
            }
            server = create_gui_server(cfg, adapters=adapters, free_pct_fn=lambda: 65, port=0)
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                port = server.actual_port
                token = server.controller.csrf_token
                origin = f"http://127.0.0.1:{port}"

                # Index page embeds CSRF token and strict CSP
                status, headers, raw = _request(port, "GET", "/")
                self.assertEqual(status, 200)
                self.assertIn("default-src 'self'", headers["content-security-policy"])
                self.assertEqual(headers["x-content-type-options"], "nosniff")
                self.assertIn(token, raw.decode("utf-8"))
                html_text = raw.decode("utf-8")
                self.assertIn("Start iOS", html_text)
                self.assertIn("Start Android", html_text)
                self.assertIn("Quick-start", html_text)
                self.assertIn("Other installed devices", html_text)
                self.assertNotIn("settings-panel", html_text)
                self.assertNotIn("onclick=", html_text)

                # CSS & JS assets served cleanly
                status, _, css = _request(port, "GET", "/styles.css")
                self.assertEqual(status, 200)
                self.assertIn("--bg", css.decode("utf-8"))
                status, _, js = _request(port, "GET", "/app.js")
                self.assertEqual(status, 200)
                self.assertIn("X-Mobpool-Token", js.decode("utf-8"))
                status, _, _ = _request(port, "GET", "/favicon.ico")
                self.assertEqual(status, 204)

                # Host header DNS rebinding rejected
                status, _, _ = _request(port, "GET", "/api/state", headers={"Host": "evil.example:8765"})
                self.assertEqual(status, 403)

                # Missing CSRF token rejected
                status, _, _ = _request(
                    port,
                    "POST",
                    "/api/init",
                    headers={"Origin": origin, "Content-Type": "application/json"},
                    body=b'{"platform":"all"}',
                )
                self.assertEqual(status, 403)

                # Wrong Origin rejected
                status, _, _ = _request(
                    port,
                    "POST",
                    "/api/init",
                    headers={
                        "Origin": "http://evil.example",
                        "X-Mobpool-Token": token,
                        "Content-Type": "application/json",
                    },
                    body=b'{"platform":"all"}',
                )
                self.assertEqual(status, 403)

                # Cross-site Sec-Fetch-Site rejected
                status, _, _ = _request(
                    port,
                    "POST",
                    "/api/init",
                    headers={
                        "Origin": origin,
                        "X-Mobpool-Token": token,
                        "Sec-Fetch-Site": "cross-site",
                        "Content-Type": "application/json",
                    },
                    body=b'{"platform":"all"}',
                )
                self.assertEqual(status, 403)

                # Wrong Content-Type rejected (415)
                status, _, _ = _request(
                    port,
                    "POST",
                    "/api/init",
                    headers={
                        "Origin": origin,
                        "X-Mobpool-Token": token,
                        "Content-Type": "text/plain",
                    },
                    body=b'{"platform":"all"}',
                )
                self.assertEqual(status, 415)

                # Invalid JSON rejected (400)
                status, _, _ = _request(
                    port,
                    "POST",
                    "/api/init",
                    headers={
                        "Origin": origin,
                        "X-Mobpool-Token": token,
                        "Content-Type": "application/json",
                    },
                    body=b"{not-json",
                )
                self.assertEqual(status, 400)

                # Unknown job returns 404
                status, _, _ = _request(port, "GET", "/api/jobs/doesnotexist")
                self.assertEqual(status, 404)
            finally:
                server.shutdown()
                server.server_close()

    def test_end_to_end_gui_lifecycle_ownership_and_cache(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            # Pretend CLI agent owns SIM-FOREIGN in the SAME workspace directory as GUI
            cfg_same_ws = make_cfg(root, owner_label="mobpool-gui", workspace=root / "shared-ws")
            ios = CountingAdapter(
                "ios",
                [
                    DeviceInfo("ios", "SIM-FOREIGN", "iPhone 17", "Booted", "27.2", runtime_id="SIM-FOREIGN"),
                    DeviceInfo("ios", "SIM-POOL", "iPhone 18 Pro", "Shutdown", "27.2"),
                ],
            )
            android = FakeAdapter(
                "android",
                [DeviceInfo("android", "Example_AVD_1", "Example_AVD_1", "Shutdown", "Android 15")],
            )
            write_claim(cfg_same_ws, "SIM-FOREIGN", "ios", owner="cli-agent", ttl_sec=600)

            server = create_gui_server(
                cfg_same_ws,
                adapters={"ios": ios, "android": android},
                free_pct_fn=lambda: 70,
                port=0,
                cache_ttl_sec=10.0,
            )
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                port = server.actual_port
                auth = {
                    "Origin": f"http://127.0.0.1:{port}",
                    "X-Mobpool-Token": server.controller.csrf_token,
                    "Sec-Fetch-Site": "same-origin",
                    "Content-Type": "application/json",
                }

                # State caches within TTL, refresh=1 bypasses cache
                status, _, raw1 = _request(port, "GET", "/api/state")
                self.assertEqual(status, 200)
                calls_after_first = ios.list_calls
                status, _, _ = _request(port, "GET", "/api/state")
                self.assertEqual(status, 200)
                self.assertEqual(ios.list_calls, calls_after_first)
                status, _, _ = _request(port, "GET", "/api/state?refresh=1")
                self.assertEqual(status, 200)
                self.assertGreater(ios.list_calls, calls_after_first)

                state = json.loads(raw1.decode("utf-8"))
                by_id = {d["device_id"]: d for d in state["devices"]}
                # GUI must NOT treat cli-agent's claim in the same workspace as self
                self.assertFalse(by_id["SIM-FOREIGN"]["owner"]["is_self"])

                # Releasing SIM-FOREIGN without force fails cleanly in async job
                status, _, raw = _request(
                    port,
                    "POST",
                    "/api/release",
                    headers=auth,
                    body=json.dumps({"device_id": "SIM-FOREIGN", "force": False}).encode(),
                )
                self.assertEqual(status, 202)
                job = _wait_job(port, json.loads(raw.decode())["job"]["id"])
                self.assertEqual(job["status"], "failed")
                self.assertTrue(job["data"].get("requires_force"))

                # Slimming booted SIM-FOREIGN without force is also blocked
                status, _, raw = _request(
                    port,
                    "POST",
                    "/api/slim",
                    headers=auth,
                    body=json.dumps({"device_id": "SIM-FOREIGN", "platform": "ios", "force": False}).encode(),
                )
                self.assertEqual(status, 202)
                job = _wait_job(port, json.loads(raw.decode())["job"]["id"])
                self.assertEqual(job["status"], "failed")
                self.assertTrue(job["data"].get("requires_force"))

                # Renewing SIM-FOREIGN (cli-agent's lease, same workspace) is blocked and leaves the lease alone
                lease_before = claim_path(cfg_same_ws, "SIM-FOREIGN").read_text(encoding="utf-8")
                status, _, raw = _request(
                    port,
                    "POST",
                    "/api/renew",
                    headers=auth,
                    body=json.dumps({"device_id": "SIM-FOREIGN", "ttl_sec": 7200}).encode(),
                )
                self.assertEqual(status, 400)
                renew_body = json.loads(raw.decode())
                self.assertFalse(renew_body["ok"])
                self.assertIn("BLOCKED", renew_body["error"])
                self.assertIn("cli-agent", renew_body["error"])
                self.assertEqual(
                    claim_path(cfg_same_ws, "SIM-FOREIGN").read_text(encoding="utf-8"), lease_before
                )

                # Adding same-workspace CLI claimed device (booted or shutdown) to pool is blocked
                write_claim(cfg_same_ws, "SIM-FOREIGN-OFF", "ios", owner="cli-agent", ttl_sec=600)
                ios.devices["SIM-FOREIGN-OFF"] = DeviceInfo(
                    "ios", "SIM-FOREIGN-OFF", "iPhone 16", "Shutdown", "27.2"
                )
                for foreign_id in ("SIM-FOREIGN", "SIM-FOREIGN-OFF"):
                    status, _, raw = _request(
                        port,
                        "POST",
                        "/api/pool",
                        headers=auth,
                        body=json.dumps(
                            {"platform": "ios", "device_id": foreign_id, "in_pool": True, "prepare": True}
                        ).encode(),
                    )
                    self.assertEqual(status, 202)
                    job = _wait_job(port, json.loads(raw.decode())["job"]["id"])
                    self.assertEqual(job["status"], "failed")
                    self.assertIn("BLOCKED", job["message"])
                self.assertEqual(ios.prepared, [])

                # Add SIM-POOL to pool, then acquire it through GUI
                status, _, raw = _request(
                    port,
                    "POST",
                    "/api/pool",
                    headers=auth,
                    body=json.dumps({"platform": "ios", "device_id": "SIM-POOL", "in_pool": True}).encode(),
                )
                self.assertEqual(status, 202)
                job = _wait_job(port, json.loads(raw.decode())["job"]["id"])
                self.assertEqual(job["status"], "succeeded")

                status, _, raw = _request(
                    port,
                    "POST",
                    "/api/acquire",
                    headers=auth,
                    body=json.dumps({"platform": "ios", "owner": "custom-gui-owner", "ttl_sec": 900}).encode(),
                )
                self.assertEqual(status, 202)
                job = _wait_job(port, json.loads(raw.decode())["job"]["id"])
                self.assertEqual(job["status"], "succeeded")
                self.assertEqual(job["data"]["device_id"], "SIM-POOL")

                # Renew SIM-POOL synchronously
                status, _, raw = _request(
                    port,
                    "POST",
                    "/api/renew",
                    headers=auth,
                    body=json.dumps({"device_id": "SIM-POOL", "ttl_sec": 1800}).encode(),
                )
                self.assertEqual(status, 200)
                self.assertTrue(json.loads(raw.decode())["ok"])

                # GUI remembers custom-gui-owner as self, so release succeeds without force
                status, _, raw = _request(
                    port,
                    "POST",
                    "/api/release",
                    headers=auth,
                    body=json.dumps({"device_id": "SIM-POOL", "keep_apps": True, "force": False}).encode(),
                )
                self.assertEqual(status, 202)
                job = _wait_job(port, json.loads(raw.decode())["job"]["id"])
                self.assertEqual(job["status"], "succeeded")
                self.assertEqual(ios.released, [("SIM-POOL", True)])
            finally:
                server.shutdown()
                server.server_close()

    def test_conflicting_in_flight_job_returns_409(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg = make_cfg(root)
            gate = threading.Event()
            ios = SlowBootAdapter(
                "ios",
                [DeviceInfo("ios", "SIM-1", "iPhone 18 Pro", "Shutdown", "27.2")],
                gate,
            )
            adapters = {"ios": ios, "android": FakeAdapter("android", [])}
            server = create_gui_server(cfg, adapters=adapters, free_pct_fn=lambda: 70, port=0)
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                port = server.actual_port
                auth = {
                    "Origin": f"http://127.0.0.1:{port}",
                    "X-Mobpool-Token": server.controller.csrf_token,
                    "Content-Type": "application/json",
                }
                status, _, raw = _request(
                    port,
                    "POST",
                    "/api/acquire",
                    headers=auth,
                    body=json.dumps({"platform": "ios", "device_id": "SIM-1", "allow_non_pool": True}).encode(),
                )
                self.assertEqual(status, 202)
                job_id = json.loads(raw.decode())["job"]["id"]
                self.assertTrue(ios.started.wait(timeout=3.0))

                # Second overlapping acquire on iOS returns 409 Conflict
                status, _, _ = _request(
                    port,
                    "POST",
                    "/api/acquire",
                    headers=auth,
                    body=json.dumps({"platform": "ios"}).encode(),
                )
                self.assertEqual(status, 409)

                # Release on same device while boot is in flight also returns 409 Conflict
                status, _, _ = _request(
                    port,
                    "POST",
                    "/api/release",
                    headers=auth,
                    body=json.dumps({"device_id": "SIM-1"}).encode(),
                )
                self.assertEqual(status, 409)

                # Pinning a device with prepare=True on the same platform while acquire is running also returns 409
                status, _, _ = _request(
                    port,
                    "POST",
                    "/api/pool",
                    headers=auth,
                    body=json.dumps(
                        {"platform": "ios", "device_id": "SIM-1", "in_pool": True, "prepare": True}
                    ).encode(),
                )
                self.assertEqual(status, 409)

                gate.set()
                job = _wait_job(port, job_id)
                self.assertEqual(job["status"], "succeeded")
            finally:
                gate.set()
                server.shutdown()
                server.server_close()

    def test_serve_gui_rejects_non_loopback_and_port_in_use(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = make_cfg(Path(tmp))
            adapters = {
                "ios": FakeAdapter("ios", []),
                "android": FakeAdapter("android", []),
            }
            buf = io.StringIO()
            with redirect_stdout(buf):
                rc = serve_gui(cfg, adapters=adapters, host="0.0.0.0", port=0, open_browser=False)
            self.assertEqual(rc, 2)
            self.assertIn("non-loopback", buf.getvalue())

            # Occupy a port and confirm serve_gui returns exit code 1 cleanly
            holder = create_gui_server(cfg, adapters=adapters, host="127.0.0.1", port=0)
            try:
                buf2 = io.StringIO()
                with redirect_stdout(buf2):
                    rc2 = serve_gui(
                        cfg,
                        adapters=adapters,
                        host="127.0.0.1",
                        port=holder.actual_port,
                        open_browser=False,
                    )
                self.assertEqual(rc2, 1)
                self.assertIn("already in use", buf2.getvalue())
            finally:
                holder.server_close()

    def test_stdin_watcher_waits_for_eof_then_calls_back(self) -> None:
        read_fd, write_fd = os.pipe()
        stream = os.fdopen(read_fd, "rb")
        called = threading.Event()
        watcher = threading.Thread(
            target=_watch_stdin_until_eof, args=(stream, called.set), daemon=True
        )
        watcher.start()
        try:
            os.write(write_fd, b"hello\n")
            self.assertFalse(called.wait(timeout=0.3))
        finally:
            os.close(write_fd)
        self.assertTrue(called.wait(timeout=5.0))
        watcher.join(timeout=5.0)
        self.assertFalse(watcher.is_alive())

    def test_serve_gui_exits_when_watched_stdin_reaches_eof(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = make_cfg(Path(tmp))
            adapters = {
                "ios": FakeAdapter("ios", []),
                "android": FakeAdapter("android", []),
            }
            read_fd, write_fd = os.pipe()
            stdin_stream = os.fdopen(read_fd, "rb")
            result: dict[str, int] = {}
            thread = threading.Thread(
                target=lambda: result.__setitem__(
                    "rc",
                    serve_gui(
                        cfg,
                        adapters=adapters,
                        host="127.0.0.1",
                        port=0,
                        open_browser=False,
                    ),
                ),
                daemon=True,
            )
            with patch.dict(os.environ, {GUI_WATCH_STDIN_ENV: "1"}), patch.object(
                sys, "stdin", stdin_stream
            ):
                thread.start()
                os.close(write_fd)
                thread.join(timeout=10.0)
            stdin_stream.close()
            self.assertFalse(thread.is_alive())
            self.assertEqual(result.get("rc"), 0)

    def _screen_server(self, tmp: str, ios, android=None):  # type: ignore[no-untyped-def]
        cfg = make_cfg(Path(tmp), owner_label="gui-test")
        server = create_gui_server(
            cfg,
            adapters={"ios": ios, "android": android or FakeAdapter("android", [])},
            free_pct_fn=lambda: 70,
            port=0,
        )
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        return cfg, server

    def test_screen_viewer_assets_and_csp(self) -> None:
        self.assertIn("blob:", CSP_HEADER.split("img-src", 1)[1].split(";", 1)[0])
        html_text = render_index_html("token", "mobpool-gui")
        for needed in ('id="screen-backdrop"', 'id="screen-image"', 'id="screen-status"'):
            self.assertIn(needed, html_text)
        self.assertIn("/api/screen?device_id=", APP_JS)
        start = APP_JS.index("async function loadScreenFrame")
        end = APP_JS.index("async function submitAction", start)
        load_frame = APP_JS[start:end]
        # The frame request carries the token, and polling is chained after
        # each response instead of running on a fixed interval.
        self.assertIn('"X-Mobpool-Token": CSRF_TOKEN', load_frame)
        self.assertIn("URL.revokeObjectURL", load_frame)
        self.assertNotIn("setInterval", APP_JS)
        # The image box must equal the drawn image (no letterboxing).
        self.assertNotIn("object-fit", STYLES_CSS.replace("No object-fit", ""))

    def test_screen_endpoint_requires_token_and_same_origin(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ios = ScreenAdapter(
                "ios",
                [DeviceInfo("ios", "SIM-A", "iPhone 17", "Booted", "27.2", runtime_id="SIM-A")],
            )
            _, server = self._screen_server(tmp, ios)
            try:
                port = server.actual_port
                token = server.controller.csrf_token
                path = "/api/screen?device_id=SIM-A"

                status, _, _ = _request(port, "GET", path)
                self.assertEqual(status, 403)
                status, _, _ = _request(port, "GET", path, headers={"X-Mobpool-Token": "wrong"})
                self.assertEqual(status, 403)
                status, _, _ = _request(
                    port,
                    "GET",
                    path,
                    headers={"X-Mobpool-Token": token, "Sec-Fetch-Site": "cross-site"},
                )
                self.assertEqual(status, 403)
                status, _, _ = _request(
                    port,
                    "GET",
                    path,
                    headers={"Host": "evil.example:8765", "X-Mobpool-Token": token},
                )
                self.assertEqual(status, 403)
                self.assertEqual(ios.capture_calls, [])

                status, headers, raw = _request(
                    port,
                    "GET",
                    path,
                    headers={"X-Mobpool-Token": token, "Sec-Fetch-Site": "same-origin"},
                )
                self.assertEqual(status, 200)
                self.assertEqual(headers["content-type"], "image/jpeg")
                self.assertEqual(headers["cache-control"], "no-store")
                self.assertTrue(raw.startswith(b"\xff\xd8"))
                self.assertEqual(ios.capture_calls, ["SIM-A"])

                status, _, _ = _request(
                    port, "GET", "/api/screen", headers={"X-Mobpool-Token": token}
                )
                self.assertEqual(status, 400)
            finally:
                server.shutdown()
                server.server_close()

    def test_screen_endpoint_ownership_and_device_state(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ios = ScreenAdapter(
                "ios",
                [
                    DeviceInfo("ios", "SIM-MINE", "iPhone 17", "Booted", "27.2", runtime_id="SIM-MINE"),
                    DeviceInfo("ios", "SIM-THEIRS", "iPhone 16", "Booted", "27.2", runtime_id="SIM-THEIRS"),
                    DeviceInfo("ios", "SIM-ORPHAN", "iPhone 15", "Booted", "27.2", runtime_id="SIM-ORPHAN"),
                    DeviceInfo("ios", "SIM-OFF", "iPhone 14", "Shutdown", "27.2"),
                ],
            )
            # No capture_screenshot on this adapter: capture is unsupported.
            android = FakeAdapter(
                "android",
                [DeviceInfo("android", "Pixel_9", "Pixel_9", "Booted", "Android 15", runtime_id="emulator-5554")],
            )
            cfg = make_cfg(Path(tmp), owner_label="gui-test")
            write_claim(cfg, "SIM-MINE", "ios", owner="gui-test", ttl_sec=600)
            write_claim(cfg, "SIM-THEIRS", "ios", owner="someone-else", ttl_sec=600)
            _, server = self._screen_server(tmp, ios, android)
            try:
                port = server.actual_port
                auth = {"X-Mobpool-Token": server.controller.csrf_token}

                def get(device_id: str) -> tuple[int, dict[str, object]]:
                    status, headers, raw = _request(
                        port, "GET", f"/api/screen?device_id={device_id}", headers=auth
                    )
                    if headers["content-type"].startswith("application/json"):
                        return status, json.loads(raw.decode("utf-8"))
                    return status, {}

                self.assertEqual(get("SIM-MINE")[0], 200)
                self.assertEqual(get("SIM-ORPHAN")[0], 200)

                status, body = get("SIM-THEIRS")
                self.assertEqual((status, body["code"]), (403, "not_owner"))
                self.assertIn("someone-else", str(body["error"]))
                self.assertNotIn("SIM-THEIRS", ios.capture_calls)

                status, body = get("SIM-OFF")
                self.assertEqual((status, body["code"]), (409, "not_running"))
                status, body = get("NOPE")
                self.assertEqual((status, body["code"]), (404, "not_found"))
                status, body = get("Pixel_9")
                self.assertEqual((status, body["code"]), (501, "unsupported"))

                # A capture that fails or times out is a 502, not a crash.
                ios.error = subprocess.TimeoutExpired(cmd="simctl", timeout=5)
                time.sleep(SCREEN_FRAME_TTL_SEC + 0.05)
                status, body = get("SIM-MINE")
                self.assertEqual((status, body["code"]), (502, "failed"))
                self.assertIn("timed out", str(body["error"]))
            finally:
                server.shutdown()
                server.server_close()

    def test_screen_capture_is_single_flight_per_device(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ios = ScreenAdapter(
                "ios",
                [DeviceInfo("ios", "SIM-A", "iPhone 17", "Booted", "27.2", runtime_id="SIM-A")],
            )
            ios.gate = threading.Event()
            _, server = self._screen_server(tmp, ios)
            try:
                port = server.actual_port
                auth = {"X-Mobpool-Token": server.controller.csrf_token}
                results: list[tuple[int, bytes]] = []

                def fetch() -> None:
                    status, _, raw = _request(
                        port, "GET", "/api/screen?device_id=SIM-A", headers=auth
                    )
                    results.append((status, raw))

                threads = [threading.Thread(target=fetch) for _ in range(4)]
                threads[0].start()
                self.assertTrue(ios.started.wait(timeout=2.0))
                for thread in threads[1:]:
                    thread.start()
                time.sleep(0.2)
                # Followers wait on the in-flight capture instead of spawning more.
                self.assertEqual(len(ios.capture_calls), 1)
                ios.gate.set()
                for thread in threads:
                    thread.join(timeout=5.0)

                self.assertEqual([status for status, _ in results], [200] * 4)
                self.assertEqual(len({raw for _, raw in results}), 1)
                self.assertEqual(len(ios.capture_calls), 1)
                # Polling frames never re-list devices: only the cached state did.
                self.assertEqual(ios.list_available_calls, 1)

                # Once the shared frame is stale, the next request captures again.
                time.sleep(SCREEN_FRAME_TTL_SEC + 0.05)
                fetch()
                self.assertEqual(len(ios.capture_calls), 2)

                # Past the dashboard cache TTL the frame still reuses the last
                # snapshot instead of blocking on a slow device re-listing.
                with server.controller._state_lock:
                    server.controller._cached_at -= 10.0
                time.sleep(SCREEN_FRAME_TTL_SEC + 0.05)
                fetch()
                self.assertEqual(len(ios.capture_calls), 3)
                self.assertEqual(ios.list_available_calls, 1)

                # A lease another session takes is honoured on the next frame,
                # even though the snapshot still says the device is unowned.
                write_claim(server.controller.cfg, "SIM-A", "ios", owner="agent-b", ttl_sec=600)
                time.sleep(SCREEN_FRAME_TTL_SEC + 0.05)
                status, _, raw = _request(
                    port, "GET", "/api/screen?device_id=SIM-A", headers=auth
                )
                self.assertEqual(status, 403)
                self.assertIn("agent-b", raw.decode("utf-8"))
                self.assertEqual(len(ios.capture_calls), 3)
                self.assertEqual(ios.list_available_calls, 1)

                # A snapshot older than the screen limit is refreshed.
                with server.controller._state_lock:
                    server.controller._cached_at -= 60.0
                _request(port, "GET", "/api/screen?device_id=SIM-A", headers=auth)
                self.assertEqual(ios.list_available_calls, 2)
            finally:
                server.shutdown()
                server.server_close()

    def test_screen_input_assets(self) -> None:
        html_text = render_index_html("token", "mobpool-gui")
        for needed in ('id="screen-controls"', 'id="screen-text"', 'id="screen-key-back"'):
            self.assertIn(needed, html_text)
        for key in ("back", "home", "recents", "delete", "enter"):
            self.assertIn(f'id="screen-key-{key}"', html_text)
        self.assertIn('apiPost("/api/input"', APP_JS)
        # Controls are offered only for devices this GUI reserved.
        self.assertIn('dev.owner.is_self && dev.owner.source === "mobpool"', APP_JS)
        # Which platform can be controlled, and with which keys, comes from the server.
        self.assertIn("Boolean(dev.can_input)", APP_JS)
        self.assertIn("dev.input_keys", APP_JS)
        self.assertNotIn('dev.platform === "android"', APP_JS)

    def test_input_endpoint_controls_own_ios_simulator_from_jpeg_frames(self) -> None:
        class IOSInputAdapter(InputAdapter):
            input_keys = frozenset({"home", "enter", "delete"})
            axe_installed = True

            def input_capability(self) -> tuple[bool, str]:
                return (True, "axe") if self.axe_installed else (False, "install AXe")

            def capture_screenshot(self, device_id: str) -> tuple[bytes, str]:
                self.capture_calls.append(device_id)
                return FAKE_JPEG_1206X2622, "image/jpeg"

        with tempfile.TemporaryDirectory() as tmp:
            ios = IOSInputAdapter(
                "ios",
                [DeviceInfo("ios", "SIM-MINE", "iPhone 17", "Booted", "27.2", runtime_id="SIM-MINE")],
            )
            android = InputAdapter("android", [])
            cfg = make_cfg(Path(tmp), owner_label="gui-test")
            write_claim(cfg, "SIM-MINE", "ios", owner="gui-test", ttl_sec=600)
            _, server = self._screen_server(tmp, ios, android)
            try:
                port = server.actual_port
                token = server.controller.csrf_token
                headers = {
                    "Origin": f"http://127.0.0.1:{port}",
                    "Content-Type": "application/json",
                    "X-Mobpool-Token": token,
                }

                def post(payload: dict[str, object]) -> tuple[int, dict[str, object]]:
                    status, _, raw = _request(
                        port, "POST", "/api/input", headers=headers,
                        body=json.dumps({"device_id": "SIM-MINE", **payload}).encode("utf-8"),
                    )
                    return status, json.loads(raw.decode("utf-8"))

                state = server.controller.get_state()
                row = next(d for d in state["devices"] if d["device_id"] == "SIM-MINE")
                self.assertTrue(row["can_input"])
                self.assertEqual(row["input_keys"], ["delete", "enter", "home"])

                status, _, _ = _request(
                    port, "GET", "/api/screen?device_id=SIM-MINE",
                    headers={"X-Mobpool-Token": token},
                )
                self.assertEqual(status, 200)
                # The JPEG frame's own size is what the click maps onto.
                self.assertEqual(post({"type": "tap", "x": 0.5, "y": 0.5}), (200, {"ok": True}))
                self.assertEqual(post({"type": "key", "key": "home"})[0], 200)
                self.assertEqual(
                    ios.inputs,
                    [
                        ("SIM-MINE", {"type": "tap", "x": 603, "y": 1311}),
                        ("SIM-MINE", {"type": "key", "key": "home"}),
                    ],
                )
                # iOS has no Back or Recents: refused before reaching the device.
                for key in ("back", "recents"):
                    status, body = post({"type": "key", "key": key})
                    self.assertEqual((status, body["code"]), (400, "invalid"))
                self.assertEqual(len(ios.inputs), 2)

                # AXe removed: the next input is refused as unsupported, not as a failure.
                ios.axe_installed = False
                status, body = post({"type": "key", "key": "home"})
                self.assertEqual((status, body["code"]), (501, "unsupported"))
                self.assertIn("install AXe", str(body["error"]))
                self.assertEqual(len(ios.inputs), 2)
            finally:
                server.shutdown()
                server.server_close()

    def test_input_endpoint_forwards_to_own_android_device_only(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            android = InputAdapter(
                "android",
                [
                    DeviceInfo("android", "Pixel_MINE", "Pixel_MINE", "Booted", "Android 15", runtime_id="emulator-5554"),
                    DeviceInfo("android", "Pixel_ORPHAN", "Pixel_ORPHAN", "Booted", "Android 15", runtime_id="emulator-5556"),
                    DeviceInfo("android", "Pixel_THEIRS", "Pixel_THEIRS", "Booted", "Android 15", runtime_id="emulator-5558"),
                ],
            )
            # View works here, but this adapter has no send_input (like iOS today).
            ios = ScreenAdapter(
                "ios",
                [DeviceInfo("ios", "SIM-MINE", "iPhone 17", "Booted", "27.2", runtime_id="SIM-MINE")],
            )
            cfg = make_cfg(Path(tmp), owner_label="gui-test")
            write_claim(cfg, "Pixel_MINE", "android", owner="gui-test", ttl_sec=600)
            write_claim(cfg, "Pixel_THEIRS", "android", owner="someone-else", ttl_sec=600)
            write_claim(cfg, "SIM-MINE", "ios", owner="gui-test", ttl_sec=600)
            _, server = self._screen_server(tmp, ios, android)
            try:
                port = server.actual_port
                token = server.controller.csrf_token
                origin = f"http://127.0.0.1:{port}"

                def post(payload: dict[str, object], with_token: bool = True) -> tuple[int, dict[str, object]]:
                    headers = {"Origin": origin, "Content-Type": "application/json"}
                    if with_token:
                        headers["X-Mobpool-Token"] = token
                    status, _, raw = _request(
                        port, "POST", "/api/input", headers=headers,
                        body=json.dumps(payload).encode("utf-8"),
                    )
                    return status, json.loads(raw.decode("utf-8"))

                tap = {"device_id": "Pixel_MINE", "type": "tap", "x": 0.5, "y": 0.25}
                self.assertEqual(post(tap, with_token=False)[0], 403)

                # Touches need the frame the user is looking at to map onto.
                status, body = post(tap)
                self.assertEqual((status, body["code"]), (501, "unsupported"))
                # Keys and text do not depend on a frame.
                self.assertEqual(post({"device_id": "Pixel_MINE", "type": "key", "key": "back"})[0], 200)

                status, _, _ = _request(
                    port, "GET", "/api/screen?device_id=Pixel_MINE",
                    headers={"X-Mobpool-Token": token},
                )
                self.assertEqual(status, 200)
                self.assertEqual(post(tap), (200, {"ok": True}))
                self.assertEqual(
                    post({"device_id": "Pixel_MINE", "type": "text", "text": "hi there"})[0], 200
                )
                self.assertEqual(
                    android.inputs,
                    [
                        ("emulator-5554", {"type": "key", "key": "back"}),
                        ("emulator-5554", {"type": "tap", "x": 540, "y": 600}),
                        ("emulator-5554", {"type": "text", "text": "hi there"}),
                    ],
                )

                status, body = post({"device_id": "Pixel_MINE", "type": "text", "text": "한글"})
                self.assertEqual((status, body["code"]), (400, "invalid"))
                status, body = post({"device_id": "Pixel_MINE", "type": "tap", "x": 7, "y": 0.5})
                self.assertEqual((status, body["code"]), (400, "invalid"))

                # Viewable but not controllable: unowned, foreign, unsupported platform.
                key = {"type": "key", "key": "home"}
                status, body = post({"device_id": "Pixel_ORPHAN", **key})
                self.assertEqual((status, body["code"]), (403, "not_owner"))
                status, body = post({"device_id": "Pixel_THEIRS", **key})
                self.assertEqual((status, body["code"]), (403, "not_owner"))
                self.assertIn("someone-else", str(body["error"]))
                status, body = post({"device_id": "SIM-MINE", **key})
                self.assertEqual((status, body["code"]), (501, "unsupported"))
                status, body = post({"device_id": "NOPE", **key})
                self.assertEqual((status, body["code"]), (404, "not_found"))
                self.assertEqual(post(key)[0], 400)
                self.assertEqual(len(android.inputs), 3)

                # Lease handed to another session: input stops on the next request,
                # even though the cached snapshot still shows it as ours.
                write_claim(cfg, "Pixel_MINE", "android", owner="agent-b", ttl_sec=600)
                status, body = post(tap)
                self.assertEqual((status, body["code"]), (403, "not_owner"))
                # Lease gone entirely: also refused.
                claim_path(cfg, "Pixel_MINE").unlink()
                status, body = post(tap)
                self.assertEqual((status, body["code"]), (403, "not_owner"))
                self.assertEqual(len(android.inputs), 3)
            finally:
                server.shutdown()
                server.server_close()


if __name__ == "__main__":
    unittest.main()
