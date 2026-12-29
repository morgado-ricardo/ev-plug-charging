"""The project's core requirements, each traced to the test that pins it.

README.md says what the integration promises and AGENTS.md says what must
never break; this file is the index from each of those promises to a test.
Requirements already pinned elsewhere are listed with the test that pins
them; the ones that had no test of their own get one below.

| Requirement | Pinned by |
|---|---|
| In the window, the plug is on unless a named reason holds | test_step.py (window invariant grid) |
| A completion in an earlier window never blocks this one | test_features.py R17 |
| Smart stops at target on measured energy, through silence | test_features.py R1, R2 |
| The charge clocks from the real charge start, not plug-on | test_features.py R4 |
| Restart past target stops immediately | test_features.py R5 |
| No reading: fail closed, but push once the grace expires | test_features.py R6, R16 |
| Bypass charging is detected and warned | test_features.py R7 |
| Every newer reading rebases the estimate; stale ones never move it | test_features.py R8 |
| Overheat cuts the charge and disables; never acts on an idle plug | test_features.py R9, test_step.py |
| A plugged car that never draws is reported, not power-cycled | test_features.py R10 |
| A flicker never resets the meter or repeats the completion | test_features.py R11 |
| Window callbacks are authoritative over a jittery clock | test_features.py R12, test_machines.py |
| Never starts outside the window | test_features.py R13 |
| Window close stops the charge and notifies, in both modes | test_features.py R14 |
| Only OUR plug's power starts / completes a charge | test_features.py R15 |
| An unreachable source: start on the estimate, push once when current flows (asking only if stale), stop at target | test_features.py R16, R15 |
| A stalled car is power-cycled twice, then the night is done | test_features.py R18, test_step.py |
| Whole charges teach the efficiency; with no telemetry, one question at window close and only its answer counts | test_features.py R19, test_learn.py |
| A restart never reads as a person switching the plug | test_features.py R18, test_machines.py |
| Time never runs backwards; a slow poll can't cross an edge | test_features.py R18, test_step.py |
| Timed charges the whole window, whatever the reading | test_step.py (window invariant grid) |
| A person's switch in the window holds for that occurrence only | test_step.py |
| Our own command is never mistaken for a person's | test_machines.py |
| Efficiency calibration bounded by EFFICIENCY_MAX_GAIN | test_machines.py |
| A routine read never wakes the car (from_cache=1) | test_source_psacc.py |
| A typed SoC becomes the starting point, unless telemetry is newer | test_machines.py, test_integration_setup.py |
| Settings survive a restart before the first evaluation | test_features.py R18 (restart tests) |
| Dashboards reference only real entities | test_dashboard_examples.py |
| An expired source login is pushed once, only when the source says so | test_source_login.py, test_source_psacc.py |
| Outside the window, a plug WE turned on is turned off | below |
| A person's plug outside the window is left alone | below |
| Emergency low SoC charges now, Smart only | below |
| Master switch off never actuates (overheat still cuts) | below |
| The pure core imports nothing from Home Assistant or third parties | below |

Retired with the redesign (December 2026): the stale-SoC push and the
rescue wakeup (R3), the learned minutes-per-percent rate and its session
cap, and "don't start on a reading older than the last charge" (the
estimate now carries over from the last charge instead).
"""
from __future__ import annotations

import ast
import sys
from pathlib import Path

import pytest

from ev_plug_charging.core import step
from ev_plug_charging.models import (
    ChargeMode,
    CoreState,
    EstimateState,
    PlugAction,
    PlugObserved,
    PlugState,
)

from conftest import base_inputs, dt

PKG = Path(__file__).resolve().parents[1] / "custom_components" / "ev_plug_charging"


def _with_estimate(soc, **plug):
    return CoreState(
        estimate=EstimateState(start_soc=soc, start_at=dt(9, 0), start_source="telemetry"),
        plug=PlugState(**plug),
        last_tick_at=dt(11, 59),
    )


# --- outside the window -----------------------------------------------------


def test_outside_window_a_plug_we_turned_on_is_turned_off():
    state = _with_estimate(50.0, observed=PlugObserved.ON, owned=True)
    _, d = step(state, base_inputs().set(now=dt(12, 0), plug=PlugObserved.ON, telemetry=None).build())
    assert d.plug is PlugAction.OFF and d.reason == "outside_window_we_own_it"


@pytest.mark.parametrize("mode", list(ChargeMode))
def test_outside_window_a_persons_plug_is_left_alone(mode):
    state = _with_estimate(50.0, observed=PlugObserved.OFF)
    _, d = step(state, base_inputs().set(now=dt(12, 0), plug=PlugObserved.ON, mode=mode, telemetry=None).build())
    assert d.plug is PlugAction.UNCHANGED and d.reason == "outside_window_not_ours"


# --- emergency ----------------------------------------------------------------


def test_emergency_low_soc_charges_outside_the_window_in_smart():
    _, d = step(_with_estimate(10.0, observed=PlugObserved.OFF),
                base_inputs().set(now=dt(12, 0), telemetry=None).build())
    assert d.plug is PlugAction.ON and d.reason == "emergency_low_soc"


def test_emergency_low_soc_is_smart_only():
    _, d = step(_with_estimate(10.0, observed=PlugObserved.OFF),
                base_inputs().set(now=dt(12, 0), mode=ChargeMode.TIMED, telemetry=None).build())
    assert d.plug is PlugAction.UNCHANGED


# --- master switch --------------------------------------------------------------


@pytest.mark.parametrize("hour", [12, 23])
@pytest.mark.parametrize("observed", [PlugObserved.ON, PlugObserved.OFF])
@pytest.mark.parametrize("soc", [10.0, 50.0, 95.0])
def test_disabled_never_actuates(hour, observed, soc):
    _, d = step(_with_estimate(soc, observed=observed, owned=True),
                base_inputs().set(now=dt(hour, 0), enabled=False, plug=observed, telemetry=None).build())
    assert d.plug is PlugAction.UNCHANGED


def test_overheat_cuts_even_when_disabled():
    _, d = step(_with_estimate(50.0, observed=PlugObserved.ON),
                base_inputs().set(enabled=False, plug=PlugObserved.ON, plug_power_w=1800.0,
                                  plug_temp_c=80.0, telemetry=None).build())
    assert d.plug is PlugAction.OFF and d.reason == "overheat"


# --- the pure core ----------------------------------------------------------

PURE_MODULES = [
    "models.py", "window.py", "estimate.py", "plug.py", "learn.py", "core.py", "source.py",
    "store.py", "aux_battery.py", "prompt.py", "const.py",
]


@pytest.mark.parametrize("module", PURE_MODULES)
def test_pure_core_imports_only_stdlib_and_itself(module):
    """AGENTS.md: these modules import nothing from homeassistant and
    nothing third-party, at any scope -- that is what lets the decision
    core run under plain pytest. Checked statically so it fails here, not
    only when someone runs tier 1 without HA installed."""
    tree = ast.parse((PKG / module).read_text())
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            names = [a.name for a in node.names]
        elif isinstance(node, ast.ImportFrom):
            if node.level:  # relative: only to another pure module
                targets = [node.module] if node.module else [a.name for a in node.names]
                for target in targets:
                    assert f"{target}.py" in PURE_MODULES, (
                        f"{module} imports .{target}, outside the pure core"
                    )
                continue
            names = [node.module or ""]
        else:
            continue
        for name in names:
            top = name.split(".")[0]
            assert top in sys.stdlib_module_names or top == "__future__", (
                f"{module} imports {name!r}"
            )
