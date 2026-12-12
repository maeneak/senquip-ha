"""Frame descriptions for a diagnostics download are built when one asks.

Every payload's frames used to be described as they were decoded, and the
DM1 reports for the fault log were read back out of those descriptions.
"""

from __future__ import annotations

import asyncio
import json
import logging
from datetime import datetime, timezone

import pytest

from custom_components.senquip.can_protocols.base import PortDecode
from custom_components.senquip.can_protocols.registry import get_can_protocol
from custom_components.senquip.const import (
    CONF_DEVICE_ID,
    CONF_PORT_CONFIGS,
    CONF_SELECTED_SIGNALS,
)
from custom_components.senquip.coordinator import SenquipDataCoordinator
from custom_components.senquip.diagnostics import async_get_config_entry_diagnostics
from tests.ha_stubs import ConfigEntry, _MQTTModels
from tests.test_dm1_followups import (
    ALL_DM1,
    EC1_BAM,
    GEARBOX_COOLANT_LE,
    MAN_BAM_3_DTCS,
    MAN_ESTOP,
    MAN_NO_FAULT,
    PREFIX,
    _man_runtime,
)

EEC1 = {"id": 0x0CF00400, "data": "5FFFC8A83927F4FF"}  # 1845 rpm
ENGINE_SPEED = "can.can1.j1939.spn190"


# ── The protocol ───────────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("frames", "sources"),
    [
        ([EEC1], []),
        ([MAN_ESTOP], [0]),
        ([MAN_ESTOP, EEC1, GEARBOX_COOLANT_LE], [0, 3]),
        ([GEARBOX_COOLANT_LE, MAN_BAM_3_DTCS], [3, 0]),
        # A single frame and a multi-packet announcement from one source: both
        ([MAN_NO_FAULT, MAN_BAM_3_DTCS], [0, 0]),
        ([EC1_BAM], []),  # an announcement of another message
        ([{"id": 0x18FECA00, "data": "ZZ"}], []),  # not hex
    ],
)
def test_decoding_reports_every_dm1_message_in_frame_order(frames, sources):
    protocol, decoder = _man_runtime()

    decoded = protocol.decode_runtime(frames, "can2", ALL_DM1, decoder)

    assert isinstance(decoded, PortDecode)
    assert [report["source_address"] for report in decoded.dm1_reports] == sources
    # The same reports as the description of the frames holds
    described = protocol.describe_frames(frames, "can2", decoder)
    assert decoded.dm1_reports == [
        {"source_address": frame["source_address"], **frame["dm1"]}
        for frame in described
        if "dm1" in frame
    ]


def test_decoding_describes_nothing():
    """The names and units of the signals are looked up for a description only."""
    protocol, decoder = _man_runtime()
    looked_up = []
    get_spn_def = decoder.get_spn_def
    decoder.get_spn_def = lambda spn: looked_up.append(spn) or get_spn_def(spn)

    values, _, valid = protocol.decode_runtime([EEC1, MAN_ESTOP], "can2", {"can.can2.j1939.spn190"}, decoder)

    assert (values, valid) == ({"can.can2.j1939.spn190": 1845.0}, True)
    assert looked_up == []
    [eec1, _] = protocol.describe_frames([EEC1, MAN_ESTOP], "can2", decoder)
    assert eec1["spns"]["190"] == {"value": 1845.0, "name": "Engine Speed", "unit": "rpm"}
    assert 190 in looked_up


def test_describing_frames_ages_no_dm1_source():
    """A download must not make a fault drop out, however often it is asked for."""
    protocol, decoder = _man_runtime()
    run = lambda frames: protocol.decode_runtime(frames, "can2", ALL_DM1, decoder).values  # noqa: E731
    run([MAN_ESTOP, GEARBOX_COOLANT_LE])

    for _ in range(20):
        protocol.describe_frames([EEC1], "can2", decoder)

    # The engine's fault is still held: only payloads age a source
    assert run([GEARBOX_COOLANT_LE])[PREFIX + "active_fault_count"] == 2


def test_describing_frames_gives_no_values_and_keeps_none():
    protocol, decoder = _man_runtime()

    first = protocol.describe_frames([EEC1, MAN_ESTOP], "can2", decoder)
    second = protocol.describe_frames([EEC1, MAN_ESTOP], "can2", decoder)

    assert first == second
    assert first is not second
    assert [frame["can_id"] for frame in first] == [EEC1["id"], MAN_ESTOP["id"]]


# ── The coordinator ────────────────────────────────────────────────────


