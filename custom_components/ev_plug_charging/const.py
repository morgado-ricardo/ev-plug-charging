"""Constants for the EV Plug Charging integration.

Kept deliberately brand-neutral: nothing here names a car manufacturer.
"PSA Car Controller" (PSACC) appears only as one labelled *source type* in
the config flow, because that is the API this integration speaks -- not
because the logic assumes any particular vehicle.
"""
from __future__ import annotations

from datetime import time

DOMAIN = "ev_plug_charging"
PLATFORMS = [
    "select",
    "switch",
    "number",
    "time",
    "sensor",
    "binary_sensor",
    "button",
]

# v2 added CONF_SOURCE_TYPE; entries created before that are all PSACC,
# and async_migrate_entry backfills them.
# v3 replaced CONF_NOTIFY_SERVICE (one scalar target) with CONF_NOTIFY_TARGETS
# (a list) -- async_migrate_entry wraps the old value into a one-element list.
# v4 replaced CONF_CHARGE_POWER_KW (a kW figure nobody actually knows) with
# CONF_CHARGE_CURRENT_A (amps, what's printed on the EVSE/granny cable), and
# hid CONF_CHARGE_EFFICIENCY behind CONF_EFFICIENCY_PRIOR -- no longer asked
# for, since nobody knows it either. async_migrate_entry converts the old kW
# figure to the equivalent amps at 230V and carries the old efficiency value
# forward unchanged as the new prior.
# v5 drops CONF_RESCUE_REFRESH_ENABLED: the rescue wakeup it switched on was
# removed, so the key is dead weight in older entries.
CONFIG_VERSION = 6

# --- Telemetry sources -------------------------------------------------------
# The state-of-charge provider is pluggable: `sources/` holds one module per
# source type, all behind sources.base.TelemetrySource. PSACC is the only one
# implemented today, but nothing outside sources/ knows that -- the
# coordinator and the pure core (core.py and its machines) only ever see a
# normalised TelemetrySnapshot. See sources/__init__.py for how to add one.
CONF_SOURCE_TYPE = "source_type"
SOURCE_TYPE_PSACC = "psacc"
# No vehicle telemetry at all: the only state of charge is one a person
# supplies (sources/manual.py). Persisted in config entries -- never rename.
SOURCE_TYPE_NONE = "none"

# --- Config flow: PSACC source step -----------------------------------------
CONF_PSACC_URL = "psacc_url"
CONF_VIN = "vin"

DEFAULT_PSACC_URL = "http://homeassistant.local:5000"

# The two charging-status strings used to be config-flow fields
# (charging_state_string / charge_finished_state_string), on the (wrong)
# assumption that different PSACC deployments might spell them differently.
# They don't: Stellantis' Connected Car API defines charging.status as a
# closed, Swagger-generated enum with exactly five values, identical for
# every vehicle brand and every deployment. Now hardcoded in
# sources/psacc.py, the one file that is allowed to know this.

# --- Config flow: actuator step (source-agnostic) ---------------------------
CONF_PLUG_SWITCH = "plug_switch_entity_id"
CONF_PLUG_POWER_SENSOR = "plug_power_sensor_entity_id"

