"""Feature tests: the R requirements against the whole integration in a real
(test) Home Assistant, with a simulated car, plug and PSACC and a frozen
clock (tests/feature_harness.py). These are the acceptance gate: each test
is a night as it would really happen, and asserts only what a person would
see -- the plug, the pushes, the car's true state of charge, the entities.

Window 22:00-08:00 Europe/Lisbon, Smart, target 80 %, a 50 kWh battery
charging at 1.8 kW (about 3 %/h at 85 % efficiency), unless a test says
otherwise.

R3 (no stale warning at charge start) is retired with the stale-SoC push
and the rescue wakeup it guarded: the estimate now counts the energy our
plug measures, so a quiet feed no longer needs a wakeup or a warning. R1
and R16 pin that neither push exists any more.
"""
from __future__ import annotations

from datetime import timedelta

import pytest

pytest.importorskip("pytest_homeassistant_custom_component")

from feature_harness import Car, Psacc, World, local  # noqa: E402

pytest_plugins = "pytest_homeassistant_custom_component"


@pytest.fixture(autouse=True)
def auto_enable_custom_integrations(enable_custom_integrations):
    yield


@pytest.fixture
def world(hass, freezer, aioclient_mock):
    return World(hass, freezer, aioclient_mock)


def offs(world):
    return [t for t, s in world.commands if s == "turn_off"]


def ons(world):
    return [t for t, s in world.commands if s == "turn_on"]


# --------------------------------------------------------------------------- #
# R1: no SoC reading all night (PSACC serving a frozen cache) -> the charge
# stops at target on the plug's measured energy, not at the window close
# --------------------------------------------------------------------------- #


async def test_r1_blackout_stops_at_target_on_measured_energy(world):
    world.car = Car(soc=60.0)
    world.psacc = Psacc(mode="frozen", last_soc=60, last_at=local(18, 18, 5))
    await world.start(local(18, 21, 0))
    await world.run(local(19, 8, 30), step=60)

    assert len(ons(world)) == 1 and len(offs(world)) == 1
    assert local(19, 4, 0) < offs(world)[0] < local(19, 5, 0)  # not the 08:00 close
    assert 79.0 <= world.car.soc <= 81.0
    assert len(world.events_named("charge_complete")) == 1
    for gone in ("soc_stale", "refresh_attempted", "charge_not_started", "window_shortfall"):
        assert not world.events_named(gone), gone


# --------------------------------------------------------------------------- #
# R2: healthy night, readings every 20 min -> stops within 1 % of target,
# even with a wrong efficiency prior; and the efficiency calibrates
# --------------------------------------------------------------------------- #


async def test_r2_healthy_night_stops_within_one_percent(world):
    world.car = Car(soc=55.0, efficiency=0.85)
    await world.start(local(18, 21, 0), efficiency_prior=0.75)
    await world.run(local(19, 8, 30), step=60)

    assert len(offs(world)) == 1
    assert abs(world.car.soc - 80.0) <= 1.0
    samples = world.coordinator.state.learn.samples
    assert samples and all(abs(s - 0.85) < 0.06 for s in samples)


# --------------------------------------------------------------------------- #
# R4: plug on at 22:00, cable in at 00:30 -> the charge clocks from 00:30
# --------------------------------------------------------------------------- #


async def test_r4_charge_clocks_from_the_cable_not_the_plug(world):
    world.car = Car(soc=60.0, connected=False)
    await world.start(local(18, 21, 55))
    await world.run(local(19, 0, 30), step=60)
    assert world.plug_on and world.estimate == 60.0
    assert world.entity("sensor", "charge_started_at").state in ("unknown", "None", None)

    world.car.connected = True
    await world.run(local(19, 1, 0), step=30)
    started = world.entity("sensor", "charge_started_at").state
    assert started.startswith("2026-12-19T00:30")
    assert world.estimate > 60.0


# --------------------------------------------------------------------------- #
# R5: HA down mid-charge while the car passes target -> stops on the first
# evaluation once the plug is back
# --------------------------------------------------------------------------- #


