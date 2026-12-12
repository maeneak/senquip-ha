"""Adding a Senquip and changing its signals, through Home Assistant's flow managers."""

from __future__ import annotations

import asyncio
from typing import Any

from homeassistant.config_entries import SOURCE_USER, ConfigEntryState
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.helpers import entity_registry as er

from custom_components.senquip import config_flow
from custom_components.senquip.const import (
    CONF_DEVICE_ID,
    CONF_MQTT_TOPIC,
    CONF_SELECTED_SIGNALS,
    DOMAIN,
)
from support import DEVICE, ENGINE_OFF, ENGINE_ON, NAME, TOPIC, add_entry, errors, set_up, state_of

USER_INPUT = {"device_name": NAME, "mqtt_topic": TOPIC}


async def _follow(manager, result: dict[str, Any], user_input: dict[str, Any] | None = None):
    """Send input to a flow and go on while it only reports progress."""
    result = await manager.async_configure(result["flow_id"], user_input)
    for _ in range(10):
        if result["type"] not in (FlowResultType.SHOW_PROGRESS, FlowResultType.SHOW_PROGRESS_DONE):
            return result
        await asyncio.sleep(0)
        result = await manager.async_configure(result["flow_id"])
    raise AssertionError("the flow never left its progress step")


async def _start_discovery(hass: HomeAssistant, mqtt, payload) -> dict[str, Any]:
    """Open the form, submit it and publish a payload while the flow listens."""
    flow = hass.config_entries.flow
    result = await flow.async_init(DOMAIN, context={"source": SOURCE_USER})
    assert (result["type"], result["step_id"]) == (FlowResultType.FORM, "user")
    result = await flow.async_configure(result["flow_id"], USER_INPUT)
    if result["type"] is FlowResultType.SHOW_PROGRESS:
        await asyncio.sleep(0)
        if payload is not None:
            mqtt.publish(TOPIC, payload)
        await hass.async_block_till_done()
        result = await _follow(flow, result)
    return result


async def test_adding_a_senquip(hass: HomeAssistant, mqtt, caplog) -> None:
    result = await _start_discovery(hass, mqtt, ENGINE_ON)
    assert (result["type"], result["step_id"]) == (FlowResultType.FORM, "configure_ports")

    # Both CAN ports are offered as J1939; take what the form suggests
    ports = result["data_schema"]({})
    assert (ports["protocol_can1"], ports["protocol_can2"]) == ("j1939", "j1939")
    result = await _follow(hass.config_entries.flow, result, ports)
    assert (result["type"], result["step_id"]) == (FlowResultType.FORM, "select_signals")

    chosen = ["internal.main.vin", "can.can2.j1939.spn190"]
    result = await _follow(hass.config_entries.flow, result, {"selected_signals": chosen})
    await hass.async_block_till_done()

    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["title"] == NAME
    [entry] = hass.config_entries.async_entries(DOMAIN)
    assert entry.unique_id == DEVICE
    assert entry.data[CONF_DEVICE_ID] == DEVICE
    assert entry.data[CONF_MQTT_TOPIC] == TOPIC
    assert entry.data[CONF_SELECTED_SIGNALS] == chosen
    # Home Assistant sets the new entry up at once
    assert entry.state is ConfigEntryState.LOADED
    mqtt.publish(TOPIC, ENGINE_ON)
    await hass.async_block_till_done()
    assert state_of(hass, "can.can2.j1939.spn190").state == "1845.0"
    assert errors(caplog) == []


async def test_a_senquip_that_is_already_set_up_is_not_added_again(hass: HomeAssistant, mqtt) -> None:
    await set_up(hass, add_entry(hass))

    result = await _start_discovery(hass, mqtt, ENGINE_ON)

    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "already_configured"
    assert len(hass.config_entries.async_entries(DOMAIN)) == 1


async def test_without_mqtt_the_flow_says_so_and_can_be_tried_again(hass: HomeAssistant, mqtt) -> None:
    """This froze Home Assistant before 0.12.0: the flow retried without end.

    It never gave the event loop a turn, so no timeout in the test could end
    it. ``FakeMqtt`` does: it raises once it is asked for the client too often.
    """
    mqtt.available = False

    result = await _start_discovery(hass, mqtt, None)

    assert (result["type"], result["step_id"]) == (FlowResultType.FORM, "discovery_failed")
    assert result["errors"] == {"base": "mqtt_unavailable"}
    assert mqtt.client_checks == 1

    # The MQTT integration is set up, and the user presses Submit again
    mqtt.available = True
    flow = hass.config_entries.flow
    result = await flow.async_configure(result["flow_id"], {})
    assert result["type"] is FlowResultType.SHOW_PROGRESS
    await asyncio.sleep(0)
    mqtt.publish(TOPIC, ENGINE_ON)
    await hass.async_block_till_done()
    result = await _follow(flow, result)
    assert (result["type"], result["step_id"]) == (FlowResultType.FORM, "configure_ports")


