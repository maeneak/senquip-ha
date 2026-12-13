"""What the entities report in a real Home Assistant core."""

from __future__ import annotations

import asyncio
import json
import logging
from pathlib import Path

from homeassistant.components import mqtt as ha_mqtt
from homeassistant.const import EVENT_HOMEASSISTANT_STARTED
from homeassistant.core import CoreState, Event, HomeAssistant, callback
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers import trigger as trigger_helper
from homeassistant.helpers.update_coordinator import CoordinatorEntity

import custom_components.senquip.coordinator as coordinator_module
from custom_components.senquip.const import DOMAIN, EVENT_DM1_FAULT
from custom_components.senquip.event import SenquipFaultEvent
from custom_components.senquip.fault_history import fault_history_store_key
from custom_components.senquip.sensor import SenquipDM1FaultHistorySensor
from support import (
    DEVICE,
    ENGINE_OFF,
    ENGINE_ON,
    ENGINE_ON_FAULT_CLEARED,
    ENGINE_ON_WITH_FAULT,
    TOPIC,
    add_entry,
    entry_data,
    errors,
    set_up,
    state_of,
)


async def _publish(hass: HomeAssistant, mqtt, payload, topic: str = TOPIC) -> None:
    mqtt.publish(topic, payload)
    await hass.async_block_till_done()


async def test_a_payload_updates_the_states(hass: HomeAssistant, mqtt, caplog) -> None:
    await set_up(hass, add_entry(hass))
    assert state_of(hass, "can.can2.j1939.spn190").state == "unavailable"
    assert state_of(hass, "connectivity", "binary_sensor").state == "off"

    await _publish(hass, mqtt, ENGINE_ON)

    assert state_of(hass, "internal.main.vin").state == "28.1"
    speed = state_of(hass, "can.can2.j1939.spn190")
    assert speed.state == "1845.0"
    assert speed.attributes["unit_of_measurement"] == "rpm"
    assert speed.attributes["state_class"] == "measurement"
    assert state_of(hass, "connectivity", "binary_sensor").state == "on"
    assert state_of(hass, "can2_connectivity", "binary_sensor").state == "on"
    assert state_of(hass, "can2_device_active", "binary_sensor").state == "on"
    assert errors(caplog) == []


async def test_entities_are_named_after_their_device(hass: HomeAssistant, mqtt) -> None:
    await set_up(hass, add_entry(hass))
    await _publish(hass, mqtt, ENGINE_ON)

    running = state_of(hass, "can2_device_active", "binary_sensor")
    assert running.attributes["friendly_name"] == "Starboard Senquip Running"
    assert running.attributes["device_class"] == "running"
    assert running.entity_id.startswith("binary_sensor.starboard_senquip_running")


async def test_a_port_that_goes_quiet_is_unavailable_and_not_running(
    hass: HomeAssistant, mqtt, caplog
) -> None:
    await set_up(hass, add_entry(hass))
    await _publish(hass, mqtt, ENGINE_ON)

    await _publish(hass, mqtt, ENGINE_OFF)

    assert state_of(hass, "internal.main.vin").state == "27.9"
    assert state_of(hass, "can.can2.j1939.spn190").state == "unavailable"
    assert state_of(hass, "connectivity", "binary_sensor").state == "on"
    assert state_of(hass, "can2_connectivity", "binary_sensor").state == "off"
    assert state_of(hass, "can2_device_active", "binary_sensor").state == "off"
    assert errors(caplog) == []


async def test_a_senquip_that_stops_publishing_goes_offline(
    hass: HomeAssistant, mqtt, monkeypatch, caplog
) -> None:
    monkeypatch.setattr(coordinator_module, "DEVICE_TIMEOUT", 0.05)
    await set_up(hass, add_entry(hass))
    await _publish(hass, mqtt, ENGINE_ON)
    assert state_of(hass, "connectivity", "binary_sensor").state == "on"

    await asyncio.sleep(0.2)
    await hass.async_block_till_done()

    assert state_of(hass, "connectivity", "binary_sensor").state == "off"
    assert state_of(hass, "internal.main.vin").state == "unavailable"
    assert state_of(hass, "can2_device_active", "binary_sensor").state == "off"
    assert errors(caplog) == []


