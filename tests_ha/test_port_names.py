"""The name of each CAN port, in a real Home Assistant core.

What the device registry and the entity registry make of the names: the
devices are called after their ports, new entity IDs are built from those
names, and a change of name leaves the entity IDs and a name the user gave
a device alone.
"""

from __future__ import annotations

from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er

from custom_components.senquip.const import CONF_PORT_CONFIGS, CONF_SELECTED_SIGNALS, DOMAIN
from support import DEVICE, ENGINE_ON, NAME, SELECTED, TOPIC, add_entry, entry_data, errors, set_up, signal_input, state_of
from test_config_flow import _configure, _follow, _start_discovery

ENGINE_SPEED = "can.can2.j1939.spn190"


def _suggested(result) -> dict[str, str]:
    """What the name fields of a form are filled in with."""
    return {
        str(key): key.description["suggested_value"]
        for key in result["data_schema"].schema
        if str(key).startswith("name_") and key.description
    }


def _as_shown(result) -> dict:
    """The input of a user who changes nothing: the defaults and the suggestions."""
    return {**result["data_schema"]({}), **_suggested(result)}


def _devices(hass: HomeAssistant) -> dict[str, dr.DeviceEntry]:
    """The devices of the integration's one entry, by identifier."""
    [entry] = hass.config_entries.async_entries(DOMAIN)
    devices = {}
    for device in dr.async_entries_for_config_entry(dr.async_get(hass), entry.entry_id):
        [(domain, identifier)] = device.identifiers
        assert domain == DOMAIN
        devices[identifier] = device
    return devices


def _device_names(hass: HomeAssistant) -> dict[str, str | None]:
    """The name the integration gave each device, by its identifier."""
    return {identifier: device.name for identifier, device in _devices(hass).items()}


def _entity_ids(hass: HomeAssistant, entry) -> dict[str, str]:
    registry = er.async_get(hass)
    return {
        entity.unique_id: entity.entity_id
        for entity in er.async_entries_for_config_entry(registry, entry.entry_id)
    }


async def test_adding_a_senquip_names_the_device_of_each_port(hass: HomeAssistant, mqtt, caplog) -> None:
    result = await _start_discovery(hass, mqtt, ENGINE_ON)
    assert (result["type"], result["step_id"]) == (FlowResultType.FORM, "configure_ports")
    # Each port is offered a name of its own, so that no two devices share one
    assert _suggested(result) == {"name_can1": f"{NAME} CAN 1", "name_can2": f"{NAME} CAN 2"}

    flow = hass.config_entries.flow
    result = await _follow(flow, result, {**_as_shown(result), "name_can2": "Main engine"})
    assert (result["type"], result["step_id"]) == (FlowResultType.FORM, "select_signals")
    chosen = ["internal.main.vin", "can.can1.j1939.spn190", ENGINE_SPEED]
    result = await _follow(flow, result, signal_input(result, chosen))
    await hass.async_block_till_done()
    assert result["type"] is FlowResultType.CREATE_ENTRY

    assert _device_names(hass) == {
        DEVICE: NAME,
        f"{DEVICE}_can1": f"{NAME} CAN 1",
        f"{DEVICE}_can2": "Main engine",
    }
    # Entity IDs and names are built from the name of the port
    [entry] = hass.config_entries.async_entries(DOMAIN)
    ids = _entity_ids(hass, entry)
    assert ids[f"{DEVICE}_{ENGINE_SPEED}"].startswith("sensor.main_engine_")
    assert ids[f"{DEVICE}_can.can1.j1939.spn190"].startswith("sensor.starboard_senquip_can_1_")
    assert ids[f"{DEVICE}_can2_connectivity"].startswith("binary_sensor.main_engine_")
    assert ids[f"{DEVICE}_internal.main.vin"].startswith("sensor.starboard_senquip_")
    mqtt.publish(TOPIC, ENGINE_ON)
    await hass.async_block_till_done()
    assert state_of(hass, ENGINE_SPEED).name.startswith("Main engine ")
    assert errors(caplog) == []


async def test_an_entry_without_port_names_keeps_its_device_names(hass: HomeAssistant, mqtt, caplog) -> None:
    """An entry saved before ports had names: nothing is renamed by the update."""
    entry = add_entry(hass)
    await set_up(hass, entry)
    assert _device_names(hass) == {DEVICE: NAME, f"{DEVICE}_can1": NAME, f"{DEVICE}_can2": NAME}
    saved = dict(entry.data[CONF_PORT_CONFIGS])

    # ...nor by saving Configure without typing a name
    result = await _configure(hass, mqtt, entry, ENGINE_ON)
    assert (result["type"], result["step_id"]) == (FlowResultType.FORM, "configure_ports")
    assert _suggested(result) == {}
    options = hass.config_entries.options
    result = await _follow(options, result, _as_shown(result))
    result = await _follow(options, result, signal_input(result, list(SELECTED)))
    await hass.async_block_till_done()

    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert entry.data[CONF_PORT_CONFIGS] == saved
    assert _device_names(hass) == {DEVICE: NAME, f"{DEVICE}_can1": NAME, f"{DEVICE}_can2": NAME}
    assert errors(caplog) == []


