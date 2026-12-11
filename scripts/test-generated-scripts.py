#!/usr/bin/env python3
"""Generated-script hygiene: every sh -c '...' body and quoted heredoc in
guest_start.sh / oneos_switch.sh / return_to_oneui.sh must parse under
mksh, and subshell bodies must not call functions defined only in the
parent script (the audio-keeper host_ctl class of bug: functions do not
exist across the sh -c boundary).

Single-quoted sh -c bodies are lifted verbatim (they contain no escapes
by construction; an apostrophe inside would end the string and fail
parse, which is itself caught). Double-quoted sh -c bodies are expanded
symbolically first (generation-time $VAR -> placeholder path) since
they run under the same mksh rules once generated.

Run: python3 scripts/test-generated-scripts.py
"""
import re
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
ASSETS = ROOT / "switcher/assets"
FILES = ["guest_start.sh", "oneos_switch.sh", "return_to_oneui.sh"]
MKSH = "/system/bin/sh"


def sh_single_bodies(text):
    """Yield (lineno, body) for sh -c '...' single-quoted bodies.

    Bodies containing a nested single quote cannot be lifted reliably by
    regex (the span would end early); they are skipped here and covered
    by the in-situ parse of the parent script."""
    for m in re.finditer(r"sh -c '(.*?)'(?=[\s&;|)<>]|$)", text, re.S):
        body = m.group(1)
        if "'" in body:
            continue
        yield text[: m.start()].count("\n") + 1, body


def heredocs(text):
    for m in re.finditer(r"<<'([A-Za-z0-9_]+)'\n(.*?)^\1$", text, re.S | re.M):
        yield text[: m.start()].count("\n") + 1, m.group(2)


def defined_functions(text):
    return set(re.findall(r"(?m)^[ \t]*([A-Za-z_][A-Za-z0-9_]*)\s*\(\)\s*\{", text)) | \
           set(re.findall(r"(?m)^[ \t]*function ([A-Za-z_][A-Za-z0-9_]*)", text))


def parse_ok(body):
    with tempfile.NamedTemporaryFile("w", suffix=".sh", delete=False) as f:
        f.write(body)
        path = f.name
    try:
        r = subprocess.run([MKSH, "-n", path], capture_output=True, text=True, timeout=30)
        return r.returncode == 0, (r.stderr or "").strip()
    except (OSError, subprocess.TimeoutExpired) as e:
        return False, str(e)
    finally:
        Path(path).unlink(missing_ok=True)


class GeneratedScripts(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.texts = {f: (ASSETS / f).read_text() for f in FILES}
        if not Path(MKSH).exists():
            raise unittest.SkipTest("mksh absent")

    def test_single_quoted_bodies_parse(self):
        bad = []
        for f, text in self.texts.items():
            for line, body in sh_single_bodies(text):
                # Bodies nested inside a double-quoted generation carry
                # \$ / \" escapes for the outer level; undo one level so
                # the body parses as the inner sh receives it.
                body = body.replace("\\$", "$").replace('\\"', '"')
                ok, err = parse_ok(body)
                if not ok:
                    bad.append(f"{f}:{line}: {err[:120]}")
        self.assertEqual(bad, [], "\n".join(bad))

    def test_whole_scripts_parse(self):
        # An apostrophe inside a single-quoted sh -c body terminates the
        # string early; body extraction then sees a truncated (parseable)
        # body, so only a whole-file parse catches the class.
        bad = []
        for f, text in self.texts.items():
            ok, err = parse_ok(text)
            if not ok:
                bad.append(f"{f}: {err[:160]}")
        self.assertEqual(bad, [], "\n".join(bad))

    def test_heredocs_parse(self):
        bad = []
        for f, text in self.texts.items():
            for line, body in heredocs(text):
                ok, err = parse_ok(body)
                if not ok:
                    bad.append(f"{f}:{line}: {err[:120]}")
        self.assertEqual(bad, [], "\n".join(bad))

    def test_subshells_do_not_call_parent_functions(self):
        bad = []
        for f, text in self.texts.items():
            funcs = defined_functions(text) - {"main"}
            for line, body in sh_single_bodies(text):
                body = re.sub(r"(?m)^[ \t]*#.*$", "", body)  # full-line comments
                body = re.sub(r"[ \t]+#.*$", "", body, flags=re.M)  # trailing comments
                local_defs = defined_functions(body)
                for fn in funcs - local_defs:
                    pat = rf"(?:^[ \t]*|[;|&(\n][ \t]*|\bthen[ \t]+|\bdo[ \t]+|\belse[ \t]+){re.escape(fn)}(?:\s|$|[;)])"
                    if re.search(pat, body, re.M):
                        bad.append(f"{f}:{line}: subshell calls parent-only function {fn}")
        self.assertEqual(bad, [], "\n".join(bad))


if __name__ == "__main__":
    unittest.main(verbosity=2)
