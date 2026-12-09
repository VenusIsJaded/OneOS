#!/usr/bin/env python3
"""guest_start.sh: odrefresh compiles in the background from derive_classpath
and is waited for at the odrefresh step, so the service bring-up overlaps it
(rewrite 4 of docs/performance-rewrites.md)."""
from pathlib import Path
import re
import unittest

ROOT = Path(__file__).resolve().parents[1]
SRC = (ROOT / 'switcher/assets/guest_start.sh').read_text()


class OdrefreshOverlap(unittest.TestCase):
    def test_background_start_precedes_service_bringup_and_wait_precedes_zygote(self):
        bg = SRC.index('( odrefresh_compile;')
        derive = SRC.index('derive_classpath:')
        sf = SRC.index('/system/bin/surfaceflinger')
        wait = SRC.index('wait "$ODR_BG_PID"')
        zygote = SRC.index('exec /data/zygote_exec')
        self.assertLess(derive, bg)
        self.assertLess(bg, sf)
        self.assertLess(bg, wait)
        self.assertLess(wait, zygote)

    def test_fast_path_and_gates_still_exist(self):
        self.assertIn('ODR_FAST=1', SRC)
        self.assertIn('ONEOS_GUEST_JIT_ZYGOTE', SRC)
        self.assertIn('odrefresh fast-path: boot.art/boot.oat current', SRC)
        self.assertIn('echo "$GCNOW" > "$ADC/oneos_gc"', SRC)
        # The compile attempts themselves are unchanged in shape.
        self.assertIn('timeout 300 "$ODR" --compile', SRC)
        self.assertIn('timeout 300 "$ODR" --force-compile', SRC)
        self.assertIn('timeout 240 "$ODR" --force-compile', SRC)

    def test_result_files_round_trip_the_background_compile(self):
        for f in ('odrefresh.rc', 'odrefresh.cc', 'odrefresh.t0'):
            self.assertIn(f'/data/{f}', SRC)


if __name__ == '__main__':
    unittest.main()
