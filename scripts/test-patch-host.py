#!/usr/bin/env python3
"""patch-host.py: in-process chain execution vs legacy subprocess semantics.

Synthetic patchers cover the conventions in-tree patchers use (main(root),
main(root, helper), argv-style main(), a --only flag translated by the
__main__ block, a sibling import, module-global state isolation, fail-closed
stop, and the TOKEN_OPTIONAL prefilter). A real integration run executes
guest_local_lock.py -- the patcher make-overlays.sh runs right after
guest_no_gatekeeper.py's loop -- through the host and through subprocesses
on identical fixture trees and requires byte-identical results.

Timing is printed (host chain vs subprocess chain over the guest_local_lock
fixture) but not asserted.
"""
import importlib.util
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
HOST = ROOT / "scripts/patch-host.py"
PATCHES = ROOT / "switcher/patches"


def load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def snapshot(root):
    return {str(p.relative_to(root)): p.read_bytes()
            for p in sorted(Path(root).rglob("*")) if p.is_file()}


def write(path, text):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)


class SyntheticPatcherTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)
        self.tree = self.dir / "tree"
        (self.tree / "smali").mkdir(parents=True)
        write(self.tree / "smali/A.smali", ".class public LA;\n")
        write(self.tree / "smali/B.smali", ".class public LB;\n")
        self.patches = self.dir / "patches"
        self.patches.mkdir()

    def tearDown(self):
        self.tmp.cleanup()

    def patcher(self, name, text):
        p = self.patches / name
        write(p, text)
        return p

    def host(self, chain, mode="auto"):
        spec = self.dir / "spec.tsv"
        spec.write_text("".join(
            "\t".join([str(p), *args]) + "\n" for p, args in chain))
        report = self.dir / "report.tsv"
        r = subprocess.run([sys.executable, "-I", str(HOST), "--spec", str(spec),
                            "--mode", mode, "--report", str(report)],
                           capture_output=True, text=True)
        modes = {}
        if report.is_file():
            for line in report.read_text().splitlines():
                f = line.split("\t")
                modes[Path(f[0]).name] = f[1]
        return r, modes

    def test_main_root_and_order(self):
        first = self.patcher("p_first.py", '''
import os, sys
def main(root):
    p = os.path.join(root, "smali", "A.smali")
    open(p, "a").write("token-from-first\\n")
    print("smali")
if __name__ == "__main__":
    main(sys.argv[1])
''')
        second = self.patcher("p_second.py", '''
import os, sys
def main(root):
    p = os.path.join(root, "smali", "A.smali")
    if "token-from-first" not in open(p).read():
        sys.exit("second ran before first")
    open(p, "a").write("second-done\\n")
    print("smali")
if __name__ == "__main__":
    main(sys.argv[1])
''')
        r, modes = self.host([(first, [str(self.tree)]), (second, [str(self.tree)])])
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(r.stdout.split(), ["smali", "smali"])
        self.assertEqual(modes["p_first.py"], "main")
        self.assertIn("second-done", (self.tree / "smali/A.smali").read_text())
        # Reversed order must fail closed (second checks first's output).
        write(self.tree / "smali/A.smali", ".class public LA;\n")
        r, _ = self.host([(second, [str(self.tree)]), (first, [str(self.tree)])])
        self.assertEqual(r.returncode, 1)

    def test_argv_style_noarg_main(self):
        p = self.patcher("p_argv.py", '''
import os, sys
def main():
    root = sys.argv[1]
    open(os.path.join(root, "smali", "B.smali"), "a").write("argv-style\\n")
    print("smali")
if __name__ == "__main__":
    main()
''')
        r, modes = self.host([(p, [str(self.tree)])])
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(modes["p_argv.py"], "main")
        self.assertIn("argv-style", (self.tree / "smali/B.smali").read_text())

    def test_default_helper_via_runpy(self):
        # main(root, helper) with no default called from the shell with one
        # arg: the __main__ block supplies the helper beside the patcher.
        write(self.patches / "helper.smali", "HELPER\n")
        p = self.patcher("p_default.py", '''
import os, sys
def main(root, helper):
    data = open(helper).read()
    open(os.path.join(root, "smali", "A.smali"), "a").write(data)
    print("smali")
if __name__ == "__main__":
    if len(sys.argv) not in (2, 3):
        sys.exit("usage")
    main(sys.argv[1], sys.argv[2] if len(sys.argv) == 3 else
         os.path.join(os.path.dirname(os.path.abspath(__file__)), "helper.smali"))
''')
        r, modes = self.host([(p, [str(self.tree)])])
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(modes["p_default.py"], "runpy")
        self.assertIn("HELPER", (self.tree / "smali/A.smali").read_text())

    def test_flag_translation_via_runpy(self):
        # Mimics oplus_wait_for_service.py: --only on the CLI becomes a set.
        p = self.patcher("p_flag.py", '''
import os, sys
def main(root, only=None):
    name = "A" if only and "alpha" in only else "B"
    open(os.path.join(root, "smali", name + ".smali"), "a").write("flag\\n")
    print("smali")
if __name__ == "__main__":
    if len(sys.argv) == 4 and sys.argv[2] == "--only":
        main(sys.argv[1], set(sys.argv[3].split(",")))
    else:
        main(sys.argv[1])
''')
        r, modes = self.host([(p, [str(self.tree), "--only", "alpha,beta"])])
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(modes["p_flag.py"], "runpy")
        self.assertIn("flag", (self.tree / "smali/A.smali").read_text())

    def test_sibling_import_and_state_isolation(self):
        write(self.patches / "sibling_mod.py", "VALUE = 'from-sibling'\n")
        p = self.patcher("p_sibling.py", '''
import os, sys
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import sibling_mod
STATE = []
def main(root):
    STATE.append(1)
    out = os.path.join(root, "smali", "B.smali")
    open(out, "a").write(sibling_mod.VALUE + " " + str(len(STATE)) + "\\n")
    print("smali")
if __name__ == "__main__":
    main(sys.argv[1])
''')
        # Same patcher twice in one chain: fresh module each time, so the
        # module-global STATE must read 1 both times (subprocess parity).
        r, _ = self.host([(p, [str(self.tree)]), (p, [str(self.tree)])])
        self.assertEqual(r.returncode, 0, r.stderr)
        text = (self.tree / "smali/B.smali").read_text()
        self.assertEqual(text.count("from-sibling 1"), 2, text)
        self.assertNotIn("from-sibling 2", text)

    def test_failure_stops_chain(self):
        bad = self.patcher("p_bad.py", '''
import sys
def main(root):
    sys.exit("boom")
if __name__ == "__main__":
    main(sys.argv[1])
''')
        marker = self.patcher("p_after.py", '''
import os, sys
def main(root):
    open(os.path.join(root, "after.txt"), "w").write("ran")
if __name__ == "__main__":
    main(sys.argv[1])
''')
        r, _ = self.host([(bad, [str(self.tree)]), (marker, [str(self.tree)])])
        self.assertEqual(r.returncode, 1)
        self.assertIn("boom", r.stderr)
        self.assertFalse((self.tree / "after.txt").exists())

    def test_import_failure_falls_back_to_subprocess(self):
        # Top-level code that only works with the interpreter's own startup
        # (script dir first on sys.path is provided by the host too, so use
        # an explicit top-level failure the host must survive by falling back:
        # the subprocess twin fails identically and the chain stops cleanly).
        p = self.patcher("p_topfail.py", '''
import os, sys
raise RuntimeError("top-level boom")
def main(root):
    pass
''')
        r, modes = self.host([(p, [str(self.tree)])])
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertEqual(modes["p_topfail.py"], "subprocess-import-fallback")

    def test_token_prefilter_opt_in(self):
        p = self.patcher("p_token.py", '''
import os, sys
TOKEN = "needle-xyz"
TOKEN_OPTIONAL = True
def main(root):
    open(os.path.join(root, "ran.txt"), "w").write("ran")
    print("smali")
if __name__ == "__main__":
    main(sys.argv[1])
''')
        r, modes = self.host([(p, [str(self.tree)])])
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(modes["p_token.py"], "prefilter-skip")
        self.assertFalse((self.tree / "ran.txt").exists())
        self.assertEqual(r.stdout, "")
        write(self.tree / "smali/B.smali", ".class LB;\nneedle-xyz\n")
        r, modes = self.host([(p, [str(self.tree)])])
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertTrue((self.tree / "ran.txt").exists())

    def test_direct_argv_form(self):
        p = self.patcher("p_direct.py", '''
import os, sys
def main(root):
    open(os.path.join(root, "direct.txt"), "w").write("ok")
    print("smali")
if __name__ == "__main__":
    main(sys.argv[1])
''')
        r = subprocess.run([sys.executable, "-I", str(HOST), "--tree", str(self.tree),
                            str(p), "{root}"],
                           capture_output=True, text=True)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(r.stdout.split(), ["smali"])
        self.assertTrue((self.tree / "direct.txt").is_file())

    def test_subprocess_mode_matches_host_result(self):
        p = self.patcher("p_mode.py", '''
import os, sys
def main(root):
    open(os.path.join(root, "smali", "A.smali"), "a").write("mode\\n")
    print("smali")
if __name__ == "__main__":
    main(sys.argv[1])
''')
        r, modes = self.host([(p, [str(self.tree)])], mode="subprocess")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(modes["p_mode.py"], "subprocess")
        self.assertIn("mode", (self.tree / "smali/A.smali").read_text())


