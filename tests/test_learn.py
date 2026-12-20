"""Unit tests for learn.py, the machine that measures whole charges for
efficiency. Pure: no Home Assistant."""
from __future__ import annotations

from dataclasses import replace
from datetime import timedelta

import pytest

from ev_plug_charging import learn
from ev_plug_charging.const import EVENT_END_SOC_REQUESTED
from ev_plug_charging.models import EstimateState, LearnPhase, LearnState, Reading

from conftest import dt

CAP = 51.0
EFF = 0.82


def obs(ls, es, now, *, charging=False, answer=None, closing=False, answer_window="w1"):
    return learn.observe(
        ls,
        now=now,
        es=es,
        charging_active=charging,
        end_answer=answer,
        end_answer_window_id=answer_window if answer is not None else None,
        efficiency=EFF,
        capacity_kwh=CAP,
        window_closing=closing,
        estimate=50.0,
        window_id="w1",
    )


def typed(soc=25.0, at=None, energy=0.0):
    return EstimateState(
        start_soc=soc, start_at=at or dt(21, 0), start_source="manual",
        start_energy_kwh=energy, energy_kwh=energy,
    )


def charged(ls, es, kwh, start=dt(23, 0), minutes=60):
    """Current from `start` for `minutes`, adding `kwh`; then it stops."""
    for m in range(0, minutes + 1, 10):
        es = replace(es, energy_kwh=es.start_energy_kwh + kwh * m / minutes)
        ls, _ = obs(ls, es, start + timedelta(minutes=m), charging=True)
    return ls, es


def test_a_typed_start_asks_at_close_and_learns_from_the_answer():
    ls, es = charged(LearnState(), typed(25.0), 14.2)
    assert ls.phase is LearnPhase.CHARGING and ls.start_soc == 25.0
    ls, _ = obs(ls, es, dt(23, 0) + timedelta(hours=1, minutes=10))
    assert ls.phase is LearnPhase.ENDED
    ls, events = obs(ls, es, dt(23, 0) + timedelta(hours=9), closing=True)
    assert [e.name for e in events] == [EVENT_END_SOC_REQUESTED]
    assert events[0].data["energy_kwh"] == pytest.approx(14.2)
    ls, events = obs(ls, es, dt(23, 0) + timedelta(hours=9, minutes=1), closing=True)
    assert not events  # once

    ls, _ = obs(ls, es, dt(23, 0) + timedelta(hours=10), answer=Reading(52.0, dt(23, 0) + timedelta(hours=10)))
    assert ls.phase is LearnPhase.IDLE
    assert ls.samples == (pytest.approx(27 / 100 * CAP / 14.2, abs=1e-3),)
    assert ls.last_predicted_soc == pytest.approx(25 + 14.2 * EFF / CAP * 100, abs=0.1)
    assert ls.last_end_soc == 52.0 and ls.last_end_source == "manual" and ls.last_accepted


def test_a_typed_level_that_is_not_the_answer_never_ends_a_charge():
    ls, es = charged(LearnState(), typed(25.0), 14.2)
    ls, _ = obs(ls, es, dt(23, 0) + timedelta(hours=2))
    ls, _ = obs(ls, es, dt(23, 0) + timedelta(hours=9), closing=True)
    # 17:00 next day: a level typed after driving rebases the estimate...
    es = replace(es, start_soc=30.0, start_at=dt(23, 0) + timedelta(hours=18), start_energy_kwh=es.energy_kwh)
    ls, _ = obs(ls, es, dt(23, 0) + timedelta(hours=18))
    assert ls.samples == () and ls.last_at is None  # ...but teaches nothing


def test_telemetry_after_the_charge_ends_is_its_end_level():
    es = EstimateState(start_soc=40.0, start_at=dt(22, 50), start_source="telemetry")
    ls, es = charged(LearnState(), es, 10.0)
    ls, _ = obs(ls, es, dt(23, 0) + timedelta(hours=1, minutes=10))
    assert ls.phase is LearnPhase.ENDED
    es = replace(es, start_soc=57.0, start_at=dt(23, 0) + timedelta(hours=1, minutes=20),
                 start_energy_kwh=es.energy_kwh)
    ls, events = obs(ls, es, dt(23, 0) + timedelta(hours=1, minutes=20), closing=True)
    assert not events  # telemetry knows the end: nothing to ask
    assert ls.phase is LearnPhase.IDLE and ls.last_end_source == "telemetry"
    assert ls.samples == (pytest.approx(17 / 100 * CAP / 10.0, abs=1e-3),)


