#!/usr/bin/env python3
"""Run a chain of smali patchers against one decoded tree in one interpreter.

make-overlays.sh used to fork ``python3 -I <patcher>`` per patcher (111
interpreter starts per build, each re-walking the same decoded tree). This
host loads each patcher module by path (importlib) and runs it in-process,
sequentially, in chain order -- order is load-bearing (guest_local_lock.py
must run after guest_no_gatekeeper.py's loop). Fail-closed like the shell
chain: the first patcher that fails stops the chain and nothing is rebuilt.

How a patcher is run (``--mode auto``, the default):

1. Flag arguments (``--only``, ``--callers``...) go through the patcher's own
   ``__main__`` block via runpy with ``sys.argv`` set exactly as the shell
   passed it -- those blocks translate flags into ``main()`` arguments
   (constants, sets) that a signature call cannot reproduce.
2. Otherwise the module is imported and ``main`` is called positionally when
   its signature accepts the given arguments (``main(root)``,
   ``main(root, helper)``, ``main(root, *tables)``, ``main(kind, root)``,
   and argv-style ``main()`` patchers, which read the ``sys.argv`` the host
   sets before calling). If the signature needs more than the shell gave it
   (``guest_local_lock.main(root, helper)`` relies on its ``__main__`` block
   for the default helper), the ``__main__`` block runs via runpy instead.
3. If importing a patcher fails in-process (top-level state, ``__file__``
   assumptions), that patcher alone falls back to a subprocess and the report
   says so. Once a patcher's body has started, an exception is a genuine
   patcher failure (its subprocess twin would fail identically on a tree the
   in-process attempt may already have half-patched), so the chain stops.

Isolation between patchers matches fresh interpreters: each patcher is
loaded fresh under a unique module name, ``sys.path`` is restored after it,
and modules it imported from its own directory (sibling helpers such as
``guest_local_lock`` imported by ``guest_local_lock_hat``) are evicted from
``sys.modules`` so the next patcher re-imports them clean.

Optional prefilter: a patcher module that defines ``TOKEN``/``TOKENS`` and
``TOKEN_OPTIONAL = True`` opts in to a ``bytes.find`` pre-scan -- the host
scans the tree's .smali files once per token (shared across the chain) and
skips the patcher when no token is present anywhere. No in-tree patcher sets
the opt-in today (``camera_aux_id_filter.MARKER`` is an output annotation,
not an input token), so real chains are unaffected; patchers that must fail
closed when their anchor is missing must NOT opt in.

Stdout is the union of the patchers' stdouts in order (the changed smali
dirs, as the shell chain produced); diagnostics stay on stderr. Each
patcher's mode is reported on stderr and, with ``--report``, as TSV lines
``patcher<TAB>mode<TAB>detail``.

Chain specification, either a TSV spec file (field 1 is the patcher path,
the rest are its arguments exactly as the shell would pass them)::

    patch-host.py --spec chain.tsv [--mode auto|host|subprocess] [--report F]

or direct argv with a ``{root}`` placeholder::

    patch-host.py --tree ROOT [--mode ...] P1 [ARGS...] -- P2 [ARGS...]

``--mode subprocess`` runs every patcher as a child ``python3 -I`` process
(legacy semantics; used when collecting a chain for the cache key but not
hosting it). ``--mode host`` is auto without the subprocess fallback on
import failure (import failures then fail the chain).
"""
import contextlib
import importlib.util
import inspect
import io
import os
import runpy
import subprocess
import sys

_counter = [0]
_token_files = {}


def _report(report_path, patcher, mode, detail=""):
    line = f"patch-host: {os.path.basename(patcher)} via {mode}" + (f" ({detail})" if detail else "")
    print(line, file=sys.stderr)
    if report_path:
        with open(report_path, "a") as f:
            f.write(f"{patcher}\t{mode}\t{detail}\n")


def _evict_new_modules(before, patcher_dir):
    for name in list(sys.modules):
        if name in before:
            continue
        mod = sys.modules.get(name)
        mod_file = getattr(mod, "__file__", None)
        if mod_file and os.path.dirname(os.path.abspath(mod_file)) == patcher_dir:
            del sys.modules[name]


def _tree_root_for(args):
    for arg in args:
        if os.path.isdir(arg):
            return arg
    return None


