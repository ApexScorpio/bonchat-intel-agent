"""BonChat LevelDB message and encrypted media extractor (read-only).

Reads BonChat local LevelDB databases (.ldb SSTables and readable .log WALs)
without modifying profiles, interrupting running BonChat/Guardian sessions,
or installing external packages.

Keystreams are cached locally in `data/leveldb_keystreams.json` (never committed
or printed). Attachment FileKey values are never exported to JSON/Markdown.
"""
from __future__ import annotations

import argparse
import base64
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor, as_completed
import datetime as dt
import glob
import hashlib
import io
import json
import os
from pathlib import Path
import re
import struct
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request

from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes


def _hidden_subprocess_kwargs(*, with_input: bool = False) -> dict:
    """Return Windows kwargs that prevent any console window flash."""
    if os.name != "nt":
        return {}
    si = subprocess.STARTUPINFO()
    si.dwFlags |= subprocess.STARTF_USESHOWWINDOW
    si.wShowWindow = subprocess.SW_HIDE
    kw: dict = {
        "creationflags": subprocess.CREATE_NO_WINDOW,
        "startupinfo": si,
    }
    if not with_input:
        kw["stdin"] = subprocess.DEVNULL
    return kw

BASE_DIR = Path(__file__).resolve().parent.parent
KEYSTREAM_CACHE_PATH = BASE_DIR / "data" / "leveldb_keystreams.json"
GROUP_NAMES_CACHE_PATH = BASE_DIR / "data" / "leveldb_group_names.json"
DEFAULT_OUT_ROOT = Path(r"D:\BonChatIntel\leveldb_exports")

# Known BonChat Windows desktop profiles (paths are read-only)
PROFILES: dict[str, dict[str, str | None]] = {
    "Acc1": {
        "live": r"S:\Users\lopes\AppData\Roaming\BonChat\tdata",
        "backup": r"S:\Users\lopes\AppData\Roaming\_BONCHAT_BACKUP_20261229\Acc1_tdata",
    },
    "Acc2": {
        "live": r"S:\Users\lopes\AppData\Roaming\BonChat_Acc2_916621451\tdata",
        "backup": None,
    },
    "Acc3": {
        "live": r"S:\Users\lopes\AppData\Roaming\BonChat_Acc3_928250447\tdata",
        "backup": r"S:\Users\lopes\AppData\Roaming\_BONCHAT_BACKUP_20261229\Acc3_tdata",
    },
}

KNOWN_PEER_IDS = [
    "u952897361356_1767537397460",  # TIMI-68
    "u969319143149_1767533208123",  # TIMI--NO.08
    "u952897361356_1772902430621",  # Theodore.Grupo de Agentes20
    "u969319143149_1785856798989",  # Equipa de Agentes de Elite da TIMI
    "u921949228821_1794423945649",  # TIMI Mall
]

KNOWN_GROUP_NAMES: dict[str, str] = {
    "u952897361356_1767537397460": "TIMI-68",
    "u969319143149_1767533208123": "TIMI--NO.08",
    "u952897361356_1772902430621": "Theodore.Grupo de Agentes20",
    "u969319143149_1785856798989": "Equipa de Agentes de Elite da TIMI",
    "u952897361356_1795636445031": "Parceiro sénior.",
    "u921949228821_1794423945649": "TIMI Mall",
    "u969319143149_1767703044358": "TIMI-NeWs",
}


def _load_group_names_cache(cache_path: Path = GROUP_NAMES_CACHE_PATH) -> dict[str, str]:
    if not cache_path.is_file():
        return {}
    try:
        data = json.loads(cache_path.read_text(encoding="utf-8"))
        return {str(k): str(v) for k, v in data.items() if isinstance(k, str) and isinstance(v, str) and v.strip()}
    except Exception:
        return {}


