"""Shared UI helpers (colours, formatting, the settings store) used across panels
and the shell."""

from __future__ import annotations

import math
import time
from functools import lru_cache

from ..core.device import Status

CHANNEL_COLORS = [
    "#4fc3f7", "#ff8a65", "#81c784", "#ba68c8", "#ffd54f", "#e57373",
    "#64b5f6", "#a1887f", "#4db6ac", "#f06292",
]
# what the channel settings dialog calls them
CHANNEL_COLOR_NAMES = {
    "#4fc3f7": "Sky blue", "#ff8a65": "Orange", "#81c784": "Green",
    "#ba68c8": "Purple", "#ffd54f": "Yellow", "#e57373": "Red", "#64b5f6": "Blue",
    "#a1887f": "Brown", "#4db6ac": "Teal", "#f06292": "Pink",
}

STATUS_COLORS = {
    Status.DISCOVERED: "#7f8a99",
    Status.CONNECTING: "#ffd54f",
    Status.CONNECTED: "#69db7c",
    Status.ERROR: "#ff6b6b",
    Status.DISCONNECTED: "#7f8a99",
}

# An instrument-reported condition (core.reading.status_text: "Underrange",
# "Sensor off", …) is drawn in this amber wherever the value would be — a readout,
# gauge, bar or Sources card: a state of the gauge, not a number.
FLAG_COLOR = "#f0b429"

# -- plot image exports: Light or Dark (DESIGN §14, decided 2026-12-18) ------------
# A chart's image export is drawn Light (white paper, dark axes) unless its export
# settings say "dark" explicitly: a spec without "theme" (every layout up to 1.4.4,
# an older bench's dialog, a procedure's bare chart) exports light.
EXPORT_THEMES = ("light", "dark")
EXPORT_THEME_DEFAULT = "light"
# WCAG 2.x contrast against the white page that a light export keeps: 3:1 for lines
# and marks (1.4.11, non-text graphics), 4.5:1 for text drawn in a curve's or a
# tag's colour (1.4.3, normal text).
EXPORT_MARK_CONTRAST = 3.0
EXPORT_TEXT_CONTRAST = 4.5


def export_theme(spec) -> str:
    """The theme an export spec (or a bare theme name) asks for: "dark" only when
    it says so; no ``theme`` key, no spec or a value this build does not know is
    "light"."""
    theme = spec.get("theme") if isinstance(spec, dict) else spec
    theme = str(theme or "").strip().lower()
    return theme if theme in EXPORT_THEMES else EXPORT_THEME_DEFAULT


def _srgb_to_linear(c: float) -> float:
    v = c / 255.0
    return v / 12.92 if v <= 0.04045 else ((v + 0.055) / 1.055) ** 2.4


def _linear_to_srgb(v: float) -> int:
    v = min(1.0, max(0.0, v))
    e = 12.92 * v if v <= 0.0031308 else 1.055 * v ** (1.0 / 2.4) - 0.055
    return int(round(e * 255.0))


def contrast_on_white(rgb) -> float:
    """WCAG 2.x contrast ratio of the opaque sRGB colour ``rgb`` (0-255 each, a
    blend's fractions too) against white: 1.0 (white) to 21.0 (black)."""
    r, g, b = (_srgb_to_linear(float(c)) for c in rgb[:3])
    return 1.05 / (0.2126 * r + 0.7152 * g + 0.0722 * b + 0.05)


def _cbrt(x: float) -> float:
    return math.copysign(abs(x) ** (1.0 / 3.0), x)


def _oklch(rgb) -> tuple:
    """(L, C, h) in OKLCH (Ottosson's OKLab, polar) of an sRGB colour."""
    r, g, b = (_srgb_to_linear(int(c)) for c in rgb[:3])
    lc = _cbrt(0.4122214708 * r + 0.5363325363 * g + 0.0514459929 * b)
    mc = _cbrt(0.2119034982 * r + 0.6806995451 * g + 0.1073969566 * b)
    sc = _cbrt(0.0883024619 * r + 0.2817188376 * g + 0.6299787005 * b)
    L = 0.2104542553 * lc + 0.7936177850 * mc - 0.0040720468 * sc
    a = 1.9779984951 * lc - 2.4285922050 * mc + 0.4505937099 * sc
    bb = 0.0259040371 * lc + 0.7827717662 * mc - 0.8086757660 * sc
    return L, math.hypot(a, bb), math.atan2(bb, a)


