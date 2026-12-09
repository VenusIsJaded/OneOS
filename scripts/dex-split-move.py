#!/usr/bin/env python3
"""Move one untouched package out of a dex folder that apktool cannot write (past 65536 method references).

A decoded jar's patchers can fill a dex with members of their own (the Android 18 preview's framework.jar:
guest_secims_members.py's Samsung IMS stand-ins in smali_classes3 and smali_classes4) where no OneOS class can be
moved out. The classes of one jar's dex files share one class loader, so a package may sit in any of them. This
moves the largest package directory (two or three levels, up to 1500 classes) of <full> in which no file was
changed by a patcher to the same path under <own>, and prints it.
Exits 1 when there is none.

How "changed" is decided (newest first):

- ``--manifest <file>``: the file lists root-relative paths a patcher changed,
  one per line (a changed file, a changed package directory, or a whole
  ``smali*`` dex folder). A package is untouched when no manifest entry is
  the package, inside it, above it, or its whole dex folder. Build scripts
  write the manifest with the snapshot/diff modes below, taken either side
  of the patcher chain, so the decision no longer depends on file mtimes
  (the old ``sleep 1; touch`` marker raced same-second writes).
- positional ``<marker file>`` (legacy): unmodified files are those not newer
  than the marker. Kept for callers that still pass one.

Snapshot modes (used by make-overlays.sh and patch-framework-camera.sh):

    dex-split-move.py snapshot <decoded dir> <snapshot file>
    dex-split-move.py diff <decoded dir> <snapshot file> <manifest file>

The snapshot is a sorted ``relpath<TAB>mtime_ns<TAB>size`` listing of every
file; diff writes the paths created, deleted or changed since it was taken
into the manifest file (root-relative, ``/`` separated).

Usage:
    dex-split-move.py <decoded jar dir> <full folder> <own folder> <marker file>
    dex-split-move.py <decoded jar dir> <full folder> <own folder> --manifest <manifest file>
    dex-split-move.py snapshot <decoded jar dir> <snapshot file>
    dex-split-move.py diff <decoded jar dir> <snapshot file> <manifest file>
"""
import os
import sys


def _posix(rel):
    return rel.replace(os.sep, "/")


def _snapshot(root):
    out = {}
    for dirpath, _dirnames, filenames in os.walk(root):
        for name in filenames:
            path = os.path.join(dirpath, name)
            try:
                st = os.stat(path)
            except OSError:
                continue
            out[_posix(os.path.relpath(path, root))] = (st.st_mtime_ns, st.st_size)
    return out


def snapshot(root, snap_path):
    rows = _snapshot(root)
    with open(snap_path, "w") as f:
        for rel in sorted(rows):
            mtime_ns, size = rows[rel]
            f.write(f"{rel}\t{mtime_ns}\t{size}\n")


def diff(root, snap_path, manifest_path):
    before = {}
    with open(snap_path) as f:
        for line in f:
            parts = line.rstrip("\n").split("\t")
            if len(parts) == 3:
                before[parts[0]] = (int(parts[1]), int(parts[2]))
    now = _snapshot(root)
    changed = sorted(
        rel for rel in set(before) | set(now) if before.get(rel) != now.get(rel))
    with open(manifest_path, "w") as f:
        for rel in changed:
            f.write(rel + "\n")
    return changed


def _touched_by_manifest(candidate, entries):
    """candidate: 'smali_classes2/com/foo' (posix). entries: manifest lines."""
    for entry in entries:
        e = entry.strip().strip("/")
        if not e or e.startswith("#"):
            continue
        e = _posix(e)
        if e == candidate or candidate.startswith(e + "/") or e.startswith(candidate + "/"):
            return True
    return False


def _is_untouched_manifest(root, full, rel, entries):
    candidate = f"{full}/{_posix(rel)}"
    return not _touched_by_manifest(candidate, entries)


def main(root, full, own, marker=None, manifest=None):
    entries = None
    since = None
    if manifest is not None:
        with open(manifest) as f:
            entries = [line.strip() for line in f if line.strip()]
    else:
        since = os.path.getmtime(marker)
    base = os.path.join(root, full)
    best = None
    for dirpath, dirnames, filenames in os.walk(base):
        rel = os.path.relpath(dirpath, base)
        depth = 0 if rel == "." else rel.count(os.sep) + 1
        if depth not in (2, 3):
            continue
        files = [os.path.join(d, f) for d, _, fs in os.walk(dirpath) for f in fs if f.endswith(".smali")]
        if not files or len(files) > 1500 or os.path.exists(os.path.join(root, own, rel)):
            continue
        if entries is not None:
            if not _is_untouched_manifest(root, full, rel, entries):
                continue
        elif any(os.path.getmtime(f) > since for f in files):
            continue
        if best is None or len(files) > best[1]:
            best = (rel, len(files))
    if best is None:
        sys.exit(f"dex-split-move: no untouched package to move out of {full}")
    src, dst = os.path.join(base, best[0]), os.path.join(root, own, best[0])
    os.makedirs(os.path.dirname(dst), exist_ok=True)
    os.rename(src, dst)
    print(f"{best[0]} ({best[1]} classes)")


if __name__ == "__main__":
    args = sys.argv[1:]
    if args[:1] == ["snapshot"] and len(args) == 3:
        snapshot(args[1], args[2])
    elif args[:1] == ["diff"] and len(args) == 4:
        diff(args[1], args[2], args[3])
    elif len(args) == 5 and args[3] == "--manifest":
        main(args[0], args[1], args[2], manifest=args[4])
    elif len(args) == 4:
        main(*args)
    else:
        sys.exit(__doc__)
