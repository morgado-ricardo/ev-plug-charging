"""The three machines' persisted state, the efficiency calibration, and
the last decision's `reason`.

This is the one place that shows WHY the integration did what it did: which
window occurrence it is in and its result, where the estimate started from
and how much energy it has counted since, and what the plug machine last
commanded and observed.
"""
from __future__ import annotations

from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant

from .const import (
    CONF_EFFICIENCY_PRIOR,
    CONF_PSACC_URL,
    CONF_SOURCE_TYPE,
    CONF_VIN,
    DEFAULT_EFFICIENCY_PRIOR,
    DOMAIN,
    EFFICIENCY_MAX_GAIN,
    EFFICIENCY_MIN_SAMPLES,
)
from .coordinator import EvPlugChargingCoordinator
from .store import to_dict

# Anything that identifies the vehicle or the owner's network. Listed
# per-key rather than per-source because a diagnostics dump must fail
# safe: a new source's address/ID key should be added here the moment
# it is added to const.py.
TO_REDACT = {CONF_PSACC_URL, CONF_VIN}


async def async_get_config_entry_diagnostics(
    hass: HomeAssistant, entry: ConfigEntry
) -> dict[str, Any]:
    from homeassistant.components.diagnostics import async_redact_data

    coordinator: EvPlugChargingCoordinator = hass.data[DOMAIN][entry.entry_id]
    state = coordinator.state
    prior = entry.data.get(CONF_EFFICIENCY_PRIOR, DEFAULT_EFFICIENCY_PRIOR)
    samples = state.estimate.efficiency_samples

    last_decision = coordinator.last_decision

    return {
        "source": (
            coordinator.source.diagnostics()
            if coordinator.source is not None
            else {"source_type": entry.data.get(CONF_SOURCE_TYPE)}
        ),
        "config": async_redact_data(dict(entry.data), TO_REDACT),
        "options": async_redact_data(dict(entry.options), TO_REDACT),
        "state": to_dict(state),
        "telemetry": {
            "soc": coordinator._telemetry.soc if coordinator._telemetry else None,  # noqa: SLF001
            "soc_changed_at": (
                coordinator._telemetry.soc_changed_at.isoformat()  # noqa: SLF001
                if coordinator._telemetry and coordinator._telemetry.soc_changed_at
                else None
            ),
            "source_reachable": (
                coordinator._telemetry.source_reachable if coordinator._telemetry else None  # noqa: SLF001
            ),
            "used_payload_timestamp": (
                coordinator._telemetry.used_payload_timestamp if coordinator._telemetry else None  # noqa: SLF001
            ),
        },
        "efficiency_calibration": {
            "efficiency_prior": prior,
            "efficiency_working": coordinator.working_efficiency(),
            "efficiency_source": "prior" if len(samples) < EFFICIENCY_MIN_SAMPLES else "calibrated",
            "max_working": prior * EFFICIENCY_MAX_GAIN,
            "sample_count": len(samples),
            "samples": list(samples),
        },
        "last_decision": {
            "plug": last_decision.plug.value if last_decision else None,
            "reason": last_decision.reason if last_decision else None,
            "status": last_decision.status.value if last_decision else None,
            "projected_soc": last_decision.projected_soc if last_decision else None,
            "silence_minutes": last_decision.silence_minutes if last_decision else None,
            "charge_source": last_decision.charge_source.value if last_decision else None,
            "soc_stale": last_decision.soc_stale if last_decision else None,
            "in_window": last_decision.in_window if last_decision else None,
            "occurrence_id": last_decision.occurrence_id if last_decision else None,
        }
        if last_decision
        else None,
    }
