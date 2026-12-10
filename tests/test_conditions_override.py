"""Regression tests for pausing the "off" conditions (ConditionManager.async_set_override).

Run from the repository root, no Home Assistant installation is needed:

    python -m unittest discover -s tests -v

The few homeassistant modules that conditions.py imports are replaced by minimal stubs
while it is loaded. The fake climate service also simulates the thermostat, so the tests
check the final state of the device and not only which services were called.
"""

from __future__ import annotations

import enum
import importlib.util
import sys
import types
import unittest
from collections.abc import Callable
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

COMPONENT = Path(__file__).resolve().parents[1] / "custom_components" / "smart_heating_planer"

CLIMATE = "climate.trv"
SENSOR = "binary_sensor.away"
RULE = {"climate": CLIMATE, "entity": SENSOR, "operator": "eq", "value": "on", "mode": "off"}
# Schedule is a preset here; the "off" condition only changes hvac_mode, the preset stays.
SCHEDULE_PRESET_DEVICE = {
    "hvac_modes": ["off", "auto", "heat"],
    "preset_modes": ["manual", "programming"],
    "preset_mode": "programming",
}


class HomeAssistantError(Exception):
    pass


class CoreState(enum.Enum):
    running = "running"


class State:
    def __init__(self, entity_id: str, state: str, attributes: dict) -> None:
        self.entity_id = entity_id
        self.state = state
        self.attributes = attributes


class FakeStates:
    def __init__(self) -> None:
        self._data: dict[str, State] = {}

    def get(self, entity_id: str) -> State | None:
        return self._data.get(entity_id)

    def set(self, entity_id: str, state: str, attributes: dict | None = None) -> None:
        self._data[entity_id] = State(entity_id, state, dict(attributes or {}))


class FakeServices:
    """Records the calls and lets the fake thermostat react to them."""

    def __init__(self, hass: FakeHass) -> None:
        self.hass = hass
        self.calls: list[tuple[str, dict]] = []

    async def async_call(self, domain: str, service: str, data: dict, blocking: bool = False) -> None:
        self.calls.append((service, dict(data)))
        current = self.hass.states.get(data["entity_id"])
        state, attributes = current.state, dict(current.attributes)
        if service == "set_hvac_mode":
            state = data["hvac_mode"]
            if self.hass.on_hvac_set:
                self.hass.on_hvac_set(state, attributes)
        elif service == "set_preset_mode":
            attributes["preset_mode"] = data["preset_mode"]
        self.hass.states.set(current.entity_id, state, attributes)


class FakeHass:
    def __init__(self) -> None:
        self.states = FakeStates()
        self.services = FakeServices(self)
        self.state = CoreState.running
        self.on_hvac_set: Callable[[str, dict], None] | None = None


class Store:
    def __init__(self, hass: FakeHass, version: int, key: str) -> None:
        pass

    def async_delay_save(self, data_func: Callable[[], dict], delay: float) -> None:
        pass


def _load_conditions() -> types.ModuleType:
    def stub(name: str, **attributes) -> types.ModuleType:
        module = types.ModuleType(name)
        module.__dict__.update(attributes)
        return module

    registry = SimpleNamespace(async_get=lambda entity_id: None)
    entity_registry = stub(
        "homeassistant.helpers.entity_registry",
        async_get=lambda hass: registry,
        async_entries_for_device=lambda registry, device_id: [],
    )
    event = stub(
        "homeassistant.helpers.event",
        async_call_later=lambda hass, delay, action: lambda: None,
        async_track_state_change_event=lambda hass, entities, action: lambda: None,
    )
    storage = stub("homeassistant.helpers.storage", Store=Store)
    helpers = stub(
        "homeassistant.helpers", __path__=[], entity_registry=entity_registry, event=event, storage=storage
    )
    core = stub(
        "homeassistant.core",
        CALLBACK_TYPE=Callable[[], None],
        CoreState=CoreState,
        Event=SimpleNamespace,
        HomeAssistant=FakeHass,
        State=State,
        callback=lambda func: func,
    )
    const = stub(
        "homeassistant.const",
        EVENT_HOMEASSISTANT_STARTED="homeassistant_started",
        STATE_UNAVAILABLE="unavailable",
        STATE_UNKNOWN="unknown",
    )
    exceptions = stub("homeassistant.exceptions", HomeAssistantError=HomeAssistantError)
    homeassistant = stub("homeassistant", __path__=[], const=const, core=core, exceptions=exceptions, helpers=helpers)
    package = stub("smart_heating_planer_under_test", __path__=[str(COMPONENT)])

    modules = {
        module.__name__: module
        for module in (homeassistant, const, core, exceptions, helpers, entity_registry, event, storage, package)
    }
    with mock.patch.dict(sys.modules, modules):  # the stubs do not outlive the loading
        for name in ("const", "conditions"):
            spec = importlib.util.spec_from_file_location(f"{package.__name__}.{name}", COMPONENT / f"{name}.py")
            module = importlib.util.module_from_spec(spec)
            sys.modules[spec.name] = module
            spec.loader.exec_module(module)
        return sys.modules[f"{package.__name__}.conditions"]


