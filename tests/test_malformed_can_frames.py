"""A CAN port's frame list that holds something other than well-formed frames.

The decoders read ``id`` and ``data`` from every item of the list. An item
that is no frame made them raise, which ended the handling of that payload
after the Senquip had already been marked online.
"""

from __future__ import annotations

import json
from datetime import datetime, timezone

import pytest

from custom_components.senquip import config_flow
from custom_components.senquip.coordinator import SenquipDataCoordinator
from custom_components.senquip.can_protocols.registry import get_can_protocol
from custom_components.senquip.const import (
    CONF_DEVICE_ID,
    CONF_PORT_CONFIGS,
    CONF_SELECTED_SIGNALS,
    build_default_port_configs,
)
from custom_components.senquip.payloads import can_frame, can_frames, has_device_id, newest_payload
from tests.ha_stubs import ConfigEntry, _MQTTModels

EEC1_ID = 0x0CF00400
EEC1_1845_RPM = {"id": EEC1_ID, "data": "5FFFC8A83927F4FF"}
ENGINE_SPEED = "can.can1.j1939.spn190"
VIN = "internal.main.vin"

MALFORMED = [
    None,
    5,
    "AA",
    [],
    {"data": "AA"},
    {"id": 1},
    {"id": None, "data": "AA"},
    {"id": "0CF00400", "data": "AA"},
    {"id": 1.5, "data": "AA"},
    {"id": True, "data": "AA"},
    {"id": -1, "data": "AA"},
    {"id": 1, "data": None},
    {"id": 1, "data": 5},
    {"id": 1, "data": ""},
    {"id": 1, "data": "ZZ"},
    {"id": 1, "data": "ABC"},
    {"id": 1, "data": "AA" * 65},
]


def _coordinator(protocol_id: str, selected: list[str]) -> SenquipDataCoordinator:
    entry = ConfigEntry(
        data={CONF_DEVICE_ID: "DEV1", CONF_SELECTED_SIGNALS: selected, CONF_PORT_CONFIGS: {}}
    )
    coordinator = SenquipDataCoordinator(None, entry, {})
    protocol = get_can_protocol(protocol_id)
    decoder, errors = protocol.build_decoder([])
    assert not errors
    coordinator._can_runtime = {"can1": (protocol, decoder)}
    return coordinator


def _send(coordinator: SenquipDataCoordinator, **payload) -> None:
    coordinator._handle_message(
        _MQTTModels.ReceiveMessage(
            topic="senquip/DEV1/data", payload=json.dumps({"deviceid": "DEV1", **payload})
        )
    )


# ── Which items are frames ───────────────────────────────────────────────


@pytest.mark.parametrize("frame", MALFORMED)
def test_an_item_that_is_no_frame(frame):
    assert can_frame(frame) is None
    assert can_frames([frame, EEC1_1845_RPM, frame]) == [EEC1_1845_RPM]


def test_a_frame():
    assert can_frame(EEC1_1845_RPM) == (EEC1_ID, "5FFFC8A83927F4FF")
    assert can_frame({"id": 0, "data": "AA" * 64}) == (0, "AA" * 64)


@pytest.mark.parametrize("value", [None, 5, "AA", {"id": 1, "data": "AA"}])
def test_a_port_value_that_is_no_list_holds_no_frames(value):
    assert can_frames(value) == []


# ── The coordinator ──────────────────────────────────────────────────────


@pytest.mark.parametrize("frame", MALFORMED)
def test_the_rest_of_the_payload_is_used(frame):
    coordinator = _coordinator("j1939", [ENGINE_SPEED, VIN])
    _send(coordinator, vin=24.0, can1=[frame, EEC1_1845_RPM, frame])
    assert coordinator.data == {ENGINE_SPEED: 1845.0, VIN: 24.0}
    assert coordinator.is_can_port_available("can1") is True
    assert coordinator.is_engine_running("can1") is True


