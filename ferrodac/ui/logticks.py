"""Which ticks a logarithmic value axis shows, and their labels (Qt-free).

pyqtgraph's log axis labels whole decades, plus the 1..9 multiples of a decade
when no coarser tick level fits. A view zoomed in between two of those multiples
(2.1e-7..2.9e-7 mbar) therefore shows no labelled tick at all, and a view a
little over a decade tall can print all its multiples over each other.
``log_ticks`` picks the ticks instead, so at least two labelled ticks stay in
view at every zoom level:

* two decades or more in view: decade labels only, every 1, 2, 5, 10 ... decades
  so they never crowd, with the 2..9 multiples as unlabelled minor ticks while a
  decade is tall enough for them;
* fewer: the coarsest of the 1-2-5 multiples, all 1..9 multiples, then mantissa
  steps of 0.5, 0.2, 0.1, 0.05 ... (linear steps inside a decade) that labels
  enough ticks for the axis (two on a short axis, up to six on a tall one)
  without crowding them, with a finer step as unlabelled minor ticks.

Tick values are log10 of the data: the coordinates a pyqtgraph log axis works in.
A level is ``(step, values)``: the first level holds the labelled ticks, its
``step`` the mantissa step between them (1.0 for decades and whole multiples),
which ``log_tick_text`` turns into enough significant digits that neighbouring
labels never read the same; further levels are unlabelled minor ticks (``step``
None). ``log_tick_text`` writes labels the way pyqtgraph's log axis does today
(``10⁻⁷``, ``2·10⁻⁷``, plain decimals from 0.0001 to 9.x), finer ones with the
digits their step needs (``2.35·10⁻⁷``).
"""

from __future__ import annotations

import math
from bisect import bisect_left
from collections.abc import Callable, Iterator
from typing import NamedTuple

#: Decades in view from which only decades are labelled (the wide-range look).
DECADE_RANGE = 2.0
#: Least distance between two decade labels, in tick-text heights.
DECADE_GAP_TEXTS = 3.0
#: Least distance between two labels finer than decades, in tick-text heights.
LABEL_GAP_TEXTS = 1.2
#: Axis length per wanted label on a sub-two-decade view, and the most wanted.
PX_PER_LABEL = 100.0
MAX_WANTED = 6
#: Least mean distance between minor ticks (and their grid lines), px.
MINOR_GAP_PX = 3.0
#: The finest mantissa step tried (beyond double precision of any real view).
FINEST_STEP = 1e-12
#: More ticks than this in one level are never generated (a crowded level).
MAX_LEVEL_TICKS = 4000
#: Two log values closer than this are the same tick.
SAME_TICK = 1e-9

_SUBS_125 = (1.0, 2.0, 5.0)
_SUBS_ALL = (1.0, 2.0, 3.0, 4.0, 5.0, 6.0, 7.0, 8.0, 9.0)
_SUPERSCRIPT = str.maketrans("0123456789-", "⁰¹²³⁴⁵⁶⁷⁸⁹⁻")

Level = tuple[float | None, list[float]]


def log_ticks(lo: float, hi: float, length_px: float, text_px: float) -> list[Level]:
    """The tick levels of a log axis showing log10 values ``lo``..``hi`` along
    ``length_px`` px, its tick text ``text_px`` tall (see the module doc)."""
    if not (math.isfinite(lo) and math.isfinite(hi) and length_px > 0):
        return []
    lo, hi = min(lo, hi), max(lo, hi)
    span = hi - lo
    if span <= 0:
        return []
    px = length_px / span                          # px per decade
    text_px = max(1.0, float(text_px))
    # a label centred on a tick within half a text height of an end is clipped
    edge = (0.5 * text_px + 1.0) / px

    def shown(values: list[float]) -> list[float]:
        return [v for v in values if lo + edge <= v <= hi - edge]

    levels = None
    if span >= DECADE_RANGE:
        levels = _decade_levels(lo, hi, px, text_px, shown)
    if not levels:
        levels = _fine_levels(lo, hi, px, length_px, text_px, shown)
    if not levels:
        return []
    # A tick too near an end keeps its tick and grid line but no label: the
    # label would be clipped, or overlap the plot beside the axis.
    step, ticks = levels[0]
    labels = shown(ticks)
    if len(labels) < len(ticks):
        edges = [v for v in ticks if not lo + edge <= v <= hi - edge]
        minor = sorted(edges + levels[1][1]) if len(levels) > 1 else edges
        levels = [(step, labels), (None, minor)]
    return levels


