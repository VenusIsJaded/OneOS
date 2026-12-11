#!/usr/bin/env python3
"""Private property domain wiring (rewrite 2): prepare binds the seeded
areas, guest_props queues+seeds instead of writing the shared area, and
guest_start serves the broker socket bind-mounted in-namespace."""
from pathlib import Path
import unittest

ROOT = Path(__file__).resolve().parents[1]
PREPARE = (ROOT / 'switcher/assets/guest_prepare.sh').read_text()
PROPS = (ROOT / 'switcher/assets/guest_props.sh').read_text()
START = (ROOT / 'switcher/assets/guest_start.sh').read_text()


class PropDomainWiring(unittest.TestCase):
    def test_prepare_binds_private_areas_and_saved_host_socket(self):
        self.assertIn('mount -t tmpfs -o size=128m,mode=755', PREPARE)
        self.assertIn('cp -a /dev/__properties__/. "$STAGE/prop_areas/"', PREPARE)
        self.assertIn('mount --bind "$STAGE/prop_areas" "$ROOTFS/dev/__properties__"', PREPARE)
        self.assertIn('mount --bind /dev/socket/property_service "$ROOTFS/dev/socket/.oneos_host_property_service"', PREPARE)
        self.assertIn(': > "$STAGE/prop_domain.active"', PREPARE)
        self.assertIn('ONEOS_PROP_DOMAIN:-1', PREPARE)
        # The guest-side broker binary is staged next to su.
        self.assertIn('oneos_prop_broker', PREPARE)

    def test_props_queues_and_seeds_in_domain_mode(self):
        self.assertIn('PROP_SEED_QUEUE="$STAGE/guest_props.seed"', PROPS)
        self.assertIn('printf \'%s=%s\\n\' "$1" "$2" >> "$PROP_SEED_QUEUE"', PROPS)
        self.assertIn('"$STAGE/guest_root" --prop-seed "$PROP_AREAS" "$NEW"', PROPS)
        self.assertIn('.prop_domain_rp.sh', PROPS)
        self.assertIn('PROP_DOMAIN_LIVE=1', PROPS)

    def test_props_domain_guards_skip_shared_area_work(self):
        self.assertIn('private property domain: the host\'s props were never touched, nothing to restore', PROPS)
        self.assertIn('private property domain: session property store not used', PROPS)
        self.assertIn('private property domain: One UI\'s persist props were never changed, nothing to restore', PROPS)

    def test_cppreopt_first_boot_wait_disabled(self):
        # ro.cp_system_other_odex must reach the guest as 0 in both modes:
        # any image value is stripped from the batch, domain mode seeds 0
        # (over the host's copied 1), legacy mode overrides and records
        # One UI's value for the return.
        self.assertIn('ONEOS_GUEST_CPPREOPT:-1', PROPS)
        self.assertIn('rp_set_mem ro.cp_system_other_odex 0', PROPS)
        self.assertIn(r"/^ro\.cp_system_other_odex=/d", PROPS)
        self.assertIn('echo "ro.cp_system_other_odex=$hv" >> "$OVR"', PROPS)

    def test_start_binds_broker_socket_in_namespace_only(self):
        self.assertIn('--prop-broker /dev/socket/.oneos_prop_broker.sock /dev/__properties__', START)
        # ctl.* forwards reach the host socket through init's root: the
        # side-name bind (prepare's namespace) never arrived here.
        self.assertIn('/proc/1/root/dev/socket/property_service', START)
        self.assertIn('mount --bind /dev/socket/.oneos_prop_broker.sock /dev/socket/property_service', START)
        # The bind comes from busybox mount (toybox tries a loop device for sockets).
        self.assertIn('$BB mount --bind /dev/socket/.oneos_prop_broker.sock', START)

    def test_bootanim_init_svc_prop_emulated(self):
        # WMS polls init.svc.bootanim (SystemService.isRunning) before
        # enabling the screen; the shell-launched bootanimation must set it
        # running at launch and stopped at exit in domain mode, or a stale
        # copied "running" strands boot at the 30 s BOOT TIMEOUT.
        self.assertIn('setprop init.svc.bootanim running', START)
        self.assertIn('setprop init.svc.bootanim stopped', START)
        self.assertIn('wait $ANIM_PID', START)
        self.assertIn('[ -e /dev/__properties__/.oneos_domain ]', START)

    def test_audio_keeper_defines_own_host_ctl(self):
        # The keeper is a separate sh -c body: parent-shell functions do
        # not exist there. Its recovery block calls host_ctl, so the body
        # must define it (from its own $2 busybox arg) before first use;
        # bare calls logged "host_ctl: not found" and silently skipped the
        # HAL/audioserver stops on 2026-12-10.
        seg = START.split("$BB sh -c 'as=$1", 1)[1].split("done' sh", 1)[0]
        self.assertIn("bb=$2", seg)
        self.assertIn('host_ctl() { $bb nsenter', seg)
        self.assertLess(seg.index("host_ctl() {"), seg.index("host_ctl stop"))
        self.assertIn("$bb nsenter -t 1 -m /system/bin/setprop ctl.start audioserver", seg)

    def test_keeper_policy_taken_skips_hal_bounce(self):
        # A policy-taken recovery must not bounce the HALs: ctl.start on
        # the HAL makes host init restart its audioserver (onrestart),
        # which retakes media.audio_policy seconds later -- the bounce
        # itself sustained a 12-round restart loop once host_ctl worked.
        seg = START.split("$BB sh -c 'as=$1", 1)[1].split("done' sh", 1)[0]
        self.assertIn('case "$why" in "media.audio_policy taken") hs="" ;; esac', seg)
        # Empty appops parse (binder churn) must not re-trigger hotword_off.
        self.assertIn('[ -n "$hop" ] && ! echo "$hop" | grep -q ignore', seg)

    def test_binder_domain_wiring_is_opt_in(self):
        self.assertIn('ONEOS_BINDER_DOMAIN:-0', PREPARE)
        self.assertIn('--binderfs-add /dev/binderfs binder2', PREPARE)
        self.assertIn('.oneos_binder_domain', PREPARE)
        self.assertIn('.oneos_binder_domain', START)
        self.assertIn('/system/bin/servicemanager', START)


if __name__ == '__main__':
    unittest.main()