async def test_r5_restart_past_target_stops_at_once(world):
    world.car = Car(soc=70.0)
    await world.start(local(18, 21, 55))
    await world.run(local(18, 23, 30), step=60)
    assert world.plug_on

    await world.stop_ha()
    await world.run(local(19, 2, 0), step=300)  # down 2.5 h, still charging
    assert world.car.soc > 81.5
    await world.restart_ha(stopped=True)
    await world.run(world.now + timedelta(seconds=60), step=30)

    assert not world.plug_on
    assert offs(world) and offs(world)[0] <= local(19, 2, 1)
    assert len(world.events_named("charge_complete")) == 1


# --------------------------------------------------------------------------- #
# R6: HA restarts inside the window before telemetry has been fetched ->
# no "no reading" push within the grace; starts silently once it arrives
# --------------------------------------------------------------------------- #


async def test_r6_no_push_during_the_grace_then_starts_silently(world):
    world.car = Car(soc=50.0)
    world.psacc = Psacc(mode="down")
    await world.start(local(18, 23, 1))
    assert not world.plug_on
    await world.run(local(18, 23, 2), step=30)
    world.psacc.mode = "live"
    await world.run(local(18, 23, 6), step=30)

    assert world.plug_on
    assert not world.events_named("charge_not_started")


async def test_r6_pushes_once_when_no_reading_arrives(world):
    world.car = Car(soc=50.0)
    world.psacc = Psacc(mode="down")
    await world.start(local(18, 23, 1))
    await world.run(local(19, 1, 0), step=60)

    assert not world.plug_on
    assert len(world.events_named("charge_not_started")) == 1


# --------------------------------------------------------------------------- #
# R7: the car charges from the wall, not our plug -> bypass, once
# --------------------------------------------------------------------------- #


async def test_r7_bypass_is_reported_once(world):
    world.car = Car(soc=50.0, wall_charging=True)
    await world.start(local(19, 12, 0))
    await world.run(local(19, 12, 30), step=60)

    assert len(world.events_named("bypass_detected")) == 1
    assert world.entity("sensor", "charge_source").state == "bypass"
    assert not world.plug_on


# --------------------------------------------------------------------------- #
# R8: every newer reading resets the estimate's starting point; a stale
# re-delivered value never moves it
# --------------------------------------------------------------------------- #


async def test_r8_newer_readings_rebase_stale_ones_do_not(world):
    world.car = Car(soc=50.0, efficiency=0.80)
    await world.start(local(18, 21, 55), efficiency_prior=0.90)  # optimistic prior
    await world.run(local(18, 23, 0), step=60)

    world.psacc.mode = "frozen"  # the same cached reading from now on
    frozen_at = world.coordinator.state.estimate.start_at
    seen = []
    await world.run(local(19, 1, 0), step=60, on_step=lambda w: seen.append(w.estimate))
    assert world.coordinator.state.estimate.start_at == frozen_at
    assert seen == sorted(seen)  # only energy moves it: never backwards
    assert world.estimate - world.car.soc > 0.5  # the optimistic prior ran ahead

    world.psacc.mode = "live"
    await world.run(local(19, 1, 30), step=60)
    assert world.coordinator.state.estimate.start_at > frozen_at
    assert abs(world.estimate - world.car.soc) < 1.0  # pulled back to the reading


# --------------------------------------------------------------------------- #
# R9: plug overheats while delivering -> off, master switch off, push
# --------------------------------------------------------------------------- #


async def test_r9_overheat_cuts_and_disables(world):
    world.car = Car(soc=50.0)
    await world.start(local(18, 21, 55))
    await world.run(local(18, 23, 0), step=60)
    world.temp_c = 70.0
    await world.run(local(18, 23, 30), step=60)

    assert not world.plug_on
    assert world.coordinator.settings.enabled is False
    assert len(world.events_named("overheat_cutoff")) == 1
    assert len(ons(world)) == 1


# --------------------------------------------------------------------------- #
# R10: plug on, car plugged in, no current ever -> "EVSE may need a reset",
# once; the plug stays on
# --------------------------------------------------------------------------- #


