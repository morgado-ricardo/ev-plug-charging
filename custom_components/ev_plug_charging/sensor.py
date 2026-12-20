"""Read-only sensors. `projected_soc` is the interesting one: it shows the
number the stop is actually gated on. core.step() recomputes that value
from the persisted rate and anchor every tick -- it never reads this entity
back, so nothing here can influence a decision."""
from __future__ import annotations

from datetime import datetime

from homeassistant.components.sensor import SensorDeviceClass, SensorEntity, SensorStateClass
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.entity import EntityCategory
from homeassistant.util import dt as dt_util

from .const import DOMAIN, EFFICIENCY_MIN_SAMPLES
from .coordinator import EvPlugChargingCoordinator
from .entity import EvPlugChargingEntity
from .models import ChargingStatus


async def async_setup_entry(
    hass: HomeAssistant, entry: ConfigEntry, async_add_entities: AddEntitiesCallback
) -> None:
    coordinator: EvPlugChargingCoordinator = hass.data[DOMAIN][entry.entry_id]
    entities: list = [
        ChargingStatusSensor(coordinator, entry),
        SocSensor(coordinator, entry),
        ProjectedSocSensor(coordinator, entry),
        ChargeNeededSensor(coordinator, entry),
        EstimatedChargeTimeSensor(coordinator, entry),
        MinutesPerPercentSensor(coordinator, entry),
        ChargeEfficiencySensor(coordinator, entry),
        EstimateDeviationSensor(coordinator, entry),
        ChargeStartedAtSensor(coordinator, entry),
        ChargeSourceSensor(coordinator, entry),
        LastChargeSourceSensor(coordinator, entry),
        DaysSinceChargeSensor(coordinator, entry),
        SessionEnergySensor(coordinator, entry),
        MonthlyEnergySensor(coordinator, entry),
        TotalEnergySensor(coordinator, entry),
    ]
    source = coordinator.source
    if source is None or source.reports_live:
        # Silence since the last report only means something for a feed
        # that reports; see TelemetrySource.reports_live.
        entities.append(SilenceMinutesSensor(coordinator, entry))
    if source is not None and source.supports_aux_battery:
        entities.extend(
            [
                AuxBatterySensor(coordinator, entry),
                AuxBatteryRestingSensor(coordinator, entry),
                AuxBattery7dSensor(coordinator, entry),
                AuxBatteryHealthSensor(coordinator, entry),
            ]
        )
    async_add_entities(entities)


class _BaseSensor(EvPlugChargingEntity, SensorEntity):
    def __init__(self, coordinator, entry, key, name):
        super().__init__(coordinator, entry, key, name)

    @property
    def _telemetry(self):
        return (self.coordinator.data or {}).get("telemetry")

    @property
    def _decision(self):
        return (self.coordinator.data or {}).get("decision")

    @property
    def _state_obj(self):
        return (self.coordinator.data or {}).get("state")

    @property
    def _soc(self):
        """The reading the last decision was made from -- telemetry, or a
        manual value while that is in force (estimate.take_reading)."""
        d = self._decision
        if d is not None:
            return d.soc
        t = self._telemetry
        return t.soc if t else None


class ChargingStatusSensor(_BaseSensor):
    """What the plug is doing and why, in words (core.charging_status()).
    An ENUM sensor with a translation_key so the state renders as a
    sentence in the user's language while automations still match on the
    stable code. The raw decision reason rides along as an attribute for
    anyone comparing against a diagnostics dump."""

    _attr_icon = "mdi:ev-station"
    _attr_device_class = SensorDeviceClass.ENUM
    _attr_options = [s.value for s in ChargingStatus]
    _attr_translation_key = "charging_status"

    def __init__(self, coordinator, entry):
        super().__init__(coordinator, entry, "charging_status", "Charging status")

    @property
    def native_value(self):
        d = self._decision
        return d.status.value if d else None

    @property
    def extra_state_attributes(self):
        d = self._decision
        if not d:
            return {}
        return {
            "decision_reason": d.reason,
            "plug_action": d.plug.value,
            "plug_delivering": d.plug_delivering,
            "projected_soc": d.projected_soc,
            "charge_source": d.charge_source.value,
        }