async def test_on_a_topic_with_a_wildcard_only_its_own_senquip_is_read(
    hass: HomeAssistant, mqtt, caplog
) -> None:
    """Such a topic also delivers what the other Senquip publishes."""
    await set_up(hass, add_entry(hass, entry_data(topic="senquip/quad/+/json")))

    await _publish(hass, mqtt, {**ENGINE_ON, "deviceid": "DEMOPORT1"}, "senquip/quad/port/json")

    assert state_of(hass, "connectivity", "binary_sensor").state == "off"
    assert state_of(hass, "can.can2.j1939.spn190").state == "unavailable"
    assert "Ignoring data from Senquip DEMOPORT1" in caplog.text

    await _publish(hass, mqtt, ENGINE_ON, "senquip/quad/stbd/json")

    assert state_of(hass, "connectivity", "binary_sensor").state == "on"
    assert state_of(hass, "can.can2.j1939.spn190").state == "1845.0"
    assert errors(caplog) == []


async def test_a_text_value_is_shown_as_text(hass: HomeAssistant, mqtt, caplog) -> None:
    """Home Assistant refuses text from a sensor that has a state class."""
    data = entry_data(["internal.main.vin", "internal.main.note"], ports=("internal",))
    await set_up(hass, add_entry(hass, data))

    await _publish(hass, mqtt, {**ENGINE_OFF, "vin": 28.1, "note": "bilge high"})

    note = state_of(hass, "internal.main.note")
    assert note.state == "bilge high"
    assert "state_class" not in note.attributes
    assert state_of(hass, "internal.main.vin").state == "28.1"
    assert errors(caplog) == []


async def test_a_fault_is_logged_announced_and_kept(
    hass: HomeAssistant, mqtt, tmp_path: Path, caplog
) -> None:
    events: list[Event] = []

    @callback
    def heard(event: Event) -> None:
        events.append(event)

    hass.bus.async_listen(EVENT_DM1_FAULT, heard)
    entry = add_entry(hass)
    await set_up(hass, entry)

    await _publish(hass, mqtt, ENGINE_ON_WITH_FAULT)

    history = state_of(hass, "can.can2.j1939.dm1.fault_history")
    assert history.state == "1"
    assert history.attributes["active_faults"] == 1
    [fault] = history.attributes["faults"]
    assert (fault["spn"], fault["fmi"]) == (520198, 2)
    assert state_of(hass, "can.can1.j1939.dm1.fault_history").state == "0"
    [event] = events
    assert (event.data["spn"], event.data["fmi"]) == (520198, 2)

    # A reload reads the log back from .storage
    await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()

    stored = json.loads((tmp_path / ".storage" / fault_history_store_key(DEVICE, "can2")).read_text())
    assert [(e["spn"], e["fmi"]) for e in stored["data"]["entries"]] == [(520198, 2)]
    history = state_of(hass, "can.can2.j1939.dm1.fault_history")
    assert history.state == "1"
    assert [(f["spn"], f["fmi"]) for f in history.attributes["faults"]] == [(520198, 2)]
    assert errors(caplog) == []


def _count_adds(monkeypatch, cls: type) -> list[str]:
    """The entity ID of every entity of a class, each time one is added."""
    added: list[str] = []
    add_hook = CoordinatorEntity.async_added_to_hass

    async def count_and_add(self) -> None:
        if isinstance(self, cls):
            added.append(self.entity_id)
        await add_hook(self)

    # On Home Assistant's own class: a hook on a class of the integration
    # would make Home Assistant remove the entity and add it again
    monkeypatch.setattr(CoordinatorEntity, "async_added_to_hass", count_and_add)
    return added


