"""Tests for integration diagnostics payload shaping."""

from __future__ import annotations

import asyncio

from custom_components.senquip.const import (
    CONF_DEVICE_ID,
    CONF_DEVICE_NAME,
    CONF_MQTT_TOPIC,
    DIAGNOSTICS_MAX_FRAMES,
    DOMAIN,
)
from custom_components.senquip.diagnostics import (
    REDACTED,
    _redact,
    async_get_config_entry_diagnostics,
)
from tests.ha_stubs import ConfigEntry


class _CoordinatorStub:
    def __init__(self, diagnostics, data):
        self.diagnostics = diagnostics
        self.data = data


class _HassStub:
    def __init__(self, coordinator, entry_id: str):
        self.data = {DOMAIN: {entry_id: coordinator}}


def test_diagnostics_frame_cap_keeps_total_counts():
    entry = ConfigEntry(
        data={
            CONF_DEVICE_ID: "DEV1",
            CONF_DEVICE_NAME: "Dev",
            CONF_MQTT_TOPIC: "senquip/DEV1/data",
        },
        entry_id="entry1",
    )
    frames = [
        {
            "can_id": idx,
            "known": idx % 2 == 0,
            "spns": {"110": {"value": None if idx == 0 else 1, "name": "Engine Coolant Temp"}},
            "pgn": 65262,
            "pgn_acronym": "ET1",
        }
        for idx in range(DIAGNOSTICS_MAX_FRAMES + 10)
    ]
    coordinator = _CoordinatorStub(
        diagnostics={
            "can1": {
                "protocol": "j1939",
                "frames": frames,
            }
        },
        data={"internal.main.vin": 28.1},
    )
    hass = _HassStub(coordinator, entry.entry_id)

    loop = asyncio.new_event_loop()
    try:
        result = loop.run_until_complete(async_get_config_entry_diagnostics(hass, entry))
    finally:
        loop.close()

    can1 = result["can_bus"]["can1"]
    assert can1["total_frames"] == DIAGNOSTICS_MAX_FRAMES + 10
    assert can1["known_frames"] + can1["unknown_frames"] == DIAGNOSTICS_MAX_FRAMES + 10
    assert len(can1["frames"]) == DIAGNOSTICS_MAX_FRAMES
    assert can1["frames"][0]["can_id"] == 10


# --- Redaction --------------------------------------------------------------

DEVICE = "AB12CD34E"
TP_CM = 60416
TP_DT = 60160


def _download(entry_data, data, frames=None):
    entry = ConfigEntry(data=entry_data, entry_id="entry1")
    diagnostics = {"can1": {"protocol": "j1939", "frames": frames or []}}
    coordinator = _CoordinatorStub(diagnostics=diagnostics, data=data)
    loop = asyncio.new_event_loop()
    try:
        return loop.run_until_complete(
            async_get_config_entry_diagnostics(_HassStub(coordinator, entry.entry_id), entry)
        )
    finally:
        loop.close()


def _frame(pgn, data, source=0, **extra):
    return {"pgn": pgn, "source_address": source, "data": data, "known": False, **extra}


def test_device_id_and_topic_are_redacted():
    result = _download(
        {
            CONF_DEVICE_ID: DEVICE,
            CONF_DEVICE_NAME: f"Senquip {DEVICE}",
            CONF_MQTT_TOPIC: f"site/{DEVICE}/data",
        },
        data={},
    )
    assert result["config"]["device_id"] == REDACTED
    assert result["config"]["mqtt_topic"] == REDACTED
    assert result["config"]["device_name"] == f"Senquip {REDACTED}"
    assert DEVICE not in str(result)


def test_device_name_without_the_id_is_kept():
    result = _download(
        {CONF_DEVICE_ID: DEVICE, CONF_DEVICE_NAME: "Port engine room", CONF_MQTT_TOPIC: "a/b"},
        data={},
    )
    assert result["config"]["device_name"] == "Port engine room"


def test_addresses_and_position_are_redacted():
    data = {
        "internal.main.wifi_ip": "192.168.1.20",
        "internal.main.gsm_ip": "10.4.5.6",
        "internal.main.gps_lat": -16.92,
        "internal.main.gps_lon": 145.78,
        "internal.main.gps_speed": 7.5,
        "internal.main.latitude": -16.92,
        "internal.main.wifi_ssid": "Engine Room",
        "event.main.last": "Lost link to 192.168.1.1, retrying",
    }
    values = _download({CONF_DEVICE_ID: DEVICE}, data)["current_values"]
    for key in data:
        if key != "event.main.last":
            assert values[key] == REDACTED, key
    assert values["event.main.last"] == f"Lost link to {REDACTED}, retrying"
    assert data["internal.main.wifi_ip"] == "192.168.1.20"  # the coordinator's own data is untouched


def test_ordinary_values_are_kept():
    data = {
        "internal.main.vin": 28.1,
        "internal.main.wifi_rssi": -21,
        "internal.main.trip": 12,  # ends in "ip" but is no address
        "internal.main.clip": "1.2.3",  # three groups are a version, not an address
        "internal.main.ambient": None,
        "can.can1.j1939.spn190": 1500.0,
    }
    assert _download({CONF_DEVICE_ID: DEVICE}, data)["current_values"] == data


