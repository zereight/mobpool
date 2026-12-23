"""Copies of a prepared device, and what must never be deleted."""

from __future__ import annotations

from contextlib import redirect_stderr, redirect_stdout
from dataclasses import replace
import io
import os
from pathlib import Path
import struct
import subprocess
import unittest
from unittest import mock

from mobpool.claims import STATE_BOOTING, read_active_claim, write_claim
from mobpool.cli import run_cli
from mobpool.clones import (
    CLONE_PREFIX,
    deletion_refusal,
    load_clones,
    register_clone,
    update_clone,
)
from mobpool.platforms.avd_files import avd_home, copy_avd, delete_avd
from mobpool.platforms.base import DeviceInfo
from mobpool.platforms.ios import IOSAdapter
from mobpool.pool_store import save_pools
from mobpool.service import init_pools, list_clones, prune_clones, release_device
from tests.test_acquire import AcquireCase, Adapter


class CloningAdapter(Adapter):
    def __init__(self, platform: str, devices: list[DeviceInfo]) -> None:
        super().__init__(platform, devices)
        self.deleted: list[str] = []
        self.clone_error: Exception | None = None

    def clone_device(self, source_id: str, name: str) -> str:
        if self.clone_error:
            raise self.clone_error
        device_id = f"UDID-{len(self.devices)}"
        self.devices[device_id] = DeviceInfo(self.platform, device_id, name, "Shutdown", "27.2")
        return device_id

    def delete_clone(self, device_id: str) -> None:
        self.deleted.append(device_id)
        self.devices.pop(device_id, None)


class CloneCase(AcquireCase):
    def setUp(self) -> None:
        super().setUp()
        self.ios = CloningAdapter(
            "ios",
            [
                DeviceInfo("ios", "SOURCE", "Signed in", "Shutdown", "27.2"),
                DeviceInfo("ios", "SIM-1", "iPhone", "Shutdown", "27.2"),
            ],
        )
        self.adapters = {"ios": self.ios, "android": CloningAdapter("android", [])}
        save_pools(self.cfg, {"ios": ["SIM-1"], "android": []})

    def release(self, device_id: str, keep: bool = False):
        return release_device(self.cfg, self.adapters, device_id, keep, False)


class TestCloneLease(CloneCase):
    def test_copy_is_leased_and_deleted_on_release(self) -> None:
        result = self.acquire(clone_of="SOURCE")
        self.assertTrue(result.ok, result.message)
        clone_id = result.data["device_id"]
        self.assertEqual(self.ios.booted, [clone_id])
        self.assertTrue(self.ios.devices[clone_id].name.startswith(CLONE_PREFIX))
        self.assertIsNone(read_active_claim(self.cfg, "SOURCE"))
        self.assertEqual(self.events("boot_start")[0]["device_id"], clone_id)

        released = self.release(clone_id)
        self.assertIn("clone deleted", released.message)
        self.assertEqual(self.ios.deleted, [clone_id])
        self.assertEqual(load_clones(self.cfg), {})
        self.assertEqual(self.ios.devices["SOURCE"].state, "Shutdown")

    def test_source_is_held_while_it_is_copied(self) -> None:
        real = self.ios.clone_device
        seen = []

        def _copy(source_id: str, name: str) -> str:
            claim = read_active_claim(self.cfg, source_id)
            assert claim is not None
            seen.append((claim.state, claim.ttl_sec > 600))
            return real(source_id, name)

        self.ios.clone_device = _copy  # type: ignore[method-assign]
        self.assertTrue(self.acquire(clone_of="SOURCE").ok)
        self.assertEqual(seen, [(STATE_BOOTING, True)])

    def test_running_or_leased_source_is_refused(self) -> None:
        write_claim(self.cfg, "SOURCE", "ios", owner="me")
        self.assertEqual(self.acquire(clone_of="SOURCE").code, "device_busy")
        (self.cfg.claims_dir / "SOURCE.json").unlink()
        self.ios.devices["SOURCE"] = replace(self.ios.devices["SOURCE"], state="Booted")
        self.assertIn("shut down", self.acquire(clone_of="SOURCE").message)
        self.assertEqual(self.acquire(clone_of="NOPE").code, "unknown_device")

    def test_failures_leave_nothing_behind(self) -> None:
        self.ios.clone_error = RuntimeError("no space")
        self.assertIn("no space", self.acquire(clone_of="SOURCE").message)
        self.assertEqual(load_clones(self.cfg), {})
        self.assertIsNone(read_active_claim(self.cfg, "SOURCE"))
        self.ios.clone_error = None
        self.ios.boot_errors["UDID-2"] = RuntimeError("did not boot")
        self.assertIn("did not boot", self.acquire(clone_of="SOURCE").message)
        self.assertEqual(self.ios.deleted, ["UDID-2"])
        self.assertEqual(load_clones(self.cfg), {})

    def test_interrupted_copy_switches_the_source_off_again(self) -> None:
        def _copy(source_id: str, _name: str) -> str:
            self.ios.devices[source_id] = replace(self.ios.devices[source_id], state="Booted")
            raise SystemExit(143)

        self.ios.clone_device = _copy  # type: ignore[method-assign]
        with self.assertRaises(SystemExit):
            self.acquire(clone_of="SOURCE")
        self.assertEqual(self.ios.released, [("SOURCE", True)])
        self.assertIsNone(read_active_claim(self.cfg, "SOURCE"))

    def test_keep_apps_keeps_the_copy(self) -> None:
        clone_id = self.acquire(clone_of="SOURCE").data["device_id"]
        self.assertIn("clone kept", self.release(clone_id, keep=True).message)
        self.assertIn("kept on purpose", prune_clones(self.cfg, self.adapters)[0]["reason"])
        self.assertEqual(self.ios.deleted, [])
        prune_clones(self.cfg, self.adapters, include_kept=True)
        self.assertEqual(self.ios.deleted, [clone_id])

    def test_init_never_picks_a_copy(self) -> None:
        self.acquire(clone_of="SOURCE")
        clone_id = next(iter(load_clones(self.cfg).values())).device_id
        self.ios.devices[clone_id] = replace(self.ios.devices[clone_id], state="Shutdown")
        result = init_pools(self.cfg, self.adapters, "ios", 9)
        self.assertNotIn(clone_id, result.data["pools"]["ios"])


