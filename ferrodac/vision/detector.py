"""A Detector — an OCR-backed virtual source reading a ROI of a frame.

It crops its region of interest, recognises text, and turns it into a trustworthy
routable value:

    OCR text → confidence gate → parse → gain·x + offset → accept-window → stability

with a failure policy (NaN gap / zero / hold-last) whenever a step rejects the
read; a camera whose frames stop coming bypasses that policy (``stale_reading``).
The OCR is a line read first and, when that is refused, a detect read (see
``Detector.read``). The Dashboard registers each Detector as a normal SourcePort.
"""

from __future__ import annotations

import math
import re
from collections import Counter, deque
from dataclasses import dataclass, field
from typing import Optional

from .ocr import OcrResult, get_engine, normalize_ocr_text, preprocess

# One number: sign, digits with '.'/',' separators (a bare leading or trailing one
# allowed: '.5', '5.'), optional exponent. Spaces are NOT part of a number.
_NUM_TOKEN_RE = re.compile(r"[-+]?(?:\d+(?:[.,]\d+)*[.,]?|[.,]\d+)(?:[eE][-+]?\d+)?")
_STRAY_RE = re.compile(r"[0-9.,+\-]")          # a numeric char outside the token
_EXP_TAIL_RE = re.compile(r"\s*[eE]")          # '1.2E-' / '1.2 E-5': a broken exponent
# An e/E that is a unit letter, not an exponent: not glued to a digit/separator
# before it, and no (signed) digit after it. '25.0 sec' -> '25.0 s c', '70 eV' ->
# '70  V'; '1.2E-5' and '1e3' keep theirs; '1.2E' (glued, nothing after) stays and
# is refused as a broken exponent.
_UNIT_E_RE = re.compile(r"(?<![0-9.,])[eE](?![-+]?\d)")
_TRUE = ("1", "on", "true", "yes", "hi", "high")
_FALSE = ("0", "off", "false", "no", "lo", "low")

# parse_as -> routing dtype (what compatible-sink filtering uses)
_PARSE_DTYPE = {"float": "float", "int": "float", "bool": "bool", "text": "string"}

PARSE_LABELS = [("float", "Float"), ("int", "Integer"),
                ("bool", "Boolean"), ("text", "Text")]
FAIL_LABELS = [("nan", "Not-a-number (gap)"), ("zero", "Zero / empty"),
               ("hold", "Hold last good")]
DECIMAL_LABELS = [("auto", "Auto — 1.5 or 1,5 (1,234 is ambiguous)"),
                  (".", "Point — 1,234.5"), (",", "Comma — 1.234,5")]
DECIMAL_MODES = tuple(k for k, _ in DECIMAL_LABELS)
WHITELIST_PRESETS = {
    "float": "0123456789.,+-eE", "int": "0123456789.,+-", "bool": "", "text": "",
}
# The presets before strict parsing: they strip the exponent / '+' / ',' and are
# upgraded on load (Detector.__post_init__); a hand-edited whitelist is kept.
_LEGACY_WHITELIST_PRESETS = {"float": "0123456789.-", "int": "0123456789-"}

# Configurable fields that are serialized with a saved session.
CONFIG_FIELDS = (
    "engine", "parse_as", "on_fail", "whitelist", "decimal", "min_conf", "unit",
    "scale", "invert", "threshold", "adaptive", "thresh_value", "denoise", "rotate",
    "gain", "offset", "vmin", "vmax", "smooth", "rate_hz",
)


def _separators(mant: str, decimal: str):
    """Digits-and-separators mantissa → (Python float literal, reason)."""
    if decimal == "auto":
        seps = [c for c in mant if c in ".,"]
        if len(set(seps)) > 1:
            return None, "mixed '.' and ',' separators"
        if len(seps) > 1:
            return None, f"more than one {seps[0]!r} separator"
        if seps == [","]:
            if len(mant.partition(",")[2]) == 3:
                return None, "ambiguous comma (decimal or thousands?): pick a separator"
            return mant.replace(",", "."), ""
        return mant, ""
    dec, grp = decimal, ("," if decimal == "." else ".")
    if mant.count(dec) > 1:
        return None, f"more than one decimal {dec!r}"
    whole, has_dec, frac = mant.partition(dec)
    if grp in frac:
        return None, f"{grp!r} after the decimal {dec!r}"
    if grp in whole:
        groups = whole.split(grp)
        if not (1 <= len(groups[0]) <= 3 and all(len(g) == 3 for g in groups[1:])):
            return None, f"{grp!r} is not a thousands separator here"
        whole = "".join(groups)
    return whole + ("." if has_dec else "") + frac, ""