def _coordinator(protocol_id: str = "j1939", selected=(ENGINE_SPEED,)) -> SenquipDataCoordinator:
    entry = ConfigEntry(
        data={CONF_DEVICE_ID: "DEV1", CONF_SELECTED_SIGNALS: list(selected), CONF_PORT_CONFIGS: {}}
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


def test_the_coordinator_keeps_the_frames_and_describes_them_when_asked():
    coordinator = _coordinator()
    _send(coordinator, can1=[EEC1, MAN_ESTOP])

    assert coordinator._last_frames == {"can1": [EEC1, MAN_ESTOP]}
    assert not hasattr(coordinator, "diagnostics")
    protocol, decoder = coordinator._can_runtime["can1"]
    assert coordinator.describe_last_frames() == {
        "can1": {
            "protocol": "j1939",
            "frames": protocol.describe_frames([EEC1, MAN_ESTOP], "can1", decoder),
        }
    }


def test_the_fault_log_gets_its_dm1_reports_without_a_description():
    coordinator = _coordinator()
    _send(coordinator, can1=[EEC1, MAN_ESTOP, GEARBOX_COOLANT_LE])

    reports = coordinator.get_dm1_reports("can1")

    assert [(r["source_address"], r["active_spn"], r["active_fmi"]) for r in reports] == [
        (0, 520198, 2),
        (3, 110, 0),
    ]


def test_only_the_latest_payload_is_described():
    coordinator = _coordinator()
    _send(coordinator, can1=[EEC1, MAN_ESTOP])
    _send(coordinator, can1=[EEC1])
    assert [f["can_id"] for f in coordinator.describe_last_frames()["can1"]["frames"]] == [EEC1["id"]]

    # A payload without the port: there is nothing of it to describe
    _send(coordinator, vin=24.0)
    assert coordinator.describe_last_frames() == {}
    assert coordinator.get_dm1_reports("can1") == []


def test_a_raw_port_is_described_too():
    coordinator = _coordinator("nmea2000", ["can.can1.nmea2000.raw.61444"])
    _send(coordinator, can1=[EEC1])

    [frame] = coordinator.describe_last_frames()["can1"]["frames"]

    assert (frame["mode"], frame["pgn"], frame["data"]) == ("raw", 61444, EEC1["data"])
    assert coordinator.get_dm1_reports("can1") == []


class _Broken:
    """A protocol that fails to describe frames, with a frame in its error."""

    protocol_id = "j1939"

    def describe_frames(self, frames, _port_id, _decoder):
        raise RuntimeError(f"no description of {frames[0]['data']}")


def _coordinator_with_two_ports() -> SenquipDataCoordinator:
    """can1 cannot be described, can2 can."""
    coordinator = _coordinator()
    protocol, decoder = coordinator._can_runtime["can1"]
    coordinator._can_runtime["can2"] = (protocol, protocol.build_decoder([])[0])
    _send(coordinator, can1=[EEC1, MAN_ESTOP], can2=[EEC1])
    coordinator._can_runtime["can1"] = (_Broken(), decoder)
    return coordinator


def test_a_port_that_cannot_be_described_says_so(caplog):
    coordinator = _coordinator_with_two_ports()

    with caplog.at_level(logging.ERROR):
        described = coordinator.describe_last_frames()

    assert described["can1"] == {
        "protocol": "j1939",
        "frames": [],
        "error": "Could not describe 2 frames (RuntimeError)",
    }
    # The other port is described all the same
    assert [frame["can_id"] for frame in described["can2"]["frames"]] == [EEC1["id"]]
    assert "Could not describe the CAN frames on can1" in caplog.text


def test_a_download_shows_the_port_that_could_not_be_described():
    coordinator = _coordinator_with_two_ports()
    entry = ConfigEntry(data={CONF_DEVICE_ID: "DEV1"}, entry_id="entry1")
    entry.runtime_data = coordinator

    download = asyncio.run(async_get_config_entry_diagnostics(None, entry))

    port = download["can_bus"]["can1"]
    assert port["error"] == "Could not describe 2 frames (RuntimeError)"
    assert (port["total_frames"], port["frames"]) == (0, [])
    # The text of the error can quote a frame, so it is not in the download
    assert EEC1["data"] not in json.dumps(download["can_bus"]["can1"])
    assert "error" not in download["can_bus"]["can2"]


def test_a_download_says_when_the_latest_payload_came_and_whether_it_is_current():
    coordinator = _coordinator()
    entry = ConfigEntry(data={CONF_DEVICE_ID: "DEV1"}, entry_id="entry1")
    entry.runtime_data = coordinator

    before = asyncio.run(async_get_config_entry_diagnostics(None, entry))
    assert (before["online"], before["last_payload_received"]) == (False, None)

    started = datetime.now(timezone.utc)
    _send(coordinator, can1=[EEC1, MAN_ESTOP])
    online = asyncio.run(async_get_config_entry_diagnostics(None, entry))
    received = datetime.fromisoformat(online["last_payload_received"])
    assert started <= received <= datetime.now(timezone.utc)
    assert (online["online"], online["can_bus"]["can1"]["available"]) == (True, True)

    # The Senquip stops sending. The frames of its last payload are still
    # shown, and the download says that they are not current
    coordinator._mark_device_offline()
    offline = asyncio.run(async_get_config_entry_diagnostics(None, entry))
    assert offline["online"] is False
    assert offline["last_payload_received"] == online["last_payload_received"]
    assert offline["can_bus"]["can1"]["available"] is False
    assert offline["can_bus"]["can1"]["total_frames"] == 2


def test_a_download_describes_the_latest_frames():
    coordinator = _coordinator()
    _send(coordinator, can1=[EEC1, MAN_ESTOP])
    entry = ConfigEntry(data={CONF_DEVICE_ID: "DEV1"}, entry_id="entry1")
    entry.runtime_data = coordinator

    download = asyncio.run(async_get_config_entry_diagnostics(None, entry))

    port = download["can_bus"]["can1"]
    assert (port["protocol"], port["total_frames"], port["known_frames"]) == ("j1939", 2, 2)
    assert port["frames"][0]["spns"]["190"]["value"] == 1845.0
    assert port["frames"][1]["dm1"]["active_spn"] == 520198
