#!/usr/bin/env python3
"""Offline checks on a built framework jar that ART's verifier would reject.

Default mode parses dex directly in pure Python (no dexdump fork per dex):

- structural integrity of every dex section (header magic/size/checksums,
  string/type/proto/field/method/class tables in bounds, every index in
  range, class_data and code items in bounds, instruction stream decodes
  inside its code item);
- try/catch ranges that cover no instructions (start == end), which the smali
  patchers produce when they drop the only call inside a try block ("bad
  exception entry: startAddr=14 endAddr=14", run 26 lost system_server to it);
- a move-result that does not directly follow an invoke or filled-new-array,
  which a patcher leaves when it drops a call but not its result (run 40:
  "copyRes1 v4<- result0 type=Undefined", LockSettingsService rejected, and
  system_server died on the missing lock_settings service).

``--expect-class DESC`` (repeatable) additionally requires every named class
descriptor to be defined somewhere in the jar (superset check, as
dex-container-fix.py needs): a missing class is reported like any other bad.

``--dexdump`` keeps the legacy path: fork the SDK dexdump per dex and regex
its disassembly for the try/move-result checks. It is a cross-check for the
pure parser, not the default any more.

Usage: check-dex.py [--dexdump] [--expect-class DESC]... <jar> [...]
Exits 1 and lists the problems if anything is found.
"""
import glob
import hashlib
import os
import re
import struct
import subprocess
import sys
import tempfile
import zipfile
import zlib

NO_INDEX = 0xFFFFFFFF
HEADER_SIZE = 112
# Dalvik instruction widths in 16-bit code units for opcodes 0x00..0xFF
# (payloads 0x0100/0x0200/0x0300 handled by _insn_width). The table is the
# one scripts/coloros-vrr-auto-runtime-patch.py already walks real dex with.
_WIDTHS = {
    0x00: 1, 0x01: 1, 0x04: 1, 0x07: 1, 0x0A: 1, 0x0B: 1, 0x0C: 1, 0x0D: 1,
    0x0E: 1, 0x0F: 1, 0x10: 1, 0x11: 1, 0x12: 1, 0x1D: 1, 0x1E: 1, 0x21: 1,
    0x27: 1, 0x28: 1, 0x3E: 1, 0x3F: 1, 0x40: 1, 0x41: 1, 0x42: 1, 0x43: 1,
    0x73: 1, 0x79: 1, 0x7A: 1, 0xE3: 1, 0xE4: 1, 0xE5: 1, 0xE6: 1, 0xE7: 1,
    0xE8: 1, 0xE9: 1, 0xEA: 1, 0xEB: 1, 0xEC: 1, 0xED: 1, 0xEE: 1, 0xEF: 1,
    0xF0: 1, 0xF1: 1, 0xF2: 1, 0xF3: 1, 0xF4: 1, 0xF5: 1, 0xF6: 1, 0xF7: 1,
    0xF8: 1, 0xF9: 1, 0xFE: 1, 0xFF: 1,
    0x02: 2, 0x05: 2, 0x08: 2, 0x13: 2, 0x15: 2, 0x16: 2, 0x19: 2, 0x1A: 2,
    0x1C: 2, 0x1F: 2, 0x20: 2, 0x22: 2, 0x23: 2, 0x29: 2,
    0x03: 3, 0x06: 3, 0x09: 3, 0x14: 3, 0x17: 3, 0x1B: 3, 0x24: 3, 0x25: 3,
    0x26: 3, 0x2A: 3, 0x2B: 3, 0x2C: 3, 0xFA: 4, 0xFB: 4, 0xFC: 3, 0xFD: 3,
    0x18: 5,
}
for _op in range(0x2D, 0x3E):
    _WIDTHS[_op] = 2
for _op in range(0x44, 0x6E):
    _WIDTHS[_op] = 2
for _op in range(0x6E, 0x73):
    _WIDTHS[_op] = 3
for _op in range(0x74, 0x79):
    _WIDTHS[_op] = 3
for _op in range(0x7B, 0x90):
    _WIDTHS[_op] = 1
for _op in range(0x90, 0xB0):
    _WIDTHS[_op] = 2
for _op in range(0xB0, 0xD0):
    _WIDTHS[_op] = 1
for _op in range(0xD0, 0xE3):
    _WIDTHS[_op] = 2

