"""The General (PP-OCR) engine and the detector's read path (AVD-4).

The engine used to run full text detection + classification + recognition on the
tight ROI crop and join the boxes in detector order without their scores: on a tight
crop the detector cut values into pieces ('N', '口', ['.2E-', '5', '1']) and lost
minus signs, and a wrong read published at status 0. Now a detector reads in two
steps: a recognition-only line read, gated on the engine's confidence (min_conf);
only when that is refused, a detect read on the whole crop, padded, whose boxes are
score-filtered and x-ordered, refused when its text touches the ROI edge, and kept
only if it parses.

The line read's crop is cut to the ink's rows (a loose ROI squeezed whole to the
recogniser's 48 px input read confidently wrong) and to the ink's columns, except
that a strip beside the ink that is not flat keeps its columns: a glyph lighter
than the ink threshold (a reflection, a lighter sign) is not ink, and cutting it
off read the rest of the value at status 0.
"""

import math
import sys
import threading
import time
import types
from concurrent.futures import ThreadPoolExecutor

import numpy as np
import pytest

cv2 = pytest.importorskip("cv2")

from ferrodac.vision import detector as D  # noqa: E402
from ferrodac.vision import ocr  # noqa: E402


def _box(x, y, w=30, h=30):
    """A RapidOCR box: four [x, y] corners, clockwise from the top left.

    Detect-mode coordinates are in the padded image: for the default 40x100 frame
    (upscaled to 96x240, pad 48) the crop is x 48..288, y 48..144. A box reaching
    outside that is text touching the ROI edge, which the engine refuses."""
    return [[x, y], [x + w, y], [x + w, y + h], [x, y + h]]


class FakeOCR:
    """Stands in for a RapidOCR instance: records each call (kwargs, the image and
    its shape) and answers from canned results — ``line`` (text, score) for a
    recognition-only call, ``detect`` [(x, y, text, score)] for a detect call."""

    def __init__(self, line=None, detect=None):
        self.line = line
        self.detect = detect
        self.calls = []

    def __call__(self, img, use_det=None, use_cls=None, use_rec=None):
        self.calls.append({"shape": img.shape, "img": img, "use_det": use_det,
                           "use_cls": use_cls, "use_rec": use_rec})
        if use_det is False:                     # recognition only: [[text, score]]
            return ([list(self.line)] if self.line else None), [0.03]
        if not self.detect:                      # nothing detected
            return None, None
        return ([[_box(x, y), t, s] for x, y, t, s in self.detect],
                [0.05, 0.0, 0.03])


@pytest.fixture
def fake_general(monkeypatch):
    """Install a FakeOCR as the General engine's model: ``fake_general(line=...,
    detect=...)`` returns it."""
    def install(**kw):
        fake = FakeOCR(**kw)
        monkeypatch.setattr(ocr.GeneralEngine, "_ocr", fake)
        monkeypatch.setattr(ocr.GeneralEngine, "_ok", True)
        return fake
    return install


def _frame(h=40, w=100):
    return np.full((h, w, 3), 255, np.uint8)


def _det(**kw):
    h, w = kw.pop("shape", (40, 100))
    kw.setdefault("engine", "general")
    return D.Detector(id="d", name="n", sink_key="s", roi=(0, 0, w, h), **kw)


def test_line_mode_is_rec_only(fake_general):
    fake = fake_general(line=("-0.75", 0.99))
    res = ocr.GeneralEngine().read(_frame(), _det(), mode="line")
    assert res == ocr.OcrResult("-0.75", 0.99)
    (call,) = fake.calls
    assert call["use_det"] is False and call["use_cls"] is False
    assert call["use_rec"] is True
    assert call["shape"][0] >= 48                       # upscaled to h >= 48
    # an accepted line read is the whole read: no detect fallback
    det = _det()
    assert det.read(_frame()) == (-0.75, "-0.75", 0)
    assert len(fake.calls) == 2
    assert det.last_conf == 0.99 and det.last_reason == ""


