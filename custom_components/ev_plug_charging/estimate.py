"""The estimate machine: what the battery is at, from a starting point plus
the energy our plug has measured since.

    estimate = start_soc + (energy since the start point) x efficiency / capacity

- The starting point is the newest TRUSTED reading: telemetry whose own
  timestamp is newer than the current start point, or a person's answer.
  Every such reading replaces it; nothing else does. A re-delivered stale
  value (source.derive_freshness keeps its old timestamp) never moves it.
- Energy is the plug's own meter when it has one, else its power integrated
  over time. Either way it is OUR plug's measurement, so it keeps counting
  through a telemetry blackout and across a restart (the meter is
  cumulative), and a car that stops drawing simply stops the estimate.
- It never moves backwards without a newer reading, and it carries over
  between nights: the next window starts from where the last charge ended.

Efficiency self-calibrates from pairs of telemetry readings taken in the
same occurrence, at least EFFICIENCY_MIN_SOC_GAIN points and
EFFICIENCY_MIN_ENERGY_KWH apart. One pair, one sample.

Zero Home Assistant imports.
"""
from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timedelta
from statistics import median
from typing import Optional

from .const import (
    DRIVE_GAP_MIN_SECONDS,
    EFFICIENCY_DERATE,
    EFFICIENCY_MAX_GAIN,
    EFFICIENCY_MAX_PLAUSIBLE,
    EFFICIENCY_MIN_ENERGY_KWH,
    EFFICIENCY_MIN_PLAUSIBLE,
    EFFICIENCY_MIN_SAMPLES,
    EFFICIENCY_MIN_SOC_GAIN,
    EFFICIENCY_SAMPLE_WINDOW,
)
from .models import EstimateState, Reading

TRAIL_SPACING = timedelta(seconds=60)
TRAIL_SPAN = timedelta(hours=6)
MAX_INTEGRATION_GAP_S = 300.0  # don't integrate power across a longer gap
MAX_METER_JUMP_KWH = 5.0  # a bigger single-tick jump is a replaced/reset meter


def working_efficiency(samples: tuple[float, ...], prior: float) -> float:
    """The prior until EFFICIENCY_MIN_SAMPLES samples agree; then their recent
    median, derated, and never more than EFFICIENCY_MAX_GAIN x the prior.
    Downwards is unbounded: a lower efficiency makes the estimate rise more
    slowly, which can only make a charge run longer, never stop short."""
    if len(samples) < EFFICIENCY_MIN_SAMPLES:
        return prior
    learned = median(samples[-EFFICIENCY_SAMPLE_WINDOW:]) * EFFICIENCY_DERATE
    return min(learned, prior * EFFICIENCY_MAX_GAIN)


def accumulate(
    es: EstimateState,
    now: datetime,
    meter_kwh: Optional[float],
    power_w: Optional[float],
    dt_s: float,
) -> EstimateState:
    """Advance the energy accumulator by what the plug measured since the
    last tick."""
    delta = 0.0
    last_meter = es.last_meter_kwh
    if meter_kwh is not None:
        if last_meter is not None:
            step = meter_kwh - last_meter
            delta = step if 0.0 <= step <= MAX_METER_JUMP_KWH else 0.0
        last_meter = meter_kwh
    elif last_meter is None and power_w is not None and power_w > 0 and dt_s > 0:
        # No meter at all: integrate power. (A meter that is configured but
        # briefly unavailable adds nothing here -- its next value catches up.)
        delta = power_w * min(dt_s, MAX_INTEGRATION_GAP_S) / 3_600_000.0
    energy = es.energy_kwh + delta
    trail = es.trail
    if not trail or now - trail[-1][0] >= TRAIL_SPACING:
        trail = tuple(p for p in trail if now - p[0] <= TRAIL_SPAN) + ((now, energy),)
    return replace(es, energy_kwh=energy, last_meter_kwh=last_meter, trail=trail)


def energy_at(es: EstimateState, at: datetime) -> float:
    """The accumulator's value at `at`, interpolated from the trail, so a
    reading that describes 20 minutes ago is matched with the energy of 20
    minutes ago, not of now."""
    trail = es.trail
    if not trail or at >= trail[-1][0]:
        return es.energy_kwh
    if at <= trail[0][0]:
        return trail[0][1]
    for (t0, e0), (t1, e1) in zip(trail, trail[1:]):
        if t0 <= at <= t1:
            span = (t1 - t0).total_seconds()
            return e0 if span <= 0 else e0 + (e1 - e0) * (at - t0).total_seconds() / span
    return es.energy_kwh


