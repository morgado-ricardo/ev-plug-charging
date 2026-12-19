"""core.step(): the ladder, the stall supervisor, and the window invariant.

The window invariant: inside the charging window the plug is ON, or being
switched on, unless one of a short, named list of reasons holds. A plug
that is off inside the window means no charge at all -- the failure noticed
every morning and never in time. Allowed reasons:

- the master switch is off, or the plug overheated;
- a person switched it off during this occurrence;
- this occurrence is done (target reached, the car finished, it stalled);
- Smart, and the estimate is at or over target;
- Smart, and there is no estimate at all (never a reading);
- the switch's state is unknown (nothing can be commanded);
- the 30 s off phase of a stall power cycle.
"""
from __future__ import annotations

import itertools
from dataclasses import replace
from datetime import time, timedelta

import pytest


from ev_plug_charging import core
from ev_plug_charging.models import (
    ChargeMode,
    CoreState,
    EstimateState,
    Override,
    PlugAction,
    PlugObserved,
    PlugState,
    Reading,
    Result,
    WindowState,
)

from conftest import DAY, base_inputs, dt

NEXT = DAY + timedelta(days=1)


def _ticks(state, inputs_list):
    decisions = []
    for inp in inputs_list:
        state, d = core.step(state, inp)
        decisions.append(d)
    return state, decisions


# --------------------------------------------------------------------------- #
# the window invariant, over a grid
# --------------------------------------------------------------------------- #

WINDOWS = [(time(22, 0), time(8, 0)), (time(9, 0), time(17, 0))]


def _positions(start, end):
    open_at = dt(start.hour, start.minute)
    close_at = dt(end.hour, end.minute, day=NEXT if end <= start else DAY)
    mid = open_at + (close_at - open_at) / 2
    return [(open_at, True), (open_at - timedelta(milliseconds=200), True),
            (open_at + timedelta(minutes=1), False), (mid, False),
            (close_at - timedelta(minutes=1), False)]


def _prior_states(open_at):
    yesterday = open_at - timedelta(days=1)
    return {
        "fresh": WindowState(),
        "done_yesterday": WindowState(occurrence=yesterday, closed=True, result=Result.DONE),
        "running": WindowState(occurrence=open_at, closed=False, result=Result.CHARGING, saw_power=True),
        "done_tonight": WindowState(occurrence=open_at, closed=False, result=Result.DONE),
        "person_off": WindowState(occurrence=open_at, closed=False, override=Override.OFF),
    }


def test_inside_the_window_the_plug_is_on_unless_a_named_reason_holds():
    failures = []
    for (start, end), mode, soc, observed, reachable in itertools.product(
        WINDOWS, ChargeMode, (None, 40.0, 79.0, 80.0, 95.0),
        (PlugObserved.ON, PlugObserved.OFF, PlugObserved.UNKNOWN), (True, False),
    ):
        for now, edge in _positions(start, end):
            open_at = _positions(start, end)[0][0]
            for name, ws in _prior_states(open_at).items():
                es = EstimateState() if soc is None else EstimateState(start_soc=soc, start_at=open_at - timedelta(hours=3), start_source="telemetry")
                state = CoreState(window=ws, estimate=es, plug=PlugState(observed=observed), last_tick_at=now - timedelta(seconds=30), ha_started_at=now - timedelta(hours=1))
                inp = base_inputs().set(
                    now=now, window_start=start, window_end=end, window_open_edge=edge,
                    mode=mode, telemetry=None, source_reachable=reachable,
                    plug=observed, plug_power_w=0.0,
                ).build()
                new, d = core.step(state, inp)
                on = d.plug is PlugAction.ON or (observed is PlugObserved.ON and d.plug is not PlugAction.OFF)
                if on:
                    continue
                allowed = (
                    observed is PlugObserved.UNKNOWN
                    or name in ("done_tonight", "person_off")
                    or (mode is ChargeMode.SMART and (soc is None or soc >= 80.0))
                )
                if not allowed:
                    failures.append(f"{start}-{end} {now.time()} {mode.value} soc={soc} {observed.value} {name}: {d.reason}")
    assert not failures, "\n".join(failures[:20])