async def test_a_new_entity_id_leaves_the_fault_history_sensor_in_place(
    hass: HomeAssistant, mqtt, monkeypatch, caplog
) -> None:
    """Its class has no add or remove hook, so the ID is changed in place.

    Until 2027.11 Home Assistant removes an entity of a custom integration
    and adds it again when its entity ID is changed, if its class has such
    a hook and does not say that it takes the new ID in place.
    """
    added = _count_adds(monkeypatch, SenquipDM1FaultHistorySensor)
    events: list[Event] = []

    @callback
    def heard(event: Event) -> None:
        events.append(event)

    hass.bus.async_listen(EVENT_DM1_FAULT, heard)
    await set_up(hass, add_entry(hass))
    await _publish(hass, mqtt, ENGINE_ON_WITH_FAULT)
    registry = er.async_get(hass)
    old_id = registry.async_get_entity_id(
        "sensor", DOMAIN, f"{DEVICE}_can.can2.j1939.dm1.fault_history"
    )
    assert len(added) == 2  # one sensor for each port, when the entry was set up

    registry.async_update_entity(old_id, new_entity_id="sensor.main_engine_faults")
    await hass.async_block_till_done()

    assert len(added) == 2
    assert hass.states.get(old_id) is None
    assert hass.states.get("sensor.main_engine_faults").state == "1"

    # The log goes on under the new ID: the fault clears
    await _publish(hass, mqtt, ENGINE_ON_FAULT_CLEARED)

    history = hass.states.get("sensor.main_engine_faults")
    assert (history.state, history.attributes["active_faults"]) == ("1", 0)
    assert [(event.data["status"], event.data["entity_id"]) for event in events] == [
        ("active", old_id),
        ("cleared", "sensor.main_engine_faults"),
    ]
    assert errors(caplog) == []


# ── The fault sensor and the fault event entity ─────────────────────────

# The engine itself (source 0) reports a second fault: SPN 520202, FMI 14
SECOND_FAULT_FRAME = {"id": 0x18FECA00, "data": "D0FF0AF0EE01FFFF"}
EMERGENCY_STOP = "SPN 520198: Emergency Stop (FMI 2: Data Erratic/Incorrect)"


def _state_changes(hass: HomeAssistant, entity_id: str) -> list:
    """Every state that the entity gets from now on."""
    states: list = []

    @callback
    def changed(event: Event) -> None:
        if event.data["entity_id"] == entity_id:
            states.append(event.data["new_state"])

    hass.bus.async_listen("state_changed", changed)
    return states


