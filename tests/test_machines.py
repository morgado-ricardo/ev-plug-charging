"""Unit tests for the three machines (window.py, estimate.py, plug.py) and
the persistence codec, each on its own, with no Home Assistant. The whole
integration is tested night by night in test_features.py; these pin the
small rules each machine is made of."""
from __future__ import annotations

from datetime import datetime, time, timedelta, timezone

import pytest

from ev_plug_charging import estimate as est
from ev_plug_charging import plug
from ev_plug_charging import store
from ev_plug_charging import window as win
from ev_plug_charging.models import (
    CoreState,
    EstimateState,
    PlugAction,
    PlugObserved,
    PlugState,
    Reading,
    Result,
    WindowState,
)

from conftest import dt

START, END = time(22, 0), time(8, 0)


# --------------------------------------------------------------------------- #
# window
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize(
    "now, opened, inside",
    [
        (dt(21, 59, 59), dt(22, 0, day=dt(0).date() - timedelta(days=1)), False),
        (dt(22, 0), dt(22, 0), True),
        (dt(23, 30), dt(22, 0), True),
        (dt(7, 59, 59, day=dt(0).date() + timedelta(days=1)), dt(22, 0), True),
        (dt(8, 0, day=dt(0).date() + timedelta(days=1)), dt(22, 0), False),
        (dt(15, 0, day=dt(0).date() + timedelta(days=1)), dt(22, 0), False),
    ],
)
def test_locate_wrapping_window(now, opened, inside):
    assert win.locate(now, START, END) == (opened, inside)


def test_locate_edges_are_authoritative_either_side_of_the_instant():
    early = dt(22, 0) - timedelta(milliseconds=300)
    assert win.locate(early, START, END, open_edge=True) == (dt(22, 0), True)
    close = dt(8, 0, day=dt(0).date() + timedelta(days=1))
    assert win.locate(close - timedelta(milliseconds=300), START, END, close_edge=True) == (
        dt(22, 0),
        False,
    )


def test_locate_non_wrapping_and_24h():
    assert win.locate(dt(12, 0), time(9, 0), time(17, 0)) == (dt(9, 0), True)
    assert win.locate(dt(18, 0), time(9, 0), time(17, 0)) == (dt(9, 0), False)
    assert win.locate(dt(3, 0), time(4, 0), time(4, 0))[1] is True


def test_occurrence_survives_everything_but_a_new_open():
    ws = WindowState(occurrence=dt(22, 0), closed=False, result=Result.DONE)
    same, opened, closing = win.advance(ws, dt(22, 0), True, 5.0)
    assert same is ws and not opened and not closing
    nxt = dt(22, 0, day=dt(0).date() + timedelta(days=1))
    fresh, opened, _ = win.advance(ws, nxt, True, 5.0)
    assert opened and fresh.result is Result.PENDING and fresh.energy_at_open == 5.0
    _, _, closing = win.advance(ws, dt(22, 0), False, 5.0)
    assert closing


def test_occurrence_id_is_the_opening_date():
    assert win.occurrence_id(dt(22, 0)) == "2026-09-12"


# --------------------------------------------------------------------------- #
# estimate
# --------------------------------------------------------------------------- #


def test_energy_follows_the_meter_and_survives_a_reset():
    es = EstimateState()
    es = est.accumulate(es, dt(22, 0), 100.0, 1800, 30)
    es = est.accumulate(es, dt(22, 1), 100.5, 1800, 60)
    assert es.energy_kwh == pytest.approx(0.5)
    es = est.accumulate(es, dt(22, 2), 0.1, 1800, 60)  # meter reset
    es = est.accumulate(es, dt(22, 3), 0.4, 1800, 60)
    assert es.energy_kwh == pytest.approx(0.8)


def test_a_briefly_unavailable_meter_adds_nothing_then_catches_up():
    es = est.accumulate(EstimateState(), dt(22, 0), 100.0, 1800, 30)
    es = est.accumulate(es, dt(22, 5), None, 1800, 300)
    assert es.energy_kwh == 0.0
    es = est.accumulate(es, dt(22, 10), 100.3, 1800, 300)
    assert es.energy_kwh == pytest.approx(0.3)


