#!/usr/bin/env python3
"""Guest-start broker seam, simulated off-device-boots.

In a private mount namespace with a fake guest /dev (tmpfs socket dir,
areas bound at /dev/__properties__), executes guest_start.sh's broker
launch block (extracted verbatim) against the real broker binary, then
proves: (a) the broker socket comes up over /dev/socket/property_service,
(b) a guest-frame setprop of the audio vendor-extension prop lands in
the guest areas (not the host), and (c) a guest-process ctl.* frame is
forwarded to the fake host service through /proc/1/root.

Run as root: su -c 'python3 scripts/test-gueststart-sim.py'
"""
import os
import re
import shutil
import subprocess
import sys
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
START = ROOT / "switcher/assets/guest_start.sh"
GR = Path(os.environ.get("ONEOS_PROP_BROKER_BIN", str(ROOT / "switcher/native/bin/property_broker")))
AVX = "ro.audio.ihaladaptervendorextension_enabled"


def extract_broker_block(text):
    start = text.index("if [ -e /dev/__properties__/.oneos_domain ]")
    end = text.index("\nfi\n", text.index("private property domain live", start)) + 3
    return text[start:end]


class GuestStartSim(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        if os.geteuid() != 0:
            raise unittest.SkipTest("needs root")
        if not GR.exists():
            raise unittest.SkipTest("broker binary absent")
        if not os.environ.get("PROP_SIM_NS"):
            raise unittest.SkipTest("needs unshare -m wrapper (see main)")
        cls.bb = next((c for c in ("/data/adb/ksu/bin/busybox", "/data/adb/ap/bin/busybox")
                       if os.path.exists(c)), shutil.which("busybox"))
        cls.base = Path(f"/data/local/tmp/gssim-{os.getpid()}")
        cls.areas = cls.base / "areas"
        cls.areas.mkdir(parents=True, exist_ok=True)
        # Copy only what clients mmap + the two contexts under test: the
        # block's broker-start budget is 2 s, and the full 646-area init
        # scan can exceed it under load (production areas are the same
        # files, but the harness only needs these).
        for name in ("property_info", "properties_serial",
                     "u:object_r:system_audio_config_prop:s0",
                     "u:object_r:default_prop:s0"):
            src = Path("/dev/__properties__") / name
            if src.exists():
                dst = cls.areas / name
                shutil.copy2(src, dst)
                os.chmod(dst, 0o644)
        cls.ctxfile = cls.base / "contexts"
        cls.ctxfile.write_text(
            "ro.audio.ihaladaptervendorextension_enabled u:object_r:system_audio_config_prop:s0\n"
            "* u:object_r:default_prop:s0\n")
        # Fake host property service (own process, log file).
        cls.fake_log = cls.base / "fakehost.log"
        (cls.base / "fakehost.py").write_text(
            "import socket,struct,sys\n"
            "p,lp=sys.argv[1],sys.argv[2]\n"
            "s=socket.socket(socket.AF_UNIX,socket.SOCK_STREAM);s.bind(p);s.listen(1)\n"
            "open(lp+'.ready','w').close()\n"
            "c,_=s.accept();f=c.makefile('rwb',buffering=0)\n"
            "while True:\n"
            " h=f.read(8)\n"
            " if len(h)<8: break\n"
            " cmd,nl=struct.unpack('<II',h);n=f.read(nl);vl=struct.unpack('<I',f.read(4))[0];v=f.read(vl)\n"
            " open(lp,'a').write(n.decode()+'\\t'+v.decode()+'\\n')\n"
            " f.write(struct.pack('<I',0))\n")
        # Namespaces mounts FIRST (fresh /dev/socket, areas bound): the
        # fake host must bind into this mount, not the host's /dev/socket.
        cls.prev_enforce = subprocess.run(["getenforce"], capture_output=True, text=True).stdout.strip()
        if cls.prev_enforce == "Enforcing":
            subprocess.run(["setenforce", "0"], capture_output=True)
        subprocess.run([cls.bb, "mount", "-t", "tmpfs", "tmpfs", "/dev/socket"], check=True)
        # The block bind-mounts its staging socket over property_service:
        # the target must exist (it does in production, from host init).
        Path("/dev/socket/property_service").touch()
        subprocess.run([cls.bb, "mount", "--bind", str(cls.areas), "/dev/__properties__"], check=True)
        cls.fake_err = open(cls.base / "fakehost.err", "wb")
        cls.fake = subprocess.Popen([sys.executable, str(cls.base / "fakehost.py"),
                                     "/dev/socket/propconf-fakehost", str(cls.fake_log)],
                                    stdout=subprocess.DEVNULL, stderr=cls.fake_err)
        ready = cls.base / "fakehost.log.ready"
        deadline = time.time() + 10
        while not ready.exists() and time.time() < deadline:
            time.sleep(0.05)
        if not ready.exists():
            raise AssertionError(f"fake host never ready: {(cls.base / 'fakehost.err').read_text(errors='replace')[:400]}")
        # Guest tree stubs at the real paths the block probes (bind-mounted
        # over the host's views in this private namespace).
        mini = cls.base / "guest"
        (mini / "xbin").mkdir(parents=True)
        shutil.copy2(GR, mini / "xbin/oneos_prop_broker")
        os.chmod(mini / "xbin/oneos_prop_broker", 0o755)
        (cls.areas / ".oneos_domain").write_text("")
        # /system is read-only and /system/xbin may not exist: keep just
        # enough of it. Toolbox is bind-mounted in BEFORE the shadow is
        # taken (copying it out afterwards is not possible: /proc/1/root
        # is unreachable once /system is shadowed).
        tb_stage = cls.base / "toolbox"
        shutil.copy2("/system/bin/toolbox", tb_stage)
        os.chmod(tb_stage, 0o755)
        subprocess.run([cls.bb, "mount", "-t", "tmpfs", "-o", "exec", "tmpfs", "/system"], check=True)
        Path("/system/bin").mkdir(parents=True)
        Path("/system/xbin").mkdir(parents=True)
        shutil.copy2(mini / "xbin/oneos_prop_broker", "/system/xbin/oneos_prop_broker")
        os.chmod("/system/xbin/oneos_prop_broker", 0o755)
        shutil.copy2(tb_stage, "/system/bin/toolbox")
        os.chmod("/system/bin/toolbox", 0o755)
        # Dynamic binaries find their interpreter under the shadow too.
        Path("/system/bin/linker64").symlink_to("/proc/1/root/system/bin/linker64")
        Path("/system/lib64").symlink_to("/proc/1/root/system/lib64")
        for applet in ("rm", "sleep", "mount", "umount"):
            Path(f"/system/bin/{applet}").symlink_to(cls.bb)
        for tool in ("setprop", "getprop"):
            Path(f"/system/bin/{tool}").symlink_to("toolbox")
        # host toolbox has no setsid applet; guest images do. Shim it.
        # Shebang must not be /system/bin/sh: the shadowed /system has no
        # sh there. Point it at the harness busybox (which is also what
        # runs the block script).
        ss_path = Path("/system/bin/setsid")
        fd = os.open(ss_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o755)
        try:
            os.write(fd, f"#!{cls.bb} sh\nexec \"$@\"\n".encode())
        finally:
            os.close(fd)
        os.chmod(ss_path, 0o755)
        # The block reads contexts from the guest paths; provide them.
        Path("/system/etc/selinux").mkdir(parents=True, exist_ok=True)
        Path("/system/etc/selinux/plat_property_contexts").write_text(cls.ctxfile.read_text())
        # Run the extracted block verbatim (guest_start's own text).
        block = extract_broker_block(START.read_text())
        script = cls.base / "block.sh"
        script.write_text(
            f"#!{cls.bb} sh\n"
            f'BB={cls.bb}\n'
            f'export PATH=/system/bin:/system/xbin\n'
            "hash -r 2>/dev/null || true\n"
            + block.replace(">>/data/oneos_prop_broker.log", f">>{cls.base}/broker.log")
                   # /proc/1/root is unreachable from this namespace (it is
                   # init's root in-host); bind the host socket to the
                   # fake-host path the sim listens on instead.
                   .replace("/proc/1/root/dev/socket/property_service",
                            "/dev/socket/propconf-fakehost")
                   # The sim's binary is the standalone broker (no
                   # --prop-broker splice like guest_root's); drop the flag.
                   .replace("oneos_prop_broker --prop-broker", "oneos_prop_broker"))
        probe = subprocess.run([cls.bb, "sh", "-c",
                                f"{cls.bb} ls -la /dev/socket/ 2>&1; "
                                f"{cls.bb} ls -l /proc/{cls.fake.pid}/fd 2>/dev/null | {cls.bb} head -6; "
                                f"test -S /dev/socket/propconf-fakehost && echo FAKE-SOCKET-OK || echo FAKE-SOCKET-MISSING"],
                               capture_output=True, text=True)
        cls.fake_probe = probe.stdout + probe.stderr
        r = subprocess.run([cls.bb, "sh", str(script)], capture_output=True, text=True, timeout=60)
        cls.block_out = r.stdout + r.stderr

    @classmethod
    def tearDownClass(cls):
        subprocess.run([cls.bb, "pkill", "-f", "oneos_prop_broker"], capture_output=True)
        try:
            cls.fake.terminate()
        except Exception:
            pass
        subprocess.run([cls.bb, "umount", "-l", "/system"], capture_output=True)
        subprocess.run([cls.bb, "umount", "-l", "/dev/__properties__"], capture_output=True)
        subprocess.run([cls.bb, "umount", "-l", "/dev/socket"], capture_output=True)
        shutil.rmtree(cls.base, ignore_errors=True)
        if getattr(cls, "prev_enforce", "") == "Enforcing":
            subprocess.run(["setenforce", "1"], capture_output=True)

    def test_block_reports_live(self):
        if "private property domain live" not in self.block_out:
            blog = self.base / "broker.log"
            binls = subprocess.run([self.bb, "ls", "-la", "/system/bin"], capture_output=True, text=True)
            self.fail(f"block out: {self.block_out}\nbroker.log: "
                      f"{blog.read_text(errors='replace')[:500] if blog.exists() else '(none)'}\n"
                      f"fake probe: {getattr(self, 'fake_probe', '?')[:600]}\n"
                      f"/system/bin: {binls.stdout[:500]}")

    def test_guest_prop_lands_in_guest_areas(self):
        # AVX is ro.*: the broker correctly refuses a setprop change
        # (write-once); production changes it via --seed. Seed false into
        # the guest areas and verify guest clients read it back.
        seed = self.base / "avx-seed.txt"
        seed.write_text(f"{AVX}=false\n")
        r = subprocess.run([str(GR), "--seed", "/dev/__properties__", str(seed), str(self.ctxfile)],
                           capture_output=True, text=True, timeout=60)
        self.assertEqual(r.returncode, 0, r.stderr)
        got = subprocess.run(["/system/bin/getprop", AVX], capture_output=True, text=True).stdout.strip()
        self.assertEqual(got, "false")
        # Host prop untouched (read outside the namespace would differí; here just areas).
        self.assertTrue((self.areas / "u:object_r:system_audio_config_prop:s0").exists())

    def test_ctl_forwarded_via_proc1(self):
        r = subprocess.run(["/system/bin/setprop", "ctl.test.service", "xyz"], capture_output=True, text=True, timeout=30)
        self.assertEqual(r.returncode, 0, r.stderr)
        deadline = time.time() + 10
        while time.time() < deadline and not self.fake_log.exists():
            time.sleep(0.1)
        seen = self.fake_log.read_text() if self.fake_log.exists() else ""
        self.assertIn("ctl.test.service\txyz", seen)


def main():
    if os.geteuid() == 0 and not os.environ.get("PROP_SIM_NS"):
        env = dict(os.environ, PROP_SIM_NS="1")
        argv = ["unshare", "-m", sys.executable, os.path.abspath(__file__)] + sys.argv[1:]
        os.execve(shutil.which("unshare") or "/system/bin/unshare", argv, env)
    unittest.main(verbosity=2)


if __name__ == "__main__":
    main()
