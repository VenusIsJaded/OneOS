#!/usr/bin/env python3
"""Service-existence audit: every init.svc.<name> the switch scripts
poll, and every ctl.* target they command, must either exist in the
host's init definitions, exist live (getprop), or be referenced only
behind an existence guard ([ -n "$(getprop init.svc.X)" ]).

Catches the silent-no-op class: ctl.start/stop/restart of a service
that init has never heard of fails without any log line in scripts
that don't check. Runs offline against the host's .rc files + live
prop table. Guest-side definitions are image-specific and covered
by the extractor-based check in test-gueststart-sim.py's domain.

Run: python3 scripts/test-service-existence.py   (root for live props)
"""
import re
import subprocess
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ["guest_start.sh", "oneos_switch.sh", "return_to_oneui.sh", "guest_prepare.sh"]
HOST_RC_GLOBS = ["/system/etc/init/*.rc", "/vendor/etc/init/*.rc",
                 "/odm/etc/init/*.rc", "/product/etc/init/*.rc"]


def host_services():
    out = set()
    for pat in HOST_RC_GLOBS:
        for rc in Path("/").glob(pat.lstrip("/")):
            try:
                for m in re.finditer(r"(?m)^service (\S+)", rc.read_text(errors="replace")):
                    out.add(m.group(1))
            except OSError:
                continue
    return out


def live_services():
    try:
        out = subprocess.run(["getprop"], capture_output=True, text=True, timeout=30).stdout
    except Exception:
        return set()
    return set(re.findall(r"^\[init\.svc\.([^\]]+)\]:", out, re.M))


def references():
    """name -> (guarded: bool, files: set). A reference counts as guarded
    when the same line (or the enclosing if/case) tests the prop for
    non-emptiness or a running state before acting on it."""
    refs = {}
    for f in SCRIPTS:
        text = (ROOT / "switcher/assets" / f).read_text()
        lines = text.splitlines()
        for i, line in enumerate(lines):
            code = line.split("#", 1)[0] if not line.lstrip().startswith("#") else ""
            for m in re.finditer(r"init\.svc\.([A-Za-z0-9_.\-]+)", code):
                name = m.group(1)
                # Pure diagnostic reads (echo/log lines) cannot no-op
                # anything: the prop is unnamed in the output either way.
                if re.search(r"\becho\b", code) and "ctl." not in code and "host_ctl" not in code:
                    continue
                ctx = "\n".join(lines[max(0, i - 3): i + 1])
                guarded = bool(re.search(
                    r"(-n\s+\"\$\((?:getprop|base_prop) init\.svc\." + re.escape(name) +
                    r"\)\"|init\.svc\." + re.escape(name) + r"[^)]*\)\s*\)?\s*in\s|"
                    r"init\.svc\." + re.escape(name) + r"\)\"?\s*(=|!=))", ctx))
                refs.setdefault(name, [False, set()])
                refs[name][0] = refs[name][0] or guarded
                refs[name][1].add(f)
            for m in re.finditer(
                    r"(?:host_ctl|ctl\.(?:start|stop|restart))\s+\"?([A-Za-z0-9_.\-]+)", code):
                name = m.group(1)
                if name in ("stop", "start", "restart") or "$" in name:
                    continue
                refs.setdefault(name, [False, set()])
                refs[name][1].add(f)
    return refs


class ServiceExistence(unittest.TestCase):
    def test_every_reference_resolves_or_is_guarded(self):
        defined = host_services() | live_services()
        bad = []
        for name, (guarded, files) in sorted(references().items()):
            if name in defined or guarded:
                continue
            bad.append(f"{name} ({', '.join(sorted(files))})")
        self.assertEqual(bad, [], "unguarded references to undefined services:\n" + "\n".join(bad))


if __name__ == "__main__":
    unittest.main(verbosity=2)
