"""refresh_source -- asks the source to wake the car for a fresh reading;
reevaluate_charge -- decides tonight's charge again from what is known now
(after driving, a raised target, a stall or a hand on the switch);
and reset_rate_learning -- forgets the charge efficiency learned from past
charges (learn.py), going back to the starting value, after a capacity or
vehicle change or a run of wrong readings makes it wrong."""
from __future__ import annotations

from homeassistant.components.button import ButtonEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.entity import EntityCategory

from . import core
from .sources import SourceConnectionError, SourceResponseError
from .const import DOMAIN
from .coordinator import EvPlugChargingCoordinator
from .entity import EvPlugChargingEntity


async def async_setup_entry(
    hass: HomeAssistant, entry: ConfigEntry, async_add_entities: AddEntitiesCallback
) -> None:
    coordinator: EvPlugChargingCoordinator = hass.data[DOMAIN][entry.entry_id]
    entities: list[ButtonEntity] = [
        ReevaluateChargeButton(coordinator, entry),
        ResetRateLearningButton(coordinator, entry),
    ]
    source = coordinator.source
    if source is None or source.reports_live:
        # A source with no feed has nothing to refresh (sources/manual.py).
        entities.insert(0, RefreshSourceButton(coordinator, entry))
    async_add_entities(entities)


class RefreshSourceButton(EvPlugChargingEntity, ButtonEntity):
    _attr_icon = "mdi:refresh"
    _attr_entity_category = EntityCategory.DIAGNOSTIC

    def __init__(self, coordinator: EvPlugChargingCoordinator, entry: ConfigEntry) -> None:
        super().__init__(coordinator, entry, "refresh_source", "Refresh source")

    async def async_press(self) -> None:
        source = self.coordinator.source
        if source is not None and source.supports_refresh:
            try:
                await source.async_request_refresh()
            except (SourceConnectionError, SourceResponseError):
                pass
        await self.coordinator.async_request_refresh()


class ReevaluateChargeButton(EvPlugChargingEntity, ButtonEntity):
    _attr_icon = "mdi:ev-station"

    def __init__(self, coordinator: EvPlugChargingCoordinator, entry: ConfigEntry) -> None:
        super().__init__(coordinator, entry, "reevaluate_charge", "Re-evaluate charge")

    async def async_press(self) -> None:
        await self.coordinator.async_reevaluate()


class ResetRateLearningButton(EvPlugChargingEntity, ButtonEntity):
    _attr_icon = "mdi:speedometer-slow"
    _attr_entity_category = EntityCategory.DIAGNOSTIC

    def __init__(self, coordinator: EvPlugChargingCoordinator, entry: ConfigEntry) -> None:
        super().__init__(coordinator, entry, "reset_rate_learning", "Reset learned efficiency")

    async def async_press(self) -> None:
        await self.coordinator.async_update_state(core.reset_learning)