async def test_r10_evse_no_power_pushes_once(world):
    world.car = Car(soc=50.0, accepting=False)
    await world.start(local(18, 21, 55))
    await world.run(local(18, 23, 0), step=60)

    assert len(world.events_named("evse_no_power")) == 1
    assert world.plug_on and not offs(world)  # no power cycles: it never drew


# --------------------------------------------------------------------------- #
# R11: the plug drops off Wi-Fi for a moment mid-charge -> not a manual off,
# not a completion, the meter is not reset
# --------------------------------------------------------------------------- #


async def test_r11_flicker_changes_nothing(world):
    world.car = Car(soc=60.0)
    await world.start(local(18, 21, 55))
    await world.run(local(18, 23, 0), step=60)
    energy_before = float(world.entity("sensor", "session_energy").state)

    world.plug_available = False
    await world.run(local(18, 23, 1), step=30)
    world.plug_available = True
    await world.run(local(18, 23, 5), step=30)

    assert world.plug_on
    assert float(world.entity("sensor", "session_energy").state) > energy_before
    assert world.decision.reason == "below_target"
    assert not world.events_named("charge_complete")
    await world.run(local(19, 8, 0), step=60)
    assert 79.0 <= world.car.soc <= 81.0


# --------------------------------------------------------------------------- #
# R12: the plug switches on exactly at the window open
# --------------------------------------------------------------------------- #


async def test_r12_switches_on_at_the_open_edge(world):
    world.car = Car(soc=50.0)
    await world.start(local(18, 21, 59))
    await world.run(local(18, 22, 1), step=30)
    assert ons(world) == [local(18, 22, 0)]


# --------------------------------------------------------------------------- #
# R13: never starts outside the window, whatever the SoC
# --------------------------------------------------------------------------- #


async def test_r13_no_start_outside_the_window(world):
    world.car = Car(soc=30.0)
    await world.start(local(19, 9, 0))
    await world.run(local(19, 21, 59), step=300)
    assert not world.commands


# --------------------------------------------------------------------------- #
# R14: still below target when the window closes -> off, and one push
# naming the gap; in Timed too
# --------------------------------------------------------------------------- #


async def test_r14_shortfall_at_close(world):
    world.car = Car(soc=20.0)
    await world.start(local(18, 21, 55))
    await world.run(local(19, 8, 5), step=60)

    assert not world.plug_on and offs(world) == [local(19, 8, 0)]
    shortfall = world.events_named("window_shortfall")
    assert len(shortfall) == 1 and shortfall[0][2]["shortfall"] > 0


async def test_r14_shortfall_in_timed_mode(world):
    from ev_plug_charging.models import ChargeMode

    world.car = Car(soc=20.0)
    await world.start(local(18, 21, 55))
    world.coordinator.request_settings_update(mode=ChargeMode.TIMED)
    await world.run(local(19, 8, 5), step=60)

    assert not world.plug_on
    assert len(world.events_named("window_shortfall")) == 1


# --------------------------------------------------------------------------- #
# R15: window opens with nothing plugged in -> no false "complete"; the car
# arriving at 02:00 still charges, clocked from 02:00
# --------------------------------------------------------------------------- #


async def test_r15_nothing_plugged_in_then_the_car_arrives(world):
    world.car = Car(soc=65.0, connected=False)
    await world.start(local(18, 21, 55))
    await world.run(local(19, 2, 0), step=60)
    assert world.plug_on
    assert not world.events_named("charge_complete")
    assert not world.events_named("evse_no_power")  # the car says: not plugged
    assert world.entity("sensor", "charging_status").state == "plug_on_no_power"
    assert not world.events_named("charge_started")  # nothing flowing, nothing said

    world.car.connected = True
    await world.run(local(19, 8, 0), step=60)
    assert world.entity("sensor", "charge_started_at").state.startswith("2026-12-19T02:0")
    assert len(world.events_named("charge_started")) == 1
    assert 79.0 <= world.car.soc <= 81.0


