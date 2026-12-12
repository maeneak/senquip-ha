"""The Select Signals form as Home Assistant serves it and takes it back.

It is made of sections, one for the Senquip and one for each CAN port, each
with lists of signals. Home Assistant has to turn that into what its frontend
draws, take back what the frontend sends, and find a text for every section
and list.
"""

from __future__ import annotations

import asyncio
import re
from typing import Any

import pytest
from homeassistant.config_entries import SOURCE_USER
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType, InvalidData
from homeassistant.helpers.data_entry_flow import _BaseFlowManagerView
from homeassistant.helpers.translation import async_get_translations

from custom_components.senquip.const import CONF_PORT_CONFIGS, CONF_SELECTED_SIGNALS, DOMAIN
from support import (
    DEVICE,
    ENGINE_ON,
    NAME,
    TOPIC,
    add_entry,
    entry_data,
    errors,
    form_lists,
    offered,
    signal_input,
    ticked,
)

CLOCK = {"id": 0x18FEE600, "data": "781E0A0C3429FFFF"}  # 10:30:30 on 13 December 2026
COOLANT = {"id": 0x18FEEE00, "data": "7BFFFFFFFFFFFFFF"}  # ET1: coolant only, the rest N/A
UNKNOWN = {"id": 0x18FDC600, "data": "FF04FFFFFFFFFFFF"}  # PGN 64966
# CAN 1 is a generator that also sends its clock and a frame nobody knows
PAYLOAD = {
    **ENGINE_ON,
    "vsys": 4.05,
    "ambient": 33.9,
    "can1": [*ENGINE_ON["can1"], COOLANT, CLOCK, UNKNOWN],
}


async def _follow(manager, result: dict[str, Any], user_input: dict[str, Any] | None = None):
    result = await manager.async_configure(result["flow_id"], user_input)
    for _ in range(10):
        if result["type"] not in (FlowResultType.SHOW_PROGRESS, FlowResultType.SHOW_PROGRESS_DONE):
            return result
        await asyncio.sleep(0)
        result = await manager.async_configure(result["flow_id"])
    raise AssertionError("the flow never left its progress step")


async def _listen(hass: HomeAssistant, mqtt, manager, result: dict[str, Any], payload) -> dict[str, Any]:
    assert result["type"] is FlowResultType.SHOW_PROGRESS
    await asyncio.sleep(0)
    mqtt.publish(TOPIC, payload)
    await hass.async_block_till_done()
    return await _follow(manager, result)


async def _setup_form(hass: HomeAssistant, mqtt, ports: dict[str, Any] | None = None) -> dict[str, Any]:
    """Add a Senquip as far as Select Signals."""
    flow = hass.config_entries.flow
    result = await flow.async_init(DOMAIN, context={"source": SOURCE_USER})
    result = await flow.async_configure(result["flow_id"], {"device_name": NAME, "mqtt_topic": TOPIC})
    result = await _listen(hass, mqtt, flow, result, PAYLOAD)
    assert result["step_id"] == "configure_ports"
    result = await _follow(flow, result, {**result["data_schema"]({}), **(ports or {})})
    assert (result["type"], result["step_id"]) == (FlowResultType.FORM, "select_signals")
    return result


async def _configure_form(hass: HomeAssistant, mqtt, entry, ports: dict[str, Any] | None = None) -> dict[str, Any]:
    """Open Configure on an entry as far as Select Signals."""
    options = hass.config_entries.options
    result = await options.async_init(entry.entry_id)
    result = await _listen(hass, mqtt, options, result, PAYLOAD)
    assert result["step_id"] == "configure_ports"
    result = await _follow(options, result, {**result["data_schema"]({}), **(ports or {})})
    assert (result["type"], result["step_id"]) == (FlowResultType.FORM, "select_signals")
    return result


