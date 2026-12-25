"""Reopening a done occurrence: which evidence does, and which must not.

The pure-core half of R20-R22 (tests/test_features.py runs them as whole
nights). Window 23:00-07:00, target 80 %.
"""
from __future__ import annotations

from dataclasses import replace
from datetime import timedelta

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
DONE_AT = dt(1, 0, day=NEXT)
NOW = dt(2, 0, day=NEXT)
ON, OFF = PlugObserved.ON, PlugObserved.OFF


def done_night(reason="target_reached", soc=80.0, source="telemetry", **window):
    """Done at 01:00 with the estimate at `soc`."""
    return CoreState(
        window=WindowState(
            occurrence=dt(23, 0), closed=False, result=Result.DONE, done_reason=reason, done_at=DONE_AT,
            done_soc=soc, saw_power=reason != "at_target", started_notified=True, **window,
        ),
        estimate=EstimateState(start_soc=soc, start_at=dt(0, 50, day=NEXT), start_source=source,
                               last_charge_at=DONE_AT),
        plug=PlugState(observed=OFF),
        last_tick_at=dt(1, 59, day=NEXT),
        ha_started_at=dt(12, 0),
    )


def tick(state, now=NOW, **kw):
    kw.setdefault("telemetry", None)
    kw.setdefault("plug", OFF)
    return core.step(state, base_inputs().set(now=now, **kw).build())


def names(d):
    return [e.name.removeprefix("ev_plug_charging_") for e in d.events]


# --------------------------------------------------------------------------- #
# evidence that reopens
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize("reason", ["at_target", "target_reached", "car_finished", "stalled"])
def test_a_big_drop_reopens_however_it_was_done(reason):
    state, d = tick(done_night(reason), telemetry=Reading(55.0, NOW))
    assert d.plug is PlugAction.ON and d.reason == "below_target"
    assert state.window.result is not Result.DONE and not state.window.started_notified


def test_a_slow_series_of_drops_adds_up():
    state = done_night("at_target", soc=81.0)
    for minute, soc, action in ((0, 80.0, OFF), (5, 79.0, OFF), (10, 77.0, OFF), (15, 76.0, ON)):
        now = NOW + timedelta(minutes=minute)
        state, d = tick(state, now=now, telemetry=Reading(soc, now))
        assert (d.plug is PlugAction.ON) is (action is ON), soc


def test_a_typed_level_below_target_reopens_whatever_the_drop():
    _, d = tick(done_night(), manual=Reading(78.0, NOW))
    assert d.plug is PlugAction.ON


def test_an_answer_dated_back_to_the_charge_start_reopens():
    """The reply to "charging started" is dated at the start of the charge,
    before the night was done. It still counts when it arrives."""
    state = done_night(source="manual")
    state = replace(state, estimate=replace(state.estimate, start_at=dt(17, 0)))
    _, d = tick(state, manual=Reading(40.0, dt(23, 0)))
    assert d.plug is PlugAction.ON


def test_a_night_lifted_off_the_minimum_carries_on_to_target():
    state, d = tick(done_night("at_target"), telemetry=Reading(10.0, NOW))
    assert d.reason == "emergency_low_soc" and d.plug is PlugAction.ON
    later = NOW + timedelta(hours=1)
    _, d = tick(state, now=later, telemetry=Reading(16.0, later), plug=ON, plug_power_w=1800.0)
    assert d.reason == "below_target" and d.plug is not PlugAction.OFF


def test_timed_mode_reopens_on_a_drop_only():
    _, d = tick(done_night("stalled", soc=50.0), mode=ChargeMode.TIMED, telemetry=Reading(40.0, NOW))
    assert d.plug is PlugAction.ON and d.reason == "timed_window"
    _, d = tick(done_night("stalled", soc=50.0), mode=ChargeMode.TIMED, telemetry=Reading(47.0, NOW))
    assert d.plug is PlugAction.UNCHANGED and d.reason == "charged_this_window"


