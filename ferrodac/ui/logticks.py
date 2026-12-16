"""Which ticks a logarithmic value axis shows, and their labels (Qt-free).

pyqtgraph's log axis labels whole decades, plus the 1..9 multiples of a decade
when no coarser tick level fits. A view zoomed in between two of those multiples
(2.1e-7..2.9e-7 mbar) therefore shows no labelled tick at all, and a view a
little over a decade tall can print all its multiples over each other.
``log_ticks`` picks the ticks instead, so at least two labelled ticks stay in
view at every zoom level:

* three decades or more in view: decade labels only, every 1, 2, 5, 10 ...
  decades so they never crowd, with the 2..9 multiples as unlabelled minor ticks
  while a decade is tall enough for them (an axis tall enough to give 1-2-5
  labels three label heights, yet showing only two decade labels, labels as
  below instead);
* fewer: in each decade of the view (a view crossing a decade line has two) the
  finest of decades, the 1-2-5 multiples, the 1-2-4-6-8 multiples, all 1..9
  multiples, then mantissa steps of 0.5, 0.2, 0.1, 0.05 ... (linear steps inside
  a decade) whose labels keep a common gap. That gap is the widest that labels
  enough ticks for the axis (two on a short axis, up to six on a tall one), and
  never under 1.2 label heights while a wider gap shows two labels, so labels are
  about as dense on both sides of a decade line. A decade part taller than a
  label's share of the axis (and a third of it) left without a label gets the
  coarsest finer set that labels it. Finer steps are unlabelled minor ticks, no
  two closer than ``MINOR_GAP_PX``.

Tick values are log10 of the data: the coordinates a pyqtgraph log axis works in.
A level is ``(steps, values)``: the first level holds the labelled ticks and, per
tick, the mantissa step its decade is labelled in (1.0 for decades and whole
multiples, 0.5, 0.2, 0.1 ... finer), which ``log_tick_texts`` turns into enough
significant digits that neighbouring labels never read the same; further levels
are unlabelled minor ticks (``steps`` None). ``log_tick_texts`` writes decades
and whole multiples the way pyqtgraph's log axis does (``10⁻⁷``, ``2·10⁻⁷``,
plain decimals from 0.0001 to 9), and a set with finer labels the way a linear
axis would: ``2.35·10⁻⁷``, ``1.00·10⁻⁶``, and plain decimals from 0.0001 to 9999
(``0.95``, ``1.00``, ``1013.2``).
"""

from __future__ import annotations

import math
from bisect import bisect_left
from collections.abc import Callable, Iterator, Sequence
from typing import NamedTuple

#: Decades in view from which only decades are labelled (the wide-range look).
DECADE_RANGE = 3.0
#: Least distance between two decade labels on that look, in tick-text heights.
DECADE_GAP_TEXTS = 3.0
#: Least distance between two labels under three decades, in tick-text heights.
LABEL_GAP_TEXTS = 1.2
#: Axis length per wanted label under three decades, and the most wanted.
PX_PER_LABEL = 100.0
MAX_WANTED = 6
#: Least mean distance between the 2..9 minor ticks of a decade (log paper), px.
LOG_PAPER_GAP_PX = 3.0
#: Least distance between two finer minor ticks (and their grid lines), px.
MINOR_GAP_PX = 6.0
#: Label sets whose ticks sit closer than this are not considered at all, px.
FLOOR_GAP_PX = 1.0
#: The finest mantissa step tried (beyond double precision of any real view).
FINEST_STEP = 1e-12
#: More ticks than this in one level are never generated (a crowded level).
MAX_LEVEL_TICKS = 4000
#: Decades in view up to which a view too short for its decade labels still
#: tries the finer label sets (beyond it: decades, whatever shows).
FINE_MAX_RANGE = 10.0

_SUPERSCRIPT = str.maketrans("0123456789-", "⁰¹²³⁴⁵⁶⁷⁸⁹⁻")