# --------------------------------------------------------------------------- #
# R16: PSACC unreachable all night -> start on the estimate; the one push is
# the charge starting, asking for the level (with buttons) only when the
# estimate is stale; stop at target on measured energy; and with no reading
# ever, never start and never read as "at target"
# --------------------------------------------------------------------------- #


async def test_r16_unreachable_starts_on_the_estimate_and_stops_at_target(world):
    world.car = Car(soc=60.0)
    await world.start(local(18, 18, 0))  # a live reading: 60 %
    world.psacc.mode = "down"
    await world.run(local(19, 8, 30), step=60)

    assert len(ons(world)) == 1 and ons(world)[0] == local(18, 22, 0)
    started = world.events_named("charge_started")
    assert len(started) == 1 and started[0][2]["last_soc"] == pytest.approx(60.0, abs=0.5)  # 2 min in
    assert started[0][2]["stale"] is False  # four hours old, nothing charged since
    assert world.push_titles().count("EV charging started") == 1
    assert len(offs(world)) == 1
    assert 79.0 <= world.car.soc <= 81.0
    complete = world.events_named("charge_complete")
    assert len(complete) == 1 and complete[0][2]["source_unreachable"] is True
    assert not world.events_named("soc_stale")


async def test_r16_no_reading_ever_never_starts(world):
    world.car = Car(soc=60.0)
    world.psacc = Psacc(mode="down")
    await world.start(local(18, 21, 55))
    await world.run(local(19, 8, 30), step=120)

    assert not ons(world)
    assert world.estimate is None
    assert len(world.events_named("charge_not_started")) == 1
    assert not world.events_named("charge_complete")


# --------------------------------------------------------------------------- #
# R17: a completion at the 08:00 close does not block the next evening
# --------------------------------------------------------------------------- #


async def test_r17_close_completion_does_not_block_the_next_window(world):
    world.car = Car(soc=20.0)
    await world.start(local(18, 21, 55))
    await world.run(local(19, 8, 5), step=60)
    assert not world.plug_on

    await world.run(local(19, 21, 55), step=600)
    assert not world.plug_on
    await world.run(local(19, 22, 1), step=30)
    assert world.plug_on and ons(world)[-1] == local(19, 22, 0)


# --------------------------------------------------------------------------- #
# R18: the car's cloud token was revoked, which took PSACC offline: it kept
# serving a stale cached reading, then failed outright. The car stopped
# drawing mid-charge with the plug on; HA restarted before morning with the
# plug's integration loading a few seconds after ours; and a poll started
# just before the window close took 30 s. That night ended with two wrong
# pushes (a "not started" and a shortfall with no estimate) and a lost
# session.
# --------------------------------------------------------------------------- #


async def _r18_night(world, *, resumes: bool):
    world.car = Car(soc=68.0)
    world.psacc = Psacc(mode="frozen", last_soc=68, last_at=local(18, 18, 5, 55))
    await world.start(local(18, 21, 50))
    await world.run(local(18, 23, 3), step=60)
    world.car.accepting = False
    world.car.resume_on_power_cycle = resumes
    await world.run(local(19, 5, 32), step=60)


async def test_r18_power_cycle_brings_a_stalled_car_back(world):
    await _r18_night(world, resumes=True)
    cycle = [t for t in offs(world) if t < local(18, 23, 30)]
    assert len(cycle) == 1 and local(18, 23, 8) <= cycle[0] <= local(18, 23, 10)
    assert 79.0 <= world.car.soc <= 81.0
    assert len(world.events_named("charge_complete")) == 1
    assert not world.events_named("charge_stalled")


