from contextlib import redirect_stderr
import io
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest import mock

from mobpool.config import load_config


class TestConfig(unittest.TestCase):
    def test_loads_local_config_json(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg_dir = Path(tmp)
            (cfg_dir / "config.json").write_text(
                json.dumps(
                    {
                        "app_id": "com.example.dev",
                        "worktree_claims_dir": "~/claims/worktrees",
                        "ios_cap": 3,
                        "default_ttl_sec": 7200,
                    }
                ),
                encoding="utf-8",
            )
            with mock.patch.dict(
                os.environ,
                {"MOBPOOL_CONFIG_DIR": str(cfg_dir)},
                clear=True,
            ):
                cfg = load_config()
            self.assertEqual(cfg.app_id, "com.example.dev")
            self.assertEqual(cfg.rb_claims_dir, Path("~/claims/worktrees").expanduser())
            self.assertEqual(cfg.ios_cap, 3)
            self.assertEqual(cfg.default_ttl_sec, 7200)

    def test_env_overrides_local_config_json(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg_dir = Path(tmp)
            (cfg_dir / "config.json").write_text(
                json.dumps(
                    {
                        "app_id": "com.example.file",
                        "worktree_claims_dir": "/tmp/file-claims",
                        "ios_cap": 3,
                    }
                ),
                encoding="utf-8",
            )
            with mock.patch.dict(
                os.environ,
                {
                    "MOBPOOL_CONFIG_DIR": str(cfg_dir),
                    "MOBPOOL_APP_ID": "com.example.env",
                    "MOBPOOL_WORKTREE_CLAIMS_DIR": "/tmp/env-claims",
                    "MOBPOOL_IOS_CAP": "1",
                },
                clear=True,
            ):
                cfg = load_config()
            self.assertEqual(cfg.app_id, "com.example.env")
            self.assertEqual(cfg.rb_claims_dir, Path("/tmp/env-claims"))
            self.assertEqual(cfg.ios_cap, 1)

    def test_invalid_json_warns_and_falls_back_to_defaults(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg_dir = Path(tmp)
            (cfg_dir / "config.json").write_text("{not json", encoding="utf-8")
            err = io.StringIO()
            with mock.patch.dict(
                os.environ,
                {"MOBPOOL_CONFIG_DIR": str(cfg_dir)},
                clear=True,
            ):
                with redirect_stderr(err):
                    cfg = load_config()
            self.assertEqual(cfg.ios_cap, 2)
            self.assertEqual(cfg.default_ttl_sec, 3600)
            self.assertIn("mobpool: warning:", err.getvalue())
            self.assertIn("ignoring invalid config file", err.getvalue())
            self.assertIn(str(cfg_dir), err.getvalue())

    def test_non_object_json_warns_and_falls_back_to_defaults(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg_dir = Path(tmp)
            (cfg_dir / "config.json").write_text("[1, 2, 3]", encoding="utf-8")
            err = io.StringIO()
            with mock.patch.dict(
                os.environ,
                {"MOBPOOL_CONFIG_DIR": str(cfg_dir)},
                clear=True,
            ):
                with redirect_stderr(err):
                    cfg = load_config()
            self.assertEqual(cfg.ios_cap, 2)
            self.assertIn("expected a JSON object", err.getvalue())

    def test_invalid_int_values_warn_and_use_defaults(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg_dir = Path(tmp)
            (cfg_dir / "config.json").write_text(
                json.dumps({"ios_cap": "three", "android_cap": 1.5}),
                encoding="utf-8",
            )
            err = io.StringIO()
            with mock.patch.dict(
                os.environ,
                {
                    "MOBPOOL_CONFIG_DIR": str(cfg_dir),
                    "MOBPOOL_TOTAL_CAP": "banana",
                },
                clear=True,
            ):
                with redirect_stderr(err):
                    cfg = load_config()
            self.assertEqual(cfg.ios_cap, 2)
            self.assertEqual(cfg.android_cap, 1)
            self.assertEqual(cfg.total_cap, 2)
            self.assertIn("ios_cap", err.getvalue())
            self.assertIn("android_cap", err.getvalue())
            self.assertIn("MOBPOOL_TOTAL_CAP", err.getvalue())

    def test_valid_config_produces_no_warning(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg_dir = Path(tmp)
            (cfg_dir / "config.json").write_text(
                json.dumps({"ios_cap": 3, "android_cap": "1", "total_cap": ""}),
                encoding="utf-8",
            )
            err = io.StringIO()
            with mock.patch.dict(
                os.environ,
                {"MOBPOOL_CONFIG_DIR": str(cfg_dir)},
                clear=True,
            ):
                with redirect_stderr(err):
                    cfg = load_config()
            self.assertEqual(cfg.ios_cap, 3)
            self.assertEqual(cfg.android_cap, 1)
            self.assertEqual(cfg.total_cap, 2)
            self.assertEqual(err.getvalue(), "")


if __name__ == "__main__":
    unittest.main()