# --------------------------------------------------------------------------- #
# what must stay done
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize(
    "state, reading",
    [
        (done_night(), Reading(79.0, NOW)),  # one point short after stopping on the estimate
        (done_night("at_target"), Reading(75.5, NOW)),
        (done_night("stalled", soc=60.0), Reading(59.0, NOW)),  # parked, not accepting
        (done_night("car_finished", soc=70.0), Reading(70.0, NOW)),  # the car's own limit
        (done_night(), Reading(50.0, dt(0, 55, day=NEXT))),  # delivered late, taken before
    ],
    ids=["drift", "under-threshold", "stalled-parked", "car-limit", "late-delivery"],
)
def test_weak_evidence_stays_done(state, reading):
    state, d = tick(state, telemetry=reading)
    assert d.reason == "charged_this_window" and d.plug is PlugAction.UNCHANGED and not d.events
    assert state.window.result is Result.DONE


def test_a_plug_a_person_switched_off_stays_off():
    _, d = tick(done_night(override=Override.OFF), telemetry=Reading(40.0, NOW))
    assert d.reason == "manual_off" and d.plug is PlugAction.UNCHANGED


def test_nothing_reopens_outside_the_window():
    state, _ = tick(done_night(), now=dt(7, 0, day=NEXT), window_close_edge=True)
    noon = dt(12, 0, day=NEXT)
    for kw in ({"telemetry": Reading(40.0, noon)}, {"manual": Reading(40.0, noon)}, {"reevaluate": True}):
        after, d = tick(state, now=noon, **kw)
        assert d.plug is PlugAction.UNCHANGED and d.reason == "outside_window" and not d.events
        assert after.window == state.window


# --------------------------------------------------------------------------- #
# the "Re-evaluate charge" button
# --------------------------------------------------------------------------- #


def test_reevaluate_asks_when_at_target_then_the_answer_charges():
    state, d = tick(done_night(), reevaluate=True)
    assert d.plug is PlugAction.UNCHANGED and names(d) == ["charge_not_started"]
    state, d = tick(state, now=NOW + timedelta(minutes=1))
    assert not d.events  # once per press
    at = NOW + timedelta(minutes=2)
    state, d = tick(state, now=at, manual=Reading(55.0, at))
    assert d.plug is PlugAction.ON


def test_reevaluate_at_target_accepts_a_newer_reading_as_the_answer():
    state, _ = tick(done_night(), reevaluate=True)
    at = NOW + timedelta(minutes=2)
    state, d = tick(state, now=at, telemetry=Reading(81.0, at))
    assert d.reason == "at_target" and not d.events and state.window.result is Result.DONE


def test_reevaluate_below_target_still_completes_without_a_newer_reading():
    """Pressed after the target was raised, telemetry down: the charge must
    end at the new target as usual, not stop to ask."""
    state, d = tick(done_night(), reevaluate=True, target_soc=82.0)
    assert d.plug is PlugAction.ON
    state, _ = tick(state, now=NOW + timedelta(minutes=1), target_soc=82.0, plug=ON,
                    plug_power_w=1800.0, energy_meter_kwh=10.0)
    state, d = tick(state, now=NOW + timedelta(hours=1), target_soc=82.0, plug=ON,
                    plug_power_w=1800.0, energy_meter_kwh=11.8)
    assert d.plug is PlugAction.OFF and d.reason == "target_reached" and "charge_complete" in names(d)


@pytest.mark.parametrize("override, plug", [(Override.OFF, OFF), (Override.ON, ON)])
def test_reevaluate_hands_a_switched_plug_back(override, plug):
    state = done_night("stalled", soc=60.0, override=override)
    state = replace(state, plug=PlugState(observed=plug))
    state, d = tick(state, plug=plug, plug_power_w=1800.0 if plug is ON else 0.0, reevaluate=True)
    assert state.window.override is Override.NONE and state.plug.owned and d.reason == "below_target"


def test_reevaluate_leaves_a_running_charge_alone():
    state = CoreState(
        window=WindowState(occurrence=dt(23, 0), closed=False, result=Result.CHARGING, saw_power=True,
                           started_notified=True, charge_started_at=dt(23, 0), charging_since=dt(23, 0)),
        estimate=EstimateState(start_soc=60.0, start_at=dt(22, 0), start_source="telemetry"),
        plug=PlugState(observed=ON, owned=True),
        last_tick_at=dt(1, 59, day=NEXT),
    )
    after, d = tick(state, plug=ON, plug_power_w=1800.0, reevaluate=True)
    assert after.window == state.window and d.plug is PlugAction.UNCHANGED and not d.events


def test_reevaluate_never_overrides_the_master_switch():
    _, d = tick(done_night("stalled", soc=60.0), reevaluate=True, enabled=False)
    assert d.plug is PlugAction.UNCHANGED and d.reason == "disabled"
