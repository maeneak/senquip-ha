"""What the entities report in a real Home Assistant core."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

from homeassistant.core import Event, HomeAssistant, callback

import custom_components.senquip.coordinator as coordinator_module
from custom_components.senquip.const import EVENT_DM1_FAULT
from custom_components.senquip.fault_history import fault_history_store_key
from support import (
    DEVICE,
    ENGINE_OFF,
    ENGINE_ON,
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