def log_tick_text(log_value: float, step: float = 1.0) -> str:
    """The label of the tick at ``log_value`` (log10 of the value) whose neighbours
    lie ``step`` apart in mantissa (1.0 for decades and whole multiples, 0.5, 0.2,
    0.1 ... finer): ``10⁻⁷``, ``2·10⁻⁷``, ``2.35·10⁻⁷``, or a plain decimal from
    0.0001 to 9.x. Works in log10 so a view panned past 1e308 still labels."""
    if not math.isfinite(log_value):
        return ""
    digits = _digits(step)
    exp = math.floor(log_value)
    mant = round(10.0 ** (log_value - exp), digits - 1)
    if mant >= 10.0:                               # 9.99… rounds up to the next decade
        mant, exp = 1.0, exp + 1
    if mant == 1.0:
        digits = 1                                 # a decade reads as one: 10⁻⁷, 0.001
    if -4 <= exp <= 0:                             # plain decimal, as pyqtgraph writes it
        return f"{mant * 10.0 ** exp:.{max(0, digits - 1 - exp)}f}"
    power = "10" + str(exp).translate(_SUPERSCRIPT)
    if digits == 1 and mant == 1.0:
        return power
    return f"{mant:.{digits - 1}f}·{power}"


def _digits(step: float) -> int:
    """Significant digits that tell labels ``step`` apart in mantissa."""
    if not (math.isfinite(step) and step > 0) or step >= 1.0:
        return 1
    return 1 + max(0, -math.floor(math.log10(step) + 1e-9))


# -- the wide range: decades -------------------------------------------------------

def _decade_levels(lo: float, hi: float, px: float, text_px: float,
                   shown: Callable[[list[float]], list[float]]) -> list[Level] | None:
    """Decade labels every 1, 2, 5, 10 ... decades (the least that keeps them
    ``DECADE_GAP_TEXTS`` apart, finer while fewer than two would show), or None
    when even every decade shows fewer than two."""
    span = hi - lo
    steps = [1]
    while steps[-1] * px < DECADE_GAP_TEXTS * text_px and steps[-1] < span:
        steps.append(_next_nice(steps[-1]))
    while len(steps) > 1 and len(shown(_decades(lo, hi, steps[-1]))) < 2:
        steps.pop()                                # too sparse: back to a finer step
    step = steps[-1]
    labels = _decades(lo, hi, step)
    if len(shown(labels)) < 2:
        return None
    levels: list[Level] = [(1.0, labels)]
    if step > 1:
        minor = _decades(lo, hi, 1)
    else:
        minor = _subs(lo, hi, _SUBS_ALL)
    minor = _without(minor, labels)
    if minor and _mean_gap_px(minor, lo, hi, px) >= MINOR_GAP_PX:
        levels.append((None, minor))
    return levels


def _next_nice(step: int) -> int:
    """The next of 1, 2, 5, 10, 20, 50, 100 ... after ``step``."""
    mag = 10 ** (len(str(step)) - 1)
    lead = step // mag
    return 2 * mag if lead == 1 else 5 * mag if lead == 2 else 10 * mag


def _decades(lo: float, hi: float, step: int) -> list[float]:
    first = math.ceil(lo / step - SAME_TICK)
    last = math.floor(hi / step + SAME_TICK)
    if last - first + 1 > MAX_LEVEL_TICKS:
        return []
    return [float(n * step) for n in range(first, last + 1)]


# -- under two decades: multiples and mantissa steps -------------------------------

class _Tier(NamedTuple):
    """One label set: whole decades, the ``subs`` multiples of each decade, or every
    multiple of a mantissa ``step`` inside each decade."""
    kind: str                                      # "decades" | "subs" | "step"
    step: float = 1.0                              # mantissa step between labels
    subs: tuple[float, ...] = ()


_DECADES = _Tier("decades")
_ONE_TWO_FIVE = _Tier("subs", subs=_SUBS_125)
_ONE_TO_NINE = _Tier("subs", subs=_SUBS_ALL)


def _tiers() -> Iterator[_Tier]:
    """Ever finer label sets: decades, 1-2-5, 1..9, then mantissa steps 0.5, 0.2,
    0.1, 0.05 ... down to ``FINEST_STEP``."""
    yield _DECADES
    yield _ONE_TWO_FIVE
    yield _ONE_TO_NINE
    j = 1
    while 10.0 ** -j >= FINEST_STEP:
        for lead in (5.0, 2.0, 1.0):
            yield _Tier("step", lead * 10.0 ** -j)
        j += 1


def _tier_values(tier: _Tier, lo: float, hi: float) -> list[float] | None:
    if tier.kind == "decades":
        return _decades(lo, hi, 1)
    if tier.kind == "subs":
        return _subs(lo, hi, tier.subs)
    return _steps(lo, hi, tier.step)


