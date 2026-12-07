#!/usr/bin/env python3
"""scripts/stage-migrate.sh: deploy's rename of the stage's names up to OneOS 0.3.6.

Runs the shipped script for real against a fake root (ONEOS_TEST_ROOT), with the
real switcher/assets/bridges.sh, and checks the refusals the root script's
migrate_legacy makes: a busy (mounted, loop-backed, bridged or running) stage
keeps its name and stops the deploy, a second stage at the new name stops it,
and old copies are renamed only when idle. Nothing outside the temporary
folder is touched.
"""
import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / 'scripts/stage-migrate.sh'
BRIDGES = ROOT / 'switcher/assets/bridges.sh'
BOOT = '1234abcd-0000-0000-0000-00000000beef'


def posix(p):
    return str(p).replace(os.sep, '/')


class FakeRoot:
    def __init__(self, base: Path):
        self.base = base
        self.proc = base / 'proc'
        self.tmp = base / 'data/local/tmp'
        self.stage = self.tmp / 'oneos'
        self.legacy = self.tmp / 'lineage_stage'
        self.sys = base / 'sys'
        for d in (self.proc / '1', self.proc / 'self', self.proc / 'sys/kernel/random', self.tmp, self.sys):
            d.mkdir(parents=True, exist_ok=True)
        (self.proc / 'sys/kernel/random/boot_id').write_text(BOOT + '\n')
        self.mounts = [f'36 35 0:32 / / rw,relatime shared:1 - tmpfs tmpfs rw\n']
        self.write_mounts()

    def write_mounts(self):
        text = ''.join(self.mounts)
        for p in (self.proc / '1/mountinfo', self.proc / 'self/mountinfo'):
            p.write_text(text)

    def add_mount(self, point):
        self.mounts.append(f'36 35 0:32 / {posix(point)} rw,relatime shared:1 - tmpfs tmpfs rw\n')
        self.write_mounts()

    def add_loop(self, backing):
        d = self.sys / 'block/loop0/loop'
        d.mkdir(parents=True, exist_ok=True)
        (d / 'backing_file').write_text(posix(backing))

    def make_legacy(self):
        (self.legacy / 'bin').mkdir(parents=True)
        (self.legacy / 'bin/oneos_root.sh').write_text('exit 9\n')
        (self.legacy / 'system.raw').write_bytes(b'x' * 64)
        return self.legacy

    def run(self, *args):
        env = dict(os.environ, ONEOS_TEST_ROOT=posix(self.base))
        return subprocess.run(['sh', str(SCRIPT), *args], capture_output=True, text=True, env=env, timeout=60)

    def last(self, r):
        return r.stdout.strip().split('\n')[-1]


