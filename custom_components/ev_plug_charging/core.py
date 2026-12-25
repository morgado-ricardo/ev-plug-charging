"""step(): one tick of the integration, as a pure function.

    step(state, inputs) -> (state, Decision)

It advances the four machines and then asks one question: what should the
plug be? The answer is a short ladder, first match wins:

  1. overheating                     -> off (and the master switch goes off)
  2. master switch off               -> leave it alone (observe only)
  3. Smart, estimate below min SoC   -> on, window or not
  4. inside the window:
       a person switched it this occurrence -> leave it as they set it
       the occurrence is done              -> off
       power-cycling a stalled charge      -> off for STALL_OFF_SECONDS
       Smart, no estimate at all           -> leave it, ask for the SoC
       Smart, estimate at/over target      -> off; the occurrence is done
       otherwise                           -> on
  5. outside the window: off if we switched it on, else leave it alone

Notifications come only from transitions of the machines (an occurrence
becoming done, a stall giving up, the window closing on a running charge),
each at most once per charge.

A done occurrence is reopened (window.reopen) by exactly these, and only
inside the window:

  - telemetry taken after it was done, REOPEN_MIN_DROP_SOC or more below the
    level it was done at (and, in Smart, below target): the car was driven;
  - Smart: a person's answer that puts the estimate below target;
  - Smart: a person switching the plug on while the estimate is below target;
  - the "Re-evaluate charge" button, which also hands back a plug a person
    switched.

Zero Home Assistant imports.
"""
from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timedelta
from typing import Optional

from . import estimate as est_mod
from . import learn as learn_mod
from . import plug as plug_mod
from . import window as win_mod
from .const import (
    BYPASS_DEBOUNCE_SECONDS,
    CHARGE_STARTED_NOTIFY_DELAY_SECONDS,
    ESTIMATE_GAIN_ERROR,
    EVENT_BYPASS_DETECTED,
    EVENT_CHARGE_COMPLETE,
    EVENT_CHARGE_NOT_STARTED,
    EVENT_CHARGE_STALLED,
    EVENT_CHARGE_STARTED,
    EVENT_EVSE_NO_POWER,
    EVENT_OVERHEAT_CUTOFF,
    EVENT_REFRESH_ATTEMPTED,
    EVENT_WINDOW_SHORTFALL,
    EVSE_NO_POWER_DWELL_SECONDS,
    OVERHEAT_HYSTERESIS_C,
    REOPEN_MIN_DROP_SOC,
    STALL_FIRST_SECONDS,
    STALL_GIVE_UP_SECONDS,
    STALL_MAX_CYCLES,
    STALL_OFF_SECONDS,
    STALL_RETRY_SECONDS,
    SOC_STALE_MAX_AGE_SECONDS,
    WINDOW_START_GRACE_SECONDS,
)
from .models import (
    ChargeMode,
    ChargeSource,
    ChargingStatus,
    CoreState,
    Decision,
    Event,
    Inputs,
    Override,
    PlugAction,
    PlugObserved,
    Result,
)


def _held(since: Optional[datetime], now: datetime) -> float:
    return (now - since).total_seconds() if since is not None else 0.0


def _r(value: Optional[float]) -> Optional[float]:
    return round(value, 1) if value is not None else None


