#!/usr/bin/env python3
"""check-dex.py's pure-Python dex reader, on a tiny synthesized dex.

The fixture is a hand-built minimal dex: one class, one direct method whose
code item is assembled per-variant (valid invoke+move-result, an orphan
move-result, an empty try range). Corruption variants break the checksum or
a table offset. A two-section 041 container proves both sections are checked.

Run: python3 scripts/test-check-dex.py [-v]
"""
import glob
import hashlib
import importlib.util
import os
import struct
import subprocess
import sys
import tempfile
import unittest
import zipfile
import zlib
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
CHECK_DEX = ROOT / "scripts/check-dex.py"
spec = importlib.util.spec_from_file_location("check_dex", CHECK_DEX)
check_dex = importlib.util.module_from_spec(spec)
spec.loader.exec_module(check_dex)


def _uleb(n):
    out = bytearray()
    while True:
        b = n & 0x7F
        n >>= 7
        if n:
            out.append(b | 0x80)
        else:
            out.append(b)
            return bytes(out)


def build_dex(insns, tries=()):
    """A minimal valid dex with one class LTest; and method foo()V.

    insns: code units. tries: [(start_addr, insn_count)] encoded after the
    instructions; each handler_off points at a minimal encoded catch handler
    list (check-dex bounds-checks the offset, it does not decode handlers).
    """
    strings = ["LTest;", "Ljava/lang/Object;", "V", "foo"]
    nstr, ntype = len(strings), 3
    string_ids_off = 112
    type_ids_off = string_ids_off + nstr * 4
    proto_ids_off = type_ids_off + ntype * 4
    method_ids_off = proto_ids_off + 12
    class_defs_off = method_ids_off + 8
    data_off = class_defs_off + 32
    string_data_offs = []
    cursor = data_off
    for s in strings:
        string_data_offs.append(cursor)
        cursor += len(_uleb(len(s))) + len(s) + 1
    class_data_off = cursor
    # class_data references the code item, whose offset depends on the
    # class_data length; iterate twice (uleb lengths stabilize immediately).
    code_off = 0
    for _ in range(2):
        class_data = (_uleb(0) + _uleb(0) + _uleb(1) + _uleb(0)
                      + _uleb(0) + _uleb(1) + _uleb(code_off))
        code_off = class_data_off + len(class_data)
    class_data = (_uleb(0) + _uleb(0) + _uleb(1) + _uleb(0)
                  + _uleb(0) + _uleb(1) + _uleb(code_off))
    code = struct.pack("<HHHHII", 2, 1, 1, len(tries), 0, len(insns))
    code += struct.pack(f"<{len(insns)}H", *insns)
    if tries:
        if len(insns) & 1:
            code += b"\x00\x00"  # pad to 4-byte alignment
        for (start, count) in tries:
            # handler_off: from the handler list start to this handler (0).
            code += struct.pack("<IHH", start, count, 0)
        code += _uleb(1) + _uleb(0) + _uleb(0) + b"\x00"
    total = code_off + len(code)
    dex = bytearray(b"\x00" * total)
    dex[0:8] = b"dex\n039\x00"
    struct.pack_into("<I", dex, 32, total)
    struct.pack_into("<I", dex, 36, 112)
    struct.pack_into("<I", dex, 40, 0x12345678)
    struct.pack_into("<II", dex, 56, nstr, string_ids_off)
    struct.pack_into("<II", dex, 64, ntype, type_ids_off)
    struct.pack_into("<II", dex, 72, 1, proto_ids_off)
    struct.pack_into("<II", dex, 80, 0, 0)
    struct.pack_into("<II", dex, 88, 1, method_ids_off)
    struct.pack_into("<II", dex, 96, 1, class_defs_off)
    for i, off in enumerate(string_data_offs):
        struct.pack_into("<I", dex, string_ids_off + i * 4, off)
    for i, sid in enumerate([0, 1, 2]):  # LTest;, Object, V
        struct.pack_into("<I", dex, type_ids_off + i * 4, sid)
    # proto: shorty string index of "V" (2), return type V (2), no params.
    struct.pack_into("<III", dex, proto_ids_off, 2, 2, 0)
    # method: class type 0, proto 0, name string "foo" (3).
    struct.pack_into("<HHI", dex, method_ids_off, 0, 0, 3)
    # class_def: class 0, public, super Object (1), no interfaces/source.
    struct.pack_into("<IIIIIIII", dex, class_defs_off,
                     0, 1, 1, 0, 0xFFFFFFFF, 0, class_data_off, 0)
    for s, off in zip(strings, string_data_offs):
        raw = _uleb(len(s)) + s.encode() + b"\x00"
        dex[off:off + len(raw)] = raw
    dex[class_data_off:class_data_off + len(class_data)] = class_data
    dex[code_off:code_off + len(code)] = code
    dex[12:32] = hashlib.sha1(bytes(dex[32:])).digest()
    struct.pack_into("<I", dex, 8, zlib.adler32(bytes(dex[12:])) & 0xFFFFFFFF)
    return bytes(dex)

