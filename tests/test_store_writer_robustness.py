"""StoreWriter robustness: what the durable write path accepts and refuses.

Qt-free (numpy + zarr). Readings are fed straight into `StoreWriter.feed` (the
bus pump's entry point), then `flush_all` and read back from the ZarrStore.
"""

import numpy as np

from ferrodac.core.reading import Reading
from ferrodac.store import StoreWriter, ZarrStore

T0 = 1_700_000_000.0


def _writer(tmp_path):
    store = ZarrStore(str(tmp_path / "store.zarr"))
    return store, StoreWriter(store)


def test_numpy_scalars_persisted(tmp_path):
    """numpy scalar readings (what drivers built on numpy emit) are persisted like
    Python floats — np.float64 used to pass only because it subclasses float, the
    rest were silently dropped while the hub (net/convert.py) accepted them."""
    store, w = _writer(tmp_path)
    values = {"f32": np.float32(1.5), "i64": np.int64(3), "u8": np.uint8(7),
              "f16": np.float16(0.5), "b": np.bool_(True)}
    w.feed([Reading("d", src, T0 + i, v) for i, (src, v) in enumerate(values.items())])
    w.flush_all()
    want = {"f32": 1.5, "i64": 3.0, "u8": 7.0, "f16": 0.5, "b": 1.0}
    for i, (src, expect) in enumerate(want.items()):
        t, v = store.read_raw(f"d/{src}", T0 - 1, T0 + 10)
        assert t.tolist() == [T0 + i], src
        assert v.tolist() == [expect], src


def test_complex_and_text_skipped(tmp_path):
    """A complex or text value is not a scalar sample: nothing reaches the store."""
    store, w = _writer(tmp_path)
    w.feed([Reading("d", "c", T0, np.complex64(1)), Reading("d", "s", T0 + 1, "n/a")])
    w.flush_all()
    assert store.sources() == []
    for src in ("c", "s"):
        t, _v = store.read_raw(f"d/{src}", T0 - 1, T0 + 10)
        assert len(t) == 0, src