conditions = _load_conditions()


def device(hass: FakeHass) -> tuple[str, str | None]:
    thermostat = hass.states.get(CLIMATE)
    return thermostat.state, thermostat.attributes.get("preset_mode")


class PauseTurnOnBlocks(unittest.IsolatedAsyncioTestCase):
    async def switched_off_by_condition(self, state: str, attributes: dict, on_hvac_set=None):
        hass = FakeHass()
        hass.on_hvac_set = on_hvac_set
        hass.states.set(SENSOR, "on")
        hass.states.set(CLIMATE, state, attributes)
        manager = conditions.ConditionManager(hass)
        await manager.async_save_rule(RULE)
        self.assertEqual(device(hass)[0], "off")
        hass.services.calls.clear()
        return hass, manager

    async def test_off_thermostat_that_still_reports_its_schedule_preset_is_turned_on(self):
        # Sending the schedule preset again is a no-op, the thermostat has to be switched on as well.
        hass, manager = await self.switched_off_by_condition("auto", SCHEDULE_PRESET_DEVICE)
        self.assertEqual(device(hass), ("off", "programming"))

        await manager.async_set_override(True)

        self.assertEqual(device(hass), ("auto", "programming"))
        status = manager.as_dict()
        self.assertTrue(status["override_active"])
        self.assertFalse(status["rules"][0]["active"])

    async def test_thermostat_without_auto_mode_is_set_to_heat_and_the_schedule_preset(self):
        attributes = {"hvac_modes": ["off", "heat"], "preset_modes": ["manual", "programming"], "preset_mode": "manual"}
        hass, manager = await self.switched_off_by_condition("heat", attributes)

        await manager.async_set_override(True)

        self.assertEqual(device(hass), ("heat", "programming"))

    async def test_schedule_preset_is_sent_again_when_the_device_falls_back_to_manual(self):
        # Some devices switch to their manual preset when turned on with "heat". The state read
        # before the call is stale by then, so the schedule preset has to be sent unconditionally.
        attributes = {"hvac_modes": ["off", "heat"], "preset_modes": ["manual", "programming"], "preset_mode": "programming"}

        def heat_means_manual(mode: str, device_attributes: dict) -> None:
            if mode == "heat":
                device_attributes["preset_mode"] = "manual"

        hass, manager = await self.switched_off_by_condition("heat", attributes, heat_means_manual)

        await manager.async_set_override(True)

        self.assertEqual(device(hass), ("heat", "programming"))

    async def test_thermostat_without_presets_is_set_to_auto(self):
        hass, manager = await self.switched_off_by_condition("auto", {"hvac_modes": ["off", "auto", "heat"]})

        await manager.async_set_override(True)

        self.assertEqual(hass.services.calls, [("set_hvac_mode", {"entity_id": CLIMATE, "hvac_mode": "auto"})])

    async def test_thermostat_that_is_already_on_schedule_is_left_alone(self):
        hass, manager = await self.switched_off_by_condition("auto", SCHEDULE_PRESET_DEVICE)
        hass.states.set(CLIMATE, "auto", SCHEDULE_PRESET_DEVICE)  # switched on by hand in the meantime

        await manager.async_set_override(True)

        self.assertEqual(hass.services.calls, [])


if __name__ == "__main__":
    unittest.main()
