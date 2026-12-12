"""Changing a Senquip's name or topic, in a real Home Assistant core.

Home Assistant offers "Reconfigure" on an entry whose flow has the step. The
step updates the entry and Home Assistant reloads it: the subscription moves
to the new topic, the devices take the new name, and the entities keep their
IDs.
"""

from __future__ import annotations

import asyncio
import re
from typing import Any

import pytest
from homeassistant.config_entries import SOURCE_RECONFIGURE, SOURCE_USER, ConfigEntryState
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.translation import async_get_translations

from custom_components.senquip.config_flow import _name_and_topic_errors
from custom_components.senquip.const import (
    CONF_DEVICE_ID,
    CONF_DEVICE_NAME,
    CONF_MQTT_TOPIC,
    CONF_PORT_CONFIGS,
    CONF_SELECTED_SIGNALS,
    DOMAIN,
)
from support import (
    DEVICE,
    ENGINE_ON,
    NAME,
    TOPIC,
    add_entry,
    entry_data,
    errors,
    set_up,
    signal_input,
    state_of,
    ticked,
)
from test_config_flow import _configure, _follow

NEW_TOPIC = "senquip/quad/engine-room/json"
ENGINE_SPEED = "can.can2.j1939.spn190"
# The same engine a few seconds later, at 1500 rpm
ENGINE_AT_1500 = {
    **ENGINE_ON,
    "ts": ENGINE_ON["ts"] + 5.0,
    "can2": [{"id": 0x0CF00400, "data": "F07D82E02E00F482"}],
}


async def _open(hass: HomeAssistant, entry) -> dict[str, Any]:
    """Press Reconfigure on an entry."""
    return await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": SOURCE_RECONFIGURE, "entry_id": entry.entry_id}
    )


async def _reconfigure(hass: HomeAssistant, entry, name: str, topic: str) -> dict[str, Any]:
    result = await _open(hass, entry)
    assert (result["type"], result["step_id"]) == (FlowResultType.FORM, "reconfigure")
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {"device_name": name, "mqtt_topic": topic}
    )
    await hass.async_block_till_done()
    return result


def _suggested(result: dict[str, Any]) -> dict[str, str]:
    return {
        str(key): key.description["suggested_value"]
        for key in result["data_schema"].schema
        if key.description
    }


def _devices(hass: HomeAssistant, entry) -> dict[str, dr.DeviceEntry]:
    """The devices of an entry, by identifier."""
    devices = {}
    for device in dr.async_entries_for_config_entry(dr.async_get(hass), entry.entry_id):
        [(_, identifier)] = device.identifiers
        devices[identifier] = device
    return devices


def _device_names(hass: HomeAssistant, entry) -> dict[str, str | None]:
    return {identifier: device.name for identifier, device in _devices(hass, entry).items()}


def _entity_ids(hass: HomeAssistant, entry) -> dict[str, str]:
    registry = er.async_get(hass)
    return {
        entity.unique_id: entity.entity_id
        for entity in er.async_entries_for_config_entry(registry, entry.entry_id)
    }


def _named_ports() -> dict[str, Any]:
    """CAN 1 is still called what setup suggested; CAN 2 has a name of its own."""
    data = entry_data()
    data[CONF_PORT_CONFIGS]["can1"]["name"] = f"{NAME} CAN 1"
    data[CONF_PORT_CONFIGS]["can2"]["name"] = "Main engine"
    return data


async def test_home_assistant_offers_reconfigure_and_fills_the_form_in(hass: HomeAssistant, mqtt) -> None:
    entry = add_entry(hass)
    await set_up(hass, entry)
    assert entry.supports_reconfigure is True

    result = await _open(hass, entry)

    assert (result["type"], result["step_id"]) == (FlowResultType.FORM, "reconfigure")
    assert _suggested(result) == {"device_name": NAME, "mqtt_topic": TOPIC}
    assert result["description_placeholders"] == {"device_id": DEVICE}
    assert not result["errors"]


