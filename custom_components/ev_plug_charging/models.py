"""Shared value types for the pure core (window.py, estimate.py, plug.py,
core.py). Zero Home Assistant imports: this module, and everything that
imports only from it, is unit-testable with plain pytest.

The persisted state is four small, self-contained machines:

- WindowState: which window occurrence we are in, and its result.
- EstimateState: a starting point (SoC, time, source) plus the energy the
  plug has measured since.
- PlugState: what we last commanded, what we last observed, and the
  stall/override bookkeeping for this occurrence.
- LearnState: the charge being measured for efficiency, and what whole
  charges have measured so far.

Each machine is advanced by a pure function of (its own state, inputs); the
only thing that combines them is core.step().
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, time
from enum import Enum
from typing import Any, Mapping, Optional


class ChargeMode(str, Enum):
    SMART = "smart"
    TIMED = "timed"


class PlugAction(str, Enum):
    ON = "on"
    OFF = "off"
    UNCHANGED = "unchanged"


class PlugObserved(str, Enum):
    """What the plug's switch entity says. UNKNOWN covers 'unavailable',
    'unknown' and a missing entity -- e.g. the minute after an HA restart,
    before the Shelly integration has loaded. UNKNOWN never produces an
    edge: a switch that goes unknown -> on was not switched by anyone."""

    ON = "on"
    OFF = "off"
    UNKNOWN = "unknown"


class ChargeSource(str, Enum):
    """How the car is being powered right now. `bypass` means the car is
    charging but not through our plug, so we cannot stop it."""

    PLUG = "plug"
    BYPASS = "bypass"
    PLUG_IDLE = "plug_idle"
    NONE = "none"


class ChargingStatus(str, Enum):
    """What the plug is doing right now and why, for a person reading a
    dashboard. Display only: nothing decides from it. Every value needs a
    state string in strings.json and both translations (tested)."""

    CHARGING = "charging"
    CHARGING_TIMED = "charging_timed"
    CHARGING_UNCONFIRMED_SOC = "charging_unconfirmed_soc"
    EMERGENCY_CHARGING = "emergency_charging"
    SWITCHING_ON = "switching_on"
    PLUG_ON_NO_POWER = "plug_on_no_power"
    PLUG_ON_CAR_NOT_DRAWING = "plug_on_car_not_drawing"
    CAR_FINISHED = "car_finished"
    TARGET_REACHED = "target_reached"
    CHARGED_THIS_WINDOW = "charged_this_window"
    AT_TARGET = "at_target"
    OVERHEAT = "overheat"
    MANUAL_OFF = "manual_off"
    WAITING_FOR_SOC = "waiting_for_soc"
    DISABLED = "disabled"
    WAITING_FOR_WINDOW = "waiting_for_window"
    WINDOW_CLOSED = "window_closed"
    OUTSIDE_WINDOW_MANUAL = "outside_window_manual"
    RESTART_SAFETY_OFF = "restart_safety_off"
    BYPASS = "bypass"
    IDLE = "idle"


class Result(str, Enum):
    """A window occurrence's result. DONE holds until the next occurrence
    opens, or until window.reopen(): evidence that the car needs charging
    after all, or a person asking. A restart, a flicker, a stale reading or
    a point of drift can never take it back."""

    PENDING = "pending"
    CHARGING = "charging"
    DONE = "done"


class LearnPhase(str, Enum):
    """Where learn.py is in measuring one charge."""

    IDLE = "idle"  # no charge being measured
    CHARGING = "charging"  # current flowing from a known starting level
    ENDED = "ended"  # current stopped: waiting for the level it ended at


class Override(str, Enum):
    """A person's switch action inside the window. It wins for the rest of
    the occurrence."""

    NONE = "none"
    OFF = "off"  # they switched it off: we leave it off
    ON = "on"  # they switched it on while we wanted it off: we leave it on


@dataclass(frozen=True)
class Reading:
    """A state of charge and the moment it describes."""

    soc: float
    at: datetime


# --------------------------------------------------------------------------- #
# Machine states
# --------------------------------------------------------------------------- #


@dataclass(frozen=True)
class WindowState:
    occurrence: Optional[datetime] = None  # open time of the current/last occurrence
    closed: bool = True  # the occurrence above has been closed out
    result: Result = Result.PENDING
    done_reason: Optional[str] = None
    done_at: Optional[datetime] = None
    done_soc: Optional[float] = None  # the level at done_at that a later drop is measured from
    # "Re-evaluate charge" was pressed then: at target, ask rather than trust
    # any reading older than this
    recheck_at: Optional[datetime] = None
    override: Override = Override.NONE
    # one-per-occurrence notification latches
    started_notified: bool = False
    not_started_notified: bool = False
    evse_no_power_notified: bool = False
    # an automation claimed the completion push (mark_completion_notified)
    complete_claimed: bool = False
    # power was seen flowing through our plug this occurrence
    saw_power: bool = False
    charge_started_at: Optional[datetime] = None  # first current this occurrence
    charging_since: Optional[datetime] = None  # current flowing continuously since
    energy_at_open: float = 0.0  # EstimateState.energy_kwh when it opened


@dataclass(frozen=True)
class EstimateState:
    """The estimate is start_soc plus the energy measured since, converted
    with the learned efficiency. It is replaced only by a newer trusted
    reading (telemetry or a person); it never moves backwards otherwise."""

    start_soc: Optional[float] = None
    start_at: Optional[datetime] = None
    start_source: Optional[str] = None  # "telemetry" | "manual"
    start_energy_kwh: float = 0.0  # energy_kwh at the start point
    energy_kwh: float = 0.0  # monotonic accumulator of plug energy
    last_meter_kwh: Optional[float] = None  # last raw meter value seen
    trail: tuple[tuple[datetime, float], ...] = ()  # (time, energy_kwh), recent
    # last moment current flowed through our plug, window or not
    last_charge_at: Optional[datetime] = None
    # where the last pause of DRIVE_GAP_MIN_SECONDS or more began: a reading
    # older than this may not include driving since
    drive_gap_after: Optional[datetime] = None


@dataclass(frozen=True)
class PlugState:
    observed: PlugObserved = PlugObserved.UNKNOWN
    last_command: Optional[PlugAction] = None
    last_command_at: Optional[datetime] = None
    owned: bool = False  # we switched it on and have not switched it off since
    no_power_since: Optional[datetime] = None
    stall_stage: int = 0  # power cycles spent on this stall
    cycle_off_until: Optional[datetime] = None
    overheat_latched: bool = False
    bypass_since: Optional[datetime] = None
    bypass_notified: bool = False


@dataclass(frozen=True)
class LearnState:
    """One charge being measured (start level, energy, end level), and the
    efficiencies whole charges have measured. See learn.py."""

    phase: LearnPhase = LearnPhase.IDLE
    start_soc: Optional[float] = None
    start_at: Optional[datetime] = None
    start_source: Optional[str] = None  # "telemetry" | "manual"
    start_energy_kwh: float = 0.0
    last_current_at: Optional[datetime] = None
    end_energy_kwh: float = 0.0
    # the latest telemetry reading since the start: a candidate end level
    cand_soc: Optional[float] = None
    cand_at: Optional[datetime] = None
    cand_energy_kwh: float = 0.0
    asked: bool = False  # EVENT_END_SOC_REQUESTED sent for this charge
    asked_at: Optional[datetime] = None
    asked_window_id: Optional[str] = None  # the occurrence the question was about
    samples: tuple[float, ...] = ()
    # the last measured charge, for the deviation monitor
    last_at: Optional[datetime] = None
    last_start_soc: Optional[float] = None
    last_end_soc: Optional[float] = None
    last_predicted_soc: Optional[float] = None
    last_energy_kwh: Optional[float] = None
    last_efficiency_used: Optional[float] = None
    last_implied_efficiency: Optional[float] = None
    last_accepted: Optional[bool] = None
    last_end_source: Optional[str] = None


@dataclass(frozen=True)
class CoreState:
    window: WindowState = field(default_factory=WindowState)
    estimate: EstimateState = field(default_factory=EstimateState)
    plug: PlugState = field(default_factory=PlugState)
    learn: LearnState = field(default_factory=LearnState)
    last_tick_at: Optional[datetime] = None
    ha_started_at: Optional[datetime] = None
    last_daily_wakeup_at: Optional[datetime] = None
    charge_completed_at: Optional[datetime] = None
    last_charge_source: ChargeSource = ChargeSource.NONE
    # the last telemetry reading seen, so the freshness clock survives a
    # restart (source.restored_snapshot)
    last_telemetry: Optional[Reading] = None
    # 12V tracker (aux_battery.py), unchanged
    aux_battery_samples: tuple[tuple[str, float], ...] = ()
    aux_battery_low_since: Optional[datetime] = None
    aux_battery_low_notified: bool = False
    aux_battery_critical_notified: bool = False
    # The source said a person must log in to it again, and nothing has been
    # fetched since. Persisted so a restart does not announce it twice
    # (source.advance_login).
    source_login_expired: bool = False


# --------------------------------------------------------------------------- #
# Inputs / outputs
# --------------------------------------------------------------------------- #


@dataclass(frozen=True)
class Inputs:
    now: datetime
    mode: ChargeMode
    enabled: bool
    target_soc: float
    min_soc_override: float
    window_start: time
    window_end: time
    window_open_edge: bool
    window_close_edge: bool
    power_threshold_w: float
    overheat_protection: bool
    temp_limit_c: float
    # telemetry
    telemetry: Optional[Reading]  # None: never had one
    source_reachable: bool
    car_charging: bool
    car_charge_finished: bool
    plugged: Optional[bool]
    manual: Optional[Reading]  # a person's answer
    # plug
    plug: PlugObserved
    plug_power_w: Optional[float]
    plug_temp_c: Optional[float]
    energy_meter_kwh: Optional[float]  # raw cumulative meter; None: no sensor
    # model
    capacity_kwh: float
    efficiency: float  # working efficiency, already bounded
    ha_start_edge: bool = False
    reevaluate: bool = False  # the "Re-evaluate charge" button, for one tick
    expected_gap_min: float = 40.0
    daily_wakeup_enabled: bool = False
    daily_wakeup_time: time = time(6, 0)
    source_reports_live: bool = True
    source_supports_refresh: bool = False
    # an answer to the end-of-charge question (learn.py), if one came in
    end_answer: Optional[Reading] = None
    end_answer_window_id: Optional[str] = None  # the occurrence it answers


@dataclass(frozen=True)
class Event:
    name: str
    data: Mapping[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class Decision:
    plug: PlugAction
    force_disable: bool
    events: tuple[Event, ...]
    projected_soc: Optional[float]
    silence_minutes: float
    charge_source: ChargeSource
    charging_active: bool
    plug_delivering: bool
    soc_stale: bool
    request_refresh: bool
    reason: str
    soc: Optional[float] = None
    soc_origin: Optional[str] = None
    status: ChargingStatus = ChargingStatus.IDLE
    in_window: bool = False
    occurrence_id: Optional[str] = None
