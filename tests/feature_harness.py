"""A simulated world for the feature tests (tests/test_features.py): the
real integration in a test Home Assistant, driven through a frozen clock,
with a car that charges, a plug that switches and meters, and a PSACC that
can be live, frozen, down or slow.

Nothing in here reaches into the integration: the world changes entity
states and HTTP responses, time moves, and the tests read what the
integration did -- the plug's switch, the notifications it sent, and its
own entities.
"""
from __future__ import annotations

import sys
from dataclasses import dataclass, field
from datetime import datetime, time, timedelta
from pathlib import Path
from typing import Any, Optional

_REPO_ROOT = Path(__file__).resolve().parents[1]
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

import custom_components  # noqa: E402

_our_path = str(_REPO_ROOT / "custom_components")
if _our_path not in custom_components.__path__:
    custom_components.__path__.append(_our_path)

from homeassistant.core import HomeAssistant, ServiceCall  # noqa: E402
from homeassistant.util import dt as dt_util  # noqa: E402
from pytest_homeassistant_custom_component.common import (  # noqa: E402
    MockConfigEntry,
    async_fire_time_changed,
    async_mock_service,
)
from pytest_homeassistant_custom_component.test_util.aiohttp import (  # noqa: E402
    AiohttpClientMockResponse,
)

from ev_plug_charging.const import (  # noqa: E402
    CONF_BATTERY_CAPACITY_KWH,
    CONF_CHARGE_CURRENT_A,
    CONF_EFFICIENCY_PRIOR,
    CONF_NOTIFY_TARGETS,
    CONF_PLUG_ENERGY_SENSOR,
    CONF_PLUG_POWER_SENSOR,
    CONF_PLUG_SWITCH,
    CONF_PLUG_TEMP_SENSOR,
    CONF_POLL_INTERVAL,
    CONF_PSACC_URL,
    CONF_SOURCE_TYPE,
    CONF_TEMP_LIMIT,
    CONF_VIN,
    CONFIG_VERSION,
    DOMAIN,
    SOURCE_TYPE_PSACC,
)

PSACC_URL = "http://psacc.example/get_vehicleinfo/VF1TESTVIN?from_cache=1"
SWITCH = "switch.plug"
POWER = "sensor.plug_power"
ENERGY = "sensor.plug_energy"
TEMP = "sensor.plug_temp"
TZ = "Europe/Lisbon"


def local(day: int, hour: int, minute: int = 0, second: int = 0, month: int = 12) -> datetime:
    """A local (Lisbon) instant in December 2026."""
    return datetime(2026, month, day, hour, minute, second, tzinfo=dt_util.get_time_zone(TZ))


@dataclass
class Car:
    """The true battery. Draws CHARGE_W through the plug while connected,
    accepting and not full; otherwise the EVSE idles at STANDBY_W."""

    soc: float = 60.0
    capacity_kwh: float = 50.0
    efficiency: float = 0.85
    connected: bool = True
    accepting: bool = True
    resume_on_power_cycle: bool = False
    wall_charging: bool = False  # charging from another socket (bypass)
    limit: float = 100.0
    charge_w: float = 1800.0
    standby_w: float = 1.2

    def power_w(self, plug_on: bool) -> float:
        if not plug_on or not self.connected:
            return 0.0
        if self.accepting and self.soc < self.limit:
            return self.charge_w
        return self.standby_w

    def drawing(self, plug_on: bool) -> bool:
        return self.power_w(plug_on) > 50

    def advance(self, seconds: float, plug_on: bool) -> float:
        """Returns the AC energy drawn, kWh."""
        kwh = self.power_w(plug_on) * seconds / 3_600_000.0
        if self.drawing(plug_on):
            self.soc = min(self.limit, self.soc + kwh * self.efficiency / self.capacity_kwh * 100.0)
        return kwh