def test_overheat_and_master_switch_hold_it_off():
    hot = base_inputs().set(plug=PlugObserved.ON, plug_power_w=1800.0, plug_temp_c=70.0).build()
    _, d = core.step(CoreState(), hot)
    assert d.plug is PlugAction.OFF and d.force_disable and d.reason == "overheat"
    off = base_inputs().set(enabled=False).build()
    _, d = core.step(CoreState(), off)
    assert d.plug is PlugAction.UNCHANGED and d.reason == "disabled"


def test_never_acts_on_an_idle_plugs_temperature():
    idle = base_inputs().set(plug=PlugObserved.OFF, plug_power_w=0.0, plug_temp_c=90.0, now=dt(12, 0)).build()
    _, d = core.step(CoreState(), idle)
    assert not d.force_disable


# --------------------------------------------------------------------------- #
# clock and edges
# --------------------------------------------------------------------------- #


def test_time_never_runs_backwards():
    """A slow poll: a tick dated before the 08:00 close, applied after
    it, must be evaluated at 08:00, outside the window (R18)."""
    close = dt(8, 0, day=NEXT)
    state = CoreState(
        window=WindowState(occurrence=dt(23, 0), closed=True, result=Result.DONE),
        estimate=EstimateState(start_soc=68.0, start_at=dt(18, 0), start_source="telemetry"),
        last_tick_at=close,
    )
    late = base_inputs().set(now=close - timedelta(seconds=25), source_reachable=False).build()
    new, d = core.step(state, late)
    assert not d.in_window and not d.events and new.last_tick_at == close


def test_a_person_switching_off_holds_it_off_for_the_occurrence_only():
    state = CoreState(
        window=WindowState(occurrence=dt(23, 0), closed=False, result=Result.CHARGING),
        estimate=EstimateState(start_soc=50.0, start_at=dt(22, 0), start_source="telemetry"),
        plug=PlugState(observed=PlugObserved.ON, owned=True),
        last_tick_at=dt(23, 30),
    )
    state, d = core.step(state, base_inputs().set(now=dt(23, 31), plug=PlugObserved.OFF).build())
    assert d.reason == "manual_off" and d.plug is PlugAction.UNCHANGED
    state, d = core.step(state, base_inputs().set(now=dt(3, 0, day=NEXT), plug=PlugObserved.OFF).build())
    assert d.reason == "manual_off"
    state, _ = core.step(state, base_inputs().set(now=dt(7, 0, day=NEXT), plug=PlugObserved.OFF).build())
    _, d = core.step(state, base_inputs().set(now=dt(23, 0, day=NEXT), window_open_edge=True, plug=PlugObserved.OFF).build())
    assert d.plug is PlugAction.ON


def test_a_person_switching_on_after_done_is_left_alone():
    state = CoreState(
        window=WindowState(occurrence=dt(23, 0), closed=False, result=Result.DONE, done_reason="target_reached"),
        estimate=EstimateState(start_soc=80.0, start_at=dt(2, 0, day=NEXT), start_source="telemetry"),
        plug=PlugState(observed=PlugObserved.OFF),
        last_tick_at=dt(3, 0, day=NEXT),
    )
    state, d = core.step(state, base_inputs().set(now=dt(3, 1, day=NEXT), plug=PlugObserved.ON, plug_power_w=1800.0).build())
    assert d.reason == "manual_on" and d.plug is PlugAction.UNCHANGED
    _, d = core.step(state, base_inputs().set(now=dt(7, 0, day=NEXT), window_close_edge=True, plug=PlugObserved.ON, plug_power_w=1800.0).build())
    assert d.plug is PlugAction.UNCHANGED and d.reason == "outside_window_not_ours"
    assert not d.events


# --------------------------------------------------------------------------- #
# the stall supervisor
# --------------------------------------------------------------------------- #


