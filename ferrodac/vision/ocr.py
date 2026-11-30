"""OCR backends + frame helpers.

The recogniser is **pluggable** — a detector picks an engine by key:

  - ``general``   — a DNN OCR (PP-OCR via ONNX Runtime / RapidOCR). Far more
                    robust across printed / LCD / seven-segment / scene text;
                    works on the raw colour crop. The default when available.
  - ``tesseract`` — fast and light, great on clean printed digits with a
                    character whitelist; weak on segmented / styled displays.

Each engine takes the cropped ROI, the detector (for its preprocessing / whitelist
/ min_conf prefs) and a ``mode`` and returns an :class:`OcrResult` (text, confidence,
debug image). ``mode='line'`` reads the crop as one line of text (the General engine
first cuts it down to the ink's rows, and to its columns where the strips beside the
ink are flat, so a loose ROI's value is not shrunk and a faint edge glyph is not
dropped); ``'detect'`` (only engines with ``supports_detect``) first locates text
boxes in the whole crop. The detector runs the line read and falls back to a detect
read when that is refused (``Detector.read``).
"""

from __future__ import annotations

import logging
import os
import shutil
import threading
import unicodedata
from dataclasses import dataclass, field
from typing import Optional

import numpy as np

from .. import _qtbinding  # noqa: F401  selects QT_API before qtpy import
from qtpy.QtGui import QImage

from ..core.proc import run_hidden

try:
    import cv2
    _HAVE_CV2 = True
except Exception:  # pragma: no cover
    cv2 = None
    _HAVE_CV2 = False

_TESSERACT = shutil.which("tesseract")

log = logging.getLogger(__name__)


def have_ocr() -> bool:
    return _HAVE_CV2 and bool(available_engines())


def _env_count(name: str, default: int) -> int:
    """The environment variable ``name`` as a count >= 1; unset, not an integer or
    below 1 gives ``default``."""
    try:
        v = int(os.environ.get(name, default))
    except ValueError:
        return default
    return v if v >= 1 else default


def _ocr_threads() -> int:
    """ONNX Runtime intra-op threads per General-engine read:
    ``FERRODAC_OCR_THREADS``, default 1. Read when the model is built (once)."""
    return _env_count("FERRODAC_OCR_THREADS", 1)


# --------------------------------------------------------------------------- #
#  Frame conversion
# --------------------------------------------------------------------------- #
def qimage_to_rgb(qimg: QImage) -> np.ndarray:
    """QImage -> contiguous (H, W, 3) uint8 RGB array."""
    img = qimg.convertToFormat(QImage.Format.Format_RGB888)
    w, h, bpl = img.width(), img.height(), img.bytesPerLine()
    buf = bytes(img.constBits())
    arr = np.frombuffer(buf, np.uint8).reshape((h, bpl))
    return np.ascontiguousarray(arr[:, : w * 3].reshape((h, w, 3)))


# --------------------------------------------------------------------------- #
#  Preprocess + recognise
# --------------------------------------------------------------------------- #
def preprocess(rgb: np.ndarray, invert: bool = False, threshold: bool = False,
               scale: int = 3, adaptive: bool = False, denoise: bool = False,
               rotate: float = 0.0, thresh_value: int = 0) -> np.ndarray:
    """Grayscale → deskew → upscale → denoise → invert → binarize.

    Binarization (when ``threshold``): adaptive Gaussian, manual (``thresh_value``
    > 0), or Otsu (default). Built general for mixed displays.
    """
    gray = cv2.cvtColor(rgb, cv2.COLOR_RGB2GRAY)
    if rotate:
        h, w = gray.shape
        m = cv2.getRotationMatrix2D((w / 2, h / 2), rotate, 1.0)
        gray = cv2.warpAffine(gray, m, (w, h), flags=cv2.INTER_CUBIC,
                              borderMode=cv2.BORDER_REPLICATE)
    if scale and scale != 1:
        gray = cv2.resize(gray, None, fx=scale, fy=scale,
                          interpolation=cv2.INTER_CUBIC)
    if denoise:
        gray = cv2.medianBlur(gray, 3)
    if invert:
        gray = cv2.bitwise_not(gray)
    if threshold:
        if adaptive:
            gray = cv2.adaptiveThreshold(gray, 255, cv2.ADAPTIVE_THRESH_GAUSSIAN_C,
                                         cv2.THRESH_BINARY, 31, 10)
        elif thresh_value and thresh_value > 0:
            gray = cv2.threshold(gray, thresh_value, 255, cv2.THRESH_BINARY)[1]
        else:
            gray = cv2.threshold(gray, 0, 255,
                                 cv2.THRESH_BINARY + cv2.THRESH_OTSU)[1]
    return gray