@dataclass
class Psacc:
    """What PSACC serves. `live`: the car reports its SoC every
    `report_every` (with the report's own timestamp); `frozen`: the last
    cached payload forever (its cloud token revoked, cache still served);
    `down`: HTTP 500; `logged_out`: PSACC saying its login expired."""

    mode: str = "live"
    report_every: timedelta = timedelta(minutes=20)
    last_soc: Optional[int] = None
    last_at: Optional[datetime] = None
    slow_seconds: float = 0.0  # how long one fetch takes (moves the clock)

    def report(self, car: Car, now: datetime) -> None:
        self.last_soc = int(round(car.soc))
        self.last_at = now

    def payload(self, car: Car, plug_on: bool, now: datetime) -> dict[str, Any]:
        if self.mode == "live" and (self.last_at is None or now - self.last_at >= self.report_every):
            self.report(car, now)
        drawing = car.drawing(plug_on)
        status = (
            "InProgress"
            if drawing
            else "Disconnected"
            if not car.connected
            else "Finished"
            if car.soc >= car.limit
            else "Stopped"
        )
        if car.wall_charging:
            status = "InProgress"
        energy: dict[str, Any] = {
            "level": self.last_soc,
            "charging": {"status": status, "plugged": car.connected},
        }
        if self.last_at is not None:
            energy["updated_at"] = dt_util.as_utc(self.last_at).isoformat()
        return {"energy": [energy]}