async def test_r18_gives_up_after_two_cycles_and_survives_the_morning(world):
    await _r18_night(world, resumes=False)
    assert len([t for t in offs(world) if t < local(19, 0, 0)]) == 3  # 2 cycles + give up
    assert len(world.events_named("charge_stalled")) == 1
    assert not world.plug_on
    estimate_after = world.estimate
    pushes_after = len(world.pushes)
    ons_after = len(ons(world))

    await world.restart_ha()  # plug unavailable for 6 s
    assert world.coordinator.state.window.result.value == "done"
    assert world.coordinator.state.window.override.value == "none"
    await world.run(local(19, 6, 56), step=60)
    world.psacc.mode = "down"
    await world.run(local(19, 7, 59, 35), step=60)

    world.psacc.slow_seconds = 30  # this poll returns at 08:00:05
    await world.coordinator.async_refresh()
    world.psacc.slow_seconds = 0
    await world.run(local(19, 8, 10), step=30)

    assert len(world.pushes) == pushes_after  # nothing new: no "not started", no shortfall
    assert not world.events_named("charge_not_started")
    assert not world.events_named("window_shortfall")
    assert world.estimate == estimate_after  # nothing moved it backwards
    assert len(ons(world)) == ons_after

    # After the close, someone switches the plug on by hand: left alone, and counted.
    world.set_plug_by_hand(True)
    world.car.accepting = True
    await world.run(local(19, 10, 20), step=60)
    assert world.plug_on
    assert world.estimate > estimate_after


async def test_r18_restart_mid_charge_with_the_plug_loading_late(world):
    """The root of the R18 night: after a restart the plug's switch
    read 'unavailable' for a few seconds, was taken for "off", then "on" --
    a person switching it off and on again -- which latched a manual off
    and started a new session. Unavailable is now neither."""
    world.car = Car(soc=60.0)
    await world.start(local(18, 21, 55))
    await world.run(local(19, 1, 0), step=60)
    energy = float(world.entity("sensor", "session_energy").state)
    started = world.entity("sensor", "charge_started_at").state

    await world.restart_ha(plug_unavailable_for=6.0)
    await world.run(local(19, 1, 5), step=30)

    window = world.coordinator.state.window
    assert window.override.value == "none" and window.result.value == "charging"
    assert world.entity("sensor", "charge_started_at").state == started
    assert float(world.entity("sensor", "session_energy").state) > energy
    assert len(ons(world)) == 1 and not offs(world)
    await world.run(local(19, 8, 0), step=60)
    assert 79.0 <= world.car.soc <= 81.0
    assert len(world.events_named("charge_complete")) == 1


async def test_r16_the_night_after_a_charge_with_the_car_driven_and_the_source_down(world):
    """The estimate carries over from last night's charge -- 80 % -- but
    the car was driven during the day, and with PSACC down nothing says so.
    It must not skip the night silently: it says so once, and an answer
    starts the charge -- announced, not asked about again."""
    world.car = Car(soc=60.0)
    await world.start(local(18, 21, 55))
    await world.run(local(19, 8, 5), step=60)
    assert len(world.events_named("charge_complete")) == 1

    world.psacc.mode = "down"
    world.car.soc = 60.0  # driven during the day
    await world.run(local(19, 22, 30), step=300)

    assert not world.plug_on
    asked = world.events_named("charge_not_started")
    assert len(asked) == 1 and asked[0][2]["reason"] == "estimate_stale"
    assert world.decision.reason == "at_target_unconfirmed"

    await world.coordinator.async_set_manual_soc(60.0)
    await world.run(local(19, 22, 32), step=30)
    assert world.plug_on
    await world.run(local(20, 8, 0), step=60)
    assert 79.0 <= world.car.soc <= 81.0
    assert len(world.events_named("charge_complete")) == 2
    started = world.events_named("charge_started")
    assert started[-1][2]["stale"] is False  # the person just said


# --------------------------------------------------------------------------- #
# R19: with no telemetry, whole charges on typed-in levels teach the
# efficiency -- one question per night, at window close
# --------------------------------------------------------------------------- #