class RealPatcherTest(unittest.TestCase):
    """guest_local_lock.py (runs after guest_no_gatekeeper in the real build)."""

    def test_guest_local_lock_host_matches_subprocess(self):
        fixture = load("guest_local_lock_fixture",
                       ROOT / "scripts/test-guest-local-lock.py")
        with tempfile.TemporaryDirectory() as td:
            results = {}
            timings = {}
            for label, mode in (("host", "auto"), ("subprocess", "subprocess")):
                root = Path(td) / label
                root.mkdir()
                fixture.make_tree(root)
                patcher = PATCHES / "guest_local_lock.py"
                t0 = time.perf_counter()
                if mode == "auto":
                    spec = Path(td) / "spec.tsv"
                    spec.write_text(f"{patcher}\t{root}\n")
                    r = subprocess.run([sys.executable, "-I", str(HOST),
                                        "--spec", str(spec)],
                                       capture_output=True, text=True)
                else:
                    r = subprocess.run([sys.executable, "-I", str(patcher), str(root)],
                                       capture_output=True, text=True)
                timings[label] = time.perf_counter() - t0
                self.assertEqual(r.returncode, 0, f"{label}: {r.stderr}")
                results[label] = (snapshot(root), r.stdout, r.stderr)
            print(f"\nguest_local_lock fixture: host {timings['host']:.3f}s "
                  f"vs subprocess {timings['subprocess']:.3f}s", file=sys.stderr)
            self.assertEqual(results["host"][0], results["subprocess"][0],
                             "host and subprocess trees must be byte-identical")
            self.assertEqual(results["host"][1], results["subprocess"][1],
                             "changed-dir stdout must match")
            host_diag = "".join(
                line for line in results["host"][2].splitlines(keepends=True)
                if not line.startswith("patch-host:"))
            self.assertEqual(host_diag, results["subprocess"][2],
                             "patcher diagnostics must match (minus host report lines)")


if __name__ == "__main__":
    unittest.main()