def test_telemetry_that_stopped_mid_charge_is_used_once_six_hours_pass():
    es = EstimateState(start_soc=40.0, start_at=dt(22, 50), start_source="telemetry")
    ls, es = charged(LearnState(), es, 6.0, minutes=30)
    es = replace(es, start_soc=52.0, start_at=dt(23, 30), start_energy_kwh=6.0, energy_kwh=6.0)
    ls, _ = obs(ls, es, dt(23, 30), charging=True)
    es = replace(es, energy_kwh=10.0)
    ls, _ = obs(ls, es, dt(23, 50), charging=True)
    ls, _ = obs(ls, es, dt(23, 59))
    assert ls.phase is LearnPhase.ENDED and ls.cand_soc == 52.0
    ls, _ = obs(ls, es, dt(23, 50) + timedelta(hours=5))
    assert ls.phase is LearnPhase.ENDED
    ls, _ = obs(ls, es, dt(23, 50) + timedelta(hours=6, minutes=1))
    assert ls.phase is LearnPhase.IDLE
    assert ls.samples == (pytest.approx(12 / 100 * CAP / 6.0, abs=1e-3),)  # energy of the reading's moment


def test_a_short_pause_is_still_the_same_charge():
    ls, es = charged(LearnState(), typed(25.0), 5.0)
    ls, _ = obs(ls, es, dt(23, 0) + timedelta(hours=1, minutes=10))
    assert ls.phase is LearnPhase.ENDED
    ls, _ = obs(ls, replace(es, energy_kwh=6.0), dt(23, 0) + timedelta(hours=1, minutes=20), charging=True)
    assert ls.phase is LearnPhase.CHARGING and ls.start_soc == 25.0 and ls.end_energy_kwh == 6.0


def test_a_new_charge_after_a_long_pause_drops_an_unanswered_one():
    ls, es = charged(LearnState(), typed(25.0), 5.0)
    ls, _ = obs(ls, es, dt(23, 0) + timedelta(hours=2))
    es = replace(es, start_soc=40.0, start_at=dt(23, 0) + timedelta(hours=20), start_energy_kwh=5.0)
    ls, _ = obs(ls, es, dt(23, 0) + timedelta(hours=21), charging=True)
    assert ls.phase is LearnPhase.CHARGING and ls.start_soc == 40.0 and ls.samples == ()


def test_a_stale_start_measures_nothing():
    es = typed(25.0, at=dt(23, 0) - timedelta(hours=13))
    ls, _ = charged(LearnState(), es, 5.0)
    assert ls.phase is LearnPhase.IDLE


@pytest.mark.parametrize(
    ("end_soc", "kwh"),
    [(30.0, 14.2), (99.5, 40.0), (90.0, 5.0)],
    ids=["too-small-a-gain", "ended-full", "implausible"],
)
def test_a_doubtful_charge_is_reported_but_not_learned(end_soc, kwh):
    ls, es = charged(LearnState(), typed(25.0), kwh)
    ls, _ = obs(ls, es, dt(23, 0) + timedelta(hours=2))
    ls, _ = obs(ls, es, dt(23, 0) + timedelta(hours=9), closing=True)
    ls, _ = obs(ls, es, dt(23, 0) + timedelta(hours=10), answer=Reading(end_soc, dt(23, 0) + timedelta(hours=10)))
    assert ls.samples == () and ls.last_accepted is False and ls.last_end_soc == end_soc


def _asked_at_close():
    ls, es = charged(LearnState(), typed(25.0), 14.2)
    ls, _ = obs(ls, es, dt(23, 0) + timedelta(hours=2))
    ls, _ = obs(ls, es, dt(23, 0) + timedelta(hours=9), closing=True)
    assert ls.asked and ls.asked_window_id == "w1"
    return ls, es


def test_an_answer_for_another_window_teaches_nothing():
    ls, es = _asked_at_close()
    at = dt(23, 0) + timedelta(hours=10)
    ls, _ = obs(ls, es, at, answer=Reading(52.0, at), answer_window="w0")
    assert ls.phase is LearnPhase.ENDED and ls.samples == ()


def test_an_answer_long_after_the_question_teaches_nothing():
    """Answered at lunchtime: the car may have been driven since."""
    ls, es = _asked_at_close()
    ls, _ = obs(ls, es, dt(23, 0) + timedelta(hours=11))
    assert ls.phase is LearnPhase.ENDED
    late = dt(23, 0) + timedelta(hours=12, minutes=1)
    ls, _ = obs(ls, es, late, answer=Reading(55.0, late))
    assert ls.phase is LearnPhase.IDLE and ls.samples == () and ls.last_at is None


def test_reset_forgets_everything():
    ls = LearnState(samples=(0.9, 0.91), last_at=dt(9, 0), last_end_soc=52.0)
    assert learn.reset(ls) == LearnState()
