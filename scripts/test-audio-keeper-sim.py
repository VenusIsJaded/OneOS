#!/usr/bin/env python3
"""Audio keeper (guest_start.sh sh -c body), exercised offline.

Runs the keeper body verbatim in a private mount namespace against
stubs: dumpsys/getprop/service/logcat from a PATH stub dir, audioserver
replaced by a stub that registers policy ownership in a state file and
sleeps with an "audioserver" cmdline, busybox ($2) replaced by a logger
so every nsenter ctl.* frame is recorded and never executed, all /data
writes going to a tmpfs that vanishes with the namespace. No guest
boot, no real ctl.* ever reaches init.

Scenarios (single keeper run, driven by state files):
  A policy-taken: host audioserver owns media.audio_policy. Expect the
    recovery round to stop the host audioserver and restart the guest
    one WITHOUT bouncing the vendor audio HAL (ctl.start on the HAL
    makes host init restart its audioserver, which retakes the policy:
    the self-sustaining loop from the 2026-12-10 boot).
  B died: guest audioserver killed. Expect the HAL bounce retained
    (ctl.stop then ctl.start vendor.audio-hal) for stale streams.
  C hotword re-check with empty settings/appops parses must not
    re-trigger hotword_off (settings puts) every 30 s.

Run as root: su -c 'python3 scripts/test-audio-keeper-sim.py'
"""
import os
import shutil
import signal
import subprocess
import sys
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
START = ROOT / "switcher/assets/guest_start.sh"
BB_REAL = "/data/adb/ksu/bin/busybox"
SYS = "/system/bin"


def keeper_body() -> str:
    text = START.read_text()
    seg = text.split("$BB sh -c 'as=$1", 1)[1].split("done' sh", 1)[0]
    return "as=$1" + seg + "done\n"


def write_stub(path: Path, body: str):
    path.write_text("#!/system/bin/sh\n" + body)
    os.chmod(path, 0o755)


