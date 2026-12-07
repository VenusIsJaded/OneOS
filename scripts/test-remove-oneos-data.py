#!/usr/bin/env python3
"""scripts/remove-oneos-data.sh: the destructive cleaner refuses before it deletes
anything when a session's mount, loop device or session is still there.

The script runs for real against a fake root (ONEOS_TEST_ROOT): fake /proc
mount tables, a fake sysfs loop tree and a stage folder. The shell and the file
tools are the host's; the paths are the fixture's, so nothing outside the
temporary folder is ever touched. The mount points are prefixed like every
other path the script reads under the test root.
"""
import os
import shutil
import subprocess
import tempfile
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / 'scripts/remove-oneos-data.sh'
BOOT = '1234abcd-0000-0000-0000-00000000beef'


def posix(p):
    return str(p).replace(os.sep, '/')


class FakeRoot:
    def __init__(self, base: Path):
        self.base = base
        self.proc = base / 'proc'
        self.data = base / 'data'
        self.tmp = self.data / 'local/tmp'
        self.stage = self.tmp / 'oneos'
        self.sys = base / 'sys'
        for d in (self.proc / '1', self.proc / 'self', self.proc / 'sys/kernel/random', self.tmp, self.sys):
            d.mkdir(parents=True, exist_ok=True)
        (self.proc / 'sys/kernel/random/boot_id').write_text(BOOT + '\n')
        (self.stage / 'data').mkdir(parents=True)
        (self.stage / 'system.raw').write_bytes(b'x' * 1024)
        (self.stage / 'bin').mkdir()
        (self.stage / 'bin/oneos_root.sh').write_text('# script\n')
        self.mounts = [self.mount_line('/', '/')]
        self.write_mounts()

    @staticmethod
    def mount_line(root, point):
        return f'36 35 0:32 {root} {point} rw,relatime shared:1 - tmpfs tmpfs rw\n'

    def write_mounts(self):
        text = ''.join(self.mounts)
        for p in (self.proc / '1/mountinfo', self.proc / 'self/mountinfo'):
            p.write_text(text)

    def add_mount(self, point):
        self.mounts.append(self.mount_line('/', posix(point)))
        self.write_mounts()

    def add_loop(self, backing):
        d = self.sys / 'block/loop0/loop'
        d.mkdir(parents=True, exist_ok=True)
        (d / 'backing_file').write_text(posix(backing))

    def run(self, *args):
        env = dict(os.environ, ONEOS_TEST_ROOT=posix(self.base))
        return subprocess.run(['sh', str(SCRIPT), *args], capture_output=True, text=True, env=env, timeout=60)