def recognize(gray: np.ndarray, whitelist: str = "", psm: int = 7) -> str:
    """Run Tesseract on a (preprocessed) single-channel image, return raw text."""
    if _TESSERACT is None or not _HAVE_CV2:
        return ""
    ok, png = cv2.imencode(".png", gray)
    if not ok:
        return ""
    cmd = [_TESSERACT, "stdin", "stdout", "--psm", str(psm), "-l", "eng"]
    if whitelist:
        cmd += ["-c", f"tessedit_char_whitelist={whitelist}"]
    try:
        out = run_hidden(cmd, input=png.tobytes(),
                         capture_output=True, timeout=5)
        return out.stdout.decode("utf-8", "replace").strip()
    except Exception:
        return ""


# minus / hyphen / dash look-alikes OCR returns for the sign (after NFKC)
_DASHES = str.maketrans(dict.fromkeys(
    "\u2212\u2010\u2011\u2012\u2013\u2014\ufe63\uff0d", "-"))


# super/subscript digits and signs: split off as ' ' + the ASCII char BEFORE NFKC
# (which would fuse them into the number: '10\u2075' -> '105', 'm\u00b3' -> 'm3')
_SCRIPTS = str.maketrans({c: " " + d for c, d in zip(
    "\u2070\u00b9\u00b2\u00b3\u2074\u2075\u2076\u2077\u2078\u2079"
    "\u2080\u2081\u2082\u2083\u2084\u2085\u2086\u2087\u2088\u2089"
    "\u207a\u207b\u208a\u208b", "01234567890123456789+-+-", strict=True)})


def normalize_ocr_text(text: str) -> str:
    """NFKC-normalise OCR text (fullwidth digits / points / commas become ASCII) and
    map minus / dash look-alikes to '-'. Shared by the whitelist filter and
    ``detector.parse_number`` so both see the same characters.

    A super/subscript digit or sign is split off first, as a space plus the ASCII
    character ('m\u00b3' becomes 'm 3', '10\u2075' becomes '10 5'), so it can
    never fuse into the value: the read then fails to parse (a stray digit, or two
    numbers) instead of publishing 105 for 10\u2075."""
    return unicodedata.normalize("NFKC", text.translate(_SCRIPTS)).translate(_DASHES)


def _whitelist_filter(text: str, whitelist: str) -> str:
    """Normalise (``normalize_ocr_text``), then blank every character outside
    ``whitelist`` to a space and collapse runs of spaces.

    Normalising first keeps a typographic minus or a fullwidth digit, which the
    whitelist would otherwise blank: '\u221212.5' gives '-12.5', not '12.5'. Blanking
    (not deleting) keeps the pieces apart, so a read the whitelist cannot represent
    fails to parse instead of fusing into another number: '1.2E-5' under
    '0123456789.-' gives '1.2 -5', not '1.2-5'. A unit's superscript digit is
    split off as an ASCII one, so '12.5 m\u00b3' gives '12.5 3', which fails to
    parse (a stray digit) rather than reading 12.5.

    With an empty whitelist (text / bool detectors) the text is only stripped, not
    normalised: those publish what the engine read."""
    if not whitelist:
        return text.strip()
    allowed = set(whitelist)
    text = normalize_ocr_text(text)
    return " ".join("".join(c if c in allowed else " " for c in text).split())