async def test_another_topic_moves_the_subscription(hass: HomeAssistant, mqtt, caplog) -> None:
    entry = add_entry(hass)
    await set_up(hass, entry)
    mqtt.publish(TOPIC, ENGINE_ON)
    await hass.async_block_till_done()
    assert state_of(hass, ENGINE_SPEED).state == "1845.0"
    before = _entity_ids(hass, entry)
    data_before = dict(entry.data)

    result = await _reconfigure(hass, entry, NAME, f" {NEW_TOPIC} ")

    assert (result["type"], result["reason"]) == (FlowResultType.ABORT, "reconfigure_successful")
    # The frontend reads the text of this from Home Assistant's own translations
    assert result["translation_domain"] == "homeassistant"
    assert entry.data == {**data_before, CONF_MQTT_TOPIC: NEW_TOPIC}
    assert entry.title == NAME and entry.unique_id == DEVICE
    assert entry.state is ConfigEntryState.LOADED
    assert (mqtt.subscribed(TOPIC), mqtt.subscribed(NEW_TOPIC)) == (0, 1)
    # What is published on the old topic is no longer heard
    mqtt.publish(TOPIC, ENGINE_AT_1500)
    await hass.async_block_till_done()
    assert state_of(hass, ENGINE_SPEED).state != "1500.0"
    mqtt.publish(NEW_TOPIC, ENGINE_AT_1500)
    await hass.async_block_till_done()
    assert state_of(hass, ENGINE_SPEED).state == "1500.0"
    assert _entity_ids(hass, entry) == before
    assert errors(caplog) == []


async def test_another_name_renames_the_devices_and_keeps_the_entity_ids(
    hass: HomeAssistant, mqtt, caplog
) -> None:
    entry = add_entry(hass, _named_ports())
    await set_up(hass, entry)
    mqtt.publish(TOPIC, ENGINE_ON)
    await hass.async_block_till_done()
    assert _device_names(hass, entry) == {
        DEVICE: NAME,
        f"{DEVICE}_can1": f"{NAME} CAN 1",
        f"{DEVICE}_can2": "Main engine",
    }
    before = _entity_ids(hass, entry)
    assert before

    result = await _reconfigure(hass, entry, "  Engine   room ", TOPIC)

    assert (result["type"], result["reason"]) == (FlowResultType.ABORT, "reconfigure_successful")
    assert entry.data[CONF_DEVICE_NAME] == "Engine room"
    assert entry.title == "Engine room"
    assert entry.data[CONF_DEVICE_ID] == DEVICE and entry.data[CONF_MQTT_TOPIC] == TOPIC
    assert entry.state is ConfigEntryState.LOADED
    # The Senquip, and the port that was called after it; not the port with a name of its own
    assert _device_names(hass, entry) == {
        DEVICE: "Engine room",
        f"{DEVICE}_can1": "Engine room CAN 1",
        f"{DEVICE}_can2": "Main engine",
    }
    assert _entity_ids(hass, entry) == before
    mqtt.publish(TOPIC, ENGINE_AT_1500)
    await hass.async_block_till_done()
    assert state_of(hass, "internal.main.vin").name == "Engine room Input Voltage"
    assert state_of(hass, "can.can1.j1939.spn190").name == "Engine room CAN 1 Engine Speed"
    assert state_of(hass, ENGINE_SPEED).name == "Main engine Engine Speed"
    assert mqtt.subscribed(TOPIC) == 1
    assert errors(caplog) == []


async def test_a_device_and_an_entry_that_the_user_renamed_keep_those_names(hass: HomeAssistant, mqtt) -> None:
    entry = add_entry(hass)
    await set_up(hass, entry)
    dr.async_get(hass).async_update_device(_devices(hass, entry)[DEVICE].id, name_by_user="Bridge")
    hass.config_entries.async_update_entry(entry, title="My boat")

    await _reconfigure(hass, entry, "Engine room", TOPIC)

    senquip = _devices(hass, entry)[DEVICE]
    assert (senquip.name, senquip.name_by_user) == ("Engine room", "Bridge")
    assert entry.title == "My boat"
    assert entry.data[CONF_DEVICE_NAME] == "Engine room"