def _oklch_linear(L: float, C: float, h: float) -> tuple:
    """Linear sRGB (unclipped) of an OKLCH colour."""
    a, b = C * math.cos(h), C * math.sin(h)
    lc = (L + 0.3963377774 * a + 0.2158037573 * b) ** 3
    mc = (L - 0.1055613458 * a - 0.0638541728 * b) ** 3
    sc = (L - 0.0894841775 * a - 1.2914855480 * b) ** 3
    return (4.0767416621 * lc - 3.3077115913 * mc + 0.2309699292 * sc,
            -1.2684380046 * lc + 2.6097574011 * mc - 0.3413193965 * sc,
            -0.0041960863 * lc - 0.7034186147 * mc + 1.7076147010 * sc)


def _in_gamut(lin) -> bool:
    return all(-1e-7 <= c <= 1.0 + 1e-7 for c in lin)


def _oklch_srgb(L: float, C: float, h: float) -> tuple:
    """The 8-bit sRGB colour at lightness ``L`` and hue ``h`` with as much of the
    chroma ``C`` as sRGB holds there (a dark shade holds less: the chroma is cut,
    never the hue). ``C`` 0 is an exact grey."""
    if C <= 0.0:
        v = _linear_to_srgb(max(0.0, L) ** 3)
        return (v, v, v)
    if not _in_gamut(_oklch_linear(L, C, h)):
        lo, hi = 0.0, C
        for _ in range(24):
            mid = 0.5 * (lo + hi)
            if _in_gamut(_oklch_linear(L, mid, h)):
                lo = mid
            else:
                hi = mid
        C = lo
    return tuple(_linear_to_srgb(c) for c in _oklch_linear(L, C, h))


def _over_white(rgb, alpha: int) -> tuple:
    """The colour ``rgb`` drawn at ``alpha`` (0-255) over white shows as
    (source-over compositing, as QPainter blends on an image), unrounded: the
    pixel's own rounding is the painter's, a step either way."""
    a = alpha / 255.0
    return tuple(a * c + (1.0 - a) * 255.0 for c in rgb[:3])


@lru_cache(maxsize=4096)
def _darker_shade(rgb: tuple, min_contrast: float, alpha: int = 255) -> tuple:
    """``rgb`` itself when, drawn at ``alpha`` over white, it keeps ``min_contrast``;
    else the lightest shade of its OKLCH hue that does (searched on the OKLCH
    lightness, checked on the rounded 8-bit colour blended as drawn, so the answer
    always keeps it). When even black at ``alpha`` is too faint (a deliberately
    faint line), the opaque colour's shade: its tint then stays as faint as it
    was meant."""
    def enough(c) -> bool:
        return contrast_on_white(_over_white(c, alpha)) >= min_contrast
    if enough(rgb):
        return rgb
    if alpha < 255 and not enough((0, 0, 0)):
        return _darker_shade(rgb, min_contrast)
    L, C, h = _oklch(rgb)
    if C < 1e-5:                       # a grey (white, near-white): no hue to keep
        C, h = 0.0, 0.0
    lo, hi = 0.0, L
    best = _oklch_srgb(0.0, C, h)       # black: enough (checked above)
    for _ in range(28):
        mid = 0.5 * (lo + hi)
        cand = _oklch_srgb(mid, C, h)
        if enough(cand):
            lo, best = mid, cand
        else:
            hi = mid
    return best


def _parse_color(color) -> tuple:
    """(r, g, b, a|None) of "#rgb", "#rrggbb", "#rrggbbaa" (pyqtgraph's order) or an
    (r, g, b[, a]) sequence of 0-255 ints."""
    if isinstance(color, str):
        h = color.strip().lstrip("#")
        if len(h) == 3:
            h = "".join(c * 2 for c in h)
        if len(h) not in (6, 8):
            raise ValueError(f"not a colour: {color!r}")
        vals = [int(h[i:i + 2], 16) for i in range(0, len(h), 2)]
        return vals[0], vals[1], vals[2], (vals[3] if len(vals) == 4 else None)
    vals = [int(v) for v in color]
    if len(vals) not in (3, 4) or any(not 0 <= v <= 255 for v in vals):
        raise ValueError(f"not a colour: {color!r}")
    return vals[0], vals[1], vals[2], (vals[3] if len(vals) == 4 else None)


