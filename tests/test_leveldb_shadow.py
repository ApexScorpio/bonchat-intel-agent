import datetime as dt
import os
from pathlib import Path
import tempfile
import unittest
from unittest import mock

from src import leveldb_extractor as lx
from src import leveldb_shadow as ls


class LevelDBShadowTests(unittest.TestCase):
    def test_default_target_date_is_yesterday(self):
        self.assertEqual(ls.default_target_date(dt.date(2026, 12, 30)), "2026-12-29")
        self.assertEqual(ls.default_target_date(dt.date(2027, 1, 1)), "2026-12-31")

    def test_dry_run_never_touches_ui_or_closes_bonchat(self):
        args = ls.parse_args(["--dry-run"])
        with (
            mock.patch.object(ls, "sync_all_groups_on_acc3", side_effect=AssertionError("must not sync")),
            mock.patch.object(ls, "snapshot_acc3_leveldb", side_effect=AssertionError("must not snapshot")),
            mock.patch.object(lx, "extract_day", side_effect=AssertionError("must not extract")),
            mock.patch("src.process_guard.is_maestro_running", return_value=(False, "")),
            mock.patch.object(ls, "_find_acc3_processes", return_value=[]),
            mock.patch.object(ls, "setup_logging", return_value=Path("dry.log")),
        ):
            rc = ls.run_shadow(args)
        self.assertEqual(rc, 0)

    def test_snapshot_aborts_close_when_guardian_active(self):
        with (
            mock.patch("src.process_guard.is_maestro_running", return_value=(True, "guardian_running")),
            mock.patch.object(ls, "_find_acc3_processes", side_effect=AssertionError("must not enumerate/kill")),
            mock.patch.object(ls, "_post_wm_close_to_pids", side_effect=AssertionError("must not close")),
        ):
            snap_dir, report = ls.snapshot_acc3_leveldb(
                "2026-12-29", was_running=True, was_ghost=False
            )
        self.assertIsNone(snap_dir)
        self.assertFalse(report["closed"])
        self.assertEqual(report["reason"], "guardian_active")

    def test_snapshot_copies_dbs_and_cleans_up_in_finally(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            fake_tdata = tmp_path / "tdata"
            big_db = fake_tdata / "F51787E5E873B05C00"
            small_db = fake_tdata / "34D67E4F55A92F0C00"
            big_db.mkdir(parents=True)
            small_db.mkdir(parents=True)
            (big_db / "CURRENT").write_text("MANIFEST-000001\n", encoding="utf-8")
            (big_db / "000001.log").write_bytes(b"wal")
            (big_db / "LOCK").write_bytes(b"")
            (small_db / "CURRENT").write_text("MANIFEST-000001\n", encoding="utf-8")
            snap_root = tmp_path / "snaps"

            with (
                mock.patch("src.process_guard.is_maestro_running", return_value=(False, "")),
                mock.patch.object(ls, "_find_acc3_processes", return_value=[]),
                mock.patch.object(
                    lx,
                    "discover_profile_dbs",
                    return_value={"big": str(big_db), "small": str(small_db), "d8": None},
                ),
            ):
                snap_dir, report = ls.snapshot_acc3_leveldb(
                    "2026-12-29",
                    was_running=False,
                    was_ghost=False,
                    snap_root=snap_root,
                    tdata_dir=str(fake_tdata),
                )

            self.assertIsNotNone(snap_dir)
            self.assertTrue(os.path.isdir(snap_dir))
            self.assertTrue((Path(snap_dir) / "F51787E5E873B05C00" / "000001.log").exists())
            self.assertFalse((Path(snap_dir) / "F51787E5E873B05C00" / "LOCK").exists())
            self.assertEqual(sorted(report["copied_dbs"]), ["34D67E4F55A92F0C00", "F51787E5E873B05C00"])

            # Now verify run_shadow cleans up snap_dir even when extract_day raises
            args = ls.parse_args(["--date", "2026-12-29", "--skip-sync", "--out-dir", str(tmp_path / "out")])
            from contextlib import nullcontext

            with (
                mock.patch.object(ls, "setup_logging", return_value=tmp_path / "test.log"),
                mock.patch.object(ls, "acquire_ui_lock_with_wait", return_value=nullcontext(True)),
                mock.patch.object(ls, "_find_acc3_processes", return_value=[]),
                mock.patch.object(
                    ls,
                    "snapshot_acc3_leveldb",
                    return_value=(snap_dir, {"closed": False, "copied_dbs": report["copied_dbs"]}),
                ),
                mock.patch.object(lx, "extract_day", side_effect=RuntimeError("boom")),
            ):
                with self.assertRaises(RuntimeError):
                    ls.run_shadow(args)

            self.assertFalse(os.path.exists(snap_dir), "temp snapshot must be deleted in finally")

    def test_tdata_overrides_used_by_extract_day(self):
        with tempfile.TemporaryDirectory() as tmp:
            override_dir = Path(tmp) / "snap_acc3"
            override_dir.mkdir(parents=True)
            seen_dirs = []

            def fake_discover(tdir):
                seen_dirs.append(str(tdir))
                return {"big": None, "small": None, "d8": None}

            with mock.patch.object(lx, "discover_profile_dbs", side_effect=fake_discover):
                lx.extract_day(
                    "2026-12-29",
                    ["Acc3"],
                    include_backup=False,
                    out_root=Path(tmp) / "out",
                    tdata_overrides={"Acc3": str(override_dir)},
                )

            self.assertEqual(seen_dirs, [str(override_dir)])


if __name__ == "__main__":
    unittest.main()