def note_current(es: EstimateState, now: datetime, flowing: bool) -> EstimateState:
    """Record a tick of current. When it resumes after a pause long enough
    to have driven, the pause's start becomes the drive boundary; a charge
    that simply keeps running, across the window opening or not, moves
    nothing."""
    if not flowing:
        return es
    if es.last_charge_at is not None and (now - es.last_charge_at).total_seconds() >= DRIVE_GAP_MIN_SECONDS:
        es = replace(es, drive_gap_after=es.last_charge_at)
    return replace(es, last_charge_at=now)


def drive_boundary(es: EstimateState, now: datetime) -> Optional[datetime]:
    """The latest moment after which the car may have been driven unseen:
    the start of the pause in progress, if it is already long enough, else
    the start of the last long pause."""
    if es.last_charge_at is not None and (now - es.last_charge_at).total_seconds() >= DRIVE_GAP_MIN_SECONDS:
        return es.last_charge_at
    return es.drive_gap_after


def is_stale(es: EstimateState, now: datetime, max_age_s: float) -> bool:
    """The starting reading may not know about driving since: it was taken
    before a pause in charging long enough to drive, or it is older than
    max_age_s. A level typed in on getting home is neither, whenever it is
    typed."""
    if es.start_at is None:
        return True
    boundary = drive_boundary(es, now)
    if boundary is not None and es.start_at < boundary:
        return True
    return (now - es.start_at).total_seconds() > max_age_s


def take_reading(
    es: EstimateState,
    now: datetime,
    telemetry: Optional[Reading],
    manual: Optional[Reading],
    capacity_kwh: float,
) -> tuple[EstimateState, bool]:
    """Rebase on the newest trusted reading, if one is newer than the start
    point. Returns (state, rebased)."""
    best: Optional[tuple[Reading, str]] = None
    for reading, source in ((telemetry, "telemetry"), (manual, "manual")):
        if reading is None:
            continue
        at = min(reading.at, now)
        if es.start_at is not None:
            # A person's answer dated at the same instant as telemetry wins.
            tie_wins = source == "manual" and es.start_source != "manual"
            if at < es.start_at or (at == es.start_at and not tie_wins):
                continue
        if best is None or at > best[0].at:
            best = (Reading(reading.soc, at), source)
    if best is None:
        return es, False
    reading, source = best
    at_energy = energy_at(es, reading.at)
    es = replace(
        es,
        start_soc=float(reading.soc),
        start_at=reading.at,
        start_source=source,
        start_energy_kwh=at_energy,
    )
    return _calibrate(es, reading, source, at_energy, capacity_kwh), True


def _calibrate(
    es: EstimateState, reading: Reading, source: str, at_energy: float, capacity_kwh: float
) -> EstimateState:
    if source != "telemetry":
        return replace(es, calib_soc=None, calib_energy_kwh=None)
    if es.calib_soc is None or es.calib_energy_kwh is None:
        return replace(es, calib_soc=reading.soc, calib_energy_kwh=at_energy)
    gained = reading.soc - es.calib_soc
    energy = at_energy - es.calib_energy_kwh
    if gained < 0:
        return replace(es, calib_soc=reading.soc, calib_energy_kwh=at_energy)
    if gained < EFFICIENCY_MIN_SOC_GAIN or energy < EFFICIENCY_MIN_ENERGY_KWH:
        return es  # keep the earlier end of the pair; wait for a wider gap
    sample = gained / 100.0 * capacity_kwh / energy
    samples = es.efficiency_samples
    if EFFICIENCY_MIN_PLAUSIBLE <= sample <= EFFICIENCY_MAX_PLAUSIBLE:
        samples = (samples + (round(sample, 4),))[-EFFICIENCY_SAMPLE_WINDOW * 2 :]
    return replace(es, efficiency_samples=samples, calib_soc=reading.soc, calib_energy_kwh=at_energy)


def clear_calibration(es: EstimateState) -> EstimateState:
    return replace(es, calib_soc=None, calib_energy_kwh=None)


def value(es: EstimateState, efficiency: float, capacity_kwh: float) -> Optional[float]:
    if es.start_soc is None or capacity_kwh <= 0:
        return None
    added = max(0.0, es.energy_kwh - es.start_energy_kwh) * efficiency / capacity_kwh * 100.0
    return min(100.0, es.start_soc + added)
