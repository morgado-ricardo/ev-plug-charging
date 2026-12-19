"""Five services:

- mark_completion_notified: lets an external automation mark tonight's
  window occurrence done, so it can own the notification without this
  integration also sending one.
- refresh_source: ask the source to wake the car for a fresh reading.
- reset_rate_learning: forgets the calibrated charge efficiency. Use after
  a capacity or vehicle change.
- set_soc: supply the state of charge by hand -- the same thing the
  confirm prompt's answer and number.*_current_soc do, for automations.
  It becomes the estimate's starting point unless telemetry is newer.
- vehicle_command: the abstract vehicle-command API (sources/base.py's
  TelemetrySource.supported_commands / async_vehicle_command). One
  service, not nine, because the vocabulary (const.VEHICLE_COMMANDS) is
  open-ended and services.yaml selectors are static.

  Deliberately no entity, no options toggle and no arm gate: a service is
  invisible until something calls it, which is what keeps this from making
  the integration feel like anything other than a charging scheduler. It
  exists because the transport (host, VIN, timeout, error handling) is
  already owned here, and re-declaring it elsewhere means owning it twice.
"""
from __future__ import annotations

from typing import Any, Optional

import voluptuous as vol
from homeassistant.util import dt as dt_util
from homeassistant.core import HomeAssistant, ServiceCall, ServiceResponse, SupportsResponse
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import config_validation as cv

from . import core
from .const import (
    DOMAIN,
    SERVICE_MARK_COMPLETION_NOTIFIED,
    SERVICE_REFRESH_SOURCE,
    SERVICE_RESET_RATE_LEARNING,
    SERVICE_SET_SOC,
    SERVICE_VEHICLE_COMMAND,
    VEHICLE_COMMANDS,
)
from .sources import SourceConnectionError, SourceError, SourceResponseError

_ENTRY_SCHEMA = vol.Schema({vol.Required("config_entry_id"): cv.string})
_SET_SOC_SCHEMA = _ENTRY_SCHEMA.extend(
    {vol.Required("soc"): vol.All(vol.Coerce(float), vol.Range(min=0, max=100))}
)
_VEHICLE_COMMAND_SCHEMA = _ENTRY_SCHEMA.extend(
    {
        vol.Required("command"): vol.In(sorted(VEHICLE_COMMANDS)),
        vol.Optional("params"): dict,
    }
)


def async_setup_services(hass: HomeAssistant) -> None:
    if hass.services.has_service(DOMAIN, SERVICE_MARK_COMPLETION_NOTIFIED):
        return  # already registered by another config entry's setup

    async def _mark_completion_notified(call: ServiceCall) -> None:
        coordinator = _get_coordinator(hass, call)
        # An automation claiming tonight's completion, so it -- not this
        # integration -- sends the notification.
        now = dt_util.now()
        await coordinator.async_update_state(lambda s: core.mark_done_externally(s, now))

    async def _refresh_source(call: ServiceCall) -> None:
        coordinator = _get_coordinator(hass, call)
        source = coordinator.source
        if source is not None and source.supports_refresh:
            await source.async_request_refresh()

    async def _reset_rate_learning(call: ServiceCall) -> None:
        coordinator = _get_coordinator(hass, call)
        await coordinator.async_update_state(core.reset_learning)

    async def _set_soc(call: ServiceCall) -> None:
        coordinator = _get_coordinator(hass, call)
        await coordinator.async_set_manual_soc(call.data["soc"])

    async def _vehicle_command(call: ServiceCall) -> ServiceResponse:
        coordinator = _get_coordinator(hass, call)
        source = coordinator.source
        command = call.data["command"]
        params: Optional[dict[str, Any]] = call.data.get("params")

        if source is None or command not in source.supported_commands:
            supported = sorted(source.supported_commands) if source is not None else []
            raise HomeAssistantError(
                f"{command!r} is not supported by this source. "
                f"Supported commands: {supported or 'none'}."
            )
        try:
            result = await source.async_vehicle_command(command, params)
        except (SourceConnectionError, SourceResponseError, SourceError) as err:
            raise HomeAssistantError(str(err)) from err
        return {"result": result} if result is not None else None

    hass.services.async_register(
        DOMAIN, SERVICE_MARK_COMPLETION_NOTIFIED, _mark_completion_notified, schema=_ENTRY_SCHEMA
    )
    hass.services.async_register(
        DOMAIN, SERVICE_REFRESH_SOURCE, _refresh_source, schema=_ENTRY_SCHEMA
    )
    hass.services.async_register(
        DOMAIN, SERVICE_RESET_RATE_LEARNING, _reset_rate_learning, schema=_ENTRY_SCHEMA
    )
    hass.services.async_register(DOMAIN, SERVICE_SET_SOC, _set_soc, schema=_SET_SOC_SCHEMA)
    hass.services.async_register(
        DOMAIN,
        SERVICE_VEHICLE_COMMAND,
        _vehicle_command,
        schema=_VEHICLE_COMMAND_SCHEMA,
        supports_response=SupportsResponse.OPTIONAL,
    )


def _get_coordinator(hass: HomeAssistant, call: ServiceCall):
    entry_id = call.data["config_entry_id"]
    return hass.data[DOMAIN][entry_id]