def _insn_width(units, pos):
    """Width in code units of the instruction (or payload) at units[pos]."""
    unit = units[pos]
    op = unit & 0xFF
    if unit == 0x0100:  # packed-switch-payload: size, first_key, targets[]
        if pos + 1 >= len(units):
            raise ValueError("truncated packed-switch payload")
        size = units[pos + 1]
        return 4 + 2 * size
    if unit == 0x0200:  # sparse-switch-payload: size, keys[], targets[]
        if pos + 1 >= len(units):
            raise ValueError("truncated sparse-switch payload")
        size = units[pos + 1]
        return 2 + 4 * size
    if unit == 0x0300:  # fill-array-data-payload: elem_width u16, size u32
        if pos + 3 >= len(units):
            raise ValueError("truncated fill-array-data payload")
        elem_width = units[pos + 1]
        size = units[pos + 2] | (units[pos + 3] << 16)
        return 4 + (elem_width * size + 1) // 2
    width = _WIDTHS.get(op)
    if width is None:
        raise ValueError(f"unknown opcode {op:#x} at code unit {pos}")
    return width


def _uleb128(buf, pos, end):
    result = 0
    shift = 0
    while True:
        if pos >= end:
            raise ValueError("truncated uleb128")
        byte = buf[pos]
        pos += 1
        result |= (byte & 0x7F) << shift
        if not byte & 0x80:
            return result, pos
        shift += 7
        if shift > 28:
            raise ValueError("uleb128 too long")


