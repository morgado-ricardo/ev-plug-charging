"""The learning machine: how much charge each kWh really buys, measured
from whole charges.

    efficiency = (end level - start level) / 100 x capacity / energy between

One charge, one sample. A charge starts when current flows from a known,
recent level (the estimate's starting reading, telemetry or typed in) and
ends once current has stopped for CHARGE_END_SETTLE_SECONDS. Its end level
is, in order:

- a telemetry reading taken after the charge started and within
  END_READING_MAX_AGE_SECONDS of the end (the latest one, preferring one
  taken once current stopped);
- or, when the charge started from a typed-in level and no telemetry
  reported its end, an answer to the end-of-charge question. That question
  is pushed once, when the window closes, and its answer counts only for
  that occurrence and within END_ANSWER_MAX_AGE_SECONDS; after that the
  charge is dropped unmeasured. A level typed into the number entity never
  counts: it may come after the car was driven.

    IDLE --current from a fresh level--> CHARGING --stopped 5 min--> ENDED
    ENDED --end level--> sample, IDLE
    ENDED --current again after a drive gap, telemetry too old, or the
            question unanswered too long--> IDLE
    ENDED --current again within the drive gap--> CHARGING (same charge)

Every measured charge also records what the estimate predicted for it, for
the deviation monitor (sensor "Estimate deviation"). estimate.py's
working_efficiency() turns the samples into the efficiency in use: the
prior until EFFICIENCY_MIN_SAMPLES charges, then their recent median,
derated, and never more than EFFICIENCY_MAX_GAIN x the prior.

Zero Home Assistant imports.
"""
from __future__ import annotations

from dataclasses import replace
from datetime import datetime
from typing import Optional

from . import estimate as est_mod
from .const import (
    CHARGE_END_SETTLE_SECONDS,
    DRIVE_GAP_MIN_SECONDS,
    EFFICIENCY_MAX_END_SOC,
    EFFICIENCY_MAX_PLAUSIBLE,
    EFFICIENCY_MIN_ENERGY_KWH,
    EFFICIENCY_MIN_PLAUSIBLE,
    EFFICIENCY_MIN_SOC_GAIN,
    EFFICIENCY_SAMPLE_WINDOW,
    END_ANSWER_MAX_AGE_SECONDS,
    END_READING_MAX_AGE_SECONDS,
    EVENT_END_SOC_REQUESTED,
    SOC_STALE_MAX_AGE_SECONDS,
)
from .models import EstimateState, Event, LearnPhase, LearnState, Reading


def _since(at: Optional[datetime], now: datetime) -> float:
    return (now - at).total_seconds() if at is not None else float("inf")


def _clear_charge(ls: LearnState) -> LearnState:
    return replace(
        ls,
        phase=LearnPhase.IDLE,
        start_soc=None,
        start_at=None,
        start_source=None,
        start_energy_kwh=0.0,
        last_current_at=None,
        end_energy_kwh=0.0,
        cand_soc=None,
        cand_at=None,
        cand_energy_kwh=0.0,
        asked=False,
        asked_at=None,
        asked_window_id=None,
    )


def _begin(ls: LearnState, es: EstimateState, now: datetime) -> LearnState:
    """Start measuring, if the estimate's starting reading is known and
    recent enough to describe the car as it was plugged in."""
    if es.start_soc is None or est_mod.is_stale(es, now, SOC_STALE_MAX_AGE_SECONDS):
        return _clear_charge(ls)
    return replace(
        _clear_charge(ls),
        phase=LearnPhase.CHARGING,
        start_soc=es.start_soc,
        start_at=es.start_at,
        start_source=es.start_source,
        start_energy_kwh=es.start_energy_kwh,
        last_current_at=now,
        end_energy_kwh=es.energy_kwh,
    )


def _note_telemetry(ls: LearnState, es: EstimateState) -> LearnState:
    """The estimate rebases on every newer reading, so its start point is
    the latest one: keep it as the candidate end level if it is telemetry
    taken after this charge started, and not too long after it ended."""
    if (
        es.start_source != "telemetry"
        or es.start_at is None
        or ls.start_at is None
        or es.start_at <= ls.start_at
        or (ls.cand_at is not None and es.start_at <= ls.cand_at)
    ):
        return ls
    if ls.last_current_at is not None and _since(ls.last_current_at, es.start_at) > END_READING_MAX_AGE_SECONDS:
        return ls
    return replace(ls, cand_soc=es.start_soc, cand_at=es.start_at, cand_energy_kwh=es.start_energy_kwh)


