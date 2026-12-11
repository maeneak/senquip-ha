"""Tests for integration diagnostics payload shaping."""

from __future__ import annotations

import asyncio
from datetime import datetime, timezone

import pytest

from custom_components.senquip.can_catalogue import CANFrameCatalogue
from custom_components.senquip.can_protocols.j1939.database import PGNDefinition, SPNDefinition
from custom_components.senquip.can_protocols.j1939.decoder import J1939Decoder
from custom_components.senquip.can_protocols.j1939.undecoded import undecoded_report
from custom_components.senquip.can_protocols.registry import get_can_protocol
from custom_components.senquip.const import (
    CONF_DEVICE_ID,
    CONF_DEVICE_NAME,
    CONF_MQTT_TOPIC,
    DIAGNOSTICS_MAX_FRAMES,
    DOMAIN,
)
from custom_components.senquip.diagnostics import (
    REDACTED,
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
#
# CAN content is taken from the protocols and from ``undecoded_report``, so the
# keys and PGN numbers tested are the ones a download really holds.

DEVICE = "AB12CD34E"
NOW = datetime(2026, 11, 20, 8, 0, tzinfo=timezone.utc)

SECRET = "3141424344454647"  # stands for a VIN, a serial number or a position
ORDINARY = "7D2040FFFFFFFFFF"
ORDINARY_PGN = 65247  # not in the J1939 database and nothing private

# (protocol, PGN) of every message whose content is hidden
HIDDEN_MESSAGES = [
    ("j1939", 60928),  # address claimed
    ("j1939", 65240),  # commanded address
    ("j1939", 64965),  # ECU identification
    ("j1939", 65131),  # driver's identification
    ("j1939", 65259),  # component identification
    ("j1939", 65260),  # VIN
    ("j1939", 65267),  # vehicle position
    ("j1939", 60160),  # multi-packet data
    ("j1939", 50944),  # extended multi-packet data
    ("nmea2000", 60928),
    ("nmea2000", 60160),
    ("nmea2000", 126996),  # product information
    ("nmea2000", 126998),  # configuration information
    ("nmea2000", 129025),  # position, rapid update
    ("nmea2000", 129029),  # GNSS position
    ("nmea2000", 127233),  # man overboard
    ("nmea2000", 129284),  # navigation data
    ("nmea2000", 129285),  # route and waypoint
    ("nmea2000", 130064),  # first of the route and waypoint block
    ("nmea2000", 130067),  # route: waypoint name and position
    ("nmea2000", 130074),  # last of the route and waypoint block
    ("nmea2000", 130320),  # first of the station reports
    ("nmea2000", 130323),  # weather station
    ("nmea2000", 130324),  # last of the station reports
    ("nmea2000", 129038),  # AIS class A position
    ("nmea2000", 129039),  # AIS class B position
    ("nmea2000", 129040),  # AIS class B extended position
    ("nmea2000", 129041),  # AIS aid to navigation
    ("nmea2000", 129792),  # first of the AIS and DSC block
    ("nmea2000", 129794),  # AIS class A static data: name, call sign
    ("nmea2000", 129808),  # DSC call
    ("nmea2000", 129810),  # last of the AIS and DSC block
]


def _run(coordinator, entry_data):
    entry = ConfigEntry(data=entry_data, entry_id="entry1")
    loop = asyncio.new_event_loop()
    try:
        return loop.run_until_complete(
            async_get_config_entry_diagnostics(_HassStub(coordinator, entry.entry_id), entry)
        )
    finally:
        loop.close()


def _download(entry_data, data, frames=None):
    diagnostics = {"can1": {"protocol": "j1939", "frames": frames or []}}
    return _run(_CoordinatorStub(diagnostics=diagnostics, data=data), entry_data)


def _can_id(pgn, source=0, priority=6):
    """A 29-bit CAN ID for ``pgn``, sent to every address when it has a destination."""
    if (pgn >> 8) & 0xFF < 240:
        pgn |= 0xFF
    return (priority << 26) | (pgn << 8) | source


def _decoded(protocol_id, sent, selected=(), decoder=None):
    """Values and frame records as the protocol reports ``sent`` (PGN, data) pairs."""
    protocol = get_can_protocol(protocol_id)
    if decoder is None:
        decoder, _ = protocol.build_decoder([])
    values, frames, _ = protocol.decode_runtime(
        [{"id": _can_id(pgn), "data": data} for pgn, data in sent], "can1", set(selected), decoder
    )
    return values, frames


def _position_decoder():
    """A decoder that knows the latitude in vehicle position, and not the longitude."""
    position = PGNDefinition(pgn=65267, name="Vehicle Position", acronym="VP", length=8, spns=(584,))
    latitude = SPNDefinition(
        spn=584,
        name="Latitude",
        pgn=65267,
        start_byte=1,
        start_bit=1,
        bit_length=32,
        resolution=1e-7,
        offset=-210,
        unit="deg",
    )
    return J1939Decoder(pgn_database={65267: position}, spn_database={584: latitude})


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


def test_device_id_is_redacted_inside_a_key():
    result = _download({CONF_DEVICE_ID: DEVICE}, {f"event.{DEVICE.lower()}.last": "started"})
    assert result["current_values"] == {f"event.{REDACTED}.last": "started"}


def test_addresses_and_position_are_redacted():
    data = {
        "internal.main.wifi_ip": "192.168.1.20",
        "internal.main.gsm_ip": "10.4.5.6",
        "internal.main.gps_lat": 12.34,
        "internal.main.gps_lon": 56.78,
        "internal.main.gps_speed": 7.5,
        "internal.main.latitude": 12.34,
        "internal.main.wifi_ssid": "Engine Room",
    }
    values = _download({CONF_DEVICE_ID: DEVICE}, data)["current_values"]
    assert values == {key: REDACTED for key in data}
    assert data["internal.main.wifi_ip"] == "192.168.1.20"  # the coordinator's own data is untouched


@pytest.mark.parametrize(
    "key",
    [
        "internal.main.eth_mac",
        "internal.main.wifi_bssid",
        "internal.main.gsm_imei",
        "internal.main.gsm_imsi",
        "internal.main.gsm_ccid",
        "internal.main.sim_iccid",
        "internal.main.gsm_apn",
        "internal.main.eth_ipv4",
        "internal.main.hw_addr",
        "internal.main.ipv6",
        "internal.main.lng",
        "internal.main.longitude",
        "internal.main.gnss_fix",
        "internal.main.position",
        "internal.main.last_location",
        "internal.main.WiFi-IP",
        "internal.main.deviceid",
        "lat",
        "lon",
    ],
)
@pytest.mark.parametrize("value", ["anything", 12.34, 0, False, ["a", 1], {"x": "y"}])
def test_private_keys_however_they_are_spelled(key, value):
    assert _download({CONF_DEVICE_ID: DEVICE}, {key: value})["current_values"] == {key: REDACTED}


@pytest.mark.parametrize(
    "key",
    [
        "internal.main.vin",  # the input voltage
        "internal.main.wifi_rssi",
        "internal.main.trip",
        "internal.main.clip",
        "internal.main.flat",
        "internal.main.relation",
        "internal.main.macro",
        "internal.main.longevity",
        "internal.main.state",
        "source_address",
        "can_id",
        "last_seen",
        "can.can1.j1939.spn190",
        "can.can1.j1939.dm1.active_fault",
        "can.can1.j1939.spn5840",
        "garmin_gps.json",  # a profile file, as profile errors name it: only the last part is judged
    ],
)
def test_keys_that_only_look_private_are_kept(key):
    assert _download({CONF_DEVICE_ID: DEVICE}, {key: "anything"})["current_values"] == {key: "anything"}


@pytest.mark.parametrize(
    "text, shown",
    [
        ("Lost link to 192.168.1.1, retrying", f"Lost link to {REDACTED}, retrying"),
        ("Lost link to 192.168.1.1.", f"Lost link to {REDACTED}."),
        ("Lost link to 192.168.1.1", f"Lost link to {REDACTED}"),
        ("Host 192.168.1.20.local is down", f"Host {REDACTED}.local is down"),
        ("http://10.0.0.7:1883/", f"http://{REDACTED}:1883/"),
        ("AP 00:1A:2B:3C:4D:5E joined", f"AP {REDACTED} joined"),
        ("AP 00-1a-2b-3c-4d-5e joined", f"AP {REDACTED} joined"),
        ("Sensor 00:1A:2B:3C:4D:5E:6F found", f"Sensor {REDACTED} found"),
        ("Router fe80::1ff:fe23:4567:890a answered", f"Router {REDACTED} answered"),
        ("Server 2001:db8:0:0:0:0:0:1 answered", f"Server {REDACTED} answered"),
        ("Server 2001:db8::1.", f"Server {REDACTED}."),
        ("Listening on ::1", f"Listening on {REDACTED}"),
        ("Prefix 2001:db8:: given", f"Prefix {REDACTED} given"),
    ],
)
def test_addresses_in_text_are_redacted(text, shown):
    assert _download({CONF_DEVICE_ID: DEVICE}, {"event.main.last": text})["current_values"] == {
        "event.main.last": shown
    }


@pytest.mark.parametrize(
    "text",
    [
        "2026-01-02T05:55:26+00:00",
        "2026-01-02T05:55:26.123456+10:00",
        "Took 05:55:26 to start",
        "Firmware 1.2.3",
        "Core 2026.12.2.1",
        "OID 1.3.6.1.4.1",
        "Called node::feed",
        "Scope ::default",
        "Ratio 16:9",
        "F07D82501400F482",
        "0x18FEF800",
        "PGN 65262 (0xFEEE)",
        "can.can1.j1939.raw.61444",
        "01JABCDEFGHJKMNPQRSTVWXYZ0",
        "0a1b2c3d-4e5f-6071-8293-a4b5c6d7e8f9",
    ],
)
def test_text_that_only_looks_like_an_address_is_kept(text):
    assert _download({CONF_DEVICE_ID: DEVICE}, {"event.main.last": text})["current_values"] == {
        "event.main.last": text
    }


@pytest.mark.parametrize("spn", [237, 584, 585, 586, 587, 588, 2901, 2902, 2903, 2904, 4304])
def test_decoded_identity_and_position_signals_are_redacted(spn):
    key = f"can.can1.j1939.spn{spn}"
    assert _download({CONF_DEVICE_ID: DEVICE}, {key: "anything"})["current_values"] == {key: REDACTED}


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


def test_a_device_id_is_searched_for_as_written():
    result = _download({CONF_DEVICE_ID: "A+B(1"}, {"event.main.last": "a+b(1 started, AAB(1 did not"})
    assert result["current_values"] == {"event.main.last": f"{REDACTED} started, AAB(1 did not"}


def test_a_record_with_an_odd_pgn_is_shown():
    data = {"odd": {"pgn": ["x"], "data": "kept"}, "more": {"pgn": "65247", "data": "kept"}}
    assert _download({CONF_DEVICE_ID: DEVICE}, data)["current_values"] == data


def test_a_short_device_id_is_not_searched_for_in_text():
    result = _download({CONF_DEVICE_ID: "1", CONF_DEVICE_NAME: "Genset 1"}, {"internal.main.vin": 12.1})
    assert result["config"]["device_id"] == REDACTED
    assert result["config"]["device_name"] == "Genset 1"
    assert result["current_values"]["internal.main.vin"] == 12.1


@pytest.mark.parametrize("protocol_id, pgn", HIDDEN_MESSAGES)
def test_identity_and_position_messages_lose_their_content(protocol_id, pgn):
    """Hidden in the frame list and as a raw signal, next to a message that is shown."""
    hidden_key = f"can.can1.{protocol_id}.raw.{pgn}"
    shown_key = f"can.can1.{protocol_id}.raw.{ORDINARY_PGN}"
    values, frames = _decoded(
        protocol_id, [(pgn, SECRET), (ORDINARY_PGN, ORDINARY)], {hidden_key, shown_key}
    )
    assert values == {hidden_key: SECRET, shown_key: ORDINARY}  # the protocol reports both
    assert [frame["pgn"] for frame in frames] == [pgn, ORDINARY_PGN]

    result = _download({CONF_DEVICE_ID: DEVICE}, values, frames)

    assert SECRET not in str(result)
    assert result["current_values"] == {hidden_key: REDACTED, shown_key: ORDINARY}
    shown = result["can_bus"]["can1"]["frames"]
    assert [frame["data"] for frame in shown] == [REDACTED, ORDINARY]
    assert [frame["pgn"] for frame in shown] == [pgn, ORDINARY_PGN]
    assert frames[0]["data"] == SECRET  # the coordinator's own frames are untouched


def test_multi_packet_announcements_are_kept():
    """What a source is about to send is shown. The packets themselves never
    are: one packet per CAN ID reaches the integration, so nothing says
    whether a packet is part of a fault list or of a VIN."""
    faults = "20220005FFCAFE00"  # TP.CM announcing PGN 65226, DM1
    vin = "20110003FFECFE00"  # TP.CM announcing PGN 65260, VIN
    extended = "1400100000ECFE00"  # ETP.CM announcing PGN 65260
    sent = [(60416, faults), (60160, "01AABBCCDDEEFF00"), (51200, extended), (50944, "0131414243444546")]
    _, frames = _decoded("j1939", sent)
    _, more = _decoded("j1939", [(60416, vin)])

    shown = _download({CONF_DEVICE_ID: DEVICE}, {}, frames + more)["can_bus"]["can1"]["frames"]

    assert [frame["data"] for frame in shown] == [faults, REDACTED, extended, REDACTED, vin]


def test_decoded_position_is_hidden():
    """A profile can decode a position. Its values go the way of its frame."""
    position = "00E1F50500A3E111"
    eec1 = "F07D82DC2E00F482"
    selected = {"can.can1.j1939.spn584", "can.can1.j1939.spn190"}
    values, frames = _decoded("j1939", [(65267, position)], selected, _position_decoder())
    more_values, more_frames = _decoded("j1939", [(61444, eec1)], selected)
    assert values["can.can1.j1939.spn584"] is not None  # the decoder does report it
    assert frames[0]["spns"]

    result = _download({CONF_DEVICE_ID: DEVICE}, {**values, **more_values}, frames + more_frames)

    assert result["current_values"] == {"can.can1.j1939.spn584": REDACTED, **more_values}
    shown = result["can_bus"]["can1"]["frames"]
    assert (shown[0]["data"], shown[0]["spns"]) == (REDACTED, REDACTED)
    assert shown[1] == more_frames[0]


class _HistoryCoordinator(_CoordinatorStub):
    """Recorded frames and the report on them, as the coordinator provides them."""

    def __init__(self, frames, decoder):
        super().__init__(diagnostics={}, data={})
        self.can_catalogue = CANFrameCatalogue()
        self.can_catalogue.record("can1", frames, NOW)
        self._decoder = decoder

    def describe_undecoded_can(self, port_id):
        return undecoded_report(
            self.can_catalogue.frames_for(port_id), self.can_catalogue.last_seen(port_id), self._decoder
        )


def test_undecoded_report_hides_identity_and_position():
    frames = [
        {"id": _can_id(65260), "data": SECRET},  # VIN: a PGN the decoder does not know
        {"id": _can_id(65267), "data": "00E1F50500A3E111"},  # position: the longitude is not decoded
        {"id": _can_id(129025), "data": SECRET},  # NMEA 2000 position
        {"id": _can_id(ORDINARY_PGN), "data": ORDINARY},
        {"id": 0x123, "data": ORDINARY},
    ]
    coordinator = _HistoryCoordinator(frames, _position_decoder())
    report = coordinator.describe_undecoded_can("can1")
    # The report does hold what must not be shown
    assert [(item["pgn"], item["samples"]) for item in report["unknown_standard_pgns"]] == [
        (ORDINARY_PGN, {"0x00": ORDINARY}),
        (65260, {"0x00": SECRET}),
    ]
    (position,) = report["undecoded_bits_in_known_pgns"]
    assert position["pgn"] == 65267
    assert position["samples"] == {"0x00": "00E1F50500A3E111"}
    assert position["fields"][0]["raw_values"] == {"0x00": 0x11E1A300}
    assert report["not_j1939"][0]["samples"] == {"0x00": SECRET}

    shown = _run(coordinator, {CONF_DEVICE_ID: DEVICE})["can_frame_history"]["can1"]["undecoded"]

    ordinary, vin = shown["unknown_standard_pgns"]
    assert ordinary == report["unknown_standard_pgns"][0]
    assert vin == {**report["unknown_standard_pgns"][1], "samples": REDACTED}
    assert shown["undecoded_bits_in_known_pgns"] == [{**position, "samples": REDACTED, "fields": REDACTED}]
    assert shown["not_j1939"] == [
        {**report["not_j1939"][0], "samples": REDACTED},
        report["not_j1939"][1],  # an 11-bit ID: no PGN says what it is
    ]