def _fine_levels(lo: float, hi: float, px: float, length_px: float, text_px: float,
                 shown: Callable[[list[float]], list[float]]) -> list[Level]:
    """The coarsest tier that labels the wanted number of ticks, unless a finer one
    would crowd its labels (then the last that does not), and never one showing
    fewer than two labels while a finer one shows two."""
    wanted = min(MAX_WANTED, max(2, int(length_px // PX_PER_LABEL)))
    min_gap = LABEL_GAP_TEXTS * text_px
    chosen: tuple[_Tier, list[float]] | None = None
    chosen_n = 0
    last: tuple[_Tier, list[float]] | None = None
    for tier in _tiers():
        values = _tier_values(tier, lo, hi)
        if values is None:                         # too many to generate: crowded
            break
        if chosen is not None and _min_gap_px(shown(values), px) < min_gap:
            break                                  # finer would crowd the labels
        last = (tier, values)
        n = len(shown(values))
        if n >= 2 and n > chosen_n:
            chosen, chosen_n = (tier, values), n
        if n >= wanted:
            break
    if chosen is None:
        if last is None:
            return []
        chosen = last                              # a view finer than any tier
    tier, labels = chosen
    levels: list[Level] = [(tier.step, labels)]
    for minor_tier in _minor_tiers(tier):
        minor = _tier_values(minor_tier, lo, hi)
        if not minor:
            continue
        minor = _without(minor, labels)
        if minor and _mean_gap_px(minor, lo, hi, px) >= MINOR_GAP_PX:
            levels.append((None, minor))
            break
    return levels


def _minor_tiers(tier: _Tier) -> list[_Tier]:
    """Finer tiers holding every tick of ``tier``, preferred first, for its minor
    ticks: the 1..9 multiples under decades and 1-2-5; a fifth, else a half (a
    quarter under a 2-step) of a mantissa step."""
    if tier in (_DECADES, _ONE_TWO_FIVE):
        return [_ONE_TO_NINE]
    lead = round(tier.step / 10.0 ** math.floor(math.log10(tier.step) + 1e-9))
    divisors = (5.0,) if lead == 5 else (4.0, 2.0) if lead == 2 else (5.0, 2.0)
    return [_Tier("step", tier.step / d) for d in divisors
            if tier.step / d >= FINEST_STEP]


def _subs(lo: float, hi: float, subs: tuple[float, ...]) -> list[float]:
    """log10 of ``sub``·10^k for each sub and decade k, within lo..hi."""
    first, last = math.floor(lo), math.floor(hi)
    if (last - first + 1) * len(subs) > MAX_LEVEL_TICKS:
        return []
    out = []
    for k in range(first, last + 1):
        for s in subs:
            v = k + math.log10(s)
            if lo <= v <= hi:
                out.append(v)
    return out


def _steps(lo: float, hi: float, step: float) -> list[float] | None:
    """log10 of every multiple of ``step``·10^k in decade k (its mantissa 1 ≤ m <
    10), within lo..hi; None when there would be more than ``MAX_LEVEL_TICKS``."""
    first, last = math.floor(lo), math.floor(hi)
    bounds = []
    total = 0
    for k in range(first, last + 1):
        m_lo = max(1.0, 10.0 ** (lo - k))
        m_hi = min(10.0, 10.0 ** (hi - k))
        n0 = math.ceil(m_lo / step - SAME_TICK)
        n1 = math.floor(m_hi / step + SAME_TICK)
        total += max(0, n1 - n0 + 1)
        if total > MAX_LEVEL_TICKS:
            return None
        bounds.append((k, n0, n1))
    out = []
    for k, n0, n1 in bounds:
        for n in range(n0, n1 + 1):
            m = n * step
            if m >= 10.0 - 0.5 * step:             # 10·10^k: the next decade's 1
                break
            v = k + math.log10(m)
            if lo - SAME_TICK <= v <= hi + SAME_TICK:
                out.append(v)
    return out


# -- geometry ---------------------------------------------------------------------

def _without(values: list[float], taken: list[float]) -> list[float]:
    """``values`` minus any within ``SAME_TICK`` of one in sorted ``taken``."""
    out = []
    for v in values:
        i = bisect_left(taken, v)
        near = (i < len(taken) and taken[i] - v < SAME_TICK) or \
               (i > 0 and v - taken[i - 1] < SAME_TICK)
        if not near:
            out.append(v)
    return out


def _min_gap_px(values: list[float], px: float) -> float:
    if len(values) < 2:
        return math.inf
    return min(b - a for a, b in zip(values, values[1:], strict=False)) * px


def _mean_gap_px(values: list[float], lo: float, hi: float, px: float) -> float:
    return (hi - lo) * px / max(1, len(values))
