"""Shared fixtures for the pure core.

These tests import custom_components.ev_plug_charging.{core,window,estimate,
plug,store,models,const,...} directly, with no Home Assistant installed --
that is the point of those modules having zero HA imports. This conftest
adds the package root to sys.path and provides a small Inputs builder so
each test stays readable.
"""
from __future__ import annotations

import sys
from datetime import date, datetime, time, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "custom_components"))

from ev_plug_charging.models import (  # noqa: E402
    ChargeMode,
    Inputs,
    PlugObserved,
    Reading,
)

DAY = date(2026, 9, 12)


def dt(hour: int, minute: int = 0, second: int = 0, day: date = DAY) -> datetime:
    return datetime.combine(day, time(hour, minute, second), tzinfo=timezone.utc)


class InputsBuilder:
    """`base_inputs().set(now=..., plug=PlugObserved.ON).build()`."""

    def __init__(self) -> None:
        self._kwargs = dict(
            now=dt(23, 0),
            mode=ChargeMode.SMART,
            enabled=True,
            target_soc=80.0,
            min_soc_override=15.0,
            window_start=time(23, 0),
            window_end=time(7, 0),
            window_open_edge=False,
            window_close_edge=False,
            power_threshold_w=50.0,
            overheat_protection=True,
            temp_limit_c=65.0,
            telemetry=Reading(60.0, dt(22, 55)),
            source_reachable=True,
            car_charging=False,
            car_charge_finished=False,
            plugged=True,
            manual=None,
            plug=PlugObserved.OFF,
            plug_power_w=0.0,
            plug_temp_c=30.0,
            energy_meter_kwh=None,
            capacity_kwh=50.0,
            efficiency=0.8,
        )

    def set(self, **kwargs) -> "InputsBuilder":
        self._kwargs.update(kwargs)
        return self

    def build(self) -> Inputs:
        return Inputs(**self._kwargs)


def base_inputs() -> InputsBuilder:
    return InputsBuilder()