# --- Config flow: advanced step ----------------------------------------------
# Required (not Optional) as of v4: it is the one thing that makes the
# efficiency prior calibratable, and asking for it up front is cheaper than
# discovering its absence later. An entry that predates this still loads
# without one -- see coordinator.py.
CONF_PLUG_ENERGY_SENSOR = "plug_energy_sensor_entity_id"
CONF_PLUG_TEMP_SENSOR = "plug_temperature_sensor_entity_id"
CONF_TEMP_LIMIT = "temperature_limit_c"
CONF_BATTERY_CAPACITY_KWH = "battery_capacity_kwh"
# v4-retired: a kW figure nobody actually knows. Read only by
# async_migrate_entry now -- nothing else should reference this key.
CONF_CHARGE_POWER_KW = "charge_power_kw"
# v4+: amps, what's printed on the EVSE or granny cable. Display only now
# (the minutes-per-percent and charge-time sensors): the estimate itself
# counts the energy the plug actually measures.
CONF_CHARGE_CURRENT_A = "charge_current_a"
# v4-retired: nobody knows their charge efficiency either, and unlike the
# amps it was never something a user could look up and enter honestly. Read
# only by async_migrate_entry now.
CONF_CHARGE_EFFICIENCY = "charge_efficiency"
# v4+: replaces CONF_CHARGE_EFFICIENCY as a fixed, hidden prior -- not asked
# for in any form. estimate.working_efficiency() calibrates away from it.
CONF_EFFICIENCY_PRIOR = "efficiency_prior"
CONF_POLL_INTERVAL = "poll_interval_seconds"

DEFAULT_TEMP_LIMIT_C = 65
DEFAULT_BATTERY_CAPACITY_KWH = 50.0
DEFAULT_CHARGE_POWER_KW = 1.84
DEFAULT_CHARGE_CURRENT_A = 8.0
DEFAULT_CHARGE_EFFICIENCY = 0.82
# Where the estimate starts until learn.py has measured whole charges.
# Measured whole charges on a home socket come out around 0.94 relative to
# the usable capacity, so 0.90 is still a little pessimistic: an error makes
# a charge run slightly past target, never stop short. async_migrate_entry
# (v6) moves an entry still on an earlier shipped default (0.82, 0.75) here;
# a value someone chose is kept.
DEFAULT_EFFICIENCY_PRIOR = 0.90
# Earlier shipped defaults, replaced by DEFAULT_EFFICIENCY_PRIOR on upgrade.
LEGACY_EFFICIENCY_PRIORS = (0.82, 0.75)
SUPPLY_VOLTAGE_V = 230.0
DEFAULT_POLL_INTERVAL_SECONDS = 120
MIN_POLL_INTERVAL_SECONDS = 60
MAX_POLL_INTERVAL_SECONDS = 600

# --- Options flow -------------------------------------------------------------
# Legacy (pre-v3): a single scalar target, e.g. "notify.mobile_app_phone" or
# "mobile_app_phone". Read only by async_migrate_entry now -- nothing else
# should reference this key.
CONF_NOTIFY_SERVICE = "notify_service"
# Legacy (pre-v5): switched the mid-charge rescue wakeup on or off. That
# wakeup no longer exists; read only by async_migrate_entry, to delete it.
CONF_RESCUE_REFRESH_ENABLED = "rescue_refresh_enabled"
# v3+: a list of targets, each either a legacy notify.<service> name or a
# notify.* entity id. See notify.py for why both forms have to be supported:
# only the legacy form can carry the critical-alert payload.
CONF_NOTIFY_TARGETS = "notify_targets"
CONF_MUTED_EVENTS = "muted_events"

# --- Runtime-tunable defaults (exposed as entities, not config) -------------
DEFAULT_TARGET_SOC = 80
DEFAULT_MIN_SOC_OVERRIDE = 15
DEFAULT_EXPECTED_GAP_MINUTES = 40
DEFAULT_POWER_THRESHOLD_W = 50
DEFAULT_WINDOW_START: time = time(23, 0)
DEFAULT_WINDOW_END: time = time(7, 0)
# Daily wakeup: the only deliberate wakeup. Between nights the estimate
# carries over from the last charge and knows nothing of driving since, so
# one fresh reading a day keeps the night's starting point honest. Off by
# default: it costs 12V charge, and the user opts into it.
DEFAULT_DAILY_WAKEUP_ENABLED = False
DEFAULT_DAILY_WAKEUP_TIME: time = time(6, 0)

# --- Timing constants --------------------------------------------------------
# After a restart, telemetry may not have been fetched yet: don't push "no
# reading" for this long.
WINDOW_START_GRACE_SECONDS = 180

