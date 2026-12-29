"""Versioned codec for `CoreState`, the whole of what persists across a Home
Assistant restart. The coordinator wraps to_dict/from_dict with
homeassistant.helpers.storage.Store; this module has zero HA imports and is
unit-tested as plain JSON round-tripping.

Schema 2 is the machines' state. A schema-1 dict (the old SessionState)
is migrated: the last reading becomes the estimate's starting point, and the
12V history carries over. Everything else in it was per-session bookkeeping
that the new machines rebuild on their own; its efficiency samples are
dropped (see _learn).
"""
from __future__ import annotations

from dataclasses import fields, replace
from datetime import datetime
from enum import Enum
from typing import Any, Optional

from .models import (
    ChargeSource,
    Reading,
    CoreState,
    EstimateState,
    LearnPhase,
    LearnState,
    Override,
    PlugAction,
    PlugObserved,
    PlugState,
    Result,
    WindowState,
)

SCHEMA = 2


def _enc(value: Any) -> Any:
    if isinstance(value, datetime):
        return value.isoformat()
    if isinstance(value, Enum):
        return value.value
    if isinstance(value, tuple):
        return [_enc(v) for v in value]
    return value


def _dt(value: Any) -> Optional[datetime]:
    if not value:
        return None
    try:
        return datetime.fromisoformat(value)
    except (TypeError, ValueError):
        return None


def _enum(cls, value: Any, default):
    try:
        return cls(value) if value is not None else default
    except ValueError:
        return default


def _flat(obj) -> dict[str, Any]:
    return {f.name: _enc(getattr(obj, f.name)) for f in fields(obj)}


def to_dict(state: CoreState) -> dict[str, Any]:
    return {
        "schema": SCHEMA,
        "window": _flat(state.window),
        "estimate": _flat(state.estimate),
        "plug": _flat(state.plug),
        "learn": _flat(state.learn),
        "last_tick_at": _enc(state.last_tick_at),
        "ha_started_at": _enc(state.ha_started_at),
        "last_daily_wakeup_at": _enc(state.last_daily_wakeup_at),
        "charge_completed_at": _enc(state.charge_completed_at),
        "last_charge_source": state.last_charge_source.value,
        "last_telemetry": (
            [state.last_telemetry.soc, state.last_telemetry.at.isoformat()]
            if state.last_telemetry
            else None
        ),
        "aux_battery_samples": [list(s) for s in state.aux_battery_samples],
        "aux_battery_low_since": _enc(state.aux_battery_low_since),
        "aux_battery_low_notified": state.aux_battery_low_notified,
        "aux_battery_critical_notified": state.aux_battery_critical_notified,
        "source_login_expired": state.source_login_expired,
    }


def _window(d: dict[str, Any]) -> WindowState:
    w = WindowState()
    return WindowState(
        occurrence=_dt(d.get("occurrence")),
        closed=bool(d.get("closed", w.closed)),
        result=_enum(Result, d.get("result"), w.result),
        done_reason=d.get("done_reason"),
        done_at=_dt(d.get("done_at")),
        done_soc=_num(d.get("done_soc")),
        recheck_at=_dt(d.get("recheck_at")),
        override=_enum(Override, d.get("override"), w.override),
        started_notified=bool(d.get("started_notified", False)),
        not_started_notified=bool(d.get("not_started_notified", False)),
        evse_no_power_notified=bool(d.get("evse_no_power_notified", False)),
        complete_claimed=bool(d.get("complete_claimed", False)),
        saw_power=bool(d.get("saw_power", False)),
        charge_started_at=_dt(d.get("charge_started_at")),
        charging_since=_dt(d.get("charging_since")),
        energy_at_open=float(d.get("energy_at_open", 0.0)),
    )


def _estimate(d: dict[str, Any]) -> EstimateState:
    trail = []
    for item in d.get("trail") or []:
        at = _dt(item[0]) if isinstance(item, (list, tuple)) and len(item) == 2 else None
        if at is not None:
            trail.append((at, float(item[1])))
    return EstimateState(
        start_soc=d.get("start_soc"),
        start_at=_dt(d.get("start_at")),
        start_source=d.get("start_source"),
        start_energy_kwh=float(d.get("start_energy_kwh", 0.0)),
        energy_kwh=float(d.get("energy_kwh", 0.0)),
        last_meter_kwh=d.get("last_meter_kwh"),
        trail=tuple(trail),
        last_charge_at=_dt(d.get("last_charge_at")),
        drive_gap_after=_dt(d.get("drive_gap_after")),
    )


def _num(value: Any) -> Optional[float]:
    try:
        return float(value) if value is not None else None
    except (TypeError, ValueError):
        return None