async def test_configure_renames_the_device_and_keeps_the_entity_ids(hass: HomeAssistant, mqtt, caplog) -> None:
    entry = add_entry(hass)
    await set_up(hass, entry)
    mqtt.publish(TOPIC, ENGINE_ON)
    await hass.async_block_till_done()
    before = _entity_ids(hass, entry)
    assert state_of(hass, ENGINE_SPEED).name.startswith(f"{NAME} ")

    result = await _configure(hass, mqtt, entry, ENGINE_ON)
    options = hass.config_entries.options
    result = await _follow(options, result, {**_as_shown(result), "name_can2": "  Main engine "})
    result = await _follow(options, result, signal_input(result, list(entry.data[CONF_SELECTED_SIGNALS])))
    await hass.async_block_till_done()
    assert result["type"] is FlowResultType.CREATE_ENTRY

    assert entry.data[CONF_PORT_CONFIGS]["can2"]["name"] == "Main engine"
    assert "name" not in entry.data[CONF_PORT_CONFIGS]["can1"]
    assert _device_names(hass) == {DEVICE: NAME, f"{DEVICE}_can1": NAME, f"{DEVICE}_can2": "Main engine"}
    # History and dashboards hang on the entity IDs: a new name changes none
    assert _entity_ids(hass, entry) == before
    mqtt.publish(TOPIC, ENGINE_ON)
    await hass.async_block_till_done()
    assert state_of(hass, ENGINE_SPEED).name.startswith("Main engine ")
    assert state_of(hass, "can.can1.j1939.spn190").name.startswith(f"{NAME} ")
    # The name is offered again the next time
    result = await _configure(hass, mqtt, entry, ENGINE_ON)
    assert _suggested(result) == {"name_can2": "Main engine"}
    assert errors(caplog) == []


async def test_a_device_renamed_in_home_assistant_keeps_that_name(hass: HomeAssistant, mqtt) -> None:
    data = entry_data()
    data[CONF_PORT_CONFIGS]["can2"]["name"] = "Main engine"
    entry = add_entry(hass, data)
    await set_up(hass, entry)
    registry = dr.async_get(hass)
    port = _devices(hass)[f"{DEVICE}_can2"]
    assert (port.name, port.name_by_user) == ("Main engine", None)
    registry.async_update_device(port.id, name_by_user="Starboard main")

    result = await _configure(hass, mqtt, entry, ENGINE_ON)
    options = hass.config_entries.options
    result = await _follow(options, result, {**_as_shown(result), "name_can2": "Engine"})
    result = await _follow(options, result, signal_input(result, list(SELECTED)))
    await hass.async_block_till_done()
    assert result["type"] is FlowResultType.CREATE_ENTRY

    port = _devices(hass)[f"{DEVICE}_can2"]
    assert (port.name, port.name_by_user) == ("Engine", "Starboard main")
    mqtt.publish(TOPIC, ENGINE_ON)
    await hass.async_block_till_done()
    assert state_of(hass, ENGINE_SPEED).name.startswith("Starboard main ")


async def test_a_port_that_is_switched_off_and_on_again_is_not_renamed(hass: HomeAssistant, mqtt, caplog) -> None:
    """Its device stays in the registry while it is off, called as the Senquip is."""
    entry = add_entry(hass)
    await set_up(hass, entry)
    options = hass.config_entries.options

    # The engine on CAN 2 is off, and the user stops using the port
    can2_off = {key: value for key, value in ENGINE_ON.items() if key != "can2"}
    result = await _configure(hass, mqtt, entry, can2_off)
    assert (result["type"], result["step_id"]) == (FlowResultType.FORM, "configure_ports")
    result = await _follow(options, result, {**_as_shown(result), "keep_can2": False})
    kept = [key for key in SELECTED if ".can2." not in key]
    result = await _follow(options, result, signal_input(result, kept))
    await hass.async_block_till_done()
    assert entry.data[CONF_PORT_CONFIGS]["can2"]["active"] is False
    assert _device_names(hass)[f"{DEVICE}_can2"] == NAME

    # Later the engine runs again, and Configure finds the port
    result = await _configure(hass, mqtt, entry, ENGINE_ON)
    assert _suggested(result) == {}
    result = await _follow(options, result, _as_shown(result))
    result = await _follow(options, result, signal_input(result, list(SELECTED)))
    await hass.async_block_till_done()

    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert entry.data[CONF_PORT_CONFIGS]["can2"]["active"] is True
    assert "name" not in entry.data[CONF_PORT_CONFIGS]["can2"]
    assert _device_names(hass) == {DEVICE: NAME, f"{DEVICE}_can1": NAME, f"{DEVICE}_can2": NAME}
    assert errors(caplog) == []


async def test_one_name_for_two_ports_is_refused_and_the_form_keeps_what_was_typed(
    hass: HomeAssistant, mqtt
) -> None:
    result = await _start_discovery(hass, mqtt, ENGINE_ON)
    flow = hass.config_entries.flow
    typed = {**_as_shown(result), "name_can1": "Main engine", "name_can2": "main engine", "protocol_can2": "nmea2000"}

    result = await _follow(flow, result, typed)

    assert (result["type"], result["step_id"]) == (FlowResultType.FORM, "configure_ports")
    assert result["errors"] == {"name_can2": "duplicate_port_name"}
    assert _suggested(result) == {"name_can1": "Main engine", "name_can2": "main engine"}
    shown = {str(key): (key.description or {}).get("suggested_value") for key in result["data_schema"].schema}
    assert shown["protocol_can2"] == "nmea2000"

    result = await _follow(flow, result, {**typed, "name_can2": "Generator"})
    assert (result["type"], result["step_id"]) == (FlowResultType.FORM, "select_signals")
    result = await _follow(flow, result, signal_input(result, ["internal.main.vin"]))
    await hass.async_block_till_done()
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert _device_names(hass) == {
        DEVICE: NAME,
        f"{DEVICE}_can1": "Main engine",
        f"{DEVICE}_can2": "Generator",
    }
