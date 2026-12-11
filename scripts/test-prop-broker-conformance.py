#!/usr/bin/env python3
"""Property-domain broker conformance, on-device, no guest boot.

Runs the real broker (switcher/assets/guest_root --prop-broker) in a
private mount namespace: areas bound at /dev/__properties__, broker
socket at /dev/socket/property_service, toybox setprop/getprop as the
clients, and a fake host property service (python) at the forward
socket recording exactly what ctl.* forwards arrive and replying
success/failure. Covers the write classes the guest boot depends on:
persist round-trip (never forwarded), ro.* write-once in the areas,
--prop-seed bypassing write-once live, ctl.* forwarding verbatim with
reply relay, and long-value rules.

Run as root:  su -c 'python3 scripts/test-prop-broker-conformance.py'
Skips (exit 0) when not root or the broker binary is absent.
"""
import os
import shutil
import socket
import struct
import subprocess
import sys
import threading
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
# guest_root embeds the same broker (guest_root.c includes
# property_broker.c); ONEOS_PROP_BROKER_BIN overrides for local rebuilds
# (the static guest_root needs the NDK, bin/property_broker does not).
GUEST_ROOT = Path(os.environ.get(
    "ONEOS_PROP_BROKER_BIN", str(ROOT / "switcher/assets/guest_root")))
BB_CANDIDATES = ["/data/adb/ksu/bin/busybox", "/data/adb/ap/bin/busybox"]
SETPROP = "/system/bin/setprop"
GETPROP = "/system/bin/getprop"
AVX = "ro.audio.ihaladaptervendorextension_enabled"


def busybox():
    for c in BB_CANDIDATES:
        if os.path.exists(c):
            return c
    return shutil.which("busybox")


def in_namespace() -> bool:
    return os.environ.get("PROP_CONF_NS") == "1"


FAKEHOST_SRC = r'''
import socket, struct, sys
path, logpath = sys.argv[1], sys.argv[2]
srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
srv.bind(path)
srv.listen(1)
open(logpath + ".ready", "w").close()
conn, _ = srv.accept()
f = conn.makefile("rwb", buffering=0)
while True:
    head = f.read(8)
    if len(head) < 8:
        break
    cmd, nl = struct.unpack("<II", head)
    name = f.read(nl)
    vl = struct.unpack("<I", f.read(4))[0]
    value = f.read(vl)
    with open(logpath, "a") as log:
        log.write("%s\t%s\n" % (name.decode(), value.decode()))
    reply = 1 if name.startswith(b"ctl.fail") else 0
    f.write(struct.pack("<I", reply))
conn.close()
srv.close()
'''