async def test_a_fault_turns_the_fault_sensor_on_and_is_an_event(
    hass: HomeAssistant, mqtt, caplog
) -> None:
    await set_up(hass, add_entry(hass))
    assert state_of(hass, "can2_fault", "binary_sensor").state == "unavailable"
    fault_event = state_of(hass, "can2_fault_event", "event")
    assert fault_event.state == "unknown"
    assert fault_event.attributes["event_types"] == ["active", "cleared"]
    events = _state_changes(hass, fault_event.entity_id)

    await _publish(hass, mqtt, ENGINE_ON)

    fault = state_of(hass, "can2_fault", "binary_sensor")
    assert fault.state == "off"
    assert fault.attributes["device_class"] == "problem"
    assert fault.attributes["friendly_name"] == "Starboard Senquip Fault"
    # The payload has no DM1 message
    assert (fault.attributes["active_faults"], fault.attributes["description"]) == (
        0,
        "No DM1 Received",
    )
    assert events == []

    await _publish(hass, mqtt, ENGINE_ON_WITH_FAULT)

    fault = state_of(hass, "can2_fault", "binary_sensor")
    assert fault.state == "on"
    assert (fault.attributes["active_faults"], fault.attributes["description"]) == (
        1,
        EMERGENCY_STOP,
    )
    assert state_of(hass, "can1_fault", "binary_sensor").state == "off"
    [raised] = events
    assert raised.attributes["event_type"] == "active"
    assert (raised.attributes["spn"], raised.attributes["fmi"]) == (520198, 2)
    assert raised.attributes["description"] == EMERGENCY_STOP
    assert raised.attributes["lamps"] == ["Protect"]
    assert raised.attributes["source_address"] == 0x27
    assert raised.attributes["cleared"] is None
    assert "status" not in raised.attributes and "active" not in raised.attributes
    assert state_of(hass, "can1_fault_event", "event").state == "unknown"

    # The fault stays: no further event
    await _publish(hass, mqtt, {**ENGINE_ON_WITH_FAULT, "ts": ENGINE_ON_WITH_FAULT["ts"] + 1})
    assert len(events) == 1

    await _publish(hass, mqtt, ENGINE_ON_FAULT_CLEARED)

    fault = state_of(hass, "can2_fault", "binary_sensor")
    assert (fault.state, fault.attributes["description"]) == ("off", "No Active Fault")
    cleared = events[1]
    assert len(events) == 2
    assert cleared.attributes["event_type"] == "cleared"
    assert (cleared.attributes["spn"], cleared.attributes["fmi"]) == (520198, 2)
    assert cleared.attributes["cleared"] is not None
    assert cleared.state > raised.state  # each event has the time it was made
    assert errors(caplog) == []


async def test_the_fault_entities_need_no_dm1_signal(hass: HomeAssistant, mqtt, caplog) -> None:
    """A port's faults are logged whatever is selected on it."""
    heard: list[Event] = []

    @callback
    def on_bus(event: Event) -> None:
        heard.append(event)

    hass.bus.async_listen(EVENT_DM1_FAULT, on_bus)
    await set_up(hass, add_entry(hass, entry_data(["can.can2.j1939.spn190"])))

    await _publish(hass, mqtt, ENGINE_ON_WITH_FAULT)

    assert state_of(hass, "can2_fault", "binary_sensor").state == "on"
    assert state_of(hass, "can2_fault_event", "event").attributes["event_type"] == "active"
    history = state_of(hass, "can.can2.j1939.dm1.fault_history")
    assert (history.state, history.attributes["active_faults"]) == ("1", 1)
    assert [(event.data["status"], event.data["spn"]) for event in heard] == [("active", 520198)]
    assert errors(caplog) == []


async def test_two_faults_in_one_payload_are_two_events(hass: HomeAssistant, mqtt, caplog) -> None:
    await set_up(hass, add_entry(hass))
    events = _state_changes(hass, state_of(hass, "can2_fault_event", "event").entity_id)
    payload = {
        **ENGINE_ON_WITH_FAULT,
        "can2": [*ENGINE_ON_WITH_FAULT["can2"], SECOND_FAULT_FRAME],
    }

    await _publish(hass, mqtt, payload)

    assert sorted(state.attributes["spn"] for state in events) == [520198, 520202]
    assert {state.attributes["event_type"] for state in events} == {"active"}
    assert events[0].state < events[1].state
    fault = state_of(hass, "can2_fault", "binary_sensor")
    assert (fault.state, fault.attributes["active_faults"]) == ("on", 2)
    assert errors(caplog) == []


async def test_a_quiet_port_has_no_fault_state_and_keeps_its_last_event(
    hass: HomeAssistant, mqtt, caplog
) -> None:
    """The fault that was active when the engine was switched off is not
    shown as one when the engine is back, until an ECU reports it again."""
    await set_up(hass, add_entry(hass))
    await _publish(hass, mqtt, ENGINE_ON_WITH_FAULT)
    fault_event = state_of(hass, "can2_fault_event", "event")
    events = _state_changes(hass, fault_event.entity_id)

    await _publish(hass, mqtt, ENGINE_OFF)

    assert state_of(hass, "can2_fault", "binary_sensor").state == "unavailable"
    assert state_of(hass, "can2_fault_event", "event").state == fault_event.state

    await _publish(hass, mqtt, {**ENGINE_ON, "ts": ENGINE_OFF["ts"] + 5})

    assert state_of(hass, "can2_fault", "binary_sensor").state == "off"
    # The log has not seen it clear, so there is no event either
    assert state_of(hass, "can.can2.j1939.dm1.fault_history").attributes["active_faults"] == 1
    assert events == []
    assert errors(caplog) == []