def _served(result: dict[str, Any]) -> list[dict[str, Any]]:
    """The form as Home Assistant sends it to the frontend.

    Made by the view that answers the frontend, so by whatever that version
    of Home Assistant turns a form into fields with.
    """
    return _BaseFlowManagerView(None)._prepare_result_json(result)["data_schema"]


def _untouched(served: list[dict[str, Any]]) -> dict[str, Any]:
    """What the frontend sends for a form the user changed nothing in.

    It fills a section with the default of each of its fields, and sends a
    section that is required even when it has none.
    """
    data: dict[str, Any] = {}
    for part in served:
        assert part["type"] == "expandable"
        inside = {field["name"]: field["default"] for field in part["schema"] if "default" in field}
        if part.get("required") or inside:
            data[part["name"]] = inside
    return data


async def test_the_form_is_served_as_sections_of_lists(hass: HomeAssistant, mqtt) -> None:
    result = await _setup_form(hass, mqtt, {"name_can1": "Generator"})

    served = _served(result)

    assert [(part["name"], part["type"], part["expanded"]) for part in served] == [
        ("senquip", "expandable", True),
        ("can1", "expandable", True),
        ("can1_raw", "expandable", False),
        ("can2", "expandable", True),
    ]
    # The frontend sends every section; a list in it may be left empty
    assert all(part["required"] is True for part in served)
    assert not [field for part in served for field in part["schema"] if field.get("required")]
    by_section = {part["name"]: {field["name"]: field for field in part["schema"]} for part in served}
    assert {name: list(fields) for name, fields in by_section.items()} == {
        "senquip": ["values"],
        "can1": ["measurements", "states", "faults"],
        "can1_raw": ["raw_signals"],
        "can2": ["measurements", "states", "faults"],
    }
    for fields in by_section.values():
        for field in fields.values():
            select = field["selector"]["select"]
            assert (select["multiple"], select["mode"]) == (True, "list")
            assert set(field["default"]) <= {option["value"] for option in select["options"]}
    speed = [option for option in by_section["can1"]["measurements"]["selector"]["select"]["options"]
             if option["value"] == "can.can1.j1939.spn190"]
    assert speed == [{"value": "can.can1.j1939.spn190", "label": "Engine Speed (1499.5 rpm)"}]
    # The headings of the ports are filled in from what the flow gives
    assert result["description_placeholders"]["can1_name"] == "Generator (CAN 1)"
    assert result["description_placeholders"]["can2_name"] == "CAN 2"


async def test_an_untouched_form_saves_the_recommended_signals(hass: HomeAssistant, mqtt, caplog) -> None:
    result = await _setup_form(hass, mqtt)
    recommended = ticked(result)
    sent = _untouched(_served(result))
    assert set(sent) == {"senquip", "can1", "can1_raw", "can2"}
    assert sent["can1_raw"] == {"raw_signals": []}

    result = await _follow(hass.config_entries.flow, result, sent)
    await hass.async_block_till_done()

    assert result["type"] is FlowResultType.CREATE_ENTRY
    [entry] = hass.config_entries.async_entries(DOMAIN)
    selected = entry.data[CONF_SELECTED_SIGNALS]
    assert selected == recommended
    assert {"internal.main.vin", "internal.main.ambient", "can.can1.j1939.spn190",
            "can.can1.j1939.spn110", "can.can2.j1939.spn190",
            "can.can2.j1939.dm1.active_fault"} <= set(selected)
    # Offered, with a value, and not recommended: the supply of the Senquip's
    # own electronics, the clock, the frame nobody knows
    for key in ("internal.main.vsys", "can.can1.j1939.spn960", "can.can1.j1939.raw.64966"):
        assert key not in selected
    assert errors(caplog) == []


