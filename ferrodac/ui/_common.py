"""Shared UI helpers (colours, formatting, the settings store) used across panels
and the shell."""

from __future__ import annotations

import time

from ..core.device import Status

CHANNEL_COLORS = [
    "#4fc3f7", "#ff8a65", "#81c784", "#ba68c8", "#ffd54f", "#e57373",
    "#64b5f6", "#a1887f", "#4db6ac", "#f06292",
]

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

# Stable colour per channel key so a card, a chart curve and an LCD all match.
_COLOR_MAP: dict[str, str] = {}


def color_for(key: str) -> str:
    if key not in _COLOR_MAP:
        _COLOR_MAP[key] = CHANNEL_COLORS[len(_COLOR_MAP) % len(CHANNEL_COLORS)]
    return _COLOR_MAP[key]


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
_RECORD_TIP = ("A recording can only cover time that has already passed.\n"
               "To record from now on, use ● Record.")


def recording_refusal(t: float, reason: str) -> str:
    """Why no recording is made at ``t`` (``core.recording.past_span``'s reason),
    as one sentence for the status bar."""
    return (f"No recording added at {clock_text(t)}: that moment is {reason}. "
            "A recording added afterwards covers time that has already passed; "
            "to record from now on, use ● Record.")


def recording_entry(t: float, visible, now: "float | None" = None) -> tuple:
    """``(text, enabled, tooltip)`` of the *Add recording at <time>…* entry a view's
    right-click menu shows for the moment ``t`` when the view shows ``visible``
    seconds of time: disabled, with the reason in its text, where
    ``core.recording.past_span`` offers no recording (the moment is now or later)."""
    from ..core.recording import PAST_SPAN_SHARE, past_span
    when = clock_text(t)
    _t0, _t1, why = past_span(t, visible, time.time() if now is None else now)
    if why:
        return f"Add recording at {when}: {why}", False, _RECORD_TIP
    share = f"{PAST_SPAN_SHARE:.0%}"
    return (f"Add recording at {when}…", True,
            f"A recording from this moment over {share} of the visible time (never "
            "past now),\nkept and exported like one made with ● Record and ■ Stop.\n"
            "The dialog shows its start and end, and you can change them.")
