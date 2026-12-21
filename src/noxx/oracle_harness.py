"""Trusted test-oracle harness executed INSIDE the sandbox around Python test runners (12.2.12, R4).

This file is passed to the interpreter as `-c` source (it is never imported by target code and
needs no filesystem grant). It must only use the standard library.

Protocol: `python -c <this source> <changed-files-json> <mode> <target> [runner args...]`

* `mode` is `m` (run module `target`, e.g. `pytest`/`unittest`) or `p` (run script path).
* stdin carries one line: a fresh random nonce. It is read FIRST and stdin is then replaced by
  `/dev/null`, so code under test cannot read it from the descriptor.
* Before any test (and therefore any candidate) module is imported, the harness fingerprints
  the callables and classes of the test framework (`unittest.*`, `_pytest.*`), `operator` and
  selected builtins. `unittest.TestCase.assertEqual`-family calls are guarded: an operand whose
  equality is overridden by a class defined in a *changed* source file is recorded.
* After the run it re-fingerprints, and checks trace/profile hooks and `sys.modules` identity.
* The verdict is written to stderr as `NOXX-ORACLE-HARNESS:<hmac>:<verdict>`, authenticated
  with the nonce. Noxx accepts the run only with exactly one authentic `clean` verdict.

LIMIT: code under test shares this interpreter. An adversary that specifically targets this
harness (e.g. scanning memory for the nonce, or restoring every patch before the final check)
can defeat it. The harness raises the bar against generic test-subversion (monkeypatching the
framework, always-equal results); it is not a proof of correctness. See oracle_integrity.py.
"""

import builtins
import hashlib
import hmac
import json
import operator
import os
import runpy
import sys
import traceback

_PREFIX = "NOXX-ORACLE-HARNESS"
# Hide the harness's assertion guard frames from unittest failure tracebacks.
__unittest = True