def test_unset_private_values_stay_unset():
    result = _download({CONF_DEVICE_ID: None, CONF_MQTT_TOPIC: ""}, {"internal.main.wifi_ip": None})
    assert result["config"]["device_id"] is None
    assert result["config"]["mqtt_topic"] == ""
    assert result["current_values"]["internal.main.wifi_ip"] is None


def test_a_short_device_id_is_not_searched_for_in_text():
    result = _download({CONF_DEVICE_ID: "1", CONF_DEVICE_NAME: "Genset 1"}, {"internal.main.vin": 12.1})
    assert result["config"]["device_id"] == REDACTED
    assert result["config"]["device_name"] == "Genset 1"
    assert result["current_values"]["internal.main.vin"] == 12.1


def test_identity_frames_lose_their_content():
    frames = [
        _frame(61444, "F07D82501400F482", can_id=1),
        _frame(60928, "0102030405060708", can_id=2),  # address claimed
        _frame(65259, "4D414E2A4432382A", can_id=3, spns={"586": {"value": "MAN"}}),  # component ID
        _frame(65260, "3141424344454647", can_id=4),  # VIN
        _frame(64965, "3132333435363738", can_id=5),  # ECU ID
        _frame(126996, "0034120102030405", can_id=6, mode="raw"),  # NMEA 2000 product information
    ]
    shown = _download({CONF_DEVICE_ID: DEVICE}, {}, frames)["can_bus"]["can1"]["frames"]
    assert shown[0]["data"] == "F07D82501400F482"
    for frame in shown[1:]:
        assert frame["data"] == REDACTED, frame["pgn"]
    assert shown[2]["spns"] == REDACTED
    assert [frame["can_id"] for frame in shown] == [1, 2, 3, 4, 5, 6]
    assert frames[3]["data"] == "3141424344454647"  # the coordinator's own frames are untouched


def test_multi_packet_data_follows_what_its_source_announced():
    dm1 = "20220005FFCAFE00"  # announces PGN 65226, DM1
    vin = "20110003FFECFE00"  # announces PGN 65260, VIN
    frames = [
        _frame(TP_CM, dm1, source=0),
        _frame(TP_DT, "01AABBCCDDEEFF00", source=0),
        _frame(TP_CM, vin, source=39),
        _frame(TP_DT, "0131414243444546", source=39),
        _frame(TP_DT, "0231414243444546", source=17),  # nothing says what this is
    ]
    shown = _download({CONF_DEVICE_ID: DEVICE}, {}, frames)["can_bus"]["can1"]["frames"]
    assert [frame["data"] for frame in shown] == [dm1, "01AABBCCDDEEFF00", vin, REDACTED, REDACTED]


def test_unreadable_announcement_hides_the_data():
    frames = [_frame(TP_CM, "not hex", source=0), _frame(TP_DT, "01AABBCCDDEEFF00", source=0)]
    shown = _download({CONF_DEVICE_ID: DEVICE}, {}, frames)["can_bus"]["can1"]["frames"]
    assert shown[1]["data"] == REDACTED


def test_undecoded_report_hides_identity_samples():
    report = {
        "can1": {
            "frames": 2,
            "undecoded": {
                "pgns": [
                    {"pgn": 65260, "samples": {"0": "3141424344454647"}, "data_bytes": [1, 2]},
                    {"pgn": 65130, "samples": {"0": "FFFF00FFFFFFFFFF"}, "data_bytes": [3]},
                ],
                "other": [{"can_id_hex": "0x123", "sample": "0011223344556677"}],
            },
        }
    }
    pgns = _redact(report, None)["can1"]["undecoded"]["pgns"]
    assert pgns[0] == {"pgn": 65260, "samples": REDACTED, "data_bytes": [1, 2]}
    assert pgns[1] == report["can1"]["undecoded"]["pgns"][1]
    assert _redact(report, None)["can1"]["undecoded"]["other"] == report["can1"]["undecoded"]["other"]


def test_frames_as_the_j1939_protocol_reports_them():
    """The decoder's own frame records, so its PGN numbering is what is matched."""
    from custom_components.senquip.can_protocols.registry import get_can_protocol

    protocol = get_can_protocol("j1939")
    decoder, _ = protocol.build_decoder([])
    sent = [
        (0x1CECFF00, "20110003FFECFE00"),  # source 0 announces the VIN
        (0x1CEBFF00, "0131414243444546"),
        (0x18EEFF00, "0102030405060708"),  # address claimed
        (0x18FEEC00, "3141424344454647"),  # VIN in one frame
        (0x0CF00400, "F07D82DC2E00F482"),  # engine speed
    ]
    _, frames, _ = protocol.decode_runtime(
        [{"id": can_id, "data": data} for can_id, data in sent], "can1", set(), decoder
    )
    shown = {frame["can_id_hex"]: frame["data"] for frame in _redact(frames, None)}
    assert shown == {
        "0x1CECFF00": "20110003FFECFE00",
        "0x1CEBFF00": REDACTED,
        "0x18EEFF00": REDACTED,
        "0x18FEEC00": REDACTED,
        "0x0CF00400": "F07D82DC2E00F482",
    }

