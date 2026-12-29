# EV Plug Charging

**Stop your EV charging at 80% using an ordinary smart plug.**

No wallbox, no OCPP, no charger integration. A cheap smart plug — Shelly,
TP-Link Kasa, anything exposing a `switch` and a power `sensor` — sits
between the wall and your granny cable, and this integration decides when to
switch it off.

It charges to a target state of charge, inside a window you choose, and
stops on time **without polling or waking the vehicle**.

## Why a plug instead of the car's own scheduling

The obvious alternative is the manufacturer's own app: set a target and a
schedule, and let the car manage its own charge. In practice, on a
Stellantis-platform car, that has not been reliable enough to leave
unattended:

- **The Connected Car API can fail silently.** A scheduled stop that
  depends on the car receiving and acting on a cloud command has, from
  experience, occasionally just not happened — the charge kept going to
  100% instead of stopping where it was told to. A dumb smart plug that
  physically cuts AC power cannot fail that way: if the relay is open, no
  current flows, full stop, no cloud round trip involved.
- **Checking on it costs 12 V battery.** Every status query wakes the car
  over its cellular link, and polling often enough to catch a scheduling
  failure before it matters burns more 12 V budget than it saves — the
  same cost this integration goes out of its way to avoid everywhere else
  (see below).

There's also a plain financial reason to want your own plug and your own
window, independent of the above: the cheap electricity rate here runs
22:00–08:00, and a window you fully control is a simple, reliable way to
make sure charging actually happens inside it — not whatever the
manufacturer's own scheduler happens to decide.

## The problem this actually solves

A smart plug can cut power. It cannot tell you the battery is at 80%.

And you cannot simply ask the car, because asking costs something. Every
remote query to most vehicle APIs wakes the car over its cellular link and
drains the 12 V auxiliary battery — and a flat 12 V battery immobilises the
car completely. So state of charge arrives **rarely, in bursts, and
unpredictably**: you might get a reading at 22:04, then nothing until 01:30.

Polling until you see 80% is therefore not an option. Neither is a plain
timer: charge for "about four hours" and you will overshoot on a warm night
and stop at 61% on a cold one.

**So this integration estimates.** It takes the last real reading and adds
the energy your smart plug has *measured* going into the car since then —
`last reading + kWh × efficiency ÷ capacity` — continuously, through hours
of silence, and cuts power when that estimate reaches your target. When a
fresh reading lands, it becomes the new starting point and the estimate
carries on from there. If the car's cloud is down all night, the plug's own
meter still is not: the estimate carries on from the last reading it had,
even one from yesterday's charge.

That estimate is the whole point of this integration. Everything else —
the telemetry source, the entities, the notifications — exists to feed it or
report on it.

It also stops on a **time** limit, for when you have no telemetry at all, or
the plug is occasionally used by a different car.

## The plug decides; telemetry only calibrates

**The plug's own power draw — never the car's reported charging status — is
what starts, tracks, and completes a session.** That is not a preference,
it is a hardened rule, added after a stale "still charging" status from the
vehicle API turned an empty charge window into a false "charge complete"
notification within five minutes of the window opening, with nothing
actually plugged in. Every charge start, every estimate update, and every
stop condition is now gated on the plug physically delivering current — the
car's own reported status can still classify *how* a charge is happening
(through this plug, bypassed straight into the wall, or not at all), but it
can never by itself start, extend, or end one.