def test_without_a_meter_power_is_integrated():
    es = est.accumulate(EstimateState(), dt(22, 0), None, 1800, 60)
    assert es.energy_kwh == pytest.approx(0.03)
    es = est.accumulate(es, dt(23, 0), None, 1800, 3600)  # gap capped
    assert es.energy_kwh == pytest.approx(0.03 + 0.15)


def test_value_is_start_plus_energy():
    es = EstimateState(start_soc=60.0, start_at=dt(18, 0), start_energy_kwh=1.0, energy_kwh=6.0)
    assert est.value(es, 0.8, 50.0) == pytest.approx(68.0)
    assert est.value(EstimateState(), 0.8, 50.0) is None
    full = EstimateState(start_soc=99.0, start_at=dt(18, 0), energy_kwh=20.0)
    assert est.value(full, 0.8, 50.0) == 100.0


def test_only_a_newer_reading_rebases():
    es = EstimateState(start_soc=60.0, start_at=dt(18, 0), start_source="telemetry")
    same, moved = est.take_reading(es, dt(23, 0), Reading(55.0, dt(18, 0)), None, 50.0)
    assert not moved and same.start_soc == 60.0
    newer, moved = est.take_reading(es, dt(23, 0), Reading(55.0, dt(22, 0)), None, 50.0)
    assert moved and newer.start_soc == 55.0 and newer.start_source == "telemetry"


def test_a_reading_is_matched_with_the_energy_of_its_own_moment():
    es = EstimateState(start_soc=50.0, start_at=dt(21, 0))
    for minute in range(0, 61, 2):
        es = est.accumulate(es, dt(22, 0) + timedelta(minutes=minute), 100 + minute * 0.03, 1800, 120)
    es, _ = est.take_reading(es, dt(23, 0), Reading(52.0, dt(22, 30)), None, 50.0)
    assert es.start_energy_kwh == pytest.approx(0.9, abs=0.01)  # 30 min in, not 60


def test_a_persons_answer_wins_a_tie_with_telemetry():
    es = EstimateState(start_soc=60.0, start_at=dt(22, 0), start_source="telemetry")
    es, moved = est.take_reading(es, dt(23, 0), None, Reading(50.0, dt(22, 0)), 50.0)
    assert moved and es.start_soc == 50.0 and es.start_source == "manual"
    _, moved = est.take_reading(es, dt(23, 0), None, Reading(50.0, dt(22, 0)), 50.0)
    assert not moved


def test_calibration_records_one_sample_per_wide_enough_pair():
    es = EstimateState(energy_kwh=0.0)
    es, _ = est.take_reading(es, dt(22, 0), Reading(50.0, dt(22, 0)), None, 50.0)
    es = est.accumulate(es, dt(22, 0), 0.0, 0, 0)
    es = est.accumulate(es, dt(23, 0), 3.0, 0, 0)
    es, _ = est.take_reading(es, dt(23, 0), Reading(55.0, dt(23, 0)), None, 50.0)
    assert es.efficiency_samples == ()  # 5 points: too close
    es = est.accumulate(es, dt(23, 30), 6.0, 0, 0)
    es, _ = est.take_reading(es, dt(23, 30), Reading(60.0, dt(23, 30)), None, 50.0)
    assert es.efficiency_samples == (pytest.approx(10 / 100 * 50 / 6.0, abs=1e-3),)
    es, _ = est.take_reading(es, dt(23, 31), Reading(60.0, dt(23, 31)), None, 50.0)
    assert len(es.efficiency_samples) == 1  # the same pair is never recorded twice


def test_working_efficiency_needs_agreement_and_is_bounded_upwards():
    assert est.working_efficiency((0.9, 0.9), 0.75) == 0.75
    assert est.working_efficiency((0.8, 0.8, 0.8), 0.75) == pytest.approx(0.76)
    assert est.working_efficiency((0.95,) * 5, 0.7) == pytest.approx(0.7 * 1.2)
    assert est.working_efficiency((0.55,) * 5, 0.8) == pytest.approx(0.55 * 0.95)