@dataclass
class World:
    hass: HomeAssistant
    freezer: Any
    aioclient_mock: Any
    car: Car = field(default_factory=Car)
    psacc: Psacc = field(default_factory=Psacc)
    plug_available: bool = True
    plug_on: bool = False
    meter_kwh: float = 100.0
    temp_c: float = 30.0
    entry: Optional[MockConfigEntry] = None
    pushes: list = field(default_factory=list)
    events: list = field(default_factory=list)
    commands: list = field(default_factory=list)
    _now: Optional[datetime] = None

    # ------------------------------------------------------------- set-up

    async def start(
        self,
        at: datetime,
        *,
        efficiency_prior: float = 0.85,
        window: tuple[time, time] = (time(22, 0), time(8, 0)),
        target: float = 80.0,
    ) -> None:
        hass = self.hass
        await hass.config.async_set_time_zone(TZ)
        self._now = at
        self.freezer.move_to(at)

        originals: dict[str, Any] = {}

        async def _switch(call: ServiceCall) -> None:
            if SWITCH not in (call.data.get("entity_id") or []) and call.data.get("entity_id") != SWITCH:
                original = originals.get(call.service)
                if original is not None:
                    await original(call)
                return
            if not self.plug_available:
                return
            self.commands.append((dt_util.now(), call.service))
            self.plug_on = call.service == "turn_on"
            if call.service == "turn_off" and self.car.resume_on_power_cycle:
                self.car.accepting = True
            self._publish()

        hass.services.async_register("switch", "turn_on", _switch)
        hass.services.async_register("switch", "turn_off", _switch)
        self.pushes = async_mock_service(hass, "notify", "phone")

        from ev_plug_charging import const

        names = [getattr(const, n) for n in dir(const) if n.startswith("EVENT_") and n != "EVENT_PLUG_COMMANDED"]
        for name in names:
            if isinstance(name, str) and name.startswith(DOMAIN):
                hass.bus.async_listen(name, lambda e: self.events.append((dt_util.now(), e.event_type, dict(e.data))))

        async def _psacc(method, url, data):
            if self.psacc.slow_seconds:
                self.freezer.tick(timedelta(seconds=self.psacc.slow_seconds))
            if self.psacc.mode == "down":
                return AiohttpClientMockResponse(method, url, status=500, text="error")
            if self.psacc.mode == "logged_out":
                return AiohttpClientMockResponse(
                    method, url, status=503,
                    json={"error": "PSA login expired: please log in again (Config > User config)"},
                )
            payload = self.psacc.payload(self.car, self.plug_on, dt_util.now())
            return AiohttpClientMockResponse(method, url, json=payload)

        self.aioclient_mock.get(PSACC_URL, side_effect=_psacc)
        self._publish()
        self.entry = MockConfigEntry(
            domain=DOMAIN,
            version=CONFIG_VERSION,
            data={
                CONF_SOURCE_TYPE: SOURCE_TYPE_PSACC,
                CONF_PSACC_URL: "http://psacc.example",
                CONF_VIN: "VF1TESTVIN",
                CONF_PLUG_SWITCH: SWITCH,
                CONF_PLUG_POWER_SENSOR: POWER,
                CONF_PLUG_ENERGY_SENSOR: ENERGY,
                CONF_PLUG_TEMP_SENSOR: TEMP,
                CONF_BATTERY_CAPACITY_KWH: self.car.capacity_kwh,
                CONF_CHARGE_CURRENT_A: 8.0,
                CONF_TEMP_LIMIT: 65.0,
                CONF_POLL_INTERVAL: 120,
                CONF_EFFICIENCY_PRIOR: efficiency_prior,
            },
            options={CONF_NOTIFY_TARGETS: ["notify.phone"]},
        )
        self.entry.add_to_hass(hass)
        assert await hass.config_entries.async_setup(self.entry.entry_id)
        await hass.async_block_till_done()
        # Setting up our switch platform loaded HA's real `switch` component,
        # whose services replaced ours: put the plug back, delegating every
        # other entity (our own enable/overheat switches) to the real ones.
        for service in ("turn_on", "turn_off"):
            real = hass.services.async_services_for_domain("switch").get(service)
            if real is not None:
                originals[service] = real.job.target
            hass.services.async_register("switch", service, _switch)
        self.coordinator.request_settings_update(
            window_start=window[0], window_end=window[1], target_soc=target
        )
        await hass.async_block_till_done()

    @property
    def coordinator(self):
        return self.hass.data[DOMAIN][self.entry.entry_id]

    # --------------------------------------------------------------- world

    def _publish(self) -> None:
        hass = self.hass
        if not self.plug_available:
            hass.states.async_set(SWITCH, "unavailable")
            hass.states.async_set(POWER, "unavailable")
            hass.states.async_set(ENERGY, "unavailable")
            return
        hass.states.async_set(SWITCH, "on" if self.plug_on else "off")
        hass.states.async_set(POWER, str(round(self.car.power_w(self.plug_on), 1)))
        hass.states.async_set(ENERGY, f"{self.meter_kwh:.3f}")
        hass.states.async_set(TEMP, str(self.temp_c))

    async def run(self, until: datetime, step: float = 30.0, on_step=None) -> None:
        """Advance the world to `until` in `step`-second increments."""
        while self._now < until:
            nxt = min(self._now + timedelta(seconds=step), until)
            seconds = (nxt - self._now).total_seconds()
            self.meter_kwh += self.car.advance(seconds, self.plug_on and self.plug_available)
            self._now = nxt
            self.freezer.move_to(nxt)
            self._publish()
            async_fire_time_changed(self.hass)
            await self.hass.async_block_till_done()
            # A slow fetch may have moved the clock on.
            self._now = max(self._now, dt_util.now())
            if on_step is not None:
                on_step(self)

    async def stop_ha(self) -> None:
        assert await self.hass.config_entries.async_unload(self.entry.entry_id)
        await self.hass.async_block_till_done()

    async def restart_ha(self, plug_unavailable_for: float = 6.0, stopped: bool = False) -> None:
        """(Unload and) set the integration up again with the plug's own
        integration not yet loaded for the first few seconds -- what an HA
        restart looks like to us."""
        hass = self.hass
        if not stopped:
            await self.stop_ha()
        self.plug_available = False
        self._publish()
        assert await hass.config_entries.async_setup(self.entry.entry_id)
        await hass.async_block_till_done()
        await self.run(self._now + timedelta(seconds=plug_unavailable_for), step=plug_unavailable_for)
        self.plug_available = True
        self._publish()
        await self.hass.async_block_till_done()

    def set_plug_by_hand(self, on: bool) -> None:
        self.plug_on = on
        self._publish()

    # ----------------------------------------------------------- reading

    @property
    def now(self) -> datetime:
        return self._now

    def entity(self, domain: str, key: str):
        """The state of one of OUR entities, by its unique-id key."""
        from homeassistant.helpers import entity_registry as er

        for reg in er.async_entries_for_config_entry(er.async_get(self.hass), self.entry.entry_id):
            if reg.domain == domain and reg.unique_id.endswith(f"_{key}"):
                return self.hass.states.get(reg.entity_id)
        raise KeyError(key)

    @property
    def decision(self):
        return self.coordinator.last_decision

    @property
    def estimate(self) -> Optional[float]:
        return self.decision.projected_soc

    def events_named(self, short: str) -> list:
        return [e for e in self.events if e[1] == f"{DOMAIN}_{short}"]

    def push_titles(self) -> list[str]:
        return [c.data["title"] for c in self.pushes]
