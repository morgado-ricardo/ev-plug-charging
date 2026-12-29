"""Config flow: user step (source + actuator, connection-tested), advanced
step (optional signals and the rate model), and an options flow covering
the same advanced fields plus notifications.

Runtime-tunable settings (target SoC, min-SoC override, expected gap,
window times, mode) are deliberately NOT here -- they are entities (select,
number, time), because they belong on a dashboard, not behind a reconfigure
flow.
"""
from __future__ import annotations

import logging
from typing import Any

import voluptuous as vol
from homeassistant import config_entries
from homeassistant.core import callback
from homeassistant.data_entry_flow import FlowResult
from homeassistant.helpers import selector

from .sources import (
    SOURCE_LABELS,
    SourceConnectionError,
    SourceLoginExpired,
    SourceNoVehicleData,
    SourceResponseError,
    get_source_class,
)
from .const import (
    CONF_BATTERY_CAPACITY_KWH,
    CONF_CHARGE_CURRENT_A,
    CONF_MUTED_EVENTS,
    CONF_NOTIFY_TARGETS,
    CONF_PLUG_ENERGY_SENSOR,
    CONF_PLUG_POWER_SENSOR,
    CONF_PLUG_SWITCH,
    CONF_SOURCE_TYPE,
    CONF_PLUG_TEMP_SENSOR,
    CONF_POLL_INTERVAL,
    CONF_PSACC_URL,
    CONF_TEMP_LIMIT,
    CONF_VIN,
    CONFIG_VERSION,
    DEFAULT_BATTERY_CAPACITY_KWH,
    DEFAULT_CHARGE_CURRENT_A,
    DEFAULT_POLL_INTERVAL_SECONDS,
    DEFAULT_PSACC_URL,
    DEFAULT_TEMP_LIMIT_C,
    SOURCE_TYPE_NONE,
    SOURCE_TYPE_PSACC,
    DOMAIN,
    MAX_POLL_INTERVAL_SECONDS,
    MIN_POLL_INTERVAL_SECONDS,
)

_LOGGER = logging.getLogger(__name__)

SOURCE_SCHEMA = vol.Schema(
    {
        vol.Required(CONF_SOURCE_TYPE, default=SOURCE_TYPE_PSACC): selector.SelectSelector(
            selector.SelectSelectorConfig(
                options=[
                    selector.SelectOptionDict(value=key, label=label)
                    for key, label in SOURCE_LABELS.items()
                ],
                mode=selector.SelectSelectorMode.LIST,
            )
        ),
    }
)

PSACC_SCHEMA = vol.Schema(
    {
        vol.Required(CONF_PSACC_URL, default=DEFAULT_PSACC_URL): str,
        vol.Required(CONF_VIN): str,
    }
)

ACTUATOR_SCHEMA = vol.Schema(
    {
        vol.Required(CONF_PLUG_SWITCH): selector.EntitySelector(
            selector.EntitySelectorConfig(domain="switch")
        ),
        vol.Required(CONF_PLUG_POWER_SENSOR): selector.EntitySelector(
            selector.EntitySelectorConfig(domain="sensor", device_class="power")
        ),
    }
)

#: Per-source config step. Adding a source means adding its schema here and
#: an `async_step_<source_type>` below.
SOURCE_SCHEMAS = {
    SOURCE_TYPE_PSACC: PSACC_SCHEMA,
}


#: Typical domestic EVSE/granny-cable current steps. custom_value=True means
#: this is a starting point, not a fence -- any value the user actually has
#: is still accepted, typed in free-text.
_CHARGE_CURRENT_OPTIONS = ["6", "8", "10", "13", "16"]


def _amps_str(value: float) -> str:
    """8.0 -> "8", 7.5 -> "7.5" -- so a migrated or default value matches
    the option list's plain-integer style when it can, instead of always
    showing a trailing ".0"."""
    value = float(value)
    return str(int(value)) if value.is_integer() else str(value)


