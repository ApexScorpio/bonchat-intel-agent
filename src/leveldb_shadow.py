"""Midnight parallel LevelDB shadow collector for bonchat-intel-agent.

Workflow (runs at 00:00:00, 2 minutes ahead of BONCHAT_INTEL_MEIANOITE):
  1. Wait for Guardian/Maestro (never hold intel_run_lock while waiting).
  2. Acquire intel_run_lock briefly for UI sync + snapshot only:
     - Step A: open each configured group on Acc3 (~3.5s settle) so BonChat
       pulls all messages of the day that just ended (23:59:59) into LevelDB.
     - Step B: cleanly close Acc3 (WM_CLOSE, fallback terminate), copy its
       `big` and `small` LevelDB directories (~20 MB) to D:\\BonChatIntel\\tmp\\,
       and relaunch Acc3 if it was running before.
  3. Release intel_run_lock IMMEDIATELY before extraction/media downloads.
  4. Step C: run `leveldb_extractor.extract_day` offline against the unlocked
     snapshot (capturing both `.ldb` and `.log` WAL records), download/decrypt
     images/PDFs/video thumbs, write `shadow_receipt.json`, and remove the
     temporary snapshot in `finally`.

Does NOT modify knowledge_base/, src/main.py, src/text_collector.py, or any
other BonChat profile (Acc1/Acc2).
"""
from __future__ import annotations

import argparse
from contextlib import contextmanager
import datetime as dt
import json
import logging
import os
from pathlib import Path
import shutil
import subprocess
import sys
import time

import psutil

BASE_DIR = Path(__file__).resolve().parent.parent
ACC3_EXE = r"S:\Users\lopes\AppData\Roaming\BonChat_Acc3_928250447\BonChat.exe"
ACC3_TDATA = r"S:\Users\lopes\AppData\Roaming\BonChat_Acc3_928250447\tdata"
SNAP_ROOT = Path(r"D:\BonChatIntel\tmp")
DEFAULT_OUT_ROOT = Path(r"D:\BonChatIntel\leveldb_exports")

WM_CLOSE = 0x0010

logger = logging.getLogger("LevelDBShadow")


def default_target_date(today: dt.date | None = None) -> str:
    base = today if today is not None else dt.date.today()
    return (base - dt.timedelta(days=1)).isoformat()


def setup_logging(target_date: str) -> Path:
    log_dir = BASE_DIR / "logs"
    log_dir.mkdir(parents=True, exist_ok=True)
    log_path = log_dir / f"leveldb_shadow_{target_date}.log"
    root = logging.getLogger()
    root.setLevel(logging.INFO)
    if not any(isinstance(h, logging.FileHandler) and getattr(h, "baseFilename", "") == str(log_path) for h in root.handlers):
        fh = logging.FileHandler(str(log_path), encoding="utf-8")
        fh.setFormatter(logging.Formatter("%(asctime)s [%(levelname)s] [%(name)s] %(message)s"))
        root.addHandler(fh)
    if sys.stdout is not None and not any(
        isinstance(h, logging.StreamHandler) and not isinstance(h, logging.FileHandler) for h in root.handlers
    ):
        sh = logging.StreamHandler(sys.stdout)
        sh.setFormatter(logging.Formatter("%(asctime)s [%(levelname)s] [%(name)s] %(message)s"))
        root.addHandler(sh)
    return log_path


def _norm_exe(path: str | None) -> str:
    if not path:
        return ""
    return os.path.normcase(os.path.abspath(path))


def _find_acc3_processes() -> list[psutil.Process]:
    target = _norm_exe(ACC3_EXE)
    procs: list[psutil.Process] = []
    for p in psutil.process_iter(["pid", "name", "exe"]):
        try:
            if (p.info.get("name") or "").casefold() != "bonchat.exe":
                continue
            if _norm_exe(p.info.get("exe")) == target:
                procs.append(p)
        except (psutil.NoSuchProcess, psutil.AccessDenied):
            continue
    return procs


