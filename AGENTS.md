# AGENTS.md — EV Plug Charging

Source of truth for any agent or contributor changing this repository.
`README.md` says what the integration does; this says what must not break
while changing how it does it.

## The core objective — the thing not to break

The problem is not "turn a switch on at 22:00 and off at 80%". It is that
**state of charge is expensive to fetch and arrives in bursts** — most
vehicle APIs wake the car to answer, draining its 12 V battery, so readings
land rarely and unpredictably.

So you cannot poll until the target is reached. You have to **estimate**
the state of charge, and keep estimating *correctly* through hours of
silence. The estimate is built from what this integration can always
measure itself — the energy through OUR plug — starting from the last
trusted reading: `start_soc + energy since then × efficiency / capacity`.
Live telemetry, when it arrives, only moves the starting point.

The decision core is four small machines, each owning one question, and
a `step()` that composes them:

- **window** (`window.py`) — which occurrence of the window are we in, and
  what happened in it (pending / charging / done, and why). One result per
  occurrence, held until the next one opens or `window.reopen()`.
- **estimate** (`estimate.py`) — where is the battery now: a starting
  reading plus metered energy since; rebased by every newer reading.
- **plug** (`plug.py`) — what is the switch doing, did *we* cause its last
  change or did a person, and is a stall power cycle in progress.
- **learn** (`learn.py`) — how much charge does each kWh really buy:
  measures each whole charge (start level, energy, end level) and keeps the
  samples `estimate.working_efficiency` turns into the efficiency in use.

## The asymmetry behind every default

> **Stopping a charge short of the requested target is a user-visible
> failure. Overshooting slightly is not. Waking the vehicle costs 12 V
> battery; not waking it costs nothing but a staler reading.**

When a change has to pick a direction under uncertainty, pick the side the
existing code picks. It is not arbitrary.

## Repository map

| Path | Owns | HA/third-party imports |
|---|---|---|
| `custom_components/ev_plug_charging/models.py` | Frozen dataclasses: `CoreState` (= `WindowState` + `EstimateState` + `PlugState` + `LearnState` + a few counters), `Inputs`, `Decision`, `Reading`. | None |
| `custom_components/ev_plug_charging/core.py` | `step(state, inputs) -> (state, Decision)`: the priority ladder, the stall supervisor, notifications. The decision core. | None |
| `custom_components/ev_plug_charging/window.py` | Locating the window occurrence (`locate`, edges authoritative) and its lifecycle (`advance`, `mark_done`). | None |
| `custom_components/ev_plug_charging/estimate.py` | Energy accounting, readings, the estimate itself, and the bounded working efficiency. | None |
| `custom_components/ev_plug_charging/learn.py` | Efficiency learning from whole charges: start level, energy, end level (telemetry, or the answer to the end-of-charge question), and the deviation record. | None |
| `custom_components/ev_plug_charging/plug.py` | Tri-state observation, ours-vs-a-person attribution, command de-duplication. | None |
| `custom_components/ev_plug_charging/source.py` | `TelemetrySnapshot`, and the shared freshness clock (`derive_freshness`) every source delegates to. | None |
| `custom_components/ev_plug_charging/store.py` | Persisted state across restarts (`Store`-backed, but the shape itself is plain data). | None |
| `custom_components/ev_plug_charging/aux_battery.py` | The 12 V resting-sample ring buffer and health bands. | None |
| `custom_components/ev_plug_charging/prompt.py` | The start-SoC and end-of-charge questions as plain data (`soc_prompt`, `end_soc_prompt`) and the parsing of their answers (`parse_soc_action`, `parse_soc_reply`). | None |
| `custom_components/ev_plug_charging/sources/` | `TelemetrySource` ABC (`base.py`), the registry (`__init__.py`), each concrete source (`psacc.py`, `manual.py` -- no telemetry at all). | Deferred |
| `custom_components/ev_plug_charging/coordinator.py` | `DataUpdateCoordinator` subclass: fetches, then reads the clock, gathers inputs, calls `step()` once per tick under a lock, actuates, persists, dispatches. A funnel — not where decisions are made. | Yes |
| `custom_components/ev_plug_charging/config_flow.py` | Setup wizard (source → source settings → plug → advanced) and options flow. | Yes |
| `custom_components/ev_plug_charging/{sensor,binary_sensor,switch,number,select,time,button}.py` | Entity platforms. Thin: format `Decision`/coordinator state for display, or push a setting via `request_settings_update()`. | Yes |
| `custom_components/ev_plug_charging/{notify,repairs,diagnostics,services}.py` | Event dispatch, Repairs, the diagnostics download, the services. | Yes |
| `custom_components/ev_plug_charging/logbook.py` | Describes `EVENT_PLUG_COMMANDED` for Home Assistant's logbook -- an integration platform, discovered via `manifest.json`'s `after_dependencies`, not an entity platform. | Yes |
| `custom_components/ev_plug_charging/__init__.py` | `async_setup_entry`, `async_migrate_entry`, platform wiring. | Deferred |
| `tests/test_features.py` (+ `feature_harness.py`) | R1–R22: whole nights against real Home Assistant, a simulated car, plug and PSACC. The acceptance gate. | Yes |
| `tests/test_step.py` | `core.step()`: the window invariant over a grid, the stall supervisor, completion and close. | None |
| `tests/test_machines.py` | The window, estimate and plug machines and the store codec, each on its own. | None |
| `tests/test_learn.py` | The learning machine on its own. | None |
| `tests/test_requirements.py` | Index from every core requirement to the test that pins it, plus the tests for ones that had none. | None |
| `tests/test_*.py` (most others) | Unit tests for the pure core. | None |
| `tests/test_integration_setup.py` | Config flow, coordinator, entity platforms against real Home Assistant. | Yes |
| `tests/test_source_login.py` | The expired-login alert against real Home Assistant: once per logout, across a restart, cleared by a reading. | Yes |
| `tests/test_dashboard_examples.py` | Parses `dashboard*.yaml` and the platform modules; fails if a dashboard entity ID doesn't match an entity this integration actually creates. | None |