async def test_a_topic_home_assistant_cannot_subscribe_to_is_refused(hass: HomeAssistant, mqtt) -> None:
    entry = add_entry(hass)
    await set_up(hass, entry)
    data_before = dict(entry.data)
    coordinator = entry.runtime_data

    result = await _reconfigure(hass, entry, "Engine room", "senquip/a+/json")

    assert (result["type"], result["step_id"]) == (FlowResultType.FORM, "reconfigure")
    assert result["errors"] == {"mqtt_topic": "invalid_topic"}
    # Shown again with what was typed
    assert _suggested(result) == {"device_name": "Engine room", "mqtt_topic": "senquip/a+/json"}
    assert entry.data == data_before and entry.title == NAME
    assert entry.runtime_data is coordinator
    assert mqtt.subscribed(TOPIC) == 1

    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {"device_name": "  ", "mqtt_topic": ""}
    )
    assert result["errors"] == {"device_name": "name_required", "mqtt_topic": "invalid_topic"}

    # A topic with a wildcard for one whole level is one Home Assistant takes
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {"device_name": NAME, "mqtt_topic": "senquip/+/stbd/json"}
    )
    await hass.async_block_till_done()
    assert (result["type"], result["reason"]) == (FlowResultType.ABORT, "reconfigure_successful")
    assert entry.data[CONF_MQTT_TOPIC] == "senquip/+/stbd/json"
    assert mqtt.subscribed("senquip/+/stbd/json") == 1


async def test_saving_the_form_as_it_opens_does_not_reload(hass: HomeAssistant, mqtt) -> None:
    entry = add_entry(hass, _named_ports())
    await set_up(hass, entry)
    data_before = dict(entry.data)
    coordinator = entry.runtime_data

    result = await _reconfigure(hass, entry, NAME, TOPIC)

    assert (result["type"], result["reason"]) == (FlowResultType.ABORT, "reconfigure_successful")
    assert entry.data == data_before
    # The same coordinator: the entry was not unloaded and set up again
    assert entry.runtime_data is coordinator
    assert entry.state is ConfigEntryState.LOADED
    assert mqtt.subscribed(TOPIC) == 1


async def test_an_entry_that_is_not_loaded_is_changed_and_set_up(hass: HomeAssistant, mqtt, caplog) -> None:
    entry = add_entry(hass)
    assert entry.state is ConfigEntryState.NOT_LOADED

    result = await _reconfigure(hass, entry, "Engine room", NEW_TOPIC)

    assert (result["type"], result["reason"]) == (FlowResultType.ABORT, "reconfigure_successful")
    assert (entry.data[CONF_DEVICE_NAME], entry.data[CONF_MQTT_TOPIC]) == ("Engine room", NEW_TOPIC)
    # Home Assistant reloads the entry it changed, which sets this one up
    assert entry.state is ConfigEntryState.LOADED
    assert (mqtt.subscribed(TOPIC), mqtt.subscribed(NEW_TOPIC)) == (0, 1)
    assert errors(caplog) == []


async def test_setup_refuses_a_topic_home_assistant_cannot_subscribe_to(hass: HomeAssistant, mqtt) -> None:
    flow = hass.config_entries.flow
    result = await flow.async_init(DOMAIN, context={"source": SOURCE_USER})

    result = await flow.async_configure(
        result["flow_id"], {"device_name": NAME, "mqtt_topic": "senquip/#/json"}
    )

    assert (result["type"], result["step_id"]) == (FlowResultType.FORM, "user")
    assert result["errors"] == {"mqtt_topic": "invalid_topic"}
    assert _suggested(result) == {"device_name": NAME, "mqtt_topic": "senquip/#/json"}
    assert mqtt.client_checks == 0

    result = await flow.async_configure(result["flow_id"], {"device_name": " ", "mqtt_topic": TOPIC})
    assert result["errors"] == {"device_name": "name_required"}

    # Corrected, the flow goes on to listen
    result = await flow.async_configure(result["flow_id"], {"device_name": NAME, "mqtt_topic": f"{TOPIC} "})
    assert result["type"] is FlowResultType.SHOW_PROGRESS
    await asyncio.sleep(0)
    assert mqtt.subscribed(TOPIC) == 1
    mqtt.publish(TOPIC, ENGINE_ON)
    await hass.async_block_till_done()
    result = await _follow(flow, result)
    assert (result["type"], result["step_id"]) == (FlowResultType.FORM, "configure_ports")