class TestDeletionRules(CloneCase):
    def registered(self, device_id: str = "SIM-1", name: str = CLONE_PREFIX + "x"):
        register_clone(self.cfg, name, "ios", "SOURCE")
        update_clone(self.cfg, name, device_id=device_id)
        return load_clones(self.cfg)[name]

    def refusal(self, record, *, name: str = CLONE_PREFIX + "x", state: str = "Shutdown"):
        device = DeviceInfo("ios", record.device_id, name, state, "27.2")
        return deletion_refusal(self.cfg, record, [device])

    def test_only_an_untouched_registered_copy_may_go(self) -> None:
        save_pools(self.cfg, {"ios": [], "android": []})
        record = self.registered()
        self.assertIsNone(self.refusal(record))
        self.assertIn("booted", self.refusal(record, state="Booted") or "")
        self.assertIn("now called", self.refusal(record, name="My phone") or "")
        self.assertIn("no longer exists", deletion_refusal(self.cfg, record, []) or "")
        self.assertIn("not registered", self.refusal(replace(record, name=CLONE_PREFIX + "y")) or "")
        save_pools(self.cfg, {"ios": ["SIM-1"], "android": []})
        self.assertIn("pool", self.refusal(record) or "")

    def test_source_and_foreign_names_are_safe(self) -> None:
        save_pools(self.cfg, {"ios": [], "android": []})
        self.assertIn("source", self.refusal(self.registered("SOURCE")) or "")
        odd = self.registered("SIM-1", "My phone")
        self.assertIn("not named", self.refusal(odd, name="My phone") or "")
        first = self.registered("COPY-1", CLONE_PREFIX + "a")
        register_clone(self.cfg, CLONE_PREFIX + "b", "ios", "COPY-1")
        self.assertIn("as its source", self.refusal(first, name=CLONE_PREFIX + "a") or "")

    def test_prune_spares_leased_running_and_renamed(self) -> None:
        clone_id = self.acquire(clone_of="SOURCE").data["device_id"]
        self.assertIn("in use", prune_clones(self.cfg, self.adapters)[0]["reason"])
        (self.cfg.claims_dir / f"{clone_id}.json").unlink()
        # Running without a lease, but nothing proves that its user is gone.
        self.assertIn("still running", prune_clones(self.cfg, self.adapters)[0]["reason"])
        self.ios.devices[clone_id] = replace(
            self.ios.devices[clone_id], state="Shutdown", name="Mine now"
        )
        self.assertIn("now called", prune_clones(self.cfg, self.adapters)[0]["reason"])
        self.assertEqual(self.ios.deleted, [])

    def test_prune_finds_a_copy_whose_creator_was_killed(self) -> None:
        name = CLONE_PREFIX + "dead"
        register_clone(self.cfg, name, "ios", "SOURCE")
        self.ios.devices["LOST"] = DeviceInfo("ios", "LOST", name, "Shutdown", "27.2")
        self.assertEqual(list_clones(self.cfg, self.adapters)[0]["device_id"], "LOST")
        self.assertTrue(prune_clones(self.cfg, self.adapters)[0]["deleted"])
        self.assertEqual(self.ios.deleted, ["LOST"])

    def test_missing_copy_is_forgotten_only_after_a_while(self) -> None:
        name = CLONE_PREFIX + "late"
        register_clone(self.cfg, name, "ios", "SOURCE")
        self.assertIn("not there yet", prune_clones(self.cfg, self.adapters)[0]["reason"])
        update_clone(self.cfg, name, created_at=0.0)
        self.assertTrue(prune_clones(self.cfg, self.adapters)[0]["deleted"])
        self.assertEqual((load_clones(self.cfg), self.ios.deleted), ({}, []))

    def test_damaged_registry_deletes_nothing(self) -> None:
        self.registered()
        (self.cfg.config_dir / "clones.json").write_text("{", encoding="utf-8")
        with redirect_stdout(io.StringIO()) as out, redirect_stderr(io.StringIO()):
            self.assertEqual(run_cli(["clones", "--prune"], self.cfg, self.adapters), 1)
        self.assertIn("clones.json", out.getvalue())
        self.assertEqual(self.ios.deleted, [])