def export_color(color, theme: str = EXPORT_THEME_DEFAULT, *, text: bool = False,
                 blend: bool = False):
    """The colour a chart element drawn in ``color`` takes in an image export of
    ``theme``. Dark: ``color`` itself (the export looks as the screen does). Light
    (white paper): the same hue, its OKLCH lightness lowered just until the WCAG
    contrast against white reaches 3:1 (``text``: 4.5:1, for words drawn in the
    colour), so a pastel made for the dark screen stays readable on paper (the
    palette's yellow becomes ochre, its sky blue a mid blue); a colour already
    dark enough is returned unchanged. Alpha is kept as it is.

    ``blend``: the colour is a line, a mark or a word, drawn at its alpha over the
    page, so the contrast that counts is the one it shows: a tag line at 60 % alpha
    takes the darker shade that still reaches 3:1 once blended with the white (if
    even black at that alpha cannot, the opaque colour's shade). Without it (a
    fill: a recording span, a σ band) the opaque colour is shaded and the alpha
    keeps the fill the light tint it was meant to be, hiding no curve.

    Pure and deterministic: the one rule for every colour a light export draws (the
    palette, a project's colours, tag kinds, user picks, near-white included).
    ``color`` is "#rrggbb", "#rgb", "#rrggbbaa" or an (r, g, b[, a]) sequence;
    the result has the same form (a string comes back as lower-case hex)."""
    if export_theme(theme) != "light":
        return color
    r, g, b, a = _parse_color(color)
    need = EXPORT_TEXT_CONTRAST if text else EXPORT_MARK_CONTRAST
    alpha = 255 if a is None or not blend else a
    if alpha == 0:                     # drawn as nothing: nothing to read
        return color
    out = _darker_shade((r, g, b), need, alpha)
    if out == (r, g, b):
        return color
    if isinstance(color, str):
        tail = "" if a is None else f"{a:02x}"
        return "#{:02x}{:02x}{:02x}".format(*out) + tail
    return (*out,) if a is None else (*out, a)


# The colour per channel key, so a card, a chart curve and an LCD all match. The
# open project's colours (source_colors.json, core.channelcolors) come first: the
# same on every bench of the project and across restarts. A channel the project
# has no colour for gets one here, the first time this process meets it: a palette
# colour no project colour uses, the one the fewest keys use (palette order breaks
# ties), so with no project colours this is the plain round robin every version up
# to 1.4.2 used.
_COLOR_MAP: dict[str, str] = {}          # this process's colours, first met first
_PROJECT_COLORS: dict[str, str] = {}     # the open project's (set_project_colors)


def color_for(key: str) -> str:
    fixed = _PROJECT_COLORS.get(key)
    if fixed:
        return fixed
    color = _COLOR_MAP.get(key)
    if color is None:
        color = _COLOR_MAP[key] = _next_color()
    return color


def _next_color(avoid=()) -> str:
    """The palette colour to give a channel next: of the colours no project colour
    (nor any of ``avoid``) uses, the one the fewest keys use, palette order breaking
    ties; the least used of all when every palette colour is taken that way."""
    used: dict[str, int] = {}
    for c in {**_COLOR_MAP, **_PROJECT_COLORS}.values():
        used[c] = used.get(c, 0) + 1
    taken = set(_PROJECT_COLORS.values()) | set(avoid)
    free = [c for c in CHANNEL_COLORS if c not in taken] or CHANNEL_COLORS
    return min(free, key=lambda c: (used.get(c, 0), CHANNEL_COLORS.index(c)))


def project_colors() -> dict:
    """The open project's channel colours in force (a copy)."""
    return dict(_PROJECT_COLORS)


def set_project_colors(colors) -> list:
    """Install the open project's channel colours (key -> ``#rrggbb``), replacing
    the set in force. A channel the project has no colour for keeps the colour this
    process gave it, unless a project colour now uses that one: then it gets another
    (``_next_color``), so a colleague's colours arriving never leave two channels in
    one colour while the palette has a free one. Returns the keys whose colour
    changed (their displays are to be recoloured)."""
    new = {str(k): str(v) for k, v in dict(colors or {}).items() if v}
    keys = set(_PROJECT_COLORS) | set(new) | set(_COLOR_MAP)
    before = {k: _PROJECT_COLORS.get(k) or _COLOR_MAP.get(k) for k in keys}
    _PROJECT_COLORS.clear()
    _PROJECT_COLORS.update(new)
    taken = set(new.values())
    if any(c not in taken for c in CHANNEL_COLORS):
        for k in [k for k, c in _COLOR_MAP.items() if k not in new and c in taken]:
            del _COLOR_MAP[k]
            _COLOR_MAP[k] = _next_color()
    return [k for k in sorted(keys) if before[k] != (new.get(k) or _COLOR_MAP.get(k))]