async def test_r19_typed_starts_and_answered_ends_teach_the_efficiency(world):
    """PSACC is down for three nights. Each evening a person types in the
    level; each morning the window closes with one question, and the answer
    is the car's own number. After three such charges the efficiency in use
    follows what they measured, and the deviation monitor reports each one."""
    world.car = Car(soc=50.0, efficiency=0.95)
    world.psacc = Psacc(mode="down")
    await world.start(local(18, 20, 0), efficiency_prior=0.85)
    entry_id = world.coordinator.entry.entry_id

    for night in (18, 19, 20):
        await world.coordinator.async_set_manual_soc(round(world.car.soc))
        await world.run(local(night + 1, 8, 5), step=60)

        asked = world.events_named("end_soc_requested")
        assert len(asked) == night - 17
        assert world.push_titles().count("EV - what does the car show?") == night - 17
        push = [c for c in world.pushes if c.data["title"] == "EV - what does the car show?"][-1]
        assert [x["action"].split("|")[0] for x in push.data["data"]["actions"]] == ["EVPC_SOC_END"]
        world.hass.bus.async_fire(
            "mobile_app_notification_action",
            {
                "action": f"EVPC_SOC_END|{entry_id}|{asked[-1][2]['window_id']}",
                "reply_text": f"{world.car.soc:.0f}",
            },
        )
        await world.run(local(night + 1, 8, 10), step=60)

        deviation = world.entity("sensor", "estimate_deviation")
        assert float(deviation.state) > 0  # the car beat the 0.85 estimate
        assert deviation.attributes["end_soc"] == round(world.car.soc)
        assert deviation.attributes["implied_efficiency"] == pytest.approx(0.95, abs=0.04)

        world.car.soc = 50.0  # driven during the day
        await world.run(local(night + 1, 20, 0), step=600)

    efficiency = world.entity("sensor", "charge_efficiency")
    assert len(efficiency.attributes["samples"]) == 3 and efficiency.attributes["learned"] is True
    assert float(efficiency.state) == pytest.approx(0.95 * 0.95, abs=0.03)  # median, derated


async def test_r19_the_reset_button_goes_back_to_the_starting_efficiency(world):
    world.car = Car(soc=60.0, efficiency=0.95)
    await world.start(local(18, 21, 55), efficiency_prior=0.85)
    await world.run(local(19, 8, 5), step=60)  # a healthy night: one sample from telemetry
    assert world.coordinator.state.learn.samples

    await world.hass.services.async_call(
        "button", "press", {"entity_id": world.entity("button", "reset_rate_learning").entity_id},
        blocking=True,
    )
    await world.run(local(19, 8, 6), step=30)
    efficiency = world.entity("sensor", "charge_efficiency")
    assert efficiency.attributes["samples"] == [] and float(efficiency.state) == pytest.approx(0.85)
    assert world.entity("sensor", "estimate_deviation").state in ("unknown", None)


# --------------------------------------------------------------------------- #
# R20: a night that is done opens again when the car turns out to need
# charging: driven after the window opened, or a person says so
# --------------------------------------------------------------------------- #


def _leave(world):
    world.car.connected = False


def _back(world, soc):
    world.car.soc = soc
    world.car.connected = True


async def test_r20_at_target_when_the_window_opens_then_driven(world):
    """81 % at 22:00: nothing to do. Then it is driven down to 45 %, and
    comes home at midnight. (This happened: the plug stayed off all night.)"""
    world.car = Car(soc=81.0)
    await world.start(local(18, 21, 55))
    await world.run(local(18, 22, 20), step=60)
    assert not ons(world) and world.decision.reason in ("at_target", "charged_this_window")

    _leave(world)
    for soc, minute in ((79.0, 40), (60.0, 59)):
        world.car.soc = soc
        await world.run(local(18, 22, minute), step=60)
    await world.run(local(18, 23, 58), step=120)
    assert world.plug_on  # ready for the car, silently
    assert not world.events_named("charge_started")

    _back(world, 65.0)
    await world.run(local(19, 8, 5), step=60)
    assert 79.0 <= world.car.soc <= 81.0
    assert len(world.events_named("charge_started")) == 1
    assert len(world.events_named("charge_complete")) == 1
    assert not world.plug_on