async def test_a_reload_keeps_the_last_event_and_makes_none(
    hass: HomeAssistant, mqtt, caplog
) -> None:
    entry = add_entry(hass)
    await set_up(hass, entry)
    await _publish(hass, mqtt, ENGINE_ON_WITH_FAULT)
    before = state_of(hass, "can2_fault_event", "event")

    await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    events = _state_changes(hass, before.entity_id)
    # The fault is still active after the reload: the log knows it already
    await _publish(hass, mqtt, {**ENGINE_ON_WITH_FAULT, "ts": ENGINE_ON_WITH_FAULT["ts"] + 1})

    after = state_of(hass, "can2_fault_event", "event")
    assert after.state == before.state
    assert (after.attributes["event_type"], after.attributes["spn"]) == ("active", 520198)
    assert events == []
    assert state_of(hass, "can2_fault", "binary_sensor").state == "on"
    assert errors(caplog) == []


async def test_a_new_entity_id_leaves_the_fault_event_entity_in_place(
    hass: HomeAssistant, mqtt, monkeypatch, caplog
) -> None:
    added = _count_adds(monkeypatch, SenquipFaultEvent)
    await set_up(hass, add_entry(hass))
    await _publish(hass, mqtt, ENGINE_ON_WITH_FAULT)
    old_id = state_of(hass, "can2_fault_event", "event").entity_id
    assert len(added) == 2  # one for each port, when the entry was set up

    er.async_get(hass).async_update_entity(old_id, new_entity_id="event.main_engine_faults")
    await hass.async_block_till_done()

    assert len(added) == 2
    assert hass.states.get(old_id) is None
    assert hass.states.get("event.main_engine_faults").attributes["event_type"] == "active"

    await _publish(hass, mqtt, ENGINE_ON_FAULT_CLEARED)

    assert hass.states.get("event.main_engine_faults").attributes["event_type"] == "cleared"
    assert errors(caplog) == []


async def test_an_automation_can_trigger_on_a_fault_event(hass: HomeAssistant, mqtt, caplog) -> None:
    """With Home Assistant's own trigger for event entities, as the README shows."""
    await set_up(hass, add_entry(hass))
    entity_id = state_of(hass, "can2_fault_event", "event").entity_id
    # As an automation's `triggers:` are read
    written = cv.TRIGGER_SCHEMA(
        [
            {
                "trigger": "event.received",
                "target": {"entity_id": entity_id},
                "options": {"event_type": ["active"]},
            }
        ]
    )
    config = await trigger_helper.async_validate_trigger_config(hass, written)
    triggered: list[dict] = []

    async def action(variables: dict, context=None) -> None:
        triggered.append(variables["trigger"])

    detach = await trigger_helper.async_initialize_triggers(
        hass, config, action, DOMAIN, "fault test", logging.getLogger(__name__).log
    )
    try:
        await _publish(hass, mqtt, ENGINE_ON)
        assert triggered == []

        await _publish(hass, mqtt, ENGINE_ON_WITH_FAULT)
        [trigger] = triggered
        assert trigger["entity_id"] == entity_id
        assert trigger["to_state"].attributes["description"] == EMERGENCY_STOP
        assert trigger["to_state"].attributes["lamps"] == ["Protect"]

        # Clearing is an event of the other type, which this trigger leaves out
        await _publish(hass, mqtt, ENGINE_ON_FAULT_CLEARED)
        assert len(triggered) == 1
    finally:
        detach()
    assert errors(caplog) == []