def _save_group_names_cache(mapping: dict[str, str], cache_path: Path = GROUP_NAMES_CACHE_PATH) -> None:
    try:
        cache_path.parent.mkdir(parents=True, exist_ok=True)
        tmp = cache_path.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(mapping, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        os.replace(tmp, cache_path)
    except Exception:
        pass


def reconcile_record_names(
    records: list[dict],
    all_groups: dict[str, str],
    all_users: dict[str, str],
    all_remarks: dict[str, str],
    cached_group_names: dict[str, str] | None = None,
) -> None:
    """Resolve group_name and author consistently across all merged profiles."""
    cached = cached_group_names or {}
    for rec in records:
        pid = str(rec.get("peer_id") or "")
        if pid in all_groups:
            rec["group_name"] = all_groups[pid]
        elif pid in KNOWN_GROUP_NAMES:
            rec["group_name"] = KNOWN_GROUP_NAMES[pid]
        elif pid in cached:
            rec["group_name"] = cached[pid]
        elif pid in all_remarks:
            rec["group_name"] = all_remarks[pid]
        elif pid in all_users:
            rec["group_name"] = f"DM: {all_users[pid]}"
        elif not rec.get("group_name"):
            rec["group_name"] = pid

        sid = str(rec.get("src_id") or "")
        if sid:
            rec["author"] = all_remarks.get(sid) or all_users.get(sid) or rec.get("author") or sid

CANONICAL_GROUPS = [
    "TIMI-68",
    "TIMI--NO.08",
    "Theodore.Grupo de Agentes20",
    "Equipa de Agentes de Elite da TIMI",
    "Parceiro sénior.",
    "TIMI Mall",
    "TIMI-NeWs",
    "TIMI PORTUGAL DREAM TEAM",
    "Grupo de Recompensas por Objetivos 1",
    "Grupo de reuniões",
]

WANTED_MSG_FIELDS = {
    b"timestamp",
    b"with",
    b"src",
    b"content",
    b"attachment",
    b"type",
    b"chatType",
    b"seqNo",
}

LEVELDB_MAGIC = b"\x57\xfb\x80\x8b\x24\x75\x47\xdb"
HEX18_DB_RE = re.compile(r"^[0-9A-F]{16}00$")
MSG_HEADER_RE = re.compile(r"(?m)^[^\r\n]+?, \[\d{4}\.\d{2}\.\d{2} \d{2}:\d{2}\]\r?\n")
TS_13_RE = re.compile(r"^1[78]\d{11}$")
UUID_RE = re.compile(r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$")
LOCALFILE_RE = re.compile(r"D877F783D5D3EF8C[/\\]([0-9a-fA-F]{32})")
KEY_FIELD_NAME_RE = re.compile(r"key", re.IGNORECASE)

MAX_PDF_BYTES = 50 * 1024 * 1024
MAX_IMG_BYTES = 25 * 1024 * 1024


# ---------------------------------------------------------------------------
# Low-level LevelDB readers (pure Python, zero external dependencies)
# ---------------------------------------------------------------------------

def read_varint(buf: bytes, pos: int) -> tuple[int, int]:
    val = 0
    shift = 0
    n = len(buf)
    while pos < n:
        b = buf[pos]
        pos += 1
        val |= (b & 0x7F) << shift
        if not (b & 0x80):
            return val, pos
        shift += 7
    raise EOFError("Truncated varint")


def snappy_uncompress(data: bytes) -> bytes:
    i = 0
    n = len(data)
    ulen = 0
    shift = 0
    while i < n:
        b = data[i]
        i += 1
        ulen |= (b & 0x7F) << shift
        if not (b & 0x80):
            break
        shift += 7
    out = bytearray()
    while i < n:
        tag = data[i]
        i += 1
        ttype = tag & 0x03
        if ttype == 0:
            l = tag >> 2
            if l < 60:
                length = l + 1
            else:
                nb = l - 59
                length = int.from_bytes(data[i:i + nb], "little") + 1
                i += nb
            out.extend(data[i:i + length])
            i += length
        else:
            if ttype == 1:
                length = ((tag >> 2) & 0x07) + 4
                offset = ((tag & 0xE0) << 3) | data[i]
                i += 1
            elif ttype == 2:
                length = (tag >> 2) + 1
                offset = int.from_bytes(data[i:i + 2], "little")
                i += 2
            else:
                length = (tag >> 2) + 1
                offset = int.from_bytes(data[i:i + 4], "little")
                i += 4
            if offset == 0 or offset > len(out):
                raise ValueError(f"Bad snappy offset {offset} at out_len={len(out)}")
            start = len(out) - offset
            if length <= offset:
                out.extend(out[start:start + length])
            else:
                for _ in range(length):
                    out.append(out[-offset])
    return bytes(out)


def parse_block(raw: bytes) -> list[tuple[bytes, bytes]]:
    if len(raw) < 4:
        return []
    num_restarts = struct.unpack("<I", raw[-4:])[0]
    limit = len(raw) - 4 - 4 * num_restarts
    pos = 0
    last_key = b""
    entries: list[tuple[bytes, bytes]] = []
    while pos < limit:
        shared, pos = read_varint(raw, pos)
        non_shared, pos = read_varint(raw, pos)
        val_len, pos = read_varint(raw, pos)
        key = last_key[:shared] + raw[pos:pos + non_shared]
        pos += non_shared
        val = raw[pos:pos + val_len]
        pos += val_len
        last_key = key
        entries.append((key, val))
    return entries


def iter_ldb(
    path: str | Path,
    key_min: bytes | None = None,
    key_max: bytes | None = None,
    skipped_files: list[dict[str, str]] | None = None,
):
    """Yield (user_key, seq, vtype, val) from a LevelDB SSTable (.ldb)."""
    path_str = str(path)
    try:
        with open(path_str, "rb") as f:
            f.seek(0, 2)
            sz = f.tell()
            if sz < 48:
                return
            f.seek(sz - 48)
            footer = f.read(48)
            if footer[40:48] != LEVELDB_MAGIC:
                return
            _, p = read_varint(footer, 0)  # metaindex offset
            _, p = read_varint(footer, p)  # metaindex size
            io_off, p = read_varint(footer, p)
            isz, p = read_varint(footer, p)
            f.seek(io_off)
            ir = f.read(isz + 5)
            if len(ir) < isz + 1:
                return
            idx_raw = snappy_uncompress(ir[:isz]) if ir[isz] == 1 else ir[:isz]
            idx_entries = parse_block(idx_raw)
            prev_sep = b""
            for sep_ik, handle in idx_entries:
                sep_uk = sep_ik[:-8] if len(sep_ik) >= 8 else sep_ik
                if key_max is not None and prev_sep > key_max:
                    break
                if key_min is not None and sep_uk < key_min:
                    prev_sep = sep_uk
                    continue
                prev_sep = sep_uk
                bo, pp = read_varint(handle, 0)
                bs, pp = read_varint(handle, pp)
                f.seek(bo)
                br = f.read(bs + 5)
                if len(br) < bs + 1:
                    continue
                bd = snappy_uncompress(br[:bs]) if br[bs] == 1 else br[:bs]
                for ik, val in parse_block(bd):
                    if len(ik) < 8:
                        continue
                    trailer = struct.unpack("<Q", ik[-8:])[0]
                    vtype = trailer & 0xFF
                    seq = trailer >> 8
                    yield ik[:-8], seq, vtype, val
    except (FileNotFoundError, PermissionError, OSError) as exc:
        if skipped_files is not None:
            skipped_files.append({"path": path_str, "reason": f"{type(exc).__name__}: {exc}"})
        return


def iter_wal(path: str | Path, skipped_files: list[dict[str, str]] | None = None):
    """Yield (user_key, seq, vtype, val) from a LevelDB WAL (.log)."""
    path_str = str(path)
    try:
        with open(path_str, "rb") as f:
            data = f.read()
    except (PermissionError, OSError) as exc:
        if skipped_files is not None:
            skipped_files.append({"path": path_str, "reason": f"{type(exc).__name__}: {exc}"})
        return

    pos = 0
    n = len(data)
    cur = bytearray()
    recs: list[bytes] = []
    while pos + 7 <= n:
        rem = 32768 - (pos % 32768)
        if rem < 7:
            pos += rem
            continue
        _crc, rlen, rtype = struct.unpack("<IHB", data[pos:pos + 7])
        pos += 7
        if rtype == 0:
            pos += rem - 7
            continue
        if pos + rlen > n:
            break
        pl = data[pos:pos + rlen]
        pos += rlen
        if rtype == 1:
            recs.append(pl)
        elif rtype == 2:
            cur = bytearray(pl)
        elif rtype == 3:
            cur.extend(pl)
        elif rtype == 4:
            cur.extend(pl)
            recs.append(bytes(cur))
            cur = bytearray()

    for rec in recs:
        if len(rec) < 12:
            continue
        base_seq, cnt = struct.unpack("<QI", rec[:12])
        p = 12
        for i in range(cnt):
            if p >= len(rec):
                break
            vtype = rec[p]
            p += 1
            try:
                kl, p = read_varint(rec, p)
                uk = rec[p:p + kl]
                p += kl
                if vtype == 1:
                    vl, p = read_varint(rec, p)
                    val = rec[p:p + vl]
                    p += vl
                    yield uk, base_seq + i, vtype, val
                else:
                    yield uk, base_seq + i, vtype, b""
            except EOFError:
                break


# ---------------------------------------------------------------------------
# Qt QVariant helpers
# ---------------------------------------------------------------------------

def xor_bytes(a: bytes, b: bytes) -> bytes:
    n = min(len(a), len(b))
    return bytes(a[i] ^ b[i] for i in range(n))


def qv_str(s: str) -> bytes:
    b = s.encode("utf-16-be")
    return struct.pack(">IBI", 10, 0, len(b)) + b


def qv_int(v: int) -> bytes:
    return struct.pack(">IBi", 2, 0, v)


def decode_qv_header(ct: bytes, ks: bytes):
    if len(ct) < 25:
        return None
    pt_len = len(ct) - 16
    use = min(pt_len, len(ks))
    if use < 9:
        return None
    dec = xor_bytes(ct[:use], ks[:use])
    qtype = struct.unpack(">I", dec[:4])[0]
    if qtype == 10:
        if dec[4] != 0:
            return (10, 0, b"")
        blen = struct.unpack(">I", dec[5:9])[0]
        return (10, blen, dec[9:])
    if qtype == 2:
        return (2, 4, struct.unpack(">i", dec[5:9])[0])
    return (qtype, pt_len - 9, dec[9:])


def decode_qv_str(ct: bytes, ks: bytes) -> tuple[str, int, bool] | None:
    if len(ct) < 25:
        return None
    pt = xor_bytes(ct[:-16], ks)
    if len(pt) < 9:
        return None
    qtype = struct.unpack(">I", pt[:4])[0]
    if qtype != 10:
        return None
    if pt[4] != 0:
        return ("", 0, False)
    blen = struct.unpack(">I", pt[5:9])[0]
    avail = len(pt) - 9
    truncated = blen > avail
    take = min(blen, avail)
    if take % 2 != 0:
        take -= 1
    return (pt[9:9 + take].decode("utf-16-be", "replace"), blen, truncated)


def decode_qv_int(ct: bytes, ks: bytes) -> int | None:
    if len(ct) < 25:
        return None
    pt = xor_bytes(ct[:min(len(ct) - 16, 16)], ks)
    if len(pt) < 9:
        return None
    qtype = struct.unpack(">I", pt[:4])[0]
    if qtype == 2:
        return struct.unpack(">i", pt[5:9])[0]
    if qtype == 10:
        r = decode_qv_str(ct, ks)
        if r and r[0].lstrip("-").isdigit():
            return int(r[0])
    return None


# ---------------------------------------------------------------------------
# Profile & LevelDB discovery
# ---------------------------------------------------------------------------

def discover_profile_dbs(tdata_dir: str | Path) -> dict[str, str | None]:
    """Locate the active `big` (messages) and `small` (groups/users/files) LevelDBs."""
    root = Path(tdata_dir)
    result: dict[str, str | None] = {"big": None, "small": None, "d8": None}
    if not root.is_dir():
        return result

    d8 = root / "D877F783D5D3EF8C"
    if d8.is_dir():
        result["d8"] = str(d8)

    candidates: list[tuple[str, int, int, int]] = []  # (path, msg_hits, meta_hits, total_size)
    for entry in os.scandir(root):
        if not entry.is_dir() or not HEX18_DB_RE.match(entry.name):
            continue
        db_path = Path(entry.path)
        ldbs = sorted(glob.glob(str(db_path / "*.ldb")), key=os.path.getmtime, reverse=True)
        logs = sorted(glob.glob(str(db_path / "*.log")), key=os.path.getmtime, reverse=True)
        if not (db_path / "CURRENT").exists() and not ldbs and not logs:
            continue

        msg_hits = 0
        meta_hits = 0
        total_size = sum(os.path.getsize(p) for p in ldbs + logs if os.path.exists(p))

        for ldb in ldbs[:3]:
            try:
                for uk, _seq, _vt, _val in iter_ldb(ldb, key_min=b"message:", key_max=b"message;"):
                    if uk.startswith(b"message:"):
                        msg_hits += 1
                        if msg_hits >= 5:
                            break
            except Exception:
                pass
            if msg_hits >= 5:
                break
            try:
                for uk, _seq, _vt, _val in iter_ldb(ldb, key_min=b"group:", key_max=b"group;"):
                    if uk.startswith(b"group:"):
                        meta_hits += 1
                        if meta_hits >= 3:
                            break
            except Exception:
                pass
            if meta_hits < 3:
                try:
                    for uk, _seq, _vt, _val in iter_ldb(ldb, key_min=b"localfilekey::", key_max=b"localfilekey:;"):
                        if uk.startswith(b"localfilekey::"):
                            meta_hits += 1
                            if meta_hits >= 3:
                                break
                except Exception:
                    pass
        if msg_hits == 0 and meta_hits == 0:
            for log in logs[:1]:
                for uk, _seq, _vt, _val in iter_wal(log, None):
                    if uk.startswith(b"message:"):
                        msg_hits += 1
                    elif uk.startswith((b"group:", b"user:", b"localfilekey::")):
                        meta_hits += 1
                    if msg_hits >= 5 or meta_hits >= 5:
                        break
        candidates.append((str(db_path), msg_hits, meta_hits, total_size))

    big_cands = [c for c in candidates if c[1] > 0]
    small_cands = [c for c in candidates if c[1] == 0 and c[2] > 0]
    if big_cands:
        big_cands.sort(key=lambda c: (-c[1], -c[3]))
        result["big"] = big_cands[0][0]
    if small_cands:
        small_cands.sort(key=lambda c: (-c[2], -c[3]))
        result["small"] = small_cands[0][0]
    return result


# ---------------------------------------------------------------------------
# Keystream cache & self-verifying auto-bootstrap
# ---------------------------------------------------------------------------

def load_keystream_cache(cache_path: Path = KEYSTREAM_CACHE_PATH) -> dict[str, dict]:
    if not cache_path.exists():
        return {}
    try:
        obj = json.loads(cache_path.read_text(encoding="utf-8"))
        return obj if isinstance(obj, dict) else {}
    except Exception:
        return {}


def save_keystream_cache(cache: dict[str, dict], cache_path: Path = KEYSTREAM_CACHE_PATH) -> None:
    cache_path.parent.mkdir(parents=True, exist_ok=True)
    tmp = cache_path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(cache, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    os.replace(tmp, cache_path)


def _list_db_files(db_dir: str | Path) -> list[tuple[str, str]]:
    files: list[tuple[str, str]] = []
    ldbs = sorted(glob.glob(os.path.join(str(db_dir), "*.ldb")), key=os.path.getmtime, reverse=True)
    logs = sorted(glob.glob(os.path.join(str(db_dir), "*.log")), key=os.path.getmtime, reverse=True)
    for p in ldbs:
        files.append(("ldb", p))
    for p in logs:
        files.append(("log", p))
    return files


def bootstrap_ks81_generic(big_dirs: list[str], skipped_files: list[dict[str, str]]) -> bytes:
    """Self-verifying ks81 bootstrap for ANY BonChat account (zero hardcoded UUIDs)."""
    peer_ids: Counter[str] = Counter()
    with_cts: Counter[bytes] = Counter()
    ts_cts: list[bytes] = []
    peer_entries: list[tuple[str, bytes]] = []  # (peer_id, ct97)

    # Step A: gather candidate peer IDs and message:peer:* entries (len==97 -> 36-char UUID)
    for db_dir in big_dirs:
        for kind, path in _list_db_files(db_dir):
            it = (
                iter_ldb(path, key_min=b"message:peer:", key_max=b"message:peer;", skipped_files=skipped_files)
                if kind == "ldb"
                else iter_wal(path, skipped_files)
            )
            for uk, _seq, vt, val in it:
                if vt != 1 or not uk.startswith(b"message:peer:"):
                    continue
                parts = uk.decode("utf-8", "ignore").split(":")
                if len(parts) < 4:
                    continue
                pid = parts[2]
                if len(pid) == 27:
                    peer_ids[pid] += 1
                    if len(val) == 97 and len(peer_entries) < 200:
                        peer_entries.append((pid, val))
            if len(peer_entries) >= 200:
                break
        if len(peer_entries) >= 200:
            break

    # Step B: gather frequent :with (len==79 -> 27-char peer ID) and :timestamp (len==51 -> 13-digit ms)
    # plus an initial sample of UUIDs
    uuid_by_pref27: dict[str, set[str]] = defaultdict(set)
    for db_dir in big_dirs:
        files_checked = 0
        for kind, path in _list_db_files(db_dir):
            files_checked += 1
            it = (
                iter_ldb(path, key_min=b"message:", key_max=b"message;", skipped_files=skipped_files)
                if kind == "ldb"
                else iter_wal(path, [])
            )
            for uk, _seq, vt, val in it:
                if vt != 1 or not uk.startswith(b"message:") or uk.startswith(b"message:peer:"):
                    continue
                if uk.endswith(b":with") and len(val) == 79:
                    uid = uk[8:-5].decode("utf-8", "ignore")
                    if UUID_RE.match(uid):
                        uuid_by_pref27[uid[:27]].add(uid)
                        with_cts[val] += 1
                elif uk.endswith(b":timestamp") and len(val) == 51:
                    uid = uk[8:-10].decode("utf-8", "ignore")
                    if UUID_RE.match(uid):
                        uuid_by_pref27[uid[:27]].add(uid)
                        if len(ts_cts) < 25:
                            ts_cts.append(val)
            if len(with_cts) >= 5 and len(ts_cts) >= 15 and files_checked >= 15:
                break

    if not with_cts or not ts_cts or not peer_entries:
        raise RuntimeError("Insufficient message:peer / :with / :timestamp entries to bootstrap keystream")

    cand_peers = list(dict.fromkeys([p for p, _ in peer_ids.most_common(12)] + KNOWN_PEER_IDS))
    cand_withs = [ct for ct, _ in with_cts.most_common(10)]

    ks63: bytes | None = None
    for ct_w in cand_withs:
        for pid in cand_peers:
            if len(pid) != 27:
                continue
            cand_ks = xor_bytes(ct_w[:-16], qv_str(pid))
            ok = 0
            for ct_t in ts_cts[:12]:
                r = decode_qv_str(ct_t, cand_ks)
                if r and TS_13_RE.match(r[0]):
                    ok += 1
            if ok >= min(10, len(ts_cts)):
                ks63 = cand_ks
                break
        if ks63 is not None:
            break

    if ks63 is None:
        raise RuntimeError("Failed to derive verified 63-byte keystream from :with / :timestamp")

    # Step C: extend ks63 -> ks81 using message:peer:* entries matching real UUIDs in DB
    # Build needed prefix set from peer_entries
    pref_to_peer_cts: dict[str, list[bytes]] = defaultdict(list)
    for _pid, ct97 in peer_entries:
        pt = xor_bytes(ct97[:-16], ks63)
        if len(pt) == 63 and struct.unpack(">I", pt[:4])[0] == 10 and struct.unpack(">I", pt[5:9])[0] == 72:
            pref27 = pt[9:63].decode("utf-16-be", "ignore")
            if len(pref27) == 27:
                pref_to_peer_cts[pref27].append(ct97)

    ks81_votes: Counter[bytes] = Counter()

    def _tally_uuid(uid: str) -> None:
        p27 = uid[:27]
        if p27 not in pref_to_peer_cts:
            return
        pt_full = qv_str(uid)
        for ct97 in pref_to_peer_cts[p27]:
            ks_cand = xor_bytes(ct97[:-16], pt_full)
            if ks_cand[:len(ks63)] == ks63 and len(ks_cand) == 81:
                ks81_votes[ks_cand] += 1

    # Check UUIDs already collected
    for _p27, uids in uuid_by_pref27.items():
        for uid in uids:
            _tally_uuid(uid)

    # If fewer than 5 verified matches, scan more message: SSTables until >= 5 match
    if not ks81_votes or ks81_votes.most_common(1)[0][1] < 5:
        for db_dir in big_dirs:
            for kind, path in _list_db_files(db_dir):
                it = (
                    iter_ldb(path, key_min=b"message:", key_max=b"message;", skipped_files=skipped_files)
                    if kind == "ldb"
                    else iter_wal(path, [])
                )
                for uk, _seq, vt, _val in it:
                    if vt != 1 or not uk.startswith(b"message:") or uk.startswith(b"message:peer:"):
                        continue
                    if not uk.endswith(b":timestamp"):
                        continue
                    uid = uk[8:-10].decode("utf-8", "ignore")
                    if uid[:27] in pref_to_peer_cts:
                        _tally_uuid(uid)
                        if ks81_votes and ks81_votes.most_common(1)[0][1] >= 5:
                            break
                if ks81_votes and ks81_votes.most_common(1)[0][1] >= 5:
                    break
            if ks81_votes and ks81_votes.most_common(1)[0][1] >= 5:
                break

    if not ks81_votes:
        raise RuntimeError("Failed to extend verified ks63 to ks81 from message:peer:* entries")

    best_ks81, votes = ks81_votes.most_common(1)[0]
    if votes < 2:
        raise RuntimeError(f"Insufficient independent ks81 confirmations (votes={votes})")
    return best_ks81


def iter_message_bodies(raw_text: str):
    matches = list(MSG_HEADER_RE.finditer(raw_text))
    if not matches:
        yield raw_text
        return
    for i, m in enumerate(matches):
        start = m.end()
        end = matches[i + 1].start() if i + 1 < len(matches) else len(raw_text)
        body = raw_text[start:end]
        body_lf = body.replace("\r\n", "\n")
        seen: set[str] = set()
        for v in (
            body_lf.strip("\n"),
            body_lf.rstrip("\n"),
            body_lf.strip(),
            body_lf.rstrip(),
            body.strip("\r\n"),
        ):
            if v and v not in seen:
                seen.add(v)
                yield v


def recover_long_keystream_from_git(
    ks81: bytes,
    long_index: dict[tuple[int, bytes], tuple[int, bytes]],
    needed_blen: int,
    intel_repo: Path = BASE_DIR,
) -> tuple[bytes, int]:
    """Extend ks81 using origin/main verbatim blocks; requires >=3 exact matches."""
    ls = subprocess.run(
        ["git", "-C", str(intel_repo), "ls-tree", "-r", "-l", "origin/main", "knowledge_base/messages"],
        capture_output=True, text=True, check=True,
        **_hidden_subprocess_kwargs(),
    )
    blobs: list[tuple[int, str, str]] = []
    for line in ls.stdout.splitlines():
        parts = line.split(None, 4)
        if len(parts) == 5 and parts[4].endswith(".json") and "/blocks/" in parts[4]:
            sz = int(parts[3])
            if sz >= 1000:
                blobs.append((sz, parts[2], parts[4]))
    blobs.sort(reverse=True)
    batch_blobs = blobs[:800]

    shas_input = ("\n".join(b[1] for b in batch_blobs) + "\n").encode("ascii")
    proc = subprocess.run(
        ["git", "-C", str(intel_repo), "cat-file", "--batch"],
        input=shas_input, capture_output=True, check=True,
        **_hidden_subprocess_kwargs(with_input=True),
    )
    out = proc.stdout
    pos = 0
    matched_pairs: list[tuple[int, str, bytes, str]] = []
    matched_keys: set[tuple[int, bytes]] = set()
    needed_ks_len = max(needed_blen + 9, 8000)
    best_ks = ks81

    for _sz, _sha, path in batch_blobs:
        nl = out.find(b"\n", pos)
        if nl == -1:
            break
        hdr = out[pos:nl].decode("ascii", "replace")
        pos = nl + 1
        hparts = hdr.split()
        if len(hparts) < 3 or hparts[1] != "blob":
            continue
        bsz = int(hparts[2])
        raw = out[pos:pos + bsz]
        pos += bsz + 1
        try:
            obj = json.loads(raw.decode("utf-8"))
        except Exception:
            continue
        rt = obj.get("raw_text", "")
        if not rt or len(rt) < 180:
            continue
        for cand in iter_message_bodies(rt):
            if len(cand) < 100:
                continue
            b16 = cand.encode("utf-16-be")
            blen = len(b16)
            if blen < 400:
                continue
            kidx = (blen, b16[:64])
            if kidx not in long_index or kidx in matched_keys:
                continue
            _seq, ct = long_index[kidx]
            pt = struct.pack(">IBI", 10, 0, blen) + b16
            if len(ct) - 16 != len(pt):
                continue
            ks_cand = xor_bytes(ct[:-16], pt)
            if ks_cand[:len(ks81)] != ks81:
                continue
            matched_keys.add(kidx)
            matched_pairs.append((blen, cand, ct, path))
            if len(ks_cand) > len(best_ks):
                best_ks = ks_cand
        if len(best_ks) >= needed_ks_len and len(matched_pairs) >= 6:
            break

    # Cross-verify against every matched long message
    verified = 0
    for blen, cand, ct, path in matched_pairs:
        r = decode_qv_str(ct, best_ks)
        if r is None:
            raise RuntimeError(f"Cross-verification decode failed for {path}")
        dec_text, dec_blen, trunc = r
        if not trunc:
            if dec_text != cand or dec_blen != blen:
                raise RuntimeError(f"Cross-verification mismatch on {path}")
            verified += 1

    if verified < 3:
        raise RuntimeError(
            f"Expected >=3 exact cross-verified long messages, got {verified} (matched={len(matched_pairs)}, ks_len={len(best_ks)})"
        )
    return best_ks, verified


def resolve_account_keystream(
    account: str,
    ks81: bytes,
    needed_blen: int,
    collect_long_index_fn,
    *,
    cache_path: Path = KEYSTREAM_CACHE_PATH,
    intel_repo: Path = BASE_DIR,
) -> tuple[bytes, dict]:
    ks16_hex = ks81[:16].hex()
    cache = load_keystream_cache(cache_path)
    entry = cache.get(ks16_hex)
    needed_ks_len = max(needed_blen + 9, 8000)

    if entry and isinstance(entry.get("ks_b64"), str):
        cached_ks = base64.b64decode(entry["ks_b64"])
        if cached_ks[:len(ks81)] == ks81 and len(cached_ks) >= needed_ks_len:
            return cached_ks, {
                "source": "cache",
                "ks16_id": ks16_hex[:8],
                "ks_len_bytes": len(cached_ks),
                "verified_matches": entry.get("verified_matches", 0),
            }

    long_index = collect_long_index_fn()
    full_ks, verified = recover_long_keystream_from_git(ks81, long_index, needed_blen, intel_repo=intel_repo)
    cache[ks16_hex] = {
        "account": account,
        "ks_b64": base64.b64encode(full_ks).decode("ascii"),
        "ks_len": len(full_ks),
        "verified_matches": verified,
        "updated_at": dt.datetime.now().astimezone().isoformat(),
    }
    save_keystream_cache(cache, cache_path)
    return full_ks, {
        "source": "git_recovered",
        "ks16_id": ks16_hex[:8],
        "ks_len_bytes": len(full_ks),
        "verified_matches": verified,
    }


# ---------------------------------------------------------------------------
# Universal media & PDF decryptor (AES-256-CTR over 64KB GCM chunks)
# ---------------------------------------------------------------------------

def decrypt_bonchat_blob(blob: bytes, file_key_bytes: bytes) -> bytes:
    """Decrypt BonChat media/document blobs encrypted in 64KB AES-256-GCM chunks."""
    if len(file_key_bytes) not in (32, 44):
        raise ValueError(f"Unsupported FileKey length: {len(file_key_bytes)}")
    key = file_key_bytes[:32]
    nonce = file_key_bytes[20:32] if len(file_key_bytes) == 32 else file_key_bytes[32:44]
    iv = nonce + b"\x00\x00\x00\x02"
    chunk_ct_sz = 65536 + 16
    out = bytearray()
    for idx in range(0, len(blob), chunk_ct_sz):
        ch = blob[idx:idx + chunk_ct_sz]
        if len(ch) <= 16:
            break
        dec = Cipher(algorithms.AES(key), modes.CTR(iv)).decryptor()
        out.extend(dec.update(ch[:-16]))
    return bytes(out)


def detect_media_ext(pt: bytes) -> str | None:
    if pt.startswith(b"\xff\xd8\xff"):
        return ".jpg"
    if pt.startswith(b"\x89PNG\r\n\x1a\n"):
        return ".png"
    if len(pt) >= 12 and pt[:4] == b"RIFF" and pt[8:12] == b"WEBP":
        return ".webp"
    if pt.startswith((b"GIF87a", b"GIF89a")):
        return ".gif"
    if pt.startswith(b"%PDF-"):
        return ".pdf"
    return None


def _verify_image_bytes(pt: bytes) -> tuple[bool, list[int] | None]:
    try:
        from PIL import Image
        with Image.open(io.BytesIO(pt)) as im:
            im.load()
            return True, [im.width, im.height]
    except Exception:
        return False, None


def _download_url(url: str, max_bytes: int, timeout: float = 15.0) -> bytes:
    last_err: Exception | None = None
    for attempt in range(2):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                data = resp.read(max_bytes + 1)
                if len(data) > max_bytes:
                    raise ValueError(f"Download exceeded cap {max_bytes} bytes")
                return data
        except Exception as exc:
            last_err = exc
            if attempt == 0:
                time.sleep(0.5)
    raise last_err if last_err else RuntimeError("Download failed")


def _extract_localfile_hashes(small_dirs: list[str], ks: bytes, skipped_files: list[dict[str, str]]) -> dict[str, list[str]]:
    """Map message UUID -> list of 32-hex cache filenames in D877F783D5D3EF8C."""
    mapping: dict[str, list[str]] = defaultdict(list)
    if not small_dirs or not ks:
        return mapping
    for sd in small_dirs:
        for kind, path in _list_db_files(sd):
            it = (
                iter_ldb(path, key_min=b"localfilekey::", key_max=b"localfilekey:;", skipped_files=skipped_files)
                if kind == "ldb"
                else iter_wal(path, skipped_files)
            )
            for uk, _seq, vt, val in it:
                if vt != 1 or not uk.startswith(b"localfilekey::"):
                    continue
                parts = uk.decode("utf-8", "ignore").split(":")
                if len(parts) < 3:
                    continue
                msg_uid = parts[2]
                if len(val) <= 25:
                    continue
                pt = xor_bytes(val[:-16], ks)
                # qtype=12 stores a UTF-16BE path inside bytes after header
                txt16 = pt.decode("utf-16-be", "ignore")
                m = LOCALFILE_RE.search(txt16)
                if not m:
                    m = LOCALFILE_RE.search(pt.decode("latin1", "ignore"))
                if m:
                    fn = m.group(1).lower()
                    if fn not in mapping[msg_uid]:
                        mapping[msg_uid].append(fn)
    return mapping


def sanitize_attachment_obj(obj: dict) -> dict:
    """Return safe attachment metadata with all key fields stripped."""
    keep: dict = {}
    for k in (
        "attType", "mimeType", "aDesc", "fileName", "name", "title",
        "size", "originSize", "thumbSize", "oLength", "width", "height",
        "audioLength", "fileUrl", "originFileUrl", "thumbFileUrl", "srcUri",
    ):
        v = obj.get(k)
        if v not in (None, "", 0, "0"):
            keep[k] = v
    if obj.get("FileKey_base64"):
        keep["has_file_key"] = True
    return keep


def _media_url_index_key(kind: str, url: str, fk: bytes) -> str:
    fk_sha = hashlib.sha256(fk).hexdigest()[:16]
    return hashlib.sha256(f"{kind}|{url}|{fk_sha}".encode("utf-8")).hexdigest()


def _load_media_url_index(media_dir: Path) -> dict[str, dict]:
    idx_path = media_dir / "_url_index.json"
    if not idx_path.is_file():
        return {}
    try:
        data = json.loads(idx_path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _save_media_url_index(media_dir: Path, idx: dict[str, dict]) -> None:
    idx_path = media_dir / "_url_index.json"
    tmp = media_dir / f"_url_index.{os.getpid()}.{threading.get_ident()}.tmp"
    try:
        tmp.write_text(json.dumps(idx, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        os.replace(tmp, idx_path)
    finally:
        tmp.unlink(missing_ok=True)


def _process_one_media_task(task: dict) -> dict:
    """Download/load from cache, decrypt, verify, and save one media item."""
    msg_uuids: list[str] = list(task.get("uuids") or ([task["uuid"]] if "uuid" in task else []))
    msg_uid = msg_uuids[0] if msg_uuids else ""
    kind = task["kind"]
    fk = task["fk"]
    urls = task["urls"]
    cache_paths = task["cache_paths"]
    media_dir: Path = task["media_dir"]
    orig_name = task.get("original_name") or ""
    url_index: dict[str, dict] = task.get("url_index") or {}
    max_bytes = MAX_PDF_BYTES if kind == "pdf" else MAX_IMG_BYTES

    def _try_save(pt: bytes, source: str) -> dict | None:
        ext = detect_media_ext(pt)
        size_px = None
        if kind in ("image", "video_thumb"):
            ok, size_px = _verify_image_bytes(pt)
            if not ok:
                return None
            ext = ext or ".jpg"
        elif kind == "pdf":
            if ext != ".pdf":
                # Keep original extension from srcUri if non-PDF document
                if orig_name:
                    cand_ext = Path(orig_name).suffix.lower()
                    if re.fullmatch(r"\.[a-z0-9]{1,6}", cand_ext):
                        ext = cand_ext
                ext = ext or ".bin"
        else:
            return None

        sha = hashlib.sha256(pt).hexdigest()
        dest = media_dir / f"{sha}{ext}"
        if not dest.exists():
            tmp = media_dir / f"{sha}.{os.getpid()}.{threading.get_ident()}.tmp"
            try:
                tmp.write_bytes(pt)
                os.replace(tmp, dest)
            finally:
                tmp.unlink(missing_ok=True)
        return {
            "path": str(dest),
            "sha256": sha,
            "ext": ext,
            "bytes": len(pt),
            "size_px": size_px,
            "source": source,
            "kind": kind,
            "original_name": Path(orig_name).name if orig_name else None,
        }

    # 0. Fast disk index hit (skip already-downloaded URLs in ms)
    for url in urls:
        ikey = _media_url_index_key(kind, url, fk)
        cached_meta = url_index.get(ikey)
        if isinstance(cached_meta, dict) and cached_meta.get("path") and os.path.isfile(str(cached_meta["path"])):
            reused = dict(cached_meta, source="disk_index")
            if orig_name and not reused.get("original_name"):
                reused["original_name"] = Path(orig_name).name
            return {"uuid": msg_uid, "uuids": msg_uuids, "ok": True, "media": reused, "index_keys": []}

    # 1. Try local D877 cache first (only for images — never confuse thumb with full PDF)
    if kind in ("image", "video_thumb"):
        for cp in cache_paths:
            if not os.path.isfile(cp):
                continue
            try:
                blob = Path(cp).read_bytes()
                pt = decrypt_bonchat_blob(blob, fk)
                saved = _try_save(pt, "local_cache")
                if saved:
                    ikeys = [_media_url_index_key(kind, u, fk) for u in urls]
                    return {"uuid": msg_uid, "uuids": msg_uuids, "ok": True, "media": saved, "index_keys": ikeys}
            except Exception:
                continue

    # 2. Try HTTPS URLs in priority order
    last_err = None
    for url in urls:
        try:
            blob = _download_url(url, max_bytes=max_bytes)
            pt = decrypt_bonchat_blob(blob, fk)
            saved = _try_save(pt, "https")
            if saved:
                ikeys = [_media_url_index_key(kind, u, fk) for u in urls]
                return {"uuid": msg_uid, "uuids": msg_uuids, "ok": True, "media": saved, "index_keys": ikeys}
            last_err = f"verification_failed:{url}"
        except Exception as exc:
            last_err = f"{type(exc).__name__}:{exc}"

    return {"uuid": msg_uid, "uuids": msg_uuids, "ok": False, "kind": kind, "error": last_err or "no_valid_source"}


def fetch_and_save_media(
    records: list[dict],
    raw_content_by_uuid: dict[str, str],
    localfile_map: dict[str, list[str]],
    d8_dirs: list[str],
    media_dir: Path,
    *,
    download_images: bool = True,
    download_pdfs: bool = True,
    download_video_thumbs: bool = True,
    max_workers: int = 6,
) -> dict:
    media_dir.mkdir(parents=True, exist_ok=True)
    url_index = _load_media_url_index(media_dir)
    rec_by_uid = {r["uuid"]: r for r in records}
    dedup_tasks: dict[tuple, dict] = {}

    for r in records:
        uid = r["uuid"]
        raw_c = (raw_content_by_uuid.get(uid) or "").strip()
        if not raw_c.startswith("{"):
            continue
        try:
            obj = json.loads(raw_c)
        except Exception:
            continue
        if not isinstance(obj, dict):
            continue
        fk_b64 = obj.get("FileKey_base64")
        if not fk_b64:
            continue
        try:
            fk = base64.b64decode(fk_b64)
        except Exception:
            continue
        if len(fk) not in (32, 44):
            continue

        at = obj.get("attType")
        if at in (1, 8) and download_images:
            kind = "image"
            urls = [u for u in (obj.get("originFileUrl"), obj.get("fileUrl"), obj.get("thumbFileUrl")) if u]
        elif at == 6 and download_pdfs:
            kind = "pdf"
            urls = [u for u in (obj.get("originFileUrl"), obj.get("fileUrl")) if u]
        elif at in (0, 3, 10) and download_video_thumbs:
            kind = "video_thumb"
            urls = [u for u in (obj.get("thumbFileUrl"),) if u]
        else:
            continue

        # Deduplicate URLs preserving order
        urls = list(dict.fromkeys(urls))
        cache_paths: list[str] = []
        for fn in localfile_map.get(uid, []):
            for d8 in d8_dirs:
                p = os.path.join(d8, fn)
                if os.path.isfile(p):
                    cache_paths.append(p)
        if not urls and not cache_paths:
            continue

        dkey = (kind, tuple(urls), fk) if urls else (kind, tuple(cache_paths), fk)
        existing = dedup_tasks.get(dkey)
        if existing is not None:
            if uid not in existing["uuids"]:
                existing["uuids"].append(uid)
            for cp in cache_paths:
                if cp not in existing["cache_paths"]:
                    existing["cache_paths"].append(cp)
            if not existing["original_name"] and (obj.get("srcUri") or obj.get("fileName")):
                existing["original_name"] = obj.get("srcUri") or obj.get("fileName") or ""
        else:
            dedup_tasks[dkey] = {
                "uuid": uid,
                "uuids": [uid],
                "kind": kind,
                "fk": fk,
                "urls": urls,
                "cache_paths": cache_paths,
                "media_dir": media_dir,
                "original_name": obj.get("srcUri") or obj.get("fileName") or "",
                "url_index": url_index,
            }

    tasks = list(dedup_tasks.values())
    stats = {
        "attempted": sum(len(t["uuids"]) for t in tasks),
        "unique_tasks": len(tasks),
        "saved_total": 0,
        "images_ok": 0,
        "pdfs_ok": 0,
        "video_thumbs_ok": 0,
        "from_disk_index": 0,
        "from_local_cache": 0,
        "from_https": 0,
        "failed": 0,
        "failures_sample": [],
    }
    if not tasks:
        return stats

    index_dirty = False
    with ThreadPoolExecutor(max_workers=max_workers) as pool:
        futs = [pool.submit(_process_one_media_task, t) for t in tasks]
        for fut in as_completed(futs):
            res = fut.result()
            uuids = list(res.get("uuids") or [res["uuid"]])
            if res["ok"]:
                m = res["media"]
                if res.get("index_keys"):
                    safe_meta = {k: m.get(k) for k in ("path", "sha256", "ext", "bytes", "size_px", "kind", "original_name")}
                    for ik in res["index_keys"]:
                        if url_index.get(ik) != safe_meta:
                            url_index[ik] = safe_meta
                            index_dirty = True
                for uid in uuids:
                    if uid in rec_by_uid:
                        rec_by_uid[uid]["media_saved"] = m
                    stats["saved_total"] += 1
                    if m["kind"] == "image":
                        stats["images_ok"] += 1
                    elif m["kind"] == "pdf":
                        stats["pdfs_ok"] += 1
                    elif m["kind"] == "video_thumb":
                        stats["video_thumbs_ok"] += 1
                    if m["source"] == "disk_index":
                        stats["from_disk_index"] += 1
                    elif m["source"] == "local_cache":
                        stats["from_local_cache"] += 1
                    else:
                        stats["from_https"] += 1
            else:
                stats["failed"] += len(uuids)
                if len(stats["failures_sample"]) < 10:
                    stats["failures_sample"].append(
                        {"uuid": res["uuid"], "kind": res["kind"], "error": res["error"]}
                    )
    if index_dirty:
        try:
            _save_media_url_index(media_dir, url_index)
        except Exception:
            pass
    return stats


# ---------------------------------------------------------------------------
# Big/Small DB scanning & day extraction
# ---------------------------------------------------------------------------

def _scan_big_db_for_day(
    db_dir: str,
    label: str,
    ks81: bytes,
    t_start_ms: int,
    t_end_ms: int,
    skipped_files: list[dict[str, str]],
    *,
    _retry: bool = True,
):
    t0 = time.time()
    before_idx = len(skipped_files)
    files = _list_db_files(db_dir)
    ts_state: dict[bytes, tuple[int, int, int | None]] = {}
    for kind, path in files:
        it = (
            iter_ldb(path, key_min=b"message:", key_max=b"message;", skipped_files=skipped_files)
            if kind == "ldb"
            else iter_wal(path, skipped_files)
        )
        for uk, seq, vt, val in it:
            if not uk.startswith(b"message:") or uk.startswith(b"message:peer:"):
                continue
            if not uk.endswith(b":timestamp"):
                continue
            uid_b = uk[8:-10]
            prev = ts_state.get(uid_b)
            if prev is None or seq >= prev[0]:
                if vt == 1:
                    r = decode_qv_str(val, ks81)
                    ts_val = int(r[0]) if (r and r[0].isdigit()) else None
                else:
                    ts_val = None
                ts_state[uid_b] = (seq, vt, ts_val)

    target_uuids = {
        uid for uid, (_seq, vt, ts_val) in ts_state.items()
        if vt == 1 and ts_val is not None and t_start_ms <= ts_val < t_end_ms
    }

    fields: dict[bytes, dict[bytes, tuple[int, int, bytes]]] = defaultdict(dict)
    if target_uuids:
        for kind, path in files:
            it = (
                iter_ldb(path, key_min=b"message:", key_max=b"message;", skipped_files=skipped_files)
                if kind == "ldb"
                else iter_wal(path, [])
            )
            for uk, seq, vt, val in it:
                if not uk.startswith(b"message:") or uk.startswith(b"message:peer:"):
                    continue
                colon = uk.find(b":", 8)
                if colon == -1:
                    continue
                uid_b = uk[8:colon]
                if uid_b not in target_uuids:
                    continue
                field = uk[colon + 1:]
                if field not in WANTED_MSG_FIELDS:
                    continue
                d = fields[uid_b]
                prev = d.get(field)
                if prev is None or seq >= prev[0]:
                    d[field] = (seq, vt, val)

    # If LevelDB compacted an .ldb out from under us mid-scan, retry once cleanly.
    new_skips = skipped_files[before_idx:]
    compacted = any(
        str(e.get("path") or "").lower().endswith(".ldb")
        and "FileNotFoundError" in str(e.get("reason") or "")
        for e in new_skips
    )
    if compacted and _retry:
        kept = [
            e for e in new_skips
            if not (
                str(e.get("path") or "").lower().endswith(".ldb")
                and "FileNotFoundError" in str(e.get("reason") or "")
            )
        ]
        del skipped_files[before_idx:]
        skipped_files.extend(kept)
        print(f"  [{label}] LevelDB compaction detected mid-scan; retrying once cleanly...")
        return _scan_big_db_for_day(
            db_dir, label, ks81, t_start_ms, t_end_ms, skipped_files, _retry=False
        )

    clean: dict[str, dict[bytes, bytes]] = {}
    max_content_blen = 0
    for uid_b, fdict in fields.items():
        live = {f: val for f, (_seq, vt, val) in fdict.items() if vt == 1}
        if b"timestamp" not in live:
            continue
        clean[uid_b.decode("utf-8", "replace")] = live
        if b"content" in live:
            hdr = decode_qv_header(live[b"content"], ks81)
            if hdr and hdr[0] == 10 and isinstance(hdr[1], int) and hdr[1] > max_content_blen:
                max_content_blen = hdr[1]

    elapsed = round(time.time() - t0, 2)
    print(f"  [{label}] scanned {len(files)} files in {elapsed:.2f}s -> {len(clean)} msgs (max_content_blen={max_content_blen})")
    return clean, max_content_blen, {"files": len(files), "elapsed_s": elapsed, "msgs": len(clean)}


def _collect_long_index(
    big_dirs: list[str], ks81: bytes, skipped_files: list[dict[str, str]] | None = None
) -> dict[tuple[int, bytes], tuple[int, bytes]]:
    long_index: dict[tuple[int, bytes], tuple[int, bytes]] = {}
    for db_dir in big_dirs:
        for kind, path in _list_db_files(db_dir):
            it = (
                iter_ldb(path, key_min=b"message:", key_max=b"message;", skipped_files=skipped_files)
                if kind == "ldb"
                else iter_wal(path, [])
            )
            for uk, seq, vt, val in it:
                if vt != 1 or not uk.endswith(b":content") or len(val) < 200:
                    continue
                if not uk.startswith(b"message:") or uk.startswith(b"message:peer:"):
                    continue
                hdr = decode_qv_header(val, ks81)
                if hdr and hdr[0] == 10 and isinstance(hdr[1], int) and hdr[1] >= 400:
                    pref = hdr[2][:64]
                    if len(pref) == 64:
                        kidx = (hdr[1], pref)
                        prev = long_index.get(kidx)
                        if prev is None or seq >= prev[0]:
                            long_index[kidx] = (seq, val)
    return long_index


def _load_small_db_names(
    small_dirs: list[str], full_ks: bytes, skipped_files: list[dict[str, str]]
) -> tuple[dict[str, str], dict[str, str], dict[str, str]]:
    raw_state: dict[bytes, tuple[int, int, bytes]] = {}
    for sd in small_dirs:
        for kind, path in _list_db_files(sd):
            if kind == "ldb":
                for rng in ((b"group:", b"group;"), (b"user:", b"user;")):
                    for uk, seq, vt, val in iter_ldb(path, key_min=rng[0], key_max=rng[1], skipped_files=skipped_files):
                        if (uk.startswith(b"group:") and uk.endswith(b":nickname")) or (
                            uk.startswith(b"user:") and (uk.endswith(b":nickname") or uk.endswith(b":remark"))
                        ):
                            prev = raw_state.get(uk)
                            if prev is None or seq >= prev[0]:
                                raw_state[uk] = (seq, vt, val)
            else:
                for uk, seq, vt, val in iter_wal(path, skipped_files):
                    if (uk.startswith(b"group:") and uk.endswith(b":nickname")) or (
                        uk.startswith(b"user:") and (uk.endswith(b":nickname") or uk.endswith(b":remark"))
                    ):
                        prev = raw_state.get(uk)
                        if prev is None or seq >= prev[0]:
                            raw_state[uk] = (seq, vt, val)

    groups: dict[str, str] = {}
    users: dict[str, str] = {}
    remarks: dict[str, str] = {}
    for uk, (_seq, vt, val) in raw_state.items():
        if vt != 1:
            continue
        r = decode_qv_str(val, full_ks)
        if not r:
            continue
        txt = r[0]
        if uk.startswith(b"group:"):
            groups[uk[6:-9].decode("utf-8", "replace")] = txt
        elif uk.endswith(b":nickname"):
            users[uk[5:-9].decode("utf-8", "replace")] = txt
        elif uk.endswith(b":remark"):
            remarks[uk[5:-7].decode("utf-8", "replace")] = txt
    return groups, users, remarks


def normalize_group_label(raw_name: str) -> str:
    cleaned = re.sub(r"^[^\w]+", "", raw_name).strip()
    for cg in CANONICAL_GROUPS:
        if raw_name == cg or cleaned == cg:
            return cg
    return raw_name


def extract_day(
    target_date_str: str,
    profile_names: list[str],
    *,
    include_backup: bool = False,
    download_images: bool = False,
    download_pdfs: bool = False,
    download_video_thumbs: bool = False,
    out_root: Path = DEFAULT_OUT_ROOT,
    cache_path: Path = KEYSTREAM_CACHE_PATH,
    tdata_overrides: dict[str, str] | None = None,
) -> dict:
    t_all = time.time()
    local_tz = dt.datetime.now().astimezone().tzinfo
    target_date = dt.date.fromisoformat(target_date_str)
    day_start = dt.datetime(target_date.year, target_date.month, target_date.day, 0, 0, 0, tzinfo=local_tz)
    day_end = day_start + dt.timedelta(days=1)
    t_start_ms = int(day_start.timestamp() * 1000)
    t_end_ms = int(day_end.timestamp() * 1000)

    skipped_files: list[dict[str, str]] = []
    merged_records: dict[str, dict] = {}
    raw_content_by_uuid: dict[str, str] = {}
    all_groups: dict[str, str] = {}
    all_users: dict[str, str] = {}
    all_remarks: dict[str, str] = {}
    localfile_map: dict[str, list[str]] = defaultdict(list)
    d8_dirs: list[str] = []
    profile_reports: list[dict] = []

    overrides = tdata_overrides or {}

    for pname in profile_names:
        cfg = PROFILES.get(pname)
        if not cfg:
            raise ValueError(f"Unknown profile: {pname}. Available: {sorted(PROFILES)}")
        print(f"\n=== Profile {pname} ({target_date_str}) ===")
        sources: list[tuple[str, str]] = []
        if include_backup and cfg.get("backup") and os.path.isdir(str(cfg["backup"])):
            sources.append((f"{pname}_backup", str(cfg["backup"])))
        override_dir = overrides.get(pname)
        if override_dir and os.path.isdir(str(override_dir)):
            sources.append((f"{pname}_snapshot", str(override_dir)))
            real_live = cfg.get("live")
            if real_live:
                real_d8 = os.path.join(str(real_live), "D877F783D5D3EF8C")
                if os.path.isdir(real_d8) and real_d8 not in d8_dirs:
                    d8_dirs.append(real_d8)
        elif cfg.get("live") and os.path.isdir(str(cfg["live"])):
            sources.append((f"{pname}_live", str(cfg["live"])))
        if not sources:
            print(f"  [{pname}] No tdata directories found, skipping.")
            continue

        big_dirs: list[str] = []
        small_dirs: list[str] = []
        source_dbs: list[tuple[str, dict[str, str | None]]] = []
        for s_label, tdir in sources:
            dbs = discover_profile_dbs(tdir)
            source_dbs.append((s_label, dbs))
            if dbs["big"]:
                big_dirs.append(dbs["big"])
            if dbs["small"]:
                small_dirs.append(dbs["small"])
            if dbs["d8"]:
                d8_dirs.append(dbs["d8"])
        if not big_dirs:
            print(f"  [{pname}] No message LevelDB found, skipping.")
            continue

        # Bootstrap ks81 (try backup first if present so WAL is unlocked, else live)
        ks81 = bootstrap_ks81_generic(big_dirs, skipped_files)
        # Scan each source DB (backup first, then live so live wins on overlap)
        acc_msgs: dict[str, dict[bytes, bytes]] = {}
        max_blen = 0
        src_stats = []
        for s_label, dbs in source_dbs:
            if not dbs["big"]:
                continue
            msgs, m_blen, s_stat = _scan_big_db_for_day(
                dbs["big"], s_label, ks81, t_start_ms, t_end_ms, skipped_files
            )
            src_stats.append({"source": s_label, **s_stat})
            if m_blen > max_blen:
                max_blen = m_blen
            for uid, fdict in msgs.items():
                if uid not in acc_msgs:
                    acc_msgs[uid] = fdict
                else:
                    combined = dict(acc_msgs[uid])
                    combined.update(fdict)
                    acc_msgs[uid] = combined

        full_ks, ks_info = resolve_account_keystream(
            pname,
            ks81,
            max_blen,
            lambda _bd=big_dirs, _k=ks81, _sk=skipped_files: _collect_long_index(_bd, _k, _sk),
            cache_path=cache_path,
        )
        print(f"  [{pname}] keystream ready: source={ks_info['source']} id={ks_info['ks16_id']} len={ks_info['ks_len_bytes']}B verified={ks_info['verified_matches']}")

        # Decrypt names & localfilekey mapping for this account
        g_map, u_map, r_map = _load_small_db_names(small_dirs, full_ks, skipped_files)
        all_groups.update(g_map)
        all_users.update(u_map)
        all_remarks.update(r_map)
        if download_images or download_video_thumbs:
            lfm = _extract_localfile_hashes(small_dirs, full_ks, skipped_files)
            for uid, fns in lfm.items():
                for fn in fns:
                    if fn not in localfile_map[uid]:
                        localfile_map[uid].append(fn)

        # Decode records for this profile
        p_trunc = 0
        for uid, fdict in acc_msgs.items():
            ts_r = decode_qv_str(fdict[b"timestamp"], full_ks)
            if not ts_r or not ts_r[0].isdigit():
                continue
            ts_ms = int(ts_r[0])
            if not (t_start_ms <= ts_ms < t_end_ms):
                continue
            dt_local = dt.datetime.fromtimestamp(ts_ms / 1000.0, tz=local_tz)
            peer_r = decode_qv_str(fdict[b"with"], full_ks) if b"with" in fdict else None
            peer_id = peer_r[0] if peer_r else "unknown"
            src_r = decode_qv_str(fdict[b"src"], full_ks) if b"src" in fdict else None
            src_id = src_r[0] if src_r else "unknown"
            mtype = decode_qv_int(fdict[b"type"], full_ks) if b"type" in fdict else None
            ctype = decode_qv_int(fdict[b"chatType"], full_ks) if b"chatType" in fdict else None
            seqno = decode_qv_int(fdict[b"seqNo"], full_ks) if b"seqNo" in fdict else None

            raw_content = ""
            c_blen = 0
            c_trunc = False
            if b"content" in fdict:
                cr = decode_qv_str(fdict[b"content"], full_ks)
                if cr:
                    raw_content, c_blen, c_trunc = cr
                    if c_trunc:
                        p_trunc += 1

            # Keep raw content in memory only for media download; sanitize export copy
            att_meta = None
            export_content = raw_content
            stripped = raw_content.strip()
            if stripped.startswith("{") and ("FileKey_base64" in stripped or "attType" in stripped):
                try:
                    c_obj = json.loads(stripped)
                    if isinstance(c_obj, dict) and ("FileKey_base64" in c_obj or "attType" in c_obj):
                        att_meta = sanitize_attachment_obj(c_obj)
                        export_content = ""
                except Exception:
                    pass

            if peer_id in g_map:
                gname = g_map[peer_id]
            elif peer_id in all_groups:
                gname = all_groups[peer_id]
            elif peer_id in r_map:
                gname = r_map[peer_id]
            elif peer_id in u_map:
                gname = f"DM: {u_map[peer_id]}"
            else:
                gname = peer_id
            author = r_map.get(src_id) or u_map.get(src_id) or all_remarks.get(src_id) or all_users.get(src_id) or src_id

            rec = {
                "uuid": uid,
                "timestamp_ms": ts_ms,
                "datetime_local": dt_local.strftime("%Y-%m-%d %H:%M:%S"),
                "time_local": dt_local.strftime("%H:%M:%S"),
                "peer_id": peer_id,
                "group_name": gname,
                "src_id": src_id,
                "author": author,
                "type": mtype,
                "chat_type": ctype,
                "seq_no": seqno,
                "content": export_content,
                "content_blen": c_blen,
                "content_truncated": c_trunc,
                "attachment": att_meta,
                "source_profiles": [pname],
            }
            if uid not in merged_records:
                merged_records[uid] = rec
                if raw_content:
                    raw_content_by_uuid[uid] = raw_content
            else:
                existing = merged_records[uid]
                if pname not in existing["source_profiles"]:
                    existing["source_profiles"].append(pname)
                # Prefer non-empty content / resolved group name
                if not existing["content"] and rec["content"]:
                    existing["content"] = rec["content"]
                    existing["content_blen"] = rec["content_blen"]
                    existing["content_truncated"] = rec["content_truncated"]
                if not existing["attachment"] and rec["attachment"]:
                    existing["attachment"] = rec["attachment"]
                if uid not in raw_content_by_uuid and raw_content:
                    raw_content_by_uuid[uid] = raw_content
                if existing["group_name"] == existing["peer_id"] and rec["group_name"] != rec["peer_id"]:
                    existing["group_name"] = rec["group_name"]
                if existing["author"] == existing["src_id"] and rec["author"] != rec["src_id"]:
                    existing["author"] = rec["author"]

        profile_reports.append({
            "profile": pname,
            "sources": src_stats,
            "keystream": ks_info,
            "messages_found": len(acc_msgs),
            "truncated_content": p_trunc,
            "groups_known": len(g_map),
            "users_known": len(u_map),
        })

    all_records = list(merged_records.values())
    cached_group_names = _load_group_names_cache()
    if all_groups:
        merged_gcache = dict(cached_group_names)
        for gid, gnm in all_groups.items():
            if gnm and not str(gnm).startswith("u"):
                merged_gcache[str(gid)] = str(gnm)
        if merged_gcache != cached_group_names:
            _save_group_names_cache(merged_gcache)
            cached_group_names = merged_gcache
    reconcile_record_names(all_records, all_groups, all_users, all_remarks, cached_group_names)
    out_dir = out_root / target_date_str
    out_dir.mkdir(parents=True, exist_ok=True)
    media_dir = out_dir / "media"

    media_stats = None
    if download_images or download_pdfs or download_video_thumbs:
        print(f"\n[media] Processing attachments (images={download_images}, pdfs={download_pdfs}, video_thumbs={download_video_thumbs})...")
        media_stats = fetch_and_save_media(
            all_records,
            raw_content_by_uuid,
            localfile_map,
            d8_dirs,
            media_dir,
            download_images=download_images,
            download_pdfs=download_pdfs,
            download_video_thumbs=download_video_thumbs,
        )
        print(f"[media] {media_stats}")

    # Group & sort chronologically
    by_group: dict[str, list[dict]] = defaultdict(list)
    for r in all_records:
        by_group[r["group_name"]].append(r)
    for gname in by_group:
        by_group[gname].sort(key=lambda r: (r["timestamp_ms"], r["uuid"]))

    canon_order: list[tuple[int, str]] = []
    other_order: list[tuple[int, str]] = []
    for gname in by_group:
        cn = normalize_group_label(gname)
        if cn in CANONICAL_GROUPS:
            canon_order.append((CANONICAL_GROUPS.index(cn), gname))
        else:
            other_order.append((-len(by_group[gname]), gname))
    canon_order.sort()
    other_order.sort()
    ordered_groups = [g for _, g in canon_order] + [g for _, g in other_order]

    summary_rows = []
    for gname in ordered_groups:
        msgs = by_group[gname]
        summary_rows.append({
            "group_name": gname,
            "canonical_name": normalize_group_label(gname),
            "peer_id": msgs[0]["peer_id"],
            "count": len(msgs),
            "earliest": msgs[0]["time_local"],
            "latest": msgs[-1]["time_local"],
            "truncated_content": sum(1 for m in msgs if m["content_truncated"]),
            "attachments": sum(1 for m in msgs if m.get("attachment")),
            "media_saved": sum(1 for m in msgs if m.get("media_saved")),
            "canonical": normalize_group_label(gname) in CANONICAL_GROUPS,
        })

    # Ensure every canonical group appears in summary (with 0 if missing)
    present_canon = {r["canonical_name"] for r in summary_rows if r["canonical"]}
    missing_canon = [g for g in CANONICAL_GROUPS if g not in present_canon]

    elapsed_total = round(time.time() - t_all, 2)
    payload = {
        "date": target_date_str,
        "timezone": str(local_tz),
        "generated_at": dt.datetime.now().astimezone().isoformat(),
        "elapsed_seconds": elapsed_total,
        "profiles": profile_reports,
        "skipped_files": skipped_files,
        "total_unique_messages": len(all_records),
        "truncated_content_total": sum(r["truncated_content"] for r in summary_rows),
        "media_stats": media_stats,
        "missing_canonical_groups": missing_canon,
        "summary_by_group": summary_rows,
        "messages_by_group": {g: by_group[g] for g in ordered_groups},
    }

    json_path = out_dir / "export.json"
    md_path = out_dir / "export.md"
    json_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")

    md_lines = [
        f"# BonChat LevelDB Export — {target_date_str}",
        "",
        f"- **Perfis:** `{', '.join(profile_names)}` (backup=`{include_backup}`)",
        f"- **Total único:** `{len(all_records)}` mensagens",
        f"- **Conteúdos truncados:** `{payload['truncated_content_total']}`",
        f"- **Tempo total:** `{elapsed_total:.2f}s`",
    ]
    if media_stats:
        md_lines.append(
            f"- **Media:** `{media_stats['saved_total']}/{media_stats['attempted']}` guardados "
            f"(imagens={media_stats['images_ok']}, PDFs={media_stats['pdfs_ok']}, thumbs_vídeo={media_stats['video_thumbs_ok']}, "
            f"cache={media_stats['from_local_cache']}, https={media_stats['from_https']}, falhas={media_stats['failed']})"
        )
    if skipped_files:
        md_lines.append(f"- **Ficheiros bloqueados ignorados:** `{len(skipped_files)}`")
        for sf in skipped_files:
            md_lines.append(f"  - `{sf['path']}` ({sf['reason']})")
    if missing_canon:
        md_lines.append(f"- **Grupos canónicos sem mensagens neste export:** `{', '.join(missing_canon)}`")

    md_lines.extend([
        "",
        "## Resumo por grupo",
        "",
        "| Grupo | Mensagens | Primeira | Última | Truncadas | Anexos | Media guardada |",
        "| --- | ---: | :---: | :---: | ---: | ---: | ---: |",
    ])
    for r in summary_rows:
        md_lines.append(
            f"| {r['group_name']} | {r['count']} | {r['earliest']} | {r['latest']} | {r['truncated_content']} | {r['attachments']} | {r['media_saved']} |"
        )
    md_lines.append("")

    for gname in ordered_groups:
        msgs = by_group[gname]
        md_lines.append(f"## {gname} ({len(msgs)} msgs · {msgs[0]['time_local']}–{msgs[-1]['time_local']})")
        md_lines.append("")
        for m in msgs:
            tag = " [TRUNCADO]" if m["content_truncated"] else ""
            ms = m.get("media_saved")
            extra = ""
            if ms:
                px = f" {ms['size_px'][0]}x{ms['size_px'][1]}" if ms.get("size_px") else ""
                nm = f" `{ms['original_name']}`" if ms.get("original_name") else ""
                extra = f" *(media {ms['kind']}{px} {ms['bytes']}B [{ms['source']}]{nm}: `{Path(ms['path']).name}`)*"
            elif m.get("attachment"):
                at = m["attachment"].get("attType")
                extra = f" *(anexo attType={at})*"
            body = (m["content"] or "").replace("\r\n", "\n").strip()
            if not body:
                body = f"*(sem texto, type={m['type']})*"
            if "\n" in body:
                md_lines.append(f"**{m['time_local']} — {m['author']}**{tag}:{extra}")
                md_lines.append("")
                for bl in body.splitlines():
                    md_lines.append(f"> {bl}")
                md_lines.append("")
            else:
                md_lines.append(f"- **{m['time_local']} — {m['author']}**{tag}: {body}{extra}")
        md_lines.append("")

    md_path.write_text("\n".join(md_lines), encoding="utf-8")

    print("\n=== SUMMARY BY GROUP ===")
    print(f"{'GROUP':40s} {'CNT':>5s} {'FIRST':>9s} {'LAST':>9s} {'TRUNC':>6s} {'ATT':>5s} {'MEDIA':>5s}")
    for r in summary_rows:
        print(
            f"{r['group_name'][:40]:40s} {r['count']:5d} {r['earliest']:>9s} {r['latest']:>9s} "
            f"{r['truncated_content']:6d} {r['attachments']:5d} {r['media_saved']:5d}"
        )
    print(f"\nTOTAL: {len(all_records)} | truncated={payload['truncated_content_total']} | elapsed={elapsed_total:.2f}s")
    if missing_canon:
        print(f"MISSING CANONICAL: {missing_canon}")
    if skipped_files:
        print(f"SKIPPED LOCKED FILES: {len(skipped_files)}")
        for sf in skipped_files:
            print(f"  - {sf['path']}")
    print(f"SAVED:\n  {json_path}\n  {md_path}")
    return payload


# ---------------------------------------------------------------------------
# Side-by-side comparison vs GitHub Intel archive (origin/main)
# ---------------------------------------------------------------------------

def compare_with_github(target_date_str: str, export_payload: dict, intel_repo: Path = BASE_DIR) -> None:
    print(f"\n=== SIDE-BY-SIDE vs GitHub origin/main ({target_date_str}) ===")
    # Read all manifest.json under origin/main:knowledge_base/messages
    ls = subprocess.run(
        ["git", "-C", str(intel_repo), "ls-tree", "-r", "origin/main", "knowledge_base/messages"],
        capture_output=True, text=True, check=True,
        **_hidden_subprocess_kwargs(),
    )
    manifests: list[tuple[str, str]] = []
    for line in ls.stdout.splitlines():
        parts = line.split(None, 3)
        if len(parts) == 4 and parts[3].endswith("/manifest.json"):
            manifests.append((parts[2], parts[3]))

    gh_by_canon: dict[str, dict] = {}
    if manifests:
        inp = ("\n".join(s for s, _ in manifests) + "\n").encode("ascii")
        proc = subprocess.run(
            ["git", "-C", str(intel_repo), "cat-file", "--batch"],
            input=inp, capture_output=True, check=True,
            **_hidden_subprocess_kwargs(with_input=True),
        )
        out = proc.stdout
        pos = 0
        for _sha, mpath in manifests:
            nl = out.find(b"\n", pos)
            if nl == -1:
                break
            hdr = out[pos:nl].decode("ascii", "replace")
            pos = nl + 1
            hparts = hdr.split()
            if len(hparts) < 3 or hparts[1] != "blob":
                continue
            bsz = int(hparts[2])
            raw = out[pos:pos + bsz]
            pos += bsz + 1
            try:
                m = json.loads(raw.decode("utf-8"))
            except Exception:
                continue
            ch = m.get("channel") or ""
            cn = normalize_group_label(ch)
            # Match target_date_str across common manifest fields
            day_hit = (
                m.get("target_date") == target_date_str
                or m.get("collection_day") == target_date_str
                or target_date_str in (m.get("message_dates") or [])
                or target_date_str in (m.get("dates_seen") or [])
                or str(m.get("oldest_message_date") or "").startswith(target_date_str)
                or str(m.get("newest_message_date") or "").startswith(target_date_str)
            )
            if not day_hit:
                # Fallback: check captured_at on the following day (midnight run captures yesterday)
                next_day = (dt.date.fromisoformat(target_date_str) + dt.timedelta(days=1)).isoformat()
                if str(m.get("captured_at") or "").startswith(next_day) and not m.get("target_date"):
                    day_hit = True
            if not day_hit:
                continue
            n_blocks = len(m.get("blocks") or [])
            complete = bool(m.get("complete") or m.get("coverage_complete") or m.get("status") == "complete")
            prev = gh_by_canon.get(cn)
            if prev is None or n_blocks > prev["blocks"]:
                gh_by_canon[cn] = {
                    "complete": complete,
                    "blocks": n_blocks,
                    "status": m.get("status") or ("complete" if complete else "partial"),
                    "oldest": m.get("oldest_timestamp") or m.get("oldest_message_time") or "",
                    "newest": m.get("newest_timestamp") or m.get("newest_message_time") or "",
                }

    # Prefer local knowledge_base/inbox/STATUS.json if it matches target_date_str
    status_obj = None
    local_status = intel_repo / "knowledge_base" / "inbox" / "STATUS.json"
    if local_status.exists():
        try:
            cand = json.loads(local_status.read_text(encoding="utf-8"))
            if cand.get("target_date") == target_date_str:
                status_obj = cand
        except Exception:
            pass
    if status_obj is None:
        st_proc = subprocess.run(
            ["git", "-C", str(intel_repo), "show", "origin/main:knowledge_base/inbox/STATUS.json"],
            capture_output=True, text=True,
            **_hidden_subprocess_kwargs(),
        )
        if st_proc.returncode == 0:
            try:
                status_obj = json.loads(st_proc.stdout)
            except Exception:
                pass

    ldb_by_canon = {r["canonical_name"]: r for r in export_payload["summary_by_group"]}
    print(f"{'CANONICAL GROUP':40s} | {'INTEL STATUS':20s} | {'LDB MSGS':>8s} | {'LDB RANGE':17s} | {'ATT':>4s}")
    print("-" * 102)
    for cg in CANONICAL_GROUPS:
        gh = gh_by_canon.get(cg)
        if status_obj and status_obj.get("target_date") == target_date_str and cg in (status_obj.get("channels") or {}):
            ch_st = status_obj["channels"][cg]
            st_lbl = "complete" if ch_st.get("complete") else "partial"
            frames = ch_st.get("frames", 0)
            elapsed = ch_st.get("elapsed_seconds")
            gh_str = f"{st_lbl}({frames}fr)" if elapsed is None else f"{st_lbl}({frames}fr,{int(elapsed)}s)"
        elif gh:
            st_lbl = "complete" if gh["complete"] else "partial"
            gh_str = f"{st_lbl}({gh['blocks']}blk)"
        else:
            gh_str = "no_manifest"
        ld = ldb_by_canon.get(cg)
        if ld:
            rng = f"{ld['earliest']}-{ld['latest']}"
            print(f"{cg[:40]:40s} | {gh_str:20s} | {ld['count']:8d} | {rng:17s} | {ld['attachments']:4d}")
        else:
            print(f"{cg[:40]:40s} | {gh_str:20s} | {0:8d} | {'-':17s} | {0:4d}")


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Read-only BonChat LevelDB + Media extractor")
    parser.add_argument("--date", default=dt.date.today().isoformat(), help="Target date YYYY-MM-DD (local time)")
    parser.add_argument("--profiles", default="Acc3", help="Comma-separated profile names (Acc1,Acc2,Acc3)")
    parser.add_argument("--include-backup", action="store_true", help="Also scan _BONCHAT_BACKUP_20261229 DBs")
    parser.add_argument("--download-images", action="store_true", help="Decrypt/download full-res images (attType 1,8)")
    parser.add_argument("--download-pdfs", action="store_true", help="Decrypt/download documents/PDFs (attType 6)")
    parser.add_argument("--download-video-thumbs", action="store_true", help="Decrypt/download video thumbnails only")
    parser.add_argument("--compare-github", action="store_true", help="Compare against origin/main Intel archive")
    parser.add_argument("--out-dir", default=str(DEFAULT_OUT_ROOT), help="Output directory root")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    profiles = [p.strip() for p in args.profiles.split(",") if p.strip()]
    payload = extract_day(
        args.date,
        profiles,
        include_backup=args.include_backup,
        download_images=args.download_images,
        download_pdfs=args.download_pdfs,
        download_video_thumbs=args.download_video_thumbs,
        out_root=Path(args.out_dir),
    )
    if args.compare_github:
        compare_with_github(args.date, payload)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