def _get_acc3_window_desktops(pids: set[int]) -> dict[int, set[str]]:
    """Map Acc3 PIDs -> set of desktops ('TIMI_GHOST' / 'Default') where they own windows."""
    from .desktop_isolation import get_default_windows, get_ghost_windows

    mapping: dict[int, set[str]] = {}
    for desk_name, getter in (("TIMI_GHOST", get_ghost_windows), ("Default", get_default_windows)):
        try:
            windows = getter(include_minimized=True)
        except Exception:
            continue
        for w in windows:
            pid = int(w.get("pid") or 0)
            if pid and pid in pids:
                mapping.setdefault(pid, set()).add(desk_name)
    return mapping


def _post_wm_close_to_pids(pids: set[int]) -> int:
    """Post WM_CLOSE ONLY to top-level windows owned by `pids` on TIMI_GHOST (never Default)."""
    import win32gui
    import win32process
    from .desktop_isolation import get_ghost_windows

    posted = 0
    seen_hwnds: set[int] = set()
    try:
        windows = get_ghost_windows(include_minimized=True)
    except Exception:
        windows = []
    for w in windows:
        hwnd = int(w.get("hwnd") or 0)
        if not hwnd or hwnd in seen_hwnds:
            continue
        pid = int(w.get("pid") or 0)
        if not pid:
            try:
                _, pid = win32process.GetWindowThreadProcessId(hwnd)
            except Exception:
                continue
        if pid in pids:
            seen_hwnds.add(hwnd)
            try:
                win32gui.PostMessage(hwnd, WM_CLOSE, 0, 0)
                posted += 1
            except Exception:
                continue
    return posted


@contextmanager
def acquire_ui_lock_with_wait(max_wait_seconds: float = 600.0, poll_seconds: float = 5.0):
    """Yield to Guardian/Maestro without holding intel_run_lock, then acquire intel_run_lock."""
    from .process_guard import intel_run_lock, is_maestro_running

    deadline = time.monotonic() + max(0.0, float(max_wait_seconds))
    logged_guardian = False
    logged_lock = False

    while True:
        active, reason = is_maestro_running()
        if active:
            if not logged_guardian:
                logger.info("A aguardar fim de Guardian/Maestro antes da sync LevelDB: %s", reason)
                logged_guardian = True
            if time.monotonic() >= deadline:
                raise TimeoutError(f"GUARDIAN_WAIT_TIMEOUT: {reason}")
            time.sleep(poll_seconds)
            continue

        with intel_run_lock() as acquired:
            if acquired:
                # Re-verify Guardian didn't start while grabbing lock
                active2, reason2 = is_maestro_running()
                if not active2:
                    yield True
                    return
                logger.info("Guardian arrancou ao obter lock; a libertar imediatamente: %s", reason2)
            else:
                if not logged_lock:
                    logger.info("intel_run_lock ocupado; a aguardar para sync/snapshot LevelDB")
                    logged_lock = True
        if time.monotonic() >= deadline:
            raise TimeoutError("INTEL_RUN_LOCK_WAIT_TIMEOUT")
        time.sleep(poll_seconds)