def step(state: CoreState, inp: Inputs) -> tuple[CoreState, Decision]:
    events: list[Event] = []
    # Time never runs backwards: a poll whose clock was read before a slow
    # fetch must not be evaluated as if it were earlier than the last tick.
    now = inp.now
    if state.last_tick_at is not None and now < state.last_tick_at:
        now = state.last_tick_at
    dt_s = _held(state.last_tick_at, now)
    ha_started_at = now if inp.ha_start_edge or state.ha_started_at is None else state.ha_started_at

    # ---- estimate: energy first, then any newer reading -------------------
    es = est_mod.accumulate(state.estimate, now, inp.energy_meter_kwh, inp.plug_power_w, dt_s)

    # ---- window -------------------------------------------------------------
    open_at, in_window = win_mod.locate(
        now, inp.window_start, inp.window_end, inp.window_open_edge, inp.window_close_edge
    )
    ws, opened, closing = win_mod.advance(state.window, open_at, in_window, es.energy_kwh)
    ps = state.plug
    if opened:
        ps = plug_mod.clear_stall(ps)

    es, rebased = est_mod.take_reading(es, now, inp.telemetry, inp.manual)
    estimate = est_mod.value(es, inp.efficiency, inp.capacity_kwh)
    smart = inp.mode is ChargeMode.SMART
    at_target = smart and estimate is not None and estimate >= inp.target_soc
    below_target = smart and estimate is not None and estimate < inp.target_soc

    # ---- plug observation -----------------------------------------------------
    ps, person_edge = plug_mod.observe(ps, inp.plug, now)
    power = inp.plug_power_w
    charging_active = power is not None and power > inp.power_threshold_w
    plug_on = inp.plug is PlugObserved.ON

    # ---- reopening a done occurrence ----------------------------------------
    if in_window and ws.result is Result.DONE:
        driven = win_mod.dropped_since_done(ws, es.start_soc, es.start_at, REOPEN_MIN_DROP_SOC)
        # An answer counts when it arrives: one about the charge's start is
        # dated back to it (prompt.confirm_reading_at).
        told = rebased and es.start_source == "manual"
        if (below_target and (driven or told)) or (not smart and driven):
            ws, ps = win_mod.reopen(ws), plug_mod.clear_stall(ps)

    if in_window and inp.reevaluate:
        running = charging_active and ws.result is not Result.DONE and ws.override is Override.NONE
        if at_target or not running:  # a charge already under control just carries on
            announced = charging_active and ws.started_notified
            ws = replace(
                win_mod.reopen(ws),
                override=Override.NONE,
                started_notified=announced,
                not_started_notified=False,
                recheck_at=now,
            )
            ps = replace(plug_mod.clear_stall(ps), owned=plug_on)

    if below_target and ws.recheck_at is not None:
        ws = replace(ws, recheck_at=None)  # answered: from here target means target

    # A person switching the plug inside the window wins for the occurrence.
    if in_window and person_edge is PlugObserved.OFF:
        ws = replace(ws, override=Override.OFF)
    elif in_window and person_edge is PlugObserved.ON:
        # Below target, on is what they and we want: we manage it, so it stops
        # at target and at the window close.
        we_want_off = not below_target and (ws.result is Result.DONE or at_target or ws.override is Override.OFF)
        if we_want_off:
            ws = replace(ws, override=Override.ON)
        else:
            if ws.result is Result.DONE:
                ws, ps = win_mod.reopen(ws), plug_mod.clear_stall(ps)
            ws = replace(ws, override=Override.NONE)
            ps = replace(ps, owned=True)

    if in_window and charging_active:
        ws = replace(
            ws,
            saw_power=True,
            result=Result.CHARGING if ws.result is Result.PENDING else ws.result,
            charge_started_at=ws.charge_started_at or now,
            charging_since=ws.charging_since or now,
        )
    elif not charging_active:
        ws = replace(ws, charging_since=None)
    es = est_mod.note_current(es, now, charging_active)

    def done(reason: str, event: Optional[str] = None, **data) -> None:
        nonlocal ws
        if ws.result is Result.DONE:
            return
        level = estimate
        if level is not None and reason in ("car_finished", "stalled"):
            level -= ESTIMATE_GAIN_ERROR * (level - es.start_soc)
        ws = win_mod.mark_done(ws, reason, now, level)
        if event == EVENT_CHARGE_COMPLETE and ws.complete_claimed:
            event = None  # an automation owns this push (mark_completion_notified)
        if event is not None:
            events.append(
                Event(
                    event,
                    {
                        "reason": reason,
                        "projected_soc": _r(estimate),
                        "target_soc": inp.target_soc,
                        "energy_kwh": round(es.energy_kwh - ws.energy_at_open, 3),
                        "source_unreachable": not inp.source_reachable,
                        **data,
                    },
                )
            )

    # ---- the ladder -------------------------------------------------------
    want: Optional[PlugAction] = None
    force_disable = False
    overheat_latched = ps.overheat_latched
    temp = inp.plug_temp_c
    if overheat_latched and (temp is None or temp <= inp.temp_limit_c - OVERHEAT_HYSTERESIS_C):
        overheat_latched = False
    if (
        not overheat_latched
        and inp.overheat_protection
        and temp is not None
        and temp >= inp.temp_limit_c
        and plug_on
        and charging_active
    ):
        overheat_latched = True
        force_disable = True
        events.append(Event(EVENT_OVERHEAT_CUTOFF, {"temp_c": temp, "limit_c": inp.temp_limit_c}))
    ps = replace(ps, overheat_latched=overheat_latched)

    if overheat_latched:
        reason, want = "overheat", PlugAction.OFF
    elif not inp.enabled:
        reason = "disabled"
    elif smart and estimate is not None and estimate < inp.min_soc_override and ws.override is not Override.OFF:
        reason, want = "emergency_low_soc", PlugAction.ON
    elif in_window:
        reason, want = _in_window(inp, ws, ps, estimate, at_target, now, es)
        if reason == "waiting_for_soc":
            grace_over = _held(ha_started_at, now) >= WINDOW_START_GRACE_SECONDS
            if grace_over and not ws.not_started_notified:
                ws = replace(ws, not_started_notified=True)
                events.append(
                    Event(
                        EVENT_CHARGE_NOT_STARTED,
                        {"reason": "no_reading", "target_soc": inp.target_soc,
                         "window_id": win_mod.occurrence_id(ws.occurrence)},
                    )
                )
        elif reason == "at_target_unconfirmed":
            # The one push that is not about a charge starting: without it a
            # night would be skipped in silence. A live car reports soon
            # after the window opens; give it the same grace as a missing
            # reading before saying anything.
            settled = (
                ws.recheck_at is not None
                or _held(ws.occurrence, now) >= WINDOW_START_GRACE_SECONDS
            )
            if settled and not ws.not_started_notified:
                ws = replace(ws, not_started_notified=True)
                events.append(
                    Event(
                        EVENT_CHARGE_NOT_STARTED,
                        {
                            "reason": "estimate_stale",
                            "last_soc": _r(estimate),
                            "last_soc_at": es.start_at.isoformat() if es.start_at else None,
                            "target_soc": inp.target_soc,
                            "window_id": win_mod.occurrence_id(ws.occurrence),
                        },
                    )
                )
        elif reason == "target_reached":
            if ws.saw_power:
                done("target_reached", EVENT_CHARGE_COMPLETE, confirmed=es.start_source == "telemetry")
            else:
                done("at_target")
                reason = "at_target"
        elif want is PlugAction.ON:
            # The car not drawing while we want it charging.
            reason, want, ws, ps, finish = _supervise_current(
                inp, ws, ps, reason, want, plug_on, charging_active, events, now
            )
            if finish is not None:
                finish_reason, finish_event, finish_data = finish
                done(finish_reason, finish_event, **finish_data)
    else:
        if closing:
            if ws.result is not Result.DONE:
                if plug_on and (ws.saw_power or ps.owned):
                    done(
                        "window_closed",
                        EVENT_WINDOW_SHORTFALL,
                        mode=inp.mode.value,
                        shortfall=_r(inp.target_soc - estimate) if smart and estimate is not None else None,
                    )
                else:
                    done("window_closed")
            ws = replace(ws, closed=True)
        if plug_on and ps.owned:
            reason, want = ("window_close" if closing else "outside_window_we_own_it"), PlugAction.OFF
        elif plug_on:
            reason = "outside_window_not_ours"
        else:
            reason = "outside_window"

    # ---- one-per-occurrence pushes from transitions --------------------------
    if (
        in_window
        and ws.charging_since is not None
        and not ws.started_notified
        and _held(ws.charging_since, now) >= CHARGE_STARTED_NOTIFY_DELAY_SECONDS
    ):
        # The one push about a charge starting. If the reading it started
        # from may not know about driving since, it asks for the level too.
        stale = smart and est_mod.is_stale(es, now, SOC_STALE_MAX_AGE_SECONDS)
        ws = replace(ws, started_notified=True)
        events.append(
            Event(
                EVENT_CHARGE_STARTED,
                {
                    "projected_soc": _r(estimate),
                    "target_soc": inp.target_soc,
                    "mode": inp.mode.value,
                    "stale": stale,
                    "last_soc": _r(estimate),
                    "last_soc_at": es.start_at.isoformat() if es.start_at else None,
                    "window_id": win_mod.occurrence_id(ws.occurrence),
                },
            )
        )

    # Bypass: the car reports charging but our plug carries nothing.
    bypass_now = inp.car_charging and inp.source_reachable and not charging_active
    bypass_since = (ps.bypass_since or now) if bypass_now else None
    bypass = bypass_now and _held(bypass_since, now) >= BYPASS_DEBOUNCE_SECONDS
    ps = replace(ps, bypass_since=bypass_since)
    if bypass and not ps.bypass_notified:
        ps = replace(ps, bypass_notified=True)
        events.append(Event(EVENT_BYPASS_DETECTED, {}))
    elif not bypass_now:
        ps = replace(ps, bypass_notified=False)

    # Daily wakeup (opt-in): one refresh request per day at the set time.
    request_refresh = False
    last_wakeup = state.last_daily_wakeup_at
    if inp.daily_wakeup_enabled and inp.source_supports_refresh:
        scheduled = datetime.combine(now.date(), inp.daily_wakeup_time, tzinfo=now.tzinfo)
        if now >= scheduled and (last_wakeup is None or last_wakeup < scheduled):
            request_refresh = True
            last_wakeup = now
            events.append(Event(EVENT_REFRESH_ATTEMPTED, {"trigger": "daily"}))

    # ---- learn: measure whole charges for efficiency ----------------------
    ls, learn_events = learn_mod.observe(
        state.learn,
        now=now,
        es=es,
        charging_active=charging_active,
        end_answer=inp.end_answer,
        end_answer_window_id=inp.end_answer_window_id,
        efficiency=inp.efficiency,
        capacity_kwh=inp.capacity_kwh,
        window_closing=closing,
        estimate=_r(estimate),
        window_id=win_mod.occurrence_id(ws.occurrence),
    )
    events.extend(learn_events)

    # ---- act ------------------------------------------------------------------
    ps, action = plug_mod.command(ps, want, now)

    charge_source = (
        ChargeSource.PLUG
        if charging_active
        else ChargeSource.BYPASS
        if bypass
        else ChargeSource.PLUG_IDLE
        if plug_on
        else ChargeSource.NONE
    )
    charge_completed_at = state.charge_completed_at
    if ws.result is Result.DONE and ws.done_at == now and ws.saw_power:
        charge_completed_at = now
    last_charge_source = state.last_charge_source
    if charge_source in (ChargeSource.PLUG, ChargeSource.BYPASS):
        last_charge_source = charge_source

    silence_from = max(filter(None, (es.start_at, ws.charging_since)), default=None)
    silence = _held(silence_from, now) / 60.0 if inp.source_reports_live else 0.0
    soc_stale = inp.source_reports_live and charging_active and silence > inp.expected_gap_min

    new_state = replace(
        state,
        window=ws,
        estimate=es,
        plug=ps,
        learn=ls,
        last_tick_at=now,
        ha_started_at=ha_started_at,
        last_daily_wakeup_at=last_wakeup,
        charge_completed_at=charge_completed_at,
        last_charge_source=last_charge_source,
        last_telemetry=inp.telemetry or state.last_telemetry,
    )
    status = charging_status(
        reason=reason,
        plug_on=plug_on,
        action=action,
        charging_active=charging_active,
        bypass=bypass,
        plugged=inp.plugged,
        ws=ws,
        mode=inp.mode,
    )
    return new_state, Decision(
        plug=action,
        force_disable=force_disable,
        events=tuple(events),
        projected_soc=_r(estimate),
        silence_minutes=silence,
        charge_source=charge_source,
        charging_active=charging_active,
        plug_delivering=charging_active,
        soc_stale=soc_stale,
        request_refresh=request_refresh,
        reason=reason,
        soc=es.start_soc,
        soc_origin=es.start_source,
        status=status,
        in_window=in_window,
        occurrence_id=win_mod.occurrence_id(ws.occurrence),
    )


