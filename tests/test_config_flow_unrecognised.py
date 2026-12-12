"""Select Signals lists unrecognised CAN frames apart and hides empty ones.

HA cannot grey out individual options (its select selector schema only allows
value/label), so frames the decoder does not recognise go in a collapsed
section of their port and all-0xFF frames, which carry no data, are hidden.
"""

import asyncio
from types import SimpleNamespace

from custom_components.senquip.config_flow import (
    RAW_SIGNALS_FIELD,
    DiscoveredSignal,
    SenquipConfigFlow,
    SenquipOptionsFlow,
    _classify_payload,
    _selected_from_input,
    _signal_choices,
    _signal_schema,
)
from custom_components.senquip.const import build_default_port_configs, serialize_port_configs
from tests.ha_stubs import start_options_flow
from tests.signal_form import lists, offered, signal_input, ticked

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
RAW_SECTION = "can1_raw"


def _discovered():
    configs = build_default_port_configs({"internal": True, "can1": True})
    return _classify_payload(PAYLOAD, configs, {})[0], configs


def _raw_section(form):
    return {str(key): value for key, value in form["data_schema"].items()}.get(RAW_SECTION)


def test_choices_split_unrecognised_and_hide_empty_frames():
    discovered, _ = _discovered()
    choices = _signal_choices(discovered, lambda s: s.default_selected, set())
    form = _signal_schema(choices)

    main = offered(form, "can1")
    raw = offered(form, RAW_SECTION)
    assert set(raw) == {RAW_WITH_DATA}
    assert RAW_EMPTY not in offered(form)
    assert choices.hidden_empty == 1
    assert "can.can1.j1939.spn190" in main
    assert ticked(form, RAW_SECTION) == []
    # A recognised SPN the engine reports as not available says so
    assert main["can.can1.j1939.spn175"].endswith("(not available)")


def test_previously_selected_empty_frame_stays_visible():
    discovered, _ = _discovered()
    choices = _signal_choices(discovered, lambda s: s.key == RAW_EMPTY, {RAW_EMPTY})
    assert choices.hidden_empty == 0
    assert RAW_EMPTY in ticked(_signal_schema(choices), RAW_SECTION)


def test_config_flow_form_has_collapsed_unrecognised_section():
    discovered, configs = _discovered()
    flow = SenquipConfigFlow()
    flow._device_id = "DEMOSTBD1"
    flow._port_configs = configs
    flow._discovered_signals = discovered
    form = asyncio.run(flow.async_step_select_signals())

    raw_section = _raw_section(form)
    assert raw_section is not None
    assert raw_section.options == {"collapsed": True}
    (field,) = raw_section.schema.keys()
    assert field == RAW_SIGNALS_FIELD
    assert set(offered(form, RAW_SECTION)) == {RAW_WITH_DATA}
    note = form["description_placeholders"]["unrecognised_note"]
    assert "*unrecognised frames* section of their port" in note
    assert "1 unrecognised frame that only reports" in note
    # The other sections are open
    for key, part in form["data_schema"].items():
        if key != RAW_SECTION:
            assert part.options == {"collapsed": False}, key


def test_config_flow_saves_signals_from_every_list():
    discovered, configs = _discovered()
    flow = SenquipConfigFlow()
    flow._device_name = "Starboard"
    flow._device_id = "DEMOSTBD1"
    flow._mqtt_topic = "senquip/quad/stbd/json"
    flow._port_configs = configs
    flow._discovered_signals = discovered
    form = asyncio.run(flow.async_step_select_signals())
    chosen = ["internal.main.vin", "can.can1.j1939.spn190", "can.can1.j1939.dm1.mil", RAW_WITH_DATA]
    sent = signal_input(form, chosen)
    assert sent["can1_raw"] == {RAW_SIGNALS_FIELD: [RAW_WITH_DATA]}
    assert sent["senquip"] == {"values": ["internal.main.vin"]}

    result = asyncio.run(flow.async_step_select_signals(sent))

    assert result["data"]["selected_signals"] == chosen


def test_selected_from_input_takes_every_list_once():
    assert _selected_from_input({}) == []
    assert _selected_from_input({"senquip": {"values": ["a"]}}) == ["a"]
    assert _selected_from_input({"senquip": {"values": ["a"]}, "can1_raw": {}}) == ["a"]
    assert _selected_from_input(
        {"can1": {"measurements": ["b", "a"], "states": ["c"]}, "can1_raw": {"raw_signals": ["a", "d"]}}
    ) == ["b", "a", "c", "d"]
    # What is not a section, or not a list, is passed over
    assert _selected_from_input({"forget": True, "can1": {"measurements": None, "states": ["c"]}}) == ["c"]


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
    assert _raw_section(form) is None
    assert form["description_placeholders"]["unrecognised_note"] == ""


def test_raw_protocol_signals_are_the_frames_of_their_port():
    """For a protocol that decodes nothing, a raw frame is its normal output."""
    configs = build_default_port_configs({"can1": True})
    configs["can1"] = type(configs["can1"])(family="can", active=True, protocol="nmea2000")
    discovered = _classify_payload(
        {"deviceid": "X", "can1": [{"id": 0x09FD0200, "data": "FFFFFFFFFFFFFFFF"}]}, configs, {}
    )[0]

    choices = _signal_choices(discovered, lambda s: False, set())

    assert list(lists(_signal_schema(choices))) == [("can1", "frames")]
    assert list(offered(_signal_schema(choices))) == ["can.can1.nmea2000.raw.130306"]
    assert choices.hidden_empty == 0 and not choices.has_unrecognised


def test_a_signal_without_a_kind_is_listed_with_the_measurements():
    discovered = {
        "CAN1": [
            DiscoveredSignal(
                key="can.can1.other.value",
                name="Value",
                sample_value=1,
                unit=None,
                default_selected=False,
            )
        ]
    }
    choices = _signal_choices(discovered, lambda s: False, set())
    assert list(lists(_signal_schema(choices))) == [("can1", "measurements")]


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

    raw_section = _raw_section(form)
    assert raw_section.options == {"collapsed": False}
    (field,) = raw_section.schema.keys()
    assert field.default == [RAW_EMPTY]
    assert set(offered(form, RAW_SECTION)) == {RAW_WITH_DATA, RAW_EMPTY}
    assert form["description_placeholders"]["retained_note"] == ""
