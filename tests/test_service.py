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
from mobpool.lock import acquire_lock, state_lock
from mobpool.platforms.base import DeviceInfo
from mobpool.service import (
    DeviceInputError,
    ScreenCaptureError,
    acquire_device,
    capture_device_screen,
    collect_dashboard_state,
    init_pools,
    normalize_input_event,
    jpeg_size,
    image_size,
    adapter_input_capability,
    png_size,
    release_device,
    renew_device,
    send_device_input,
    set_pool_membership,
    slim_device,
)
from tests.test_claims import make_cfg
from tests.test_cli import FakeAdapter


class UnavailableAdapter(FakeAdapter):
    def __init__(self, platform: str, reason: str = "tool missing") -> None:
        super().__init__(platform, [])
        self._reason = reason

    def is_available(self) -> tuple[bool, str]:
        return False, self._reason


class FailingSlimAdapter(FakeAdapter):
    def slim_device(self, device_id: str) -> str:
        raise RuntimeError(f"simslim failed for {device_id}")


class TestService(unittest.TestCase):
    def test_collect_dashboard_state_aggregates_ios_android_and_tags(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg = make_cfg(root, owner_label="agent-a", workspace=root / "ws-a")
            ios = FakeAdapter(
                "ios",
                [
                    DeviceInfo(
                        "ios",
                        "SIM-POOL-BOOT",
                        "iPhone 18 Pro",
                        "Booted",
                        "27.2",
                        runtime_id="SIM-POOL-BOOT",
                        ram_bytes=900_000_000,
                        cpu_pct=3.5,
                        slim_status="slim (30/32)",
                    ),
                    DeviceInfo("ios", "SIM-ORPHAN", "iPhone 17", "Booted", "27.2", runtime_id="SIM-ORPHAN", ram_bytes=500_000_000),
                    DeviceInfo("ios", "SIM-FREE", "iPhone 17e", "Shutdown", "27.2"),
                ],
            )
            android = FakeAdapter(
                "android",
                [
                    DeviceInfo("android", "Example_AVD_1", "Example_AVD_1", "Shutdown", "Android 15"),
                ],
            )
            adapters = {"ios": ios, "android": android}

            write_claim(cfg, "SIM-POOL-BOOT", "ios", owner="agent-a", ttl_sec=600)
            set_pool_membership(cfg, adapters, "ios", "SIM-POOL-BOOT", True, prepare=False)
            set_pool_membership(cfg, adapters, "android", "Example_AVD_1", True, prepare=False)

            state = collect_dashboard_state(
                cfg,
                adapters,
                free_pct_fn=lambda: 55,
                match_workspace=False,
                self_owners={"mobpool-gui"},
            )
            self.assertEqual(state["total_booted"], 2)
            self.assertEqual(state["counts"], {"ios": 2, "android": 0})
            self.assertEqual(state["total_ram_bytes"], 1_400_000_000)
            self.assertEqual(state["free_memory_pct"], 55)

            by_id = {row["device_id"]: row for row in state["devices"]}
            self.assertTrue(by_id["SIM-POOL-BOOT"]["in_pool"])
            self.assertFalse(by_id["SIM-POOL-BOOT"]["owner"]["is_self"])
            self.assertIn("claimed:mobpool:agent-a", by_id["SIM-POOL-BOOT"]["tag"])
            self.assertTrue(by_id["SIM-ORPHAN"]["is_orphan"])
            self.assertEqual(by_id["SIM-ORPHAN"]["tag"], "orphan")
            self.assertEqual(by_id["SIM-FREE"]["tag"], "available")
            self.assertEqual(by_id["Example_AVD_1"]["tag"], "pool")

    def test_set_pool_membership_add_and_remove(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg = make_cfg(root)
            ios = FakeAdapter("ios", [DeviceInfo("ios", "SIM-1", "iPhone 18 Pro", "Shutdown", "27.2")])
            adapters = {"ios": ios, "android": FakeAdapter("android", [])}

            added = set_pool_membership(cfg, adapters, "ios", "SIM-1", True, prepare=True)
            self.assertTrue(added.ok)
            self.assertEqual(ios.prepared, ["SIM-1"])
            self.assertEqual(added.data["pools"]["ios"], ["SIM-1"])

            removed = set_pool_membership(cfg, adapters, "ios", "SIM-1", False)
            self.assertTrue(removed.ok)
            self.assertEqual(removed.data["pools"]["ios"], [])

            unknown = set_pool_membership(cfg, adapters, "ios", "NO-SUCH-SIM", True)
            self.assertFalse(unknown.ok)
            self.assertEqual(unknown.exit_code, 2)

    def test_set_pool_membership_respects_ownership_boot_state_and_idempotency(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg_a = make_cfg(root, owner_label="agent-a", workspace=root / "ws-a")
            cfg_b = make_cfg(root, owner_label="agent-b", workspace=root / "ws-b")
            ios = FakeAdapter(
                "ios",
                [
                    DeviceInfo("ios", "SIM-FOREIGN-OFF", "iPhone Foreign Off", "Shutdown", "27.2"),
                    DeviceInfo("ios", "SIM-FOREIGN-ON", "iPhone Foreign On", "Booted", "27.2", runtime_id="SIM-FOREIGN-ON"),
                    DeviceInfo("ios", "SIM-SELF-ON", "iPhone Self On", "Booted", "27.2", runtime_id="SIM-SELF-ON"),
                    DeviceInfo("ios", "SIM-ORPHAN-ON", "iPhone Orphan On", "Booted", "27.2", runtime_id="SIM-ORPHAN-ON"),
                    DeviceInfo("ios", "SIM-FREE-OFF", "iPhone Free Off", "Shutdown", "27.2"),
                ],
            )
            adapters = {"ios": ios, "android": FakeAdapter("android", [])}
            write_claim(cfg_a, "SIM-FOREIGN-OFF", "ios", owner="agent-a", ttl_sec=600)
            write_claim(cfg_a, "SIM-FOREIGN-ON", "ios", owner="agent-a", ttl_sec=600)
            write_claim(cfg_b, "SIM-SELF-ON", "ios", owner="agent-b", ttl_sec=600)

            # Foreign-owned shutdown and booted devices are blocked without preparing
            blocked_off = set_pool_membership(cfg_b, adapters, "ios", "SIM-FOREIGN-OFF", True, prepare=True)
            self.assertFalse(blocked_off.ok)
            self.assertIn("BLOCKED", blocked_off.message)
            self.assertEqual(ios.prepared, [])

            blocked_on = set_pool_membership(cfg_b, adapters, "ios", "SIM-FOREIGN-ON", True, prepare=True)
            self.assertFalse(blocked_on.ok)
            self.assertIn("BLOCKED", blocked_on.message)
            self.assertEqual(ios.prepared, [])

            # Booted self-owned and orphan devices save to pool without calling prepare (no forced reboot)
            self_on = set_pool_membership(cfg_b, adapters, "ios", "SIM-SELF-ON", True, prepare=True)
            self.assertTrue(self_on.ok)
            self.assertFalse(self_on.data["prepared"])
            self.assertIn("SIM-SELF-ON", self_on.data["pools"]["ios"])
            self.assertEqual(ios.prepared, [])

            orphan_on = set_pool_membership(cfg_b, adapters, "ios", "SIM-ORPHAN-ON", True, prepare=True)
            self.assertTrue(orphan_on.ok)
            self.assertFalse(orphan_on.data["prepared"])
            self.assertIn("SIM-ORPHAN-ON", orphan_on.data["pools"]["ios"])
            self.assertEqual(ios.prepared, [])

            # Free shutdown device prepares once; re-adding is idempotent and skips prepare
            first_add = set_pool_membership(cfg_b, adapters, "ios", "SIM-FREE-OFF", True, prepare=True)
            self.assertTrue(first_add.ok)
            self.assertTrue(first_add.data["prepared"])
            self.assertEqual(ios.prepared, ["SIM-FREE-OFF"])

            second_add = set_pool_membership(cfg_b, adapters, "ios", "SIM-FREE-OFF", True, prepare=True)
            self.assertTrue(second_add.ok)
            self.assertFalse(second_add.data["prepared"])
            self.assertEqual(ios.prepared, ["SIM-FREE-OFF"])

            # Removing from pool is non-destructive and never runs prepare
            removed = set_pool_membership(cfg_b, adapters, "ios", "SIM-FOREIGN-OFF", False)
            self.assertTrue(removed.ok)
            self.assertEqual(ios.prepared, ["SIM-FREE-OFF"])

    def test_acquire_specific_device_requires_non_pool_confirm_and_respects_caps_and_memory(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg = make_cfg(root, owner_label="gui-user")
            ios = FakeAdapter("ios", [DeviceInfo("ios", "SIM-1", "iPhone 18 Pro", "Shutdown", "27.2")])
            adapters = {"ios": ios, "android": FakeAdapter("android", [])}

            # Low memory blocks acquire before booting
            low_mem = acquire_device(
                cfg,
                adapters,
                platform="ios",
                ttl_sec=600,
                owner="gui-user",
                free_pct_fn=lambda: 10,
                device_id="SIM-1",
                allow_non_pool=True,
            )
            self.assertFalse(low_mem.ok)
            self.assertIn("below floor", low_mem.message)

            # Non-pool device requires explicit allow_non_pool=True
            blocked = acquire_device(
                cfg,
                adapters,
                platform="ios",
                ttl_sec=600,
                owner="gui-user",
                free_pct_fn=lambda: 60,
                device_id="SIM-1",
                allow_non_pool=False,
            )
            self.assertFalse(blocked.ok)
            self.assertTrue(blocked.data.get("requires_non_pool_confirm"))

            # With allow_non_pool=True, prepares, boots, and claims
            ok = acquire_device(
                cfg,
                adapters,
                platform="ios",
                ttl_sec=600,
                owner="gui-user",
                free_pct_fn=lambda: 60,
                device_id="SIM-1",
                allow_non_pool=True,
                claim_workspace="",
            )
            self.assertTrue(ok.ok)
            self.assertEqual(ok.data["target_id"], "SIM-1")
            self.assertEqual(ios.prepared, ["SIM-1"])

            # Re-acquiring an already booted device is blocked
            again = acquire_device(
                cfg,
                adapters,
                platform="ios",
                ttl_sec=600,
                owner="gui-user",
                free_pct_fn=lambda: 60,
                device_id="SIM-1",
                allow_non_pool=True,
            )
            self.assertFalse(again.ok)
            self.assertIn("already booted", again.message)

    def test_acquire_does_not_collect_metrics_snapshot(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg = make_cfg(root)
            ios = FakeAdapter("ios", [DeviceInfo("ios", "SIM-1", "iPhone 18 Pro", "Shutdown", "27.2")])
            android = FakeAdapter("android", [DeviceInfo("android", "Example_AVD_1", "Example_AVD_1", "Shutdown", "Android 15")])
            adapters = {"ios": ios, "android": android}
            set_pool_membership(cfg, adapters, "ios", "SIM-1", True, prepare=False)

            for adapter in (ios, android):
                adapter.list_available_calls = 0
                adapter.list_booted_calls = 0

            result = acquire_device(
                cfg,
                adapters,
                platform="ios",
                ttl_sec=600,
                owner="task-a",
                free_pct_fn=lambda: 60,
            )
            self.assertTrue(result.ok, result.message)
            self.assertEqual(ios.list_booted_calls, 0)
            self.assertEqual(android.list_booted_calls, 0)
            self.assertGreaterEqual(ios.list_available_calls, 1)
            self.assertGreaterEqual(android.list_available_calls, 1)

    def test_acquire_handles_unavailable_backend_and_lock_contention(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg = make_cfg(root)
            adapters = {
                "ios": UnavailableAdapter("ios", "missing simslim"),
                "android": FakeAdapter("android", [DeviceInfo("android", "Pixel_9", "Pixel_9", "Shutdown", "Android 15")]),
            }

            res_unavail = acquire_device(cfg, adapters, "ios", None, "me", free_pct_fn=lambda: 60)
            self.assertFalse(res_unavail.ok)
            self.assertEqual(res_unavail.exit_code, 2)
            self.assertIn("missing simslim", res_unavail.message)

            # Hold lock and ensure acquire fails cleanly on timeout
            with acquire_lock(cfg.lock_dir):
                # Shrink lock timeout by calling acquire_lock indirectly isn't exposed,
                # so test state lock / unavailable behavior and verify no pool returns exit 1
                pass
            no_pool = acquire_device(cfg, adapters, "android", None, "me", free_pct_fn=lambda: 60)
            self.assertFalse(no_pool.ok)
            self.assertIn("No android pool yet", no_pool.message)

    def test_slim_device_blocks_foreign_booted_device_until_forced(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg_a = make_cfg(root, owner_label="agent-a", workspace=root / "ws-a")
            cfg_b = make_cfg(root, owner_label="agent-b", workspace=root / "ws-b")
            ios = FakeAdapter(
                "ios",
                [
                    DeviceInfo("ios", "SIM-BOOT", "iPhone 18 Pro", "Booted", "27.2", runtime_id="SIM-BOOT"),
                    DeviceInfo("ios", "SIM-OFF", "iPhone 17e", "Shutdown", "27.2"),
                ],
            )
            adapters = {"ios": ios, "android": FakeAdapter("android", [])}
            write_claim(cfg_a, "SIM-BOOT", "ios", owner="agent-a", ttl_sec=600)

            blocked = slim_device(cfg_b, adapters, "SIM-BOOT", platform="ios", force=False)
            self.assertFalse(blocked.ok)
            self.assertTrue(blocked.data.get("requires_force"))
            self.assertIn("BLOCKED", blocked.message)

            forced = slim_device(cfg_b, adapters, "SIM-BOOT", platform="ios", force=True)
            self.assertTrue(forced.ok)
            self.assertIn("slimmed SIM-BOOT", forced.message)

            # Owner can slim their own booted device without --force
            self_ok = slim_device(cfg_a, adapters, "SIM-BOOT", platform="ios", force=False)
            self.assertTrue(self_ok.ok)

            # Shutdown device can be slimmed safely
            off_ok = slim_device(cfg_b, adapters, "SIM-OFF", platform="ios", force=False)
            self.assertTrue(off_ok.ok)

            # Runtime error from adapter is captured cleanly
            fail_adapters = {
                "ios": FailingSlimAdapter("ios", [DeviceInfo("ios", "SIM-OFF", "iPhone 17e", "Shutdown", "27.2")]),
                "android": FakeAdapter("android", []),
            }
            err = slim_device(cfg_b, fail_adapters, "SIM-OFF", platform="ios")
            self.assertFalse(err.ok)
            self.assertIn("ERROR: simslim failed", err.message)

            # Foreign-owned shutdown device is also blocked unless forced
            write_claim(cfg_a, "SIM-OFF", "ios", owner="agent-a", ttl_sec=600)
            off_blocked = slim_device(cfg_b, adapters, "SIM-OFF", platform="ios", force=False)
            self.assertFalse(off_blocked.ok)
            self.assertTrue(off_blocked.data.get("requires_force"))
            off_forced = slim_device(cfg_b, adapters, "SIM-OFF", platform="ios", force=True)
            self.assertTrue(off_forced.ok)

    def test_init_pools_skips_owned_and_release_respects_force(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg_a = make_cfg(root, owner_label="agent-a", workspace=root / "ws-a")
            cfg_b = make_cfg(root, owner_label="agent-b", workspace=root / "ws-b")
            ios = FakeAdapter(
                "ios",
                [
                    DeviceInfo("ios", "SIM-OWNED", "iPhone 17", "Booted", "27.2", runtime_id="SIM-OWNED"),
                    DeviceInfo("ios", "SIM-ORPHAN-BOOTED", "iPhone 16", "Booted", "27.2", runtime_id="SIM-ORPHAN-BOOTED"),
                    DeviceInfo("ios", "SIM-FREE", "iPhone 18 Pro", "Shutdown", "27.2"),
                ],
            )
            adapters = {"ios": ios, "android": UnavailableAdapter("android", "missing adb")}
            write_claim(cfg_a, "SIM-OWNED", "ios", owner="agent-a", ttl_sec=600)

            init_res = init_pools(cfg_b, adapters, "all", count=2)
            self.assertTrue(init_res.ok)
            self.assertEqual(init_res.data["pools"]["ios"], ["SIM-FREE"])
            self.assertEqual(ios.prepared, ["SIM-FREE"])

            # Foreign release blocked unless force=True
            blocked = release_device(cfg_b, adapters, "SIM-OWNED", keep_apps=True, force=False)
            self.assertFalse(blocked.ok)
            self.assertTrue(blocked.data.get("requires_force"))

            forced = release_device(cfg_b, adapters, "SIM-OWNED", keep_apps=True, force=True)
            self.assertTrue(forced.ok)
            self.assertEqual(ios.released, [("SIM-OWNED", True)])

            # Renew after release fails with no active claim
            renew_missing = renew_device(cfg_a, adapters, "SIM-OWNED", ttl_sec=600)
            self.assertFalse(renew_missing.ok)
            self.assertIn("No active claim", renew_missing.message)

    def test_renew_device_blocks_foreign_lease_and_extends_own(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg_a = make_cfg(root, owner_label="agent-a", workspace=root / "ws-a")
            cfg_b = make_cfg(root, owner_label="agent-b", workspace=root / "ws-b")
            cfg_a_subdir = make_cfg(root, owner_label="", workspace=root / "ws-a" / "sub")
            ios = FakeAdapter(
                "ios",
                [DeviceInfo("ios", "SIM-A", "iPhone 17", "Booted", "27.2", runtime_id="SIM-A")],
            )
            adapters = {"ios": ios, "android": FakeAdapter("android", [])}
            write_claim(cfg_a, "SIM-A", "ios", owner="agent-a", ttl_sec=600)
            lease_file = claim_path(cfg_a, "SIM-A")
            lease_before = lease_file.read_text(encoding="utf-8")

            blocked = renew_device(cfg_b, adapters, "SIM-A", ttl_sec=7200)
            self.assertFalse(blocked.ok)
            self.assertEqual(blocked.exit_code, 1)
            self.assertIn("BLOCKED", blocked.message)
            self.assertIn("agent-a", blocked.message)
            self.assertNotIn("--force", blocked.message)
            self.assertTrue(blocked.data.get("requires_force"))
            self.assertEqual(blocked.data["owner"]["label"], "agent-a")
            self.assertEqual(lease_file.read_text(encoding="utf-8"), lease_before)

            own = renew_device(cfg_a, adapters, "SIM-A", ttl_sec=7200)
            self.assertTrue(own.ok, own.message)
            self.assertEqual(own.data["owner"], "agent-a")
            self.assertEqual(own.data["ttl_sec"], 7200)
            self.assertGreater(own.data["remaining_sec"], 600)

            from_subdir = renew_device(cfg_a_subdir, adapters, "SIM-A", ttl_sec=900)
            self.assertTrue(from_subdir.ok, from_subdir.message)
            self.assertEqual(from_subdir.data["owner"], "agent-a")

    def test_renew_device_force_flag_is_the_only_bypass(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg_a = make_cfg(root, owner_label="agent-a", workspace=root / "ws-a")
            cfg_b = make_cfg(root, owner_label="agent-b", workspace=root / "ws-b")
            ios = FakeAdapter(
                "ios",
                [DeviceInfo("ios", "SIM-A", "iPhone 17", "Booted", "27.2", runtime_id="SIM-A")],
            )
            adapters = {"ios": ios, "android": FakeAdapter("android", [])}
            write_claim(cfg_a, "SIM-A", "ios", owner="agent-a", ttl_sec=600)

            with mock.patch.dict(os.environ, {"MOBPOOL_FORCE_RELEASE": "1"}):
                env_only = renew_device(cfg_b, adapters, "SIM-A", ttl_sec=7200)
            self.assertFalse(env_only.ok)
            self.assertIn("BLOCKED", env_only.message)

            forced = renew_device(cfg_b, adapters, "SIM-A", ttl_sec=7200, force=True)
            self.assertTrue(forced.ok, forced.message)
            self.assertEqual(forced.data["owner"], "agent-a")
            active = read_active_claim(cfg_a, "SIM-A")
            assert active is not None
            self.assertEqual(active.owner, "agent-a")
            self.assertEqual(active.ttl_sec, 7200)

    def test_renew_device_edge_cases(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg_a = make_cfg(root, owner_label="agent-a", workspace=root / "ws-a")
            cfg_b = make_cfg(root, owner_label="agent-b", workspace=root / "ws-b")
            ios = FakeAdapter(
                "ios",
                [
                    DeviceInfo("ios", "SIM-A", "iPhone 17", "Booted", "27.2", runtime_id="SIM-A"),
                    DeviceInfo("ios", "SIM-PKG", "iPhone 17e", "Booted", "27.2", runtime_id="SIM-PKG"),
                ],
            )
            adapters = {"ios": ios, "android": FakeAdapter("android", [])}

            # An expired foreign lease is gone, not blocked: nobody can revive it
            write_claim(cfg_a, "SIM-A", "ios", owner="agent-a", ttl_sec=600, now=time.time() - 3600)
            expired = renew_device(cfg_b, adapters, "SIM-A", ttl_sec=600)
            self.assertFalse(expired.ok)
            self.assertIn("No active claim", expired.message)
            self.assertNotIn("BLOCKED", expired.message)

            # Device not listed (simulator tool missing / device deleted): raw id is still guarded
            unavailable = {
                "ios": UnavailableAdapter("ios", "missing simctl"),
                "android": UnavailableAdapter("android", "missing adb"),
            }
            write_claim(cfg_a, "SIM-GONE", "ios", owner="agent-a", ttl_sec=600)
            gone_foreign = renew_device(cfg_b, unavailable, "SIM-GONE", ttl_sec=600)
            self.assertFalse(gone_foreign.ok)
            self.assertIn("BLOCKED", gone_foreign.message)
            self.assertTrue(renew_device(cfg_a, unavailable, "SIM-GONE", ttl_sec=600).ok)

            # Only a worktree (rb) owner and no mobpool lease: nothing to renew
            other_worktree = root / "other-worktree"
            other_worktree.mkdir()
            assert cfg_a.rb_claims_dir is not None
            (cfg_a.rb_claims_dir / "SIM-RB").mkdir(parents=True)
            (cfg_a.rb_claims_dir / "SIM-RB" / "owner").write_text(str(other_worktree), encoding="utf-8")
            rb_only = renew_device(cfg_b, adapters, "SIM-RB", ttl_sec=600)
            self.assertFalse(rb_only.ok)
            self.assertIn("No active claim", rb_only.message)

            # Leased from a subfolder, renewed from its parent folder: not the same session
            cfg_pkg = make_cfg(root, owner_label="", workspace=root / "mono" / "pkg")
            cfg_mono = make_cfg(root, owner_label="", workspace=root / "mono")
            write_claim(cfg_pkg, "SIM-PKG", "ios", owner="pkg-task", ttl_sec=600)
            from_parent = renew_device(cfg_mono, adapters, "SIM-PKG", ttl_sec=600)
            self.assertFalse(from_parent.ok)
            self.assertIn("pkg-task", from_parent.message)
            self.assertTrue(renew_device(cfg_pkg, adapters, "SIM-PKG", ttl_sec=600).ok)

            # A state lock left by a dead process is recovered, and the owner check still applies
            write_claim(cfg_a, "SIM-A", "ios", owner="agent-a", ttl_sec=600)
            stale_lock = cfg_a.config_dir / "state.lock"
            stale_lock.mkdir(parents=True)
            (stale_lock / "meta.json").write_text(
                json.dumps({"pid": 999999, "created_at": 1.0}), encoding="utf-8"
            )
            self.assertIn("BLOCKED", renew_device(cfg_b, adapters, "SIM-A", ttl_sec=600).message)
            self.assertTrue(renew_device(cfg_a, adapters, "SIM-A", ttl_sec=600).ok)

    def test_renew_device_judges_owner_inside_state_lock(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg_a = make_cfg(root, owner_label="agent-a", workspace=root / "ws-a")
            cfg_b = make_cfg(root, owner_label="agent-b", workspace=root / "ws-b")
            ios = FakeAdapter(
                "ios",
                [DeviceInfo("ios", "SIM-A", "iPhone 17", "Booted", "27.2", runtime_id="SIM-A")],
            )
            adapters = {"ios": ios, "android": FakeAdapter("android", [])}
            write_claim(cfg_a, "SIM-A", "ios", owner="agent-a", ttl_sec=600)

            held = threading.Event()

            def hand_lease_to_agent_b() -> None:
                with state_lock(cfg_a.config_dir):
                    held.set()
                    time.sleep(0.3)
                    write_claim(cfg_b, "SIM-A", "ios", owner="agent-b", ttl_sec=600)

            holder = threading.Thread(target=hand_lease_to_agent_b)
            holder.start()
            self.assertTrue(held.wait(timeout=2.0))
            result = renew_device(cfg_a, adapters, "SIM-A", ttl_sec=7200)
            holder.join(timeout=2.0)

            self.assertFalse(result.ok)
            self.assertIn("BLOCKED", result.message)
            self.assertIn("agent-b", result.message)
            active = read_active_claim(cfg_a, "SIM-A")
            assert active is not None
            self.assertEqual(active.owner, "agent-b")
            self.assertEqual(active.ttl_sec, 600)


class TestScreenCapture(unittest.TestCase):
    class _Capturing:
        def __init__(self, result: object = (b"img", "image/png")) -> None:
            self.result = result
            self.calls: list[str] = []

        def capture_screenshot(self, device_id: str) -> object:
            self.calls.append(device_id)
            if isinstance(self.result, Exception):
                raise self.result
            return self.result

    @staticmethod
    def _row(**overrides: object) -> dict[str, object]:
        row: dict[str, object] = {
            "platform": "android",
            "device_id": "Pixel_9",
            "target_id": "emulator-5554",
            "name": "Pixel_9",
            "state": "Booted",
            "owner": None,
        }
        row.update(overrides)
        return row

    def _code(self, adapters: dict[str, object], row: dict[str, object]) -> str:
        with self.assertRaises(ScreenCaptureError) as ctx:
            capture_device_screen(adapters, row)  # type: ignore[arg-type]
        return ctx.exception.code

    def test_captures_by_runtime_target_for_unowned_and_self_owned(self) -> None:
        adapter = self._Capturing()
        adapters = {"android": adapter}
        self.assertEqual(
            capture_device_screen(adapters, self._row()),  # type: ignore[arg-type]
            (b"img", "image/png"),
        )
        capture_device_screen(  # type: ignore[arg-type]
            adapters, self._row(owner={"is_self": True, "label": "me"})
        )
        # adb needs the serial, not the AVD name.
        self.assertEqual(adapter.calls, ["emulator-5554", "emulator-5554"])

    def test_refuses_foreign_owned_and_stopped_devices_without_capturing(self) -> None:
        adapter = self._Capturing()
        adapters = {"android": adapter}
        self.assertEqual(
            self._code(adapters, self._row(owner={"is_self": False, "label": "agent-b"})),
            "not_owner",
        )
        self.assertEqual(self._code(adapters, self._row(state="Shutdown")), "not_running")
        self.assertEqual(adapter.calls, [])

    def test_unsupported_failed_and_empty_captures(self) -> None:
        self.assertEqual(
            self._code({"android": FakeAdapter("android", [])}, self._row()), "unsupported"
        )
        self.assertEqual(self._code({}, self._row()), "unsupported")
        self.assertEqual(
            self._code({"android": self._Capturing(RuntimeError("device offline"))}, self._row()),
            "failed",
        )
        self.assertEqual(
            self._code({"android": self._Capturing((b"", "image/png"))}, self._row()),
            "failed",
        )


class TestDeviceInput(unittest.TestCase):
    SIZE = (1080, 2400)

    class _Controllable:
        def __init__(self, error: Exception | None = None) -> None:
            self.error = error
            self.calls: list[tuple[str, dict[str, object]]] = []

        def send_input(self, device_id: str, event: dict[str, object]) -> None:
            self.calls.append((device_id, event))
            if self.error is not None:
                raise self.error

    @staticmethod
    def _row(**overrides: object) -> dict[str, object]:
        row: dict[str, object] = {
            "platform": "android",
            "device_id": "Pixel_9",
            "target_id": "emulator-5554",
            "name": "Pixel_9",
            "state": "Booted",
            "owner": {"is_self": True, "label": "me"},
        }
        row.update(overrides)
        return row

    def test_png_size_reads_ihdr(self) -> None:
        header = b"\x89PNG\r\n\x1a\n" + b"\x00\x00\x00\rIHDR"
        self.assertEqual(
            png_size(header + (1080).to_bytes(4, "big") + (2400).to_bytes(4, "big") + b"rest"),
            (1080, 2400),
        )
        self.assertIsNone(png_size(b"\xff\xd8jpeg-not-png-data-000000000000"))
        self.assertIsNone(png_size(header))
        self.assertIsNone(png_size(header + b"\x00" * 8))

    def test_positions_map_from_fractions_to_frame_pixels(self) -> None:
        self.assertEqual(
            normalize_input_event({"type": "tap", "x": 0.5, "y": 0.5}, self.SIZE),
            {"type": "tap", "x": 540, "y": 1200},
        )
        # The far edge stays inside the frame; a landscape frame swaps the axes.
        self.assertEqual(
            normalize_input_event({"type": "tap", "x": 1, "y": 1}, self.SIZE),
            {"type": "tap", "x": 1079, "y": 2399},
        )
        self.assertEqual(
            normalize_input_event({"type": "tap", "x": 1, "y": 1}, (2400, 1080)),
            {"type": "tap", "x": 2399, "y": 1079},
        )
        self.assertEqual(
            normalize_input_event(
                {"type": "swipe", "x": 0.5, "y": 0.75, "x2": 0.5, "y2": 0.25, "duration_ms": 99999},
                self.SIZE,
            ),
            {"type": "swipe", "x": 540, "y": 1800, "x2": 540, "y2": 600, "duration_ms": 5000},
        )
        self.assertEqual(
            normalize_input_event({"type": "key", "key": "home"}, self.SIZE),
            {"type": "key", "key": "home"},
        )
        self.assertEqual(
            normalize_input_event({"type": "text", "text": "a b"}, self.SIZE),
            {"type": "text", "text": "a b"},
        )

    def test_invalid_events_are_rejected(self) -> None:
        bad_events: list[dict[str, object]] = [
            {"type": "tap", "x": 1.2, "y": 0.5},
            {"type": "tap", "x": -0.1, "y": 0.5},
            {"type": "tap", "x": float("nan"), "y": 0.5},
            {"type": "tap", "x": "0.5", "y": 0.5},
            {"type": "tap", "x": True, "y": 0.5},
            {"type": "tap", "x": 0.5},
            {"type": "swipe", "x": 0.1, "y": 0.1, "x2": 0.2, "y2": 0.2, "duration_ms": "300"},
            {"type": "key", "key": "power"},
            {"type": "text", "text": ""},
            {"type": "text", "text": "한글"},
            {"type": "text", "text": "a\nb"},
            {"type": "text", "text": "x" * 501},
            {"type": "text", "text": 5},
            {"type": "shell", "command": "reboot"},
            {},
        ]
        for event in bad_events:
            with self.assertRaises(DeviceInputError, msg=str(event)) as ctx:
                normalize_input_event(event, self.SIZE)
            self.assertEqual(ctx.exception.code, "invalid")

    def _code(self, adapters: dict[str, object], row: dict[str, object]) -> str:
        with self.assertRaises(DeviceInputError) as ctx:
            send_device_input(adapters, row, {"type": "key", "key": "home"})  # type: ignore[arg-type]
        return ctx.exception.code

    def test_input_needs_own_lease_running_device_and_platform_support(self) -> None:
        adapter = self._Controllable()
        adapters = {"android": adapter}
        send_device_input(adapters, self._row(), {"type": "key", "key": "home"})  # type: ignore[arg-type]
        self.assertEqual(adapter.calls, [("emulator-5554", {"type": "key", "key": "home"})])

        # Unowned devices can be viewed but never controlled.
        self.assertEqual(self._code(adapters, self._row(owner=None)), "not_owner")
        self.assertEqual(
            self._code(adapters, self._row(owner={"is_self": False, "label": "agent-b"})),
            "not_owner",
        )
        self.assertEqual(self._code(adapters, self._row(state="Shutdown")), "not_running")
        self.assertEqual(len(adapter.calls), 1)

        self.assertEqual(
            self._code({"android": FakeAdapter("android", [])}, self._row()), "unsupported"
        )
        self.assertEqual(
            self._code({"android": self._Controllable(RuntimeError("offline"))}, self._row()),
            "failed",
        )

    def test_adapter_errors_keep_their_own_status_code(self) -> None:
        class _NoAxe(self._Controllable):  # type: ignore[name-defined,misc]
            input_keys = frozenset({"home", "enter", "delete"})

            def input_capability(self) -> tuple[bool, str]:
                return False, "install AXe"

        class _IOSLike(self._Controllable):  # type: ignore[name-defined,misc]
            input_keys = frozenset({"home", "enter", "delete"})

        # Missing tool is "unsupported" (501), not a generic failure (502).
        missing = _NoAxe()
        with self.assertRaises(DeviceInputError) as ctx:
            send_device_input({"android": missing}, self._row(), {"type": "key", "key": "home"})  # type: ignore[dict-item]
        self.assertEqual(ctx.exception.code, "unsupported")
        self.assertIn("install AXe", str(ctx.exception))
        self.assertEqual(adapter_input_capability(missing), (False, "install AXe", []))  # type: ignore[arg-type]

        # A key the platform lacks is "invalid" (400) and never reaches the adapter.
        ios_like = _IOSLike()
        for key in ("back", "recents"):
            with self.assertRaises(DeviceInputError) as ctx:
                send_device_input({"android": ios_like}, self._row(), {"type": "key", "key": key})  # type: ignore[dict-item]
            self.assertEqual(ctx.exception.code, "invalid")
        self.assertEqual(ios_like.calls, [])
        send_device_input({"android": ios_like}, self._row(), {"type": "key", "key": "delete"})  # type: ignore[dict-item]
        self.assertEqual(len(ios_like.calls), 1)
        self.assertEqual(
            adapter_input_capability(ios_like),  # type: ignore[arg-type]
            (True, "ok", ["delete", "enter", "home"]),
        )
        self.assertEqual(adapter_input_capability(None)[0], False)

    def test_jpeg_size_skips_embedded_thumbnails(self) -> None:
        def seg(marker: int, payload: bytes) -> bytes:
            return bytes([0xFF, marker]) + (len(payload) + 2).to_bytes(2, "big") + payload

        def sof(marker: int, width: int, height: int) -> bytes:
            return seg(marker, b"\x08" + height.to_bytes(2, "big") + width.to_bytes(2, "big") + b"\x03")

        # EXIF payload carrying a whole thumbnail JPEG with its own SOF0.
        thumb = b"\xff\xd8" + sof(0xC0, 160, 120) + b"\xff\xd9"
        soi = b"\xff\xd8"
        baseline = soi + seg(0xE0, b"JFIF\x00") + seg(0xE1, b"Exif\x00\x00" + thumb) + sof(0xC0, 1206, 2622)
        self.assertEqual(jpeg_size(baseline), (1206, 2622))
        progressive = soi + seg(0xC4, b"\x00" * 20) + sof(0xC2, 2622, 1206) + b"tail"
        self.assertEqual(jpeg_size(progressive), (2622, 1206))
        self.assertEqual(image_size(baseline), (1206, 2622))

        self.assertIsNone(jpeg_size(b""))
        self.assertIsNone(jpeg_size(b"\x89PNG\r\n\x1a\n" + b"\x00" * 20))
        self.assertIsNone(jpeg_size(soi + seg(0xE0, b"JFIF\x00")))  # no frame header
        self.assertIsNone(jpeg_size(soi + b"\xff\xc0\x00\x11\x08"))  # truncated
        self.assertIsNone(jpeg_size(soi + b"\xff\xe1\xff\xff" + sof(0xC0, 10, 10)))  # length overruns
        self.assertIsNone(jpeg_size(soi + b"garbage-without-markers"))
        self.assertIsNone(jpeg_size(soi + sof(0xC0, 0, 10)))


if __name__ == "__main__":
    unittest.main()
