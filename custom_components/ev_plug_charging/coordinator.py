"""The coordinator: the only place core.step() is called for real.

Owns the telemetry-source poll, the plug-entity listeners, the 30 s tick,
the exact window open/close callbacks, persistence via store.py, and
actuation. Every tick goes through one funnel, under one lock: read the
world -> core.step() -> persist -> act.

Three rules that each fixed a real night:

- The clock is read AFTER the telemetry fetch, never before: a fetch can
  take up to the source's timeout (30 s), and a decision dated before it
  can land on the wrong side of a window edge. (core.step also refuses to
  run time backwards.)
- The plug switch is read tri-state. 'unavailable'/'unknown' -- e.g. the
  minute after an HA restart, before the plug's own integration has
  loaded -- is UNKNOWN, never "off".
- A plug state change re-evaluates without polling the telemetry source.

It never knows WHICH telemetry source it has: `sources.async_create_source()`
hands it a `TelemetrySource`, and from then on it only asks for a normalised
`TelemetrySnapshot` and, rarely, a refresh.
"""
from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass
from datetime import datetime, time as time_cls, timedelta
from typing import Any, Optional

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import EVENT_HOMEASSISTANT_STARTED
from homeassistant.core import Context, Event, HomeAssistant, callback
from homeassistant.helpers import event as event_helper
from homeassistant.helpers.storage import Store
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator
from homeassistant.util import dt as dt_util

from . import aux_battery
from . import core
from . import estimate as est_mod
from . import source as source_mod
from . import store as store_mod
from .const import (
    CONF_BATTERY_CAPACITY_KWH,
    CONF_CHARGE_CURRENT_A,
    CONF_EFFICIENCY_PRIOR,
    CONF_PLUG_ENERGY_SENSOR,
    CONF_PLUG_POWER_SENSOR,
    CONF_PLUG_SWITCH,
    CONF_PLUG_TEMP_SENSOR,
    CONF_POLL_INTERVAL,
    CONF_TEMP_LIMIT,
    DEFAULT_BATTERY_CAPACITY_KWH,
    DEFAULT_CHARGE_CURRENT_A,
    DEFAULT_EFFICIENCY_PRIOR,
    DEFAULT_POLL_INTERVAL_SECONDS,
    DOMAIN,
    EVENT_MOBILE_APP_NOTIFICATION_ACTION,
    SOC_ACTION_CONFIRM,
    SOC_ACTION_END,
    STORE_KEY_TEMPLATE,
    STORE_VERSION,
    SUPPLY_VOLTAGE_V,
)
from .models import (
    ChargeMode,
    CoreState,
    Decision,
    Inputs,
    LearnPhase,
    PlugAction,
    PlugObserved,
    Reading,
)
from .prompt import confirm_reading_at, parse_soc_action, parse_soc_reply
from .sources import (
    SourceConnectionError,
    SourceLoginExpired,
    SourceResponseError,
    TelemetrySource,
    async_create_source,
)

_LOGGER = logging.getLogger(__name__)

TICK_SECONDS = 30


@dataclass
class RuntimeSettings:
    """The values the user tunes from entities (select/switch/number/time).
    Pushed here by those entities -- the coordinator never reads entity
    states for its own settings."""

    mode: ChargeMode = ChargeMode.SMART
    enabled: bool = True
    overheat_protection: bool = True
    target_soc: float = 80.0
    min_soc_override: float = 15.0
    expected_gap_minutes: float = 40.0
    power_threshold_w: float = 50.0
    window_start: time_cls = time_cls(23, 0)
    window_end: time_cls = time_cls(7, 0)
    daily_wakeup_enabled: bool = False
    daily_wakeup_time: time_cls = time_cls(6, 0)


