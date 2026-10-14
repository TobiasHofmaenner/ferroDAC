"""HistoryBuffer (the RAM hot tier) ingest: which readings it keeps and how.

Qt-free.
"""

import numpy as np

from ferrodac.core.history import HistoryBuffer
from ferrodac.core.reading import Reading

T0 = 1_700_000_000.0


def test_history_accepts_numpy_scalars():
    """numpy scalar readings land in the ring as plain floats (they used to be
    dropped by an `isinstance(v, (int, float))` check, np.float64 aside)."""
    h = HistoryBuffer()
    h.feed([Reading("d", "f32", T0, np.float32(1.5)),
            Reading("d", "i64", T0 + 1, np.int64(3)),
            Reading("d", "b", T0 + 2, np.bool_(True)),
            Reading("d", "c", T0 + 3, np.complex64(1)),
            Reading("d", "s", T0 + 4, "n/a")])
    f32 = h.slice("d/f32", T0 - 1, T0 + 10)
    i64 = h.slice("d/i64", T0 - 1, T0 + 10)
    b = h.slice("d/b", T0 - 1, T0 + 10)
    assert f32 == [(T0, 1.5, 0)]
    assert i64 == [(T0 + 1, 3.0, 0)]
    assert b == [(T0 + 2, 1.0, 0)]
    for (_t, v, _s) in f32 + i64 + b:
        assert type(v) is float
    assert h.slice("d/c", T0 - 1, T0 + 10) == []
    assert h.slice("d/s", T0 - 1, T0 + 10) == []
    assert sorted(h.keys()) == ["d/b", "d/f32", "d/i64"]


def test_history_skips_unconvertible_reals_without_dropping_the_batch():
    """np.timedelta64 (a numbers.Integral) and a huge int (float() overflows) are
    skipped without raising; the good reading in the same batch is kept."""
    h = HistoryBuffer()
    h.feed([Reading("d", "td", T0, np.timedelta64(5, "s")),
            Reading("d", "big", T0 + 1, 10**400),
            Reading("e", "ok", T0 + 2, 2.5)])
    assert h.slice("e/ok", T0 - 1, T0 + 10) == [(T0 + 2, 2.5, 0)]
    assert h.slice("d/td", T0 - 1, T0 + 10) == []
    assert h.slice("d/big", T0 - 1, T0 + 10) == []
    assert sorted(h.keys()) == ["e/ok"]
