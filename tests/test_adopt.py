"""Reserving an already running, unowned device ("Control" in View screen)."""

from __future__ import annotations

import json
import os
from pathlib import Path
import tempfile
import threading
import time
import unittest
from unittest import mock

from mobpool.claims import claim_path, read_active_claim, write_claim
from mobpool.events import append_event, read_events
from mobpool.gui import create_gui_server
from mobpool.gui_assets import APP_JS, STYLES_CSS, render_index_html
from mobpool.lock import LockTimeoutError
from mobpool.platforms.base import DeviceInfo
from mobpool.pool_store import save_pools
from mobpool.procs import ProcessRow, read_process_table
from mobpool.service import adopt_device, release_device
from mobpool.stale import VERDICT_CANDIDATE, VERDICT_KEEP, collect_stale
from tests.test_claims import make_cfg
from tests.test_cli import FakeAdapter
from tests.test_gui import InputAdapter, _request

LIVE_PID = 4242
LIVE_START = 500.0
LIVE_ANCESTORS = [{"pid": LIVE_PID, "start_time": LIVE_START, "command": "/bin/agent-a"}]
LIVE_TABLE = {
    LIVE_PID: ProcessRow(pid=LIVE_PID, ppid=1, start_time=LIVE_START, command="/bin/agent-a")
}
DEAD_TABLE: dict[int, ProcessRow] = {}


class AppRunningAdapter(FakeAdapter):
    def is_app_running(self, device_id: str) -> bool:
        return True


def ios_device(device_id: str, state: str = "Booted") -> DeviceInfo:
    return DeviceInfo("ios", device_id, f"{device_id} name", state, "27.2", runtime_id=device_id)


def adapters_with(ios: FakeAdapter, android: FakeAdapter | None = None) -> dict[str, FakeAdapter]:
    return {"ios": ios, "android": android or FakeAdapter("android", [])}


def expired_acquire(cfg, device_id: str, owner: str = "agent-a") -> None:
    """A lease that ran out without a release, recorded by a live session."""
    append_event(
        cfg,
        "acquire",
        device_id=device_id,
        platform="ios",
        owner=owner,
        workspace="/tmp/ws-a",
        ttl_sec=3600,
        expires_at=time.time() - 60.0,
        ancestors=LIVE_ANCESTORS,
    )