def _prefilter_skip(module, args):
    """True when the module opted in and none of its tokens occur in the tree."""
    tokens = []
    for attr in ("TOKEN", "TOKENS"):
        value = getattr(module, attr, None)
        if value is None:
            continue
        if isinstance(value, (list, tuple, set)):
            tokens.extend(value)
        else:
            tokens.append(value)
    if not tokens or not getattr(module, "TOKEN_OPTIONAL", False):
        return False
    root = _tree_root_for(args)
    if root is None:
        return False
    token_bytes = [t.encode() if isinstance(t, str) else bytes(t) for t in tokens]
    for token in token_bytes:
        key = (root, token)
        if key not in _token_files:
            found = []
            for dirpath, _dirs, files in os.walk(root):
                for name in files:
                    if not name.endswith(".smali"):
                        continue
                    path = os.path.join(dirpath, name)
                    try:
                        with open(path, "rb") as fh:
                            data = fh.read()
                    except OSError:
                        continue
                    if data.find(token) >= 0:
                        found.append(path)
            _token_files[key] = found
        if _token_files[key]:
            return False
    return True


def _load_module(patcher):
    _counter[0] += 1
    stem = os.path.splitext(os.path.basename(patcher))[0].strip("_") or "patcher"
    name = f"_oneos_patch_{stem}_{_counter[0]}"
    spec = importlib.util.spec_from_file_location(name, patcher)
    if spec is None or spec.loader is None:
        raise ImportError(f"cannot load {patcher}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    try:
        spec.loader.exec_module(module)
    except BaseException:
        sys.modules.pop(name, None)
        raise
    return module, name


def _exit_code(exc):
    code = exc.code
    if code is None or code == 0:
        return 0
    if isinstance(code, int):
        return code
    print(str(code), file=sys.stderr)
    return 1


def _call_args(main, args):
    """Positional args for main(), or None when the __main__ block must run."""
    try:
        params = list(inspect.signature(main).parameters.values())
    except (TypeError, ValueError):
        return None
    positional = [p for p in params if p.kind in (p.POSITIONAL_ONLY, p.POSITIONAL_OR_KEYWORD)]
    has_var = any(p.kind == p.VAR_POSITIONAL for p in params)
    if not positional and not has_var:
        return []  # argv-style main(); sys.argv is already set
    if has_var:
        return list(args)
    required = sum(1 for p in positional if p.default is p.empty)
    if required <= len(args) <= len(positional):
        return list(args)
    return None


def _ast_main_viable(patcher, args):
    """Peek at ``def main`` in the source without executing it.

    Returns True/False when a top-level ``def main(...)`` is found and its
    signature plainly accepts (True) or rejects (False) the given args, and
    None when the source shape is uncertain (no def, conditional def, parse
    failure) -- the caller then imports the module and inspects it as before.
    A False lets the host run the ``__main__`` block directly instead of
    executing the patcher's top level twice (import + runpy).
    """
    import ast
    try:
        with open(patcher) as f:
            tree = ast.parse(f.read(), filename=patcher)
    except (OSError, SyntaxError, ValueError):
        return None
    for node in tree.body:
        if isinstance(node, ast.FunctionDef) and node.name == "main":
            a = node.args
            if a.kwonlyargs and any(d is None for d in a.kw_defaults):
                return None  # required keyword-only: let inspect decide
            positional = list(getattr(a, "posonlyargs", [])) + list(a.args)
            required = len(positional) - len(a.defaults)
            if a.vararg is not None:
                return True
            if not positional:
                return True  # argv-style main()
            return required <= len(args) <= len(positional)
        if isinstance(node, (ast.Assign, ast.AnnAssign)):
            targets = node.targets if isinstance(node, ast.Assign) else [node.target]
            if any(isinstance(t, ast.Name) and t.id == "main" for t in targets):
                return None
    return None


def _run_patcher(patcher, args, mode, report_path):
    """Run one patcher; return (ok, stdout_text)."""
    patcher_dir = os.path.dirname(os.path.abspath(patcher))
    before_path = list(sys.path)
    before_modules = set(sys.modules)
    if patcher_dir not in sys.path:
        sys.path.insert(0, patcher_dir)
    old_argv = sys.argv
    loaded_name = None
    try:
        if mode == "subprocess":
            proc = subprocess.run([sys.executable, "-I", patcher, *args],
                                  capture_output=True, text=True)
            sys.stderr.write(proc.stderr)
            _report(report_path, patcher, "subprocess", f"rc={proc.returncode}")
            return proc.returncode == 0, proc.stdout

        has_flags = any(a.startswith("--") for a in args)
        module = None
        if not has_flags and _ast_main_viable(patcher, args) is False:
            # main() cannot take these args (its __main__ block supplies
            # defaults/constants): run that block directly, no import first.
            has_flags = True  # reuse the runpy path below (prefilter skipped)
        if not has_flags:
            try:
                module, loaded_name = _load_module(patcher)
            except BaseException as exc:
                if mode == "host":
                    _report(report_path, patcher, "failed",
                            f"import: {type(exc).__name__}: {exc}")
                    return False, ""
                # Import broke in-process before any patcher body ran:
                # the subprocess twin is the legacy behaviour.
                proc = subprocess.run([sys.executable, "-I", patcher, *args],
                                      capture_output=True, text=True)
                sys.stderr.write(proc.stderr)
                _report(report_path, patcher, "subprocess-import-fallback",
                        f"{type(exc).__name__}: {exc}")
                return proc.returncode == 0, proc.stdout

        if module is not None and _prefilter_skip(module, args):
            _report(report_path, patcher, "prefilter-skip", "token absent")
            return True, ""

        capture = io.StringIO()
        sys.argv = [patcher, *args]
        try:
            if module is not None and not has_flags:
                main = getattr(module, "main", None)
                call = _call_args(main, args) if callable(main) else None
                if call is not None:
                    code = _run_main_call(main, call, capture)
                    _report(report_path, patcher, "main")
                else:
                    code = _run_as_main(patcher, capture)
                    _report(report_path, patcher, "runpy")
            else:
                code = _run_as_main(patcher, capture)
                _report(report_path, patcher, "runpy")
        except SystemExit as exc:
            code = _exit_code(exc)
        except Exception as exc:  # patcher body started: genuine failure, no retry
            import traceback
            traceback.print_exc()
            print(f"patch-host: {os.path.basename(patcher)} raised {type(exc).__name__}: {exc}",
                  file=sys.stderr)
            code = 1
        out = capture.getvalue()
        if code:
            _report(report_path, patcher, "failed", f"rc={code}")
        return code == 0, out
    finally:
        sys.argv = old_argv
        sys.path = before_path
        if loaded_name:
            sys.modules.pop(loaded_name, None)
        _evict_new_modules(before_modules, patcher_dir)


def _run_main_call(main, args, capture):
    with contextlib.redirect_stdout(capture):
        ret = main(*args)
    return ret if isinstance(ret, int) and ret != 0 else 0


def _run_as_main(patcher, capture):
    with contextlib.redirect_stdout(capture):
        runpy.run_path(patcher, run_name="__main__")
    return 0


def run_chain(chain, mode="auto", report_path=None):
    """chain: [(patcher, [args...])]. Returns 0 or 1 (first failure stops)."""
    host_mode = "host" if mode == "host" else mode
    for patcher, args in chain:
        ok, out = _run_patcher(patcher, args, host_mode, report_path)
        if out:
            sys.stdout.write(out)
            if not out.endswith("\n"):
                sys.stdout.write("\n")
        if not ok:
            print(f"patch-host: {os.path.basename(patcher)} FAILED; chain stopped, nothing else run",
                  file=sys.stderr)
            return 1
    return 0


def _spec_chain(path):
    chain = []
    with open(path) as f:
        for line in f:
            fields = line.rstrip("\n").split("\t")
            if not fields or not fields[0].strip() or fields[0].startswith("#"):
                continue
            chain.append((fields[0], fields[1:]))
    return chain


def _direct_chain(argv, tree):
    groups, current = [], []
    for arg in argv:
        if arg == "--":
            groups.append(current)
            current = []
        else:
            current.append(arg.replace("{root}", tree) if tree else arg)
    groups.append(current)
    chain = []
    for group in groups:
        if group:
            chain.append((group[0], group[1:]))
    return chain


def main(argv):
    mode = "auto"
    report_path = None
    spec_path = None
    tree = None
    rest = []
    i = 0
    while i < len(argv):
        arg = argv[i]
        if arg == "--spec" and i + 1 < len(argv):
            spec_path = argv[i + 1]
            i += 2
        elif arg.startswith("--spec="):
            spec_path = arg.split("=", 1)[1]
            i += 1
        elif arg == "--mode" and i + 1 < len(argv):
            mode = argv[i + 1]
            i += 2
        elif arg.startswith("--mode="):
            mode = arg.split("=", 1)[1]
            i += 1
        elif arg == "--report" and i + 1 < len(argv):
            report_path = argv[i + 1]
            i += 2
        elif arg.startswith("--report="):
            report_path = arg.split("=", 1)[1]
            i += 1
        elif arg == "--tree" and i + 1 < len(argv):
            tree = argv[i + 1]
            i += 2
        elif arg.startswith("--tree="):
            tree = arg.split("=", 1)[1]
            i += 1
        else:
            rest.extend(argv[i:])
            break
    if mode not in ("auto", "host", "subprocess"):
        sys.exit(__doc__)
    if spec_path:
        if rest:
            sys.exit(__doc__)
        chain = _spec_chain(spec_path)
    elif rest:
        if tree is None:
            sys.exit(__doc__)
        chain = _direct_chain(rest, tree)
    else:
        sys.exit(__doc__)
    return run_chain(chain, mode, report_path)


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
