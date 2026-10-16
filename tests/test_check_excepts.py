"""tools/check_excepts.py: the silent broad-except check (exception policy R1,
ferrodac/core/errors.py) on synthetic source strings, plus the committed
baseline's shape. Pure ast analysis: nothing here imports the checked code."""

import importlib.util
import json
import os
import sys
import textwrap

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_spec = importlib.util.spec_from_file_location(
    "check_excepts", os.path.join(_ROOT, "tools", "check_excepts.py"))
ce = importlib.util.module_from_spec(_spec)
sys.modules["check_excepts"] = ce               # dataclasses resolve through sys.modules
_spec.loader.exec_module(ce)

CORE = "ferrodac/core/example.py"


def _flagged(src: str, path: str = CORE) -> list[str]:
    return [f.qualname for f in ce.check_source(textwrap.dedent(src), path)]


def test_checker_flags_silent_and_accepts_policy_forms():
    src = '''
    import logging
    from ferrodac.core import errors
    from ferrodac.core.errors import report
    log = logging.getLogger(__name__)

    def passes():
        try: f()
        except Exception: pass

    def returns_default():
        try: return f()
        except Exception: return None

    def debug_only():
        try: f()
        except Exception: log.debug("failed", exc_info=True)

    def info_only():
        try: f()
        except BaseException as exc: log.info("failed: %s", exc)

    def bare():
        try: f()
        except: pass

    def in_tuple():
        try: f()
        except (OSError, Exception): pass

    def ok_without_reason():
        try: f()
        except Exception:  # silent-ok:
            pass

    def logged_inside_a_nested_def():
        try: f()
        except Exception:
            def later(): log.warning("x")

    def reported():
        try: f()
        except Exception: report(log, "thing", key="k")

    def reported_qualified():
        try: f()
        except Exception: errors.report(log, "thing")

    def warned():
        try: f()
        except Exception: log.warning("f failed for %s", "k", exc_info=True)

    def logged_exception():
        try: f()
        except Exception: logging.getLogger("x").exception("f failed")

    def logged_at_level():
        try: f()
        except Exception: log.log(logging.ERROR, "f failed", exc_info=True)

    def reraised():
        try: f()
        except Exception as exc: raise RuntimeError("f") from exc

    def silent_ok():
        try: f()
        except Exception:  # silent-ok: optional import, absent on purpose
            pass

    def narrow():
        try: f()
        except OSError: pass
    '''
    assert _flagged(src) == ["passes", "returns_default", "debug_only", "info_only",
                             "bare", "in_tuple", "ok_without_reason",
                             "logged_inside_a_nested_def"]


def test_a_same_file_helper_that_logs_counts_as_a_record():
    src = '''
    import logging, warnings
    log = logging.getLogger(__name__)

    def _warn_limited(msg):
        log.warning(msg)

    def _quiet(msg):
        log.debug(msg)

    class C:
        def _failed(self, key):
            log.warning("%s failed", key, exc_info=True)

        def a(self):
            try: f()
            except Exception: self._failed("a")

        def b(self):
            try: f()
            except Exception: _warn_limited("b")

        def c(self):
            try: f()
            except Exception: _quiet("c")

        def d(self):
            try: f()
            except Exception: other._failed("d")      # not self/cls: not resolved

        def e(self):
            try: f()
            except Exception: warnings.warn("e")      # a Python warning, not a log
    '''
    assert _flagged(src) == ["C.c", "C.d", "C.e"]


def test_scope_ui_persistence_functions_only_and_out_of_scope_paths():
    src = '''
    class W:
        def _save_tags(self):
            try: f()
            except Exception: pass

        def _do_autosave(self):
            try: f()
            except Exception: pass

        def export_task(self):
            def work():
                try: f()
                except Exception: pass
            return work

        def _on_click(self):
            try: f()
            except Exception: pass

        def _reload(self):
            try: f()
            except Exception: pass
    '''
    assert _flagged(src, "ferrodac/ui/app.py") == ["W._save_tags", "W._do_autosave",
                                                   "W.export_task.work"]
    assert _flagged(src, "ferrodac/store/x.py") == [
        "W._save_tags", "W._do_autosave", "W.export_task.work", "W._on_click",
        "W._reload"]
    assert _flagged(src, "server/hub/service.py")             # the hub is in scope
    assert _flagged(src, "ferrodac/analysis/fit.py") == []    # outside R1
    assert _flagged(src, "tests/test_x.py") == []


def test_keys_are_qualname_and_ordinal_and_compare_ratchets():
    src = '''
    def g():
        try: f()
        except Exception: pass
        try: f()
        except Exception: pass

    try:
        import optional_thing
    except Exception:
        optional_thing = None
    '''
    found = ce.check_source(textwrap.dedent(src), CORE)
    assert [f.key for f in found] == [(CORE, "g#0"), (CORE, "g#1"), (CORE, "<module>#0")]
    assert [f.line for f in found] == [4, 6, 10]
    base = ce.from_json(ce.to_json(found))
    assert ce.compare(found, base) == ([], [])
    # one of g's handlers fixed: the other one is g#0 now; passes, with the freed
    # key as a hint to re-record
    fixed = ce.check_source(textwrap.dedent(src).replace(
        "except Exception: pass\n    try", "except Exception: raise\n    try", 1), CORE)
    assert [f.key for f in fixed] == [(CORE, "g#0"), (CORE, "<module>#0")]
    assert ce.compare(fixed, base) == ([], [(CORE, "g#1")])
    # a function gaining a silent handler fails
    grown = found + [ce.Finding(CORE, "g", 2, 12)]
    new, _ = ce.compare(grown, base)
    assert [f.key for f in new] == [(CORE, "g#2")]


def test_committed_baseline_is_well_formed():
    with open(ce.BASELINE, encoding="utf-8") as fh:
        data = json.load(fh)
    assert data and list(data) == sorted(data)
    for path, keys in data.items():
        assert ce.scope_of(path) is not None, path
        assert "\\" not in path and not os.path.isabs(path), path
        assert os.path.exists(os.path.join(_ROOT, path)), path
        assert keys == sorted(keys) and len(set(keys)) == len(keys), path
        for k in keys:
            qual, _, n = k.rpartition("#")
            assert qual and n.isdigit(), (path, k)