class TestIosClone(AcquireCase):
    def test_returns_the_new_device_only(self) -> None:
        ios = IOSAdapter(self.cfg)
        old = DeviceInfo("ios", "OLD", "copy", "Shutdown")
        new = DeviceInfo("ios", "NEW", "copy", "Shutdown")
        done = subprocess.CompletedProcess([], 0, "", "")
        with mock.patch("mobpool.platforms.ios.subprocess.run", return_value=done):
            with mock.patch.object(ios, "list_available_strict", side_effect=[[old], [old, new]]):
                self.assertEqual(ios.clone_device("SRC", "copy"), "NEW")
            with mock.patch.object(ios, "list_available_strict", side_effect=[[old], [old]]):
                with self.assertRaisesRegex(RuntimeError, "no copy appeared"):
                    ios.clone_device("SRC", "copy")


@unittest.skipUnless(os.uname().sysname == "Darwin", "cp -c is a macOS option")
class TestAvdCopy(AcquireCase):
    def setUp(self) -> None:
        super().setUp()
        patcher = mock.patch.dict(os.environ, {"ANDROID_AVD_HOME": str(self.root / "avd")})
        patcher.start()
        self.addCleanup(patcher.stop)
        self.folder = avd_home() / "Test.avd"
        self.folder.mkdir(parents=True)
        (avd_home() / "Test.ini").write_text(
            f"path={self.folder}\npath.rel=avd/Test.avd\ntarget=android-35\n", encoding="utf-8"
        )
        (self.folder / "config.ini").write_text("AvdId=Test\nhw.ramSize=2048\n", encoding="utf-8")
        (self.folder / "hardware-qemu.ini").write_text(str(self.folder), encoding="utf-8")
        (self.folder / "multiinstance.lock").touch()
        self.image("userdata-qemu.img")

    def image(self, backing: str) -> None:
        raw = b"QFI\xfb" + struct.pack(">IQI", 3, 32, len(backing)) + bytes(12) + backing.encode()
        (self.folder / "userdata-qemu.img.qcow2").write_bytes(raw)

    def tree(self) -> dict[str, bytes]:
        return {str(p): p.read_bytes() for p in sorted(avd_home().rglob("*")) if p.is_file()}

    def test_copy_is_independent_and_the_original_untouched(self) -> None:
        before = self.tree()
        copy_avd("Test", "mobpool-clone-1")
        copy = avd_home() / "mobpool-clone-1.avd"
        texts = [p.read_bytes() for p in [avd_home() / "mobpool-clone-1.ini", *copy.iterdir()]]
        self.assertFalse(any(b"Test" in text for text in texts))
        self.assertIn("hw.ramSize=2048", (copy / "config.ini").read_text(encoding="utf-8"))
        self.assertFalse((copy / "multiinstance.lock").exists())
        delete_avd("mobpool-clone-1")
        self.assertEqual(self.tree(), before)

    def test_refuses_ties_to_other_folders(self) -> None:
        self.image("/elsewhere/userdata.img")
        with self.assertRaisesRegex(RuntimeError, "builds on another folder"):
            copy_avd("Test", "mobpool-clone-1")
        self.image("userdata-qemu.img")
        (self.folder / "data").symlink_to(self.root)
        with self.assertRaisesRegex(RuntimeError, "is a link"):
            copy_avd("Test", "mobpool-clone-1")
        self.assertEqual({p.name for p in avd_home().iterdir()}, {"Test.avd", "Test.ini"})

    def test_failed_copy_leaves_no_files(self) -> None:
        (self.folder / "config.ini").unlink()
        with self.assertRaises(OSError):
            copy_avd("Test", "mobpool-clone-1")
        self.assertEqual({p.name for p in avd_home().iterdir()}, {"Test.avd", "Test.ini"})

    def test_delete_goes_by_name_not_by_ini_path(self) -> None:
        (avd_home() / "mobpool-clone-1.ini").write_text(f"path={self.folder}\n", encoding="utf-8")
        delete_avd("mobpool-clone-1")
        self.assertTrue((self.folder / "config.ini").exists())
        for bad in ("../Test", "..", "", "a/b"):
            with self.assertRaises(RuntimeError):
                delete_avd(bad)
        (avd_home() / "mobpool-clone-2.avd").symlink_to(self.folder)
        with self.assertRaises(RuntimeError):
            delete_avd("mobpool-clone-2")
        self.assertTrue((self.folder / "config.ini").exists())


if __name__ == "__main__":
    unittest.main()