def parse_number(text: str, decimal: str = "auto"):
    """OCR text → ``(value, "")`` for exactly one well-formed number, else
    ``(None, reason)``.

    The text is normalised by ``ocr.normalize_ocr_text`` (NFKC: fullwidth digits /
    points; minus look-alikes become '-'), the same step the engine whitelist filter
    runs first. It must hold exactly ONE number (spaces split numbers, they are never
    deleted); unit letters and spaces around it are fine (an e/E that is not an
    exponent, as in 'sec', 'eV' or 'degC', is a unit letter), but a stray digit, sign
    or separator, a broken exponent ('1.2E-', '1.2E') or an exponent marker before
    the number ('E-01', an error code) rejects the read rather than reading a
    fragment of it. ``decimal`` is the decimal separator: '.' (',' only as thousands
    groups), ',' (the mirror image) or 'auto' — one separator at most; a lone ',' is
    the decimal unless exactly three digits follow it (then it is ambiguous).
    """
    if decimal not in DECIMAL_MODES:
        raise ValueError(f"decimal must be one of {DECIMAL_MODES}, not {decimal!r}")
    t = _UNIT_E_RE.sub(" ", normalize_ocr_text(text or ""))
    if not t.strip():
        return None, "no text"
    tokens = list(_NUM_TOKEN_RE.finditer(t))
    if not tokens:
        return None, "no number"
    if len(tokens) > 1:
        return None, f"more than one number ({len(tokens)})"
    m = tokens[0]
    head, tail = t[:m.start()], t[m.end():]
    if _EXP_TAIL_RE.match(tail):
        return None, "broken exponent"
    if head.rstrip()[-1:] in ("e", "E"):            # 'E-01': an error code, not -1
        return None, "exponent marker before the number"
    for where, part in (("before", head), ("after", tail)):
        stray = _STRAY_RE.search(part)
        if stray:
            return None, f"stray {stray.group()!r} {where} the number"
    tok = m.group()
    sign = tok[0] if tok[0] in "+-" else ""
    body = tok[len(sign):]
    cut = next((i for i, c in enumerate(body) if c in "eE"), len(body))
    literal, reason = _separators(body[:cut], decimal)
    if literal is None:
        return None, reason
    v = float(sign + literal + body[cut:])
    if not math.isfinite(v):
        return None, "number out of range"
    return v, ""