# Dwell/debounce durations. Each exists because the underlying signal is
# noisy on a timescale shorter than this and acting on the noise is worse
# than acting late.
CHARGE_STARTED_NOTIFY_DELAY_SECONDS = 120
# A starting reading older than this, or older than the last charge, may
# not know about the driving since: the charge-started push then asks for
# the battery level instead of just announcing the charge.
SOC_STALE_MAX_AGE_SECONDS = 12 * 3600
# A pause in current at least this long is a chance the car was unplugged
# and driven; a shorter one (a stall cycle, the car pausing) is not.
DRIVE_GAP_MIN_SECONDS = 30 * 60
# A telemetry reading taken after the occurrence was done reopens it only if
# it is at least this many points below the level it was done at: the car was
# driven. Less is estimate error or drift, and stays done.
REOPEN_MIN_DROP_SOC = 5.0
# When the car itself stopped the charge (finished, stalled), an estimate that
# ran fast must not look like a drive: the car would not take the reopened
# charge. Its level is then taken as low as this share of the gain estimated
# since the last reading could be wrong by.
ESTIMATE_GAIN_ERROR = 0.25
BYPASS_DEBOUNCE_SECONDS = 300
EVSE_NO_POWER_DWELL_SECONDS = 300

# The car stopped drawing while we want it charging (the plug is on, below
# target). Power-cycle the plug: after STALL_FIRST_SECONDS without current,
# off for STALL_OFF_SECONDS and back on; if still nothing after
# STALL_RETRY_SECONDS, once more; then give up after STALL_GIVE_UP_SECONDS
# and mark the occurrence done(stalled).
STALL_FIRST_SECONDS = 300
STALL_OFF_SECONDS = 30
STALL_RETRY_SECONDS = 900
STALL_GIVE_UP_SECONDS = 300
STALL_MAX_CYCLES = 2

# How long after WE command the plug an observed change is still ours
# rather than a person's. The state change normally arrives within a
# second; bounded only so a command that silently failed can't make us
# ignore a real person forever.
OWN_COMMAND_GRACE_SECONDS = 300
# Don't repeat the same command while the switch catches up.
COMMAND_REPEAT_SECONDS = 60

# Overheat cutoff hysteresis, to avoid oscillating re-notify once cut.
OVERHEAT_HYSTERESIS_C = 5.0

# Efficiency learning -- see learn.py. One sample per whole charge: the
# level it started from, the level it ended at, and the energy between.
EFFICIENCY_MIN_SAMPLES = 3
EFFICIENCY_SAMPLE_WINDOW = 5
# A measurement outside this band is treated as a bad reading, not a real
# efficiency -- rejected outright, never clamped into range. The upper bound
# is above 1.0 on purpose: the factor is "% per kWh relative to the
# configured capacity", so it also absorbs a capacity that is a little too
# high (the car's 0-100 % may cover less than the nominal usable figure).
EFFICIENCY_MIN_PLAUSIBLE = 0.50
EFFICIENCY_MAX_PLAUSIBLE = 1.05
# Applied to the aggregated (median) measurement before it's used, on top
# of -- not instead of -- EFFICIENCY_MAX_GAIN below.
EFFICIENCY_DERATE = 0.95
# The one hard safety bound: the working efficiency may never exceed the
# prior by more than this factor, so the estimate can never rise more than
# 20% faster than the configured prior says, whatever telemetry claims.
EFFICIENCY_MAX_GAIN = 1.20
# Below this paired energy delta, sensor quantisation dominates.
EFFICIENCY_MIN_ENERGY_KWH = 1.0
# Readings are whole percent: a charge smaller than this is mostly rounding.
EFFICIENCY_MIN_SOC_GAIN = 10.0
# A charge that ends this close to full may have been cut short by the car
# itself, so its energy says little about efficiency.
EFFICIENCY_MAX_END_SOC = 99.0
# Current stopped this long: the charge has ended (a stall cycle is shorter).
CHARGE_END_SETTLE_SECONDS = 5 * 60
# A telemetry reading counts as a charge's end level only this long after
# current last flowed; later, the car may have been driven.
END_READING_MAX_AGE_SECONDS = 6 * 3600
# An answer to the end-of-charge question counts only this long after the
# question was sent: later, the car may have been driven before the person
# read it. Long enough to answer over breakfast.
END_ANSWER_MAX_AGE_SECONDS = 3 * 3600