# --------------------------------------------------------------------------- #
# plug
# --------------------------------------------------------------------------- #


def test_unknown_never_makes_an_edge():
    ps = PlugState(observed=PlugObserved.ON, owned=True)
    ps, edge = plug.observe(ps, PlugObserved.UNKNOWN, dt(5, 32))
    assert edge is None
    ps, edge = plug.observe(ps, PlugObserved.OFF, dt(5, 33))
    assert edge is None and not ps.owned
    ps, edge = plug.observe(ps, PlugObserved.ON, dt(5, 34))
    assert edge is PlugObserved.ON  # off -> on with no command of ours: a person


def test_our_own_command_is_not_a_person():
    ps = PlugState(observed=PlugObserved.ON, owned=True)
    ps, action = plug.command(ps, PlugAction.OFF, dt(23, 0))
    assert action is PlugAction.OFF
    ps, edge = plug.observe(ps, PlugObserved.OFF, dt(23, 0, 2))
    assert edge is None


def test_commands_only_when_needed_and_not_repeated():
    ps = PlugState(observed=PlugObserved.ON)
    assert plug.command(ps, PlugAction.ON, dt(23, 0))[1] is PlugAction.UNCHANGED
    ps = PlugState(observed=PlugObserved.OFF)
    ps, action = plug.command(ps, PlugAction.ON, dt(23, 0))
    assert action is PlugAction.ON
    assert plug.command(ps, PlugAction.ON, dt(23, 0, 30))[1] is PlugAction.UNCHANGED
    assert plug.command(ps, PlugAction.ON, dt(23, 1, 1))[1] is PlugAction.ON  # retried
    unknown = PlugState(observed=PlugObserved.UNKNOWN)
    assert plug.command(unknown, PlugAction.OFF, dt(23, 0))[1] is PlugAction.UNCHANGED


# --------------------------------------------------------------------------- #
# store
# --------------------------------------------------------------------------- #


def test_store_round_trip():
    state = CoreState(
        window=WindowState(occurrence=dt(22, 0), closed=False, result=Result.DONE, done_reason="stalled"),
        estimate=EstimateState(start_soc=60.0, start_at=dt(18, 0), start_source="telemetry",
                               energy_kwh=3.0, trail=((dt(22, 0), 1.0),), efficiency_samples=(0.8,)),
        plug=PlugState(observed=PlugObserved.ON, last_command=PlugAction.ON, owned=True),
        last_telemetry=Reading(60.0, dt(18, 0)),
    )
    back = store.from_dict(store.to_dict(state))
    assert back.window == state.window
    assert back.estimate == state.estimate
    assert back.last_telemetry == state.last_telemetry
    assert back.plug.observed is PlugObserved.UNKNOWN  # never an edge across a restart
    assert back.plug.owned and back.plug.last_command is PlugAction.ON


def test_store_migrates_the_old_session_state():
    old = {
        "version": 1,
        "prev_soc": 68.0,
        "prev_soc_changed_at": "2026-03-04T17:30:00+00:00",
        "efficiency_samples": [0.91] * 20,
        "aux_battery_samples": [["2026-03-04", 80.0]],
        "complete_notified": True,
    }
    state = store.from_dict(old)
    assert state.estimate.start_soc == 68.0 and state.estimate.start_source == "telemetry"
    assert state.estimate.efficiency_samples == (0.91,)
    assert state.last_telemetry == Reading(68.0, datetime(2026, 3, 4, 17, 30, tzinfo=timezone.utc))
    assert state.aux_battery_samples == (("2026-03-04", 80.0),)
    assert state.window.result is Result.PENDING


def test_store_tolerates_garbage():
    assert store.from_dict(None) == CoreState()
    assert store.from_dict({"schema": 2, "window": {"occurrence": "nope"}}).window.occurrence is None