async def test_a_fault_in_a_retained_payload_is_an_event_when_the_entities_are_there(
    hass: HomeAssistant, mqtt, monkeypatch, caplog
) -> None:
    """A retained payload arrives with the subscription, before the entities are added.

    Home Assistant drops a state that an entity writes while it is added, so
    an event made then would be the first state of the entity, which no
    trigger takes as an event. The fault is logged once the platforms are set
    up, and is an event then, without waiting for the next payload.
    """
    entry = add_entry(hass)
    await set_up(hass, entry)
    await _publish(hass, mqtt, ENGINE_ON)
    entity_id = state_of(hass, "can2_fault_event", "event").entity_id
    written = cv.TRIGGER_SCHEMA(
        [
            {
                "trigger": "event.received",
                "target": {"entity_id": entity_id},
                "options": {"event_type": ["active"]},
            }
        ]
    )
    config = await trigger_helper.async_validate_trigger_config(hass, written)
    triggered: list[dict] = []
    heard: list[Event] = []

    async def action(variables: dict, context=None) -> None:
        triggered.append(variables["trigger"])

    @callback
    def on_bus(event: Event) -> None:
        heard.append(event)

    hass.bus.async_listen(EVENT_DM1_FAULT, on_bus)
    detach = await trigger_helper.async_initialize_triggers(
        hass, config, action, DOMAIN, "fault test", logging.getLogger(__name__).log
    )
    subscribe = ha_mqtt.async_subscribe

    async def subscribe_and_deliver_retained(hass, topic, msg_callback, *args, **kwargs):
        unsubscribe = await subscribe(hass, topic, msg_callback, *args, **kwargs)
        mqtt.publish(TOPIC, ENGINE_ON_WITH_FAULT)
        return unsubscribe

    monkeypatch.setattr(ha_mqtt, "async_subscribe", subscribe_and_deliver_retained)
    try:
        await hass.config_entries.async_reload(entry.entry_id)
        await hass.async_block_till_done()

        # Logged, shown and told once the entities are in place
        assert state_of(hass, "can2_fault", "binary_sensor").state == "on"
        history = state_of(hass, "can.can2.j1939.dm1.fault_history")
        assert (history.state, history.attributes["active_faults"]) == ("1", 1)
        fault_event = hass.states.get(entity_id)
        assert (fault_event.attributes["event_type"], fault_event.attributes["spn"]) == (
            "active",
            520198,
        )
        assert [trigger["to_state"].attributes["spn"] for trigger in triggered] == [520198]
        assert [(event.data["status"], event.data["spn"]) for event in heard] == [
            ("active", 520198)
        ]

        # ...once: the fault still active in the next payload is nothing new
        await _publish(hass, mqtt, {**ENGINE_ON_WITH_FAULT, "ts": ENGINE_ON_WITH_FAULT["ts"] + 1})
        assert (len(triggered), len(heard)) == (1, 1)
    finally:
        detach()
    assert errors(caplog) == []


async def _on_an_active_fault(hass: HomeAssistant, entity_id: str) -> tuple[list[dict], object]:
    """Attach the trigger of the README's automation. Returns what it triggered, and what detaches it."""
    written = cv.TRIGGER_SCHEMA(
        [
            {
                "trigger": "event.received",
                "target": {"entity_id": entity_id},
                "options": {"event_type": ["active"]},
            }
        ]
    )
    config = await trigger_helper.async_validate_trigger_config(hass, written)
    triggered: list[dict] = []

    async def action(variables: dict, context=None) -> None:
        triggered.append(variables["trigger"])

    detach = await trigger_helper.async_initialize_triggers(
        hass, config, action, DOMAIN, "fault test", logging.getLogger(__name__).log
    )
    return triggered, detach