class DexSection:
    """One dex (or one section of a 041 container) parsed and checked."""

    def __init__(self, data, base, size):
        self.full = data
        self.data = data[base:base + size]
        self.base = base
        self.errors = []
        self.class_descriptors = set()
        self._version = 0
        self._parse()

    def _fail(self, msg):
        self.errors.append(msg)

    def _u32(self, off):
        buf = self.full if self._version >= 41 else self.data
        return struct.unpack_from("<I", buf, off)[0]

    def _u16(self, off):
        buf = self.full if self._version >= 41 else self.data
        return struct.unpack_from("<H", buf, off)[0]

    def _fu32(self, off):
        return struct.unpack_from("<I", self.full, off)[0]

    def _fu16(self, off):
        return struct.unpack_from("<H", self.full, off)[0]

    def _bounds(self, name, count, off, elem, limit=None):
        if count == 0:
            return
        if limit is None:
            limit = len(self.full) if self._version >= 41 else len(self.data)
        if off < HEADER_SIZE or off + count * elem > limit:
            self._fail(f"{name} table out of bounds (size={count}, off={off})")

    def _string(self, sid):
        buf = self.full if self._version >= 41 else self.data
        off = self._string_offs[sid]
        _, pos = _uleb128(buf, off, len(buf))
        end = buf.index(b"\x00", pos)
        return buf[pos:end].decode("utf-8", "replace")

    def _type_desc(self, tid):
        if self._version >= 41:
            sid = struct.unpack_from("<I", self.full, self.type_ids_off + tid * 4)[0]
        else:
            sid = struct.unpack_from("<I", self.data, self.type_ids_off + tid * 4)[0]
        return self._string(sid)

    def _proto_sig(self, pid):
        if self._version >= 41:
            _, ret_tid, params_off = struct.unpack_from(
                "<III", self.full, self.proto_ids_off + pid * 12)
        else:
            _, ret_tid, params_off = struct.unpack_from(
                "<III", self.data, self.proto_ids_off + pid * 12)
        params = ""
        if params_off:
            _lim = len(self.full) if self._version >= 41 else len(self.data)
            if params_off + 4 > _lim:
                raise ValueError(f"proto {pid} parameter list out of bounds")
            count = self._u32(params_off)
            if params_off + 4 + count * 2 > _lim:
                raise ValueError(f"proto {pid} parameter list out of bounds")
            _pbuf = self.full if self._version >= 41 else self.data
            params = "".join(
                self._type_desc(struct.unpack_from("<H", _pbuf, params_off + 4 + i * 2)[0])
                for i in range(count))
        return f"({params}){self._type_desc(ret_tid)}"

    def _method_sig(self, mid):
        if self._version >= 41:
            class_idx, proto_idx, name_idx = struct.unpack_from(
                "<HHI", self.full, self.method_ids_off + mid * 8)
        else:
            class_idx, proto_idx, name_idx = struct.unpack_from(
                "<HHI", self.data, self.method_ids_off + mid * 8)
        return f"{self._type_desc(class_idx)}->{self._string(name_idx)}{self._proto_sig(proto_idx)}"

    def _parse(self):
        d = self.data
        if len(d) < HEADER_SIZE:
            self._fail("shorter than a dex header")
            return
        magic = bytes(d[:8])
        if magic[:4] != b"dex\n" or magic[7:8] != b"\x00" or not magic[4:7].isdigit():
            self._fail("bad dex magic")
            return
        self._version = int(magic[4:7])
        if struct.unpack_from("<I", d, 32)[0] != len(d):
            self._fail(f"file_size {struct.unpack_from('<I', d, 32)[0]} != section size {len(d)}")
        if struct.unpack_from("<I", d, 36)[0] < HEADER_SIZE:
            self._fail(f"header_size {struct.unpack_from('<I', d, 36)[0]} < {HEADER_SIZE}")
        if struct.unpack_from("<I", d, 40)[0] != 0x12345678:
            self._fail(f"endian_tag {struct.unpack_from('<I', d, 40)[0]:#x} != 0x12345678")
        # Checksums cover the whole section.
        if bytes(d[12:32]) != hashlib.sha1(d[32:]).digest():
            self._fail("SHA-1 signature mismatch")
        if struct.unpack_from("<I", d, 8)[0] != zlib.adler32(d[12:]) & 0xFFFFFFFF:
            self._fail("Adler-32 checksum mismatch")
        (self.string_ids_size, self.string_ids_off) = struct.unpack_from("<II", d, 56)
        (self.type_ids_size, self.type_ids_off) = struct.unpack_from("<II", d, 64)
        (self.proto_ids_size, self.proto_ids_off) = struct.unpack_from("<II", d, 72)
        (self.field_ids_size, self.field_ids_off) = struct.unpack_from("<II", d, 80)
        (self.method_ids_size, self.method_ids_off) = struct.unpack_from("<II", d, 88)
        (self.class_defs_size, self.class_defs_off) = struct.unpack_from("<II", d, 96)
        # In a 041 container the id tables are shared and their offsets are
        # container-absolute (string_ids may live in a later section);
        # class_defs and all data offsets stay section-relative.
        _lim = len(self.full) if self._version >= 41 else None
        self._bounds("string_ids", self.string_ids_size, self.string_ids_off, 4, _lim)
        self._bounds("type_ids", self.type_ids_size, self.type_ids_off, 4, _lim)
        self._bounds("proto_ids", self.proto_ids_size, self.proto_ids_off, 12, _lim)
        self._bounds("field_ids", self.field_ids_size, self.field_ids_off, 8, _lim)
        self._bounds("method_ids", self.method_ids_size, self.method_ids_off, 8, _lim)
        self._bounds("class_defs", self.class_defs_size, self.class_defs_off, 32)
        if self.errors:
            return
        try:
            self._check_tables_and_code()
        except (ValueError, IndexError, struct.error) as exc:
            self._fail(str(exc))

    def _check_tables_and_code(self):
        d = self.data
        # string_ids: offsets point at uleb128 length + NUL-terminated bytes.
        self._string_offs = []
        _buf = self.full if self._version >= 41 else d
        _rd32 = self._fu32 if self._version >= 41 else self._u32
        for i in range(self.string_ids_size):
            off = _rd32(self.string_ids_off + i * 4)
            if off < HEADER_SIZE or off >= len(_buf):
                self._fail(f"string {i} offset {off} out of bounds")
                return
            _, pos = _uleb128(_buf, off, len(_buf))
            try:
                _buf.index(b"\x00", pos)
            except ValueError:
                self._fail(f"string {i} at {off} is not NUL-terminated")
                return
            self._string_offs.append(off)
        # type_ids -> string index in range.
        for i in range(self.type_ids_size):
            sid = _rd32(self.type_ids_off + i * 4)
            if sid >= self.string_ids_size:
                self._fail(f"type {i} string index {sid} out of range")
                return
        # proto_ids: the first word is the shorty string index, not a type.
        for i in range(self.proto_ids_size):
            if self._version >= 41:
                shorty, ret_tid, params_off = struct.unpack_from(
                    "<III", self.full, self.proto_ids_off + i * 12)
            else:
                shorty, ret_tid, params_off = struct.unpack_from(
                    "<III", d, self.proto_ids_off + i * 12)
            if shorty != NO_INDEX and shorty >= self.string_ids_size:
                self._fail(f"proto {i} shorty string index {shorty} out of range")
                return
            if ret_tid >= self.type_ids_size:
                self._fail(f"proto {i} return type index {ret_tid} out of range")
                return
            if params_off:
                if params_off + 4 > len(_buf) or params_off < HEADER_SIZE:
                    self._fail(f"proto {i} parameter list out of bounds")
                    return
                count = self._u32(params_off)
                if params_off + 4 + count * 2 > len(_buf):
                    self._fail(f"proto {i} parameter list out of bounds")
                    return
                for j in range(count):
                    tid = self._u16(params_off + 4 + j * 2)
                    if tid >= self.type_ids_size:
                        self._fail(f"proto {i} parameter {j} type index {tid} out of range")
                        return
        # field_ids.
        for i in range(self.field_ids_size):
            class_idx, type_idx, name_idx = struct.unpack_from(
                "<HHI", self.full if self._version >= 41 else d, self.field_ids_off + i * 8)
            if class_idx >= self.type_ids_size or type_idx >= self.type_ids_size:
                self._fail(f"field {i} type index out of range")
                return
            if name_idx >= self.string_ids_size:
                self._fail(f"field {i} name index {name_idx} out of range")
                return
        # method_ids.
        for i in range(self.method_ids_size):
            class_idx, proto_idx, name_idx = struct.unpack_from(
                "<HHI", self.full if self._version >= 41 else d, self.method_ids_off + i * 8)
            if class_idx >= self.type_ids_size:
                self._fail(f"method {i} class type index {class_idx} out of range")
                return
            if proto_idx >= self.proto_ids_size:
                self._fail(f"method {i} proto index {proto_idx} out of range")
                return
            if name_idx >= self.string_ids_size:
                self._fail(f"method {i} name index {name_idx} out of range")
                return
        # class_defs.
        for i in range(self.class_defs_size):
            (class_idx, _access, super_idx, interfaces_off, source_idx,
             _ann_off, class_data_off, _static_off) = struct.unpack_from(
                "<IIIIIIII", _buf, self.class_defs_off + i * 32)
            if class_idx >= self.type_ids_size:
                self._fail(f"class_def {i} class type index {class_idx} out of range")
                return
            desc = self._type_desc(class_idx)
            self.class_descriptors.add(desc)
            if super_idx != NO_INDEX and super_idx >= self.type_ids_size:
                self._fail(f"{desc} superclass type index {super_idx} out of range")
                return
            if source_idx != NO_INDEX and source_idx >= self.string_ids_size:
                self._fail(f"{desc} source_file string index {source_idx} out of range")
                return
            if interfaces_off:
                self._check_type_list(interfaces_off, f"{desc} interfaces")
            if class_data_off:
                self._check_class_data(class_data_off, desc)

    def _check_type_list(self, off, what):
        if off < HEADER_SIZE or off + 4 > (len(self.full) if self._version >= 41 else len(self.data)):
            self._fail(f"{what} list out of bounds")
            return
        count = self._u32(off)
        if off + 4 + count * 2 > (len(self.full) if self._version >= 41 else len(self.data)):
            self._fail(f"{what} list out of bounds")
            return
        for j in range(count):
            if self._u16(off + 4 + j * 2) >= self.type_ids_size:
                self._fail(f"{what} entry {j} type index out of range")
                return

    def _check_class_data(self, off, desc):
        d = self.full if self._version >= 41 else self.data
        if off < HEADER_SIZE or off >= len(d):
            self._fail(f"{desc} class_data out of bounds")
            return
        pos = off
        static_fields, pos = _uleb128(d, pos, len(d))
        instance_fields, pos = _uleb128(d, pos, len(d))
        direct_methods, pos = _uleb128(d, pos, len(d))
        virtual_methods, pos = _uleb128(d, pos, len(d))
        # Static and instance field lists are separate diff sequences.
        for count in (static_fields, instance_fields):
            field_idx = 0
            for _ in range(count):
                delta, pos = _uleb128(d, pos, len(d))
                field_idx += delta
                if field_idx >= self.field_ids_size:
                    self._fail(f"{desc} class_data field index {field_idx} out of range")
                    return
                _, pos = _uleb128(d, pos, len(d))  # access flags
        for count in (direct_methods, virtual_methods):
            method_idx = 0
            for _ in range(count):
                delta, pos = _uleb128(d, pos, len(d))
                method_idx += delta
                if method_idx >= self.method_ids_size:
                    self._fail(f"{desc} class_data method index {method_idx} out of range")
                    return
                _, pos = _uleb128(d, pos, len(d))  # access flags
                code_off, pos = _uleb128(d, pos, len(d))
                if code_off:
                    self._check_code(code_off, desc, method_idx)

    def _check_code(self, code_off, desc, method_idx):
        d = self.full if self._version >= 41 else self.data
        if code_off < HEADER_SIZE or code_off + 16 > len(d):
            self._fail(f"{desc} code item at {code_off} out of bounds")
            return
        _regs, _ins, _outs, tries_size, _debug_off, insns_size = struct.unpack_from(
            "<HHHHII", d, code_off)
        insns_off = code_off + 16
        insns_end = insns_off + insns_size * 2
        if insns_end > len(d):
            self._fail(f"{desc} instructions out of bounds at {code_off}")
            return
        sig = None

        def method():
            nonlocal sig
            if sig is None:
                sig = self._method_sig(method_idx)
            return sig

        # Instruction stream: decode widths, flag an orphan move-result
        # (0x0A..0x0C) whose predecessor is not invoke-* (0x6E..0x78),
        # invoke-polymorphic/custom (0xFA..0xFD), or filled-new-array
        # (0x24/0x25).
        units = struct.unpack_from(f"<{insns_size}H", d, insns_off) if insns_size else ()
        pos = 0
        prev_op = None
        while pos < insns_size:
            try:
                width = _insn_width(units, pos)
            except ValueError as exc:
                self._fail(f"{method()}: {exc}")
                return
            if pos + width > insns_size:
                self._fail(f"{method()}: instruction at code unit {pos} runs past the code item")
                return
            op = units[pos] & 0xFF
            if op in (0x0A, 0x0B, 0x0C):
                if prev_op is None or not (0x6E <= prev_op <= 0x78 or 0xFA <= prev_op <= 0xFD or prev_op in (0x24, 0x25)):
                    prev_name = "nothing" if prev_op is None else f"opcode {prev_op:#x}"
                    self._fail(f"{method()} move-result at code unit {pos} after {prev_name}")
                    return
            prev_op = op if units[pos] not in (0x0100, 0x0200, 0x0300) else 0x100 + op
            pos += width
        # Try items sit after the instructions, padded to a 4-byte boundary.
        if tries_size:
            tries_off = insns_end + (2 if insns_size & 1 else 0)
            if tries_off + tries_size * 8 > len(d):
                self._fail(f"{method()}: try_items out of bounds at {code_off}")
                return
            for t in range(tries_size):
                start_addr, insn_count, handler_off = struct.unpack_from(
                    "<IHH", d, tries_off + t * 8)
                if insn_count == 0:
                    self._fail(f"{method()} empty try range {start_addr:#x}")
                if start_addr + insn_count > insns_size:
                    self._fail(f"{method()} try range {start_addr:#x}..{start_addr + insn_count:#x} "
                               f"past insns_size {insns_size}")
                    return
                # handler_off counts from the start of the encoded catch
                # handler list (right after the try items) to this item's
                # encoded_catch_handler.
                handler_list_off = tries_off + tries_size * 8
                if not (handler_list_off <= handler_list_off + handler_off < len(d)):
                    self._fail(f"{method()} try handler offset {handler_off} out of bounds")
                    return