class TestAdoptDevice(unittest.TestCase):
    def test_reserves_running_unowned_device_without_touching_it(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = make_cfg(Path(tmp), owner_label="me")
            ios = FakeAdapter("ios", [ios_device("SIM-1")])
            result = adopt_device(
                cfg, adapters_with(ios), "SIM-1", ttl_sec=900, owner="me",
                process_table=DEAD_TABLE,
            )
            self.assertTrue(result.ok, result.message)
            self.assertIn("RESERVED SIM-1", result.message)
            claim = read_active_claim(cfg, "SIM-1")
            self.assertIsNotNone(claim)
            self.assertEqual((claim.owner, claim.ttl_sec, claim.platform), ("me", 900, "ios"))
            # Nothing was booted, prepared or shut down, and it need not be in a pool.
            self.assertEqual((ios.prepared, ios.released), ([], []))
            events = read_events(cfg, device_id="SIM-1")
            self.assertEqual([e["event"] for e in events], ["acquire"])
            self.assertTrue(events[0]["adopted"])

    def test_runtime_id_resolves_to_device_id(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = make_cfg(Path(tmp), owner_label="me")
            android = FakeAdapter(
                "android",
                [DeviceInfo("android", "Pixel_A", "Pixel_A", "Booted", "Android 15", runtime_id="emulator-5554")],
            )
            result = adopt_device(
                cfg, adapters_with(FakeAdapter("ios", []), android), "emulator-5554",
                ttl_sec=None, owner="me", process_table=DEAD_TABLE,
            )
            self.assertTrue(result.ok, result.message)
            self.assertEqual(result.data["device_id"], "Pixel_A")
            self.assertTrue(claim_path(cfg, "Pixel_A").exists())
            self.assertFalse(claim_path(cfg, "emulator-5554").exists())

    def test_refuses_unknown_and_shut_down_devices(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = make_cfg(Path(tmp), owner_label="me")
            ios = FakeAdapter("ios", [ios_device("SIM-OFF", "Shutdown")])
            unknown = adopt_device(cfg, adapters_with(ios), "NOPE", None, "me", process_table=DEAD_TABLE)
            self.assertEqual((unknown.ok, unknown.exit_code), (False, 2))
            off = adopt_device(cfg, adapters_with(ios), "SIM-OFF", None, "me", process_table=DEAD_TABLE)
            self.assertFalse(off.ok)
            self.assertEqual(off.data["code"], "not_running")
            self.assertIsNone(read_active_claim(cfg, "SIM-OFF"))

    def test_refuses_device_owned_by_another_session_even_with_force(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = make_cfg(Path(tmp), owner_label="me")
            ios = FakeAdapter("ios", [ios_device("SIM-1")])
            write_claim(cfg, "SIM-1", "ios", owner="agent-b", ttl_sec=600, workspace="/tmp/other")
            before = claim_path(cfg, "SIM-1").read_text(encoding="utf-8")
            for force in (False, True):
                result = adopt_device(
                    cfg, adapters_with(ios), "SIM-1", None, "me", force=force,
                    match_workspace=False, self_owners={"me"}, process_table=DEAD_TABLE,
                )
                self.assertFalse(result.ok)
                self.assertEqual(result.data["code"], "owned")
                self.assertIn("agent-b", result.message)
            self.assertEqual(claim_path(cfg, "SIM-1").read_text(encoding="utf-8"), before)
            self.assertEqual(read_events(cfg, device_id="SIM-1"), [])

    def test_refuses_device_running_the_configured_app(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = make_cfg(Path(tmp), owner_label="me")
            self.assertTrue(cfg.app_id)
            ios = AppRunningAdapter("ios", [ios_device("SIM-1")])
            result = adopt_device(
                cfg, adapters_with(ios), "SIM-1", None, "me", force=True,
                process_table=DEAD_TABLE,
            )
            self.assertFalse(result.ok)
            self.assertEqual(result.data["code"], "owned")
            self.assertIsNone(read_active_claim(cfg, "SIM-1"))

    def test_already_own_reservation_is_left_alone(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = make_cfg(Path(tmp), owner_label="me")
            ios = FakeAdapter("ios", [ios_device("SIM-1")])
            write_claim(cfg, "SIM-1", "ios", owner="me", ttl_sec=600, workspace="")
            before = claim_path(cfg, "SIM-1").read_text(encoding="utf-8")
            result = adopt_device(
                cfg, adapters_with(ios), "SIM-1", 7200, "me",
                match_workspace=False, self_owners={"me"}, process_table=DEAD_TABLE,
            )
            self.assertTrue(result.ok)
            self.assertTrue(result.data["already_reserved"])
            self.assertEqual(claim_path(cfg, "SIM-1").read_text(encoding="utf-8"), before)

    def test_expired_lease_with_live_session_needs_force(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = make_cfg(Path(tmp), owner_label="me")
            ios = FakeAdapter("ios", [ios_device("SIM-1")])
            expired_acquire(cfg, "SIM-1")
            blocked = adopt_device(
                cfg, adapters_with(ios), "SIM-1", None, "me",
                self_owners={"me"}, process_table=LIVE_TABLE,
            )
            self.assertFalse(blocked.ok)
            self.assertEqual(blocked.data["code"], "previous_holder_alive")
            self.assertTrue(blocked.data["requires_force"])
            self.assertEqual(blocked.data["previous"]["owner"], "agent-a")
            self.assertEqual(blocked.data["previous"]["commands"], ["agent-a"])
            self.assertIsNone(read_active_claim(cfg, "SIM-1"))

            forced = adopt_device(
                cfg, adapters_with(ios), "SIM-1", None, "me", force=True,
                self_owners={"me"}, process_table=LIVE_TABLE,
            )
            self.assertTrue(forced.ok, forced.message)
            self.assertEqual(read_active_claim(cfg, "SIM-1").owner, "me")

    def test_expired_lease_is_free_when_session_died_was_released_or_was_ours(self) -> None:
        cases = {
            "session died": ("agent-a", False, DEAD_TABLE),
            "released": ("agent-a", True, LIVE_TABLE),
            "our own lease": ("me", False, LIVE_TABLE),
        }
        for label, (owner, released, table) in cases.items():
            with self.subTest(label), tempfile.TemporaryDirectory() as tmp:
                cfg = make_cfg(Path(tmp), owner_label="me")
                ios = FakeAdapter("ios", [ios_device("SIM-1")])
                expired_acquire(cfg, "SIM-1", owner=owner)
                if released:
                    append_event(cfg, "release", device_id="SIM-1", platform="ios", owner=owner)
                result = adopt_device(
                    cfg, adapters_with(ios), "SIM-1", None, "me",
                    self_owners={"me"}, process_table=table,
                )
                self.assertTrue(result.ok, result.message)

    def test_lock_timeout_fails_without_writing(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = make_cfg(Path(tmp), owner_label="me")
            ios = FakeAdapter("ios", [ios_device("SIM-1")])

            def busy_lock(_config_dir):  # type: ignore[no-untyped-def]
                raise LockTimeoutError("Could not get the state lock.")

            with mock.patch("mobpool.service.state_lock", busy_lock):
                result = adopt_device(
                    cfg, adapters_with(ios), "SIM-1", None, "me", process_table=DEAD_TABLE
                )
            self.assertFalse(result.ok)
            self.assertIn("state lock", result.message)
            self.assertIsNone(read_active_claim(cfg, "SIM-1"))
            self.assertEqual(read_events(cfg, device_id="SIM-1"), [])

    def test_reserved_device_can_be_stopped_like_any_own_device(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = make_cfg(Path(tmp), owner_label="me")
            ios = FakeAdapter("ios", [ios_device("SIM-1")])
            adapters = adapters_with(ios)
            self.assertTrue(
                adopt_device(cfg, adapters, "SIM-1", None, "me", process_table=DEAD_TABLE).ok
            )
            released = release_device(cfg, adapters, "SIM-1", keep_apps=True, force=False)
            self.assertTrue(released.ok, released.message)
            self.assertIsNone(read_active_claim(cfg, "SIM-1"))


class TestAdoptStartsNewLeaseCycle(unittest.TestCase):
    """`mobpool stale` must judge the adopted lease, not the one before it."""

    def test_stale_report_follows_the_adopted_lease(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = make_cfg(Path(tmp), owner_label="me", stale_after_min=60)
            save_pools(cfg, {"ios": ["SIM-1"], "android": []})
            ios = FakeAdapter("ios", [ios_device("SIM-1")])
            adapters = adapters_with(ios)
            # Earlier cycle: leased by agent-a and released on purpose.
            expired_acquire(cfg, "SIM-1")
            append_event(cfg, "release", device_id="SIM-1", platform="ios", owner="agent-a")

            me = os.getpid()
            own_table = {me: ProcessRow(pid=me, ppid=1, start_time=900.0, command="/bin/gui")}
            self.assertTrue(
                adopt_device(cfg, adapters, "SIM-1", 600, "me", process_table=own_table).ok
            )
            # The lease ran out and was pruned; the GUI that took it is gone.
            claim_path(cfg, "SIM-1").unlink()
            later = time.time() + 3 * 3600

            def verdict(table):  # type: ignore[no-untyped-def]
                rows = collect_stale(
                    cfg, adapters, now=later, process_table=table, record_events=False
                )
                self.assertEqual(len(rows), 1)
                return rows[0]

            dead = verdict(DEAD_TABLE)
            self.assertEqual(dead.verdict, VERDICT_CANDIDATE, dead.reason)
            self.assertEqual(dead.last_owner, "me")
            alive = verdict(own_table)
            self.assertEqual(alive.verdict, VERDICT_KEEP, alive.reason)


class TestAdoptEndpoint(unittest.TestCase):
    def _serve(self, cfg, ios, android):  # type: ignore[no-untyped-def]
        server = create_gui_server(
            cfg, adapters={"ios": ios, "android": android}, free_pct_fn=lambda: 70, port=0
        )
        threading.Thread(target=server.serve_forever, daemon=True).start()
        return server

    def test_adopt_then_control_over_http(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            android = InputAdapter(
                "android",
                [
                    DeviceInfo("android", "Pixel_ORPHAN", "Pixel_ORPHAN", "Booted", "Android 15", runtime_id="emulator-5554"),
                    DeviceInfo("android", "Pixel_THEIRS", "Pixel_THEIRS", "Booted", "Android 15", runtime_id="emulator-5556"),
                    DeviceInfo("android", "Pixel_EXPIRED", "Pixel_EXPIRED", "Booted", "Android 15", runtime_id="emulator-5558"),
                ],
            )
            cfg = make_cfg(Path(tmp), owner_label="gui-test")
            write_claim(cfg, "Pixel_THEIRS", "android", owner="someone-else", ttl_sec=600)
            # A previous holder whose recorded process is this very test process.
            me = os.getpid()
            row = read_process_table().get(me)
            self.assertIsNotNone(row)
            append_event(
                cfg, "acquire", device_id="Pixel_EXPIRED", platform="android",
                owner="agent-a", ttl_sec=3600, expires_at=time.time() - 60.0,
                ancestors=[{"pid": me, "start_time": row.start_time, "command": "/bin/agent-a"}],
            )
            server = self._serve(cfg, FakeAdapter("ios", []), android)
            try:
                port = server.actual_port
                token = server.controller.csrf_token
                origin = f"http://127.0.0.1:{port}"

                def post(path: str, payload: dict[str, object], with_token: bool = True):  # type: ignore[no-untyped-def]
                    headers = {"Origin": origin, "Content-Type": "application/json"}
                    if with_token:
                        headers["X-Mobpool-Token"] = token
                    status, _, raw = _request(
                        port, "POST", path, headers=headers,
                        body=json.dumps(payload).encode("utf-8"),
                    )
                    return status, json.loads(raw.decode("utf-8"))

                key = {"type": "key", "key": "home"}
                # Before: no reservation, so input is refused.
                status, body = post("/api/input", {"device_id": "Pixel_ORPHAN", **key})
                self.assertEqual((status, body["code"]), (403, "not_owner"))

                self.assertEqual(post("/api/adopt", {"device_id": "Pixel_ORPHAN"}, with_token=False)[0], 403)
                self.assertEqual(post("/api/adopt", {})[0], 400)
                self.assertEqual(post("/api/adopt", {"device_id": "NOPE"})[0], 400)

                status, body = post("/api/adopt", {"device_id": "Pixel_ORPHAN"})
                self.assertEqual(status, 200, body)
                self.assertTrue(body["ok"])
                self.assertEqual(read_active_claim(cfg, "Pixel_ORPHAN").owner, server.controller.default_owner)

                # After: the same input now reaches the device, and the row is ours.
                status, body = post("/api/input", {"device_id": "Pixel_ORPHAN", **key})
                self.assertEqual(status, 200, body)
                self.assertEqual(android.inputs, [("emulator-5554", {"type": "key", "key": "home"})])
                status, _, raw = _request(port, "GET", "/api/state?refresh=1")
                rows = {d["device_id"]: d for d in json.loads(raw.decode("utf-8"))["devices"]}
                self.assertTrue(rows["Pixel_ORPHAN"]["owner"]["is_self"])

                # Another session's device stays theirs, forced or not.
                for force in (False, True):
                    status, body = post("/api/adopt", {"device_id": "Pixel_THEIRS", "force": force})
                    self.assertEqual(status, 409)
                    self.assertIn("someone-else", body["error"])
                self.assertEqual(read_active_claim(cfg, "Pixel_THEIRS").owner, "someone-else")

                # Lease ran out but its session is alive: asks once more, then allows.
                status, body = post("/api/adopt", {"device_id": "Pixel_EXPIRED"})
                self.assertEqual(status, 409)
                self.assertTrue(body["data"]["requires_force"])
                self.assertEqual(body["data"]["previous"]["owner"], "agent-a")
                self.assertIsNone(read_active_claim(cfg, "Pixel_EXPIRED"))
                status, body = post("/api/adopt", {"device_id": "Pixel_EXPIRED", "force": True})
                self.assertEqual(status, 200, body)
            finally:
                server.shutdown()
                server.server_close()

    def test_viewer_assets_offer_control_and_never_select_the_frame(self) -> None:
        html_text = render_index_html("token", "mobpool-gui")
        self.assertIn('id="screen-adopt"', html_text)
        self.assertIn('"/api/adopt"', APP_JS)
        # The frame is unselectable in every mode, not only when interactive.
        base_rule = STYLES_CSS.split(".screen-image {", 1)[1].split("}", 1)[0]
        self.assertIn("user-select: none", base_rule)
        self.assertIn("-webkit-user-drag: none", base_rule)
        # The confirm dialog must stack above the screen viewer it opens from.
        backdrop_z = int(STYLES_CSS.split(".modal-backdrop {", 1)[1].split("z-index:", 1)[1].split(";", 1)[0])
        confirm_z = int(STYLES_CSS.split("#modal-backdrop {", 1)[1].split("z-index:", 1)[1].split(";", 1)[0])
        self.assertGreater(confirm_z, backdrop_z)
        # Control is offered only for an unowned device whose platform takes input,
        # and an open viewer is re-evaluated after every state refresh.
        self.assertIn("const canAdopt = !dev.owner && canInput;", APP_JS)
        fetch_state = APP_JS.split("async function fetchState", 1)[1].split("\n  }\n", 1)[0]
        self.assertIn("syncScreenViewer();", fetch_state)
        self.assertNotIn("start the device from mobpool to control it", APP_JS)


if __name__ == "__main__":
    unittest.main()
