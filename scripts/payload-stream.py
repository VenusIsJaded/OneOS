#!/usr/bin/env python3
"""Extract partitions from the payload.bin of a full A/B OTA zip on a web server, without the zip.

A full OTA stores payload.bin uncompressed in the zip, and each partition's data is a run of
operations at known offsets in it. This reads the zip's central directory and the payload
manifest with HTTP range requests, then hands MysticGSI's own payload extractor
(mysticgsi/tools/extractor/formats/payload.py) a file object that fetches the byte ranges it
reads, so only the partitions asked for are downloaded (vivo's CN OTA: 13 GB zip, about 9 GB
for system, system_ext, product, odm and vendor). The server must answer Range requests.

Usage: mysticgsi/.venv/bin/python scripts/payload-stream.py <ota zip url> <out dir> <partition>[,<partition>...]
(MysticGSI's venv: its package needs protobuf and lz4.)
Writes <out dir>/<partition>.img and prints each partition's name and size.
"""
import importlib
import os
from pathlib import Path
import re
import struct
import sys
import tempfile
import time
import urllib.request

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
CHUNK = 32 << 20


def fetch(url, start, end, tries=6, *, size=None):
    """Bytes start..end (inclusive) of url, retried with back-off."""
    if not 0 <= start <= end or (size is not None and end >= size):
        raise ValueError(f"invalid byte range: {start}-{end}")
    length = end - start + 1
    for n in range(tries):
        try:
            req = urllib.request.Request(url, headers={"Range": f"bytes={start}-{end}"})
            with urllib.request.urlopen(req, timeout=120) as r:
                if r.status != 206:
                    raise IOError(f"HTTP {r.status} for a range request")
                reported = r.headers.get("Content-Range", "")
                match = re.fullmatch(r"bytes (\d+)-(\d+)/(\d+|\*)", reported)
                if (not match or tuple(map(int, match.groups()[:2])) != (start, end)
                        or (size is not None and match[3] != str(size))):
                    raise IOError(f"unexpected Content-Range: {reported!r}")
                # Do not let a broken response allocate an unbounded buffer.
                data = r.read(length + 1)
            if len(data) != length:
                raise IOError(f"range body has {len(data)} bytes, expected {length}")
            return data
        except Exception as e:  # network errors: retry
            if n == tries - 1:
                raise
            print(f"range {start}-{end}: {e}; retrying", file=sys.stderr)
            time.sleep(2 ** n)


def remote_size(url):
    req = urllib.request.Request(url, method="HEAD")
    with urllib.request.urlopen(req, timeout=60) as r:
        return int(r.headers["Content-Length"])


class HttpFile:
    """Read-only, seekable view of a remote file, read ahead in CHUNK pieces."""

    def __init__(self, url, size):
        self.url, self.size, self.pos = url, size, 0
        self.buf_start, self.buf = 0, b""
        self.fetched = 0

    def seek(self, off, whence=0):
        if whence not in (0, 1, 2):
            raise ValueError(f"invalid seek origin: {whence}")
        pos = (0, self.pos, self.size)[whence] + off
        if pos < 0:
            raise ValueError("negative seek position")
        self.pos = pos
        return pos

    def tell(self):
        return self.pos

    def read(self, n=-1):
        if n < 0:
            n = self.size - self.pos
        n = max(0, min(n, self.size - self.pos))
        if not n:
            return b""
        if not (self.buf_start <= self.pos < self.buf_start + len(self.buf)):
            end = min(self.size, self.pos + max(n, CHUNK)) - 1
            self.buf = fetch(self.url, self.pos, end, size=self.size)
            self.buf_start = self.pos
            self.fetched += len(self.buf)
        offset = self.pos - self.buf_start
        take = min(n, len(self.buf) - offset)
        data = self.buf[offset:offset + take]
        self.pos += take
        # Cache hits and single-range reads return directly. Only a read
        # straddling the buffer boundary needs to join two slices.
        return data if take == n else data + self.read(n - take)

    def close(self):
        pass

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