@pytest.mark.parametrize("frame", MALFORMED)
def test_the_rest_of_the_payload_is_used_on_a_raw_port(frame):
    coordinator = _coordinator("nmea2000", ["can.can1.nmea2000.raw.61444", VIN])
    _send(coordinator, vin=24.0, can1=[frame, EEC1_1845_RPM, frame])
    assert coordinator.data == {"can.can1.nmea2000.raw.61444": "5FFFC8A83927F4FF", VIN: 24.0}
    described = coordinator.describe_last_frames()
    assert [item["can_id"] for item in described["can1"]["frames"]] == [EEC1_ID]


@pytest.mark.parametrize("protocol_id", ["j1939", "nmea2000"])
def test_a_port_with_nothing_but_malformed_items_has_no_data(protocol_id):
    coordinator = _coordinator(protocol_id, [VIN])
    _send(coordinator, vin=24.0, can1=MALFORMED)
    assert coordinator.data == {VIN: 24.0}
    assert coordinator.is_device_online() is True
    assert coordinator.is_can_port_available("can1") is False
    assert "can1" not in coordinator.describe_last_frames()


# ── Setup and Configure ──────────────────────────────────────────────────


def test_signals_are_offered_from_the_frames_that_are_well_formed():
    port_configs = build_default_port_configs({"can1": True})
    payload = {"deviceid": "DEV1", "can1": [*MALFORMED, EEC1_1845_RPM]}
    discovered, active = config_flow._classify_payload(payload, port_configs, {})
    assert ENGINE_SPEED in {signal.key for signal in discovered["CAN1"]}
    assert active == {"can1"}


def test_recorded_frames_are_added_to_the_well_formed_live_ones():
    live = {"can1": [None, {"id": "5", "data": "AA"}, {"id": 5, "data": "AA"}]}
    recorded = {"can1": [{"id": 5, "data": "BB"}, {"id": 6, "data": "CC"}]}
    merged = config_flow._with_cached_frames(live, recorded)
    assert merged["can1"] == [{"id": 5, "data": "AA"}, {"id": 6, "data": "CC"}]


def test_recorded_signals_are_dated_next_to_a_malformed_live_list():
    seen = datetime(2026, 1, 2, tzinfo=timezone.utc)
    times = config_flow._recorded_signal_times(
        {"can1": MALFORMED},
        {"can1": [EEC1_1845_RPM]},
        {"can1": {EEC1_ID: seen}},
        build_default_port_configs({"can1": True}),
        {},
    )
    assert times[ENGINE_SPEED] == seen


# ── The payload a Senquip is set up from ─────────────────────────────────


@pytest.mark.parametrize("device_id", ["DEV1", 12345, 0])
def test_a_payload_that_names_its_device(device_id):
    assert has_device_id({"deviceid": device_id}) is True


@pytest.mark.parametrize("payload", [{}, {"deviceid": None}, {"deviceid": ""}, {"deviceid": " "},
                                     {"deviceid": True}, {"deviceid": 1.5}, {"deviceid": ["DEV1"]}])
def test_a_payload_that_names_no_device(payload):
    assert has_device_id(payload) is False


def test_a_single_payload_is_taken_as_it_is():
    assert newest_payload({"vin": 1}) == {"vin": 1}


@pytest.mark.parametrize("message", [None, 5, "text", [], [1, "x", None]])
def test_a_message_that_holds_no_payload(message):
    assert newest_payload(message) is None


def test_the_newest_item_that_names_its_device_is_taken():
    batch = [
        {"deviceid": "DEV1", "ts": 1010.0},
        {"deviceid": "DEV1", "ts": 1005.0},
        {"ts": 2000.0},
    ]
    assert newest_payload(batch) == {"deviceid": "DEV1", "ts": 1010.0}


def test_an_item_with_a_time_beats_one_without():
    batch = [{"deviceid": "DEV1", "ts": 1.0}, {"deviceid": "DEV1"}]
    assert newest_payload(batch) == {"deviceid": "DEV1", "ts": 1.0}


def test_the_later_of_two_items_of_the_same_time_is_taken():
    batch = [{"deviceid": "DEV1", "ts": 1.0, "n": 1}, {"deviceid": "DEV1", "ts": 1.0, "n": 2}]
    assert newest_payload(batch)["n"] == 2


def test_the_last_item_is_returned_when_none_names_a_device():
    assert newest_payload([{"vin": 1}, {"vin": 2}, 5]) == {"vin": 2}
