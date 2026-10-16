"""Bus failure accounting (exception policy R5, ferrodac.core.errors): an inline
sink's exception is isolated, counted in stats() and logged, like a worker pump's;
a failing on_pending observer never breaks publish and is reported."""
import logging

from ferrodac.core.bus import Bus
from ferrodac.core.reading import Reading


def _boom(batch):
    raise RuntimeError("sink broke")


def test_inline_sink_failure_is_counted_and_logged(caplog):
    bus = Bus()
    got = []
    bus.subscribe(_boom, name="boom-inline")
    bus.subscribe(got.extend, name="good-inline")
    with caplog.at_level(logging.DEBUG, logger="ferrodac.core.bus"):
        for i in range(5):
            bus.publish(Reading("d", "s", float(i), 1.0))
        assert len(bus.drain()) == 5
        stats = bus.stats()["sinks"]
        assert stats["boom-inline"]["errors"] == 1
        assert stats["good-inline"]["errors"] == 0
        assert len(got) == 5                              # the other sink still ran
        errs = [r for r in caplog.records if r.levelno >= logging.ERROR]
        assert len(errs) == 1
        assert errs[0].levelno == logging.ERROR and errs[0].exc_info is not None
        assert "boom-inline" in errs[0].getMessage()
        bus.publish(Reading("d", "s", 5.0, 1.0))
        bus.drain()
        assert bus.stats()["sinks"]["boom-inline"]["errors"] == 2


def test_on_pending_failure_is_reported_and_publish_survives(caplog):
    def bad_observer():
        raise RuntimeError("observer broke")

    bus = Bus(on_pending=bad_observer)
    with caplog.at_level(logging.WARNING, logger="ferrodac.core.bus"):
        bus.publish(Reading("d", "s", 0.0, 1.0))
    assert bus.stats()["inbox"] == 1                      # the reading still landed
    recs = [r for r in caplog.records if "bus on_pending" in r.getMessage()]
    assert recs and recs[0].exc_info is not None
