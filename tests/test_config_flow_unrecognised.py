"""Select Signals groups unrecognised CAN frames and hides empty ones.

HA cannot grey out individual options (its select selector schema only allows
value/label), so frames the decoder does not recognise go in a collapsed
section and all-0xFF frames, which carry no data, are hidden.
"""

import asyncio
from types import SimpleNamespace

from custom_components.senquip.config_flow import (
    RAW_SIGNALS_FIELD,
    UNRECOGNISED_SECTION,
    DiscoveredSignal,
    SenquipConfigFlow,
    SenquipOptionsFlow,
    _classify_payload,
    _selected_from_input,
    _signal_choices,
)
from custom_components.senquip.const import build_default_port_configs, serialize_port_configs
from tests.ha_stubs import start_options_flow

# Verbatim Cummins genset frames from the 30 Nov capture
CAN1 = [
    {"id": 0x0CF00400, "data": "F07D7D702EFFFFFF"},  # EEC1 (decoded)
    {"id": 0x18FEEE00, "data": "7BFFFFFFFFFFFFFF"},  # ET1: coolant only, the rest N/A
    {"id": 0x18F00100, "data": "FFFFFFFFFFFFFFFF"},  # EBC1: unknown here, all N/A
    {"id": 0x18FDC600, "data": "FF04FFFFFFFFFFFF"},  # PGN 64966: unknown, has data
]
PAYLOAD = {"deviceid": "DEMOSTBD1", "vin": 28.2, "can1": CAN1}
RAW_WITH_DATA = "can.can1.j1939.raw.64966"
RAW_EMPTY = "can.can1.j1939.raw.61441"


def _discovered():
    configs = build_default_port_configs({"internal": True, "can1": True})
    return _classify_payload(PAYLOAD, configs, {})[0], configs


def _section(form):
    schema = form["data_schema"]
    for key, value in schema.items():
        if key == UNRECOGNISED_SECTION:
            return value
    return None


def _labels(selector):
    return {opt["value"]: opt["label"] for opt in selector.config.options}


def test_choices_split_unrecognised_and_hide_empty_frames():
    discovered, _ = _discovered()
    choices = _signal_choices(discovered, lambda s: s.default_selected, set())

    main = {opt["value"]: opt["label"] for opt in choices.options}
    raw = {opt["value"] for opt in choices.raw_options}
    assert raw == {RAW_WITH_DATA}
    assert RAW_EMPTY not in main and RAW_EMPTY not in raw
    assert choices.hidden_empty == 1
    assert "can.can1.j1939.spn190" in main
    assert choices.raw_defaults == []
    # A recognised SPN the engine reports as not available says so
    assert main["can.can1.j1939.spn175"].endswith("(not available)")


def test_previously_selected_empty_frame_stays_visible():
    discovered, _ = _discovered()
    choices = _signal_choices(discovered, lambda s: s.key == RAW_EMPTY, {RAW_EMPTY})
    assert choices.hidden_empty == 0
    assert RAW_EMPTY in choices.raw_defaults


def test_config_flow_form_has_collapsed_unrecognised_section():
    discovered, configs = _discovered()
    flow = SenquipConfigFlow()
    flow._device_id = "DEMOSTBD1"
    flow._port_configs = configs
    flow._discovered_signals = discovered
    form = asyncio.run(flow.async_step_select_signals())

    raw_section = _section(form)
    assert raw_section is not None
    assert raw_section.options == {"collapsed": True}
    (field,) = raw_section.schema.keys()
    assert field == RAW_SIGNALS_FIELD
    assert set(_labels(raw_section.schema[field])) == {RAW_WITH_DATA}
    note = form["description_placeholders"]["unrecognised_note"]
    assert "Unrecognised CAN frames" in note
    assert "1 unrecognised frame that only reports" in note


def test_config_flow_saves_signals_from_both_lists():
    discovered, configs = _discovered()
    flow = SenquipConfigFlow()
    flow._device_name = "Starboard"
    flow._device_id = "DEMOSTBD1"
    flow._mqtt_topic = "senquip/quad/stbd/json"
    flow._port_configs = configs
    flow._discovered_signals = discovered
    result = asyncio.run(
        flow.async_step_select_signals(
            {
                "selected_signals": ["can.can1.j1939.spn190"],
                UNRECOGNISED_SECTION: {RAW_SIGNALS_FIELD: [RAW_WITH_DATA]},
            }
        )
    )
    assert result["data"]["selected_signals"] == ["can.can1.j1939.spn190", RAW_WITH_DATA]


def test_selected_from_input_without_section():
    assert _selected_from_input({"selected_signals": ["a"]}) == ["a"]
    assert _selected_from_input({"selected_signals": ["a"], UNRECOGNISED_SECTION: {}}) == ["a"]


def test_no_section_or_note_without_unrecognised_frames():
    configs = build_default_port_configs({"internal": True, "can1": True})
    discovered = _classify_payload(
        {"deviceid": "X", "vin": 28.2, "can1": [CAN1[0]]}, configs, {}
    )[0]
    flow = SenquipConfigFlow()
    flow._device_id = "X"
    flow._port_configs = configs
    flow._discovered_signals = discovered
    form = asyncio.run(flow.async_step_select_signals())
    assert _section(form) is None
    assert form["description_placeholders"]["unrecognised_note"] == ""


def test_raw_protocol_signals_stay_in_main_list():
    discovered = {
        "CAN1": [
            DiscoveredSignal(
                key="can.can1.nmea2000.raw.130306",
                name="Raw PGN 130306",
                sample_value="FFFFFFFFFFFFFFFF",
                unit=None,
                default_selected=False,
            )
        ]
    }
    choices = _signal_choices(discovered, lambda s: False, set())
    assert [opt["value"] for opt in choices.options] == ["can.can1.nmea2000.raw.130306"]
    assert choices.raw_options == [] and choices.hidden_empty == 0


def test_options_flow_keeps_selected_raw_frame_ticked_and_section_open():
    discovered, configs = _discovered()
    entry = SimpleNamespace(
        entry_id="stbd",
        data={
            "mqtt_topic": "senquip/quad/stbd/json",
            "device_id": "DEMOSTBD1",
            "device_name": "Starboard",
            "selected_signals": ["internal.main.vin", "can.can1.j1939.spn190", RAW_EMPTY],
            "port_configs": serialize_port_configs(configs),
        },
    )
    flow = start_options_flow(
        SenquipOptionsFlow, entry, SimpleNamespace(async_add_executor_job=None)
    )
    flow._available_profiles = {"loaded": object()}  # skip profile loading
    flow._discovered_signals = discovered
    form = asyncio.run(flow.async_step_select_signals())

    raw_section = _section(form)
    assert raw_section.options == {"collapsed": False}
    (field,) = raw_section.schema.keys()
    assert field.default == [RAW_EMPTY]
    assert set(_labels(raw_section.schema[field])) == {RAW_WITH_DATA, RAW_EMPTY}
    assert form["description_placeholders"]["retained_note"] == ""