# invoke-static {}, LTest;->foo()V  (35c: op, method ref, reg word) then return.
INVOKE = [0x0071, 0x0000, 0x0000]
VALID = INVOKE + [0x000E]
ORPHAN = [0x000E] + [0x000A]          # move-result v0 after return-void
TRY_EMPTY = INVOKE + [0x000E]
TRY_OK = INVOKE + [0x000E]


def _jar(tmp, entries):
    jar = Path(tmp) / "test.jar"
    with zipfile.ZipFile(jar, "w", compression=zipfile.ZIP_STORED) as z:
        for name, data in entries.items():
            z.writestr(name, data)
    return str(jar)


def _run(*args):
    return subprocess.run([sys.executable, "-I", str(CHECK_DEX), *args],
                          capture_output=True, text=True)


class PureDexTest(unittest.TestCase):
    def test_valid_dex_passes_and_classes_found(self):
        classes, problems = check_dex.check_dex_bytes(build_dex(VALID))
        self.assertEqual(problems, [])
        self.assertEqual(classes, {"LTest;"})

    def test_orphan_move_result_rejected(self):
        _, problems = check_dex.check_dex_bytes(build_dex(ORPHAN))
        self.assertTrue(any("move-result" in p for p in problems), problems)

    def test_move_result_after_invoke_passes(self):
        _, problems = check_dex.check_dex_bytes(build_dex(INVOKE + [0x000A, 0x000E]))
        self.assertEqual(problems, [])

    def test_move_result_after_polymorphic_and_custom_invoke_passes(self):
        # invoke-polymorphic (0xFA, width 4) and invoke-custom (0xFC, width 3)
        # are legal move-result predecessors; real framework dexes use them
        # (found by the on-device make-overlays run: 29 false orphans).
        poly = [0x00FA, 0x0000, 0x0000, 0x0000, 0x000A, 0x000E]
        _, problems = check_dex.check_dex_bytes(build_dex(poly))
        self.assertEqual(problems, [])
        custom = [0x00FC, 0x0000, 0x0000, 0x000C, 0x000E]
        _, problems = check_dex.check_dex_bytes(build_dex(custom))
        self.assertEqual(problems, [])

    def test_empty_try_range_rejected(self):
        _, problems = check_dex.check_dex_bytes(build_dex(TRY_EMPTY, tries=[(0, 0)]))
        self.assertTrue(any("empty try range" in p for p in problems), problems)

    def test_nonempty_try_range_passes(self):
        _, problems = check_dex.check_dex_bytes(build_dex(TRY_OK, tries=[(0, 1)]))
        self.assertEqual(problems, [])

    def test_corrupted_byte_breaks_checksum(self):
        dex = bytearray(build_dex(VALID))
        dex[-1] ^= 0xFF  # inside the last instruction's padding region content
        _, problems = check_dex.check_dex_bytes(bytes(dex))
        self.assertTrue(problems, "corrupted dex must be rejected")

    def test_out_of_bounds_table_rejected(self):
        dex = bytearray(build_dex(VALID))
        struct.pack_into("<I", dex, 100, 999999)  # class_defs_off
        dex[12:32] = hashlib.sha1(bytes(dex[32:])).digest()
        struct.pack_into("<I", dex, 8, zlib.adler32(bytes(dex[12:])) & 0xFFFFFFFF)
        _, problems = check_dex.check_dex_bytes(bytes(dex))
        self.assertTrue(any("class_defs" in p for p in problems), problems)

    def test_truncated_and_garbage_rejected(self):
        for blob in (b"", b"dex\n039\x00" + b"\x00" * 40, b"not a dex" * 32):
            _, problems = check_dex.check_dex_bytes(blob)
            self.assertTrue(problems, blob[:12])

    def test_dex041_header_size_accepted(self):
        # Android 17 dexes carry a 120-byte header (041); the verifier must
        # accept header_size >= 112, not demand exactly 112 (the fixture
        # builder emits 112, so flip the field and re-sign).
        dex = bytearray(build_dex(VALID))
        struct.pack_into("<I", dex, 36, 120)
        dex[12:32] = hashlib.sha1(bytes(dex[32:])).digest()
        struct.pack_into("<I", dex, 8, zlib.adler32(bytes(dex[12:])) & 0xFFFFFFFF)
        _, problems = check_dex.check_dex_bytes(bytes(dex))
        self.assertEqual(problems, [])

    def test_container_both_sections_checked(self):
        both = build_dex(VALID) + build_dex(VALID)
        classes, problems = check_dex.check_dex_bytes(both)
        self.assertEqual(problems, [])
        self.assertEqual(classes, {"LTest;"})
        bad = build_dex(VALID) + build_dex(ORPHAN)
        _, problems = check_dex.check_dex_bytes(bad)
        self.assertTrue(any("move-result" in p for p in problems), problems)