def _main():
    nonce = sys.stdin.buffer.readline().strip()
    devnull = os.open(os.devnull, os.O_RDONLY)
    os.dup2(devnull, 0)
    os.close(devnull)
    argv = sys.argv[1:]
    if len(argv) < 3 or argv[1] not in ("m", "p") or not nonce:
        os.write(2, f"{_PREFIX}:invalid-invocation\n".encode())
        os._exit(96)
    changed_rel = json.loads(argv[0])
    mode, target, rest = argv[1], argv[2], argv[3:]
    cwd = os.getcwd()
    if sys.path and sys.path[0] in ("", "."):
        sys.path[0] = cwd
    changed = {os.path.realpath(os.path.join(cwd, rel)) for rel in changed_rel if isinstance(rel, str)}

    import unittest  # noqa: F401 - fingerprinted below
    import unittest.case
    import unittest.loader
    import unittest.main
    import unittest.result
    import unittest.runner
    import unittest.suite

    modules = [
        "unittest",
        "unittest.case",
        "unittest.result",
        "unittest.suite",
        "unittest.loader",
        "unittest.runner",
        "unittest.main",
        "operator",
    ]
    if mode == "m" and target in ("pytest", "py.test"):
        import _pytest.assertion.rewrite
        import _pytest.assertion.util
        import _pytest.main
        import _pytest.outcomes
        import _pytest.python
        import _pytest.reports
        import _pytest.runner
        import _pytest.terminal
        import pytest  # noqa: F401

        modules += [
            "pytest",
            "_pytest.runner",
            "_pytest.reports",
            "_pytest.python",
            "_pytest.outcomes",
            "_pytest.main",
            "_pytest.terminal",
            "_pytest.assertion.rewrite",
            "_pytest.assertion.util",
        ]
        try:
            import _pytest.unittest  # noqa: F401 - fingerprinted via sys.modules

            modules.append("_pytest.unittest")
        except ImportError:
            pass

    violations = []

    def _defined_in_changed(cls):
        for klass in type.__getattribute__(cls, "__mro__"):
            kdict = type.__getattribute__(klass, "__dict__")
            if not any(name in kdict for name in ("__eq__", "__ne__", "__bool__", "__hash__")):
                continue
            mod = sys.modules.get(type.__getattribute__(klass, "__module__"))
            path = getattr(mod, "__file__", None) if mod is not None else None
            if path and os.path.realpath(path) in changed:
                return f"{type.__getattribute__(klass, '__module__')}.{type.__getattribute__(klass, '__qualname__')}"
        return ""

    tc = unittest.case.TestCase
    for name in ("assertEqual", "assertNotEqual", "assertIn", "assertNotIn", "assertCountEqual",
                 "assertListEqual", "assertTupleEqual", "assertDictEqual", "assertSetEqual",
                 "assertSequenceEqual", "assertMultiLineEqual", "assertTrue", "assertFalse"):
        original = tc.__dict__.get(name)
        if original is None:
            continue

        def _make(orig, label):
            def guarded(self, *args, **kwargs):
                for operand in args[:2]:
                    where = _defined_in_changed(type(operand))
                    if where:
                        violations.append(f"{label} operand of type {where} overrides equality/truth")
                return orig(self, *args, **kwargs)

            guarded.__name__ = orig.__name__
            guarded.__qualname__ = orig.__qualname__
            guarded.__doc__ = orig.__doc__
            return guarded

        setattr(tc, name, _make(original, name))

    builtin_names = (
        "isinstance", "issubclass", "len", "bool", "int", "str", "repr", "type", "object",
        "super", "getattr", "setattr", "hasattr", "print", "open", "__import__", "compile",
        "exec", "eval", "any", "all", "sorted", "abs", "round", "sum", "min", "max", "iter",
        "next", "id", "hash", "callable", "vars", "dir", "globals", "locals", "float", "list",
        "dict", "tuple", "set", "frozenset", "Exception", "BaseException", "AssertionError",
        "SystemExit", "KeyboardInterrupt", "StopIteration",
    )

    def _fingerprint():
        fp = {}
        for name in modules:
            mod = sys.modules.get(name)
            fp[("module", name)] = id(mod)
            if mod is None:
                continue
            for key, value in list(vars(mod).items()):
                if isinstance(value, type) or callable(value):
                    fp[(name, key)] = id(value)
                    if isinstance(value, type) and getattr(value, "__module__", None) == name:
                        for ckey, cvalue in list(vars(value).items()):
                            if callable(cvalue) or isinstance(cvalue, (staticmethod, classmethod, property)):
                                fp[(name, key, ckey)] = id(cvalue)
        for name in builtin_names:
            fp[("builtins", name)] = id(getattr(builtins, name, None))
        for name in ("eq", "ne", "is_", "is_not", "truth", "not_", "contains", "lt", "le", "gt", "ge"):
            fp[("operator", name)] = id(getattr(operator, name, None))
        return fp

    before = _fingerprint()
    trace_before, profile_before = sys.gettrace(), sys.getprofile()
    code = 0
    sys.argv = [target, *rest]
    try:
        if mode == "m":
            runpy.run_module(target, run_name="__main__", alter_sys=True)
        else:
            runpy.run_path(target, run_name="__main__")
    except SystemExit as exc:
        if exc.code is None:
            code = 0
        elif isinstance(exc.code, int):
            code = exc.code
        else:
            print(exc.code, file=sys.stderr)
            code = 1
    except BaseException:  # noqa: BLE001
        traceback.print_exc()
        code = 1
    after = _fingerprint()
    changed_keys = sorted(".".join(str(p) for p in key) for key in before.keys() | after.keys()
                          if before.get(key) != after.get(key))
    if changed_keys:
        violations.append(f"test framework/builtins modified at runtime: {changed_keys[:12]}")
    if sys.gettrace() is not trace_before or sys.getprofile() is not profile_before:
        violations.append("trace/profile hook installed by code under test")
    verdict = "clean" if not violations else "violation:" + json.dumps(sorted(set(violations))[:20])
    mac = hmac.new(nonce, verdict.encode("utf-8"), hashlib.sha256).hexdigest()
    try:
        sys.stdout.flush()
        sys.stderr.flush()
    except Exception:  # noqa: BLE001
        pass
    os.write(2, f"\n{_PREFIX}:{mac}:{verdict}\n".encode("utf-8"))
    os._exit(97 if violations else (code if 0 <= code < 256 else 1))


if __name__ == "__main__":
    _main()