@unittest.skipIf(os.geteuid() == 0, 'the script refuses ONEOS_TEST_ROOT as root')
class RemoveOneOsData(unittest.TestCase):
    def setUp(self):
        self.t = tempfile.TemporaryDirectory()
        self.root = FakeRoot(Path(self.t.name))

    def tearDown(self):
        self.t.cleanup()

    def assert_refused(self, before):
        """Nothing moved: the stage and a marker file inside it are still there."""
        self.assertTrue((self.root.stage / 'system.raw').exists())
        self.assertEqual(before, sorted(os.listdir(self.root.tmp)))

    def test_dry_run_lists_and_deletes_nothing(self):
        before = sorted(os.listdir(self.root.tmp))
        r = self.root.run('--dry-run')
        self.assertEqual(0, r.returncode, r.stdout + r.stderr)
        self.assertIn('Would delete /data/local/tmp/oneos', r.stdout)
        self.assertIn('Dry run: nothing deleted.', r.stdout)
        self.assert_refused(before)

    def test_deletes_the_stage_and_leaves_everything_else(self):
        keep = self.root.tmp / 'notes.txt'
        keep.write_text('mine')
        outside = self.root.data / 'local/tmp-not-oneos/keep'
        outside.parent.mkdir(parents=True)
        outside.write_text('mine')
        r = self.root.run()
        self.assertEqual(0, r.returncode, r.stdout + r.stderr)
        self.assertFalse(self.root.stage.exists())
        self.assertEqual('mine', keep.read_text())
        self.assertEqual('mine', outside.read_text())
        # One trash name per renamed folder, and no trash left behind.
        self.assertEqual(['notes.txt'], sorted(os.listdir(self.root.tmp)))
        self.assertIn('One UI and internal storage were not touched.', r.stdout)

    def test_a_bridged_one_ui_folder_refuses(self):
        self.root.add_mount(self.root.data / 'app')
        before = sorted(os.listdir(self.root.tmp))
        r = self.root.run()
        self.assertEqual(1, r.returncode, r.stdout)
        self.assertIn('One UI folders are still bridged from a session', r.stdout)
        self.assert_refused(before)

    def test_a_mount_under_the_stage_refuses(self):
        self.root.add_mount(self.root.stage / 'data/app')
        before = sorted(os.listdir(self.root.tmp))
        r = self.root.run()
        self.assertEqual(1, r.returncode, r.stdout)
        self.assertIn('something is mounted in /data/local/tmp/oneos', r.stdout)
        self.assert_refused(before)

    def test_a_loop_device_on_a_stage_file_refuses(self):
        self.root.add_loop(self.root.stage / 'system.raw')
        before = sorted(os.listdir(self.root.tmp))
        r = self.root.run()
        self.assertEqual(1, r.returncode, r.stdout)
        self.assertIn('a loop device uses a file in /data/local/tmp/oneos', r.stdout)
        self.assert_refused(before)

    def test_a_running_session_refuses(self):
        (self.root.stage / 'guest_props.boot').write_text(f'{BOOT}\n')
        before = sorted(os.listdir(self.root.tmp))
        r = self.root.run()
        self.assertEqual(1, r.returncode, r.stdout)
        self.assertIn('has a session running', r.stdout)
        self.assert_refused(before)

    def test_this_boots_unreturned_session_refuses_even_with_force(self):
        (self.root.stage / 'persist_session.active').write_text(f'boot_id={BOOT}\nformat=coloros\n')
        before = sorted(os.listdir(self.root.tmp))
        r = self.root.run('--force')
        self.assertEqual(1, r.returncode, r.stdout)
        self.assertIn('holds a session of this boot that never returned', r.stdout)
        self.assert_refused(before)

    def test_an_older_unreturned_session_needs_force(self):
        (self.root.stage / 'persist_session.active').write_text('boot_id=an-older-boot\nformat=coloros\n')
        before = sorted(os.listdir(self.root.tmp))
        r = self.root.run()
        self.assertEqual(1, r.returncode, r.stdout)
        self.assertIn('holds a session that never returned to One UI', r.stdout)
        self.assert_refused(before)
        r = self.root.run('--force')
        self.assertEqual(0, r.returncode, r.stdout + r.stderr)
        self.assertFalse(self.root.stage.exists())

    def test_an_unknown_option_refuses(self):
        r = self.root.run('--all')
        self.assertEqual(1, r.returncode, r.stdout)
        self.assertIn('unknown option', r.stdout)

    def test_a_symlinked_stage_is_left_alone_and_its_target_kept(self):
        target = self.root.data / 'local/real-stage'
        target.mkdir(parents=True)
        (target / 'system.raw').write_bytes(b'y' * 10)
        shutil.rmtree(self.root.stage)
        os.symlink(posix(target), self.root.stage)
        r = self.root.run()
        self.assertEqual(0, r.returncode, r.stdout + r.stderr)
        self.assertIn('Left alone (not a root-owned folder): /data/local/tmp/oneos', r.stdout)
        self.assertTrue((target / 'system.raw').exists())
        self.assertTrue(self.root.stage.is_symlink())

    def test_an_old_copy_is_recognized_by_its_own_name(self):
        old = self.root.tmp / f'oneos.old-{int(time.time()) - 60}-3'
        old.mkdir()
        (old / 'system.raw').write_bytes(b'z')
        odd = self.root.tmp / 'oneos.old-notadate'
        odd.mkdir()
        r = self.root.run('--dry-run')
        self.assertEqual(0, r.returncode, r.stdout)
        self.assertIn(f'Would delete /data/local/tmp/{old.name}', r.stdout)
        self.assertNotIn(odd.name, r.stdout)


if __name__ == '__main__':
    unittest.main()
