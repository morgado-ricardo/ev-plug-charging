"""The window machine: which occurrence of the charging window we are in,
and what its result is.

An occurrence is identified by the instant it opened. Everything that is
"once per night" -- the result, a person's override, each notification --
lives on the occurrence and is reset only when a NEW occurrence opens. A
restart, a flicker, a stale reading or a late poll cannot reset it, because
none of them can change which occurrence `now` falls in.

Zero Home Assistant imports.
"""
from __future__ import annotations

from dataclasses import replace
from datetime import datetime, time, timedelta
from typing import Optional

from .models import Result, WindowState

_DAY = timedelta(days=1)


def duration(start: time, end: time) -> timedelta:
    """Window length; start == end means a 24 h window."""
    s = timedelta(hours=start.hour, minutes=start.minute, seconds=start.second)
    e = timedelta(hours=end.hour, minutes=end.minute, seconds=end.second)
    d = (e - s) % _DAY
    return d or _DAY


def _at(day, t: time, tz) -> datetime:
    return datetime.combine(day, t, tzinfo=tz)


def _nearest(now: datetime, t: time) -> datetime:
    """The instant with clock time `t` closest to `now` (yesterday, today
    or tomorrow)."""
    candidates = [_at(now.date() + timedelta(days=k), t, now.tzinfo) for k in (-1, 0, 1)]
    return min(candidates, key=lambda c: abs(c - now))


def locate(
    now: datetime,
    start: time,
    end: time,
    open_edge: bool = False,
    close_edge: bool = False,
) -> tuple[datetime, bool]:
    """(open time of the occurrence `now` belongs to -- or the last one, when
    outside -- , whether `now` is inside it).

    The open/close callbacks are authoritative: HA can fire them a few
    hundred milliseconds either side of the exact instant, and on that tick
    the window IS open (or closed), whatever arithmetic on `now` says.
    """
    length = duration(start, end)
    if open_edge:
        return _nearest(now, start), True
    if close_edge:
        return _nearest(now, end) - length, False
    open_at = _at(now.date(), start, now.tzinfo)
    if open_at > now:
        open_at -= _DAY
    return open_at, now < open_at + length


def occurrence_id(open_at: Optional[datetime]) -> Optional[str]:
    """The date the occurrence opened on; what notification answers carry."""
    return open_at.date().isoformat() if open_at else None


def advance(
    ws: WindowState, open_at: datetime, in_window: bool, energy_kwh: float
) -> tuple[WindowState, bool, bool]:
    """Returns (state, opened, closing). `opened`: a new occurrence started on
    this tick. `closing`: the current occurrence must be closed out on this
    tick (on the close edge, or late, after a restart across it)."""
    if in_window and ws.occurrence != open_at:
        return WindowState(occurrence=open_at, closed=False, energy_at_open=energy_kwh), True, False
    if not in_window and not ws.closed:
        return ws, False, True
    return ws, False, False


def mark_done(ws: WindowState, reason: str, now: datetime) -> WindowState:
    if ws.result is Result.DONE:
        return ws
    return replace(ws, result=Result.DONE, done_reason=reason, done_at=now)