class EvPlugChargingCoordinator(DataUpdateCoordinator[dict[str, Any]]):
    def __init__(self, hass: HomeAssistant, entry: ConfigEntry) -> None:
        self.entry = entry
        self.hass = hass
        super().__init__(
            hass,
            _LOGGER,
            name=f"{DOMAIN}_{entry.entry_id}",
            update_interval=timedelta(
                seconds=entry.options.get(
                    CONF_POLL_INTERVAL,
                    entry.data.get(CONF_POLL_INTERVAL, DEFAULT_POLL_INTERVAL_SECONDS),
                )
            ),
        )
        self._store: Store = Store(
            hass, STORE_VERSION, STORE_KEY_TEMPLATE.format(entry_id=entry.entry_id)
        )
        self._state: CoreState = CoreState()
        self._telemetry: Optional[source_mod.TelemetrySnapshot] = None
        self._source: Optional[TelemetrySource] = None
        self._manual: Optional[Reading] = None
        # an answer to the end-of-charge question, until learn.py is done with it
        self._end_answer: Optional[Reading] = None
        self._end_answer_window_id: Optional[str] = None
        self._reevaluate = False  # the button was pressed; for the next tick
        self._lock = asyncio.Lock()
        self._unsub_listeners: list[Any] = []
        self._unsub_window_open: Optional[Any] = None
        self._unsub_window_close: Optional[Any] = None
        self._ha_start_edge_pending = True
        self.last_decision: Optional[Decision] = None
        self.last_aux_battery: Optional[aux_battery.AuxBatteryReading] = None
        self._monthly_energy_kwh: float = 0.0
        self._monthly_energy_month: Optional[int] = None
        self._lifetime_energy_kwh: float = 0.0
        self.settings = RuntimeSettings()

    # ------------------------------------------------------------------ API

    @property
    def source(self) -> Optional[TelemetrySource]:
        return self._source

    @property
    def state(self) -> CoreState:
        return self._state

    def request_settings_update(self, **changes: Any) -> None:
        self._apply_settings(changes)
        self.hass.async_create_task(self._async_evaluate_only())

    def restore_setting(self, key: str, value: Any) -> None:
        self._apply_settings({key: value})

    def _apply_settings(self, changes: dict[str, Any]) -> None:
        rearm_window = "window_start" in changes or "window_end" in changes
        for key, value in changes.items():
            setattr(self.settings, key, value)
        if rearm_window:
            self._arm_window_callbacks()

    async def async_set_manual_soc(self, soc: float, at: Optional[datetime] = None) -> None:
        """A person says what the battery is at. It becomes the estimate's
        starting point on the next tick, unless telemetry is newer."""
        if not 0.0 <= soc <= 100.0:
            raise ValueError(f"State of charge must be 0-100, got {soc}")
        self._manual = Reading(float(soc), at or dt_util.now())
        await self._async_evaluate_only()

    @property
    def manual_soc(self) -> Optional[float]:
        decision = self.last_decision
        if decision is None or decision.soc_origin != "manual":
            return None
        return decision.soc

    async def async_reevaluate(self) -> None:
        """Decide tonight's charge again from what is known now
        (core.step, Inputs.reevaluate). Does nothing outside the window."""
        self._reevaluate = True
        await self._async_evaluate_only()

    async def async_update_state(self, mutate) -> None:
        """Apply a service's change to the persisted state under the lock."""
        async with self._lock:
            self._state = mutate(self._state)
            await self._async_save()
        await self._async_evaluate_only()

    @property
    def monthly_energy_kwh(self) -> float:
        return self._monthly_energy_kwh

    @property
    def lifetime_energy_kwh(self) -> float:
        return self._lifetime_energy_kwh

    def working_efficiency(self) -> float:
        return est_mod.working_efficiency(
            self._state.learn.samples, self._efficiency_prior
        )

    @property
    def efficiency_prior(self) -> float:
        return self._efficiency_prior

    def minutes_per_percent(self) -> float:
        """Display only: how long one percent takes at the configured
        current and the working efficiency."""
        kw = self._charge_current_a * SUPPLY_VOLTAGE_V / 1000.0
        eff = self.working_efficiency()
        if kw <= 0 or eff <= 0:
            return 0.0
        return (self._capacity_kwh / 100.0) / (kw * eff) * 60.0

    # ------------------------------------------------------------ lifecycle

    async def async_setup(self) -> None:
        stored = await self._store.async_load()
        self._state = store_mod.from_dict(stored)
        # Settings first: the first refresh runs before the entity platforms
        # restore theirs, and a default window there would compute a
        # different occurrence and reset tonight's result.
        self._restore_settings((stored or {}).get("settings"))
        self._source = async_create_source(self.hass, self.entry)
        last = self._state.last_telemetry
        self._telemetry = source_mod.restored_snapshot(
            last.soc if last else None, last.at if last else None, dt_util.now()
        )
        self._unsub_listeners.append(
            event_helper.async_track_state_change_event(
                self.hass, [self._plug_switch_entity_id, self._plug_power_entity_id], self._on_plug_event
            )
        )
        self._unsub_listeners.append(
            event_helper.async_track_time_interval(
                self.hass, self._on_tick, timedelta(seconds=TICK_SECONDS)
            )
        )
        self._arm_window_callbacks()
        self._unsub_listeners.append(
            self.hass.bus.async_listen_once(EVENT_HOMEASSISTANT_STARTED, self._on_ha_started)
        )
        self._unsub_listeners.append(
            self.hass.bus.async_listen(
                EVENT_MOBILE_APP_NOTIFICATION_ACTION, self._on_notification_action
            )
        )

    async def async_shutdown(self) -> None:
        for unsub in (*self._unsub_listeners, self._unsub_window_open, self._unsub_window_close):
            if unsub is None:
                continue
            try:
                unsub()
            except (KeyError, ValueError):
                _LOGGER.debug("Listener already removed during shutdown", exc_info=True)
        await super().async_shutdown()

    @callback
    def _on_ha_started(self, _event: Event) -> None:
        self._ha_start_edge_pending = True
        self.hass.async_create_task(self.async_request_refresh())

    @callback
    def _on_plug_event(self, _event: Event) -> None:
        self.hass.async_create_task(self._async_evaluate_only())

    @callback
    def _on_tick(self, _now: datetime) -> None:
        self.hass.async_create_task(self._async_evaluate_only())

    def _arm_window_callbacks(self) -> None:
        if self._unsub_window_open:
            self._unsub_window_open()
        if self._unsub_window_close:
            self._unsub_window_close()
        start, end = self.settings.window_start, self.settings.window_end
        self._unsub_window_open = event_helper.async_track_time_change(
            self.hass, self._on_window_open, hour=start.hour, minute=start.minute, second=start.second
        )
        self._unsub_window_close = event_helper.async_track_time_change(
            self.hass, self._on_window_close, hour=end.hour, minute=end.minute, second=end.second
        )

    @callback
    def _on_window_open(self, _now: datetime) -> None:
        self.hass.async_create_task(self._async_evaluate_only(window_open_edge=True))

    @callback
    def _on_window_close(self, _now: datetime) -> None:
        self.hass.async_create_task(self._async_evaluate_only(window_close_edge=True))

    @callback
    def _on_notification_action(self, event: Event) -> None:
        """An answer to the start-SoC question (only for THIS entry and the
        occurrence still open), or to the end-of-charge question."""
        parsed = parse_soc_action(event.data.get("action"))
        if parsed is None:
            return
        prefix, entry_id, window_id = parsed
        if entry_id != self.entry.entry_id:
            return
        if prefix == SOC_ACTION_END:
            self._on_end_answer(event.data.get("reply_text"), window_id)
            return
        decision = self.last_decision
        if decision is None or not decision.in_window or decision.occurrence_id != window_id:
            _LOGGER.info("Ignoring a start-SoC answer for a window that has closed")
            return
        if prefix == SOC_ACTION_CONFIRM:
            _LOGGER.info("Start SoC confirmed; the estimate stands")
            return
        soc = parse_soc_reply(event.data.get("reply_text"))
        if soc is None:
            _LOGGER.warning(
                "Start-SoC answer %r is not a state of charge 0-100; ignored",
                event.data.get("reply_text"),
            )
            return
        # The question was about where tonight's charge started from.
        ws = self._state.window
        now = dt_util.now()
        at = confirm_reading_at(
            now,
            charging=ws.charge_started_at is not None,
            charge_started_at=ws.charge_started_at,
            window_open_at=ws.occurrence or now,
        )
        self.hass.async_create_task(self.async_set_manual_soc(soc, at))

    def _on_end_answer(self, reply: Any, window_id: str) -> None:
        """What the car showed after the charge. Being the newest level, it
        rebases the estimate whenever it comes; it teaches the efficiency
        (learn.py) only if it answers the question still open, for that
        occurrence and in time."""
        soc = parse_soc_reply(reply)
        if soc is None:
            _LOGGER.warning("End-of-charge answer %r is not a state of charge 0-100; ignored", reply)
            return
        now = dt_util.now()
        self._end_answer = Reading(soc, now)
        self._end_answer_window_id = window_id
        self.hass.async_create_task(self.async_set_manual_soc(soc, now))

    # ----------------------------------------------------------------- ticks

    async def _async_update_data(self) -> dict[str, Any]:
        fetch_started = dt_util.now()
        try:
            self._telemetry = await self._source.async_fetch(fetch_started, self._telemetry)
        except (SourceConnectionError, SourceResponseError) as err:
            _LOGGER.debug("Telemetry source fetch failed: %s", err)
            self._telemetry = source_mod.unreachable_snapshot(
                fetch_started, self._telemetry, login_expired=isinstance(err, SourceLoginExpired)
            )
        return await self._async_evaluate(fetched=True)

    async def _async_evaluate_only(
        self, window_open_edge: bool = False, window_close_edge: bool = False
    ) -> None:
        self.data = await self._async_evaluate(window_open_edge, window_close_edge)
        self.async_update_listeners()

    async def _async_evaluate(
        self,
        window_open_edge: bool = False,
        window_close_edge: bool = False,
        fetched: bool = False,
    ) -> dict[str, Any]:
        async with self._lock:
            now = dt_util.now()  # after any fetch, inside the lock
            inputs = self._build_inputs(now, window_open_edge, window_close_edge)
            prev = self._state
            state, decision = core.step(prev, inputs)
            if self._manual is not None and state.estimate.start_at is not None and (
                self._manual.at <= state.estimate.start_at
            ):
                self._manual = None  # consumed, or superseded by newer telemetry
            if self._end_answer is not None and (
                state.learn.phase is LearnPhase.IDLE
                or self._end_answer_window_id != state.learn.asked_window_id
            ):
                # used, or not an answer to the question still open
                self._end_answer = self._end_answer_window_id = None
            self._count_energy(state.estimate.energy_kwh - prev.estimate.energy_kwh)
            state, aux_reading, aux_events = aux_battery.advance_aux_battery(
                state,
                inputs.now,
                self._telemetry.aux_battery_soc if self._telemetry else None,
                at_rest=not decision.charging_active,
            )
            login_events = ()
            if fetched and self._telemetry is not None:
                state, login_events = source_mod.advance_login(state, self._telemetry)
            self._state = state
            self.last_decision = decision
            self.last_aux_battery = aux_reading
            self._log(inputs, decision)
            await self._act(decision, aux_events + login_events)
            if fetched:
                from .notify import async_sync_login_repair

                async_sync_login_repair(self.hass, self.entry, state.source_login_expired)
            await self._async_save()
        return {
            "telemetry": self._telemetry,
            "decision": decision,
            "state": self._state,
            "aux_battery": aux_reading,
        }

    def _log(self, inputs: Inputs, decision: Decision) -> None:
        if decision.plug is not PlugAction.UNCHANGED:
            _LOGGER.info(
                "Plug %s (%s): estimate=%s target=%s",
                decision.plug.value.upper(),
                decision.reason,
                decision.projected_soc,
                inputs.target_soc,
            )
        for event in decision.events:
            _LOGGER.info("Event %s %s", event.name, dict(event.data))
        _LOGGER.debug(
            "tick %s | %s -> %s | estimate=%s (from %s %s @ %s) target=%s | in_window=%s "
            "| plug=%s power=%sW | reachable=%s",
            inputs.now.isoformat(timespec="seconds"),
            decision.reason,
            decision.plug.value,
            decision.projected_soc,
            self._state.estimate.start_source,
            self._state.estimate.start_soc,
            self._state.estimate.start_at,
            inputs.target_soc,
            decision.in_window,
            inputs.plug.value,
            inputs.plug_power_w,
            inputs.source_reachable,
        )

    def _build_inputs(self, now: datetime, window_open_edge: bool, window_close_edge: bool) -> Inputs:
        opt, data, settings = self.entry.options, self.entry.data, self.settings
        ha_start_edge = self._ha_start_edge_pending
        self._ha_start_edge_pending = False
        reevaluate, self._reevaluate = self._reevaluate, False
        t = self._telemetry
        telemetry = (
            Reading(t.soc, t.soc_changed_at)
            if t is not None and t.soc is not None and t.soc_changed_at is not None
            else None
        )
        source = self._source
        return Inputs(
            now=now,
            mode=settings.mode,
            enabled=settings.enabled,
            target_soc=settings.target_soc,
            min_soc_override=settings.min_soc_override,
            window_start=settings.window_start,
            window_end=settings.window_end,
            window_open_edge=window_open_edge,
            window_close_edge=window_close_edge,
            power_threshold_w=settings.power_threshold_w,
            overheat_protection=settings.overheat_protection,
            temp_limit_c=opt.get(CONF_TEMP_LIMIT, data.get(CONF_TEMP_LIMIT, 65.0)),
            telemetry=telemetry,
            source_reachable=t.source_reachable if t else False,
            car_charging=t is not None and t.car_charging,
            car_charge_finished=t is not None and t.car_charge_finished,
            plugged=t.plugged if t else None,
            manual=self._manual,
            end_answer=self._end_answer,
            end_answer_window_id=self._end_answer_window_id,
            plug=self._plug_observed(),
            plug_power_w=self._float_state(self._plug_power_entity_id),
            plug_temp_c=self._float_state(opt.get(CONF_PLUG_TEMP_SENSOR, data.get(CONF_PLUG_TEMP_SENSOR))),
            energy_meter_kwh=self._float_state(
                data.get(CONF_PLUG_ENERGY_SENSOR) or opt.get(CONF_PLUG_ENERGY_SENSOR)
            ),
            capacity_kwh=self._capacity_kwh,
            efficiency=self.working_efficiency(),
            ha_start_edge=ha_start_edge,
            reevaluate=reevaluate,
            expected_gap_min=settings.expected_gap_minutes,
            daily_wakeup_enabled=settings.daily_wakeup_enabled,
            daily_wakeup_time=settings.daily_wakeup_time,
            source_reports_live=source is None or source.reports_live,
            source_supports_refresh=source is not None and source.supports_refresh,
        )

    async def _act(self, decision: Decision, extra_events) -> None:
        if decision.plug in (PlugAction.ON, PlugAction.OFF):
            context = Context()
            action = decision.plug.value
            from .notify import async_fire_plug_actuation

            await async_fire_plug_actuation(
                self.hass, self._plug_switch_entity_id, action, decision.reason, context
            )
            try:
                await self.hass.services.async_call(
                    "switch",
                    f"turn_{action}",
                    {"entity_id": self._plug_switch_entity_id},
                    blocking=True,
                    context=context,
                )
            except Exception:  # noqa: BLE001 -- core repeats it after COMMAND_REPEAT_SECONDS
                _LOGGER.exception("Switching the plug %s failed", action)
        if decision.force_disable:
            self.settings.enabled = False
        if decision.request_refresh and self._source is not None and self._source.supports_refresh:
            try:
                await self._source.async_request_refresh()
            except (SourceConnectionError, SourceResponseError) as err:
                _LOGGER.warning("Daily wakeup request failed: %s", err)
        from .notify import async_dispatch_events

        await async_dispatch_events(self.hass, self.entry, decision.events + tuple(extra_events))

    async def _async_save(self) -> None:
        data = store_mod.to_dict(self._state)
        data["settings"] = self._settings_to_dict()
        await self._store.async_save(data)

    def _settings_to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {}
        for key, value in vars(self.settings).items():
            if isinstance(value, time_cls):
                value = value.strftime("%H:%M:%S")
            elif isinstance(value, ChargeMode):
                value = value.value
            out[key] = value
        return out

    def _restore_settings(self, data: Optional[dict[str, Any]]) -> None:
        if not isinstance(data, dict):
            return
        defaults = RuntimeSettings()
        changes: dict[str, Any] = {}
        for key, default in vars(defaults).items():
            if key not in data:
                continue
            try:
                if isinstance(default, time_cls):
                    changes[key] = time_cls.fromisoformat(data[key])
                elif isinstance(default, ChargeMode):
                    changes[key] = ChargeMode(data[key])
                elif isinstance(default, bool):
                    changes[key] = bool(data[key])
                else:
                    changes[key] = type(default)(data[key])
            except (TypeError, ValueError):
                continue
        for key, value in changes.items():
            setattr(self.settings, key, value)

    def _count_energy(self, delta_kwh: float) -> None:
        month = dt_util.now().month
        if self._monthly_energy_month != month:
            self._monthly_energy_month = month
            self._monthly_energy_kwh = 0.0
        if delta_kwh > 0:
            self._monthly_energy_kwh += delta_kwh
            self._lifetime_energy_kwh += delta_kwh

    # -------------------------------------------------------------- config

    def _opt(self, key: str, default: Any) -> Any:
        return self.entry.options.get(key, self.entry.data.get(key, default))

    @property
    def _capacity_kwh(self) -> float:
        return float(self._opt(CONF_BATTERY_CAPACITY_KWH, DEFAULT_BATTERY_CAPACITY_KWH))

    @property
    def _charge_current_a(self) -> float:
        return float(self._opt(CONF_CHARGE_CURRENT_A, DEFAULT_CHARGE_CURRENT_A))

    @property
    def _efficiency_prior(self) -> float:
        return float(self.entry.data.get(CONF_EFFICIENCY_PRIOR, DEFAULT_EFFICIENCY_PRIOR))

    @property
    def _plug_switch_entity_id(self) -> str:
        return self.entry.data[CONF_PLUG_SWITCH]

    @property
    def _plug_power_entity_id(self) -> str:
        return self.entry.data[CONF_PLUG_POWER_SENSOR]

    def _plug_observed(self) -> PlugObserved:
        state = self.hass.states.get(self._plug_switch_entity_id)
        if state is None:
            return PlugObserved.UNKNOWN
        if state.state == "on":
            return PlugObserved.ON
        if state.state == "off":
            return PlugObserved.OFF
        return PlugObserved.UNKNOWN

    def _float_state(self, entity_id: Optional[str]) -> Optional[float]:
        if not entity_id:
            return None
        state = self.hass.states.get(entity_id)
        if state is None or state.state in ("unknown", "unavailable"):
            return None
        try:
            return float(state.state)
        except ValueError:
            return None