async def test_two_faults_in_one_payload_trigger_an_automation_twice(
    hass: HomeAssistant, mqtt, caplog
) -> None:
    """Their events are made one right after the other, each with a state of its own."""
    await set_up(hass, add_entry(hass))
    await _publish(hass, mqtt, ENGINE_ON)
    entity_id = state_of(hass, "can2_fault_event", "event").entity_id
    triggered, detach = await _on_an_active_fault(hass, entity_id)
    try:
        await _publish(
            hass,
            mqtt,
            {
                **ENGINE_ON_WITH_FAULT,
                "can2": [*ENGINE_ON_WITH_FAULT["can2"], SECOND_FAULT_FRAME],
            },
        )
        assert sorted(trigger["to_state"].attributes["spn"] for trigger in triggered) == [
            520198,
            520202,
        ]
    finally:
        detach()
    assert errors(caplog) == []


async def test_a_fault_that_came_while_home_assistant_started_is_an_event_once_it_has(
    hass: HomeAssistant, mqtt, caplog
) -> None:
    """Automations arm their triggers at the end of the start, just before
    Home Assistant says that it has started. An event that is made before
    that triggers none, and the fault would then be in the log as nothing new.
    """
    hass.set_state(CoreState.not_running)
    await set_up(hass, add_entry(hass))
    entity_id = state_of(hass, "can2_fault_event", "event").entity_id
    await _publish(hass, mqtt, ENGINE_ON_WITH_FAULT)

    # What the port reports is shown. Nothing is logged yet, and nothing told
    assert state_of(hass, "can2_fault", "binary_sensor").state == "on"
    assert state_of(hass, "can.can2.j1939.dm1.fault_history").state == "0"
    assert hass.states.get(entity_id).state == "unknown"

    triggered, detach = await _on_an_active_fault(hass, entity_id)
    try:
        hass.set_state(CoreState.running)
        hass.bus.async_fire(EVENT_HOMEASSISTANT_STARTED)
        await hass.async_block_till_done()

        history = state_of(hass, "can.can2.j1939.dm1.fault_history")
        assert (history.state, history.attributes["active_faults"]) == ("1", 1)
        assert hass.states.get(entity_id).attributes["event_type"] == "active"
        assert [trigger["to_state"].attributes["spn"] for trigger in triggered] == [520198]

        # From then on with every payload
        await _publish(hass, mqtt, ENGINE_ON_FAULT_CLEARED)
        assert hass.states.get(entity_id).attributes["event_type"] == "cleared"
    finally:
        detach()
    assert errors(caplog) == []


async def test_the_sensors_show_a_payload_before_its_fault_is_an_event(
    hass: HomeAssistant, mqtt, caplog
) -> None:
    """An automation that the event triggers reads the other entities at once.

    The coordinator updates its entities in the order they were added, and
    the event entities are added last.
    """
    await set_up(hass, add_entry(hass))
    await _publish(hass, mqtt, ENGINE_ON)
    event_id = state_of(hass, "can2_fault_event", "event").entity_id
    seen: list[tuple] = []

    @callback
    def at_the_event(event: Event) -> None:
        if event.data["entity_id"] == event_id:
            seen.append(
                (
                    state_of(hass, "internal.main.vin").state,
                    state_of(hass, "can.can2.j1939.dm1.active_fault").state,
                    state_of(hass, "can2_fault", "binary_sensor").state,
                    state_of(hass, "can.can2.j1939.dm1.fault_history").attributes["active_faults"],
                )
            )

    hass.bus.async_listen("state_changed", at_the_event)
    await _publish(hass, mqtt, {**ENGINE_ON_WITH_FAULT, "vin": 24.6})
    assert seen == [("24.6", EMERGENCY_STOP, "on", 1)]

    await _publish(hass, mqtt, {**ENGINE_ON_FAULT_CLEARED, "vin": 27.2})
    assert seen[1:] == [("27.2", "No Active Fault", "off", 0)]
    assert errors(caplog) == []