def _charging_state(at):
    return CoreState(
        window=WindowState(occurrence=dt(23, 0), closed=False, result=Result.CHARGING, saw_power=True, charge_started_at=dt(23, 0)),
        estimate=EstimateState(start_soc=60.0, start_at=dt(22, 0), start_source="telemetry"),
        plug=PlugState(observed=PlugObserved.ON, owned=True),
        last_tick_at=at,
    )


def _drive(state, start, minutes, observed_of, step_s=30, **kw):
    """Tick every step_s seconds; the plug follows our commands."""
    now, observed, log = start, PlugObserved.ON, []
    for _ in range(int(minutes * 60 / step_s)):
        now += timedelta(seconds=step_s)
        inp = base_inputs().set(now=now, plug=observed, plug_power_w=observed_of(now, observed), **kw).build()
        state, d = core.step(state, inp)
        log.append((now, d))
        if d.plug is PlugAction.OFF:
            observed = PlugObserved.OFF
        elif d.plug is PlugAction.ON:
            observed = PlugObserved.ON
    return state, log


def test_stall_power_cycles_twice_then_gives_up():
    state = _charging_state(dt(0, 0, day=NEXT))
    state, log = _drive(state, dt(0, 0, day=NEXT), 45, lambda now, obs: 1.2 if obs is PlugObserved.ON else 0.0)
    offs = [(t, d.reason) for t, d in log if d.plug is PlugAction.OFF]
    assert [r for _, r in offs] == ["stall_power_cycle", "stall_power_cycle", "stalled"]
    assert dt(0, 5, day=NEXT) <= offs[0][0] <= dt(0, 5, 30, day=NEXT)
    assert offs[1][0] - offs[0][0] >= timedelta(minutes=15)
    stalled = [e for _, d in log for e in d.events if e.name.endswith("charge_stalled")]
    assert len(stalled) == 1
    assert state.window.result is Result.DONE and state.window.done_reason == "stalled"


def test_stall_recovers_when_the_cycle_brings_current_back():
    state = _charging_state(dt(0, 0, day=NEXT))
    cycled = {"done": False}

    def power(now, obs):
        if obs is PlugObserved.OFF:
            cycled["done"] = True
            return 0.0
        return 1800.0 if cycled["done"] else 1.2

    state, log = _drive(state, dt(0, 0, day=NEXT), 30, power)
    assert [d.reason for _, d in log if d.plug is PlugAction.OFF] == ["stall_power_cycle"]
    assert state.window.result is Result.CHARGING
    assert log[-1][1].reason == "below_target"


def test_a_car_that_reports_finished_is_done_without_cycling():
    state = _charging_state(dt(0, 0, day=NEXT))
    state, log = _drive(state, dt(0, 0, day=NEXT), 10, lambda now, obs: 1.2, car_charge_finished=True)
    assert [d.reason for _, d in log if d.plug is PlugAction.OFF] == ["car_finished"]
    assert state.window.done_reason == "car_finished"


def test_never_drew_is_not_a_stall():
    state = replace(_charging_state(dt(0, 0, day=NEXT)), window=WindowState(occurrence=dt(23, 0), closed=False))
    state, log = _drive(state, dt(0, 0, day=NEXT), 30, lambda now, obs: 0.0)
    assert not [d for _, d in log if d.plug is PlugAction.OFF]
    evse = [e for _, d in log for e in d.events if e.name.endswith("evse_no_power")]
    assert len(evse) == 1


# --------------------------------------------------------------------------- #
# completion and close
# --------------------------------------------------------------------------- #