State of charge comes from a pluggable **telemetry source** on top of that.
Today there is one: [PSA Car Controller](https://github.com/flobz/psa_car_controller)
(PSACC), which covers Peugeot, Citroën, DS, Opel/Vauxhall and the
PSA-platform Fiat/Jeep models. It supplies the starting points the
estimate runs from, and the readings at the end of each charge that teach
the charge efficiency — and nothing more. That learning is bounded so it
can push the stop **later** freely, but earlier only a little: see
[Efficiency learning](#efficiency-learning-and-why-it-only-slows-down-freely).

Turn telemetry off entirely and the plug still isn't useless: **`Timed`
mode needs no state of charge at all** — it charges for the window and
stops at the end of it, same physical guarantee, no estimate involved.
Losing the feed degrades the *precision* of the stop; it never touches the
*safety* of it.

PSACC is a good fit and it is what exists now, but it is not what makes any
of this useful on its own. Everything above the source works on a
*normalised snapshot*: a number, a "is it charging" flag, and a timestamp.
Nothing in the estimate, the stop, the staleness display or the
efficiency learning knows or cares where those came from.

Which means the source can be almost anything:

| Source | Status |
|---|---|
| **PSA Car Controller (PSACC)** | Supported |
| Another vehicle API (Kia/Hyundai, Tesla, …) | Not yet — the interface is ready for one |
| **You, typing in the number** | Not yet — see below |

That last one is worth stating plainly, because it shows how little this
depends on a vehicle API at all. If you tell it "the car was at 42% when I
plugged in", the estimate has everything it needs: a starting point, a
timestamp, and the plug's own energy meter. No cloud, no vehicle account, no 12 V
drain. That source is not implemented yet, but the architecture is built for
it and it would need no change to the decision logic.

For vehicle APIs generally, the estimate matters *more* than it does with
PSACC, not less. PSACC is unusually well-behaved: reading and refreshing are
separate acts, so routine reads cost the vehicle nothing. Most APIs conflate
them. The Kia/Hyundai HA integration defaults to a 10-minute poll
specifically to limit 12 V drain, and many owners stretch it to an hour — at
which point projecting between readings is the only thing that can work.

## Installation

Via [HACS](https://hacs.xyz): add this repository as a custom repository
(category: Integration), install "EV Plug Charging", restart Home Assistant.

Manually: copy `custom_components/ev_plug_charging` into your config's
`custom_components/` directory and restart.

## Setup

**Settings → Devices & Services → Add Integration → EV Plug Charging.**

**Step 1 — telemetry source.** Where the battery level comes from: PSA Car
Controller, or **No telemetry** — you tell it the state of charge when a
charge should start (see
[Telling it the state of charge yourself](#telling-it-the-state-of-charge-yourself)).

**Step 2 — the source's settings.** No telemetry has none and skips
straight to step 3. For PSACC:

| Field | What it is |
|---|---|
| PSACC base URL | e.g. `http://192.168.1.10:5000` |
| Vehicle ID (VIN) | as PSACC knows it |

The connection is tested before you can continue — one real call, showing
the state of charge and status it found — so a wrong address or vehicle ID
is caught here rather than three retries into the first poll tonight.

**Step 3 — the plug:**

| Field | What it is |
|---|---|
| Plug switch | the `switch.*` that controls power to the EVSE |
| Plug power sensor | the `sensor.*` (device class `power`) reading its draw |

**Step 4 — advanced:**

| Field | Default |
|---|---|
| Plug energy sensor | *(required — see below)* |
| Plug temperature sensor | — |
| Temperature limit | 65 °C |
| Battery capacity | 50 kWh |
| Charging current | 8 A — whatever's printed on your EVSE or granny cable |
| Poll interval | 120 s |

The plug energy sensor is the only field that isn't optional here: it's
what session cost is computed from, and there's nothing sensible to default
it to. Everything else has a working default and can be left as-is.

There's no charge-efficiency field. It's the one number in this table
nobody can actually look up, so it starts from a slightly pessimistic
internal value (0.90) rather than a guess dressed up as a setting — and
unlike capacity and current, it doesn't stay fixed: see
[Efficiency learning](#efficiency-learning-and-why-it-only-slows-down-freely)
below for how it learns from your own charges, and why it's still bounded.
Enter the battery's **usable** capacity: the car's 0–100 % covers that, not
the gross pack size.

Capacity, current and the poll interval can be changed later from
**Options**, along with notification targets and which events to mute.

## What it creates

Settings you'd want to change from a dashboard are **entities**, not buried
in config:

| Entity | Purpose |
|---|---|
| `number.*_target_soc` | Stop charging at this %. |
| `number.*_current_soc` | The state of charge as **you** read it off the car. Setting it starts a Smart charge that couldn't start without a trustworthy reading — see [below](#telling-it-the-state-of-charge-yourself). |
| `time.*_window_start` / `*_window_end` | The charging window (can wrap midnight). |
| `select.*_charge_mode` | `Smart` (stop on state of charge) or `Timed` (stop at window end, ignore state of charge). |
| `switch.*_enabled` | Master switch. Off: observes and reports, never touches the plug. |
| `number.*_minimum_soc_for_immediate_charge` | Below this %, start now and ignore the window. |
| `switch.*_overheat_protection` | Cut the charge if the plug overheats. |
| `number.*_expected_minutes_per_1%_soc_report` | How bursty your car's reporting is. Raise it if the stale warning fires on healthy nights. |
| `number.*_delivering-power_threshold` | Watts above which the plug counts as "delivering". |
| `switch.*_daily_wakeup` | Off by default. One scheduled refresh a day, so the night's estimate starts from a recent reading rather than a days-old one. Only created if the source can be asked to refresh. |
| `time.*_daily_wakeup_time` | When that fires — default 06:00. Skipped automatically if a session is already running, the reading is already fresh, or the source is unreachable. |

Read-only sensors: `*_charging_status` (**what the plug is doing and why,
in words** — e.g. *"Plug on, but no power drawn — is the car connected?"*,
*"Plug too hot — charging cut for safety"*, *"Already charged in this
window"*; attribute `decision_reason` carries the raw code), `*_battery_soc` (the reading in use — attribute
`soc_origin` says `telemetry` or `manual`), `*_projected_soc`
(the estimate — **the one that gates the stop**), `*_charge_needed`,
`*_estimated_charge_time`, `*_soc_silence`, `*_minutes_per_percent` (what
the working efficiency implies at your current), `*_charge_efficiency` (the
efficiency in use; attributes list the measured charges),
`*_estimate_deviation` (how far the last measured charge ended from what the
estimate predicted, and the efficiency that would have explained it),
`*_charge_started_at`, `*_charge_source`,
`*_last_charge_source`, `*_days_since_charge`, `*_session_energy`,
`*_monthly_energy`, `*_lifetime_energy`.

Binary sensors: `*_soc_stale`, `*_charging_bypassed`, `*_charging_active`,
`*_plug_delivering_power`, `*_plug_overheating`, `*_in_charge_window`,
`*_source_reachable`, `*_source_login_expired`
([PSACC](#when-psacc-needs-you-to-log-in-again)), `*_completion_notified`.

Buttons: `*_refresh_source`, `*_reevaluate_charge` ("Re-evaluate
charge", [below](#when-a-finished-night-starts-again)), `*_reset_rate_learning` ("Reset learned
efficiency"; a fresh install names it `*_reset_learned_efficiency`).

If your source exposes the vehicle's 12 V battery (PSACC does), four more
sensors and a binary sensor appear — see
[12 V auxiliary battery](#12-v-auxiliary-battery). With **No telemetry**,
the entities that only describe a live feed are not created:
`*_soc_silence`, `*_soc_stale`, `*_source_reachable`, `*_source_login_expired`,
`*_charging_bypassed`, the expected-report-gap number, and the refresh
button.

## Telling it the state of charge yourself

**Typing it in.** `number.*_current_soc` ("Current SoC") takes what the
car shows, at any time: on getting home at 17:00, or after plugging in at
23:00. It counts as a reading taken at that moment, so the charge starts
from it and the push below only announces the charge. It shows the value
only while it is the reading in use.

**One push per charge, when current starts flowing.** The window opening
says nothing — the car may not be home yet. Once the car has drawn
current for two minutes, `charge_started` says "Charging from 62% to
80%." If the reading the estimate started from is stale — taken before a
pause in charging of 30 minutes or more (time enough to unplug and drive),
or more than 12 hours old — the same push asks:

> Charging started from an estimate of 50% (last reading 18 Dec 18:00),
> which may not include driving since. It will stop at 80%. Still 50%?
> Confirm, or reply with what the car shows now.
>
> **[Yes, 50%]** **[Enter SoC]**

**PSACC unreachable at window open.** Smart mode switches the plug on
right away and charges from the estimate it already has — the last reading
plus whatever the plug has measured since, carried over from the last
charge if need be.

- **Nobody answers:** it charges on the estimate and stops at 80%.
- **Yes:** nothing changes.
- **A typed number:** becomes the new starting point, dated at the start
  of the charge, and the stop moves accordingly.

If the car was driven since its last reading, that estimate is too high and
the charge stops short unless someone answers — the trade-off for never
losing a whole night waiting for an answer nobody is awake to give.

**The estimate already at target, but stale** (taken before such a pause
or more than 12 hours ago, with nothing newer: the source
unreachable, PSACC serving a stale cache, the car simply asleep, or No
telemetry): it doesn't charge, but it never skips the night silently. It
says so once, a few minutes after the window opens (`charge_not_started`,
reason `estimate_stale`) — "Not charging: the estimate is 80%… but that
reading may not include driving since" — and any answer, or a newer
reading, starts the charge. A level typed in since the last charge is not
stale: at target, the night is skipped quietly.

**No reading at all, ever** (or No telemetry configured on a fresh
install): nothing starts until you answer, and the `charge_not_started`
push asks instead:

> No state-of-charge reading. Reply with the current state of charge to
> charge to 80%.

Either way the answer is a reading like any other: it becomes the
estimate's starting point and the charge stops at target exactly as a
telemetry-fed one would. Three ways to give it, all equivalent:

- the push's buttons (companion-app `notify.<device>` targets only — a
  `notify.*` entity can't carry buttons, so its message points at the
  dashboard instead);
- `number.*_current_soc` on a dashboard;
- the `ev_plug_charging.set_soc` service, for automations.

It is honoured until something newer replaces it: **a real reading that
arrives later wins**, and **a button tapped after the window closed is
ignored**, so "yes" the next morning can't move last night's estimate.

With **No telemetry**, every Smart charge starts this way. What you don't
get without telemetry, because each needs the car itself to report: bypass
detection, the car's own "finished" report, 12 V tracking and the daily
wakeup. The efficiency still learns, from your answers to the end-of-charge
question (see
[Efficiency learning](#efficiency-learning-and-why-it-only-slows-down-freely)). `Timed`
mode needs no state of charge at all.

> **`binary_sensor.*_in_charge_window` is display-only.** Never gate an
> automation on it. The clock tick and the window-boundary callback are
> different code paths that can momentarily disagree about a boundary
> instant, so the real decision always re-derives the window fresh. Use the
> [events](#events) instead.

## A dashboard to start from

Two ready-made dashboards ship with the repository:

| File | Needs |
|---|---|
| [`dashboard.yaml`](dashboard.yaml) | Nothing — core Home Assistant cards only |
| [`dashboard-mushroom.yaml`](dashboard-mushroom.yaml) | [Mushroom](https://github.com/piitaya/lovelace-mushroom) from HACS. Denser, nicer on a phone |

Both show reported vs. projected state of charge side by side, why the
integration last did what it did, the schedule and target, a manual
override, plug health, energy, and the feed/rate diagnostics.

**Two steps before pasting:**

1. **Rename the device to `EV`.** Settings → Devices & Services → EV Plug
   Charging → the device → pencil → name it `EV`, and say **yes** when Home
   Assistant offers to rename the entity IDs too. That turns
   `sensor.ev_plug_charging_<your_vin>_projected_soc` into
   `sensor.ev_projected_soc`, which is what these files use. (Or skip the
   rename and find-and-replace `ev_` with your own prefix.)
2. **Replace `YOUR_PLUG`.** Four entities belong to *your* plug's
   integration, not this one — the switch and the power, energy and
   temperature sensors. The energy and temperature rows are optional; delete
   them if your plug doesn't report those.

Then: open a dashboard → pencil → ⋮ → **Raw configuration editor** → paste →
Save. That replaces the whole dashboard, so use a new empty one — or paste
just the `cards:` list into a view you already have.

## Efficiency learning, and why it only slows down freely

The estimate needs one number besides capacity: how much of the energy the
plug measures ends up in the battery, as the car counts it. It starts from
a slightly pessimistic value (0.90 — losses in the on-board charger and the
cable) and learns from your own charges.

One charge, one sample: `(level at the end − level at the start) × capacity
÷ kWh the plug measured between them`. A charge starts when current flows
from a known, recent level (a reading from the car, or one you typed in)
and ends once current has been off for five minutes. Its end level is:

- **with telemetry**: the car's reading after the charge, up to six hours
  later (or its last reading during the charge, if none comes after);
- **without it**: your answer to one push, sent when the window closes —
  *"Charge window closed. The estimate is 48%. What does the car show?"* —
  with a reply field. Only that answer counts, and only within three hours
  of the question: a level typed into the dashboard, or a late answer, may
  come after the car was driven, which would teach it nonsense. The answer
  also corrects the estimate. Samples from the old per-window calibration
  are dropped on upgrade, since it ran low.

Charges that say little are recorded but not learned: under 10 points
gained, ending at 99 % or more, or a result outside 0.5–1.05. (The upper
bound is above 1 on purpose: the number is really "% per kWh against your
configured capacity", so it also absorbs a capacity that's a little high.)
With at least three charges, the median of the last five, with a small
conservative derate, replaces the starting value.

That working efficiency can move **down** without limit — a slower
estimate just overshoots a little. It can move **up** at most 20% over the
starting value. The reason is asymmetry: an estimate that runs fast stops
the charge short of what you asked for, which you find out in the morning;
one that runs slow overshoots by a point or two. One of those is a real
failure; the other is a rounding error.

`*_charge_efficiency` shows the value in use and the charges it learned
from; `*_estimate_deviation` shows how far the last measured charge ended
from the estimate (car minus estimate, in points) and what efficiency would
have explained it, so drift is visible before it matters. The
**Reset learned efficiency** button (or `reset_rate_learning`) forgets
everything learned and goes back to the starting value.

## 12 V auxiliary battery

Every "don't wake the car" decision here exists to protect the vehicle's
12 V battery, so it's worth being able to see whether that's working. If
your source exposes it (PSACC does), it's tracked at no extra cost — the
reading rides on the same payload every routine poll already fetches.

| Entity | What |
|---|---|
| `sensor.*_aux_battery` | The raw reading, whenever polled. |
| `sensor.*_aux_battery_resting` | The same reading, but only while the car is at rest. Charging and driving both inflate it, so only resting samples compare meaningfully day to day. |
| `sensor.*_aux_battery_7d` | Rolling mean of one resting sample per day. The health band and the alert are computed from this — the raw reading is too noisy tick to tick to gate anything on. |
| `sensor.*_aux_battery_health` | `healthy` / `watch` / `low` / `unknown`, carrying the 7-day-vs-30-day drift as an attribute. A battery slowly losing ground while the level still looks fine is the most useful thing this can tell you. |

Plus `binary_sensor.*_aux_battery_low` (7-day average under 50% for 6+
hours) and `sensor.*_days_since_charge`. A resting reading below 30% raises
a Home Assistant Repair immediately.

For PSACC specifically: its `battery.voltage` field is **not a voltage** —
it is the 12 V battery's state of charge as a percentage. There is no true
12 V voltage anywhere in that API.

Not tracked: days since driven (needs an ignition signal with no
source-agnostic equivalent) and the 400 V traction battery's state of health
(vehicle telemetry, not charging).

## Events

Every reportable condition fires `ev_plug_charging_<name>` on the event bus,
whether or not any notification target is configured:

`charge_started` and `charge_not_started` (both carrying `last_soc`,
`last_soc_at`, `target_soc` and `window_id` — what the questions above are
built from; `charge_started` adds `stale` and `projected_soc`),
`charge_complete`,
`charge_stalled`, `window_shortfall`, `refresh_attempted`,
`bypass_detected`, `overheat_cutoff`, `evse_no_power`,
`end_soc_requested` (the end-of-charge question; carries `projected_soc`,
`start_soc`, `start_at`, `energy_kwh`, `window_id`),
`aux_battery_low`, `aux_battery_critical`,
`source_login_expired`.

`charge_complete` fires once per charge: when the estimate
reaches target, or when the car itself reports "finished". Whatever ends
the night — target, the car, a stall, or the window closing short — the
occurrence is then done and stays done until the next window opens, so you
get exactly one of `charge_complete`, `charge_stalled` or
`window_shortfall` — unless something shows the car needs charging again:

### When a finished night starts again

Only inside the window, a night that is done (or was already at target when
the window opened) starts a new charge, with its own pushes, when:

- **the car reports it was driven:** a reading taken after the night was
  done, below target and at least 5 points under the level it was done at.
  If the car itself stopped the charge, the drop must also exceed what
  the estimate could be wrong by. A point or two short is drift in the
  estimate and stays done; in Timed mode, which has no target, only the 5-point drop counts;
- **you give it a level below target** (Smart), however small the difference;
- **you switch the plug on while the estimate is below target** (Smart). It
  manages that charge like its own: it stops at target and at the window
  close;
- **you press "Re-evaluate charge"** (`button.*_reevaluate_charge`). It
  decides again from the current level, target and mode, and takes back a
  plug you had switched by hand. Use it after raising the target, after a
  stall, or after a short drive. If the estimate says the car is already at
  target it doesn't take its word for it: it asks what the car shows, and
  the answer starts the charge. It does nothing outside the window, or to a
  charge that is already running below target.

Without telemetry nothing can tell that the car was driven: type the level
in, or press the button.

The session's energy covers the whole night, both charges included.

**A car that stops drawing mid-charge** (an on-board charger that gave up,
or a remote "stop charge" from the car's cloud) is power-cycled: after 5
minutes with no current the plug goes off for 30 s and back on, which
restarts most cars; once more 15 minutes later; then it gives up, switches
off, and sends `charge_stalled`. A car that never drew any current at all
is not power-cycled — that is `evse_no_power`, and usually means the cable
isn't seated.

`refresh_attempted` carries a `trigger` field, `"daily"`.

Persistent conditions (overheat, bypass, EVSE-no-power, charge-not-started,
restart-reconciled, both 12 V alerts, an expired source login) also raise a Home Assistant **Repair**.

### When PSACC needs you to log in again

The car maker's cloud sometimes revokes PSACC's login, and only a person
can log in again. When PSACC says so, `source_login_expired` is pushed once,
a Repair stays up, and `binary_sensor.*_source_login_expired` turns on; both
clear by themselves on the first reading after you log in. Charging is not
affected beyond running on the last known level.

This needs a PSACC version whose error for `/get_vehicleinfo` says "login
expired". One that answers a bare HTTP 500 gives a logout and a cloud
outage the same answer, so it only ever shows as `*_source_reachable` off.
Nor can it be seen while PSACC goes on serving a cached reading.

### Notification targets

**Options → Notification targets** takes a list, reconfigurable at any
time without removing and re-adding the integration — add or remove a
phone and it takes effect on the next event, no restart needed.

Pick from a `notify.<device>` **service** (what most companion-app
integrations register) or a `notify.*` **entity** (what some platforms
register instead). The picker labels each option so the difference is
visible before you pick, because it isn't cosmetic:

| | Can carry `title`/`message` | Can carry the critical-alert channel |
|---|---|---|
| `notify.<device>` service | ✅ | ✅ |
| `notify.*` entity | ✅ | ❌ |

A notify **entity**'s `send_message` action only accepts `message` and
`title` — Home Assistant's own schema for it has no `data` field at all, so
passing one doesn't degrade gracefully, it fails. That means a notify
entity **cannot** carry the critical/time-sensitive channel this
integration uses for `overheat_cutoff` and `aux_battery_critical` — the
two alerts most worth breaking through a silenced phone for.

If a configured target turns out to be an entity with no matching legacy
service, the integration falls back to `send_message` automatically rather
than dropping the notification — but logs a warning once, and the two
critical events will arrive without their critical-channel data on that
target. Prefer the `notify.<device>` service for whichever phone you want
overheat and low-12V alerts to reach no matter what.

Each target fails independently: one target being unavailable (a phone off
the network, a renamed entity) never stops the others from receiving the
push.

## Services

- **`ev_plug_charging.set_soc`** — supply the state of charge (`soc`, 0–100)
  by hand; see
  [Telling it the state of charge yourself](#telling-it-the-state-of-charge-yourself).
- **`ev_plug_charging.refresh_source`** — manually request a fresh reading
  (wakes the car).
- **`ev_plug_charging.reset_rate_learning`** — forget the learned
  efficiency and go back to the starting value. Use after a vehicle or
  capacity change, or a run of wrong readings.
- **`ev_plug_charging.mark_completion_notified`** — claim tonight's
  completion push from outside, so an external automation can own the
  notification without this integration also sending one. The charge
  itself carries on to target.
- **`ev_plug_charging.vehicle_command`** — an escape hatch, not a feature:
  no entity, no dashboard card, no toggle. It exists because the integration
  already holds an authenticated, timed, error-handled connection to your
  source, and lock/unlock/horn/lights/preconditioning are just more calls
  over it. Takes `command` (`wake`, `lock`, `unlock`, `horn`,
  `flash_lights`, `precondition_start`, `precondition_stop`, `charge_start`,
  `charge_stop` — capability names, never brand names) and optional
  `params`. Fails cleanly if your source doesn't support the command; PSACC
  supports all nine.

  Two caveats. `charge_start`/`charge_stop` are **not** wired into the
  charging decisions — calling them doesn't change what the scheduler does.
  And every service here disappears if the config entry fails to load, so
  don't make this your only way to unlock the car.

## Diagnostics

Settings → Devices & Services → EV Plug Charging → ⋮ → **Download
diagnostics** gives you the full estimate, window and plug state, the
efficiency calibration, plus the last decision's reason.

## Attribution in the logbook

Every actuation is fired with its own Home Assistant `Context`, shared with
an `ev_plug_charging_plug_commanded` event fired immediately before the
`switch.turn_on`/`turn_off` call. Two consequences:

- Home Assistant's **Logbook** panel shows *"EV Plug Charging: turned the
  plug on (below_target)"* rather than an anonymous state change — the
  message names the [decision reason](#debugging-a-charge-that-didnt-start)
  that triggered it.
- The plug's **own** history/more-info logbook card gets the same line,
  via a `logbook_entry` event carrying the plug's `entity_id` — a
  describable domain event alone doesn't reach that view, because Home
  Assistant's logbook only looks at event types owned by the same
  integration as the entities being viewed, and the plug belongs to
  whichever integration created it, not this one.

This needs the `logbook` integration enabled (on by default). It only
covers actuations this integration makes — flipping the plug by hand, or
through an automation, is attributed to whatever did that, same as always.

## Debugging a charge that didn't start

There are no automations here, so there are no traces to step through. One
`step()` call per tick decides everything, and it says why.

**Start with `sensor.*_charging_status`.** Its state says, in words, what
the plug is doing and why — it combines the decision below with what is
physically happening (plug on but the car drawing nothing reads
differently from charging). For the exact branch, Developer Tools →
States → `sensor.*_charging_status` (or `sensor.*_projected_soc`),
attribute `decision_reason`:

| `decision_reason` | Means |
|---|---|
| `below_target` | It **is** charging — the plug should be on |
| `below_target_unreachable` | It **is** charging, on the estimate, with the source unreachable, and has [said so](#telling-it-the-state-of-charge-yourself) |
| `manual_off` / `manual_on` | You switched the plug off / on at target during this window; it stands down until the next one opens, or until you press [Re-evaluate charge](#when-a-finished-night-starts-again) |
| `charged_this_window` | This window's charge is done (target, the car finished, or it stalled); `*_charging_status` says which, and [this](#when-a-finished-night-starts-again) is what starts another |
| `target_reached` / `at_target` | Just reached target / was already at target when it checked |
| `stall_power_cycle` | The car stopped drawing; the plug is off for 30 s to restart it |
| `stalled` / `car_finished` | Gave up after two power cycles / the car reported it is finished |
| `waiting_for_soc` | No reading has ever been available. Won't start until you [give it one](#telling-it-the-state-of-charge-yourself) |
| `at_target_unconfirmed` | The estimate from the last charge says it's already at target, and no reading since the window opened confirms it. Not charging; it has [asked](#telling-it-the-state-of-charge-yourself) |
| `outside_window` / `outside_window_not_ours` | Outside the window; the second means the plug is on and a person switched it on. Check the window entities, and the clock |
| `window_close` / `outside_window_we_own_it` | Turning off a plug it switched on, at or after the window close |
| `emergency_low_soc` | Below the minimum, charging now regardless of the window |
| `disabled` | `switch.*_enabled` is off |
| `overheat` | The plug overheated; charging cut and the master switch turned off |
| `timed_window` | Timed mode, ignoring state of charge |

**Then turn on the per-tick log.** In `configuration.yaml`:

```yaml
logger:
  logs:
    custom_components.ev_plug_charging: debug
```

One line per tick, with everything the decision was made from:

```
tick 2026-09-19T22:45:00+01:00 | below_target -> on | estimate=69.0
(from telemetry 62.0 @ 2026-09-19 18:40:00+01:00) target=80.0 |
in_window=True | plug=on power=1800.0W | reachable=True
```

Read it left to right: the reason, what it did about it, the estimate and
where it started from, whether the window was open *at that wall-clock
time*, and what the plug is doing. Plug actuations and events are also
logged at INFO, so a charge starting or stopping shows up without opting
into debug.

**A person's switch wins for the rest of the window.** If you switch off a
plug this integration turned on, it takes that as an override and stands
down until the next window opens (`manual_off`) rather than switching it
straight back on. Switching it on again below target, or pressing
**Re-evaluate charge**, hands it back. It never mistakes its own command, or a plug that is
briefly `unavailable` after a restart, for you.

**Download diagnostics** (above) if the log doesn't answer it — that has the
estimate, the calibration and the full persisted state.

## Scope and limitations

- **One car, one plug per config entry.** Add a second entry for a second
  pairing.
- **Keep your target at or below ~80%.** Above roughly that point the car
  tapers the current and may put less of the plug's energy into the
  battery, so an estimate calibrated below it can run slightly ahead there
  and stop a point or two short.
- **No cost or tariff tracking.** Session, monthly and lifetime energy (kWh)
  are tracked; pair those with Home Assistant's own Energy dashboard and
  your supplier's pricing. Currencies and tariffs have nothing to do with
  deciding when to charge.
- **Monthly and lifetime energy don't survive a restart** — only the current
  session does. If you need durable cumulative figures, point a
  `utility_meter` at your plug's own energy sensor.
- **`Timed` mode has no state-of-charge awareness at all.** It exists for a
  plug that's sometimes used by a car with no telemetry. For a Smart charge
  without telemetry, use the **No telemetry** source.

## Development

```
pip install -r requirements-test.txt
pytest -q
ruff check custom_components/
```

The decision core (`core.py` and its four machines `window.py`,
`estimate.py`, `plug.py`, `learn.py`, plus `source.py` and `store.py`) has
**zero Home Assistant imports** and is fully testable with
plain `pytest`, with Home Assistant not installed. That's a tested property,
not a convention.

`tests/test_features.py` holds the regression scenarios (R1–R22), each
one a real failure that happened once, run as whole nights through a real
Home Assistant with a simulated car, plug and PSACC. It is the acceptance
gate for any change to the decision logic.

`tests/test_integration_setup.py` exercises the Home Assistant-facing layer
(config flow, coordinator, entity platforms) using
[`pytest-homeassistant-custom-component`](https://github.com/MatthewFlamm/pytest-homeassistant-custom-component).
It pulls in most of Home Assistant core, so those tests skip automatically
if it isn't installed — a green `pytest -q` without it does **not** mean the
Home Assistant layer works.

Contributing, or making a change with an agent?
**[`AGENTS.md`](AGENTS.md)** has the layer boundaries, the invariants a
change must not regress, and four topic skills under `.agents/skills/`.