**"None" above is a tested property, not a description.** `models.py`,
`core.py`, `window.py`, `estimate.py`, `plug.py`, `learn.py`, `source.py`, `store.py`,
`aux_battery.py` and `prompt.py` must import nothing from `homeassistant` and nothing
third-party. That is what lets the decision core be unit-tested with Home
Assistant not even installed. `sources/psacc.py` and `__init__.py` need
HA/`aiohttp` types but defer those imports into function bodies (with
`TYPE_CHECKING` for annotations) for the same reason.

## The rules that hold everywhere

- **The pure-core zero-import property above.** Don't "tidy" a deferred
  import up to module scope.
- **A routine read must never be able to wake the vehicle.** For PSACC that
  means `?from_cache=1` is never dropped from a poll.
- **The only deliberate wakeup is the opt-in daily one**, at most once a
  day. The mid-charge rescue wakeup is gone: the estimate is driven by
  measured energy, so a silent feed no longer leaves the charge blind.
- **Fail closed, but never fail silent.** With no estimate at all (never a
  reading), Smart does not start — and pushes once the grace expires (R6).
  With an *unreachable* source, the estimate carried over from the last
  charge is a real starting point, just unconfirmed: Smart starts on it,
  and the same estimate stops the charge at target if nobody answers
  (R16). Waiting for an answer costs the whole night when nobody is awake
  to give one.
- **A push is about a charge, not about a clock.** The window opening says
  nothing; the car may not even be home. The one push for a night's charge
  is `charge_started`, once current has flowed for
  `CHARGE_STARTED_NOTIFY_DELAY_SECONDS`. It asks for the battery level
  (with buttons) only when the starting reading is stale — taken before
  a pause in current of `DRIVE_GAP_MIN_SECONDS` or more (time enough to
  unplug and drive), or older than `SOC_STALE_MAX_AGE_SECONDS`
  (`estimate.is_stale`). A charge that simply keeps running, across the
  window opening or not, is not a pause. The exceptions are nights that would otherwise
  be skipped in silence: no reading at all (R6), or a stale estimate
  already at target (`charge_not_started`, reason `estimate_stale`).
- **A level typed in counts whenever it is typed.** A person enters what
  the car shows on getting home, at 17:00 or 23:00; staleness is about
  when the reading was taken relative to the last pause in charging,
  never relative to the window.
- **Every newer trusted reading rebases the estimate; nothing else moves
  it backwards.** Telemetry and a person's answer are both readings; the
  newer one wins, and a person wins a tie. "Set to X%" while charging is
  dated at the charge start (`prompt.confirm_reading_at`). A cached reading
  that didn't change is not newer and never moves anything (R8).
- **Time never runs backwards.** The coordinator reads the clock *after*
  the fetch, under a lock, and `step()` clamps `now` to the last tick: a
  slow poll dated before the window close must never be evaluated as if it
  were still inside it (R18).
- **Unknown is not off.** After a restart the plug's switch reads
  `unavailable` for a few seconds. `plug.observe` never makes an edge from
  UNKNOWN, so a restart is never mistaken for a person switching the plug
  off and on (R18 — this happened: a latched manual-off and a reset
  session).
- **Never gate an actuation on a `now()`-derived display sensor.** Two code
  paths computing "are we in the window" independently (the tick vs. a
  boundary callback) can momentarily disagree. `step()` always re-derives
  the window from timestamps, with the boundary callbacks authoritative.
- **OUR plug's power draw is the sole authority on `charging_active`** --
  never the car's own reported status alone. The car's status is real
  evidence for `charge_source`/bypass detection and for notifications, but
  a cached "charging" with nothing plugged into our socket must never
  start a charge, advance the estimate, or complete one on its own
  (R15: this happened -- a stale API status turned an empty charge window
  into a false "charge complete" five minutes after it opened).
- **Learning may only make the estimate slower, never faster than the
  prior allows:** `estimate.working_efficiency` is the prior until
  `EFFICIENCY_MIN_SAMPLES` charges, then the median of the last samples ×
  0.95, capped at the prior × `EFFICIENCY_MAX_GAIN` (1.20). A fast-biased
  estimate stops a charge short of what was asked — this has happened, 26
  points short — and the cap is why it can't again.
