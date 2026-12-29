"""The expired-login alert, against real Home Assistant: PSACC says its
login expired -> one push, a Repair and a binary sensor, until a reading
arrives. An outage must never raise it, and it never changes the charge.
"""
from __future__ import annotations

from datetime import timedelta

import pytest

pytest.importorskip("pytest_homeassistant_custom_component")

from homeassistant.helpers import issue_registry as ir  # noqa: E402

from ev_plug_charging.const import CONF_MUTED_EVENTS, DOMAIN, SOURCE_LOGIN_TAG  # noqa: E402
from feature_harness import Car, World, local  # noqa: E402

pytest_plugins = "pytest_homeassistant_custom_component"

TITLE = "EV - log in to the car data source again"


@pytest.fixture(autouse=True)
def auto_enable_custom_integrations(enable_custom_integrations):
    yield


@pytest.fixture
def world(hass, freezer, aioclient_mock):
    return World(hass, freezer, aioclient_mock)


def repair(world):
    issue_id = f"{world.entry.entry_id}_{DOMAIN}_source_login_expired"
    return ir.async_get(world.hass).async_get_issue(DOMAIN, issue_id)


def sensor(world):
    return world.entity("binary_sensor", "source_login_expired").state


async def later(world, minutes=5):
    await world.run(world.now + timedelta(minutes=minutes), step=60)


async def test_announced_once_and_cleared_by_a_reading(world):
    await world.start(local(18, 12, 0))
    assert sensor(world) == "off" and repair(world) is None

    world.psacc.mode = "logged_out"
    await later(world, 30)
    assert world.push_titles() == [TITLE]
    assert world.pushes[0].data["data"]["tag"] == SOURCE_LOGIN_TAG
    assert len(world.events_named("source_login_expired")) == 1
    assert sensor(world) == "on" and repair(world) is not None

    world.psacc.mode = "live"
    await later(world)
    assert sensor(world) == "off" and repair(world) is None

    world.psacc.mode = "logged_out"  # a second logout is news again
    await later(world)
    assert world.push_titles() == [TITLE, TITLE]


async def test_an_outage_neither_raises_nor_clears_it(world):
    await world.start(local(18, 12, 0))
    world.psacc.mode = "down"
    await later(world, 120)
    assert world.pushes == [] and sensor(world) == "off" and repair(world) is None

    world.psacc.mode = "logged_out"
    await later(world)
    world.psacc.mode = "down"
    await later(world)
    assert sensor(world) == "on" and repair(world) is not None
    world.psacc.mode = "logged_out"
    await later(world)
    assert world.push_titles() == [TITLE]


async def test_a_restart_keeps_the_repair_without_a_second_push(world):
    await world.start(local(18, 12, 0))
    world.psacc.mode = "logged_out"
    await later(world)
    await world.stop_ha()
    # Home Assistant does not keep Repairs across a restart.
    ir.async_delete_issue(world.hass, DOMAIN, f"{world.entry.entry_id}_{DOMAIN}_source_login_expired")
    await world.restart_ha(stopped=True)
    await later(world)
    assert world.push_titles() == [TITLE]
    assert sensor(world) == "on" and repair(world) is not None


async def test_muting_the_push_keeps_the_repair(world):
    await world.start(local(18, 12, 0))
    world.hass.config_entries.async_update_entry(
        world.entry, options={**world.entry.options, CONF_MUTED_EVENTS: ["source_login_expired"]}
    )
    await world.hass.async_block_till_done()
    world.psacc.mode = "logged_out"
    await later(world)
    assert world.pushes == [] and repair(world) is not None


async def test_the_charge_still_runs_to_target(world):
    world.car = Car(soc=60.0)
    await world.start(local(18, 21, 0))
    world.psacc.mode = "logged_out"
    await world.run(local(19, 8, 5), step=120)
    assert 79.0 <= world.car.soc <= 81.5
    assert not world.plug_on
