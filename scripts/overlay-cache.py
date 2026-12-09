#!/usr/bin/env python3
"""Content-addressed cache for make-overlays.sh's expensive jars.

Two entry kinds, both keyed by a SHA-256 over every input byte that can
change the result, so any input change is a miss (correctness over hit rate):

- ``decoded``: a decoded smali tree (tar), keyed by the jar bytes + apktool
  jar bytes (decoding is a pure function of those two);
- ``jar``: a final patched jar, keyed by the jar bytes + apktool bytes +
  every patcher/helper/table file that applied to it (in applied order) +
  the key flags (execution mode, feature env switches, Python version).

Entries live under the cache dir as ``<kind>/<key>/{payload,manifest.json}``.
The manifest records name, kind, key and the SHA-256 of every input hashed,
for auditing why an entry exists. Stores are write-to-tempdir + rename, and
the content is addressed by its inputs, so a racing builder storing the same
key produces an equivalent entry (first one wins).

Usage:
    overlay-cache.py key --name N --jar J --apktool A [--input F]...
        [--flag K=V]... [--with-python] [--manifest-out F]
    overlay-cache.py key-from-spec --name N --jar J --apktool A --spec F
        [--input F]... [--flag K=V]... [--with-python] [--manifest-out F]
    overlay-cache.py get --cache-dir D --kind jar|decoded --key K --dest P
    overlay-cache.py put --cache-dir D --kind jar|decoded --key K --src P
        [--manifest F]
    overlay-cache.py get-tree --cache-dir D --key K --dest-dir P
    overlay-cache.py put-tree --cache-dir D --key K --src-dir P [--manifest F]

``get``/``get-tree`` exit 1 on a miss (or any cache error: callers treat the
cache as an optimisation and fall back to rebuilding). ``put`` exits 1 on
error; callers warn and continue.
"""
import argparse
import hashlib
import json
import os
import shutil
import sys
import tarfile
import tempfile

DOMAIN = b"oneos-overlay-cache-v1\0"


