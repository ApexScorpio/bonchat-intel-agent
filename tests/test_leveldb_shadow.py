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

            # Now verify run_shadow catches error, writes error receipt (ok=False), returns 1, and cleans snap_dir
            args = ls.parse_args(["--date", "2026-12-29", "--skip-sync", "--in-ghost", "--out-dir", str(tmp_path / "out")])
            from contextlib import nullcontext
            import json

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
                rc = ls.run_shadow(args)

            self.assertEqual(rc, 1)
            self.assertFalse(os.path.exists(snap_dir), "temp snapshot must be deleted in finally")
            receipt_file = tmp_path / "out" / "2026-12-29" / "shadow_receipt.json"
            self.assertTrue(receipt_file.is_file())
            err_rec = json.loads(receipt_file.read_text(encoding="utf-8"))
            self.assertFalse(err_rec["ok"])
            self.assertIn("RuntimeError: boom", err_rec["error"])

    def test_snapshot_always_relaunches_in_ghost_never_popen(self):
        with tempfile.TemporaryDirectory() as tmp:
            fake_tdata = Path(tmp) / "tdata"
            big_db = fake_tdata / "F51787E5E873B05C00"
            big_db.mkdir(parents=True)
            (big_db / "CURRENT").write_text("MANIFEST-000001\n", encoding="utf-8")
            with (
                mock.patch("src.process_guard.is_maestro_running", return_value=(False, "")),
                mock.patch.object(ls, "_find_acc3_processes", return_value=[]),
                mock.patch.object(
                    lx,
                    "discover_profile_dbs",
                    return_value={"big": str(big_db), "small": None, "d8": None},
                ),
                mock.patch("src.desktop_isolation.launch_process_on_ghost_desktop", return_value=4242) as m_ghost,
                mock.patch.object(ls.subprocess, "Popen", side_effect=AssertionError("must never Popen on Default")),
            ):
                snap_dir, report = ls.snapshot_acc3_leveldb(
                    "2026-12-29",
                    was_running=True,
                    was_ghost=False,
                    snap_root=Path(tmp) / "snaps",
                    tdata_dir=str(fake_tdata),
                )
            self.assertTrue(report["relaunched"])
            self.assertEqual(report["relaunch_pid"], 4242)
            m_ghost.assert_called_once()
            if snap_dir and os.path.isdir(snap_dir):
                import shutil
                shutil.rmtree(snap_dir, ignore_errors=True)

    def test_post_wm_close_only_touches_ghost_windows(self):
        fake_ghost = [{"hwnd": 111, "pid": 999, "class": "Qt5QWindowIcon"}]
        fake_default = [{"hwnd": 222, "pid": 999, "class": "Qt5QWindowIcon"}]
        posted = []
        with (
            mock.patch("src.desktop_isolation.get_ghost_windows", return_value=fake_ghost),
            mock.patch("src.desktop_isolation.get_default_windows", return_value=fake_default) as m_def,
            mock.patch("win32gui.PostMessage", side_effect=lambda h, m, w, l: posted.append((h, m))),
        ):
            count = ls._post_wm_close_to_pids({999})
        self.assertEqual(count, 1)
        self.assertEqual(posted, [(111, ls.WM_CLOSE)])
        m_def.assert_not_called()

    def test_run_shadow_reexecs_in_ghost_when_on_default(self):
        args = ls.parse_args(["--date", "2026-12-29"])
        with (
            mock.patch.object(ls, "setup_logging", return_value=Path("g.log")),
            mock.patch("src.desktop_isolation.get_current_desktop_name", return_value="Default"),
            mock.patch("src.desktop_isolation.launch_process_on_ghost_desktop", return_value=7777) as m_ghost,
            mock.patch.object(ls, "acquire_ui_lock_with_wait", side_effect=AssertionError("must delegate first")),
        ):
            rc = ls.run_shadow(args, original_argv=["--date", "2026-12-29"])
        self.assertEqual(rc, 0)
        m_ghost.assert_called_once()
        cmd = m_ghost.call_args[0][0]
        self.assertIn("--in-ghost", cmd)

    def test_snapshot_aborts_if_acc3_owns_default_desktop_window(self):
        fake_proc = mock.MagicMock()
        fake_proc.pid = 555
        with (
            mock.patch("src.process_guard.is_maestro_running", return_value=(False, "")),
            mock.patch.object(ls, "_find_acc3_processes", return_value=[fake_proc]),
            mock.patch.object(ls, "_get_acc3_window_desktops", return_value={555: {"Default"}}),
            mock.patch.object(ls, "_post_wm_close_to_pids", side_effect=AssertionError("must not close Default")),
        ):
            snap_dir, report = ls.snapshot_acc3_leveldb("2026-12-29", was_running=True, was_ghost=False)
        self.assertIsNone(snap_dir)
        self.assertFalse(report["closed"])
        self.assertEqual(report["reason"], "acc3_on_default_desktop")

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