def colors_to_fix(keys) -> dict:
    """The colour to fix in the project for each of ``keys`` it has no colour for
    (in this order): the one it shows, unless a project colour or an earlier key of
    ``keys`` uses it already; then a palette colour neither uses (``_next_color``),
    as long as there is one. Changes nothing: installing the result
    (``set_project_colors``) recolours the channels whose colour it changed."""
    out: dict[str, str] = {}
    for k in keys:
        if k in _PROJECT_COLORS or k in out:
            continue
        c = color_for(k)
        taken = set(_PROJECT_COLORS.values()) | set(out.values())
        if c in taken and any(x not in taken for x in CHANNEL_COLORS):
            c = _next_color(avoid=out.values())
        out[k] = c
    return out


def fmt(value, unit: str = "") -> str:
    if value is None:
        return "—"
    if isinstance(value, bool):                # bool is an int — handle first
        return "on" if value else "off"
    if not isinstance(value, (int, float)):    # ENUM strings, etc.
        s = str(value)
        return f"{s} {unit}".rstrip() if unit else s
    if value != value:                         # NaN
        return "—"
    a = abs(value)
    s = f"{value:.3e}" if (a != 0 and (a < 1e-3 or a >= 1e4)) else f"{value:.4g}"
    return f"{s} {unit}".rstrip()


_NAME_SEP = " · "                            # "Pressure CH1 · TPG 256A": channel · device


def fit_name(fm, text: str, width: int, tails=()) -> str:
    """`text` cut to `width` px so names that share a long start stay told apart:
    the device part (after " · ") is cut first; if even the channel part doesn't
    fit, its middle is cut, so its end (usually the channel number) stays. An end in
    ``tails`` (" (COM6)", Dashboard.label_tails: what tells two devices of one name
    apart) is never cut while there is room for anything beside it."""
    from qtpy.QtCore import Qt
    if fm.horizontalAdvance(text) <= width:
        return text
    tail = max((t for t in tails if t and text.endswith(t)), key=len, default="")
    if tail:
        room = width - fm.horizontalAdvance(tail)
        if room >= fm.horizontalAdvance("…"):
            return fit_name(fm, text.removesuffix(tail), room) + tail
    chan, sep, dev = text.partition(_NAME_SEP)
    if sep:
        room = width - fm.horizontalAdvance(chan + sep)
        if room >= fm.horizontalAdvance("…"):
            return chan + sep + fm.elidedText(dev, Qt.TextElideMode.ElideRight, room)
    return fm.elidedText(chan, Qt.TextElideMode.ElideMiddle, width)


def clear_layout(layout) -> None:
    while layout.count():
        item = layout.takeAt(0)
        w = item.widget()
        if w is not None:
            # hide() BEFORE the reparent: reparenting a still-visible widget to None
            # leaves it a visible-pending TOP-LEVEL until its deleteLater lands, and Qt
            # delivers that as a real native window — on Windows every torn-down card
            # flashed as a popup in the middle of the screen (one per card, every
            # ports_changed rebuild). Hidden first, the reparent is invisible.
            w.hide()
            w.setParent(None)
            w.deleteLater()


class LastingLine:
    """A line of the status bar that has to be read, and that other messages of the same
    moment replace (a hub's newer layout loading, the commit that the same action makes): it
    comes back when they are gone, until it was on for its time in all. ``due`` announces
    it; whoever does that shows it, alone or among others."""

    def __init__(self, bar) -> None:
        self._bar, self.text = bar, ""
        self._ms = 0                                # for how long it is still to be on,
        self._since: float | None = None            # and since when it is
        bar.messageChanged.connect(self._changed)

    def due(self, text: str, ms: int) -> None:
        self.text, self._ms, self._since = text, ms, None

    def over(self) -> None:
        """It was read, or is not true any more."""
        self._ms = 0

    def left(self) -> int:
        """For how many ms it is still due."""
        on = (time.monotonic() - self._since) * 1000 if self._since is not None else 0.0
        left = int(self._ms - on)
        return left if left >= 500 else 0           # (its own timeout ends it, about then)

    def _changed(self, shown: str) -> None:
        self._ms, self._since = self.left(), None
        if self._ms and self.text in shown:
            self._since = time.monotonic()
        elif self._ms and not self._bar.currentMessage():   # (another line may be back first)
            self._bar.showMessage(self.text, self._ms)