def _learn(d: dict[str, Any]) -> LearnState:
    """LearnState from its dict. State saved before learn.py existed has
    none, and its old per-window samples are deliberately dropped: that
    calibration rejected everything above 0.95, so its samples ran low and
    would hold an upgraded install below the new starting efficiency."""
    raw = d.get("samples") or []
    return LearnState(
        phase=_enum(LearnPhase, d.get("phase"), LearnPhase.IDLE),
        start_soc=_num(d.get("start_soc")),
        start_at=_dt(d.get("start_at")),
        start_source=d.get("start_source"),
        start_energy_kwh=float(d.get("start_energy_kwh", 0.0)),
        last_current_at=_dt(d.get("last_current_at")),
        end_energy_kwh=float(d.get("end_energy_kwh", 0.0)),
        cand_soc=_num(d.get("cand_soc")),
        cand_at=_dt(d.get("cand_at")),
        cand_energy_kwh=float(d.get("cand_energy_kwh", 0.0)),
        asked=bool(d.get("asked", False)),
        asked_at=_dt(d.get("asked_at")),
        asked_window_id=d.get("asked_window_id"),
        samples=tuple(float(x) for x in raw),
        last_at=_dt(d.get("last_at")),
        last_start_soc=_num(d.get("last_start_soc")),
        last_end_soc=_num(d.get("last_end_soc")),
        last_predicted_soc=_num(d.get("last_predicted_soc")),
        last_energy_kwh=_num(d.get("last_energy_kwh")),
        last_efficiency_used=_num(d.get("last_efficiency_used")),
        last_implied_efficiency=_num(d.get("last_implied_efficiency")),
        last_accepted=d.get("last_accepted"),
        last_end_source=d.get("last_end_source"),
    )


def _plug(d: dict[str, Any]) -> PlugState:
    return PlugState(
        # Always start unobserved: whatever the switch said before the restart
        # is not an edge against whatever it says after.
        observed=PlugObserved.UNKNOWN,
        last_command=_enum(PlugAction, d.get("last_command"), None),
        last_command_at=_dt(d.get("last_command_at")),
        owned=bool(d.get("owned", False)),
        no_power_since=_dt(d.get("no_power_since")),
        stall_stage=int(d.get("stall_stage", 0)),
        cycle_off_until=_dt(d.get("cycle_off_until")),
        overheat_latched=bool(d.get("overheat_latched", False)),
        bypass_since=_dt(d.get("bypass_since")),
        bypass_notified=bool(d.get("bypass_notified", False)),
    )


def _reading(value: Any) -> Optional[Reading]:
    if not isinstance(value, (list, tuple)) or len(value) != 2 or value[0] is None:
        return None
    at = _dt(value[1])
    return Reading(float(value[0]), at) if at is not None else None


def _aux(data: dict[str, Any]) -> dict[str, Any]:
    return dict(
        aux_battery_samples=tuple(
            (str(day), float(value)) for day, value in data.get("aux_battery_samples", [])
        ),
        aux_battery_low_since=_dt(data.get("aux_battery_low_since")),
        aux_battery_low_notified=bool(data.get("aux_battery_low_notified", False)),
        aux_battery_critical_notified=bool(data.get("aux_battery_critical_notified", False)),
    )


def _from_schema_1(data: dict[str, Any]) -> CoreState:
    """The old SessionState. Its efficiency samples are not carried over
    (see _learn)."""
    soc = data.get("manual_soc") if data.get("manual_soc_at") else None
    soc_at = _dt(data.get("manual_soc_at"))
    tele_at = _dt(data.get("prev_soc_changed_at"))
    source = "manual"
    if data.get("prev_soc") is not None and tele_at is not None and (soc_at is None or tele_at >= soc_at):
        soc, soc_at, source = data["prev_soc"], tele_at, "telemetry"
    completed_at = _dt(data.get("charge_completed_at"))
    estimate = EstimateState(last_charge_at=completed_at)
    if soc is not None and soc_at is not None:
        estimate = EstimateState(
            start_soc=float(soc),
            start_at=soc_at,
            start_source=source,
            last_charge_at=completed_at,
        )
    return CoreState(
        estimate=estimate,
        plug=PlugState(overheat_latched=bool(data.get("overheat_latched", False))),
        last_daily_wakeup_at=_dt(data.get("last_daily_wakeup_at")),
        charge_completed_at=_dt(data.get("charge_completed_at")),
        last_charge_source=_enum(ChargeSource, data.get("last_charge_source"), ChargeSource.NONE),
        last_telemetry=_reading([data.get("prev_soc"), data.get("prev_soc_changed_at")]),
        **_aux(data),
    )


def from_dict(data: dict[str, Any] | None) -> CoreState:
    """A plain dict (as produced by to_dict, an older schema, or missing or
    corrupt) -> CoreState. Missing fields fall back to the defaults."""
    if not data:
        return CoreState()
    if data.get("schema") != SCHEMA:
        return _from_schema_1(data)
    estimate = _estimate(data.get("estimate") or {})
    if estimate.last_charge_at is None:
        # Saved before last_charge_at existed: the last completed charge is
        # the best stand-in for when current last flowed.
        estimate = replace(estimate, last_charge_at=_dt(data.get("charge_completed_at")))
    return CoreState(
        window=_window(data.get("window") or {}),
        estimate=estimate,
        plug=_plug(data.get("plug") or {}),
        learn=_learn(data.get("learn") or {}),
        last_tick_at=_dt(data.get("last_tick_at")),
        ha_started_at=_dt(data.get("ha_started_at")),
        last_daily_wakeup_at=_dt(data.get("last_daily_wakeup_at")),
        charge_completed_at=_dt(data.get("charge_completed_at")),
        last_charge_source=_enum(ChargeSource, data.get("last_charge_source"), ChargeSource.NONE),
        last_telemetry=_reading(data.get("last_telemetry")),
        source_login_expired=bool(data.get("source_login_expired", False)),
        **_aux(data),
    )
