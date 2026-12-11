#!/usr/bin/env python3
"""Guest su daemon (guest_root --daemon + su client), offline.

In a private mount namespace with a tmpfs /data: the real staged
guest_root binary serves the su daemon; a root client runs a command,
grants com.termux, a client demoted to that uid then runs it as uid 0,
revoke closes the door again. Nothing touches the host (tmpfs /data
vanishes with the namespace; no real ctl.* is involved at all -- the
guest su daemon is a socket protocol, not property based).

Run as root: su -c 'python3 scripts/test-guestsu-sim.py'
"""
import os
import shutil
import subprocess
import sys
import time
import unittest
from pathlib import Path

GR_SRC = str(Path(__file__).resolve().parents[1] / "switcher/assets/guest_root")
GR = "/mnt/guest_root"
BB = "/data/adb/ksu/bin/busybox"


class SudSim(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        if os.geteuid() != 0:
            raise unittest.SkipTest("needs root")
        if not os.environ.get("SUD_NS"):
            raise unittest.SkipTest("needs unshare wrapper")
        stage = Path(f"/data/local/tmp/sudsim-{os.getpid()}")
        stage.mkdir(parents=True)
        shutil.copy2(GR_SRC, stage / "guest_root")
        os.chmod(stage / "guest_root", 0o755)
        shutil.copy2(BB, stage / "busybox")
        os.chmod(stage / "busybox", 0o755)
        cls.stage = stage
        subprocess.run([BB, "mount", "--bind", str(stage), "/mnt"], check=True)
        subprocess.run([BB, "mount", "-t", "tmpfs", "tmpfs", "/data"], check=True)
        Path("/data/adb/oneos/run").mkdir(parents=True)
        Path("/data/system").mkdir(parents=True)
        Path("/data/system/packages.list").write_text(
            "com.termux 15183 0 /data/user/0/com.termux default none 0 1022 1 x\n"
            "com.fahadali.oneos.guest 15185 0 /data/user/0/com.fahadali.oneos.guest default none 0 1 1 x\n")
        cls.daemon = subprocess.Popen([GR, "--daemon"],
                                      stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        sock = Path("/data/adb/oneos/run/su.sock")
        deadline = time.time() + 10
        while time.time() < deadline and not sock.exists():
            time.sleep(0.1)
        assert sock.exists(), "daemon socket never appeared"

    @classmethod
    def tearDownClass(cls):
        try:
            cls.daemon.kill()
        except Exception:
            pass
        subprocess.run(["/mnt/busybox", "umount", "-l", "/data"], capture_output=True)
        subprocess.run(["/mnt/busybox", "umount", "-l", "/mnt"], capture_output=True)
        shutil.rmtree(cls.stage, ignore_errors=True)

    def run_client(self, args, uid=None):
        def demote():
            if uid is not None:
                os.setgid(uid)
                os.setuid(uid)
        return subprocess.run([GR] + args, capture_output=True, text=True,
                              timeout=20, preexec_fn=demote if uid else None)

    def test_root_client(self):
        r = self.run_client(["-c", "id"])
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("uid=0", r.stdout)

    def test_grant_flow(self):
        # Ungranted uid is refused (no output, nonzero status).
        r = self.run_client(["-c", "id"], uid=15183)
        self.assertNotIn("uid=0", r.stdout)
        r = self.run_client(["--oneos-grant", "com.termux"])
        self.assertEqual(r.returncode, 0, r.stderr)
        r = self.run_client(["-c", "id"], uid=15183)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("uid=0", r.stdout)
        r = self.run_client(["--oneos-revoke", "com.termux"])
        self.assertEqual(r.returncode, 0, r.stderr)
        r = self.run_client(["-c", "id"], uid=15183)
        self.assertNotIn("uid=0", r.stdout)


def main():
    if os.geteuid() == 0 and not os.environ.get("SUD_NS"):
        env = dict(os.environ, SUD_NS="1")
        os.execve(shutil.which("unshare") or "/system/bin/unshare",
                  ["unshare", "-m", sys.executable, os.path.abspath(__file__)], env)
    unittest.main(verbosity=2)


if __name__ == "__main__":
    main()