def parse_dex(data):
    """Split a dex file (or 041 container) into sections and parse each.

    Returns (sections, errors): sections are DexSection objects, errors are
    container-level structural problems (bad/truncated section headers).
    """
    sections, errors = [], []
    head = 0
    if not data:
        return sections, ["empty dex"]
    while head < len(data):
        if head + 112 > len(data):
            errors.append(f"truncated section header at {head}")
            break
        magic = data[head:head + 8]
        if magic[:4] != b"dex\n" or magic[7:8] != b"\x00" or not magic[4:7].isdigit():
            errors.append(f"bad dex magic at section offset {head}")
            break
        size = struct.unpack_from("<I", data, head + 32)[0]
        if size < HEADER_SIZE or head + size > len(data):
            errors.append(f"section at {head} has size {size} outside the file")
            break
        sections.append(DexSection(data, head, size))
        head += size
    return sections, errors


def check_dex_bytes(data):
    """(class_descriptors, problems) for one .dex entry's bytes."""
    sections, errors = parse_dex(data)
    classes = set()
    problems = list(errors)
    for sec in sections:
        classes |= sec.class_descriptors
        problems.extend(sec.errors)
    return classes, problems


def check_jar(jar, expect_classes=()):
    """Problems (strings) in one jar; [] means it passed every check."""
    bad = []
    base = os.path.basename(jar)
    try:
        classes = set()
        with zipfile.ZipFile(jar) as z:
            names = [n for n in z.namelist() if re.fullmatch(r"classes\d*\.dex", n)]
            if not names:
                return [f"{base}: no classes*.dex entries"]
            for name in names:
                found, problems = check_dex_bytes(z.read(name))
                classes |= found
                bad.extend(f"{base}:{name}: {p}" for p in problems)
        for desc in expect_classes:
            if desc not in classes:
                bad.append(f"{base}: missing expected class {desc}")
    except (OSError, EOFError, zipfile.BadZipFile, zlib.error) as exc:
        bad.append(f"{base}: {exc}")
    return bad