def test_reaching_target_completes_once_and_holds():
    state = _charging_state(dt(2, 0, day=NEXT))
    state = replace(state, estimate=replace(state.estimate, start_soc=79.9, energy_kwh=0.0))
    observed, actions, completes = PlugObserved.ON, [], []
    for m in range(1, 30):
        inp = base_inputs().set(
            now=dt(2, 0, day=NEXT) + timedelta(minutes=m), plug=observed,
            plug_power_w=1800.0 if observed is PlugObserved.ON else 0.0,
            energy_meter_kwh=10.0 + m * 0.03, telemetry=None,
        ).build()
        state, d = core.step(state, inp)
        actions.append(d.plug)
        completes += [e for e in d.events if e.name.endswith("charge_complete")]
        if d.plug is PlugAction.OFF:
            observed = PlugObserved.OFF
    assert len(completes) == 1
    assert actions.count(PlugAction.OFF) == 1 and PlugAction.ON not in actions


def test_shortfall_only_when_not_done():
    running = _charging_state(dt(7, 59, day=NEXT))
    close = base_inputs().set(now=dt(8, 0, day=NEXT), window_end=time(8, 0), window_close_edge=True,
                              plug=PlugObserved.ON, plug_power_w=1800.0).build()
    _, d = core.step(running, close)
    assert d.plug is PlugAction.OFF
    assert [e.name for e in d.events] == ["ev_plug_charging_window_shortfall"]

    done = replace(running, window=replace(running.window, result=Result.DONE, done_reason="stalled"))
    _, d = core.step(done, close)
    assert not d.events


def test_no_estimate_asks_after_the_grace_only():
    state = CoreState(ha_started_at=dt(23, 0), last_tick_at=dt(23, 0))
    _, d = core.step(state, base_inputs().set(now=dt(23, 2), telemetry=None, source_reachable=False).build())
    assert d.reason == "waiting_for_soc" and not d.events
    _, d = core.step(state, base_inputs().set(now=dt(23, 4), telemetry=None, source_reachable=False).build())
    assert [e.name for e in d.events] == ["ev_plug_charging_charge_not_started"]


def _night(state, minutes, *, power_from=None, **kw):
    """Step through the night minute by minute from the window opening at
    23:00; current flows from minute `power_from` on. Returns the state and
    every (minute, event) pushed."""
    events = []
    for m in range(minutes):
        flowing = power_from is not None and m >= power_from
        inp = base_inputs().set(
            now=dt(23, 0) + timedelta(minutes=m), window_open_edge=m == 0, plug=PlugObserved.ON,
            plug_power_w=1800.0 if flowing else 0.0,
            energy_meter_kwh=10.0 + max(0, m - (power_from or 0)) * 0.03 if flowing else 10.0, **kw,
        ).build()
        state, d = core.step(state, inp)
        events += [(m, e) for e in d.events]
    return state, events


def test_the_window_opening_says_nothing_until_current_flows():
    """The car arrives at 00:00: the plug is on and waiting from 23:00, and
    the only push is the charge starting, about two minutes after current
    does."""
    state = CoreState(estimate=EstimateState(start_soc=60.0, start_at=dt(18, 0), start_source="telemetry"))
    state, events = _night(state, 90, power_from=60, telemetry=Reading(60.0, dt(18, 0)), source_reachable=False,
                           plugged=None)  # the car is away: nothing says it is plugged in
    assert [(m, e.name) for m, e in events] == [(62, "ev_plug_charging_charge_started")]
    assert events[0][1].data["stale"] is False  # five hours old, nothing charged since


def test_a_charge_starting_on_a_stale_estimate_asks_for_the_level():
    """The reading predates the last charge: the start push says so."""
    state = CoreState(estimate=EstimateState(start_soc=60.0, start_at=dt(18, 0), start_source="telemetry",
                                             last_charge_at=dt(19, 0)))
    _, events = _night(state, 10, power_from=0, telemetry=Reading(60.0, dt(18, 0)), source_reachable=False)
    [(_, started)] = events
    assert started.name == "ev_plug_charging_charge_started" and started.data["stale"] is True
    assert started.data["last_soc_at"] == dt(18, 0).isoformat() and started.data["window_id"]


def test_a_charge_starting_on_an_old_reading_asks_for_the_level():
    state = CoreState(estimate=EstimateState(start_soc=60.0, start_at=dt(10, 0), start_source="telemetry"))
    _, events = _night(state, 10, power_from=0, telemetry=Reading(60.0, dt(10, 0)), source_reachable=False)
    assert events[0][1].data["stale"] is True  # thirteen hours old


