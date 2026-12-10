"""Conditions: entity state switches the thermostat to manual/off, optionally with boost.

A condition belongs to exactly one thermostat. When it is met, the thermostat
is set to the chosen mode (manual with temperature, or off) and boost is
started if requested. With ``revert`` the integration restores the previous
state (mode, preset, target temperature, boost) as soon as the condition
is no longer met.

Work is state-based: for each rule it is stored whether it is currently
active. After a restart only what has actually changed is caught up.
``unavailable``/``unknown`` change nothing.
"""

from __future__ import annotations

import logging
import uuid
from collections.abc import Callable
from typing import Any

from homeassistant.const import (
    EVENT_HOMEASSISTANT_STARTED,
    STATE_UNAVAILABLE,
    STATE_UNKNOWN,
)
from homeassistant.core import CALLBACK_TYPE, CoreState, Event, HomeAssistant, State, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.event import async_call_later, async_track_state_change_event
from homeassistant.helpers.storage import Store

from .const import DOMAIN

_LOGGER = logging.getLogger(__name__)

STORAGE_VERSION = 1
STORAGE_KEY = f"{DOMAIN}.conditions"

# Some sensors (e.g. a contact sensor after a battery change, or a GPS tracker
# when changing route) flip back and forth for a few seconds ("flapping") before
# settling on a value. Without a delay, every single change immediately switches the
# thermostat – if the Zigbee/cloud round trip reacts more slowly than the flapping itself,
# the delayed confirmation arrives when the condition has long since changed again and the
# thermostat gets stuck in the wrong state. So a rule is only evaluated once its
# trigger has stayed stable for this long.
DEBOUNCE_SECONDS = 10

OPERATORS = ("eq", "ne", "gt", "lt")
MODES = ("manual", "off")
_INVALID = (STATE_UNAVAILABLE, STATE_UNKNOWN)
# Presets meaning "runs on schedule" – no temperature is set on reset for these
_PLAN_PRESETS = ("programming", "schedule", "auto", "program")


def _to_float(value: Any) -> float | None:
    try:
        return float(str(value).replace(",", "."))
    except (TypeError, ValueError):
        return None


def condition_met(rule: dict[str, Any], state: State) -> bool:
    op = rule["operator"]
    expected = str(rule.get("value", "")).strip()
    current = state.state
    if op in ("gt", "lt"):
        cur, exp = _to_float(current), _to_float(expected)
        if cur is None or exp is None:
            return False
        return cur > exp if op == "gt" else cur < exp
    cur, exp = _to_float(current), _to_float(expected)
    equal = cur == exp if cur is not None and exp is not None else current.lower() == expected.lower()
    return equal if op == "eq" else not equal


def validate_rule(data: dict[str, Any]) -> dict[str, Any]:
    """Sanitizes a rule from the frontend, raises ValueError on nonsense."""
    climate = str(data.get("climate", ""))
    entity = str(data.get("entity", ""))
    if not climate.startswith("climate."):
        raise ValueError("srv_thermostat_missing")
    if "." not in entity or entity == climate:
        raise ValueError("srv_entity_missing")
    operator = data.get("operator", "eq")
    if operator not in OPERATORS:
        raise ValueError("srv_unknown_operator")
    value = str(data.get("value", "")).strip()
    if not value:
        raise ValueError("srv_value_missing")
    if operator in ("gt", "lt") and _to_float(value) is None:
        raise ValueError("srv_value_not_number")
    mode = data.get("mode", "manual")
    if mode not in MODES:
        raise ValueError("srv_unknown_mode")
    temperature = _to_float(data.get("temperature"))
    if mode == "manual" and temperature is None:
        raise ValueError("srv_temperature_missing")
    return {
        "id": str(data.get("id") or uuid.uuid4().hex[:12]),
        "climate": climate,
        "entity": entity,
        "operator": operator,
        "value": value,
        "mode": mode,
        "temperature": temperature,
        "boost": bool(data.get("boost")) and mode == "manual",
        "revert": bool(data.get("revert", True)),
        "enabled": bool(data.get("enabled", True)),
    }


