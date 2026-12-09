#!/usr/bin/env python3
"""dex-split-move.py: snapshot/diff manifest mode and the legacy mtime mode.

A decoded tree with two packages in the full dex: the snapshot is taken, the
smaller one is "patched" (rewritten), and the split must move only the
untouched one. The legacy marker mode is exercised too, and a manifest that
touches everything must refuse (fail closed, like the real build).
"""
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
TOOL = ROOT / "scripts/dex-split-move.py"


def run(*args):
    return subprocess.run([sys.executable, "-I", str(TOOL), *args],
                          capture_output=True, text=True)


def make_tree(root):
    # smali_classes2/com/example/aaa (2 classes, will be patched) and
    # smali_classes2/com/example/bbb (3 classes, untouched, must move).
    for pkg, count in (("aaa", 2), ("bbb", 3)):
        d = root / "smali_classes2/com/example" / pkg
        d.mkdir(parents=True)
        for i in range(count):
            (d / f"C{i}.smali").write_text(f".class L{i};\n")
    (root / "smali_classes2/com/example/aaa/C0.smali").write_text(".class patched;\n")


class SplitMoveTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name) / "decoded"
        make_tree(self.root)

    def tearDown(self):
        self.tmp.cleanup()

    def test_manifest_mode_moves_only_untouched_package(self):
        snap = Path(self.tmp.name) / "snap"
        manifest = Path(self.tmp.name) / "changed.txt"
        # Patch aaa AFTER make_tree rewrote it once: snapshot first on a
        # pristine copy is what the build does, so rebuild then patch.
        self.assertEqual(run("snapshot", str(self.root), str(snap)).returncode, 0)
        (self.root / "smali_classes2/com/example/aaa/C1.smali").write_text(".class new;\n")
        (self.root / "smali_classes2/com/example/aaa/New.smali").write_text(".class n;\n")
        self.assertEqual(run("diff", str(self.root), str(snap), str(manifest)).returncode, 0)
        entries = manifest.read_text().splitlines()
        self.assertIn("smali_classes2/com/example/aaa/C1.smali", entries)
        self.assertIn("smali_classes2/com/example/aaa/New.smali", entries)
        self.assertFalse(any("/bbb/" in e for e in entries), entries)

        (self.root / "smali_classes9").mkdir()
        r = run(str(self.root), "smali_classes2", "smali_classes9",
                "--manifest", str(manifest))
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("com/example/bbb (3 classes)", r.stdout)
        self.assertTrue((self.root / "smali_classes9/com/example/bbb/C0.smali").is_file())
        self.assertFalse((self.root / "smali_classes2/com/example/bbb").exists())

    def test_manifest_whole_dex_folder_touches_everything(self):
        manifest = Path(self.tmp.name) / "changed.txt"
        manifest.write_text("smali_classes2\n")
        (self.root / "smali_classes9").mkdir()
        r = run(str(self.root), "smali_classes2", "smali_classes9",
                "--manifest", str(manifest))
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("no untouched package", r.stderr)

    def test_manifest_package_dir_entry(self):
        manifest = Path(self.tmp.name) / "changed.txt"
        manifest.write_text("smali_classes2/com/example/bbb\n")
        (self.root / "smali_classes9").mkdir()
        r = run(str(self.root), "smali_classes2", "smali_classes9",
                "--manifest", str(manifest))
        self.assertEqual(r.returncode, 0, r.stderr)
        # bbb is "touched" by the manifest, so aaa (smaller) moves instead.
        self.assertTrue((self.root / "smali_classes9/com/example/aaa/C0.smali").is_file())

    def test_legacy_marker_mode_still_works(self):
        import os
        import time
        marker = Path(self.tmp.name) / "marker"
        marker.write_text("")
        old = time.time() - 100
        os.utime(marker, (old, old))
        for f in (self.root / "smali_classes2/com/example/bbb").glob("*.smali"):
            os.utime(f, (old, old))
        (self.root / "smali_classes9").mkdir()
        r = run(str(self.root), "smali_classes2", "smali_classes9", str(marker))
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertTrue((self.root / "smali_classes9/com/example/bbb/C0.smali").is_file())


if __name__ == "__main__":
    unittest.main()