def _in_window(inp, ws, ps, estimate, at_target, now, es) -> tuple[str, Optional[PlugAction]]:
    if ws.override is Override.OFF:
        return "manual_off", None
    if ws.override is Override.ON:
        return "manual_on", None
    if ws.result is Result.DONE:
        return "charged_this_window", PlugAction.OFF
    if ps.cycle_off_until is not None and now < ps.cycle_off_until:
        return "stall_power_cycle", PlugAction.OFF
    if inp.mode is ChargeMode.TIMED:
        return "timed_window", PlugAction.ON
    if estimate is None:
        return "waiting_for_soc", None
    if at_target:
        # A stale estimate (older than the last charge, or than
        # SOC_STALE_MAX_AGE_SECONDS) knows nothing of the driving since. A
        # reachable source proves nothing: PSACC keeps answering with its
        # cached reading when the car's cloud link is dead. Skipping the
        # night on one is said out loud, and an answer or a newer reading,
        # typed in at any time, starts the charge.
        stale = est_mod.is_stale(es, now, SOC_STALE_MAX_AGE_SECONDS)
        # After "Re-evaluate charge", nothing older than the press is proof.
        recheck = ws.recheck_at is not None and (es.start_at is None or es.start_at < ws.recheck_at)
        if recheck or (stale and not ws.saw_power):
            return "at_target_unconfirmed", PlugAction.OFF
        return "target_reached", PlugAction.OFF
    if not inp.source_reachable and inp.source_reports_live:
        return "below_target_unreachable", PlugAction.ON
    return "below_target", PlugAction.ON