async def test_a_topic_with_no_message_times_out(hass: HomeAssistant, mqtt, monkeypatch) -> None:
    monkeypatch.setattr(config_flow, "DISCOVERY_TIMEOUT", 0.05)

    result = await _start_discovery(hass, mqtt, None)
    for _ in range(20):
        if result["type"] is FlowResultType.FORM:
            break
        await asyncio.sleep(0.05)
        result = await _follow(hass.config_entries.flow, result)

    assert (result["type"], result["step_id"]) == (FlowResultType.FORM, "discovery_failed")
    assert result["errors"] == {"base": "no_data"}
    assert mqtt.subscribed(TOPIC) == 0


async def test_a_message_without_a_device_id_is_refused(hass: HomeAssistant, mqtt) -> None:
    result = await _start_discovery(hass, mqtt, {"vin": 28.1})

    assert (result["type"], result["step_id"]) == (FlowResultType.FORM, "discovery_failed")
    assert result["errors"] == {"base": "no_device_id"}


async def _configure(hass: HomeAssistant, mqtt, entry, payload) -> dict[str, Any]:
    """Open Configure on an entry and publish a payload while it listens."""
    options = hass.config_entries.options
    result = await options.async_init(entry.entry_id)
    assert result["type"] is FlowResultType.SHOW_PROGRESS
    await asyncio.sleep(0)
    mqtt.publish(TOPIC, payload)
    await hass.async_block_till_done()
    return await _follow(options, result)


async def test_configure_changes_the_signals_and_reloads(hass: HomeAssistant, mqtt, caplog) -> None:
    entry = add_entry(hass)
    await set_up(hass, entry)
    mqtt.publish(TOPIC, ENGINE_ON)
    await hass.async_block_till_done()
    registry = er.async_get(hass)
    before = {e.unique_id for e in er.async_entries_for_config_entry(registry, entry.entry_id)}

    # The engine now also sends its coolant temperature (ET1, SPN 110)
    coolant = {"id": 0x18FEEE00, "data": "7DFFFFFFFFFFFFFF"}
    result = await _configure(hass, mqtt, entry, {**ENGINE_ON, "can2": [*ENGINE_ON["can2"], coolant]})
    assert (result["type"], result["step_id"]) == (FlowResultType.FORM, "configure_ports")
    options = hass.config_entries.options
    result = await _follow(options, result, result["data_schema"]({}))
    assert (result["type"], result["step_id"]) == (FlowResultType.FORM, "select_signals")
    chosen = ["internal.main.vin", "can.can2.j1939.spn190", "can.can2.j1939.spn110"]
    result = await _follow(options, result, {"selected_signals": chosen})
    await hass.async_block_till_done()

    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert entry.data[CONF_SELECTED_SIGNALS] == chosen
    assert entry.state is ConfigEntryState.LOADED
    after = {e.unique_id for e in er.async_entries_for_config_entry(registry, entry.entry_id)}
    # The new signal has an entity; entities of unticked signals stay in the
    # registry, for the user to delete
    assert after - before == {f"{DEVICE}_can.can2.j1939.spn110"}
    assert before <= after
    assert mqtt.subscribed(TOPIC) == 1
    assert errors(caplog) == []


async def test_configure_with_the_engines_off_offers_signals_from_recorded_frames(
    hass: HomeAssistant, mqtt
) -> None:
    entry = add_entry(hass)
    await set_up(hass, entry)
    mqtt.publish(TOPIC, ENGINE_ON)
    await hass.async_block_till_done()

    result = await _configure(hass, mqtt, entry, ENGINE_OFF)

    assert (result["type"], result["step_id"]) == (FlowResultType.FORM, "configure_ports")
    ports = result["data_schema"]({})
    assert (ports["keep_can1"], ports["keep_can2"]) == (True, True)
    result = await _follow(hass.config_entries.options, result, ports)
    assert (result["type"], result["step_id"]) == (FlowResultType.FORM, "select_signals")
    # Everything selected before is still ticked, though no CAN frame was in the sample
    assert set(result["data_schema"]({})["selected_signals"]) == set(entry.data[CONF_SELECTED_SIGNALS])


async def test_configure_works_on_an_entry_that_is_not_loaded(hass: HomeAssistant, mqtt) -> None:
    entry = add_entry(hass)
    assert entry.state is ConfigEntryState.NOT_LOADED

    result = await _configure(hass, mqtt, entry, ENGINE_ON)
    assert (result["type"], result["step_id"]) == (FlowResultType.FORM, "configure_ports")
    options = hass.config_entries.options
    result = await _follow(options, result, result["data_schema"]({}))
    result = await _follow(options, result, {"selected_signals": ["internal.main.vin"]})
    await hass.async_block_till_done()

    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert entry.data[CONF_SELECTED_SIGNALS] == ["internal.main.vin"]


async def test_configure_hears_only_another_senquip(hass: HomeAssistant, mqtt, monkeypatch) -> None:
    monkeypatch.setattr(config_flow, "DISCOVERY_TIMEOUT", 0.05)
    entry = add_entry(hass)
    await set_up(hass, entry)

    result = await _configure(hass, mqtt, entry, {"deviceid": "DEMOPORT1", "vin": 24.0})
    for _ in range(20):
        if result["type"] is FlowResultType.FORM:
            break
        await asyncio.sleep(0.05)
        result = await _follow(hass.config_entries.options, result)

    assert (result["type"], result["step_id"]) == (FlowResultType.FORM, "discovery_failed")
    assert result["errors"] == {"base": "wrong_device"}