class ConditionManager:
    """Stores the conditions, watches their entities and switches the thermostats."""

    def __init__(self, hass: HomeAssistant) -> None:
        self.hass = hass
        self._store: Store[dict[str, Any]] = Store(hass, STORAGE_VERSION, STORAGE_KEY)
        self.rules: list[dict[str, Any]] = []
        # Runtime state, persisted as well:
        #   active:    climate → [rule_id, …] in activation order
        #   snapshots: climate → state before the first active condition
        self._active: dict[str, list[str]] = {}
        self._snapshots: dict[str, dict[str, Any]] = {}
        self._unsub_track: CALLBACK_TYPE | None = None
        self._unsub_start: CALLBACK_TYPE | None = None
        self._listeners: set[Callable[[], None]] = set()
        self._debounce: dict[str, CALLBACK_TYPE] = {}
        # Global pause for conditions that prevent the heating from turning on
        # (mode="off", e.g. "nobody home → off") – affects all thermostats.
        self._override = False

    # ---------- Lifecycle ----------

    async def async_load(self) -> None:
        data = await self._store.async_load() or {}
        self.rules = data.get("rules", [])
        self._active = data.get("active", {})
        self._snapshots = data.get("snapshots", {})
        self._override = data.get("override", False)
        self._track()
        if self.hass.state is CoreState.running:
            await self._evaluate_all()
        else:
            async def _started(_: Event) -> None:
                self._unsub_start = None
                await self._evaluate_all()

            self._unsub_start = self.hass.bus.async_listen_once(EVENT_HOMEASSISTANT_STARTED, _started)

    def async_unload(self) -> None:
        if self._unsub_track:
            self._unsub_track()
            self._unsub_track = None
        if self._unsub_start:
            self._unsub_start()
            self._unsub_start = None
        for cancel in self._debounce.values():
            cancel()
        self._debounce.clear()

    @callback
    def _save(self) -> None:
        self._store.async_delay_save(
            lambda: {
                "rules": self.rules,
                "active": self._active,
                "snapshots": self._snapshots,
                "override": self._override,
            },
            1,
        )
        for listener in list(self._listeners):
            listener()

    @callback
    def subscribe(self, listener: Callable[[], None]) -> CALLBACK_TYPE:
        self._listeners.add(listener)
        return lambda: self._listeners.discard(listener)

    def as_dict(self) -> dict[str, Any]:
        active = {rid for ids in self._active.values() for rid in ids}
        return {
            "rules": [{**r, "active": r["id"] in active} for r in self.rules],
            "override_active": self._override,
        }

    def _enabled(self, rule: dict[str, Any]) -> bool:
        """Whether a rule may currently take effect – takes the global override into account."""
        if not rule.get("enabled", True):
            return False
        if self._override and rule["mode"] == "off":
            return False
        return True

    async def async_set_override(self, value: bool) -> None:
        """Pauses (or re-enables) all conditions that switch the heating off (mode='off').

        When pausing, the state from before the condition is not simply restored
        (it could itself already have been "off", e.g. after a restart) – instead the
        thermostat is deliberately set to schedule so the heating really starts again.
        """
        if value == self._override:
            return
        self._override = value
        if value:
            for climate, ids in list(self._active.items()):
                off_ids = [
                    rid for rid in ids
                    if next((rule["mode"] for rule in self.rules if rule["id"] == rid), None) == "off"
                ]
                if not off_ids:
                    continue
                remaining_ids = [rid for rid in ids if rid not in off_ids]
                if remaining_ids:
                    self._active[climate] = remaining_ids
                    remaining_rule = next(r for r in self.rules if r["id"] == remaining_ids[-1])
                    await self._apply(remaining_rule)
                else:
                    self._active.pop(climate, None)
                    self._snapshots.pop(climate, None)
                    await self._set_plan(climate)
            self._track()
        self._save()
        await self._evaluate_all()

    async def _set_plan(self, climate: str) -> None:
        """Sets a thermostat to schedule/auto – regardless of whether it uses presets or hvac_mode.

        A thermostat that an "off" condition switched off can still report its schedule
        preset, so the preset alone would leave it off – it has to be turned on as well.
        """
        st = self.hass.states.get(climate)
        if st is None:
            return
        presets = st.attributes.get("preset_modes") or []
        hvac_modes = st.attributes.get("hvac_modes") or []
        preset = next((p for p in _PLAN_PRESETS if p in presets), None)
        hvac_mode = None
        if st.state == "off":
            hvac_mode = next((m for m in ("auto", "heat") if m in hvac_modes), None)
        elif not preset and "auto" in hvac_modes and st.state != "auto":
            hvac_mode = "auto"
        if hvac_mode:
            await self._call("climate", "set_hvac_mode", {"entity_id": climate, "hvac_mode": hvac_mode})
        # Turning the thermostat on can make the device fall back to another preset (and its
        # state updates asynchronously), so after that the schedule preset is always re-sent.
        if preset and (hvac_mode or st.attributes.get("preset_mode") != preset):
            await self._call("climate", "set_preset_mode", {"entity_id": climate, "preset_mode": preset})

    def _track(self) -> None:
        if self._unsub_track:
            self._unsub_track()
            self._unsub_track = None
        # Trigger entities of the rules AND the thermostats of active conditions – the latter
        # so that a manual override during an active condition is detected immediately
        # and reverted, instead of waiting for the next trigger change.
        entities = sorted(
            {r["entity"] for r in self.rules if self._enabled(r)} | set(self._active.keys())
        )
        if entities:
            self._unsub_track = async_track_state_change_event(self.hass, entities, self._on_state)

    # ---------- Changes from the frontend ----------

    async def async_save_rule(self, data: dict[str, Any]) -> dict[str, Any]:
        rule = validate_rule(data)
        if cancel := self._debounce.pop(rule["id"], None):
            cancel()
        old = next((r for r in self.rules if r["id"] == rule["id"]), None)
        if old:
            self.rules[self.rules.index(old)] = rule
            # Thermostat switched or deactivated: cleanly end the old rule
            if self._is_active(old) and (old["climate"] != rule["climate"] or not rule["enabled"]):
                await self._deactivate(old)
        else:
            self.rules.append(rule)
        self._track()
        self._save()
        await self._evaluate(rule, reapply=True)
        return rule

    async def async_delete_rule(self, rule_id: str) -> None:
        if cancel := self._debounce.pop(rule_id, None):
            cancel()
        rule = next((r for r in self.rules if r["id"] == rule_id), None)
        if not rule:
            return
        if self._is_active(rule):
            await self._deactivate(rule)
        self.rules.remove(rule)
        self._track()
        self._save()

    # ---------- Evaluation ----------

    def _is_active(self, rule: dict[str, Any]) -> bool:
        return rule["id"] in self._active.get(rule["climate"], [])

    async def _evaluate_all(self) -> None:
        # Clean up rules whose thermostat has disappeared or that were deleted
        known = {r["id"] for r in self.rules}
        for climate, ids in list(self._active.items()):
            self._active[climate] = [i for i in ids if i in known]
            if not self._active[climate]:
                self._active.pop(climate)
                self._snapshots.pop(climate, None)
        self._track()
        for rule in list(self.rules):
            await self._evaluate(rule)

    @callback
    def _on_state(self, event: Event) -> None:
        entity_id = event.data["entity_id"]
        for rule in self.rules:
            if rule["entity"] == entity_id:
                self._debounced_evaluate(rule)
        if entity_id in self._active:
            self.hass.async_create_task(self._enforce(entity_id))

    @callback
    def _debounced_evaluate(self, rule: dict[str, Any]) -> None:
        """Evaluates a rule only once its trigger has stayed stable for DEBOUNCE_SECONDS.

        Prevents brief flapping (loose contact, GPS jump) from switching the thermostat
        in the middle of a command that has not yet been confirmed – see DEBOUNCE_SECONDS.
        """
        if cancel := self._debounce.pop(rule["id"], None):
            cancel()

        @callback
        def _fire(_now: Any) -> None:
            self._debounce.pop(rule["id"], None)
            self.hass.async_create_task(self._evaluate(rule))

        self._debounce[rule["id"]] = async_call_later(self.hass, DEBOUNCE_SECONDS, _fire)

    async def _enforce(self, climate: str) -> None:
        """Re-enforce the most recently activated condition if it was manually overridden.

        _apply() only changes what actually differs – if the state is already correct
        (e.g. because this very call triggered the change), nothing happens,
        so the chain stops immediately.
        """
        ids = self._active.get(climate)
        if not ids:
            return
        rule = next((r for r in self.rules if r["id"] == ids[-1]), None)
        if rule:
            await self._apply(rule)

    async def _evaluate(self, rule: dict[str, Any], reapply: bool = False) -> None:
        active = self._is_active(rule)
        if not self._enabled(rule):
            if active:
                await self._deactivate(rule)
            return
        state = self.hass.states.get(rule["entity"])
        if state is None or state.state in _INVALID:
            return
        met = condition_met(rule, state)
        if met and not active:
            await self._activate(rule)
        elif met and reapply:
            await self._apply(rule)
        elif not met and active:
            await self._deactivate(rule)

    async def _activate(self, rule: dict[str, Any]) -> None:
        climate = rule["climate"]
        if not self._active.get(climate):
            self._snapshots[climate] = self._snapshot(climate)
        self._active.setdefault(climate, []).append(rule["id"])
        self._track()
        self._save()
        _LOGGER.info("Bedingung %s erfüllt (%s) – schalte %s", rule["id"], rule["entity"], climate)
        await self._apply(rule)

    async def _deactivate(self, rule: dict[str, Any]) -> None:
        climate = rule["climate"]
        ids = self._active.get(climate, [])
        if rule["id"] in ids:
            ids.remove(rule["id"])
        remaining = [r for i in ids for r in self.rules if r["id"] == i]
        snapshot = self._snapshots.get(climate)
        if not ids:
            self._active.pop(climate, None)
            self._snapshots.pop(climate, None)
            self._track()
        self._save()
        if remaining:
            # Another condition for the same thermostat is still active – it takes over
            if rule.get("boost") and not remaining[-1].get("boost"):
                await self._set_boost(climate, False)
            await self._apply(remaining[-1])
        elif rule.get("revert") and snapshot:
            _LOGGER.info("Bedingung %s nicht mehr erfüllt – stelle %s wieder her", rule["id"], climate)
            await self._restore(climate, snapshot, boost_was_set=rule.get("boost", False))

    # ---------- Switching the thermostat ----------

    def _snapshot(self, climate: str) -> dict[str, Any]:
        st = self.hass.states.get(climate)
        if st is None:
            return {}
        boost = self._boost(climate)
        return {
            "state": st.state,
            "preset_mode": st.attributes.get("preset_mode"),
            "temperature": st.attributes.get("temperature"),
            "boost": self._boost_on(boost) if boost else False,
        }

    async def _call(self, domain: str, service: str, data: dict[str, Any]) -> None:
        try:
            await self.hass.services.async_call(domain, service, data, blocking=True)
        except (HomeAssistantError, ValueError) as err:
            _LOGGER.warning("%s.%s für %s fehlgeschlagen: %s", domain, service, data.get("entity_id"), err)

    async def _apply(self, rule: dict[str, Any]) -> None:
        climate = rule["climate"]
        st = self.hass.states.get(climate)
        if st is None:
            _LOGGER.warning("Thermostat %s nicht gefunden", climate)
            return
        hvac_modes = st.attributes.get("hvac_modes") or []
        presets = st.attributes.get("preset_modes") or []
        if rule["mode"] == "off":
            if "off" in hvac_modes and st.state != "off":
                await self._call("climate", "set_hvac_mode", {"entity_id": climate, "hvac_mode": "off"})
            return
        # Manual: Moes & co. via preset "manual", Sonoff & co. via hvac_mode "heat"
        if "manual" in presets:
            if st.attributes.get("preset_mode") != "manual":
                await self._call("climate", "set_preset_mode", {"entity_id": climate, "preset_mode": "manual"})
        elif "heat" in hvac_modes and st.state != "heat":
            await self._call("climate", "set_hvac_mode", {"entity_id": climate, "hvac_mode": "heat"})
        if rule.get("temperature") is not None and st.attributes.get("temperature") != rule["temperature"]:
            await self._call("climate", "set_temperature", {"entity_id": climate, "temperature": rule["temperature"]})
        if rule.get("boost"):
            await self._set_boost(climate, True)

    async def _restore(self, climate: str, snap: dict[str, Any], boost_was_set: bool) -> None:
        st = self.hass.states.get(climate)
        if st is None or not snap:
            return
        if boost_was_set and not snap.get("boost"):
            await self._set_boost(climate, False)
        presets = st.attributes.get("preset_modes") or []
        hvac_modes = st.attributes.get("hvac_modes") or []
        preset = snap.get("preset_mode")
        if preset and preset in presets and preset != "boost" and preset != st.attributes.get("preset_mode"):
            await self._call("climate", "set_preset_mode", {"entity_id": climate, "preset_mode": preset})
        state = snap.get("state")
        if state in hvac_modes and state != st.state:
            await self._call("climate", "set_hvac_mode", {"entity_id": climate, "hvac_mode": state})
        # Restore the old target temperature only in manual operation – in schedule mode the schedule dictates it
        manual = state not in ("auto", "off", None) and (preset or "") not in _PLAN_PRESETS
        if manual and snap.get("temperature") is not None:
            await self._call("climate", "set_temperature", {"entity_id": climate, "temperature": snap["temperature"]})

    # Boost as in the card: switch (Moes …), select "temporary mode" (Sonoff) or preset "boost"
    def _boost(self, climate: str) -> dict[str, str] | None:
        states = self.hass.states
        registry = er.async_get(self.hass)
        entry = registry.async_get(climate)
        candidates: list[str] = []
        if entry and entry.device_id:
            candidates = [e.entity_id for e in er.async_entries_for_device(registry, entry.device_id)]
        object_id = climate.split(".", 1)[1]
        candidates += [f"switch.{object_id}_boost_heating", f"select.{object_id}_temporary_mode_mode"]
        for eid in candidates:
            if eid.startswith("switch.") and "boost" in eid and states.get(eid):
                return {"kind": "switch", "id": eid}
        for eid in candidates:
            st = states.get(eid)
            if eid.startswith("select.") and eid.endswith("temporary_mode_mode") and st and "boost" in (st.attributes.get("options") or []):
                return {"kind": "select", "id": eid}
        st = states.get(climate)
        if st and "boost" in (st.attributes.get("preset_modes") or []):
            return {"kind": "preset", "id": climate}
        return None

    def _boost_on(self, boost: dict[str, str]) -> bool:
        st = self.hass.states.get(boost["id"])
        if st is None:
            return False
        if boost["kind"] == "switch":
            return st.state == "on"
        if boost["kind"] == "select":
            return st.state == "boost"
        return st.attributes.get("preset_mode") == "boost"

    async def _set_boost(self, climate: str, on: bool) -> None:
        boost = self._boost(climate)
        if not boost or self._boost_on(boost) == on:
            return
        if boost["kind"] == "switch":
            await self._call("switch", "turn_on" if on else "turn_off", {"entity_id": boost["id"]})
        elif boost["kind"] == "select":
            options = self.hass.states.get(boost["id"]).attributes.get("options") or []
            off = "disabled" if "disabled" in options else next((o for o in options if o != "boost"), None)
            if on or off:
                await self._call("select", "select_option", {"entity_id": boost["id"], "option": "boost" if on else off})
        else:
            presets = self.hass.states.get(climate).attributes.get("preset_modes") or []
            back = next((p for p in ("none", "comfort", "home", "eco") if p in presets), None)
            if on or back:
                await self._call("climate", "set_preset_mode", {"entity_id": climate, "preset_mode": "boost" if on else back})