def test_a_charge_running_across_the_window_opening_is_not_a_pause():
    """A level typed at 18:00 and a charge that runs on from then (a plug a
    person left on) through the window opening: the car was never
    unplugged, so the reading is still good and the push only announces."""
    state = CoreState()
    events = []
    for m in range(0, 5 * 60 + 5):
        now = dt(18, 0) + timedelta(minutes=m)
        inp = base_inputs().set(
            now=now, window_open_edge=now == dt(23, 0), plug=PlugObserved.ON, plug_power_w=1800.0,
            energy_meter_kwh=10.0 + m * 0.03, telemetry=None, source_reachable=False,
            manual=Reading(10.0, dt(18, 0)),
        ).build()
        state, d = core.step(state, inp)
        events += d.events
    started = [e for e in events if e.name.endswith("charge_started")]
    assert len(started) == 1 and started[0].data["stale"] is False
    assert state.estimate.drive_gap_after is None


def test_a_short_pause_is_not_a_chance_to_drive():
    """Current stops for five minutes before the push: too short to have
    driven, so a reading from before it is still good."""
    state = CoreState(estimate=EstimateState(start_soc=60.0, start_at=dt(22, 30), start_source="manual"))
    events = []
    for m in range(0, 15):
        flowing = not 1 <= m < 6
        inp = base_inputs().set(
            now=dt(23, 0) + timedelta(minutes=m), window_open_edge=m == 0, plug=PlugObserved.ON,
            plug_power_w=1800.0 if flowing else 0.0, energy_meter_kwh=10.0 + m * 0.03,
            telemetry=None, source_reachable=False,
        ).build()
        state, d = core.step(state, inp)
        events += d.events
    started = [e for e in events if e.name.endswith("charge_started")]
    assert len(started) == 1 and started[0].data["stale"] is False


def test_a_level_typed_in_before_the_window_opens_is_tonight_s_answer():
    """Typed at 17:00 on getting home, after last night's charge: the
    charge starts from it and the push only announces it."""
    state = CoreState(estimate=EstimateState(start_soc=80.0, start_at=dt(6, 0), start_source="telemetry",
                                             last_charge_at=dt(6, 0)))
    state, events = _night(state, 10, power_from=0, telemetry=Reading(80.0, dt(6, 0)), source_reachable=False,
                           manual=Reading(45.0, dt(17, 0)))
    assert state.estimate.start_soc == 45.0 and state.estimate.start_source == "manual"
    [(_, started)] = events
    assert started.data["stale"] is False


# --------------------------------------------------------------------------- #
# a carried-over estimate at target, with nothing to confirm it
# --------------------------------------------------------------------------- #


def _after_a_completed_charge():
    """Last night ended at target; tonight's window opens with no newer reading."""
    return CoreState(
        window=WindowState(occurrence=dt(23, 0), closed=True, result=Result.DONE, done_reason="target_reached"),
        estimate=EstimateState(start_soc=80.0, start_at=dt(6, 0, day=NEXT), start_source="telemetry"),
        plug=PlugState(observed=PlugObserved.OFF),
        last_tick_at=dt(22, 59, day=NEXT),
        ha_started_at=dt(12, 0),
    )