class KeeperSim(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        if os.geteuid() != 0:
            raise unittest.SkipTest("needs root (su)")
        if not os.environ.get("AKEEPSIM_NS"):
            raise unittest.SkipTest("needs unshare -m wrapper (see main)")
        cls.bb = BB_REAL if os.path.exists(BB_REAL) else shutil.which("busybox")
        if not cls.bb:
            raise unittest.SkipTest("no busybox")
        cls.state = Path("/mnt/state")
        cls.stubs = Path("/mnt/stubs")
        cls.procs = []
        cls.prev_enforce = subprocess.run(
            [f"{SYS}/getenforce"], capture_output=True, text=True).stdout.strip()
        if cls.prev_enforce == "Enforcing":
            subprocess.run([f"{SYS}/setenforce", "0"], capture_output=True)
        # Test dir under /data/local/tmp; bind it at /mnt so it stays
        # reachable after /data is covered by a tmpfs.
        cls.base = Path(f"/data/local/tmp/akesim-{os.getpid()}")
        (cls.base / "stubs").mkdir(parents=True)
        (cls.base / "state").mkdir(parents=True)
        # A copy of busybox inside the test dir: after /data is covered
        # the original path is hidden.
        shutil.copy2(cls.bb, cls.base / "busybox")
        os.chmod(cls.base / "busybox", 0o755)
        cls.local_bb = "/mnt/busybox"
        cls._make_stubs()
        # keeper body verbatim
        (cls.base / "keeper.sh").write_text(keeper_body())
        # Mounts (private namespace): testdir at /mnt, stub audioserver
        # over the real binary, tmpfs over /data LAST (everything after
        # this must live outside /data).
        cls._mount(["mount", "--bind", str(cls.base), "/mnt"])
        cls._mount(["mount", "--bind", "/mnt/audioserver_stub", f"{SYS}/audioserver"])
        cls._mount(["mount", "-t", "tmpfs", "tmpfs", "/data"])
        # Guest-side files the keeper reads/writes under its /data.
        Path("/data/oneos_genv.sh").write_text(
            "#!/system/bin/sh\n"
            'echo "GENV $*" >> /mnt/state/genv.log\n'
            "exit 0\n")
        os.chmod("/data/oneos_genv.sh", 0o755)
        # The monitoring loop runs only while this flag exists
        # (guest_start creates it before launching the keeper; the
        # hand-over/return removes it to stop the keeper).
        Path("/data/guest_audio.flag").write_text("")
        cls.env = dict(os.environ)
        cls.env["PATH"] = f"/mnt/stubs:{SYS}:/system/xbin"

    @classmethod
    def _mount(cls, args):
        exe = cls.local_bb if Path(cls.local_bb).exists() else cls.bb
        r = subprocess.run([exe] + args, capture_output=True, text=True)
        assert r.returncode == 0, f"{args}: {r.stderr}"

    @classmethod
    def _make_stubs(cls):
        st = cls.base / "stubs"
        # Scripts run after the binds: address state via the /mnt path.
        S = "/mnt/state"
        write_stub(st / "dumpsys", f"""
case "$*" in
  *"--pid media.audio_policy"*) if [ -f {S}/policy_owner ]; then cat {S}/policy_owner; else cat {S}/owner 2>/dev/null; fi ;;
  *"IModule/default"*) echo 4242 ;;
  *"IHalAdapterVendorExtension"*) cat {S}/guest_as_pid 2>/dev/null ;;
  *"media.audio_policy"*) if [ "$(cat {S}/nopol 2>/dev/null)" = 1 ]; then echo "AudioPolicyManager: 0x0"; else echo "AudioPolicyManager: 0x1234"; fi ;;
  *) echo "" ;;
esac
""")
        write_stub(st / "getprop", f"""
case "$1" in
  "") printf '[init.svc.vendor.audio-hal-aidl]: [running]\\n[init.svc.audioserver]: [%s]\\n' "$(cat {S}/host_as 2>/dev/null || echo stopped)" ;;
  init.svc.audioserver) cat {S}/host_as 2>/dev/null || echo stopped ;;
  init.svc.vendor.audio-hal-aidl) echo running ;;
  ro.soc.model|ro.board.platform|ro.hardware) echo kalama ;;
  *) echo "" ;;
esac
""")
        write_stub(st / "service", 'echo "Service $2: found"\n')
        write_stub(st / "logcat", "exit 0\n")
        write_stub(st / "ps", "exit 0\n")
        write_stub(st / "setprop", f'echo "SETPROP $*" >> {S}/fakebb.log\nexit 0\n')
        write_stub(st / "nsenter", f'echo "NSENTER $*" >> {S}/fakebb.log\nexit 0\n')
        write_stub(cls.base / "fakebb.sh",
                   f'echo "BB $*" >> {S}/fakebb.log\nexit 0\n')
        write_stub(cls.base / "audioserver_stub", f"""
echo $$ > {S}/owner
echo $$ > {S}/guest_as_pid
[ "$(cat {S}/allow_register 2>/dev/null)" != 0 ] && echo $$ > {S}/policy_owner
while :; do sleep 2; done
""")

    # -- state helpers (all under /mnt, valid after /data is covered) --
    def _state(self, name, value=None):
        p = self.state / name
        if value is None:
            try:
                return p.read_text().strip()
            except OSError:
                return ""
        p.write_text(value)

    def _fakebb(self):
        try:
            return (self.state / "fakebb.log").read_text()
        except OSError:
            return ""

    def _genv_puts(self):
        try:
            txt = (self.state / "genv.log").read_text()
        except OSError:
            return 0
        return sum("voice_interaction_service" in l and " put " in l
                   for l in txt.splitlines())

    def _spawn(self, argv, **kw):
        p = subprocess.Popen(argv, env=self.env, **kw)
        self.procs.append(p)
        return p

    def _wait_owner(self, pid, timeout=45):
        deadline = time.time() + timeout
        while time.time() < deadline:
            if self._state("owner") == str(pid):
                return True
            time.sleep(0.5)
        return False

    def test_keeper_scenarios(self):
        # Initial guest audioserver (stub): registers itself as owner.
        as0 = self._spawn([f"{SYS}/audioserver"])
        self.assertTrue(self._wait_owner(as0.pid, 10), "stub audioserver never registered")
        self._state("host_as", "stopped")
        self._state("nopol", "0")
        keeper_log = open(self.state / "keeper.log", "ab")
        keeper = self._spawn(
            [f"{SYS}/sh", "/mnt/keeper.sh", str(as0.pid), "/mnt/fakebb.sh"],
            stdout=keeper_log, stderr=subprocess.STDOUT, start_new_session=True)
        time.sleep(15)  # registration path + initial hotword_off settle
        hotword_baseline = self._genv_puts()

        # --- A: policy taken by the host audioserver ---
        hostfake = self._spawn([f"{SYS}/sleep", "300"])
        self._state("policy_owner", str(hostfake.pid))
        self._state("host_as", "running")
        mark = len(self._fakebb())
        deadline = time.time() + 60
        stopped_host = False
        while time.time() < deadline:
            if "ctl.stop audioserver" in self._fakebb()[mark:]:
                stopped_host = True
                break
            time.sleep(0.5)
        if not stopped_host:
            keeper_log.flush()
            self.fail("keeper never stopped host audioserver:\n" +
                      Path(self.state / "keeper.log").read_text(errors="replace")[-1500:])
        window = self._fakebb()[mark:]
        self.assertNotIn("vendor.audio-hal", window,
                         f"policy-taken round bounced the HAL (retake loop):\n{window}")
        # Emulate host init: our stop kills the host audioserver.
        hostfake.kill()
        self._state("host_as", "stopped")
        newpid = None
        deadline = time.time() + 45
        while time.time() < deadline:
            cur = self._state("guest_as_pid")
            if cur and cur != str(as0.pid) and self._state("owner") == cur:
                newpid = int(cur)
                break
            time.sleep(0.5)
        self.assertIsNotNone(newpid, "guest audioserver never re-registered after takeover round")
        os.kill(newpid, 0)  # alive

        # --- C (observed across A): hotword re-check must not re-put ---
        time.sleep(35)  # at least one 30 s re-check cycle
        self.assertEqual(self._genv_puts(), hotword_baseline,
                         "hotword_off re-triggered on empty parses")

        # --- B: guest audioserver dies -> HAL bounce retained ---
        os.kill(newpid, signal.SIGKILL)
        mark = len(self._fakebb())
        deadline = time.time() + 75
        bounced = False
        while time.time() < deadline:
            w = self._fakebb()[mark:]
            if "ctl.stop vendor.audio-hal-aidl" in w and "ctl.start vendor.audio-hal-aidl" in w:
                if w.index("ctl.stop vendor.audio-hal-aidl") < w.index("ctl.start vendor.audio-hal-aidl"):
                    bounced = True
                    break
            time.sleep(0.5)
        self.assertTrue(bounced, f"died round did not bounce HAL stop->start:\n{self._fakebb()[mark:]}")
        final = None
        deadline = time.time() + 45
        while time.time() < deadline:
            cur = self._state("guest_as_pid")
            if cur and int(cur) != newpid and self._state("owner") == cur:
                final = int(cur)
                break
            time.sleep(0.5)
        self.assertIsNotNone(final, "guest audioserver never re-registered after died round")

        # --- A2: stale registration (owner pid dead, registration never
        # takes effect): keeper must stop the restart churn after a few
        # rounds and leave the guest audioserver running. ---
        self._state("allow_register", "0")
        self._state("policy_owner", "999999")
        deadline = time.time() + 120
        stale_logged = False
        while time.time() < deadline:
            keeper_log.flush()
            if "registration stale" in Path(self.state / "keeper.log").read_text(errors="replace"):
                stale_logged = True
                break
            time.sleep(1)
        self.assertTrue(stale_logged, "keeper never gave up on stale registration")
        stable_pid = self._state("guest_as_pid")
        time.sleep(20)
        self.assertEqual(self._state("guest_as_pid"), stable_pid,
                         "keeper kept restarting guest audioserver despite stale cap")
        os.kill(int(stable_pid), 0)  # still alive

        keeper_log.flush()
        log = Path(self.state / "keeper.log").read_text(errors="replace")
        keeper_log.close()
        self.assertNotIn("not found", log, f"keeper hit a missing command:\n{log[-1200:]}")

    @classmethod
    def tearDownClass(cls):
        # Kill the keeper's whole group (it spawns the guest audioserver
        # stubs) plus the current guest stub by pidfile, then unmount
        # (checked), then remove the test dir, then restore SELinux.
        for p in getattr(cls, "procs", []):
            try:
                os.killpg(p.pid, signal.SIGKILL)
            except Exception:
                try:
                    p.kill()
                except Exception:
                    pass
        try:
            gp = int((cls.state / "guest_as_pid").read_text().strip())
            os.kill(gp, signal.SIGKILL)
        except Exception:
            pass
        for args in (["umount", "-l", "/data"],
                     ["umount", "-l", f"{SYS}/audioserver"],
                     ["umount", "-l", "/mnt"]):
            r = subprocess.run([cls.local_bb] + args, capture_output=True, text=True)
            assert r.returncode == 0, f"teardown {args} failed: {r.stderr}"
        shutil.rmtree(cls.base, ignore_errors=True)
        assert not cls.base.exists(), f"teardown left {cls.base} behind"
        if getattr(cls, "prev_enforce", "") == "Enforcing":
            subprocess.run([f"{SYS}/setenforce", "1"], capture_output=True)
            now = subprocess.run([f"{SYS}/getenforce"], capture_output=True, text=True).stdout.strip()
            assert now == "Enforcing", f"SELinux not restored (still {now})"


def main():
    if os.geteuid() == 0 and not os.environ.get("AKEEPSIM_NS"):
        env = dict(os.environ, AKEEPSIM_NS="1")
        argv = ["unshare", "-m", sys.executable, os.path.abspath(__file__)] + sys.argv[1:]
        os.execve(shutil.which("unshare") or "/system/bin/unshare", argv, env)
    unittest.main(verbosity=2)


if __name__ == "__main__":
    unittest.main(verbosity=2) if os.environ.get("AKEEPSIM_NS") else main()