- **One whole charge, one sample** (`learn.py`). The start is the
  estimate's starting reading when current begins (only if it isn't
  stale); the end is a telemetry reading after the charge (within
  `END_READING_MAX_AGE_SECONDS`), or, for a typed-in start with no
  telemetry, **only an answer to the end-of-charge push**
  (`EVENT_END_SOC_REQUESTED`, sent once at window close), for that
  occurrence and within `END_ANSWER_MAX_AGE_SECONDS`. A level typed into
  the number entity never ends a charge: it may come after driving.
  A pause shorter than `DRIVE_GAP_MIN_SECONDS` is the same charge. Every
  measured charge is recorded for the deviation sensor, learned or not.
- **A car that stops drawing mid-charge is power-cycled, then left
  alone.** After `STALL_FIRST_SECONDS` without current, the plug goes off
  for `STALL_OFF_SECONDS` and back on; once more after
  `STALL_RETRY_SECONDS`; then the occurrence is done(`stalled`), the plug
  goes off, and the user is told once (R18). A car that never drew at all
  is not a stall: it is reported (`evse_no_power`), never cycled (R10).
- **A done occurrence reopens only on evidence the car needs charging**
  (`window.reopen`, decided in `step()`, inside the window only): telemetry
  taken after it was done and `REOPEN_MIN_DROP_SOC` (5) or more below
  `done_soc`, the level it was done at (R20 — this happened: at target when
  the window opened, driven, and left uncharged all night); a person's
  answer below target; a person switching the plug on below target, which
  we then manage (R21); or the "Re-evaluate charge" button (R22). When the car
  stopped itself (finished, stalled), `done_soc` allows for the estimate
  having run fast (`ESTIMATE_GAIN_ERROR`). Less than the threshold is drift and **must not** resume a charge: that is a
  decision, not an oversight. Without the fixed reference and the
  threshold, stopping on the estimate would oscillate with telemetry.
- **"Re-evaluate charge" never trusts "already at target".** Until a reading
  newer than the press (`recheck_at`), it asks instead.
- **Inside the window the plug is on, unless a named reason holds:** the
  master switch is off, the plug is overheating, a person switched it off
  during this occurrence, this occurrence is done (target, the car
  finished, or it stalled), the off phase of a stall power cycle, the
  switch's state is unknown, or (Smart) the estimate is at target or
  there is none at all. A plug left off for any other reason means no charge is
  possible at all, and nothing tells the user. This has happened: a
  completion at the 08:00 window close was counted against the window
  opening at 22:00 the same day, and Smart sat the whole night with the
  plug off (R17). `tests/test_step.py` checks the rule over a grid; a new
  in-window "off" reason is a design conversation, not a diff to that
  test's list.
- **An expired login is announced only when the source says so**
  (`SourceLoginExpired`), never inferred from errors or silence: an outage
  must not tell a person to log in. Only a successful fetch clears it, and
  it changes no charging decision.
- **The user can always see why.** `Decision.status`
  (`core.charging_status()`, shown as `sensor.*_charging_status`) puts
  the reason and what the plug is physically doing into words. A new
  `reason` needs a status that says something specific.
- **`tests/test_features.py` (R1–R22) is the acceptance gate** for any
  change to the core or the coordinator. Each scenario runs a whole night
  through real Home Assistant — restarts, slow polls and a dead cloud
  included. Every one is a real failure that already happened once. A
  scenario is never edited to make a change pass; if one is genuinely
  wrong, that's a conversation, not a diff.

## This repository is public

Everything committed or posted here — code, comments, docs, commit
messages, PR descriptions, review replies — is public. Keep the owner's
own setup out of it: the state of their accounts or credentials (an
expired token, a login to redo), personal to-dos ("log back in before
deploying"), their schedule or habits (the exact times their car charged
or was driven), their notification targets, entity names or devices, and
anything read from their Home Assistant, logs or vehicle API. Tell the
owner those things in the conversation instead.

An incident behind a regression scenario is described by what failed,
in general terms ("a restart mid-charge read the plug as switched off by
hand"), not as a diary of one person's night.

## House style

Docstrings and comments explain *why*, not just *what*, and name the
regression scenario they encode when one exists (`R6`, `R11` — these resolve
to real tests in `tests/test_features.py`). That habit is what keeps the
rationale attached to the code.

Cite only things that exist in this repository. A reference to a file,
document or section a reader here cannot open is worse than no reference at
all: it looks like provenance and delivers nothing. If a piece of reasoning
is worth keeping, write the reasoning down — don't point at something that
isn't here.

## Where to go next

- **`.agents/skills/architecture/SKILL.md`** — before changing `core.py`,
  one of the machines, or the coordinator.
- **`.agents/skills/testing/SKILL.md`** — before adding or changing a test,
  or before claiming a change is verified.
- **`.agents/skills/adding-a-telemetry-source/SKILL.md`** — before adding a
  new vehicle or telemetry provider.
- **`.agents/skills/home-assistant-conventions/SKILL.md`** — before touching
  an entity platform, the config flow, diagnostics, services or the
  manifest.