@pytest.mark.parametrize(
    "reachable, live, telemetry",
    [
        (False, True, None),  # source down
        (True, False, None),  # no telemetry configured
        (True, True, Reading(80.0, dt(6, 0, day=NEXT))),  # PSACC up, serving last night's cache
    ],
)
def test_a_carried_over_estimate_at_target_never_skips_the_night_silently(reachable, live, telemetry):
    state = _after_a_completed_charge()
    events, actions = [], []
    for minute in range(0, 120, 1):
        inp = base_inputs().set(
            now=dt(23, 0, day=NEXT) + timedelta(minutes=minute), window_open_edge=minute == 0,
            plug=PlugObserved.OFF, telemetry=telemetry, source_reachable=reachable, source_reports_live=live,
        ).build()
        state, d = core.step(state, inp)
        if d.events:
            assert minute >= 3  # after the start grace, not at the open itself
        events += d.events
        actions.append(d.plug)
        assert d.reason == "at_target_unconfirmed"
    assert PlugAction.ON not in actions
    assert [e.name for e in events] == ["ev_plug_charging_charge_not_started"]
    assert events[0].data["reason"] == "estimate_stale"
    assert events[0].data["last_soc"] == 80.0
    assert state.window.result is not Result.DONE  # an answer can still start it

    answer = base_inputs().set(
        now=dt(1, 0, day=NEXT + timedelta(days=1)), plug=PlugObserved.OFF, telemetry=telemetry,
        source_reachable=reachable, source_reports_live=live,
        manual=Reading(55.0, dt(1, 0, day=NEXT + timedelta(days=1))),
    ).build()
    _, d = core.step(state, answer)
    assert d.plug is PlugAction.ON and d.reason in ("below_target", "below_target_unreachable")


def test_a_reading_from_this_window_confirms_at_target_quietly():
    """The car reported 80 % after the window opened: it really is at
    target, so the night is done with nothing to say."""
    state = _after_a_completed_charge()
    inp = base_inputs().set(now=dt(23, 0, day=NEXT), window_open_edge=True, plug=PlugObserved.OFF,
                            telemetry=Reading(80.0, dt(6, 0, day=NEXT)), source_reachable=True).build()
    state, d = core.step(state, inp)
    assert d.reason == "at_target_unconfirmed" and not d.events
    inp = base_inputs().set(now=dt(23, 2, day=NEXT), plug=PlugObserved.OFF,
                            telemetry=Reading(80.0, dt(23, 1, day=NEXT)), source_reachable=True).build()
    state, d = core.step(state, inp)
    assert d.reason == "at_target" and not d.events
    assert state.window.result is Result.DONE


def test_a_level_typed_in_at_target_before_the_window_skips_the_night_quietly():
    """Typed at 17:00, after the last charge, and already at target: no
    charge and nothing to ask."""
    state = _after_a_completed_charge()
    state = replace(state, estimate=replace(state.estimate, last_charge_at=dt(6, 0, day=NEXT)))
    events = []
    for minute in range(0, 10):
        inp = base_inputs().set(
            now=dt(23, 0, day=NEXT) + timedelta(minutes=minute), window_open_edge=minute == 0,
            plug=PlugObserved.OFF, telemetry=None, source_reachable=False,
            manual=Reading(85.0, dt(17, 0, day=NEXT)),
        ).build()
        state, d = core.step(state, inp)
        events += d.events
        assert d.plug is not PlugAction.ON
    assert not events and state.window.result is Result.DONE


# --------------------------------------------------------------------------- #
# mark_completion_notified
# --------------------------------------------------------------------------- #


def test_claiming_the_completion_push_does_not_stop_the_charge():
    state = core.claim_completion(_charging_state(dt(2, 0, day=NEXT)))
    state = replace(state, estimate=replace(state.estimate, start_soc=78.0, energy_kwh=0.0))
    observed, actions, events = PlugObserved.ON, [], []
    for m in range(1, 60):
        inp = base_inputs().set(
            now=dt(2, 0, day=NEXT) + timedelta(minutes=m), plug=observed,
            plug_power_w=1800.0 if observed is PlugObserved.ON else 0.0,
            energy_meter_kwh=10.0 + m * 0.03, telemetry=None,
        ).build()
        state, d = core.step(state, inp)
        actions.append((m, d.plug))
        events += d.events
        if d.plug is PlugAction.OFF:
            observed = PlugObserved.OFF
    first_off = next(m for m, a in actions if a is PlugAction.OFF)
    assert first_off > 30  # ran on until the estimate reached target
    assert state.window.done_reason == "target_reached"
    assert not [e for e in events if e.name.endswith("charge_complete")]