def payload_offset(url, size):
    """Where payload.bin's data starts in the zip (it must be stored, not deflated)."""
    tail = fetch(url, max(0, size - (1 << 20)), size - 1, size=size)
    base = size - len(tail)
    e = tail.rfind(b"PK\x05\x06")
    cd_size, cd_off = struct.unpack_from("<II", tail, e + 12)
    loc = tail.rfind(b"PK\x06\x07")
    if loc >= 0:
        z64 = struct.unpack_from("<Q", tail, loc + 8)[0]
        cd_size, cd_off = struct.unpack_from("<QQ", tail, z64 - base + 40)
    p = cd_off - base
    while tail[p:p + 4] == b"PK\x01\x02":
        comp, _, _, _, csz, usz, nl, el, cl = struct.unpack_from("<HHHIIIHHH", tail, p + 10)
        lho = struct.unpack_from("<I", tail, p + 42)[0]
        name = tail[p + 46:p + 46 + nl].decode(errors="replace")
        ex = tail[p + 46 + nl:p + 46 + nl + el]
        q = 0
        while q + 4 <= len(ex):
            hid, hsz = struct.unpack_from("<HH", ex, q)
            if hid == 1:
                r = q + 4
                for flag in ("u", "c", "o"):
                    big = {"u": usz, "c": csz, "o": lho}[flag] == 0xFFFFFFFF
                    if big:
                        v = struct.unpack_from("<Q", ex, r)[0]
                        r += 8
                        if flag == "u":
                            usz = v
                        elif flag == "c":
                            csz = v
                        else:
                            lho = v
            q += 4 + hsz
        if name == "payload.bin":
            if comp != 0:
                sys.exit("payload.bin is compressed in the zip: download the zip instead")
            # The EOCD read already has the local header for a small archive
            # (or if the stored member starts near the central directory).
            i = lho - base
            head = tail[i:i + 30] if 0 <= i <= len(tail) - 30 else fetch(url, lho, lho + 29, size=size)
            hnl, hel = struct.unpack_from("<HH", head, 26)
            return lho + 30 + hnl + hel
        p += 46 + nl + el + cl
    sys.exit("no payload.bin in the zip")


def extract_images(payload, out_dir, parts, offset):
    """Complete every requested extraction before replacing any existing image."""
    if not parts or any(not re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_.-]*", p) for p in parts):
        raise ValueError("invalid partition name")
    dest = Path(out_dir).resolve()
    dest.mkdir(parents=True, exist_ok=True)
    # Use the destination volume: images can be many GB, and os.replace must
    # not fall back to a cross-filesystem copy that exposes partial outputs.
    with tempfile.TemporaryDirectory(prefix=".payload-", dir=dest) as tmp:
        done = payload.extract_payload("remote", tmp, parts, logger=lambda m: print(m, file=sys.stderr), offset=offset)
        reported = {Path(p).resolve() for p in done}
        ready = []
        for partition in sorted(parts):
            image = Path(tmp) / f"{partition}.img"
            if image not in reported or image.is_symlink() or not image.is_file() or image.stat().st_size == 0:
                raise ValueError(f"missing or incomplete partition: {partition}")
            target = dest / image.name
            if target.is_dir():
                raise ValueError(f"output path is a directory: {target}")
            ready.append((image, target))
        for image, target in ready:
            os.replace(image, target)
    return [target for _, target in ready]


def main():
    if len(sys.argv) != 4:
        sys.exit(__doc__)
    url, out_dir, parts = sys.argv[1], sys.argv[2], set(sys.argv[3].split(","))
    sys.path.insert(0, os.path.join(ROOT, "mysticgsi"))
    payload = importlib.import_module("tools.extractor.formats.payload")
    if payload.pb is None:
        sys.exit("MysticGSI's payload extractor has no protobuf module (pip install protobuf)")
    size = remote_size(url)
    off = payload_offset(url, size)
    http = HttpFile(url, size)
    # The extractor opens its payload by path; give it the remote file instead.
    import builtins
    payload.open = lambda path, mode="r", *a, **k: http if path == "remote" else builtins.open(path, mode, *a, **k)
    # Its check opens the path as a local file: check the magic on the remote one.
    def remote_is_payload(path, offset=0):
        http.seek(offset)
        return http.read(4) == payload.PAYLOAD_MAGIC
    payload.is_payload = remote_is_payload
    t0 = time.time()
    try:
        done = extract_images(payload, out_dir, parts, off)
    except (ValueError, OSError) as e:
        sys.exit(str(e))
    for p in done:
        print(p, p.stat().st_size)
    print(f"downloaded {http.fetched / 1e9:.2f} GB in {time.time() - t0:.0f} s", file=sys.stderr)


if __name__ == "__main__":
    main()