@dataclass
class Detector:
    id: str
    name: str
    sink_key: str                  # the image display sink it reads from
    roi: tuple                     # (x, y, w, h) in image pixels
    engine: str = "general"        # general (DNN) | tesseract
    parse_as: str = "float"        # float | int | bool | text
    on_fail: str = "nan"           # nan | zero | hold
    whitelist: str = WHITELIST_PRESETS["float"]
    decimal: str = "auto"          # decimal separator: auto | . | ,  (parse_number)
    # refuse an engine read scoring below this (Tesseract reports no score: not
    # applied); measured: wrong General reads score 0.43-0.63, right ones >= 0.83
    min_conf: float = 0.7
    unit: str = ""
    psm: int = 7
    # preprocessing
    scale: int = 3
    invert: bool = False
    threshold: bool = False
    adaptive: bool = False         # adaptive vs Otsu/manual when threshold is on
    thresh_value: int = 0          # >0 = manual threshold, else Otsu
    denoise: bool = False
    rotate: float = 0.0            # degrees (deskew)
    # value pipeline
    gain: float = 1.0
    offset: float = 0.0
    vmin: Optional[float] = None
    vmax: Optional[float] = None
    smooth: int = 1                # stability window (median/mode of last N)
    rate_hz: float = 5.0
    # runtime state
    panel: object = None
    last_text: str = ""
    last_value: object = None
    last_reason: str = ""          # why the last read failed gate/parse ("" if parsed)
    last_conf: Optional[float] = None    # the last read's engine confidence
    last_debug: object = field(default=None, repr=False, compare=False)  # its image
    _good: object = field(default=None, repr=False)        # rolling window
    _last_good: object = field(default=None, repr=False)

    def __post_init__(self):
        if self.decimal not in DECIMAL_MODES:
            raise ValueError(f"decimal must be one of {DECIMAL_MODES}, "
                             f"not {self.decimal!r}")
        if self.whitelist == _LEGACY_WHITELIST_PRESETS.get(self.parse_as):
            self.whitelist = WHITELIST_PRESETS[self.parse_as]

    @property
    def dtype(self) -> str:
        return _PARSE_DTYPE.get(self.parse_as, "string")

    @property
    def numeric(self) -> bool:
        return self.parse_as in ("float", "int")

    # -- processing ----------------------------------------------------------
    def crop(self, rgb):
        x, y, w, h = self.roi
        H, W = rgb.shape[:2]
        x = max(0, min(int(x), W - 1))
        y = max(0, min(int(y), H - 1))
        w = max(1, min(int(w), W - x))
        h = max(1, min(int(h), H - y))
        return rgb[y:y + h, x:x + w]

    def preprocessed(self, rgb):
        return preprocess(self.crop(rgb), self.invert, self.threshold, self.scale,
                          self.adaptive, self.denoise, self.rotate, self.thresh_value)

    def read(self, rgb):
        """OCR + gate + parse + transform + range + stability →
        (value, raw_text, status).

        A line read first (for the General engine: recognition only, on the crop cut
        to its ink's rows, and to its columns where the strips beside the ink are
        flat, read as one line). If it is refused (below ``min_conf``, or it does not
        parse) and the engine has a detect mode, a detect read (text boxes on the
        whole crop, padded) is tried and kept if it parses; a detect read whose
        text touches the ROI edge is refused (it reads nothing). Otherwise the line
        read stands, with its reason.
        ``last_text`` / ``last_conf`` / ``last_debug`` / ``last_reason`` describe the
        read kept."""
        eng = get_engine(self.engine)
        crop = self.crop(rgb)
        res = eng.read(crop, self, mode="line")
        raw, ok = self._accept(res)
        if not ok and eng.supports_detect:
            reason = self.last_reason
            alt = eng.read(crop, self, mode="detect")
            alt_raw, alt_ok = self._accept(alt)
            if alt_ok:
                res, raw, ok = alt, alt_raw, True
            else:
                self.last_reason = reason
        self.last_text, self.last_conf, self.last_debug = res.text, res.conf, res.debug
        value, status = self._finalize(raw, ok)
        self.last_value = value
        return value, res.text, status

    # -- pipeline stages -----------------------------------------------------
    def _accept(self, res: OcrResult):
        """An engine read → (raw_value, ok): refused as 'low confidence' when the
        engine scored it below ``min_conf`` (a None score skips the gate), else
        ``_parse_raw``. Sets ``last_reason``."""
        if res.conf is not None and res.conf < self.min_conf:
            self.last_reason = f"low confidence ({res.conf:.2f} < {self.min_conf:g})"
            return None, False
        return self._parse_raw(res.text)

    def _parse_raw(self, text: str):
        """OCR text → (raw_value, ok) — no transform / failure policy yet.

        Sets ``last_reason`` to why the text did not parse ("" when it did)."""
        self.last_reason = ""
        if self.parse_as == "text":
            if not text:
                self.last_reason = "no text"
            return text, bool(text)
        if self.parse_as == "bool":
            t = text.strip().lower()
            if t in _TRUE:
                return True, True
            if t in _FALSE:
                return False, True
            self.last_reason = "not an on/off word"
            return None, False
        v, self.last_reason = parse_number(text, self.decimal)
        if v is None:
            return None, False
        return (float(round(v)) if self.parse_as == "int" else v), True

    def _finalize(self, raw, ok):
        if ok and self.numeric:
            raw = self.gain * raw + self.offset
            if (self.vmin is not None and raw < self.vmin) or \
               (self.vmax is not None and raw > self.vmax):
                ok = False                      # outside the accept-window
        if ok:
            self._push(raw)
            return self._smoothed(), 0
        return self._on_fail()

    def _push(self, v):
        n = max(1, int(self.smooth))
        if self._good is None or self._good.maxlen != n:
            self._good = deque(self._good or (), maxlen=n)
        self._good.append(v)
        self._last_good = v

    def _smoothed(self):
        w = list(self._good or ())
        if not w:
            return self._last_good
        if self.numeric:
            s = sorted(w)
            med = s[len(s) // 2] if len(s) % 2 else (s[len(s) // 2 - 1] + s[len(s) // 2]) / 2
            return float(round(med)) if self.parse_as == "int" else med
        return Counter(w).most_common(1)[0][0]      # mode for bool/text

    def _on_fail(self):
        empty = False if self.parse_as == "bool" else ("" if self.parse_as == "text" else 0.0)
        if self.on_fail == "zero":
            return empty, 0
        if self.on_fail == "hold" and self._last_good is not None:
            return self._last_good, 0
        nan = float("nan") if self.numeric else empty
        return nan, 1

    def stale_reading(self):
        """The reading for a frame that stopped coming (a stale or vanished camera)
        → ``(value, 1)``: NaN for a numeric detector, '' for text, False for bool,
        whatever ``on_fail`` says — 'hold' or 'zero' would pass a dead camera off
        as a good value. Clears the smoothing window, so the first read after the
        outage is not averaged with values from before it; ``last_value`` becomes
        the value published (the camera view's overlay shows it)."""
        self._good = None
        if self.numeric:
            value = float("nan")
        else:
            value = False if self.parse_as == "bool" else ""
        self.last_value = value
        return value, 1