def _finish(
    ls: LearnState,
    *,
    end_soc: float,
    end_energy_kwh: float,
    end_source: str,
    now: datetime,
    efficiency: float,
    capacity_kwh: float,
) -> LearnState:
    """Measure the charge against its end level and go back to IDLE."""
    energy = end_energy_kwh - ls.start_energy_kwh
    if ls.start_soc is None or capacity_kwh <= 0 or energy < EFFICIENCY_MIN_ENERGY_KWH:
        return _clear_charge(ls)  # too little energy to say anything
    gained = end_soc - ls.start_soc
    implied = gained / 100.0 * capacity_kwh / energy
    predicted = min(100.0, ls.start_soc + energy * efficiency / capacity_kwh * 100.0)
    accepted = (
        gained >= EFFICIENCY_MIN_SOC_GAIN
        and end_soc < EFFICIENCY_MAX_END_SOC
        and EFFICIENCY_MIN_PLAUSIBLE <= implied <= EFFICIENCY_MAX_PLAUSIBLE
    )
    samples = ls.samples
    if accepted:
        samples = (samples + (round(implied, 4),))[-EFFICIENCY_SAMPLE_WINDOW * 2 :]
    return replace(
        _clear_charge(ls),
        samples=samples,
        last_at=now,
        last_start_soc=ls.start_soc,
        last_end_soc=float(end_soc),
        last_predicted_soc=round(predicted, 1),
        last_energy_kwh=round(energy, 3),
        last_efficiency_used=round(efficiency, 4),
        last_implied_efficiency=round(implied, 4),
        last_accepted=accepted,
        last_end_source=end_source,
    )


def _finish_with_candidate(ls: LearnState, now: datetime, efficiency: float, capacity_kwh: float) -> LearnState:
    if ls.cand_soc is None:
        return _clear_charge(ls)
    return _finish(
        ls,
        end_soc=ls.cand_soc,
        end_energy_kwh=ls.cand_energy_kwh,
        end_source="telemetry",
        now=now,
        efficiency=efficiency,
        capacity_kwh=capacity_kwh,
    )


def observe(
    ls: LearnState,
    *,
    now: datetime,
    es: EstimateState,
    charging_active: bool,
    end_answer: Optional[Reading],
    efficiency: float,
    end_answer_window_id: Optional[str] = None,
    capacity_kwh: float,
    window_closing: bool,
    estimate: Optional[float],
    window_id: Optional[str],
) -> tuple[LearnState, list[Event]]:
    events: list[Event] = []
    fin = {"now": now, "efficiency": efficiency, "capacity_kwh": capacity_kwh}

    # ---- current ---------------------------------------------------------
    if charging_active:
        if ls.phase is LearnPhase.CHARGING:
            ls = replace(ls, last_current_at=now, end_energy_kwh=es.energy_kwh)
        elif ls.phase is LearnPhase.ENDED and _since(ls.last_current_at, now) < DRIVE_GAP_MIN_SECONDS:
            # Back within the drive gap: still the same charge.
            ls = replace(ls, phase=LearnPhase.CHARGING, last_current_at=now, end_energy_kwh=es.energy_kwh)
        else:
            if ls.phase is LearnPhase.ENDED:
                ls = _finish_with_candidate(ls, **fin)
            ls = _begin(ls, es, now)
    elif ls.phase is LearnPhase.CHARGING and _since(ls.last_current_at, now) >= CHARGE_END_SETTLE_SECONDS:
        ls = replace(ls, phase=LearnPhase.ENDED)

    if ls.phase is LearnPhase.IDLE:
        return ls, events

    ls = _note_telemetry(ls, es)

    # ---- the end level -----------------------------------------------------
    if ls.phase is LearnPhase.ENDED:
        if ls.cand_at is not None and ls.cand_at >= ls.last_current_at:
            # Telemetry taken once current had stopped: the charge's end.
            return _finish_with_candidate(ls, **fin), events
        if ls.asked and _since(ls.asked_at, now) > END_ANSWER_MAX_AGE_SECONDS:
            return _clear_charge(ls), events  # unanswered in time: the car may have moved
        if (
            end_answer is not None
            and ls.start_source == "manual"
            and ls.asked
            and end_answer_window_id == ls.asked_window_id
            and _since(ls.asked_at, end_answer.at) <= END_ANSWER_MAX_AGE_SECONDS
        ):
            return (
                _finish(
                    ls,
                    end_soc=end_answer.soc,
                    end_energy_kwh=ls.end_energy_kwh,
                    end_source="manual",
                    **fin,
                ),
                events,
            )
        if ls.start_source == "telemetry" and _since(ls.last_current_at, now) > END_READING_MAX_AGE_SECONDS:
            return _finish_with_candidate(ls, **fin), events

    # ---- the question ------------------------------------------------------
    if window_closing and ls.start_source == "manual" and ls.cand_soc is None and not ls.asked:
        ls = replace(ls, asked=True, asked_at=now, asked_window_id=window_id)
        events.append(
            Event(
                EVENT_END_SOC_REQUESTED,
                {
                    "projected_soc": estimate,
                    "start_soc": ls.start_soc,
                    "start_at": ls.start_at.isoformat() if ls.start_at else None,
                    "energy_kwh": round(ls.end_energy_kwh - ls.start_energy_kwh, 3),
                    "window_id": window_id,
                },
            )
        )
    return ls, events


def reset(ls: LearnState) -> LearnState:
    """Forget everything learned (the reset button): back to the prior."""
    return LearnState()