def test_detect_mode_sorts_by_x_and_joins_numeric(fake_general):
    fake_general(detect=[(100, 60, ".2E-", 0.9), (60, 60, "1", 0.95),
                         (170, 60, "5", 0.97)])
    res = ocr.GeneralEngine().read(_frame(), _det(), mode="detect")
    assert res == ocr.OcrResult("1.2E-5", 0.9)


def test_detect_mode_joins_text_with_spaces(fake_general):
    fake_general(detect=[(130, 60, "ON", 0.9), (60, 60, "PUMP", 0.95)])
    res = ocr.GeneralEngine().read(_frame(), _det(parse_as="text", whitelist=""),
                                   mode="detect")
    assert res == ocr.OcrResult("PUMP ON", 0.9)


def test_detect_mode_drops_low_score_boxes(fake_general):
    fake_general(detect=[(60, 60, "1", 0.95), (90, 60, "7", 0.3),
                         (120, 60, "2", 0.97)])
    res = ocr.GeneralEngine().read(_frame(), _det(), mode="detect")
    assert res == ocr.OcrResult("12", 0.95)


def test_detect_mode_multiline_not_merged(fake_general):
    """Two lines (80 px apart, boxes 30 px tall) must not fuse into one number: x
    order alone would join '12' and '34' into 1234 at status 0. The 200x200 frame
    (no upscale, pad 100: crop x and y 100..300) holds both boxes inside the crop."""
    fake = fake_general(line=("1234", 0.5),                  # refused: low confidence
                        detect=[(110, 110, "12", 0.99), (110, 190, "34", 0.99)])
    det = _det(shape=(200, 200))
    value, text, status = det.read(_frame(200, 200))
    assert math.isnan(value) and status == 1
    assert len(fake.calls) == 2
    assert det.last_reason.startswith("low confidence")     # the line read's reason
    res = ocr.GeneralEngine().read(_frame(200, 200), _det(shape=(200, 200)),
                                   mode="detect")
    assert res.text == "12 34"                               # (y, x) order, spaces


