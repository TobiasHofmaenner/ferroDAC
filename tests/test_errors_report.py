"""ferrodac.core.errors: report() (rate-limited, contextual failure logging) and
quarantine() (move an unreadable state file aside before a save overwrites it)."""
import logging
import os
import re

from ferrodac.core.errors import counts, quarantine, report

_LOG = logging.getLogger("test.errors_report")


def _fail(where, **kw):
    """report() from inside an except block, as the policy prescribes."""
    try:
        raise ValueError("boom")
    except ValueError:
        return report(_LOG, where, **kw)


def test_report_rate_limits(caplog):
    with caplog.at_level(logging.WARNING, logger=_LOG.name):
        ns = [_fail("rate-limit test", key="k1") for _ in range(250)]
    assert ns == list(range(1, 251))                     # every call counted, returned
    recs = [r for r in caplog.records if r.name == _LOG.name]
    # the first 3, then every 100th: x1, x2, x3, x100, x200
    assert [r.getMessage().rsplit("(x", 1)[1] for r in recs] == [
        "1)", "2)", "3)", "100)", "200)"]
    assert all(r.levelno == logging.WARNING for r in recs)
    assert counts()["rate-limit test|k1"] == 250
    assert _fail("rate-limit test", key="k2") == 1       # counted per (where, key)


def test_report_attaches_exc_info_and_context(caplog):
    with caplog.at_level(logging.DEBUG, logger=_LOG.name):
        n = _fail("context test", key="dev:1/ch", level=logging.ERROR,
                  path="/data/registry.json", rpc="ReadRaw")
    assert n == 1
    (rec,) = [r for r in caplog.records if r.name == _LOG.name]
    assert rec.levelno == logging.ERROR
    assert rec.exc_info is not None and rec.exc_info[0] is ValueError
    msg = rec.getMessage()
    assert msg.startswith("context test failed [dev:1/ch]")
    assert "path='/data/registry.json'" in msg and "rpc='ReadRaw'" in msg
    assert "ValueError: boom" in msg


def test_quarantine_renames_and_returns_path(tmp_path):
    p = tmp_path / "registry.json"
    p.write_bytes(b"{not json")
    moved = quarantine(str(p))
    assert moved is not None and not p.exists()
    assert re.fullmatch(re.escape(str(p)) + r"\.corrupt-\d{8}T\d{6}Z(-\d+)?", moved)
    with open(moved, "rb") as fh:
        assert fh.read() == b"{not json"                 # the original bytes survive
    p.write_bytes(b"second")                             # same second: a new name,
    again = quarantine(str(p))                           # never over the first copy
    assert again is not None and again != moved
    assert open(moved, "rb").read() == b"{not json"
    assert open(again, "rb").read() == b"second"
    assert quarantine(str(tmp_path / "missing.json")) is None
    assert sorted(os.listdir(tmp_path)) == sorted(
        os.path.basename(x) for x in (moved, again))