def sync_all_groups_on_acc3(settle_seconds: float = 3.5) -> dict:
    """Open each configured canonical group on Acc3 so LevelDB syncs latest messages."""
    from .bonchat_reader import BonChatReader
    from .config import load_config
    from .process_guard import is_maestro_running

    t0 = time.monotonic()
    cfg = load_config()
    targets = list(cfg.get("channel_targets") or [])
    was_running = bool(_find_acc3_processes())
    report: dict = {
        "was_running": was_running,
        "was_ghost": False,
        "hwnd_found": False,
        "yielded_to_guardian": False,
        "channels": {},
    }

    reader = BonChatReader(tesseract_cmd=cfg.get("tesseract_cmd"))
    hwnd, launched_pid = reader.find_bonchat_window_for_exe(ACC3_EXE, auto_launch=True)
    if not hwnd and launched_pid:
        from .desktop_isolation import get_ghost_windows

        logger.info("A aguardar janela de Acc3 em TIMI_GHOST (pid=%s, ate 25s extra)...", launched_pid)
        deadline = time.monotonic() + 25.0
        while time.monotonic() < deadline:
            try:
                gw = get_ghost_windows(include_minimized=True)
            except Exception:
                gw = []
            for w in gw:
                c = str(w.get("class") or "").lower()
                if int(w.get("pid") or 0) == int(launched_pid) and "qt5qwindowicon" in c:
                    hwnd = int(w.get("hwnd") or 0)
                    if hwnd:
                        reader.hwnd = hwnd
                        reader.is_ghost = True
                        break
            if hwnd:
                break
            time.sleep(1.0)
    report["launched_pid"] = launched_pid
    report["was_ghost"] = bool(getattr(reader, "is_ghost", False))
    if not hwnd:
        logger.warning("Acc3 sem janela confirmada em TIMI_GHOST para sync; a prosseguir sem sync UI.")
        report["elapsed_s"] = round(time.monotonic() - t0, 2)
        return report
    if not report["was_ghost"]:
        logger.warning("Acc3 esta no desktop Default; a ignorar sync UI para nao tocar na sessao real.")
        report["skipped_real_desktop"] = True
        report["elapsed_s"] = round(time.monotonic() - t0, 2)
        return report

    report["hwnd_found"] = True
    logger.info(
        "Acc3 pronta para sync (hwnd=%s, ghost=%s, was_running=%s, grupos=%d)",
        hwnd, report["was_ghost"], was_running, len(targets),
    )

    for target in targets:
        ch_name = target.get("canonical_name") or target.get("display_name") or "unknown"
        active, reason = is_maestro_running()
        if active:
            logger.warning("Guardian/Maestro ativo (%s); a interromper sync UI no grupo %s.", reason, ch_name)
            report["yielded_to_guardian"] = True
            report["channels"][ch_name] = {"selected": False, "reason": f"guardian_active:{reason}"}
            break

        gt0 = time.monotonic()
        try:
            ok = bool(reader.select_channel(target, latest=True))
            if ok and settle_seconds > 0:
                time.sleep(settle_seconds)
            report["channels"][ch_name] = {
                "selected": ok,
                "elapsed_s": round(time.monotonic() - gt0, 2),
            }
            logger.info("Sync grupo %-38s selected=%s (%.2fs)", ch_name, ok, time.monotonic() - gt0)
        except Exception as exc:
            report["channels"][ch_name] = {
                "selected": False,
                "error": f"{type(exc).__name__}: {exc}",
                "elapsed_s": round(time.monotonic() - gt0, 2),
            }
            logger.warning("Falha ao sincronizar grupo %s: %s", ch_name, exc)

    report["elapsed_s"] = round(time.monotonic() - t0, 2)
    return report