class SocSensor(_BaseSensor):
    _attr_icon = "mdi:battery"
    _attr_native_unit_of_measurement = "%"
    _attr_device_class = SensorDeviceClass.BATTERY
    _attr_state_class = SensorStateClass.MEASUREMENT

    def __init__(self, coordinator, entry):
        super().__init__(coordinator, entry, "soc", "Battery SoC")

    @property
    def native_value(self):
        return self._soc

    @property
    def extra_state_attributes(self):
        d = self._decision
        return {"soc_origin": d.soc_origin} if d else {}


class ProjectedSocSensor(_BaseSensor):
    """Displays what core.step() just computed. The next step() call
    recomputes it fresh from persisted state and does NOT read this entity
    back -- a decision must never depend on a display entity's cached
    value."""

    _attr_icon = "mdi:battery-clock-outline"
    _attr_native_unit_of_measurement = "%"

    def __init__(self, coordinator, entry):
        super().__init__(coordinator, entry, "projected_soc", "Projected SoC")

    @property
    def native_value(self):
        d = self._decision
        return d.projected_soc if d else None

    @property
    def extra_state_attributes(self):
        d = self._decision
        if not d:
            return {}
        return {"decision_reason": d.reason, "charge_source": d.charge_source.value}


class ChargeNeededSensor(_BaseSensor):
    _attr_icon = "mdi:battery-plus-variant"
    _attr_native_unit_of_measurement = "%"

    def __init__(self, coordinator, entry):
        super().__init__(coordinator, entry, "charge_needed", "Charge needed")

    @property
    def native_value(self):
        soc = self._soc
        if soc is None:
            return None
        return max(0.0, self.coordinator.settings.target_soc - soc)


class EstimatedChargeTimeSensor(_BaseSensor):
    """Display only -- the charge stops on projected_soc, never on this
    countdown, matching sensor.ev_estimated_charge_time's own note."""

    _attr_icon = "mdi:timer-outline"
    _attr_native_unit_of_measurement = "h"

    def __init__(self, coordinator, entry):
        super().__init__(coordinator, entry, "estimated_charge_time", "Estimated charge time")

    @property
    def native_value(self):
        soc = self._soc
        if soc is None:
            return None
        needed = max(0.0, self.coordinator.settings.target_soc - soc)
        rate = self.coordinator.minutes_per_percent()
        return round(needed * rate / 60, 1)


class SilenceMinutesSensor(_BaseSensor):
    _attr_icon = "mdi:timer-alert-outline"
    _attr_native_unit_of_measurement = "min"

    def __init__(self, coordinator, entry):
        super().__init__(coordinator, entry, "soc_silence_minutes", "SoC silence")

    @property
    def native_value(self):
        d = self._decision
        return round(d.silence_minutes, 1) if d else None


class MinutesPerPercentSensor(_BaseSensor):
    _attr_icon = "mdi:speedometer"
    _attr_native_unit_of_measurement = "min"
    _attr_entity_category = EntityCategory.DIAGNOSTIC

    def __init__(self, coordinator, entry):
        super().__init__(coordinator, entry, "minutes_per_percent", "Minutes per percent")

    @property
    def native_value(self):
        return round(self.coordinator.minutes_per_percent(), 2)

    @property
    def extra_state_attributes(self):
        s = self._state_obj
        if not s:
            return {}
        return {
            "efficiency": round(self.coordinator.working_efficiency(), 3),
            "efficiency_samples": len(s.learn.samples),
        }


class ChargeEfficiencySensor(_BaseSensor):
    """The efficiency the estimate uses now (learn.py): the starting value
    until EFFICIENCY_MIN_SAMPLES whole charges are measured, then learned."""

    _attr_icon = "mdi:battery-charging-high"
    _attr_entity_category = EntityCategory.DIAGNOSTIC

    def __init__(self, coordinator, entry):
        super().__init__(coordinator, entry, "charge_efficiency", "Charge efficiency")

    @property
    def native_value(self):
        return round(self.coordinator.working_efficiency(), 3)

    @property
    def extra_state_attributes(self):
        s = self._state_obj
        if not s:
            return {}
        return {
            "starting_efficiency": round(self.coordinator.efficiency_prior, 3),
            "learned": len(s.learn.samples) >= EFFICIENCY_MIN_SAMPLES,
            "samples": list(s.learn.samples),
            "samples_needed": EFFICIENCY_MIN_SAMPLES,
            "measuring": s.learn.phase.value,
        }