async def test_r20_at_target_then_a_level_is_typed_in_with_the_source_down(world):
    world.car = Car(soc=81.0)
    await world.start(local(18, 21, 55))
    await world.run(local(18, 22, 20), step=60)
    world.psacc.mode = "down"
    world.car.soc = 70.0
    await world.run(local(19, 0, 30), step=300)
    assert not world.plug_on

    await world.coordinator.async_set_manual_soc(70.0)
    await world.run(local(19, 8, 5), step=60)
    assert 79.0 <= world.car.soc <= 81.0
    assert len(world.events_named("charge_complete")) == 1


async def test_r20_charged_then_driven_charges_again_across_a_restart(world):
    """Two real charges in one night, with Home Assistant restarted between
    them: two started and two complete pushes, one session's energy, and
    neither charge teaches a wrong efficiency."""
    world.car = Car(soc=68.0)
    await world.start(local(18, 21, 55))
    await world.run(local(19, 2, 40), step=60)
    assert len(world.events_named("charge_complete")) == 1 and not world.plug_on

    await world.restart_ha()
    assert not world.plug_on  # a restart is not evidence of anything
    _leave(world)
    world.car.soc = 70.0
    await world.run(local(19, 3, 30), step=60)
    _back(world, 70.0)
    await world.run(local(19, 8, 5), step=60)

    assert 79.0 <= world.car.soc <= 81.0 and not world.plug_on
    assert len(world.events_named("charge_started")) == 2
    assert len(world.events_named("charge_complete")) == 2
    used = (12 + 10) / 100 * world.car.capacity_kwh / world.car.efficiency
    assert float(world.entity("sensor", "session_energy").state) == pytest.approx(used, abs=0.8)
    for sample in world.entity("sensor", "charge_efficiency").attributes["samples"]:
        assert sample == pytest.approx(world.car.efficiency, abs=0.1)


async def test_r20_driven_mid_charge_and_back_lower(world):
    """Unplugged at 23:00 while charging, it looks like a stall and is given
    up on; back at 01:00 with 15 points less, the charge goes on."""
    world.car = Car(soc=75.0)
    await world.start(local(18, 21, 55))
    await world.run(local(18, 23, 0), step=60)
    assert world.car.drawing(world.plug_on)
    _leave(world)
    await world.run(local(18, 23, 45), step=60)
    assert len(world.events_named("charge_stalled")) == 1 and not world.plug_on

    _back(world, 62.0)
    await world.run(local(19, 8, 5), step=60)
    assert 79.0 <= world.car.soc <= 81.0
    assert len(world.events_named("charge_complete")) == 1


async def test_r20_a_point_short_after_stopping_stays_done(world):
    """Stopped on the estimate, then the car reports 79 %: drift, not a
    drive. No resuming."""
    world.car = Car(soc=70.0, efficiency=0.78)  # charges slower than estimated
    world.psacc = Psacc(report_every=timedelta(hours=5))
    await world.start(local(18, 21, 55))
    await world.run(local(19, 7, 59), step=60)
    assert 78.0 <= world.car.soc < 80.0
    assert world.psacc.last_soc == 79
    assert len(offs(world)) == 1 and len(ons(world)) == 1


# --------------------------------------------------------------------------- #
# R21: a plug switched on by hand below target is a charge like any other:
# it stops at target, and at the window close
# --------------------------------------------------------------------------- #


async def test_r21_switched_on_by_hand_below_target_stops_at_target(world):
    world.car = Car(soc=81.0)
    await world.start(local(18, 21, 55))
    world.car.soc = 77.0  # a short drive: under the threshold, so it stays done
    await world.run(local(19, 0, 0), step=60)
    assert not world.plug_on

    world.set_plug_by_hand(True)
    await world.run(local(19, 8, 5), step=60)
    assert 79.0 <= world.car.soc <= 81.0 and not world.plug_on


async def test_r21_switched_off_and_on_again_stops_at_the_window_close(world):
    world.car = Car(soc=40.0)
    await world.start(local(18, 21, 55))
    await world.run(local(18, 23, 0), step=60)
    world.set_plug_by_hand(False)
    await world.run(local(18, 23, 10), step=60)
    assert not world.plug_on
    world.set_plug_by_hand(True)
    await world.run(local(19, 7, 55), step=60)
    assert world.plug_on
    await world.run(local(19, 8, 5), step=60)
    assert not world.plug_on


