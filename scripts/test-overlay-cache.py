#!/usr/bin/env python3
"""overlay-cache.py: key sensitivity (any input byte change misses) + roundtrips."""
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
TOOL = ROOT / "scripts/overlay-cache.py"


def run(*args):
    return subprocess.run([sys.executable, "-I", str(TOOL), *args],
                          capture_output=True, text=True)


class CacheTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)
        self.jar = self.dir / "services.jar"
        self.jar.write_bytes(b"jar-bytes-v1")
        self.apktool = self.dir / "apktool.jar"
        self.apktool.write_bytes(b"apktool-v1")
        self.patcher = self.dir / "p1.py"
        self.patcher.write_text("def main(root): pass\n")
        self.cache = self.dir / "cache"

    def tearDown(self):
        self.tmp.cleanup()

    def key(self, *extra):
        manifest = self.dir / "manifest.json"
        r = run("key", "--name", "services", "--jar", str(self.jar),
                "--apktool", str(self.apktool), "--input", str(self.patcher),
                "--manifest-out", str(manifest), *extra)
        self.assertEqual(r.returncode, 0, r.stderr)
        return r.stdout.strip(), json.loads(manifest.read_text())

    def test_key_stable_and_sensitive_to_every_input(self):
        k1, man = self.key()
        k2, _ = self.key()
        self.assertEqual(k1, k2)
        self.assertEqual(len(k1), 64)
        self.assertEqual(man["key"], k1)
        self.assertEqual([r["label"] for r in man["inputs"]], ["jar", "apktool", "input"])

        self.patcher.write_text("def main(root): pass  # changed\n")
        k3, _ = self.key()
        self.assertNotEqual(k1, k3, "a patcher byte change must miss")

        self.jar.write_bytes(b"jar-bytes-v2")
        k4, _ = self.key()
        self.assertNotEqual(k3, k4, "a jar byte change must miss")

        self.apktool.write_bytes(b"apktool-v2")
        k5, _ = self.key()
        self.assertNotEqual(k4, k5, "an apktool change must miss")

        k6, _ = self.key("--flag", "fp_chain=1")
        self.assertNotEqual(k5, k6, "a flag change must miss")

    def test_jar_put_get_roundtrip_and_miss(self):
        key, man = self.key()
        manifest = self.dir / "manifest.json"
        src = self.dir / "built.jar"
        src.write_bytes(b"patched-jar-bytes")
        r = run("put", "--cache-dir", str(self.cache), "--kind", "jar",
                "--key", key, "--src", str(src), "--manifest", str(manifest))
        self.assertEqual(r.returncode, 0, r.stderr)
        dest = self.dir / "out/built.jar"
        r = run("get", "--cache-dir", str(self.cache), "--kind", "jar",
                "--key", key, "--dest", str(dest))
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(dest.read_bytes(), b"patched-jar-bytes")
        stored = json.loads((self.cache / "jar" / key / "manifest.json").read_text())
        self.assertEqual(stored["key"], key)

        r = run("get", "--cache-dir", str(self.cache), "--kind", "jar",
                "--key", "0" * 64, "--dest", str(self.dir / "nope.jar"))
        self.assertEqual(r.returncode, 1)

    def test_tree_put_get_roundtrip(self):
        key, _ = self.key()
        tree = self.dir / "decoded"
        (tree / "smali/com/example").mkdir(parents=True)
        (tree / "smali/com/example/A.smali").write_text(".class A;\n")
        (tree / "apktool.yml").write_text("name: x\n")
        r = run("put-tree", "--cache-dir", str(self.cache), "--key", key,
                "--src-dir", str(tree))
        self.assertEqual(r.returncode, 0, r.stderr)
        dest = self.dir / "restored"
        r = run("get-tree", "--cache-dir", str(self.cache), "--key", key,
                "--dest-dir", str(dest))
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual((dest / "smali/com/example/A.smali").read_text(), ".class A;\n")
        self.assertEqual((dest / "apktool.yml").read_text(), "name: x\n")

    def test_key_from_spec_includes_helpers_and_tables(self):
        helper = self.dir / "OneOSHelper.smali"
        helper.write_text(".class helper v1\n")
        spec = self.dir / "spec.tsv"
        # A ``90000=<table>`` field (guest_oemnetd_abi.py style) hashes its path.
        spec.write_text(f"{self.patcher}\t{self.dir}\t{helper}\t90000={helper}\n")
        # The dir field (decoded root) is not a file and must not be hashed.
        def spec_key():
            r = run("key-from-spec", "--name", "services", "--jar", str(self.jar),
                    "--apktool", str(self.apktool), "--spec", str(spec))
            self.assertEqual(r.returncode, 0, r.stderr)
            return r.stdout.strip()
        k1 = spec_key()
        helper.write_text(".class helper v2\n")
        self.assertNotEqual(k1, spec_key(), "a helper smali change must miss")


if __name__ == "__main__":
    unittest.main()
