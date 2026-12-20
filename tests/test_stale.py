"""Tests for the read-only stale report (`mobpool stale`)."""

from __future__ import annotations

import io
import json
from contextlib import redirect_stdout
from pathlib import Path
import tempfile
import unittest

from mobpool.claims import write_claim
from mobpool.cli import run_cli
from mobpool.events import EVENT_STALE_SEEN, append_event, read_events
from mobpool.platforms.base import DeviceInfo
from mobpool.pool_store import save_pools
from mobpool.procs import ProcessRow
from mobpool.stale import (
    REASON_ANCESTOR_ALIVE,
    REASON_APP_RUNNING,
    REASON_CLAIM_ACTIVE,
    REASON_FOREIGN_OWNER,
    REASON_NO_ANCESTORS,
    REASON_NO_EXPIRY,
    REASON_NO_HISTORY,
    REASON_NOT_EXPIRED,
    VERDICT_CANDIDATE,
    VERDICT_KEEP,
    collect_stale,
)
from tests.test_claims import make_cfg

NOW = 1_000_000.0


class RecordingAdapter:
    """Fake adapter that remembers any state change it was asked to make."""

    def __init__(
        self,
        platform: str,
        devices: list[DeviceInfo],
        app_running_ids: tuple[str, ...] = (),
    ) -> None:
        self.platform = platform
        self.devices = {d.device_id: d for d in devices}
        self.app_running_ids = set(app_running_ids)
        self.released: list[str] = []
        self.prepared: list[str] = []
        self.booted_calls = 0

    def is_available(self) -> tuple[bool, str]:
        return True, "ok"

    def list_available(self) -> list[DeviceInfo]:
        return list(self.devices.values())

    def list_booted(self) -> list[DeviceInfo]:
        self.booted_calls += 1
        return [d for d in self.devices.values() if d.state == "Booted"]

    def select_pool(self, count: int, owned_ids: set[str]) -> list[str]:
        return []

    def prepare_pool_device(self, device_id: str) -> None:
        self.prepared.append(device_id)

    def boot_and_slim(self, device_id: str) -> str:
        return device_id

    def slim_device(self, device_id: str) -> str:
        return f"slimmed {device_id}"

    def release_device(self, device_id: str, keep_apps: bool = False) -> bool:
        self.released.append(device_id)
        return True

    def is_app_running(self, device_id: str) -> bool:
        return device_id in self.app_running_ids

    def shutdown_hint(self, device: DeviceInfo) -> str:
        return f"shutdown {device.target_id}"


def booted(device_id: str, platform: str = "ios") -> DeviceInfo:
    return DeviceInfo(platform, device_id, f"{device_id} name", "Booted", "27.2")


def make_scenario(
    root: Path,
    *,
    devices: list[DeviceInfo] | None = None,
    pool_ids: tuple[str, ...] = ("SIM-1",),
    app_running_ids: tuple[str, ...] = (),
    stale_after_min: int = 60,
) -> tuple[object, dict[str, RecordingAdapter]]:
    cfg = make_cfg(root, stale_after_min=stale_after_min)
    save_pools(cfg, {"ios": list(pool_ids), "android": []})
    adapter = RecordingAdapter(
        "ios", devices if devices is not None else [booted("SIM-1")], app_running_ids
    )
    return cfg, {"ios": adapter, "android": RecordingAdapter("android", [])}


def acquire_event(
    cfg,
    device_id: str = "SIM-1",
    *,
    expires_at: float | None = NOW - 7200.0,
    ancestors: list[dict[str, object]] | None = None,
    owner: str = "agent-a",
    workspace: str = "/tmp/ws-a",
) -> None:
    fields: dict[str, object] = {}
    if expires_at is not None:
        fields["expires_at"] = expires_at
    if ancestors is not None:
        fields["ancestors"] = ancestors
    append_event(
        cfg,
        "acquire",
        device_id=device_id,
        platform="ios",
        owner=owner,
        workspace=workspace,
        session="sess-1",
        ttl_sec=3600,
        **fields,
    )