def _advanced_schema(defaults: dict[str, Any]) -> vol.Schema:
    # CONF_PLUG_ENERGY_SENSOR is vol.Required with NO default when the
    # caller has no value for it (a fresh install) -- there is no sensible
    # value to default an unknown sensor to, unlike a number. When a value
    # IS already known (options flow on an existing entry), it pre-fills
    # normally.
    energy_sensor_kwargs = (
        {"default": defaults[CONF_PLUG_ENERGY_SENSOR]}
        if CONF_PLUG_ENERGY_SENSOR in defaults
        else {}
    )
    return vol.Schema(
        {
            vol.Required(
                CONF_PLUG_ENERGY_SENSOR, **energy_sensor_kwargs
            ): selector.EntitySelector(
                selector.EntitySelectorConfig(domain="sensor", device_class="energy")
            ),
            vol.Optional(
                CONF_PLUG_TEMP_SENSOR, default=defaults.get(CONF_PLUG_TEMP_SENSOR)
            ): vol.Any(
                selector.EntitySelector(
                    selector.EntitySelectorConfig(domain="sensor", device_class="temperature")
                ),
                None,
            ),
            vol.Required(
                CONF_TEMP_LIMIT, default=defaults.get(CONF_TEMP_LIMIT, DEFAULT_TEMP_LIMIT_C)
            ): vol.Coerce(float),
            vol.Required(
                CONF_BATTERY_CAPACITY_KWH,
                default=defaults.get(CONF_BATTERY_CAPACITY_KWH, DEFAULT_BATTERY_CAPACITY_KWH),
            ): vol.Coerce(float),
            vol.Required(
                CONF_CHARGE_CURRENT_A,
                default=_amps_str(defaults.get(CONF_CHARGE_CURRENT_A, DEFAULT_CHARGE_CURRENT_A)),
            ): vol.All(
                selector.SelectSelector(
                    selector.SelectSelectorConfig(
                        options=_CHARGE_CURRENT_OPTIONS,
                        mode=selector.SelectSelectorMode.DROPDOWN,
                        custom_value=True,
                    )
                ),
                vol.Coerce(float),
            ),
            # No charge_efficiency field: nobody knows this number either,
            # and unlike amps there's nothing printed on the cable to read
            # it off. Hidden behind CONF_EFFICIENCY_PRIOR, a fixed constant
            # -- see coordinator.py._effective_rate and const.py's comment
            # on DEFAULT_EFFICIENCY_PRIOR for why it isn't lowered yet.
            vol.Required(
                CONF_POLL_INTERVAL,
                default=defaults.get(CONF_POLL_INTERVAL, DEFAULT_POLL_INTERVAL_SECONDS),
            ): vol.All(
                vol.Coerce(int),
                vol.Range(min=MIN_POLL_INTERVAL_SECONDS, max=MAX_POLL_INTERVAL_SECONDS),
            ),
        }
    )


_MUTABLE_EVENTS = (
    "charge_started",
    "charge_not_started",
    "bypass_detected",
    "evse_no_power",
    "charge_stalled",
    "end_soc_requested",
    "source_login_expired",
)