class EstimateDeviationSensor(_BaseSensor):
    """The deviation monitor: how far the last measured charge ended from
    what the estimate predicted for it (car minus estimate, in points), and
    the efficiency that would have explained it."""

    _attr_icon = "mdi:delta"
    _attr_native_unit_of_measurement = "%"
    _attr_entity_category = EntityCategory.DIAGNOSTIC

    def __init__(self, coordinator, entry):
        super().__init__(coordinator, entry, "estimate_deviation", "Estimate deviation")

    @property
    def native_value(self):
        s = self._state_obj
        ls = s.learn if s else None
        if ls is None or ls.last_end_soc is None or ls.last_predicted_soc is None:
            return None
        return round(ls.last_end_soc - ls.last_predicted_soc, 1)

    @property
    def extra_state_attributes(self):
        s = self._state_obj
        if not s or s.learn.last_at is None:
            return {}
        ls = s.learn
        return {
            "measured_at": ls.last_at.isoformat(),
            "start_soc": ls.last_start_soc,
            "end_soc": ls.last_end_soc,
            "end_source": ls.last_end_source,
            "predicted_soc": ls.last_predicted_soc,
            "energy_kwh": ls.last_energy_kwh,
            "efficiency_used": ls.last_efficiency_used,
            "implied_efficiency": ls.last_implied_efficiency,
            "accepted": ls.last_accepted,
        }


class ChargeStartedAtSensor(_BaseSensor):
    _attr_icon = "mdi:play-circle-outline"
    _attr_device_class = SensorDeviceClass.TIMESTAMP

    def __init__(self, coordinator, entry):
        super().__init__(coordinator, entry, "charge_started_at", "Charge started at")

    @property
    def native_value(self) -> datetime | None:
        s = self._state_obj
        return s.window.charge_started_at if s else None


class ChargeSourceSensor(_BaseSensor):
    _attr_icon = "mdi:power-plug"

    def __init__(self, coordinator, entry):
        super().__init__(coordinator, entry, "charge_source", "Charge source")

    @property
    def native_value(self):
        d = self._decision
        return d.charge_source.value if d else None


class LastChargeSourceSensor(_BaseSensor):
    """The sticky companion to ChargeSourceSensor: how the last charge was
    actually powered, still correct once the live value has fallen back to
    "none"."""

    _attr_icon = "mdi:history"
    _attr_entity_category = EntityCategory.DIAGNOSTIC

    def __init__(self, coordinator, entry):
        super().__init__(coordinator, entry, "last_charge_source", "Last charge source")

    @property
    def native_value(self):
        s = self._state_obj
        return s.last_charge_source.value if s else None


class SessionEnergySensor(_BaseSensor):
    _attr_icon = "mdi:lightning-bolt"
    _attr_native_unit_of_measurement = "kWh"
    _attr_device_class = SensorDeviceClass.ENERGY
    _attr_state_class = SensorStateClass.TOTAL

    def __init__(self, coordinator, entry):
        super().__init__(coordinator, entry, "session_energy", "Session energy")

    @property
    def native_value(self):
        s = self._state_obj
        return round(s.estimate.energy_kwh - s.window.energy_at_open, 3) if s else None


class MonthlyEnergySensor(_BaseSensor):
    _attr_icon = "mdi:lightning-bolt"
    _attr_native_unit_of_measurement = "kWh"
    _attr_device_class = SensorDeviceClass.ENERGY
    _attr_state_class = SensorStateClass.TOTAL_INCREASING

    def __init__(self, coordinator, entry):
        super().__init__(coordinator, entry, "monthly_energy", "Monthly energy")

    @property
    def native_value(self):
        return round(self.coordinator.monthly_energy_kwh, 3)


class TotalEnergySensor(_BaseSensor):
    _attr_icon = "mdi:lightning-bolt"
    _attr_native_unit_of_measurement = "kWh"
    _attr_device_class = SensorDeviceClass.ENERGY
    _attr_state_class = SensorStateClass.TOTAL_INCREASING

    def __init__(self, coordinator, entry):
        super().__init__(coordinator, entry, "total_energy", "Lifetime energy")

    @property
    def native_value(self):
        return round(self.coordinator.lifetime_energy_kwh, 3)


