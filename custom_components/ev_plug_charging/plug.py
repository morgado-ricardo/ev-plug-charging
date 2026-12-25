"""The plug machine: what the switch is doing, who did it, and turning
"what we want" into at most one command.

- Observation is tri-state. UNKNOWN (unavailable, not loaded yet) never
  makes an edge, so a restart that briefly shows the switch as unavailable
  is never mistaken for a person switching it.
- An observed change is OURS if we commanded exactly that within
  OWN_COMMAND_GRACE_SECONDS; otherwise a person (or another automation)
  did it.
- A command is sent only when the known state differs from what we want,
  and not again within COMMAND_REPEAT_SECONDS: no command every tick.

Zero Home Assistant imports.
"""
from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timedelta
from typing import Optional

from .const import COMMAND_REPEAT_SECONDS, OWN_COMMAND_GRACE_SECONDS
from .models import PlugAction, PlugObserved, PlugState

_AS_ACTION = {PlugObserved.ON: PlugAction.ON, PlugObserved.OFF: PlugAction.OFF}


def _recent_command(ps: PlugState, action: PlugAction, now: datetime, seconds: float) -> bool:
    return (
        ps.last_command is action
        and ps.last_command_at is not None
        and now - ps.last_command_at <= timedelta(seconds=seconds)
    )


def observe(
    ps: PlugState, observed: PlugObserved, now: datetime
) -> tuple[PlugState, Optional[PlugObserved]]:
    """Returns (state, person_edge): person_edge is ON/OFF when someone other
    than us switched the plug since the last tick."""
    prev = ps.observed
    person_edge: Optional[PlugObserved] = None
    owned = ps.owned
    if (
        prev is not PlugObserved.UNKNOWN
        and observed is not PlugObserved.UNKNOWN
        and observed is not prev
    ):
        ours = _recent_command(ps, _AS_ACTION[observed], now, OWN_COMMAND_GRACE_SECONDS)
        if not ours:
            person_edge = observed
            owned = False
    if observed is PlugObserved.OFF:
        owned = False
    return replace(ps, observed=observed, owned=owned), person_edge


def command(
    ps: PlugState, want: Optional[PlugAction], now: datetime
) -> tuple[PlugState, PlugAction]:
    """Turn a wish into an action. `want` None means leave it alone."""
    if want is None or want is PlugAction.UNCHANGED or ps.observed is PlugObserved.UNKNOWN:
        return ps, PlugAction.UNCHANGED
    if _AS_ACTION[ps.observed] is want:
        return ps, PlugAction.UNCHANGED
    if _recent_command(ps, want, now, COMMAND_REPEAT_SECONDS):
        return ps, PlugAction.UNCHANGED
    return (
        replace(ps, last_command=want, last_command_at=now, owned=want is PlugAction.ON),
        want,
    )


def clear_stall(ps: PlugState) -> PlugState:
    """Forget the stall being timed or cycled: a new charge starts afresh."""
    return replace(ps, no_power_since=None, stall_stage=0, cycle_off_until=None)