class FakeHost:
    """Fake host property service as its own process (no fd inheritance
    into the broker, no thread/fork hazards): frames appended to a log."""

    def __init__(self, path, logpath):
        self.path = path
        self.logpath = Path(logpath)
        self.proc = None

    def start(self):
        src = self.logpath.with_suffix(".py")
        src.write_text(FAKEHOST_SRC)
        self.proc = subprocess.Popen(
            [sys.executable, str(src), self.path, str(self.logpath)],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        ready = self.logpath.with_name(self.logpath.name + ".ready")
        deadline = time.time() + 10
        while time.time() < deadline:
            if ready.exists():
                return
            time.sleep(0.05)
        raise AssertionError("fake host never came up")

    def seen(self, name):
        if not self.logpath.exists():
            return []
        return [v.strip() for ln in self.logpath.read_text().splitlines()
                if ln.split("\t")[0] == name for v in [ln.split("\t", 1)[1] if "\t" in ln else ""]]

    def stop(self):
        if self.proc:
            self.proc.terminate()


class BrokerConformance(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        if os.geteuid() != 0:
            raise unittest.SkipTest("needs root (su)")
        if not GUEST_ROOT.exists():
            raise unittest.SkipTest("broker binary absent")
        cls.bb = busybox()
        if not cls.bb:
            raise unittest.SkipTest("no busybox")
        # Area files created here are unlabeled for the host's clients:
        # under Enforcing their reads are denied (the guest runs
        # Permissive). Toggle for the test's duration, restore after.
        cls.prev_enforce = subprocess.run(["getenforce"], capture_output=True, text=True).stdout.strip()
        if cls.prev_enforce == "Enforcing":
            subprocess.run(["setenforce", "0"], capture_output=True)
        cls.base = Path(f"/data/local/tmp/propconf-{os.getpid()}")
        cls.areas = cls.base / "areas"
        cls.areas.mkdir(parents=True, exist_ok=True)
        # Readers mmap property_info + properties_serial from the area dir:
        # start from a copy of the host's areas (what prepare binds), so
        # broker-created props are visible to getprop exactly as in-guest.
        listed = subprocess.run([cls.bb, "sh", "-c", "ls /dev/__properties__"], capture_output=True, text=True)
        for name in listed.stdout.split():
            dst = cls.areas / name
            shutil.copy2(Path("/dev/__properties__") / name, dst)
            # Host areas are 0444 (reader-enforced); the harness copy (like
            # prepare's tmpfs areas) must be broker-writable.
            os.chmod(dst, 0o644)
        cls.ctx = cls.base / "contexts"
        # Contexts must match what the CLIENTS resolve (host libc here;
        # in the guest both sides use the guest's own files): AVX is an
        # exact system_audio_config_prop entry in plat_property_contexts,
        # everything else here falls to default_prop.
        cls.ctx.write_text(
            "ro.audio.ihaladaptervendorextension_enabled u:object_r:system_audio_config_prop:s0\n"
            "* u:object_r:default_prop:s0\n")
        # Mounts (private namespace): fresh /dev/socket + areas in place.
        # The bind is last: copying after it would read the empty bound
        # dir instead of the host areas.
        subprocess.run([cls.bb, "mount", "-t", "tmpfs", "tmpfs", "/dev/socket"], check=True)
        subprocess.run([cls.bb, "mount", "--bind", str(cls.areas), "/dev/__properties__"], check=True)
        # (copy happened above, before this bind: see setUpClass order)
        cls.fake = FakeHost("/dev/socket/propconf-fakehost", str(cls.base / "fakehost.log"))
        cls.fake.start()
        # Seed before the broker starts (the prepare-time path).
        seed = cls.base / "seed0.txt"
        r = cls.seeded([f"{AVX}=true", "persist.test.seed=seeded", "persist.test.value=hello",
                        "ro.cp_system_other_odex=0"])
        assert r.returncode == 0, r.stderr
        cls.broker_err = open(cls.base / "broker.err", "wb")
        # guest_root splices --prop-broker; the standalone binary doesn't.
        broker_argv = [str(GUEST_ROOT)]
        if GUEST_ROOT.name == "guest_root":
            broker_argv.append("--prop-broker")
        broker_argv += ["/dev/socket/property_service",
                        str(cls.areas), "/dev/socket/propconf-fakehost", str(cls.ctx)]
        cls.broker = subprocess.Popen(
            broker_argv, stdout=subprocess.DEVNULL, stderr=cls.broker_err)
        # Readiness probe = one real (harmless) persist write: a bare
        # connect/close pins the single-threaded serve loop on the
        # connection (unknown command, then a long read wait).
        deadline = time.time() + 10
        ready = False
        while time.time() < deadline:
            try:
                s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
                s.settimeout(2)
                s.connect("/dev/socket/property_service")
                name = b"persist.test.ready"
                val = b"1"
                s.sendall(struct.pack("<II", 0x00020001, len(name)) + name + struct.pack("<I", len(val)) + val)
                s.recv(4)
                s.close()
                ready = True
                break
            except OSError:
                time.sleep(0.1)
        if not ready:
            raise AssertionError("broker socket never came up")

    @classmethod
    def tearDownClass(cls):
        try:
            cls.fake.stop()
        except Exception:
            pass
        try:
            cls.broker.terminate()
            cls.broker.wait(timeout=5)
        except Exception:
            try:
                cls.broker.kill()
            except Exception:
                pass
        subprocess.run([cls.bb, "umount", "-l", "/dev/__properties__"], capture_output=True)
        subprocess.run([cls.bb, "umount", "-l", "/dev/socket"], capture_output=True)
        shutil.rmtree(cls.base, ignore_errors=True)
        if getattr(cls, "prev_enforce", "") == "Enforcing":
            subprocess.run(["setenforce", "1"], capture_output=True)

    def setprop(self, name, value):
        return subprocess.run([SETPROP, name, value], capture_output=True, text=True, timeout=30)

    def getprop(self, name):
        return subprocess.run([GETPROP, name], capture_output=True, text=True, timeout=30).stdout.strip()

    # guest_root splices --prop-seed -> --seed; the standalone binary
    # takes --seed directly. Normalize here.
    @staticmethod
    def seeded(lines):
        seed = BrokerConformance.base / ("seed-%d.txt" % int(time.time() * 1000))
        seed.write_text("".join(l + "\n" for l in lines))
        flag = "--prop-seed" if GUEST_ROOT.name == "guest_root" else "--seed"
        return subprocess.run([str(GUEST_ROOT), flag, str(BrokerConformance.areas), str(seed),
                               str(BrokerConformance.ctx)], capture_output=True, text=True)

    def test_persist_roundtrip_never_forwarded(self):
        r = self.setprop("persist.test.value", "world")
        self.assertEqual(r.returncode, 0, r.stderr)
        got = self.getprop("persist.test.value")
        if got != "world":
            self.fail(f"broker err: {(self.base / 'broker.err').read_text(errors='replace')[-800:]}\n"
                      f"areas: {sorted(p.name for p in self.areas.iterdir())}")
        self.assertEqual(self.fake.seen("persist.test.value"), [])
        self.assertEqual(self.getprop("persist.test.seed"), "seeded")

    def test_ro_write_once_in_areas(self):
        self.assertEqual(self.getprop(AVX), "true")
        r = self.setprop(AVX, "false")
        self.assertNotEqual(r.returncode, 0, "second ro set must be refused")
        self.assertEqual(self.getprop(AVX), "true")

    def test_seed_bypasses_ro_live(self):
        r = self.seeded([f"{AVX}=false"])
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(self.getprop(AVX), "false")
        # Restore for other tests' sake (order-independent-ish).
        self.seeded([f"{AVX}=true"])

    def test_cppreopt_prop_seeded_zero_write_once(self):
        # The areas copied at setup carry the host's ro.cp_system_other_odex=1
        # (Samsung); the seed must read 0 in the guest areas (first-boot PMS
        # then skips its 100 s sys.cppreopt poll) and stay write-once live.
        self.assertEqual(self.getprop("ro.cp_system_other_odex"), "0")
        r = self.setprop("ro.cp_system_other_odex", "1")
        self.assertNotEqual(r.returncode, 0, "seeded ro.* must stay write-once for guest writes")
        self.assertEqual(self.getprop("ro.cp_system_other_odex"), "0")

    def test_ctl_forwarded_verbatim_and_reply_relayed(self):
        r = self.setprop("ctl.test.service", "xyz")
        self.assertEqual(r.returncode, 0, r.stderr)
        deadline = time.time() + 5
        while time.time() < deadline and not self.fake.seen("ctl.test.service"):
            time.sleep(0.05)
        # setprop on the old-protocol path may send the frame more than
        # once; the contract is arrival with the right value, verbatim.
        seen = self.fake.seen("ctl.test.service")
        self.assertTrue(seen and all(v == "xyz" for v in seen), seen)
        r = self.setprop("ctl.fail.test", "xyz")
        self.assertNotEqual(r.returncode, 0, "host failure reply must relay")
        seen = self.fake.seen("ctl.fail.test")
        self.assertTrue(seen and all(v == "xyz" for v in seen), seen)
        # Forwarded, never stored.
        self.assertEqual(self.getprop("ctl.test.service"), "")

    def test_legacy_setprop_frame(self):
        # Legacy PROP_MSG_SETPROP (fixed 32B name + 92B value): forwarded
        # for ctl.*, stored otherwise, and the connection closes (the
        # client waits for POLLHUP, not a reply).
        def legacy(name, value):
            s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            s.settimeout(10)
            s.connect("/dev/socket/property_service")
            frame = struct.pack("<I", 1) + name.encode().ljust(32, b"\0")[:32] + value.encode().ljust(92, b"\0")[:92]
            s.sendall(frame)
            got = b""
            while True:
                chunk = s.recv(1024)
                if not chunk:
                    break
                got += chunk
            s.close()
            return got

        self.assertEqual(legacy("ctl.test.legacy", "abc"), b"")
        deadline = time.time() + 5
        while time.time() < deadline and not self.fake.seen("ctl.test.legacy"):
            time.sleep(0.05)
        seen = self.fake.seen("ctl.test.legacy")
        self.assertTrue(seen and all(v == "abc" for v in seen), seen)
        self.assertEqual(legacy("persist.test.legacy", "lv"), b"")
        self.assertEqual(self.getprop("persist.test.legacy"), "lv")

    def test_long_ro_new_prop_allowed(self):
        longv = "x" * 200
        r = self.setprop("ro.test.long", longv)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(self.getprop("ro.test.long"), longv)

    def test_long_update_of_existing_refused(self):
        r = self.setprop("persist.test.value", "y" * 200)
        self.assertNotEqual(r.returncode, 0)
        self.assertEqual(self.getprop("persist.test.value"), "hello")


def main():
    if os.geteuid() == 0 and not in_namespace():
        env = dict(os.environ, PROP_CONF_NS="1")
        argv = ["unshare", "-m", sys.executable, os.path.abspath(__file__)] + sys.argv[1:]
        os.execve(shutil.which("unshare") or "/system/bin/unshare", argv, env)
    unittest.main(verbosity=2)


if __name__ == "__main__":
    main()
