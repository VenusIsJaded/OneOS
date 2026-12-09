#!/usr/bin/env python3
"""Verify the bounded-parallel mount plan in guest_prepare.sh without mounts.

The helper is extracted from the script and run under sh with a stub busybox:
"mount" records its arguments and parent shell, "sh" delegates to the shell
running the test.
Covers order-independent execution, worker overlap, failure collection,
cleanup and the one-worker path for small plans.
"""
from __future__ import annotations

import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
PREPARE = REPO_ROOT / "switcher" / "assets" / "guest_prepare.sh"
START = "# OneOS: the mount plan."
END = "# The framework jars must be the ones"


def extract_mount_plan() -> str:
    text = PREPARE.read_text(encoding="utf-8")
    start = text.index(START)
    end = text.index(END)
    assert start < end
    return text[start:end]


class MountPlanTest(unittest.TestCase):
    def setUp(self) -> None:
        self.sh = os.environ.get("ONEOS_TEST_SH") or shutil.which("sh") or "/bin/sh"
        self.temp = tempfile.TemporaryDirectory(prefix="oneos-mount-plan-")
        self.base = Path(self.temp.name)
        self.stage = self.base / "stage"
        self.stage.mkdir()
        self.log = self.base / "mount.log"
        self.log.touch()
        self.fn = self.base / "mount_plan.sh"
        self.fn.write_text(extract_mount_plan(), encoding="utf-8")
        bindir = self.base / "bin"
        bindir.mkdir()
        self.bb = bindir / "busybox"
        self.bb.write_text(
            "#!/bin/sh\n"
            "cmd=$1; shift\n"
            "case $cmd in\n"
            f"  sh) exec {self.sh} \"$@\" ;;\n"
            "  mount) printf 'M\\t%s\\t%s\\t%s\\t%s\\n' \"$PPID\" \"$1\" \"$2\" \"$3\" >> \"$MLOG\";\n"
            "         case \"$3\" in *fail*) exit 1;; esac; exit 0 ;;\n"
            "  nproc) echo 4 ;;\n"
            "  *) echo \"unknown applet $cmd\" >&2; exit 2 ;;\n"
            "esac\n",
            encoding="utf-8",
        )
        self.bb.chmod(0o755)
        self.runner = self.base / "run.sh"
        self.runner.write_text(
            "#!/bin/sh\n"
            "set -u\n"
            "STAGE=$1; BB=$2; MLOG=$3\n"
            "export STAGE BB MLOG\n"
            ". \"$4\"\n"
            ". \"$5\"\n",
            encoding="utf-8",
        )
        self.runner.chmod(0o755)

    def tearDown(self) -> None:
        self.temp.cleanup()

    def run_plan(self, body: str) -> subprocess.CompletedProcess[str]:
        case = self.base / "case.sh"
        case.write_text("#!/bin/sh\n" + body, encoding="utf-8")
        case.chmod(0o755)
        return subprocess.run(
            [self.sh, str(self.runner), str(self.stage), str(self.bb), str(self.log),
             str(self.fn), str(case)],
            text=True, capture_output=True, env=dict(os.environ, MLOG=str(self.log)),
        )

    def lines(self) -> list[str]:
        return [line for line in self.log.read_text(encoding="utf-8").splitlines() if line]

    def test_large_plan_mounts_everything_with_several_workers(self) -> None:
        result = self.run_plan(
            "mplan_reset\n"
            "i=1\n"
            "while [ $i -le 40 ]; do mplan_bind \"/src/$i\" \"/dst/$i\"; i=$((i+1)); done\n"
            "mplan_bind \"/src/with space\" \"/dst/with space\"\n"
            "mplan_run 4\n"
            "echo rc=$?\n"
            "echo fails=${#MPLAN_FAILED}\n"
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("rc=0", result.stdout)
        self.assertIn("fails=0", result.stdout)
        mounts = self.lines()
        self.assertEqual(len(mounts), 41)
        # Every target exactly once, in any order.
        targets = [line.split("\t")[4] for line in mounts]
        self.assertEqual(sorted(targets),
                         sorted([f"/dst/{i}" for i in range(1, 41)] + ["/dst/with space"]))
        # Round-robin chunks give each of the four workers lines of its own.
        workers = {line.split("\t")[1] for line in mounts}
        self.assertEqual(len(workers), 4)
        # No plan, chunk or fail file is left in the staging area.
        self.assertEqual(list(self.stage.iterdir()), [])

    def test_failures_are_collected_and_reported(self) -> None:
        result = self.run_plan(
            "mplan_reset\n"
            "i=1\n"
            "while [ $i -le 12 ]; do\n"
            "    if [ $((i % 2)) -eq 0 ]; then\n"
            "        mplan_add bind-q \"/src/$i\" \"/dst/fail$i\"\n"
            "    else\n"
            "        mplan_bind \"/src/$i\" \"/dst/ok$i\"\n"
            "    fi\n"
            "    i=$((i+1))\n"
            "done\n"
            "mplan_run 4\n"
            "echo rc=$?\n"
            "printf '%s\\n' $MPLAN_FAILED\n"
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("rc=1", result.stdout)
        failed = [line for line in result.stdout.splitlines() if line.startswith("/dst/fail")]
        self.assertEqual(sorted(failed), sorted(f"/dst/fail{i}" for i in range(2, 13, 2)))
        self.assertEqual(len(self.lines()), 12)
        self.assertEqual(list(self.stage.iterdir()), [])

    def test_small_plan_uses_one_worker(self) -> None:
        result = self.run_plan(
            "mplan_reset\n"
            "mplan_bind /src/a /dst/a\n"
            "mplan_bind /src/b /dst/b\n"
            "mplan_rbind /src/c /dst/c\n"
            "mplan_run 8\n"
            "echo rc=$?\n"
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("rc=0", result.stdout)
        mounts = self.lines()
        self.assertEqual(len(mounts), 3)
        self.assertEqual(len({line.split("\t")[1] for line in mounts}), 1)
        self.assertEqual(mounts[2].split("\t")[2:], ["--rbind", "/src/c", "/dst/c"])
        self.assertEqual(list(self.stage.iterdir()), [])

    def test_native_executor_path_when_guest_root_supports_plan(self) -> None:
        # A fake guest_root --plan: probes exit 0 on /dev/null, records each
        # mount line to MLOG, FAILs (stderr, exit 1 at the end) any dst
        # containing "fail". mplan_run must translate, collect every failed
        # target (bind-q too), relay only non-quiet FAIL text, and clean up.
        fake = self.stage / "guest_root"
        fake.write_text(
            "#!/bin/sh\n"
            '[ "$1" = "--plan" ] || exit 2\n'
            "tab=$(printf '\\t')\n"
            "ln=0; bad=0\n"
            "while IFS=$tab read -r op fst src dst flags data; do\n"
            "    ln=$((ln + 1))\n"
            '    [ "$op" = "mount" ] || continue\n'
            "    printf 'N\\t%s\\t%s\\t%s\\n' \"$flags\" \"$src\" \"$dst\" >> \"$MLOG\"\n"
            "    case \"$dst\" in *fail*) echo \"FAIL $ln mount $dst Device or resource busy\" >&2; bad=1 ;; esac\n"
            "done < \"$2\"\n"
            "exit $bad\n",
            encoding="utf-8",
        )
        fake.chmod(0o755)
        result = self.run_plan(
            "mplan_bind /src/ok1 /dst/ok1\n"
            "mplan_bind_q /src/fq /dst/failq\n"
            "mplan_bind /src/fb /dst/failb\n"
            "mplan_rbind /src/ok2 /dst/ok2\n"
            "mplan_run 8\n"
            "echo rc=$?\n"
            "printf 'FAILED:%s\\n' \"$MPLAN_FAILED\"\n"
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("rc=1", result.stdout)
        failed_line = next(l for l in result.stdout.splitlines() if l.startswith("FAILED:"))
        self.assertIn("/dst/failq", failed_line)
        self.assertIn("/dst/failb", failed_line)
        self.assertNotIn("/dst/ok1", failed_line)
        # Non-quiet failure text relayed to stderr; the bind-q one dropped.
        self.assertIn("FAIL 3 mount /dst/failb", result.stderr)
        self.assertNotIn("/dst/failq", result.stderr)
        mounts = self.lines()
        self.assertEqual(len(mounts), 4)
        by_dst = {l.split("\t")[3]: l.split("\t")[1] for l in mounts}
        self.assertEqual(by_dst, {"/dst/ok1": "bind", "/dst/failq": "bind",
                                  "/dst/failb": "bind", "/dst/ok2": "rbind"})
        self.assertEqual(list(self.stage.iterdir()), [fake])

    def test_empty_plan_is_a_no_op_and_resets_failures(self) -> None:
        result = self.run_plan(
            "mplan_reset\n"
            "mplan_bind /src/x /dst/failx\n"
            "mplan_run 4\n"
            "echo first=$?\n"
            "mplan_reset\n"
            "mplan_run 4\n"
            "echo second=$?\n"
            "echo failed=\"$MPLAN_FAILED\"\n"
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("first=1", result.stdout)
        self.assertIn("second=0", result.stdout)
        self.assertIn("failed=\n", result.stdout)
        self.assertEqual(list(self.stage.iterdir()), [])


if __name__ == "__main__":
    unittest.main()
