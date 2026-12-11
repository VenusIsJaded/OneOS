#!/usr/bin/env python3
"""UI activator generation: the <<UIACT heredoc in oneos_switch.sh must
render to a script mksh can parse in full.

The heredoc is unquoted, so \\" in the source survives literally into
the generated file. At top level that is mostly harmless literal-quote
noise in words, but a bare '(' after it (echo \"... (was ...)\" ) is a
syntax error that kills the activator mid-script -- every section
after it (blur defaults, EDM stub, cache quotas...) silently never
runs. Three such lines shipped in 0.5.66-0.5.68 (activator log:
"line 311: syntax error: unexpected '('").

This renders the heredoc offline with dummy values for every
generation-time variable, then parses the result under mksh.

Run: python3 scripts/test-activator-generation.py
"""
import os
import re
import subprocess
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SWITCH = ROOT / "switcher/assets/oneos_switch.sh"
MKSH = "/system/bin/sh"


def heredoc_body(text: str) -> str:
    lines = text.split("\n")
    start = next(i for i, l in enumerate(lines) if re.search(r"<<UIACT\s*$", l))
    end = next(i for i in range(start + 1, len(lines)) if lines[i] == "UIACT")
    return "\n".join(lines[start + 1:end]) + "\n"


def generation_vars(body: str) -> dict:
    """Values for variables the outer shell expands at generation time:
    unescaped $VAR / ${VAR} (not ${VAR:-...}, not \\$Var-style escapes,
    not $(...) command substitutions, which execute for real)."""
    names = set(re.findall(r"(?<![\\$])\$([A-Za-z_][A-Za-z0-9_]*)", body))
    names |= set(re.findall(r"(?<![\\$])\$\{([A-Za-z_][A-Za-z0-9_]*)\}", body))
    names.discard("")
    return {n: "x" for n in names}


class ActivatorGeneration(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        if not Path(MKSH).exists():
            raise unittest.SkipTest("mksh absent")

    def test_generated_activator_parses(self):
        body = heredoc_body(SWITCH.read_text())
        env = generation_vars(body)
        env.update({"STAGE": "/stage", "BB": "/bin/busybox", "PID": "1"})
        assigns = "\n".join(f"{k}={v}" for k, v in sorted(env.items()))
        # The body itself is the heredoc content; wrap it verbatim.
        script = assigns + '\ncat > "$1" <<UIACT\n' + body + "UIACT\n"
        with tempfile.TemporaryDirectory() as td:
            gen_path = Path(td) / "gen.sh"
            out_path = Path(td) / "ui_activator.sh"
            gen_path.write_text(script)
            r = subprocess.run([MKSH, str(gen_path), str(out_path)],
                               capture_output=True, text=True, timeout=60)
            self.assertEqual(r.returncode, 0, f"generation failed: {r.stderr[:300]}")
            self.assertTrue(out_path.exists())
            r = subprocess.run([MKSH, "-n", str(out_path)],
                               capture_output=True, text=True, timeout=60)
            self.assertEqual(r.returncode, 0,
                             f"generated activator does not parse: {r.stderr[:300]}")


if __name__ == "__main__":
    unittest.main(verbosity=2)