# 12V auxiliary-battery health -- see aux_battery.py for the bands.
AUX_BATTERY_HEALTHY_THRESHOLD = 70.0
AUX_BATTERY_LOW_THRESHOLD = 50.0
AUX_BATTERY_CRITICAL_THRESHOLD = 30.0
AUX_BATTERY_LOW_DWELL_SECONDS = 6 * 3600  # so one cold morning isn't an alert
AUX_BATTERY_ROLLING_DAYS = 7
AUX_BATTERY_BASELINE_DAYS = 30
AUX_BATTERY_SAMPLE_WINDOW_DAYS = 30  # ring-buffer cap -- one entry per day

# --- HA events fired on the event bus ----------------------------------------
EVENT_CHARGE_STARTED = f"{DOMAIN}_charge_started"
EVENT_CHARGE_NOT_STARTED = f"{DOMAIN}_charge_not_started"
EVENT_CHARGE_COMPLETE = f"{DOMAIN}_charge_complete"
EVENT_WINDOW_SHORTFALL = f"{DOMAIN}_window_shortfall"
EVENT_SOC_STALE = f"{DOMAIN}_soc_stale"
EVENT_REFRESH_ATTEMPTED = f"{DOMAIN}_refresh_attempted"
EVENT_BYPASS_DETECTED = f"{DOMAIN}_bypass_detected"
EVENT_OVERHEAT_CUTOFF = f"{DOMAIN}_overheat_cutoff"
EVENT_EVSE_NO_POWER = f"{DOMAIN}_evse_no_power"
EVENT_SOC_FULL = f"{DOMAIN}_soc_full"
# The car stopped drawing and two power cycles did not bring it back.
EVENT_CHARGE_STALLED = f"{DOMAIN}_charge_stalled"
# The window closed on a charge that started from a typed-in level and no
# telemetry reported where it ended: what does the car show? (learn.py)
EVENT_END_SOC_REQUESTED = f"{DOMAIN}_end_soc_requested"
# Smart mode started on the last reading of an unreachable source and is
# asking whether it still holds (an FYI with answer buttons).
EVENT_RESTART_RECONCILED_OFF = f"{DOMAIN}_restart_reconciled_off"
# The source's own login to the vehicle's cloud was refused: only a person
# can fix it (source.advance_login).
EVENT_SOURCE_LOGIN_EXPIRED = f"{DOMAIN}_source_login_expired"
EVENT_AUX_BATTERY_LOW = f"{DOMAIN}_aux_battery_low"
EVENT_AUX_BATTERY_CRITICAL = f"{DOMAIN}_aux_battery_critical"

# Fired around every plug actuation, carrying the SAME Context as the
# switch.turn_on/turn_off call it brackets -- see coordinator.py's
# _act_on_decision and notify.py's async_fire_plug_actuation. This is an
# audit trail, not a reportable condition: it is fired directly, never
# through async_dispatch_events, so CONF_MUTED_EVENTS does not apply to it
# and it never triggers a push. Its only job is to give Home Assistant's
# logbook something to attribute the plug's state change to.
EVENT_PLUG_COMMANDED = f"{DOMAIN}_plug_commanded"