class DaysSinceChargeSensor(_BaseSensor):
    """Free: the integration already knows when its own charges end
    (CoreState.charge_completed_at, set when an occurrence that drew power
    becomes done)."""

    _attr_icon = "mdi:ev-station"
    _attr_native_unit_of_measurement = "d"
    _attr_entity_category = EntityCategory.DIAGNOSTIC

    def __init__(self, coordinator, entry):
        super().__init__(coordinator, entry, "days_since_charge", "Days since charge")

    @property
    def native_value(self):
        s = self._state_obj
        if not s or s.charge_completed_at is None:
            return None
        return round((dt_util.now() - s.charge_completed_at).total_seconds() / 86400, 1)


class _BaseAuxBatterySensor(EvPlugChargingEntity, SensorEntity):
    _attr_entity_category = EntityCategory.DIAGNOSTIC

    @property
    def _aux(self):
        return (self.coordinator.data or {}).get("aux_battery")

    @property
    def _state_obj(self):
        return (self.coordinator.data or {}).get("state")


class AuxBatterySensor(_BaseAuxBatterySensor):
    """The raw 12V reading -- PSACC's `battery.voltage` field, which is
    NOT a voltage despite the name (see sources/psacc.py). Rides on the
    same cached payload every routine poll already fetches."""

    _attr_icon = "mdi:car-battery"
    _attr_native_unit_of_measurement = "%"
    _attr_device_class = SensorDeviceClass.BATTERY
    _attr_state_class = SensorStateClass.MEASUREMENT

    def __init__(self, coordinator, entry):
        super().__init__(coordinator, entry, "aux_battery", "Aux battery")

    @property
    def native_value(self):
        a = self._aux
        return a.current if a else None


class AuxBatteryRestingSensor(_BaseAuxBatterySensor):
    """Only a value while the car is at rest -- charging and driving both
    inflate the raw reading, so the recorder should only see comparable
    samples. A history graph mixing resting and charging readings tells
    you nothing about the battery's actual condition."""

    _attr_icon = "mdi:car-battery"
    _attr_native_unit_of_measurement = "%"
    _attr_device_class = SensorDeviceClass.BATTERY
    _attr_state_class = SensorStateClass.MEASUREMENT

    def __init__(self, coordinator, entry):
        super().__init__(coordinator, entry, "aux_battery_resting", "Aux battery resting")

    @property
    def native_value(self):
        a = self._aux
        return a.resting if a else None


class AuxBattery7dSensor(_BaseAuxBatterySensor):
    """Rolling mean of resting samples, one per day -- the figure the
    health band and the low-battery alert are actually computed from,
    because the raw reading is too noisy tick to tick to gate anything
    on directly."""

    _attr_icon = "mdi:car-battery"
    _attr_native_unit_of_measurement = "%"
    _attr_state_class = SensorStateClass.MEASUREMENT

    def __init__(self, coordinator, entry):
        super().__init__(coordinator, entry, "aux_battery_7d", "Aux battery 7d")

    @property
    def native_value(self):
        a = self._aux
        return round(a.avg_7d, 1) if a and a.avg_7d is not None else None

    @property
    def extra_state_attributes(self):
        s = self._state_obj
        if not s:
            return {}
        return {"sample_count": len(s.aux_battery_samples)}


class AuxBatteryHealthSensor(_BaseAuxBatterySensor):
    """healthy / watch / low / unknown. The 7d-vs-30d drift lives here as
    an attribute rather than its own entity: it is the most informative
    figure this tracker produces ("nightly charging is slowly losing
    ground even though the level still looks fine"), but it does not need
    top-level visibility to be useful, and the 30-day sample buffer it
    needs already exists for the health band itself."""

    _attr_icon = "mdi:car-battery"

    def __init__(self, coordinator, entry):
        super().__init__(coordinator, entry, "aux_battery_health", "Aux battery health")

    @property
    def native_value(self):
        a = self._aux
        return a.health if a else None

    @property
    def extra_state_attributes(self):
        a = self._aux
        if not a:
            return {}
        return {
            "avg_7d": a.avg_7d,
            "avg_30d": a.avg_30d,
            "drift": round(a.drift, 1) if a.drift is not None else None,
        }