class EvPlugChargingConfigFlow(config_entries.ConfigFlow, domain=DOMAIN):
    VERSION = CONFIG_VERSION

    def __init__(self) -> None:
        self._data: dict[str, Any] = {}

    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Pick the telemetry source -- or none at all (sources/manual.py).
        Adding another is a config-flow step and a registry line, not a
        rework (see sources/__init__.py)."""
        if user_input is not None:
            self._data[CONF_SOURCE_TYPE] = user_input[CONF_SOURCE_TYPE]
            return await self._async_step_for_source()

        return self.async_show_form(step_id="user", data_schema=SOURCE_SCHEMA)

    async def _async_step_for_source(self) -> FlowResult:
        source_type = self._data[CONF_SOURCE_TYPE]
        if source_type == SOURCE_TYPE_PSACC:
            return await self.async_step_psacc()
        if source_type == SOURCE_TYPE_NONE:
            # Nothing to configure and nothing to connection-test.
            return await self.async_step_actuator()
        # Unreachable while every SOURCE_LABELS entry has a branch, but keeps the
        # failure explicit if a registry entry ever lands without a step.
        return self.async_abort(reason="unsupported_source")

    async def async_step_psacc(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """PSACC's own fields, connection-tested before moving on so a wrong
        URL or vehicle ID is caught here rather than three retries into the
        first poll."""
        errors: dict[str, str] = {}
        if user_input is not None:
            source_cls = get_source_class(SOURCE_TYPE_PSACC)
            try:
                info = await source_cls.async_validate(self.hass, user_input)
            except SourceConnectionError:
                errors["base"] = "cannot_connect"
            except SourceLoginExpired:
                errors["base"] = "login_expired"
            except SourceNoVehicleData:
                errors["base"] = "no_vehicle_data"
            except SourceResponseError:
                errors["base"] = "invalid_response"
            else:
                _LOGGER.debug(
                    "Source connection test OK: soc=%s status=%s",
                    info.get("soc"),
                    info.get("charging_status"),
                )
                self._data.update(user_input)
                return await self.async_step_actuator()

        return self.async_show_form(
            step_id="psacc", data_schema=PSACC_SCHEMA, errors=errors
        )

    async def async_step_actuator(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """The plug. Source-agnostic, hence its own step -- a second source
        reuses it unchanged."""
        if user_input is not None:
            self._data.update(user_input)
            return await self.async_step_advanced()

        return self.async_show_form(step_id="actuator", data_schema=ACTUATOR_SCHEMA)

    async def async_step_advanced(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        if user_input is not None:
            data = {**self._data, **user_input}
            await self.async_set_unique_id(self._unique_id_for(data))
            self._abort_if_unique_id_configured()
            return self.async_create_entry(title=self._title_for(data), data=data)

        return self.async_show_form(
            step_id="advanced", data_schema=_advanced_schema({})
        )

    @staticmethod
    def _unique_id_for(data: dict[str, Any]) -> str:
        source_type = data.get(CONF_SOURCE_TYPE, SOURCE_TYPE_PSACC)
        if source_type == SOURCE_TYPE_PSACC:
            return f"{source_type}::{data[CONF_PSACC_URL]}::{data[CONF_VIN]}"
        if source_type == SOURCE_TYPE_NONE:
            # No vehicle to identify; the plug is what makes two entries
            # distinct (two cars, two plugs).
            return f"{source_type}::{data[CONF_PLUG_SWITCH]}"
        return f"{source_type}::{data.get(CONF_VIN, '')}"

    @staticmethod
    def _title_for(data: dict[str, Any]) -> str:
        vehicle = data.get(CONF_VIN)
        return f"EV Plug Charging ({vehicle})" if vehicle else "EV Plug Charging"

    @staticmethod
    @callback
    def async_get_options_flow(
        config_entry: config_entries.ConfigEntry,
    ) -> "EvPlugChargingOptionsFlow":
        return EvPlugChargingOptionsFlow()


def _notify_target_options(hass) -> list[selector.SelectOptionDict]:
    """Union of both things Home Assistant calls a notify target, each
    labelled so the difference is visible in the picker rather than
    discovered the night a critical alert doesn't arrive.

    LEGACY services (`notify.<service>`, e.g. what mobile_app has always
    registered) accept the full title/message/target/data payload, so
    they are the only targets that can carry the critical-alert channel
    notify.py uses for overheat_cutoff and aux_battery_critical.

    Notify ENTITIES (`notify.*` in the entity registry -- some platforms,
    and newer mobile_app builds, create these) only accept message/title
    via `send_message`; picking one degrades every critical push it would
    otherwise have received. Labelled accordingly so that trade is visible
    at selection time, not discovered later.

    `send_message` itself is excluded from the legacy list -- it is the
    entity-service action, not a target.
    """
    options: list[selector.SelectOptionDict] = []

    services = hass.services.async_services().get("notify", {})
    for service in sorted(services):
        if service == "send_message":
            continue
        options.append(
            selector.SelectOptionDict(
                value=f"notify.{service}",
                label=f"{service} -- rich payload (critical alerts work)",
            )
        )

    for entity_id in sorted(hass.states.async_entity_ids("notify")):
        options.append(
            selector.SelectOptionDict(
                value=entity_id,
                label=f"{entity_id} -- notify entity (no critical alerts)",
            )
        )

    return options


class EvPlugChargingOptionsFlow(config_entries.OptionsFlow):
    """No `__init__` on purpose: `OptionsFlow` provides `self.config_entry`
    as a property, populated by the flow manager right after construction
    (not available yet inside `__init__`, but fine from `async_step_init`
    onward). Assigning it manually here used to work through a
    compatibility shim -- HA's own `config_entry.setter` -- but that shim
    was scheduled for removal in 2025.12 and is gone by the time this runs
    on a real instance, turning every Options open into a 500."""

    async def async_step_init(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        if user_input is not None:
            return self.async_create_entry(title="", data=user_input)

        defaults = {**self.config_entry.data, **self.config_entry.options}
        schema = _advanced_schema(defaults).extend(
            {
                vol.Optional(
                    CONF_NOTIFY_TARGETS, default=defaults.get(CONF_NOTIFY_TARGETS, [])
                ): selector.SelectSelector(
                    selector.SelectSelectorConfig(
                        options=_notify_target_options(self.hass),
                        multiple=True,
                        mode=selector.SelectSelectorMode.DROPDOWN,
                        # A target picked earlier can be temporarily
                        # unavailable (a phone off the network) when this
                        # form happens to render -- custom_value lets it
                        # stay in the list rather than being silently
                        # dropped because it wasn't in today's options.
                        custom_value=True,
                    )
                ),
                vol.Optional(
                    CONF_MUTED_EVENTS,
                    # An event that no longer exists (soc_confirm_requested)
                    # would fail the selector's validation on save.
                    default=[
                        e for e in defaults.get(CONF_MUTED_EVENTS, []) if e in _MUTABLE_EVENTS
                    ],
                ): selector.SelectSelector(
                    selector.SelectSelectorConfig(
                        options=list(_MUTABLE_EVENTS),
                        multiple=True,
                        mode=selector.SelectSelectorMode.DROPDOWN,
                    )
                ),
            }
        )
        return self.async_show_form(step_id="init", data_schema=schema)