async def test_a_form_with_a_list_left_out_is_taken(hass: HomeAssistant, mqtt) -> None:
    """A list the user leaves empty may come back as no list at all."""
    result = await _setup_form(hass, mqtt)
    sent = {
        "senquip": {"values": ["internal.main.vin"]},
        "can1": {"measurements": ["can.can1.j1939.spn190"]},
        "can1_raw": {},
        "can2": {},
    }

    result = await _follow(hass.config_entries.flow, result, sent)
    await hass.async_block_till_done()

    assert result["type"] is FlowResultType.CREATE_ENTRY
    [entry] = hass.config_entries.async_entries(DOMAIN)
    # A list that is not sent has its default: what was ticked when the form opened
    assert entry.data[CONF_SELECTED_SIGNALS][:2] == ["internal.main.vin", "can.can1.j1939.spn190"]


async def test_a_signal_the_form_does_not_offer_is_refused(hass: HomeAssistant, mqtt) -> None:
    result = await _setup_form(hass, mqtt)
    sent = signal_input(result, ["internal.main.vin"])
    sent["can1"]["measurements"] = ["can.can1.j1939.spn190", "can.can9.j1939.spn190"]

    with pytest.raises(InvalidData, match="can1.measurements"):
        await hass.config_entries.flow.async_configure(result["flow_id"], sent)


@pytest.mark.parametrize("flow", ["config", "options"])
async def test_every_section_and_list_of_the_form_has_a_text(hass: HomeAssistant, mqtt, flow) -> None:
    if flow == "config":
        result = await _setup_form(hass, mqtt, {"name_can1": "Generator"})
    else:
        result = await _configure_form(hass, mqtt, add_entry(hass))
    texts = await async_get_translations(hass, "en", flow, [DOMAIN])
    step = f"component.{DOMAIN}.{flow}.step.select_signals"

    assert texts[f"{step}.title"]
    used: set[str] = set(re.findall(r"\{(\w+)\}", texts[f"{step}.description"]))
    for section, field in form_lists(result):
        name = texts[f"{step}.sections.{section}.name"]
        assert name, section
        assert texts[f"{step}.sections.{section}.data.{field}"], (section, field)
        used.update(re.findall(r"\{(\w+)\}", name))
        used.update(re.findall(r"\{(\w+)\}", texts.get(f"{step}.sections.{section}.description", "")))
    # The frontend fills these in from what the flow gives with the form; a
    # name it is not given is shown as it is written
    assert {"can1_name", "can2_name"} <= used
    assert used <= set(result["description_placeholders"])


async def test_configure_opens_with_the_signals_of_the_entry_ticked(hass: HomeAssistant, mqtt) -> None:
    entry = add_entry(hass)

    result = await _configure_form(hass, mqtt, entry)

    assert set(ticked(result)) == set(entry.data[CONF_SELECTED_SIGNALS])
    # Recommended and sent now, but the port was set up without it
    assert "can.can1.j1939.spn110" in offered(result, "can1")
    served = _served(result)
    assert [part["name"] for part in served] == ["senquip", "can1", "can1_raw", "can2"]


async def test_a_port_switched_on_in_configure_has_its_recommended_signals_ticked(
    hass: HomeAssistant, mqtt, caplog
) -> None:
    selected = ["internal.main.vin", "can.can1.j1939.spn190"]
    data = entry_data(selected, ports=("internal", "can1"))
    assert not data[CONF_PORT_CONFIGS].get("can2", {}).get("active")
    entry = add_entry(hass, data)

    result = await _configure_form(hass, mqtt, entry)

    on = set(ticked(result))
    assert set(selected) <= on
    new = on - set(selected)
    assert {"can.can2.j1939.spn190", "can.can2.j1939.dm1.active_fault"} <= new
    assert all(key.startswith("can.can2.") for key in new)
    # CAN 1 was set up before: its other signals are offered and left alone
    assert "can.can1.j1939.spn110" in offered(result, "can1")

    result = await _follow(hass.config_entries.options, result, _untouched(_served(result)))
    await hass.async_block_till_done()

    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert set(entry.data[CONF_SELECTED_SIGNALS]) == on
    assert entry.data[CONF_PORT_CONFIGS]["can2"]["active"] is True
    assert entry.unique_id == DEVICE
    assert errors(caplog) == []