DEAD_ANCESTORS = [{"pid": 100, "start_time": 1000.0, "command": "mobpool"}]
ALIVE_TABLE = {100: ProcessRow(100, 1, 1000.0, "mobpool")}
DEAD_TABLE = {100: ProcessRow(100, 1, 5000.0, "something-else")}


class TestStaleVerdicts(unittest.TestCase):
    def _row(self, cfg, adapters, table, platform_sel: str = "all"):
        rows = collect_stale(
            cfg,
            adapters,
            platform_sel,
            now=NOW,
            process_table=table,
            record_events=False,
        )
        self.assertEqual(len(rows), 1)
        return rows[0]

    def test_device_without_history_is_kept(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg, adapters = make_scenario(Path(tmp))
            row = self._row(cfg, adapters, DEAD_TABLE)
            self.assertEqual(row.verdict, VERDICT_KEEP)
            self.assertEqual(row.reason_code, REASON_NO_HISTORY)

    def test_active_claim_is_kept(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg, adapters = make_scenario(root)
            write_claim(cfg, "SIM-1", "ios", owner="agent-a", ttl_sec=3600)
            acquire_event(cfg, expires_at=NOW + 3600.0, ancestors=DEAD_ANCESTORS)
            row = self._row(cfg, adapters, DEAD_TABLE)
            self.assertEqual(row.verdict, VERDICT_KEEP)
            self.assertEqual(row.reason_code, REASON_CLAIM_ACTIVE)

    def test_running_app_is_kept(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg, adapters = make_scenario(
                Path(tmp), app_running_ids=("SIM-1",)
            )
            acquire_event(cfg)
            row = self._row(cfg, adapters, DEAD_TABLE)
            self.assertEqual(row.verdict, VERDICT_KEEP)
            self.assertEqual(row.reason_code, REASON_APP_RUNNING)
            self.assertTrue(row.app_running)

    def test_foreign_owner_is_kept(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg, adapters = make_scenario(root)
            other_ws = root / "other-ws"
            other_ws.mkdir()
            rb_dir = cfg.rb_claims_dir / "SIM-1"
            rb_dir.mkdir(parents=True)
            (rb_dir / "owner").write_text(str(other_ws), encoding="utf-8")
            acquire_event(cfg)
            row = self._row(cfg, adapters, DEAD_TABLE)
            self.assertEqual(row.verdict, VERDICT_KEEP)
            self.assertEqual(row.reason_code, REASON_FOREIGN_OWNER)

    def test_history_without_expiry_is_kept(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg, adapters = make_scenario(Path(tmp))
            append_event(cfg, "renew_miss", device_id="SIM-1", platform="ios")
            row = self._row(cfg, adapters, DEAD_TABLE)
            self.assertEqual(row.verdict, VERDICT_KEEP)
            self.assertEqual(row.reason_code, REASON_NO_EXPIRY)

    def test_unexpired_lease_is_kept(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg, adapters = make_scenario(Path(tmp))
            acquire_event(cfg, expires_at=NOW + 600.0, ancestors=DEAD_ANCESTORS)
            row = self._row(cfg, adapters, DEAD_TABLE)
            self.assertEqual(row.verdict, VERDICT_KEEP)
            self.assertEqual(row.reason_code, REASON_NOT_EXPIRED)

    def test_lease_expired_but_under_the_threshold_is_kept(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg, adapters = make_scenario(Path(tmp))
            acquire_event(cfg, expires_at=NOW - 600.0, ancestors=DEAD_ANCESTORS)
            row = self._row(cfg, adapters, DEAD_TABLE)
            self.assertEqual(row.verdict, VERDICT_KEEP)
            self.assertEqual(row.reason_code, REASON_NOT_EXPIRED)
            self.assertIn("expired 10m ago", row.reason)

    def test_missing_ancestor_record_is_kept(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg, adapters = make_scenario(Path(tmp))
            acquire_event(cfg, ancestors=[])
            row = self._row(cfg, adapters, DEAD_TABLE)
            self.assertEqual(row.verdict, VERDICT_KEEP)
            self.assertEqual(row.reason_code, REASON_NO_ANCESTORS)

    def test_live_ancestor_is_kept(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg, adapters = make_scenario(Path(tmp))
            acquire_event(cfg, ancestors=DEAD_ANCESTORS)
            row = self._row(cfg, adapters, ALIVE_TABLE)
            self.assertEqual(row.verdict, VERDICT_KEEP)
            self.assertEqual(row.reason_code, REASON_ANCESTOR_ALIVE)
            self.assertEqual(row.ancestors_alive, 1)
            self.assertEqual(row.ancestors_total, 1)

    def test_expired_lease_with_dead_ancestors_is_a_candidate(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg, adapters = make_scenario(Path(tmp))
            acquire_event(cfg, ancestors=DEAD_ANCESTORS)
            row = self._row(cfg, adapters, DEAD_TABLE)
            self.assertEqual(row.verdict, VERDICT_CANDIDATE)
            self.assertEqual(row.ancestors_alive, 0)
            self.assertEqual(row.ancestors_total, 1)
            self.assertAlmostEqual(row.expired_ago_min or 0.0, 120.0, delta=0.1)
            self.assertEqual(row.last_owner, "agent-a")
            self.assertEqual(row.last_event, "acquire")

    def test_devices_outside_the_pool_are_not_reported(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg, adapters = make_scenario(
                Path(tmp),
                devices=[booted("SIM-1"), booted("SIM-OTHER")],
                pool_ids=("SIM-1",),
            )
            rows = collect_stale(
                cfg, adapters, "all", now=NOW, process_table=DEAD_TABLE,
                record_events=False,
            )
            self.assertEqual([row.device_id for row in rows], ["SIM-1"])


class TestStaleCommand(unittest.TestCase):
    def test_command_never_shuts_down_or_releases_a_device(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg, adapters = make_scenario(root)
            acquire_event(cfg, ancestors=DEAD_ANCESTORS)

            buf = io.StringIO()
            with redirect_stdout(buf):
                rc = run_cli(["stale"], cfg=cfg, adapters=adapters, free_pct_fn=lambda: 60)
            self.assertEqual(rc, 0)

            adapter = adapters["ios"]
            self.assertEqual(adapter.released, [])
            self.assertEqual(adapter.prepared, [])
            self.assertEqual(adapter.devices["SIM-1"].state, "Booted")
            self.assertTrue((cfg.claims_dir / "SIM-1.json").is_file() is False)

    def test_json_output_lists_candidates_and_reasons(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg, adapters = make_scenario(
                root,
                devices=[booted("SIM-1"), booted("SIM-2")],
                pool_ids=("SIM-1", "SIM-2"),
            )
            acquire_event(cfg, device_id="SIM-1", ancestors=DEAD_ANCESTORS)

            buf = io.StringIO()
            with redirect_stdout(buf):
                rc = run_cli(["stale", "--json"], cfg=cfg, adapters=adapters, free_pct_fn=lambda: 60)
            self.assertEqual(rc, 0)

            payload = json.loads(buf.getvalue())
            self.assertTrue(payload["read_only"])
            self.assertEqual(payload["stale_after_min"], 60)
            self.assertEqual(payload["counts"][VERDICT_CANDIDATE], 1)
            self.assertEqual(payload["counts"][VERDICT_KEEP], 1)
            rows = {row["device_id"]: row for row in payload["rows"]}
            self.assertEqual(rows["SIM-1"]["verdict"], VERDICT_CANDIDATE)
            self.assertEqual(rows["SIM-2"]["reason_code"], REASON_NO_HISTORY)

    def test_candidates_are_logged_as_stale_seen_events(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg, adapters = make_scenario(root)
            acquire_event(cfg, ancestors=DEAD_ANCESTORS)

            with redirect_stdout(io.StringIO()):
                run_cli(["stale"], cfg=cfg, adapters=adapters, free_pct_fn=lambda: 60)

            events = read_events(cfg)
            seen = [e for e in events if e["event"] == EVENT_STALE_SEEN]
            self.assertEqual(len(seen), 1)
            self.assertEqual(seen[0]["device_id"], "SIM-1")
            self.assertEqual(seen[0]["verdict"], VERDICT_CANDIDATE)
            self.assertEqual(seen[0]["ancestors_alive"], 0)
            self.assertEqual(seen[0]["ancestors_total"], 1)


if __name__ == "__main__":
    unittest.main()