class CliTest(unittest.TestCase):
    def test_exit_codes_and_expect_class(self):
        with tempfile.TemporaryDirectory() as td:
            good = _jar(td, {"classes.dex": build_dex(VALID)})
            self.assertEqual(_run(good).returncode, 0)
            self.assertEqual(_run("--expect-class", "LTest;", good).returncode, 0)
            r = _run("--expect-class", "LMissing;", good)
            self.assertEqual(r.returncode, 1)
            self.assertIn("LMissing;", r.stdout)

            orphan = _jar(td, {"classes.dex": build_dex(ORPHAN)})
            r = _run(orphan)
            self.assertEqual(r.returncode, 1)
            self.assertIn("move-result", r.stdout)

            empty = _jar(td, {"classes.dex": build_dex(TRY_EMPTY, tries=[(2, 0)])})
            r = _run(empty)
            self.assertEqual(r.returncode, 1)
            self.assertIn("empty try range", r.stdout)

            no_dex = _jar(td, {"AndroidManifest.xml": b"x"})
            self.assertEqual(_run(no_dex).returncode, 1)

    def test_real_stub_dex_passes(self):
        stub = ROOT / "switcher/assets/OneOSEdmStub.dex"
        if not stub.is_file():
            self.skipTest("OneOSEdmStub.dex not present")
        with tempfile.TemporaryDirectory() as td:
            jar = Path(td) / "edm.jar"
            with zipfile.ZipFile(jar, "w", compression=zipfile.ZIP_STORED) as z:
                z.write(stub, "classes.dex")
            r = _run(str(jar))
            self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
            self.assertEqual(_run("--expect-class", "LOneOSUrccBridge;", str(jar)).returncode, 0)

    def test_dexdump_flag_when_available(self):
        sdk = os.environ.get("ANDROID_HOME") or os.environ.get("ANDROID_SDK_ROOT") or "/opt/android-sdk"
        dumps = sorted(glob.glob(os.path.join(sdk, "build-tools", "*", "dexdump*")))
        if not dumps:
            self.skipTest("no dexdump under SDK")
        with tempfile.TemporaryDirectory() as td:
            jar = _jar(td, {"classes.dex": build_dex(VALID)})
            try:
                r = _run("--dexdump", jar)
            except OSError:
                self.skipTest("dexdump not executable here")
            if "Exec format error" in r.stdout + r.stderr:
                self.skipTest("dexdump not executable here")
            self.assertEqual(r.returncode, 0, r.stdout + r.stderr)


if __name__ == "__main__":
    unittest.main()
