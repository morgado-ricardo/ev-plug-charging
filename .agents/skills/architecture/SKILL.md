---
name: architecture
description: Load before changing core.py, window.py, estimate.py, plug.py, learn.py, the coordinator, or anything that spans layers. Explains the layer boundaries, the three machines and what each owns, why step()'s priority ladder is ordered the way it is, and the invariants a diff must not regress.
---

# Architecture

## Layers

```
 pure core                  sources                coordinator         entity platforms
 (models, core, window,     (sources/*.py)         (coordinator.py)    (sensor.py, switch.py, …)
  estimate, plug, store,
  source, prompt)
```

Dependencies point one way: platforms read the coordinator; the coordinator
calls sources and the core; the core imports only the standard library and
itself (`tests/test_requirements.py` checks that statically).

## The contract: `step(state, inputs) -> (state, Decision)`

`core.step()` is **pure and total**: same state and inputs in, same output,
no clock, no I/O, never raises on a reachable input. `CoreState` is the
whole memory of the integration; `Inputs` is a snapshot of the world at one
tick; `Decision` is what to do (plug action, events, the reason in words).

`CoreState` is four machines plus a few counters:

| Machine | Module | Owns | Survives |
|---|---|---|---|
| `WindowState` | `window.py` | Which occurrence we're in (by its open datetime), its result (PENDING → CHARGING → DONE with a reason), a person's override (OFF/ON), and one-per-occurrence notification latches. | Until the next occurrence opens; `reopen()` restarts the charge within it. |
| `EstimateState` | `estimate.py` | The starting reading (SoC, time, source), a monotonic energy accumulator from our plug's meter, a short (time, energy) trail. | Across nights. Only a newer reading rebases it. |
| `PlugState` | `plug.py` | Observed state (ON/OFF/UNKNOWN), our last command and when, whether we own the current state, the stall stage, the overheat latch. | Restored with `observed=UNKNOWN`. |
| `LearnState` | `learn.py` | The charge being measured (IDLE → CHARGING → ENDED: start level and energy, last current, a candidate telemetry end, whether the end question was sent), the efficiency samples, and the last measured charge for the deviation sensor. | Across nights. Only the reset button clears the samples. |

Each machine has small, separately tested functions (`tests/test_machines.py`,
`tests/test_learn.py`). `step()` composes them; it is the only place that
knows about all four.

### Why one result per occurrence

The old design inferred "done" from timestamps and latches that each had
their own lifetime, and they drifted apart (R17: an 08:00 completion
blocked the 22:00 window). Now the occurrence is an explicit value. A new
open datetime resets the result; so does `window.reopen()`, on evidence
that the car needs charging after all (R20–R22). Nothing else does. A restart, a slow poll,
or a re-read settings value that computes the *same* occurrence keeps it —
which is why the coordinator restores the window settings from the store
before its first refresh.

### Why the estimate is energy-driven

The car's SoC arrives rarely, late, or not at all (in R18 a revoked
cloud token took PSACC offline for a whole night). Our plug's energy meter never is. So
the estimate is `start_soc + (energy − energy at the start) × efficiency /
capacity × 100`, and readings only move `start_*`. A reading is matched to
the energy *at its own timestamp* via the trail, so a reading that arrives
30 minutes late is not credited with 30 minutes of charge it already
includes.

## The priority ladder in `step()`, ordered by safety

1. **Overheat** — latched only while the plug is on and drawing; unlatches
   5 °C under the limit. Forces the plug off and the master switch off.
   Always wins, even when disabled.
2. **Not enabled** — observes and reports, never actuates.
3. **Emergency low SoC** (Smart only) — charge now, unless a person said
   off for this occurrence.
4. **In window** — person override, then DONE, then the stall cycle's off
   phase, then Timed (always on), then Smart: no estimate → wait and push
   once after the grace; at target → done; else on (saying so once if the
   source is unreachable). After that, the stall supervisor watches the
   current.
5. **Out of window** — on closing, a not-done occurrence that drew power
   becomes done(`window_closed`) with a shortfall push. Then turn off a
   plug we own; leave a person's plug alone.

Person edges (`plug.observe` saw a change we didn't command) are applied
before the ladder, so a person switching off is honoured on the same tick.

## The stall supervisor

Only for an occurrence that *has drawn* current. After
`STALL_FIRST_SECONDS` without current: if the car says it's finished, done
(`car_finished`); otherwise power-cycle (off `STALL_OFF_SECONDS`, on), up
to `STALL_MAX_CYCLES` times with `STALL_RETRY_SECONDS` between; then done
(`stalled`), off, one push. Current coming back at any point clears the
stage. A car that never drew is reported once (`evse_no_power`) and never
cycled.

## The coordinator is a funnel, not a brain

`coordinator.py`, under one `asyncio.Lock` per tick: fetches telemetry,
**then** reads the clock (a slow fetch must not produce an old `now`),
reads the plug tri-state (`unavailable` → UNKNOWN), builds `Inputs`, calls
`step()` once, actuates (`blocking=True`, exceptions caught), persists
state and settings, dispatches events. Plug state-change events trigger a
re-evaluation without a fetch. It contains no charging policy of its own.

Entities never let the coordinator guess an `entity_id` by formatting a
string — **Home Assistant derives entity IDs from the display name, not
from `unique_id`**. Entities push their value into `RuntimeSettings` via
`request_settings_update()`. See `home-assistant-conventions`.

## Invariant checklist for a diff touching this layer

- [ ] Still zero HA/third-party imports in the pure core.
- [ ] UNKNOWN never produces a plug edge (R18 restart).
- [ ] `now` never goes backwards inside `step()` (R18 late poll).
- [ ] Only a new occurrence or `window.reopen()` resets the window result (R17, R18), and a drop under `REOPEN_MIN_DROP_SOC` never reopens (R20).
- [ ] Only a newer reading rebases the estimate; energy never decreases (R8, R11).
- [ ] `working_efficiency ≤ prior × EFFICIENCY_MAX_GAIN` (the 26-point incident).
- [ ] Only OUR plug's power marks a charge as drawn (R15).
- [ ] Only a telemetry reading or an answer to the end-of-charge push ends a measured charge; a typed level never does (R19).
- [ ] `tests/test_features.py` passes in full — R1 through R22, with no
  edits to the scenarios themselves — and so does the window invariant
  in `tests/test_step.py`.