def _rotate(gray, deg):
    h, w = gray.shape[:2]
    m = cv2.getRotationMatrix2D((w / 2, h / 2), deg, 1.0)
    return cv2.warpAffine(gray, m, (w, h), flags=cv2.INTER_CUBIC,
                          borderMode=cv2.BORDER_REPLICATE)


_FLAT = 0.15        # a side strip is flat within this fraction of the ink contrast


def _ink_crop(img):
    """``img`` (RGB) cut down to its ink for the line read; the whole image when it
    has no ink.

    Ink is the minority class of a grayscale Otsu threshold, so dark-on-light and
    light-on-dark displays both work. Rows: the ink's vertical extent plus a margin
    m = max(2, ink height // 8) px. Columns: the ink's horizontal extent plus m, but
    each side strip that cut would remove (within those rows) is removed only when it
    is flat: after a 3x3 box blur no pixel differs from the strip's median by more
    than ``_FLAT`` x the ink contrast (the gap between the two Otsu class means). A
    side strip that is not flat keeps its columns, out to the crop's edge. All
    clamped to the image.

    The cut is for a loose ROI: squeezed whole into the recogniser's 48 px input, the
    value shrinks to a fraction of that height and reads confidently wrong (a
    dropped minus or point). The flatness test is for a glyph lighter than the
    global threshold, washed out by a reflection or a sign drawn lighter than the
    digits: it is not ink, and cutting to the ink's columns dropped it and read the
    rest ('0.75' for '-0.75') at full confidence, on a tight ROI too. A clean or
    lightly noisy margin is flat, so a loose ROI still loses it."""
    gray = cv2.cvtColor(img, cv2.COLOR_RGB2GRAY)
    ink = cv2.threshold(gray, 0, 255, cv2.THRESH_BINARY + cv2.THRESH_OTSU)[1] > 0
    if 2 * int(ink.sum()) > ink.size:          # bright is the majority: dark ink
        ink = ~ink
    ys, xs = np.nonzero(ink)
    if not len(ys):
        return img
    y0, y1, x0, x1 = int(ys.min()), int(ys.max()) + 1, int(xs.min()), int(xs.max()) + 1
    m = max(2, (y1 - y0) // 8)
    h, w = gray.shape
    r0, r1 = max(0, y0 - m), min(h, y1 + m)
    c0, c1 = max(0, x0 - m), min(w, x1 + m)
    tol = _FLAT * abs(float(gray[ink].mean()) - float(gray[~ink].mean()))
    band = gray[r0:r1].astype(np.float32)
    if c0 > 0 and not _flat(band[:, :c0], tol):
        c0 = 0                                  # a faint glyph left of the ink
    if c1 < w and not _flat(band[:, c1:], tol):
        c1 = w                                  # ... or right of it
    return img[r0:r1, c0:c1]


def _flat(strip, tol):
    """True when, after a 3x3 box blur (which keeps camera noise from counting), no
    pixel of ``strip`` (float grayscale) differs from its median by more than
    ``tol``."""
    smooth = cv2.blur(strip, (3, 3), borderType=cv2.BORDER_REPLICATE)
    return float(np.abs(smooth - np.median(strip)).max()) <= tol


# --------------------------------------------------------------------------- #
#  Engines
# --------------------------------------------------------------------------- #
@dataclass
class OcrResult:
    """One engine read: the ``text`` (restricted to the detector's whitelist), the
    engine's confidence ``conf`` in [0, 1] (None when the engine reports none, as
    Tesseract, or read nothing) and the ``debug`` image the engine saw (grayscale,
    for the dialog)."""

    text: str
    conf: Optional[float] = None
    debug: Optional[np.ndarray] = field(default=None, compare=False, repr=False)


class _Engine:
    key = ""
    label = ""
    supports_detect = False      # has a 'detect' mode (text detection + recognition)

    def available(self) -> bool:
        return False

    def read(self, rgb, det, mode="line") -> OcrResult:
        return OcrResult("")


class TesseractEngine(_Engine):
    key = "tesseract"
    label = "Tesseract — fast, clean printed digits"

    def available(self) -> bool:
        return _TESSERACT is not None and _HAVE_CV2

    def read(self, rgb, det, mode="line") -> OcrResult:
        """One Tesseract run (``det.psm`` page mode, whatever ``mode``): it reports
        no confidence, so ``conf`` is None and the min_conf gate does not apply."""
        gray = preprocess(rgb, det.invert, det.threshold, det.scale, det.adaptive,
                          det.denoise, det.rotate, det.thresh_value)
        return OcrResult(recognize(gray, det.whitelist, det.psm), None, gray)


class GeneralEngine(_Engine):
    """PP-OCR (RapidOCR / ONNX Runtime) — a DNN that reads the *raw colour* crop.

    ``mode='line'`` runs recognition only (no text detection, no angle
    classification) on the crop cut down to its ink (``_ink_crop``): the ink's rows
    and the ink's columns, except that a strip beside the ink that is not flat (it
    may hold a glyph lighter than the ink threshold) is kept out to the crop's edge.
    On a tight single-value ROI recognition only reads every character, where the
    detector cuts the value into pieces and drops minus signs; on a loose ROI the
    cut keeps the value from shrinking to a fraction of the recogniser's 48 px
    input, where it read confidently wrong ('0.75' for '-0.75').
    ``mode='detect'`` pads the whole crop and runs the full pipeline; its
    boxes below ``det.min_conf`` are dropped, the rest joined in reading order. A
    detect read whose text touches the ROI edge (a kept box reaching into the pad)
    is refused as a whole: on a tight ROI those boxes are fragments of a value the
    detector cut apart, and joining the rest would publish a wrong number.

    One model instance is shared by every detector and thread (the CV runner's pool
    and the dialog): it is built lazily, once, under ``_lock``; a failed build is
    logged once and disables the engine (``_ok = False``) instead of being retried
    on every read. It is built with ``_ocr_threads()`` intra-op threads (env
    ``FERRODAC_OCR_THREADS``, default 1) and one inter-op thread, which RapidOCR
    applies to its detection, classification and recognition sessions: RapidOCR's
    own default (every core) made one read take ~17 cores. The CPU the CV runner's
    reads use is then bounded at its workers x these threads."""

    key = "general"
    label = "General — DNN (PP-OCR), most robust"
    supports_detect = True
    _ocr = None
    _ok = None                  # None: not probed; False: not importable / build failed
    _lock = threading.Lock()    # guards the lazy model build and _failures
    _failures = 0               # model call exceptions (rate-limits their log)

    def available(self) -> bool:
        if GeneralEngine._ok is None:
            try:
                import rapidocr_onnxruntime  # noqa: F401
                GeneralEngine._ok = _HAVE_CV2
            except Exception:
                GeneralEngine._ok = False
        return bool(GeneralEngine._ok)

    def _engine(self):
        """The shared RapidOCR instance, built on first use; None if it cannot be."""
        eng = GeneralEngine._ocr
        if eng is not None:
            return eng
        with GeneralEngine._lock:
            if GeneralEngine._ocr is None and GeneralEngine._ok is not False:
                try:
                    from rapidocr_onnxruntime import RapidOCR
                    GeneralEngine._ocr = RapidOCR(
                        intra_op_num_threads=_ocr_threads(),
                        inter_op_num_threads=1)
                except Exception:
                    log.warning("General OCR engine: the PP-OCR model could not be "
                                "loaded; the engine is disabled", exc_info=True)
                    GeneralEngine._ok = False
            return GeneralEngine._ocr

    def _run(self, img, **kw):
        """Call the model on an RGB image; a model exception is logged (the first 3
        and every 100th) and reads as nothing."""
        eng = self._engine()
        if eng is None:
            return None
        try:
            res, _elapse = eng(cv2.cvtColor(img, cv2.COLOR_RGB2BGR), **kw)
            return res
        except Exception:
            with GeneralEngine._lock:
                GeneralEngine._failures += 1
                n = GeneralEngine._failures
            if n <= 3 or n % 100 == 0:
                log.warning("General OCR engine: model call failed (failure #%d)", n,
                            exc_info=True)
            return None

    def read(self, rgb, det, mode="line") -> OcrResult:
        img = rgb
        if det.rotate:
            img = _rotate(img, det.rotate)
        if mode == "detect":
            text, conf, img = self._read_detect(img, det)
        else:
            text, conf, img = self._read_line(img)
        gray = cv2.cvtColor(img, cv2.COLOR_RGB2GRAY)
        return OcrResult(_whitelist_filter(text, det.whitelist), conf, gray)

    def _read_line(self, img):
        img = _ink_crop(img)                    # a loose ROI: cut to the ink
        h = img.shape[0]
        if h < 48:                              # the recogniser's input height
            f = 48.0 / max(h, 1)
            img = cv2.resize(img, None, fx=f, fy=f, interpolation=cv2.INTER_CUBIC)
        res = self._run(img, use_det=False, use_cls=False, use_rec=True)
        text = " ".join(str(t) for t, _s in res or ()).strip()   # [[text, score]]
        if not text:
            return "", None, img
        return text, min(float(s) for _t, s in res), img

    def _read_detect(self, img, det):
        h = img.shape[0]
        if h < 96:                              # DNN likes a reasonable height
            f = 96.0 / max(h, 1)
            img = cv2.resize(img, None, fx=f, fy=f, interpolation=cv2.INTER_CUBIC)
        h_up, w_up = img.shape[:2]
        # the text detector needs a margin round the text: on a tight crop it cuts
        # the value into pieces
        pad = max(16, h_up // 2)
        img = cv2.copyMakeBorder(img, pad, pad, pad, pad, cv2.BORDER_REPLICATE)
        res = self._run(img, use_det=True, use_cls=True, use_rec=True)
        boxes = []                              # (centre y, min x, height, text, score)
        edge = False                            # a kept box reaches into the pad
        for box, text, score in res or ():
            if float(score) < det.min_conf:
                continue
            xs = [float(p[0]) for p in box]
            ys = [float(p[1]) for p in box]
            edge = edge or (min(xs) < pad or min(ys) < pad
                            or max(xs) > pad + w_up or max(ys) > pad + h_up)
            boxes.append((sum(ys) / len(ys), min(xs), max(ys) - min(ys),
                          str(text), float(score)))
        if not boxes or edge:
            # text touching the ROI edge: on a tight crop these boxes are fragments
            # of the value, and dropping only them would fuse the rest into a wrong
            # number. Refuse the whole read (the line read's refusal stands)
            return "", None, img
        conf = min(b[4] for b in boxes)
        cys = [b[0] for b in boxes]
        if max(cys) - min(cys) > 0.5 * float(np.median([b[2] for b in boxes])):
            # more than one line: keep the lines apart, so the parser refuses a
            # numeric read rather than fusing two values into one
            boxes.sort(key=lambda b: (b[0], b[1]))
            return " ".join(b[3] for b in boxes), conf, img
        boxes.sort(key=lambda b: b[1])          # one line: left to right
        sep = "" if det.numeric else " "
        return sep.join(b[3] for b in boxes), conf, img


_ENGINES = [GeneralEngine(), TesseractEngine()]
_BY_KEY = {e.key: e for e in _ENGINES}


def available_engines() -> list:
    """[(key, label)] for every engine usable in this environment (best first)."""
    return [(e.key, e.label) for e in _ENGINES if e.available()]


def get_engine(key: str) -> _Engine:
    eng = _BY_KEY.get(key)
    if eng is not None and eng.available():
        return eng
    fallback = available_engines()
    return _BY_KEY[fallback[0][0]] if fallback else _BY_KEY["tesseract"]


def default_engine() -> str:
    eng = available_engines()
    return eng[0][0] if eng else "tesseract"


def ocr_backend() -> str:
    """Human-readable summary of available engines (for the config dialog hint)."""
    eng = available_engines()
    return ", ".join(label.split(" —")[0] for _k, label in eng) if eng else "none"