# --------------------------------------------------------------------------- #
# R22: "Re-evaluate charge" decides the night again from what is known now
# --------------------------------------------------------------------------- #


async def _press(world):
    await world.hass.services.async_call(
        "button", "press",
        {"entity_id": world.entity("button", "reevaluate_charge").entity_id}, blocking=True,
    )
    await world.hass.async_block_till_done()


async def test_r22_at_target_with_the_source_down_it_asks_and_the_answer_charges(world):
    world.car = Car(soc=77.0)
    await world.start(local(18, 21, 55))
    await world.run(local(19, 0, 0), step=60)
    assert len(world.events_named("charge_complete")) == 1
    world.psacc.mode = "down"
    world.car.soc = 70.0  # driven, unseen

    await _press(world)
    asked = world.events_named("charge_not_started")
    assert len(asked) == 1 and not world.plug_on
    world.hass.bus.async_fire(
        "mobile_app_notification_action",
        {"action": f"EVPC_SOC_SET|{world.entry.entry_id}|{asked[0][2]['window_id']}", "reply_text": "70"},
    )
    await world.run(local(19, 8, 0), step=60)
    assert 79.0 <= world.car.soc <= 81.0
    assert len(world.events_named("charge_complete")) == 2
    assert len(world.events_named("charge_not_started")) == 1


async def test_r22_a_raised_target_and_a_stalled_car(world):
    """Two nights' worth of reasons to press it, one after the other."""
    world.car = Car(soc=78.0)
    await world.start(local(18, 21, 55))
    await world.run(local(18, 23, 30), step=60)
    assert len(world.events_named("charge_complete")) == 1

    world.coordinator.request_settings_update(target_soc=85.0)
    await world.run(local(18, 23, 40), step=60)
    assert not world.plug_on  # raising the target alone reopens nothing
    await _press(world)
    await world.run(local(18, 23, 50), step=60)
    assert world.car.drawing(world.plug_on)

    world.car.accepting = False
    await world.run(local(19, 0, 30), step=60)
    assert len(world.events_named("charge_stalled")) == 1 and not world.plug_on
    world.car.accepting = True
    await _press(world)
    await world.run(local(19, 8, 0), step=60)
    assert 84.0 <= world.car.soc <= 86.0


async def test_r22_pressing_it_mid_charge_or_outside_the_window_changes_nothing(world):
    world.car = Car(soc=60.0)
    await world.start(local(18, 21, 0))
    await _press(world)
    await _press(world)
    await world.run(local(18, 21, 50), step=60)
    assert not world.commands and not world.events

    await world.run(local(18, 23, 0), step=60)
    await _press(world)
    await _press(world)
    await world.run(local(19, 8, 5), step=60)
    assert len(ons(world)) == 1 and len(offs(world)) == 1
    assert len(world.events_named("charge_started")) == 1
    assert len(world.events_named("charge_complete")) == 1


async def test_r20_a_car_that_stopped_at_its_own_limit_is_not_mistaken_for_driven(world):
    """The car stops itself at 80 % with the target at 90 %, and the estimate,
    running fast, says 86 %. Its next reading, 80 %, is the estimate's error
    and not a drive: the night stays done, with nothing more to say."""
    world.car = Car(soc=50.0, capacity_kwh=30.0, efficiency=0.74, limit=80.0)
    world.psacc = Psacc(report_every=timedelta(hours=7, minutes=30))
    await world.start(local(18, 21, 55), target=90.0, efficiency_prior=0.90)
    await world.run(local(19, 5, 20), step=60)
    assert len(world.events_named("charge_complete")) == 1 and not world.plug_on
    assert world.estimate >= 85.0

    await world.run(local(19, 8, 5), step=60)
    assert world.estimate == 80.0  # the reading did arrive
    assert len(ons(world)) == 1 and not world.plug_on
    assert not world.events_named("evse_no_power") and not world.events_named("window_shortfall")