def _find_dexdump():
    sdk = os.environ.get("ANDROID_HOME") or os.environ.get("ANDROID_SDK_ROOT") or "/opt/android-sdk"
    found = sorted(glob.glob(os.path.join(sdk, "build-tools", "*", "dexdump*")))
    return found[-1] if found else None


def check_jar_dexdump(jar, dexdump, expect_classes=()):
    """Legacy path: dexdump per dex + regex (kept for --dexdump parity)."""
    bad = []
    base = os.path.basename(jar)
    classes = set()
    try:
        with tempfile.TemporaryDirectory() as tmp, zipfile.ZipFile(jar) as z:
            names = [n for n in z.namelist() if re.fullmatch(r"classes\d*\.dex", n)]
            if not names:
                return [f"{base}: no classes*.dex entries"]
            for name in names:
                z.extract(name, tmp)
                dex_path = os.path.join(tmp, name)
                if os.name == "posix" and dexdump.lower().endswith(".exe"):
                    dex_path = subprocess.check_output(["wslpath", "-w", dex_path], text=True).strip()
                proc = subprocess.run([dexdump, "-d", dex_path], capture_output=True)
                if proc.returncode != 0:
                    err = proc.stderr.decode("utf-8", "replace").strip()
                    out_err = proc.stdout.decode("utf-8", "replace").strip()
                    msg = f"{base}:{name}: dexdump failed (rc={proc.returncode}): {err or out_err}"
                    print(msg, file=sys.stderr)
                    bad.append(msg)
                    continue
                out = proc.stdout.decode("utf-8", "replace")
                classes.update(re.findall(r"^  Class descriptor  : '([^']+)'", out, re.M))
                method = None
                prev = None
                for line in out.splitlines():
                    m = re.search(r"\|\[[0-9a-f]+\] (\S+)$", line)
                    if m:
                        method = m.group(1)
                        prev = None
                        continue
                    m = re.search(r"\|([0-9a-f]{4}): (\S+)", line)
                    if m:
                        op = m.group(2)
                        if op.startswith("move-result") and not (prev or "").startswith(("invoke-", "filled-new-array")):
                            bad.append(f"{base}:{name}: {method} {op} at 0x{m.group(1)} after {prev or 'nothing'}")
                        prev = op
                        continue
                    m = re.match(r"\s+0x([0-9a-f]{4}) - 0x([0-9a-f]{4})\s*$", line)
                    if m and m.group(1) == m.group(2):
                        bad.append(f"{base}:{name}: {method} empty try range 0x{m.group(1)}")
        for desc in expect_classes:
            if desc not in classes:
                bad.append(f"{base}: missing expected class {desc}")
    except (OSError, EOFError, zipfile.BadZipFile, zlib.error, subprocess.CalledProcessError) as exc:
        bad.append(f"{base}: {exc}")
    return bad


def main(argv):
    use_dexdump = False
    expect = []
    jars = []
    i = 0
    while i < len(argv):
        arg = argv[i]
        if arg == "--dexdump":
            use_dexdump = True
        elif arg == "--expect-class":
            i += 1
            if i >= len(argv):
                sys.exit(__doc__)
            expect.append(argv[i])
        elif arg.startswith("--expect-class="):
            expect.append(arg.split("=", 1)[1])
        elif arg == "--":
            jars.extend(argv[i + 1:])
            break
        else:
            jars.append(arg)
        i += 1
    if not jars:
        sys.exit(__doc__)
    dexdump = None
    if use_dexdump:
        dexdump = _find_dexdump()
        if not dexdump:
            sdk = os.environ.get("ANDROID_HOME") or os.environ.get("ANDROID_SDK_ROOT") or "/opt/android-sdk"
            sys.exit(f"check-dex: dexdump not found under {sdk}")
    bad = []
    for jar in jars:
        if use_dexdump:
            bad.extend(check_jar_dexdump(jar, dexdump, expect))
        else:
            bad.extend(check_jar(jar, expect))
    for b in bad:
        print(b)
    print(f"{len(bad)} empty try ranges or orphan move-results", file=sys.stderr)
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