def _supervise_current(inp, ws, ps, reason, want, plug_on, charging_active, events, now):
    """The plug is on and we want it on. If current stops after it had been
    flowing, power-cycle the plug (STALL_MAX_CYCLES times at most), then give
    up. If it never flowed this occurrence, say so once and keep it on -- the
    car may be plugged in later.

    Returns (reason, want, ws, ps, finish); finish is (reason, event, data)
    when the occurrence is done."""
    if not plug_on or charging_active:
        return reason, want, ws, replace(ps, no_power_since=None, cycle_off_until=None), None
    no_power_since = ps.no_power_since or now
    held = _held(no_power_since, now)
    ps = replace(ps, no_power_since=no_power_since, cycle_off_until=None)
    if not ws.saw_power:
        if (
            inp.plugged is True
            and held >= EVSE_NO_POWER_DWELL_SECONDS
            and not ws.evse_no_power_notified
        ):
            ws = replace(ws, evse_no_power_notified=True)
            events.append(Event(EVENT_EVSE_NO_POWER, {}))
        return reason, want, ws, ps, None
    if ps.stall_stage == 0:
        limit = STALL_FIRST_SECONDS
    elif ps.stall_stage < STALL_MAX_CYCLES:
        limit = STALL_RETRY_SECONDS
    else:
        limit = STALL_GIVE_UP_SECONDS
    if held < limit:
        return reason, want, ws, ps, None
    if inp.car_charge_finished:
        return "car_finished", PlugAction.OFF, ws, ps, (
            "car_finished", EVENT_CHARGE_COMPLETE, {"confirmed": True}
        )
    if ps.stall_stage < STALL_MAX_CYCLES:
        ps = replace(
            ps,
            stall_stage=ps.stall_stage + 1,
            cycle_off_until=now + timedelta(seconds=STALL_OFF_SECONDS),
            no_power_since=None,
        )
        return "stall_power_cycle", PlugAction.OFF, ws, ps, None
    return "stalled", PlugAction.OFF, ws, ps, (
        "stalled", EVENT_CHARGE_STALLED, {"cycles": ps.stall_stage}
    )