def snapshot_acc3_leveldb(
    target_date: str,
    *,
    was_running: bool,
    was_ghost: bool,
    snap_root: Path = SNAP_ROOT,
    tdata_dir: str = ACC3_TDATA,
) -> tuple[str | None, dict]:
    """Flush Acc3 cleanly (if Guardian inactive), copy big+small LevelDB dirs, and relaunch Acc3."""
    from .leveldb_extractor import discover_profile_dbs
    from .process_guard import is_maestro_running

    active, reason = is_maestro_running()
    if active:
        logger.warning("Guardian/Maestro ativo (%s); snapshot sem fechar Acc3.", reason)
        return None, {"closed": False, "reason": "guardian_active", "guardian_reason": reason}

    procs = _find_acc3_processes()
    had_procs = bool(procs) or was_running
    closed_cleanly = True
    close_method = "not_running"

    if procs:
        pids = {p.pid for p in procs}
        desk_map = _get_acc3_window_desktops(pids)
        default_pids = sorted(pid for pid, desks in desk_map.items() if "Default" in desks)
        if default_pids:
            logger.warning(
                "Acc3 tem janela no desktop Default (pids=%s); snapshot abortado sem fechar nem tocar na sessao real.",
                default_pids,
            )
            return None, {
                "closed": False,
                "reason": "acc3_on_default_desktop",
                "default_pids": default_pids,
            }
        posted = _post_wm_close_to_pids(pids)
        logger.info("A fechar Acc3 em TIMI_GHOST (pids=%s, WM_CLOSE=%d) para flush do WAL LevelDB...", sorted(pids), posted)
        close_method = "wm_close"
        gone, alive = psutil.wait_procs(procs, timeout=6.0)
        if alive:
            close_method = "terminate_fallback"
            logger.warning("Acc3 ainda ativa apos 6s (%s); a enviar terminate()", [p.pid for p in alive])
            for p in alive:
                try:
                    p.terminate()
                except (psutil.NoSuchProcess, psutil.AccessDenied):
                    pass
            _gone2, alive2 = psutil.wait_procs(alive, timeout=4.0)
            if alive2:
                closed_cleanly = False
                logger.error("Acc3 nao terminou apos terminate(): %s", [p.pid for p in alive2])

    # Give filesystem handles a short moment to release after exit
    if procs and closed_cleanly:
        time.sleep(0.5)

    real_tdata = os.path.realpath(tdata_dir)
    dbs = discover_profile_dbs(real_tdata)
    snap_dir = snap_root / f"ldb_snap_{target_date}_{os.getpid()}"
    copied: list[str] = []
    copy_t0 = time.monotonic()

    try:
        snap_dir.mkdir(parents=True, exist_ok=True)
        for role in ("big", "small"):
            src = dbs.get(role)
            if not src or not os.path.isdir(src):
                continue
            dst = snap_dir / os.path.basename(src)
            shutil.copytree(src, dst, ignore=shutil.ignore_patterns("LOCK"))
            copied.append(os.path.basename(src))
        copy_seconds = round(time.monotonic() - copy_t0, 2)
        logger.info("Snapshot LevelDB Acc3 concluido em %.2fs: %s -> %s", copy_seconds, copied, snap_dir)
        snap_result = str(snap_dir) if copied else None
    except Exception as exc:
        copy_seconds = round(time.monotonic() - copy_t0, 2)
        logger.error("Erro ao copiar snapshot LevelDB Acc3: %s", exc)
        shutil.rmtree(snap_dir, ignore_errors=True)
        snap_result = None
        report_err = f"{type(exc).__name__}: {exc}"
    else:
        report_err = None

    # Immediately relaunch Acc3 ONLY inside TIMI_GHOST so Default desktop is never touched
    relaunched = False
    relaunch_pid = None
    if had_procs:
        active_now, _ = is_maestro_running()
        if not active_now:
            try:
                from .desktop_isolation import launch_process_on_ghost_desktop
                relaunch_pid = launch_process_on_ghost_desktop(ACC3_EXE, cwd=str(Path(ACC3_EXE).parent))
                relaunched = bool(relaunch_pid)
                if relaunched:
                    logger.info("Acc3 relancada apos snapshot (ghost=True, pid=%s)", relaunch_pid)
                else:
                    logger.error("Falha ao relancar Acc3 em TIMI_GHOST; nunca relancada no desktop Default.")
            except Exception as exc:
                logger.warning("Falha ao relancar Acc3 em TIMI_GHOST apos snapshot: %s", exc)

    report = {
        "closed": bool(procs) and closed_cleanly,
        "close_method": close_method,
        "real_tdata": real_tdata,
        "copied_dbs": copied,
        "copy_seconds": copy_seconds,
        "relaunched": relaunched,
        "relaunch_pid": relaunch_pid,
    }
    if report_err:
        report["error"] = report_err
    return snap_result, report