def your_name() -> str:
    """Who works on this PC, as Project ▸ Your name… has it: for the history, beside a value
    somebody else has changed as well, at the cursor in a shared document. "" when nobody has
    said so. (``collab/name`` is where an installation could have it before.)"""
    s = app_settings()
    return next(filter(None, (str(s.value(key, "", type=str) or "").strip()
                              for key in ("git/name", "collab/name"))), "")


def app_settings():
    """The app's persistent settings store (user scope, ``ferroDAC``/``ferroDAC``).

    Built in ``QSettings.defaultFormat()``, which is NativeFormat unless something
    changed it, so the app reads and writes the same store a
    ``QSettings("ferroDAC", "ferroDAC")`` opens (the registry on Windows, the plist
    on macOS, ``~/.config/ferroDAC/ferroDAC.conf`` on Linux). Unlike that
    constructor, it follows ``QSettings.setDefaultFormat``/``setPath``, which is how
    the test harness redirects every setting into a throwaway INI file. Every
    settings access goes through here."""
    from qtpy.QtCore import QSettings
    return QSettings(QSettings.defaultFormat(), QSettings.Scope.UserScope,
                     "ferroDAC", "ferroDAC")


def clock_text(t: float, ref: "float | None" = None) -> str:
    """A wall-clock stamp: the time of day when `t` is on `ref`'s day (default:
    today), day and month earlier in that year, the full date otherwise. Rounded
    to the second (a click mapped back through a view lands a few 100 µs off the
    time it means; truncation would show the second before)."""
    lt = time.localtime(round(t))
    now = time.localtime(time.time() if ref is None else ref)
    if lt[:3] == now[:3]:
        return time.strftime("%H:%M:%S", lt)
    if lt[0] == now[0]:
        return time.strftime("%d.%m. %H:%M:%S", lt)
    return time.strftime("%Y-%m-%d %H:%M:%S", lt)


# -- *Add recording at <time>…* (user request #17): one wording for every view --
def span_text(seconds: float) -> str:
    """A recording's length in words: '0.5 s', '42 s', '6 min 30 s', '2.5 h'."""
    if seconds < 9.95:
        return f"{seconds:.1f} s"
    whole = int(round(seconds))
    if whole < 60:
        return f"{whole} s"
    if whole < 3600:
        m, sec = divmod(whole, 60)
        return f"{m} min {sec} s" if sec else f"{m} min"
    return f"{seconds / 3600:.1f} h"


def _refusal_advice(reason: str) -> str:
    """What to do instead, for ``core.recording.past_span``'s ``reason``."""
    from ..core.recording import NOT_YET, TOO_CLOSE
    if reason == NOT_YET:
        return ("A recording added here covers time that has already passed.\n"
                "To record from now on, use ● Record.")
    if reason == TOO_CLOSE:
        return ("That moment is less than a second ago: pick an earlier moment,\n"
                "or use ● Record to record from now on.")
    return "There is no data from that time: pick a moment that has data."


def recording_refusal(t: float, reason: str) -> str:
    """Why no recording is made at ``t`` (``core.recording.past_span``'s reason),
    as one line for the status bar."""
    advice = _refusal_advice(reason).replace("\n", " ")
    return f"No recording added at {clock_text(t)} ({reason}). {advice}"


def recording_entry(t: float, visible, now: "float | None" = None) -> tuple:
    """``(text, enabled, tooltip)`` of the *Add recording at <time>…* entry a view's
    right-click menu shows for the moment ``t`` when the view shows ``visible``
    seconds of time (None: a view without a time axis, an event card): disabled,
    with the reason in brackets, where ``core.recording.past_span`` offers no
    recording (the moment is now or later, the last instant, or before any data);
    otherwise the tooltip names the length it offers."""
    from ..core.recording import past_span
    when = clock_text(t)
    t0, t1, why = past_span(t, visible, time.time() if now is None else now)
    if why:
        return f"Add recording at {when} ({why})", False, _refusal_advice(why)
    rule = ("a tenth of the visible time, never past now" if visible is not None
            else "never past now")
    return (f"Add recording at {when}…", True,
            f"A recording from this moment, {span_text(t1 - t0)} long ({rule}),\n"
            "kept and exported like one made with ● Record and ■ Stop.\n"
            "The dialog shows its start and end, and you can change them.")