async def test_the_step_and_its_errors_have_texts(hass: HomeAssistant, mqtt) -> None:
    entry = add_entry(hass)
    result = await _open(hass, entry)
    texts = await async_get_translations(hass, "en", "config", [DOMAIN, "homeassistant"])
    step = f"component.{DOMAIN}.config.step.reconfigure"

    assert texts[f"{step}.title"]
    for field in ("device_name", "mqtt_topic"):
        assert texts[f"{step}.data.{field}"]
        assert texts[f"{step}.data_description.{field}"]
    used = set(re.findall(r"\{(\w+)\}", texts[f"{step}.description"]))
    assert used == set(result["description_placeholders"]) == {"device_id"}
    for error in ("invalid_topic", "name_required"):
        assert texts[f"component.{DOMAIN}.config.error.{error}"]
    # What the flow ends with is Home Assistant's own text
    assert texts["component.homeassistant.config.abort.reconfigure_successful"]


@pytest.mark.parametrize(
    ("topic", "taken"),
    [
        ("senquip/quad/stbd/json", True),
        ("senquip/+/json", True),
        ("senquip/#", True),
        ("#", True),
        ("a b/c", True),
        ("", False),
        ("senquip/a+/json", False),
        ("senquip/+a/json", False),
        ("senquip/#/json", False),
        ("senquip#", False),
        ("senquip/\x00/json", False),
        ("senquip/\x07", False),
        ("s" * 65536, False),
        ("senquip/\ufdd0/json", False),
        ("senquip/\uffff", False),
        ("senquip/\ud800", False),
    ],
)
async def test_home_assistant_judges_a_topic_as_the_unit_tests_assume(hass: HomeAssistant, topic, taken) -> None:
    """The unit tests check topics with a copy of Home Assistant's rules."""
    assert _name_and_topic_errors(NAME, topic) == ({} if taken else {"mqtt_topic": "invalid_topic"})


async def test_the_device_of_a_port_that_is_switched_off_follows_the_new_name(hass: HomeAssistant, mqtt) -> None:
    entry = add_entry(hass)
    await set_up(hass, entry)
    assert _device_names(hass, entry)[f"{DEVICE}_can1"] == NAME
    # CAN 1 is switched off: its device stays, with no entity to give it a name
    ports = {key: dict(value) for key, value in entry.data[CONF_PORT_CONFIGS].items()}
    ports["can1"]["active"] = False
    selected = [key for key in entry.data[CONF_SELECTED_SIGNALS] if not key.startswith("can.can1.")]
    hass.config_entries.async_update_entry(
        entry, data={**entry.data, CONF_PORT_CONFIGS: ports, CONF_SELECTED_SIGNALS: selected}
    )
    await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    assert _device_names(hass, entry)[f"{DEVICE}_can1"] == NAME

    await _reconfigure(hass, entry, "Engine room", TOPIC)

    assert _device_names(hass, entry) == {
        DEVICE: "Engine room",
        f"{DEVICE}_can1": "Engine room",
        f"{DEVICE}_can2": "Engine room",
    }


async def test_a_configure_form_that_was_open_does_not_undo_the_new_names(hass: HomeAssistant, mqtt) -> None:
    entry = add_entry(hass, _named_ports())
    await set_up(hass, entry)
    options = hass.config_entries.options
    result = await _configure(hass, mqtt, entry, ENGINE_ON)
    result = await _follow(options, result, result["data_schema"]({}))
    assert (result["type"], result["step_id"]) == (FlowResultType.FORM, "select_signals")

    # Meanwhile the Senquip is renamed, and the port called after it follows
    await _reconfigure(hass, entry, "Engine room", TOPIC)
    assert entry.data[CONF_PORT_CONFIGS]["can1"]["name"] == "Engine room CAN 1"
    saved = dict(entry.data)

    result = await _follow(options, result, signal_input(result, ticked(result)))
    await hass.async_block_till_done()

    assert (result["type"], result["reason"]) == (FlowResultType.ABORT, "entry_changed")
    assert entry.data == saved
    texts = await async_get_translations(hass, "en", "options", [DOMAIN])
    assert texts[f"component.{DOMAIN}.options.abort.entry_changed"]
