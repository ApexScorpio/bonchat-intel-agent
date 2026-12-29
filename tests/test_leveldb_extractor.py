import base64
import hashlib
import os
import struct
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

from src import leveldb_extractor as lx


def _snappy_literal(payload: bytes) -> bytes:
    """Encode uncompressed bytes using Snappy literal tags for testing."""
    n = len(payload)
    out = bytearray()
    # varint length
    v = n
    while True:
        b = v & 0x7F
        v >>= 7
        if v:
            out.append(b | 0x80)
        else:
            out.append(b)
            break
    if n <= 60:
        out.append(((n - 1) << 2) | 0)
    else:
        ln_bytes = (n - 1).to_bytes(2, "little")
        out.append((61 << 2) | 0)
        out.extend(ln_bytes)
    out.extend(payload)
    return bytes(out)


def _encrypt_bonchat_chunked(pt: bytes, fk: bytes) -> bytes:
    key = fk[:32]
    nonce = fk[20:32] if len(fk) == 32 else fk[32:44]
    iv = nonce + b"\x00\x00\x00\x02"
    out = bytearray()
    for idx in range(0, len(pt), 65536):
        ch = pt[idx:idx + 65536]
        enc = Cipher(algorithms.AES(key), modes.CTR(iv)).encryptor()
        out.extend(enc.update(ch))
        # Simulated 16-byte GCM authentication tag per chunk
        out.extend(hashlib.sha256(ch).digest()[:16])
    return bytes(out)


class LevelDBExtractorTests(unittest.TestCase):
    def test_snappy_uncompress_literals_and_overlapping_copies(self):
        # Construct Snappy stream: literal "abc" + copy-1 (offset=3, len=9 -> "abcabcabc")
        # Uncompressed length = 12
        raw = bytes([
            12,                    # ulen = 12
            ((3 - 1) << 2) | 0,    # literal len 3
            ord("a"), ord("b"), ord("c"),
            ((9 - 4) << 2) | 1, 3, # copy-1: len=9, offset=3 (overlapping)
        ])
        self.assertEqual(lx.snappy_uncompress(raw), b"abcabcabcabc")

        # Also test multi-byte literal > 60 bytes
        big = b"TIMI-68-TEST-" * 10
        self.assertEqual(lx.snappy_uncompress(_snappy_literal(big)), big)

    def test_qvariant_string_and_int_roundtrip(self):
        ks = bytes((i * 37 + 13) & 0xFF for i in range(256))
        msg = "Reunião TIMI 🚀 — ação, coração e 100€!"
        pt = lx.qv_str(msg)
        ct = lx.xor_bytes(pt, ks) + b"\xaa" * 16
        res = lx.decode_qv_str(ct, ks)
        self.assertIsNotNone(res)
        self.assertEqual(res, (msg, len(msg.encode("utf-16-be")), False))

        # Truncation flag when keystream is shorter than payload
        res_short = lx.decode_qv_str(ct, ks[:21])
        self.assertIsNotNone(res_short)
        self.assertTrue(res_short[2])

        # Int QVariant roundtrip
        ct_int = lx.xor_bytes(lx.qv_int(42), ks) + b"\xbb" * 16
        self.assertEqual(lx.decode_qv_int(ct_int, ks), 42)

        # String-encoded integer fallback
        ct_s_int = lx.xor_bytes(lx.qv_str("495766"), ks) + b"\xcc" * 16
        self.assertEqual(lx.decode_qv_int(ct_s_int, ks), 495766)

    def test_decrypt_bonchat_blob_fk32_and_fk44_multichunk(self):
        # > 140 KB (3 chunks: 65536 + 65536 + 12345)
        payload = os.urandom(65536 * 2 + 12345)
        fk32 = os.urandom(32)
        fk44 = os.urandom(44)

        enc32 = _encrypt_bonchat_chunked(payload, fk32)
        self.assertEqual(len(enc32), len(payload) + 3 * 16)
        self.assertEqual(lx.decrypt_bonchat_blob(enc32, fk32), payload)

        enc44 = _encrypt_bonchat_chunked(payload, fk44)
        self.assertEqual(len(enc44), len(payload) + 3 * 16)
        self.assertEqual(lx.decrypt_bonchat_blob(enc44, fk44), payload)

        with self.assertRaises(ValueError):
            lx.decrypt_bonchat_blob(enc32, b"\x00" * 16)

    def test_detect_media_ext_jpeg_png_pdf(self):
        self.assertEqual(lx.detect_media_ext(b"\xff\xd8\xff\xe0\x00\x10JFIF"), ".jpg")
        self.assertEqual(lx.detect_media_ext(b"\x89PNG\r\n\x1a\n\x00\x00"), ".png")
        self.assertEqual(lx.detect_media_ext(b"RIFF\x12\x34\x56\x78WEBP"), ".webp")
        self.assertEqual(lx.detect_media_ext(b"GIF89a\x01\x00"), ".gif")
        self.assertEqual(lx.detect_media_ext(b"%PDF-1.4\n%"), ".pdf")
        self.assertIsNone(lx.detect_media_ext(b"unknown binary"))

    def test_iter_wal_skips_permission_error_gracefully(self):
        skipped = []
        with mock.patch("builtins.open", side_effect=PermissionError("locked by BonChat")):
            items = list(lx.iter_wal(r"D:\fake\000004.log", skipped))
        self.assertEqual(items, [])
        self.assertEqual(len(skipped), 1)
        self.assertIn("PermissionError", skipped[0]["reason"])
        self.assertIn("000004.log", skipped[0]["path"])

    def test_keystream_cache_save_and_load_roundtrip(self):
        with tempfile.TemporaryDirectory() as tmp:
            cache_file = Path(tmp) / "data" / "ks.json"
            sample_ks = bytes((i * 17 + 3) & 0xFF for i in range(8200))
            ks_hex = sample_ks[:16].hex()
            lx.save_keystream_cache(
                {
                    ks_hex: {
                        "account": "AccTest",
                        "ks_b64": base64.b64encode(sample_ks).decode("ascii"),
                        "ks_len": len(sample_ks),
                        "verified_matches": 5,
                    }
                },
                cache_file,
            )
            loaded = lx.load_keystream_cache(cache_file)
            self.assertIn(ks_hex, loaded)
            self.assertEqual(base64.b64decode(loaded[ks_hex]["ks_b64"]), sample_ks)

            # Verify resolve_account_keystream returns cache hit without invoking collector
            def _should_not_run():
                raise AssertionError("long_index collector should not run on cache hit")

            with mock.patch.object(lx, "recover_long_keystream_from_git", side_effect=AssertionError("git should not run")):
                ks_out, info = lx.resolve_account_keystream(
                    "AccTest", sample_ks[:81], 50, _should_not_run, cache_path=cache_file
                )
            self.assertEqual(ks_out, sample_ks)
            self.assertEqual(info["source"], "cache")


if __name__ == "__main__":
    unittest.main()