def _sha256_file(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def compute_key(name, jar, apktool, inputs, flags, with_python=False):
    """(key, manifest dict). Inputs are hashed in the order given."""
    rows = []

    def add(label, path):
        digest = _sha256_file(path)
        rows.append({"label": label, "path": os.path.basename(path), "sha256": digest})
        return digest

    h = hashlib.sha256()
    h.update(DOMAIN)
    h.update(name.encode() + b"\0")
    for label, path in (("jar", jar), ("apktool", apktool)):
        digest = add(label, path)
        h.update(label.encode() + b"\0" + digest.encode() + b"\0")
    for path in inputs:
        digest = add("input", path)
        h.update(b"input\0" + digest.encode() + b"\0")
    if with_python:
        py = f"{sys.implementation.name}-{sys.version_info.major}.{sys.version_info.minor}"
        h.update(b"python\0" + py.encode() + b"\0")
    else:
        py = None
    flag_rows = []
    for kv in sorted(flags):
        h.update(b"flag\0" + kv.encode() + b"\0")
        flag_rows.append(kv)
    manifest = {"name": name, "key": h.hexdigest(), "python": py,
                "flags": flag_rows, "inputs": rows}
    return h.hexdigest(), manifest


def inputs_from_spec(spec_path):
    """Patcher paths plus every later field that is an existing file.

    Order is first appearance in the spec (the order patchers apply in);
    repeats collapse (the same file's bytes hash the same). The decoded-tree
    root argument is a directory and drops out.
    """
    seen = []
    with open(spec_path) as f:
        for line in f:
            fields = line.rstrip("\n").split("\t")
            if not fields or not fields[0].strip() or fields[0].startswith("#"):
                continue
            for field in fields:
                # Fields are patcher arguments as the shell passed them; some
                # patchers take ``90000=<table>`` (guest_oemnetd_abi.py), so a
                # ``key=path`` field's path half is an input too.
                candidates = [field]
                if "=" in field:
                    candidates.append(field.split("=", 1)[1])
                for candidate in candidates:
                    if candidate and os.path.isfile(candidate) and candidate not in seen:
                        seen.append(candidate)
    return seen


def _entry_dir(cache_dir, kind, key):
    return os.path.join(cache_dir, kind, key)


def cmd_get(args):
    entry = _entry_dir(args.cache_dir, args.kind, args.key)
    payload = os.path.join(entry, "payload")
    if not os.path.isfile(payload):
        return 1
    dest_dir = os.path.dirname(os.path.abspath(args.dest))
    os.makedirs(dest_dir, exist_ok=True)
    # Copy via a temp file in the dest dir so a crash cannot leave a torn jar.
    fd, tmp = tempfile.mkstemp(dir=dest_dir)
    try:
        with os.fdopen(fd, "wb") as out, open(payload, "rb") as inp:
            shutil.copyfileobj(inp, out, 1 << 20)
        os.replace(tmp, args.dest)
    except BaseException:
        if os.path.exists(tmp):
            os.unlink(tmp)
        raise
    return 0


def cmd_put(args):
    entry = _entry_dir(args.cache_dir, args.kind, args.key)
    os.makedirs(os.path.dirname(entry), exist_ok=True)
    tmpdir = tempfile.mkdtemp(dir=os.path.dirname(entry), prefix=".tmp-")
    try:
        shutil.copyfile(args.src, os.path.join(tmpdir, "payload"))
        if args.manifest and os.path.isfile(args.manifest):
            shutil.copyfile(args.manifest, os.path.join(tmpdir, "manifest.json"))
        else:
            with open(os.path.join(tmpdir, "manifest.json"), "w") as f:
                json.dump({"name": args.key, "kind": args.kind, "key": args.key}, f)
        if os.path.exists(entry):
            shutil.rmtree(tmpdir)
        else:
            os.rename(tmpdir, entry)
    except BaseException:
        if os.path.isdir(tmpdir):
            shutil.rmtree(tmpdir, ignore_errors=True)
        raise
    return 0


def cmd_get_tree(args):
    entry = _entry_dir(args.cache_dir, "decoded", args.key)
    payload = os.path.join(entry, "payload")
    if not os.path.isfile(payload):
        return 1
    dest = args.dest_dir
    if os.path.exists(dest):
        shutil.rmtree(dest)
    os.makedirs(dest)
    try:
        with tarfile.open(payload) as tf:
            try:
                tf.extractall(dest, filter="data")
            except TypeError:  # older Python without filter=
                tf.extractall(dest)
    except BaseException:
        shutil.rmtree(dest, ignore_errors=True)
        raise
    return 0


def cmd_put_tree(args):
    archive_fd, archive = tempfile.mkstemp(suffix=".tar")
    try:
        with os.fdopen(archive_fd, "wb") as raw, tarfile.open(fileobj=raw, mode="w") as tf:
            tf.add(args.src_dir, arcname=".")
        return cmd_put(argparse.Namespace(
            cache_dir=args.cache_dir, kind="decoded", key=args.key,
            src=archive, manifest=args.manifest))
    finally:
        if os.path.exists(archive):
            os.unlink(archive)


def main(argv):
    p = argparse.ArgumentParser(description=__doc__)
    sub = p.add_subparsers(dest="cmd", required=True)

    for name in ("key", "key-from-spec"):
        sp = sub.add_parser(name)
        sp.add_argument("--name", required=True)
        sp.add_argument("--jar", required=True)
        sp.add_argument("--apktool", required=True)
        sp.add_argument("--input", action="append", default=[])
        sp.add_argument("--flag", action="append", default=[])
        sp.add_argument("--with-python", action="store_true")
        sp.add_argument("--manifest-out")
        if name == "key-from-spec":
            sp.add_argument("--spec", required=True)

    sp = sub.add_parser("get")
    sp.add_argument("--cache-dir", required=True)
    sp.add_argument("--kind", choices=["jar", "decoded"], required=True)
    sp.add_argument("--key", required=True)
    sp.add_argument("--dest", required=True)

    sp = sub.add_parser("put")
    sp.add_argument("--cache-dir", required=True)
    sp.add_argument("--kind", choices=["jar", "decoded"], required=True)
    sp.add_argument("--key", required=True)
    sp.add_argument("--src", required=True)
    sp.add_argument("--manifest")

    sp = sub.add_parser("get-tree")
    sp.add_argument("--cache-dir", required=True)
    sp.add_argument("--key", required=True)
    sp.add_argument("--dest-dir", required=True)

    sp = sub.add_parser("put-tree")
    sp.add_argument("--cache-dir", required=True)
    sp.add_argument("--key", required=True)
    sp.add_argument("--src-dir", required=True)
    sp.add_argument("--manifest")

    args = p.parse_args(argv)
    if args.cmd in ("key", "key-from-spec"):
        inputs = list(args.input)
        if args.cmd == "key-from-spec":
            for path in inputs_from_spec(args.spec):
                if path not in inputs:
                    inputs.append(path)
        key, manifest = compute_key(args.name, args.jar, args.apktool, inputs,
                                      args.flag, args.with_python)
        if args.manifest_out:
            with open(args.manifest_out, "w") as f:
                json.dump(manifest, f, indent=1, sort_keys=True)
        print(key)
        return 0
    try:
        return {
            "get": cmd_get, "put": cmd_put,
            "get-tree": cmd_get_tree, "put-tree": cmd_put_tree,
        }[args.cmd](args)
    except (OSError, tarfile.TarError) as exc:
        print(f"overlay-cache: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