Steps = tuple[float, ...]
Level = tuple[Steps | None, list[float]]
#: ``fits(values, steps)``: whether the labels of that set fit the axis's width.
Fits = Callable[[list[float], Steps], bool]


class _View(NamedTuple):
    """The view an axis shows: log10 ``lo``..``hi`` along ``length_px`` px."""
    lo: float
    hi: float
    length_px: float
    text_px: float                                 # a tick label's height
    px: float                                      # px per decade
    edge: float                                    # a label nearer an end is clipped
    tol: float                                     # two ticks this close are one
    wanted: int                                    # labels the axis wants

    def shown(self, values: Sequence[float]) -> list[float]:
        return [v for v in values if self.lo + self.edge <= v <= self.hi - self.edge]


def log_ticks(lo: float, hi: float, length_px: float, text_px: float,
              fits: Fits | None = None) -> list[Level]:
    """The tick levels of a log axis showing log10 values ``lo``..``hi`` along
    ``length_px`` px, its tick text ``text_px`` tall (see the module doc). ``fits``
    tells whether a label set fits an axis of fixed width; a finer set that does
    not is never chosen over a coarser one that does."""
    if not (math.isfinite(lo) and math.isfinite(hi) and length_px > 0):
        return []
    lo, hi = min(lo, hi), max(lo, hi)
    span = hi - lo
    if span <= 0:
        return []
    px = length_px / span
    text_px = max(1.0, float(text_px))
    view = _View(
        lo, hi, length_px, text_px, px,
        edge=(0.5 * text_px + 1.0) / px,           # half a label, centred on its tick
        # beyond double precision: a few ulps of the values, or a tiny share of the view
        tol=max(span * 1e-7, 4e-16 * max(1.0, abs(lo), abs(hi))),
        wanted=min(MAX_WANTED, max(2, int(length_px // PX_PER_LABEL))))

    levels = None
    if span >= DECADE_RANGE:
        levels = _decade_levels(view)
        if levels is None and span > FINE_MAX_RANGE:     # an axis far too short
            levels = _decade_levels(view, force=True)
        # a tall axis showing only two decade labels labels finer, if 1-2-5 has room
        if levels is not None and span <= FINE_MAX_RANGE and \
                len(view.shown(levels[0][1])) < min(view.wanted, 3) and \
                math.log10(2.0) * px >= DECADE_GAP_TEXTS * text_px:
            levels = _fine_levels(view, fits) or levels
    if not levels:
        levels = _fine_levels(view, fits)
    if not levels:
        return []
    # A tick too near an end keeps its tick and grid line but no label: the
    # label would be clipped, or overlap the plot beside the axis.
    steps, ticks = levels[0]
    steps = steps or (1.0,) * len(ticks)
    inside = [lo + view.edge <= v <= hi - view.edge for v in ticks]
    if not all(inside):
        edges = [v for v, ok in zip(ticks, inside, strict=True) if not ok]
        minor = sorted(edges + levels[1][1]) if len(levels) > 1 else edges
        levels = [(tuple(s for s, ok in zip(steps, inside, strict=True) if ok),
                   [v for v, ok in zip(ticks, inside, strict=True) if ok]),
                  (None, minor)]
    return levels


def log_tick_texts(values: Sequence[float], steps: Sequence[float],
                   shift: float = 0.0) -> list[str]:
    """The labels of ticks at ``values`` (log10 of the value; ``shift`` added, an
    SI prefix's scale), each labelled in its decade's mantissa ``step`` (see the
    module doc). Works in log10 so a view panned past 1e308 still labels."""
    if abs(shift - round(shift)) < 1e-9:
        shift = float(round(shift))
    fine = any(s < 1.0 for s in steps)
    parsed = [_parse(v + shift, s) for v, s in zip(values, steps, strict=True)]
    exps = [p[1] for p in parsed if p is not None]
    fine_plain = fine and all(-4 <= e <= 3 for e in exps)
    out = []
    for p in parsed:
        if p is None:
            out.append("")
            continue
        mant, exp, digits = p
        if fine_plain if fine else -4 <= exp <= 0:   # 0.002, 0.95, 1.00, 1013.2
            out.append(f"{mant * 10.0 ** exp:.{max(0, digits - 1 - exp)}f}")
            continue
        power = "10" + str(exp).translate(_SUPERSCRIPT)
        if digits == 1 and mant == 1.0:
            out.append(power)                      # a decade: 10⁻⁷
        else:
            out.append(f"{mant:.{digits - 1}f}·{power}")
    return out


def _parse(log_value: float, step: float) -> tuple[float, int, int] | None:
    """(mantissa rounded to its digits, exponent, significant digits)."""
    if not math.isfinite(log_value):
        return None
    digits = _digits(step)
    exp = math.floor(log_value)
    mant = round(10.0 ** (log_value - exp), digits - 1)
    if mant >= 10.0:                               # 9.99… rounds up to the next decade
        mant, exp = 1.0, exp + 1
    return mant, exp, digits


def _digits(step: float) -> int:
    """Significant digits that tell labels ``step`` apart in mantissa."""
    if not (math.isfinite(step) and step > 0) or step >= 1.0:
        return 1
    return 1 + max(0, -math.floor(math.log10(step) + 1e-9))


# -- three decades or more: decades ------------------------------------------------

def _decade_levels(view: _View, force: bool = False) -> list[Level] | None:
    """Decade labels every 1, 2, 5, 10 ... decades (the least that keeps them
    ``DECADE_GAP_TEXTS`` apart, finer while fewer than two would show), or None
    when even every decade shows fewer than two (``force``: the uncrowded step's,
    then)."""
    lo, hi, px = view.lo, view.hi, view.px
    steps = [1]
    while steps[-1] * px < DECADE_GAP_TEXTS * view.text_px and steps[-1] < hi - lo:
        steps.append(_next_nice(steps[-1]))
    widest = steps[-1]
    while len(steps) > 1 and len(view.shown(_decades(lo, hi, steps[-1]))) < 2:
        steps.pop()                                # too sparse: back to a finer step
    step = steps[-1]
    labels = _decades(lo, hi, step)
    if len(view.shown(labels)) < 2:
        if not force:
            return None
        step = widest
        labels = _decades(lo, hi, step)
    dropped = _overlapping(labels, view)           # (an axis far too short)
    labels = _without(labels, dropped, view.tol)
    levels: list[Level] = [((1.0,) * len(labels), labels)]
    if step > 1:
        minor = _decades(lo, hi, 1) if px >= LOG_PAPER_GAP_PX else []
    elif px / 9.0 >= LOG_PAPER_GAP_PX:
        minor = _subs(lo, hi, _ONE_TO_NINE.subs)
    else:
        minor = dropped
    minor = _without(minor, labels, view.tol)
    if minor:
        levels.append((None, minor))
    return levels


def _next_nice(step: int) -> int:
    """The next of 1, 2, 5, 10, 20, 50, 100 ... after ``step``."""
    mag = 10 ** (len(str(step)) - 1)
    lead = step // mag
    return 2 * mag if lead == 1 else 5 * mag if lead == 2 else 10 * mag


def _decades(lo: float, hi: float, step: int) -> list[float]:
    first = math.ceil(lo / step - 1e-9)
    last = math.floor(hi / step + 1e-9)
    if last - first + 1 > MAX_LEVEL_TICKS:
        return []
    return [float(n * step) for n in range(first, last + 1)]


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


# -- under three decades: per decade, multiples and mantissa steps -----------------

class _Tier(NamedTuple):
    """One label set inside a decade: the whole multiples ``subs`` (its ``step``
    1.0), or every multiple of a mantissa ``step`` (``subs`` empty)."""
    step: float
    subs: tuple[float, ...] = ()


_DECADES = _Tier(1.0, (1.0,))
_ONE_TWO_FIVE = _Tier(1.0, (1.0, 2.0, 5.0))
_EVENS = _Tier(1.0, (1.0, 2.0, 4.0, 6.0, 8.0))
_ONE_TO_NINE = _Tier(1.0, (1.0, 2.0, 3.0, 4.0, 5.0, 6.0, 7.0, 8.0, 9.0))
_LOG_PAPER = (_DECADES, _ONE_TWO_FIVE, _EVENS)    # 2..9 minor ticks under these


def _tiers() -> Iterator[_Tier]:
    """Ever finer label sets: decades, 1-2-5, 1-2-4-6-8, 1..9, then mantissa steps
    0.5, 0.2, 0.1, 0.05 ... down to ``FINEST_STEP``."""
    yield _DECADES
    yield _ONE_TWO_FIVE
    yield _EVENS
    yield _ONE_TO_NINE
    j = 1
    while 10.0 ** -j >= FINEST_STEP:
        for lead in (5.0, 2.0, 1.0):
            yield _Tier(lead * 10.0 ** -j)
        j += 1


class _Part(NamedTuple):
    """The part of the view inside decade ``k``: log10 ``lo``..``hi``, mantissas
    ``a``..``b`` (1 ≤ a < b ≤ 10)."""
    k: int
    lo: float
    hi: float
    a: float
    b: float
    tol: float


def _parts(view: _View) -> list[_Part]:
    out = []
    for k in range(math.floor(view.lo), math.floor(view.hi) + 1):
        plo, phi = max(view.lo, float(k)), min(view.hi, float(k + 1))
        if phi - plo > view.tol:
            out.append(_Part(k, plo, phi, 10.0 ** (plo - k), 10.0 ** (phi - k), view.tol))
    return out


def _tier_gap(tier: _Tier, part: _Part) -> float:
    """The least distance (decades) between two neighbouring ticks of ``tier``
    within ``part``: the pair at its top, where linear steps crowd in log."""
    if tier.subs:
        marks = [part.k + math.log10(m) for m in (*tier.subs, 10.0)]
        gaps = [w - u for u, w in zip(marks, marks[1:], strict=False)
                if u < part.hi - part.tol and w > part.lo + part.tol]
        return min(gaps) if gaps else 1.0
    s = tier.step
    n = max(math.ceil(1.0 / s - 1e-9), math.ceil(part.b / s - 1e-9) - 1)
    return math.log10((n + 1) / n)


def _part_values(tier: _Tier, part: _Part) -> list[float] | None:
    """log10 of ``tier``'s ticks within ``part`` (never its top decade line, the
    next part's); None when there would be more than ``MAX_LEVEL_TICKS``."""
    lo, hi = part.lo - part.tol, part.hi + part.tol
    if tier.subs:
        vals = (part.k + math.log10(s) for s in tier.subs)
        return [v for v in vals if lo <= v <= hi]
    s = tier.step
    n0 = math.ceil(part.a / s - 1e-9)
    n1 = math.floor(part.b / s + 1e-9)
    if n1 - n0 + 1 > MAX_LEVEL_TICKS:
        return None
    out = []
    for n in range(n0, n1 + 1):
        m = n * s
        if m >= 10.0 - 0.5 * s:                    # 10·10^k: the next decade's 1
            break
        v = part.k + math.log10(m)
        if lo <= v <= hi:
            out.append(v)
    return out


class _Table(NamedTuple):
    """A part, and its label sets coarse to fine with their least gaps (px)."""
    part: _Part
    tiers: list[_Tier]
    gaps: list[float]                              # non-increasing


def _table(part: _Part, px: float) -> _Table:
    tiers: list[_Tier] = []
    gaps: list[float] = []
    for tier in _tiers():
        gap = min(_tier_gap(tier, part) * px, gaps[-1] if gaps else math.inf)
        if gap < FLOOR_GAP_PX and tiers:
            break
        tiers.append(tier)
        gaps.append(gap)
    return _Table(part, tiers, gaps)


def _pick(table: _Table, gap: float) -> int:
    """Index of the finest of ``table``'s sets whose labels sit ``gap`` apart."""
    i = 0
    while i + 1 < len(table.gaps) and table.gaps[i + 1] >= gap:
        i += 1
    return i


class _Choice(NamedTuple):
    values: list[float]
    steps: Steps
    picks: list[int]                               # per part: its set's index


def _fine_levels(view: _View, fits: Fits | None) -> list[Level]:
    """Per decade part, the finest label set whose labels keep a common gap: the
    widest gap that labels the wanted number of ticks, never under
    ``LABEL_GAP_TEXTS`` (narrower only while no wider one shows two labels).
    Then a tall part left without a label gets the coarsest finer set that
    labels it (see the module doc)."""
    min_gap = LABEL_GAP_TEXTS * view.text_px
    tables = [_table(p, view.px) for p in _parts(view)]
    if not tables:
        return []

    def choose(picks: list[int]) -> _Choice | None:
        values: list[float] = []
        steps: list[float] = []
        for t, i in zip(tables, picks, strict=True):
            vals = _part_values(t.tiers[i], t.part)
            if vals is None:
                return None
            values += vals
            steps += [t.tiers[i].step] * len(vals)
        return _Choice(values, tuple(steps), picks)

    def fitting(choice: _Choice) -> bool:
        labels = view.shown(choice.values)
        return fits is None or fits(labels, _steps_of(choice, labels))

    # the gaps at which some part changes its set, widest first (two labels at
    # least that far apart fit the axis only up to its length)
    gaps = sorted({g for t in tables for g in t.gaps if g <= view.length_px},
                  reverse=True)
    best: _Choice | None = None
    best_n = 0
    fallback: _Choice | None = None
    for gap in gaps:
        crowded = gap < min_gap
        if crowded and best is not None:
            break                                  # finer would crowd the labels
        choice = choose([_pick(t, gap) for t in tables])
        if choice is None:
            break
        n = len(view.shown(choice.values))
        if n < 2:
            continue
        if not fitting(choice):
            if best is None:
                fallback = choice                  # nothing fits: the fewest digits
            break                                  # finer labels are only wider
        if crowded:
            fallback = choice                      # the first set showing two
            break
        if n > best_n:
            best, best_n = choice, n
        if n >= view.wanted:
            break
    if best is not None:
        best = _covered(best, tables, view, min_gap, choose, fitting)
    chosen = best or fallback
    if chosen is None:
        return []
    values, steps = chosen.values, chosen.steps
    dropped: list[float] = []
    if chosen is not best:                         # crowded: drop labels that overlap
        dropped = _overlapping(values, view)
        values = _without(values, dropped, view.tol)
        steps = _steps_of(chosen, values)
    levels: list[Level] = [(steps, values)]
    tiers = [t.tiers[i] for t, i in zip(tables, chosen.picks, strict=True)]
    minor = _unique(sorted(_minor_values(tables, tiers, view.px) + dropped), view.tol)
    minor = _without(minor, values, view.tol)
    if minor:
        levels.append((None, minor))
    return levels


def _covered(best: _Choice, tables: list[_Table], view: _View, min_gap: float,
             choose: Callable[[list[int]], _Choice | None],
             fitting: Callable[[_Choice], bool]) -> _Choice:
    """``best``, with each part taller than a label's share of the axis (and a
    third of it) that shows no label above its foot (a decade line at its foot
    labels the line, not the part) given the coarsest finer set that does, while
    its labels keep ``min_gap`` and fit."""
    tall = min(view.length_px / view.wanted, view.length_px / 3.0)
    picks = list(best.picks)

    def bare(t: _Table, i: int) -> bool:
        vals = view.shown(_part_values(t.tiers[i], t.part) or [])
        return not any(v > t.part.lo + view.tol for v in vals)

    for j, t in enumerate(tables):
        if (t.part.hi - t.part.lo) * view.px < tall:
            continue
        while bare(t, picks[j]) and picks[j] + 1 < len(t.tiers) and \
                t.gaps[picks[j] + 1] >= min_gap:
            picks[j] += 1
    if picks == best.picks:
        return best
    covered = choose(picks)
    return covered if covered is not None and fitting(covered) else best


def _steps_of(choice: _Choice, values: list[float]) -> Steps:
    index = {v: i for i, v in enumerate(choice.values)}
    return tuple(choice.steps[index[v]] for v in values)


def _minor_values(tables: list[_Table], tiers: list[_Tier], px: float) -> list[float]:
    """Unlabelled ticks per part: the 2..9 multiples under decades, 1-2-5 and
    1-2-4-6-8 labels (log paper, while a decade is tall enough); a fifth, else a
    half (a quarter, else a half under a 2-step) of finer labels' step, while no
    two of them sit closer than ``MINOR_GAP_PX``."""
    out: list[float] = []
    for table, tier in zip(tables, tiers, strict=True):
        part = table.part
        if tier in _LOG_PAPER:
            if px / 9.0 >= LOG_PAPER_GAP_PX:
                out += _part_values(_ONE_TO_NINE, part) or []
            continue
        for minor in _minor_tiers(tier):
            if _tier_gap(minor, part) * px >= MINOR_GAP_PX:
                out += _part_values(minor, part) or []
                break
    return sorted(out)


def _minor_tiers(tier: _Tier) -> list[_Tier]:
    """Finer steps holding every tick of ``tier`` (1..9 is the step 1.0), the finer
    preferred: a fifth, else a half (a quarter, else a half under a 2-step)."""
    lead = round(tier.step / 10.0 ** math.floor(math.log10(tier.step) + 1e-9))
    divisors = (5.0,) if lead == 5 else (4.0, 2.0) if lead == 2 else (5.0, 2.0)
    return [_Tier(tier.step / d) for d in divisors if tier.step / d >= FINEST_STEP]


# -- geometry ---------------------------------------------------------------------

def _overlapping(values: list[float], view: _View) -> list[float]:
    """The shown labels of ``values`` that would sit too near a rounder one
    (decades first, then 2 and 5 multiples, then the fewest digits), so none of
    the rest sits closer than ``LABEL_GAP_TEXTS``, else one text height; two stay
    while two show (the farthest apart, when no two are a text height apart)."""
    pool = view.shown(values)
    if len(pool) < 2:
        return []
    order = sorted(pool, key=_roundness)
    kept = [pool[0], pool[-1]]
    for gap_texts in (LABEL_GAP_TEXTS, 1.0):
        gap = gap_texts * view.text_px / view.px
        near: list[float] = []
        for v in order:
            if all(abs(v - w) >= gap - view.tol for w in near):
                near.append(v)
        if len(near) >= 2:
            kept = near
            break
    return [v for v in pool if v not in kept]


def _roundness(v: float) -> tuple[int, int]:
    """Sort key: rounder labels first (a decade, a 2 or 5 multiple, fewer digits)."""
    exp = math.floor(v + 1e-12)
    mant = 10.0 ** (v - exp)
    for rank, sub in ((0, 1.0), (0, 10.0), (1, 2.0), (2, 5.0)):
        if abs(mant - sub) < 1e-11 * sub:
            return (rank, 0)
    digits = 1
    while digits < 15 and abs(mant - round(mant, digits - 1)) > 1e-11 * mant:
        digits += 1
    return (3, digits)


def _unique(values: list[float], tol: float) -> list[float]:
    """Sorted ``values`` without repeats (within ``tol``)."""
    out: list[float] = []
    for v in values:
        if not out or v - out[-1] > tol:
            out.append(v)
    return out


def _without(values: list[float], taken: list[float], tol: float) -> list[float]:
    """``values`` minus any within ``tol`` of one in sorted ``taken``."""
    out = []
    for v in values:
        i = bisect_left(taken, v)
        near = (i < len(taken) and taken[i] - v <= tol) or \
               (i > 0 and v - taken[i - 1] <= tol)
        if not near:
            out.append(v)
    return out