def run_shadow(args: argparse.Namespace, original_argv: list[str] | None = None) -> int:
    from .leveldb_extractor import PROFILES, discover_profile_dbs, extract_day
    from .process_guard import is_maestro_running

    target_date = args.date or default_target_date()
    dt.date.fromisoformat(target_date)
    profiles = [p.strip() for p in args.profiles.split(",") if p.strip()]
    out_root = Path(args.out_dir)
    setup_logging(target_date)
    started_at = dt.datetime.now().astimezone().isoformat()

    if args.dry_run:
        active, reason = is_maestro_running()
        acc3_real = os.path.realpath(ACC3_TDATA)
        acc3_dbs = discover_profile_dbs(acc3_real)
        acc3_procs = [p.pid for p in _find_acc3_processes()]
        summary = {
            "mode": "dry_run",
            "target_date": target_date,
            "profiles": profiles,
            "settle_seconds": args.settle_seconds,
            "download_images": args.download_images,
            "download_pdfs": args.download_pdfs,
            "download_video_thumbs": args.download_video_thumbs,
            "skip_sync": args.skip_sync,
            "skip_close": args.skip_close,
            "out_dir": str(out_root / target_date),
            "guardian_active": active,
            "guardian_reason": reason,
            "acc3_running_pids": acc3_procs,
            "acc3_real_tdata": acc3_real,
            "acc3_dbs": acc3_dbs,
            "profiles_available": {p: bool(PROFILES.get(p, {}).get("live")) for p in profiles},
        }
        print(json.dumps(summary, ensure_ascii=False, indent=2))
        logger.info("Dry-run concluido sem tocar UI, BonChat ou ficheiros.")
        return 0

    # Enforce 100% execution inside TIMI_GHOST whenever UI sync or snapshot close is enabled
    if not args.in_ghost and (not args.skip_sync or not args.skip_close):
        from .desktop_isolation import get_current_desktop_name, launch_process_on_ghost_desktop

        cur_desk = get_current_desktop_name()
        if cur_desk.casefold() != "timi_ghost":
            fwd_argv = list(original_argv) if original_argv is not None else sys.argv[1:]
            cmd = [sys.executable, "-B", "-u", "-m", "src.leveldb_shadow", *fwd_argv, "--in-ghost"]
            pid = launch_process_on_ghost_desktop(cmd, cwd=str(BASE_DIR))
            if not pid:
                logger.error("Falha ao re-executar LevelDB Shadow em TIMI_GHOST (desktop atual=%s); abortado sem tocar sessao real.", cur_desk)
                return 1
            logger.info("LevelDB Shadow delegado para TIMI_GHOST (desktop_origem=%s, pid=%s).", cur_desk, pid)
            return 0

    logger.info("=== Inicio LevelDB Shadow %s (profiles=%s, in_ghost=%s) ===", target_date, profiles, bool(args.in_ghost))
    sync_report: dict = {"skipped": bool(args.skip_sync)}
    snapshot_report: dict = {"closed": False, "skipped": bool(args.skip_close)}
    snap_dir: str | None = None
    receipt_path = out_root / target_date / "shadow_receipt.json"

    try:
        # Hold intel_run_lock ONLY during Step A (sync) + Step B (flush/snapshot)
        if not args.skip_sync or not args.skip_close:
            with acquire_ui_lock_with_wait(max_wait_seconds=args.max_wait_seconds):
                if not args.skip_sync:
                    sync_report = sync_all_groups_on_acc3(settle_seconds=args.settle_seconds)
                if not args.skip_close:
                    was_running = bool(sync_report.get("was_running")) or bool(_find_acc3_processes())
                    was_ghost = bool(sync_report.get("was_ghost"))
                    snap_dir, snapshot_report = snapshot_acc3_leveldb(
                        target_date,
                        was_running=was_running,
                        was_ghost=was_ghost,
                    )
        logger.info("Lock UI libertado; a iniciar extracao offline (snap_dir=%s).", snap_dir)

        # Step C: Offline extraction + media decryption (no UI lock held!)
        tdata_overrides = {"Acc3": snap_dir} if (snap_dir and os.path.isdir(snap_dir)) else None
        payload = extract_day(
            target_date,
            profiles,
            include_backup=False,
            download_images=args.download_images,
            download_pdfs=args.download_pdfs,
            download_video_thumbs=args.download_video_thumbs,
            out_root=out_root,
            tdata_overrides=tdata_overrides,
        )
        finished_at = dt.datetime.now().astimezone().isoformat()
        receipt = {
            "ok": True,
            "target_date": target_date,
            "started_at": started_at,
            "finished_at": finished_at,
            "profiles": profiles,
            "sync_report": sync_report,
            "snapshot_report": snapshot_report,
            "skipped_files": payload.get("skipped_files", []),
            "total_unique_messages": payload.get("total_unique_messages", 0),
            "truncated_content_total": payload.get("truncated_content_total", 0),
            "missing_canonical_groups": payload.get("missing_canonical_groups", []),
            "media_stats": payload.get("media_stats"),
            "summary_by_group": payload.get("summary_by_group", []),
        }
        receipt_path.parent.mkdir(parents=True, exist_ok=True)
        receipt_path.write_text(json.dumps(receipt, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        logger.info(
            "LevelDB Shadow %s concluido: total=%d truncated=%d receipt=%s",
            target_date,
            receipt["total_unique_messages"],
            receipt["truncated_content_total"],
            receipt_path,
        )
        return 0
    except Exception as exc:
        logger.exception("LevelDB Shadow %s falhou: %s", target_date, exc)
        err_receipt = {
            "ok": False,
            "target_date": target_date,
            "started_at": started_at,
            "finished_at": dt.datetime.now().astimezone().isoformat(),
            "profiles": profiles,
            "sync_report": sync_report,
            "snapshot_report": snapshot_report,
            "error": f"{type(exc).__name__}: {exc}",
        }
        try:
            receipt_path.parent.mkdir(parents=True, exist_ok=True)
            receipt_path.write_text(json.dumps(err_receipt, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        except Exception as rec_exc:
            logger.error("Falha ao gravar shadow_receipt de erro: %s", rec_exc)
        return 1
    finally:
        if snap_dir and os.path.isdir(snap_dir):
            shutil.rmtree(snap_dir, ignore_errors=True)
            logger.info("Snapshot temporario removido: %s", snap_dir)


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Midnight parallel BonChat LevelDB shadow collector")
    parser.add_argument("--date", default=None, help="Target date YYYY-MM-DD (default: yesterday)")
    parser.add_argument("--profiles", default="Acc3,Acc2", help="Comma-separated profiles (default: Acc3,Acc2)")
    parser.add_argument("--settle-seconds", type=float, default=3.5, help="Wait after opening each group for sync")
    parser.add_argument("--max-wait-seconds", type=float, default=600.0, help="Max wait for Guardian/intel_run_lock")
    parser.add_argument("--download-images", action="store_true", help="Decrypt/download full-res images")
    parser.add_argument("--download-pdfs", action="store_true", help="Decrypt/download documents/PDFs")
    parser.add_argument("--download-video-thumbs", action="store_true", help="Decrypt/download video thumbnails")
    parser.add_argument("--skip-sync", action="store_true", help="Skip 10-group UI sync on Acc3")
    parser.add_argument("--skip-close", action="store_true", help="Skip closing/snapshotting Acc3 LevelDB")
    parser.add_argument("--dry-run", action="store_true", help="Log planned actions without touching UI or files")
    parser.add_argument("--in-ghost", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument("--out-dir", default=str(DEFAULT_OUT_ROOT), help="Output directory root")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    raw_argv = list(argv) if argv is not None else sys.argv[1:]
    return run_shadow(parse_args(raw_argv), original_argv=raw_argv)


if __name__ == "__main__":
    raise SystemExit(main())