# Events that raise a self-clearing Repairs issue in addition to firing.
PERSISTENT_EVENTS = frozenset(
    {
        EVENT_OVERHEAT_CUTOFF,
        EVENT_BYPASS_DETECTED,
        EVENT_EVSE_NO_POWER,
        EVENT_CHARGE_NOT_STARTED,
        EVENT_RESTART_RECONCILED_OFF,
        EVENT_AUX_BATTERY_LOW,
        EVENT_AUX_BATTERY_CRITICAL,
        EVENT_SOURCE_LOGIN_EXPIRED,
    }
)

# --- Services ------------------------------------------------------------
SERVICE_MARK_COMPLETION_NOTIFIED = "mark_completion_notified"
SERVICE_REFRESH_SOURCE = "refresh_source"
SERVICE_RESET_RATE_LEARNING = "reset_rate_learning"
SERVICE_VEHICLE_COMMAND = "vehicle_command"
SERVICE_SET_SOC = "set_soc"

# The confirm-start-SoC prompt (notify.py) and its answer
# (coordinator._on_notification_action). An action id is
# "<prefix>|<entry_id>|<window_id>": the entry so two cars never answer each
# other's question, the window so a "yes" tapped the next morning cannot
# start a charge from last night's number.
SOC_ACTION_CONFIRM = "EVPC_SOC_CONFIRM"
SOC_ACTION_SET = "EVPC_SOC_SET"
SOC_PROMPT_TAG = "ev-plug-charging-soc"
# The end-of-charge question (EVENT_END_SOC_REQUESTED). Only an answer to it
# counts as a charge's end level for learning: a level typed into the number
# entity may come after driving.
SOC_ACTION_END = "EVPC_SOC_END"
END_SOC_PROMPT_TAG = "ev-plug-charging-end-soc"
SOURCE_LOGIN_TAG = "ev-plug-charging-login"
# Home Assistant companion app's event for a tapped notification action.
EVENT_MOBILE_APP_NOTIFICATION_ACTION = "mobile_app_notification_action"

# --- Abstract vehicle-command API (sources/base.py's TelemetrySource.
# supported_commands / async_vehicle_command) --------------------------------
# A CAPABILITY vocabulary, never a brand vocabulary -- see AGENTS.md's
# self-containment rule and const.py's own module docstring. These are not
# features of THIS integration; they are a transport this integration
# happens to already own (the same authenticated, timed, error-handled
# call every routine poll and the daily wakeup already use). No entity,
# no options toggle, no default behaviour is built on top of them here --
# see sources/psacc.py for the one implementation and services.py for the
# one service (ev_plug_charging.vehicle_command) that exposes them.
VEHICLE_COMMAND_WAKE = "wake"
VEHICLE_COMMAND_LOCK = "lock"
VEHICLE_COMMAND_UNLOCK = "unlock"
VEHICLE_COMMAND_HORN = "horn"
VEHICLE_COMMAND_FLASH_LIGHTS = "flash_lights"
VEHICLE_COMMAND_PRECONDITION_START = "precondition_start"
VEHICLE_COMMAND_PRECONDITION_STOP = "precondition_stop"
VEHICLE_COMMAND_CHARGE_START = "charge_start"
VEHICLE_COMMAND_CHARGE_STOP = "charge_stop"

VEHICLE_COMMANDS = frozenset(
    {
        VEHICLE_COMMAND_WAKE,
        VEHICLE_COMMAND_LOCK,
        VEHICLE_COMMAND_UNLOCK,
        VEHICLE_COMMAND_HORN,
        VEHICLE_COMMAND_FLASH_LIGHTS,
        VEHICLE_COMMAND_PRECONDITION_START,
        VEHICLE_COMMAND_PRECONDITION_STOP,
        VEHICLE_COMMAND_CHARGE_START,
        VEHICLE_COMMAND_CHARGE_STOP,
    }
)

# --- Storage -------------------------------------------------------------
STORE_VERSION = 1
STORE_KEY_TEMPLATE = f"{DOMAIN}.{{entry_id}}"