@unittest.skipIf(os.geteuid() == 0, 'the script refuses ONEOS_TEST_ROOT as root')
class StageMigrate(unittest.TestCase):
    def setUp(self):
        self.t = tempfile.TemporaryDirectory()
        self.root = FakeRoot(Path(self.t.name))

    def tearDown(self):
        self.t.cleanup()

    def test_no_legacy_stage_is_ok(self):
        r = self.root.run(str(BRIDGES))
        self.assertEqual(0, r.returncode, r.stdout + r.stderr)
        self.assertEqual('stage-migrate: ok', self.root.last(r))

    def test_an_idle_legacy_stage_becomes_the_oneos_stage(self):
        self.root.make_legacy()
        r = self.root.run(str(BRIDGES))
        self.assertEqual(0, r.returncode, r.stdout + r.stderr)
        self.assertEqual('stage-migrate: ok', self.root.last(r))
        self.assertTrue((self.root.stage / 'bin/oneos_root.sh').is_file())
        self.assertFalse(self.root.legacy.exists())

    def test_a_bridged_one_ui_folder_keeps_the_stage_and_stops_the_deploy(self):
        self.root.make_legacy()
        self.root.add_mount(self.root.base / 'data/app')
        r = self.root.run(str(BRIDGES))
        self.assertEqual(2, r.returncode, r.stdout)
        self.assertIn('still bridged from a session', r.stdout)
        self.assertEqual('stage-migrate: refused', ' '.join(self.root.last(r).split()[:2]))
        self.assertTrue(self.root.legacy.is_dir())
        self.assertFalse(self.root.stage.exists())

    def test_a_mount_under_the_legacy_stage_refuses(self):
        self.root.make_legacy()
        self.root.add_mount(self.root.legacy / 'data/user')
        r = self.root.run(str(BRIDGES))
        self.assertEqual(2, r.returncode, r.stdout)
        self.assertIn('something is mounted in it', r.stdout)
        self.assertTrue(self.root.legacy.is_dir())

    def test_a_loop_device_on_a_legacy_file_refuses(self):
        self.root.make_legacy()
        self.root.add_loop(self.root.legacy / 'system.raw')
        r = self.root.run(str(BRIDGES))
        self.assertEqual(2, r.returncode, r.stdout)
        self.assertIn('a loop device uses a file in it', r.stdout)
        self.assertTrue(self.root.legacy.is_dir())

    def test_a_session_of_this_boot_refuses(self):
        self.root.make_legacy()
        (self.root.legacy / 'persist_session.active').write_text(f'boot_id={BOOT}\n')
        r = self.root.run(str(BRIDGES))
        self.assertEqual(2, r.returncode, r.stdout)
        self.assertIn('it had a session in this boot', r.stdout)
        self.assertTrue(self.root.legacy.is_dir())

    def test_both_stages_exist_refuses_and_names_both(self):
        self.root.make_legacy()
        self.root.stage.mkdir()
        r = self.root.run(str(BRIDGES))
        self.assertEqual(2, r.returncode, r.stdout)
        self.assertIn('and /data/local/tmp/lineage_stage (the stage\'s path up to OneOS 0.3.6) exist', r.stdout)
        self.assertTrue(self.root.legacy.is_dir())
        self.assertTrue(self.root.stage.is_dir())

    def test_a_symlinked_legacy_stage_is_left_alone(self):
        # Not a stage (the app's migrate_legacy and this script both only take real root folders), so it is
        # neither renamed nor refused: the deploy proceeds and the link stays exactly where it was.
        target = self.root.base / 'data/local/real-stage'
        target.mkdir(parents=True)
        (target / 'system.raw').write_bytes(b'y')
        os.symlink(posix(target), self.root.legacy)
        r = self.root.run(str(BRIDGES))
        self.assertEqual(0, r.returncode, r.stdout)
        self.assertEqual('stage-migrate: ok', self.root.last(r))
        self.assertTrue((target / 'system.raw').exists())
        self.assertTrue(self.root.legacy.is_symlink())

    def test_old_copies_are_renamed_only_while_idle(self):
        self.root.make_legacy()  # an existing stage at the new name is not needed for the copies
        idle = self.root.tmp / 'lineage_stage.old-1792000000-7'
        idle.mkdir()
        (idle / 'system.raw').write_bytes(b'x')
        busy = self.root.tmp / 'lineage_stage.trash-1792000100'
        busy.mkdir()
        self.root.add_mount(busy / 'data')
        odd = self.root.tmp / 'lineage_stage.old-notadate'
        odd.mkdir()
        r = self.root.run(str(BRIDGES))
        self.assertIn(f'renamed lineage_stage.old-1792000000-7 to oneos.old-1792000000-7', r.stdout)
        self.assertTrue((self.root.tmp / 'oneos.old-1792000000-7').is_dir())
        self.assertIn(f'{busy.name} keeps its name for now', r.stdout)
        self.assertTrue(busy.is_dir())
        self.assertTrue(odd.is_dir())
        self.assertEqual('stage-migrate: ok', self.root.last(r))

    def test_an_old_copy_keeps_its_name_when_the_new_one_exists(self):
        idle = self.root.tmp / 'lineage_stage.old-1792000000'
        idle.mkdir()
        (self.root.tmp / 'oneos.old-1792000000').mkdir()
        r = self.root.run(str(BRIDGES))
        self.assertIn('lineage_stage.old-1792000000 keeps its name: oneos.old-1792000000 exists', r.stdout)
        self.assertTrue(idle.is_dir())

    def test_a_missing_or_bridgeless_file_is_refused(self):
        r = self.root.run(str(self.root.base / 'nope.sh'))
        self.assertEqual(2, r.returncode, r.stdout)
        self.assertIn('usage: stage-migrate <bridges.sh>', r.stdout)
        empty = self.root.base / 'empty.sh'
        empty.write_text('# no bridges here\n')
        r = self.root.run(str(empty))
        self.assertEqual(2, r.returncode, r.stdout)
        self.assertIn('lists no bridges', r.stdout)

    def test_the_bridges_file_is_read_not_executed(self):
        # It runs as root and the file sits in shell-writable /data/local/tmp during a deploy: only the
        # BRIDGES= line may be taken from it, whatever else it holds.
        marker = self.root.base / 'executed'
        file = self.root.base / 'hostile.sh'
        file.write_text(f'touch {posix(marker)}\nBRIDGES="app:app"\n')
        self.root.make_legacy()
        r = self.root.run(str(file))
        self.assertEqual(0, r.returncode, r.stdout + r.stderr)
        self.assertEqual('stage-migrate: ok', self.root.last(r))
        self.assertFalse(marker.exists())
        # A command inside the value is just a path word too.
        file.write_text('BRIDGES="app:app $(touch ' + posix(marker) + ')"\n')
        r = self.root.run(str(file))
        self.assertEqual(0, r.returncode, r.stdout + r.stderr)
        self.assertFalse(marker.exists())


if __name__ == '__main__':
    unittest.main()