def charging_status(*, reason, plug_on, action, charging_active, bypass, plugged, ws, mode) -> ChargingStatus:
    if reason == "overheat":
        return ChargingStatus.OVERHEAT
    if reason == "disabled":
        return ChargingStatus.DISABLED
    if reason == "emergency_low_soc":
        return ChargingStatus.EMERGENCY_CHARGING
    if reason == "manual_off":
        return ChargingStatus.MANUAL_OFF
    on = action is PlugAction.ON or (plug_on and action is not PlugAction.OFF)
    if on:
        if not plug_on:
            return ChargingStatus.SWITCHING_ON
        if charging_active:
            if reason == "timed_window":
                return ChargingStatus.CHARGING_TIMED
            if reason == "below_target_unreachable":
                return ChargingStatus.CHARGING_UNCONFIRMED_SOC
            if reason in ("outside_window_not_ours", "manual_on"):
                return ChargingStatus.OUTSIDE_WINDOW_MANUAL
            return ChargingStatus.CHARGING
        if bypass:
            return ChargingStatus.BYPASS
        if plugged is True or ws.saw_power:
            return ChargingStatus.PLUG_ON_CAR_NOT_DRAWING
        return ChargingStatus.PLUG_ON_NO_POWER
    if bypass:
        return ChargingStatus.BYPASS
    if reason == "stall_power_cycle":
        return ChargingStatus.PLUG_ON_CAR_NOT_DRAWING
    if reason in ("window_close", "outside_window_we_own_it"):
        return ChargingStatus.WINDOW_CLOSED
    if reason in ("waiting_for_soc", "at_target_unconfirmed"):
        return ChargingStatus.WAITING_FOR_SOC
    if ws.result is Result.DONE and not ws.closed:
        if ws.done_reason == "target_reached":
            return ChargingStatus.TARGET_REACHED
        if ws.done_reason in ("car_finished", "stalled"):
            return ChargingStatus.CAR_FINISHED
        if ws.done_reason == "at_target":
            return ChargingStatus.AT_TARGET
        return ChargingStatus.CHARGED_THIS_WINDOW
    if reason in ("outside_window", "outside_window_not_ours"):
        return ChargingStatus.WAITING_FOR_WINDOW
    return ChargingStatus.IDLE


def claim_completion(state: CoreState) -> CoreState:
    """mark_completion_notified: an automation claims tonight's completion
    push, so this integration sends no charge_complete of its own. It does
    NOT end the charge -- the plug carries on to target as usual."""
    return replace(state, window=replace(state.window, complete_claimed=True))


def reset_learning(state: CoreState) -> CoreState:
    """Forget the learned efficiency and start over from the prior (after a
    capacity or vehicle change, or a run of bad readings)."""
    return replace(state, learn=learn_mod.reset(state.learn))