def test_detect_mode_pads_crop(fake_general):
    fake = fake_general(detect=[(60, 60, "5", 0.99)])
    ocr.GeneralEngine().read(_frame(40, 100), _det(), mode="detect")
    up_h, up_w = 96, 240                     # the h < 96 upscale: 40x100 -> 96x240
    pad = max(16, up_h // 2)
    (call,) = fake.calls
    assert call["shape"][:2] == (up_h + 2 * pad, up_w + 2 * pad)
    assert call["use_det"] is True


@pytest.mark.parametrize("ink, ground", [(0, 255),       # dark on light
                                         (255, 0)])      # light on dark
def test_line_mode_reads_only_the_ink(fake_general, ink, ground):
    """A loose ROI: the line read cuts the crop to the ink's rows (plus m = max(2,
    ink height // 8) px) before the upscale to the recogniser's 48 px, so the value
    is not shrunk to a fraction of it. Columns: the ink's extent plus m, except that
    a side strip that is not flat (a glyph fainter than the Otsu threshold: not ink)
    keeps its columns out to the crop's edge; camera noise is flat. The detect
    fallback still gets the whole crop, padded. Ink is the minority Otsu class, so
    both polarities work, and a crop with no ink is read whole."""
    faint = 170 if ground == 255 else 85     # a third of the way from ground to ink

    def line_read(frame):
        fake = fake_general(line=("12", 0.43), detect=[])    # refused: falls back
        _det(shape=(200, 300)).read(frame)
        line, detect = fake.calls
        assert line["use_det"] is False and detect["use_det"] is True
        up_h, up_w = 200, 300                    # h >= 96: no upscale
        pad = max(16, up_h // 2)
        assert detect["shape"][:2] == (up_h + 2 * pad, up_w + 2 * pad)
        return line["shape"][:2], cv2.cvtColor(line["img"], cv2.COLOR_BGR2GRAY)

    frame = np.full((200, 300, 3), ground, np.uint8)
    frame[90:110, 100:160] = ink                             # 20x60 block of "text"
    # flat sides: the ink bbox 20x60 + 2 px each side = 24x64, upscaled x2 to h 48
    shape, gray = line_read(frame)
    assert shape == (48, 128)
    assert abs(int(gray[24, 64]) - ink) < 8                  # the block fills it
    assert abs(int(gray[0, 0]) - ground) < 8                 # a thin margin round it
    # camera noise (sigma 6) in the margins is still flat: the same cut
    rng = np.random.default_rng(0)
    noisy = np.clip(frame + rng.normal(0, 6, frame.shape), 0, 255).astype(np.uint8)
    assert line_read(noisy)[0] == (48, 128)
    # a faint glyph left of the ink: rows 88..112, columns 0..162 (the left strip
    # kept to the crop edge, the flat right one cut), upscaled x2
    left = frame.copy()
    left[92:108, 60:90] = faint
    shape, gray = line_read(left)
    assert shape == (48, 2 * 162)
    assert abs(int(gray[24, 2 * 75]) - faint) < 8            # the faint glyph is in
    assert abs(int(gray[24, 2 * 130]) - ink) < 8
    # ... right of it: columns 98..300
    right = frame.copy()
    right[92:108, 200:230] = faint
    shape, gray = line_read(right)
    assert shape == (48, 2 * (300 - 98))
    assert abs(int(gray[24, 2 * (215 - 98)]) - faint) < 8
    # no ink: the whole crop, upscaled to h 48
    fake = fake_general(line=("12", 0.43), detect=[])
    _det().read(_frame(40, 100))
    assert fake.calls[0]["shape"][:2] == (48, 120)


@pytest.mark.parametrize("x, y", [(40, 60),      # left: x < 48
                                  (270, 60),     # right: x + 30 > 288
                                  (60, 30),      # top: y < 48
                                  (60, 130)])    # bottom: y + 30 > 144
def test_detect_mode_refuses_text_touching_roi_edge(fake_general, x, y):
    """On a tight ROI the detector cuts a value into fragments; a fragment box that
    reaches into the replicated pad band is text cut by the ROI edge. The whole detect
    read is refused (not just that box: dropping it would fuse the rest), so the
    refused line read stands, with its reason, at status 1."""
    line = ("-0 75", 0.9)                        # refused: two numbers
    reason = D.parse_number("-0 75")[1]
    fake = fake_general(line=line, detect=[(x, y, "-0.75", 0.99)])
    det = _det()
    value, text, status = det.read(_frame())
    assert math.isnan(value) and status == 1 and text == "-0 75"
    assert len(fake.calls) == 2                              # the detect read ran
    assert det.last_reason == reason and det.last_conf == 0.9
    res = ocr.GeneralEngine().read(_frame(), _det(), mode="detect")
    assert res == ocr.OcrResult("", None)
    # the same box fully inside the crop is accepted
    fake_general(line=line, detect=[(60, 60, "-0.75", 0.99)])
    det = _det()
    assert det.read(_frame()) == (-0.75, "-0.75", 0)
    assert det.last_reason == "" and det.last_conf == 0.99
    # a box dropped for its low score is not looked at
    fake_general(line=line, detect=[(60, 60, "-0.75", 0.99), (x, y, "7", 0.3)])
    assert _det().read(_frame()) == (-0.75, "-0.75", 0)


def test_low_confidence_fails_status_1(fake_general):
    fake = fake_general(line=("12", 0.43), detect=[])
    det = _det()
    value, text, status = det.read(_frame())
    assert math.isnan(value) and text == "12" and status == 1
    assert len(fake.calls) == 2                              # the detect read ran
    assert det.last_conf == 0.43 and det.last_text == "12"
    assert det.last_reason.startswith("low confidence")


def test_line_parse_failure_falls_back_to_detect(fake_general):
    fake = fake_general(line=("1.26-5", 0.83),
                        detect=[(60, 60, "1", 0.95), (100, 60, ".2E-", 0.9),
                                (170, 60, "5", 0.97)])
    det = _det()
    value, text, status = det.read(_frame())
    assert (value, text, status) == (1.2e-5, "1.2E-5", 0)
    assert len(fake.calls) == 2
    assert [c["use_det"] for c in fake.calls] == [False, True]
    assert det.last_conf == 0.9 and det.last_reason == ""


def test_min_conf_is_a_saved_config_field():
    assert "min_conf" in D.CONFIG_FIELDS
    assert _det().min_conf == 0.7                            # old layouts load this


def test_engine_lazy_init_constructs_once(monkeypatch):
    built = []

    class SlowRapidOCR:
        def __init__(self, **kw):           # the thread kwargs
            built.append(self)
            time.sleep(0.05)

    fake_mod = types.ModuleType("rapidocr_onnxruntime")
    fake_mod.RapidOCR = SlowRapidOCR
    monkeypatch.setitem(sys.modules, "rapidocr_onnxruntime", fake_mod)
    monkeypatch.setattr(ocr.GeneralEngine, "_ocr", None)
    monkeypatch.setattr(ocr.GeneralEngine, "_ok", True)
    eng = ocr.GeneralEngine()
    start = threading.Barrier(8)

    def get(_):
        start.wait()
        return eng._engine()

    with ThreadPoolExecutor(8) as pool:
        got = list(pool.map(get, range(8)))
    assert len(built) == 1
    assert all(m is built[0] for m in got)


def test_engine_failed_init_is_cached_and_logged_once(monkeypatch, caplog):
    tries = []

    class BrokenRapidOCR:
        def __init__(self, **kw):           # the thread kwargs
            tries.append(1)
            raise RuntimeError("no model files")

    fake_mod = types.ModuleType("rapidocr_onnxruntime")
    fake_mod.RapidOCR = BrokenRapidOCR
    monkeypatch.setitem(sys.modules, "rapidocr_onnxruntime", fake_mod)
    monkeypatch.setattr(ocr.GeneralEngine, "_ocr", None)
    monkeypatch.setattr(ocr.GeneralEngine, "_ok", True)
    eng = ocr.GeneralEngine()
    with caplog.at_level("WARNING", logger="ferrodac.vision"):
        for _ in range(3):
            assert eng.read(_frame(), _det()) == ocr.OcrResult("", None)
    assert len(tries) == 1                                   # not retried every read
    assert not eng.available()
    assert len([r for r in caplog.records if "no model files" in r.getMessage()
                or (r.exc_info and "no model files" in str(r.exc_info[1]))]) == 1


def test_model_exception_reads_empty_and_is_logged(monkeypatch, caplog):
    class Raising:
        def __call__(self, *a, **kw):
            raise RuntimeError("onnx boom")

    monkeypatch.setattr(ocr.GeneralEngine, "_ocr", Raising())
    monkeypatch.setattr(ocr.GeneralEngine, "_ok", True)
    monkeypatch.setattr(ocr.GeneralEngine, "_failures", 0)
    with caplog.at_level("WARNING", logger="ferrodac.vision"):
        for _ in range(5):
            res = ocr.GeneralEngine().read(_frame(), _det(), mode="line")
            assert res == ocr.OcrResult("", None)
    assert 1 <= len(caplog.records) <= 3                     # rate-limited


def test_tesseract_result_has_no_confidence(monkeypatch):
    calls = []

    def fake_recognize(gray, whitelist="", psm=7):
        calls.append(gray.shape)
        return "12.5"

    monkeypatch.setattr(ocr, "_TESSERACT", "/nonexistent/tesseract")
    monkeypatch.setattr(ocr, "recognize", fake_recognize)
    det = _det(engine="tesseract", min_conf=0.99)
    res = ocr.TesseractEngine().read(_frame(), det, mode="detect")   # mode ignored
    assert res.text == "12.5" and res.conf is None
    assert not ocr.TesseractEngine.supports_detect
    # no score: the 0.99 threshold is not applied, and there is no detect fallback
    assert det.read(_frame()) == (12.5, "12.5", 0)
    assert det.last_conf is None
    assert len(calls) == 2


def _render(text, scale=2, thickness=4, font=cv2.FONT_HERSHEY_SIMPLEX, grow=0):
    """``text`` in black Hershey ``font`` on white, and the ROI around it: the ink's
    bounding box (tight), grown by ``grow`` px of white on each side (loose)."""
    m = 20 + grow                                # the white margin round the text
    (w, h), base = cv2.getTextSize(text, font, scale, thickness)
    img = np.full((h + base + 2 * m, w + 2 * m, 3), 255, np.uint8)
    cv2.putText(img, text, (m, h + m), font, scale, (0, 0, 0), thickness)
    ys, xs = np.nonzero(img[:, :, 0] < 128)
    x0, y0 = int(xs.min()) - grow, int(ys.min()) - grow
    return img, (x0, y0, int(xs.max()) + grow - x0 + 1, int(ys.max()) + grow - y0 + 1)


def test_real_model_reads_rendered_value():
    pytest.importorskip("rapidocr_onnxruntime")
    img, roi = _render("-0.75")
    det = D.Detector(id="d", name="n", sink_key="s", roi=roi, engine="general")
    assert ocr.get_engine("general").key == "general"      # the real model, no fallback
    value, _text, status = det.read(img)
    assert (value, status) == (-0.75, 0)
    assert det.last_conf is not None and det.last_conf >= det.min_conf


@pytest.mark.parametrize("text, value, font, scale, thickness", [
    ("-0.75", -0.75, cv2.FONT_HERSHEY_DUPLEX, 1, 2),
    ("1.2E-5", 1.2e-5, cv2.FONT_HERSHEY_PLAIN, 0.6, 1),
    ("12345.6", 12345.6, cv2.FONT_HERSHEY_SIMPLEX, 1, 2),
], ids=["minus", "exponent", "seven-digits"])
def test_real_model_reads_loose_roi(text, value, font, scale, thickness):
    """A loose ROI (the text 40 px inside each edge, filling a small part of the crop
    height): squeezed whole to the recogniser's 48 px input, the value shrank to a
    fraction of it and the line read came out confidently wrong at status 0 ('0.75',
    '1.2E5', '123456' at conf 0.94-0.997). The line read now cuts the crop down to
    the ink's rows and, the blank margins beside it being flat, its columns first."""
    pytest.importorskip("rapidocr_onnxruntime")
    img, roi = _render(text, scale, thickness, font, grow=40)
    det = D.Detector(id="d", name="n", sink_key="s", roi=roi, engine="general")
    assert ocr.get_engine("general").key == "general"      # the real model, no fallback
    got, _text, status = det.read(img)
    assert (got, status) == (pytest.approx(value), 0), det.last_text


def _faint_edge_scene(text, sign_gray=None):
    """``text`` (Hershey simplex, scale 2, thickness 4) whose leading glyph is lighter
    than the crop's global Otsu threshold, and the tight ROI around its ink.

    Without ``sign_gray``: ink 20 on a grey 200 display under a reflection of +140 (a
    disc of radius ink height, blurred with sigma ink height / 3) centred on the first
    glyph. With it: black digits on white, the leading minus at grey ``sign_gray``."""
    font, scale, thickness = cv2.FONT_HERSHEY_SIMPLEX, 2, 4
    (w, h), base = cv2.getTextSize(text, font, scale, thickness)
    mask = np.zeros((h + base + 40, w + 40), np.uint8)
    cv2.putText(mask, text, (20, h + 20), font, scale, 255, thickness)
    ys, xs = np.nonzero(mask > 127)
    x0, y0, x1, y1 = int(xs.min()), int(ys.min()), int(xs.max()), int(ys.max())
    ink_h = y1 - y0 + 1
    a = mask.astype(np.float32) / 255
    if sign_gray is None:
        img = 200 * (1 - a) + 20 * a
        glare = np.zeros(mask.shape, np.float32)
        cv2.circle(glare, (x0 + ink_h // 2, y0 + ink_h // 2), ink_h, 1.0, -1)
        img = img + 140 * cv2.GaussianBlur(glare, (0, 0), ink_h / 3)
    else:
        sign = np.zeros(mask.shape, np.uint8)
        cv2.putText(sign, "-", (20, h + 20), font, scale, 255, thickness)
        s = sign.astype(np.float32) / 255
        img = 255 * (1 - a) * (1 - s) + sign_gray * s
    img = np.repeat(np.clip(img, 0, 255).astype(np.uint8)[..., None], 3, axis=2)
    return img, (x0, y0, x1 - x0 + 1, ink_h)


@pytest.mark.parametrize("text, value, sign_gray", [
    ("-0.75", -0.75, None),
    ("12345.6", 12345.6, None),
    ("-12.5", -12.5, 170),
], ids=["reflection-minus", "reflection-digit", "light-sign"])
def test_real_model_keeps_a_faint_edge_glyph(text, value, sign_gray):
    """A tight ROI whose leading glyph is lighter than the global Otsu threshold (a
    reflection washes it out, or the sign is drawn lighter than the digits): it is
    not ink, and a crop cut to the ink's columns dropped it, reading 0.75, 2345.6
    and 12.5 at status 0. The side strip holding it is not flat, so the line read
    keeps those columns."""
    pytest.importorskip("rapidocr_onnxruntime")
    img, roi = _faint_edge_scene(text, sign_gray)
    det = D.Detector(id="d", name="n", sink_key="s", roi=roi, engine="general")
    assert ocr.get_engine("general").key == "general"      # the real model, no fallback
    got, _text, status = det.read(img)
    assert (got, status) == (pytest.approx(value), 0), det.last_text


def test_dialog_test_read_shows_conf_and_reason(make_window, fake_general):
    """The dialog's Test read runs the detector's own read path (off the GUI thread,
    AVD-7) and shows the engine's confidence and why the read was refused."""
    from qtpy.QtGui import QImage

    from ferrodac.ui.docks import ImageConfigDialog

    fake_general(line=("12", 0.43), detect=[])
    w = make_window()
    dlg = ImageConfigDialog(w.dashboard, "cam")
    try:
        assert dlg._gather()["min_conf"] == 0.7
        dlg._engine.setCurrentIndex(dlg._engine.findData("general"))
        img = QImage(100, 40, QImage.Format.Format_RGB888)
        img.fill(0xFFFFFF)
        dlg.panel = types.SimpleNamespace(_last_img=img)
        dlg.editor.set_current_roi((0, 0, 100, 40))
        dlg._request_preview()
        dlg._preview_fut.result(timeout=10)          # the read runs in the dialog's pool
        dlg._collect_preview()                       # what the dialog's timer does
        shown = dlg._result.text()
        assert "0.43" in shown and "low confidence" in shown
        det = D.Detector(id="det1", name="P", sink_key="cam", roi=(0, 0, 4, 4),
                         min_conf=0.55)
        with w.dashboard._det_lock:                      # no CVRunner thread
            w.dashboard._detectors["det1"] = det
        dlg._reload_list()
        dlg._on_select(0)
        assert dlg._current_detector().min_conf == pytest.approx(0.55)
    finally:
        dlg.close()                                  # stops its timers and its pool
        dlg.deleteLater()
