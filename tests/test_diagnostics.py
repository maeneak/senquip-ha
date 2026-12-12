"""Tests for integration diagnostics payload shaping."""

from __future__ import annotations

import asyncio
from datetime import datetime, timezone

import pytest

from custom_components.senquip.can_catalogue import CANFrameCatalogue
from custom_components.senquip.can_protocols.j1939.database import (
    PGN_DATABASE,
    SPN_DATABASE,
    PGNDefinition,
    SPNDefinition,
)
from custom_components.senquip.can_protocols.j1939.decoder import J1939Decoder
from custom_components.senquip.can_protocols.j1939.undecoded import undecoded_report
from custom_components.senquip.can_protocols.registry import get_can_protocol
from custom_components.senquip.const import (
    CONF_DEVICE_ID,
    CONF_DEVICE_NAME,
    CONF_MQTT_TOPIC,
    CONF_PORT_CONFIGS,
    CONF_SELECTED_SIGNALS,
    DIAGNOSTICS_MAX_FRAMES,
    build_default_port_configs,
    serialize_port_configs,
)
from custom_components.senquip.diagnostics import (
    REDACTED,
    async_get_config_entry_diagnostics,
)
from tests.ha_stubs import ConfigEntry


class _CoordinatorStub:
    def __init__(self, diagnostics, data):
        self._described = diagnostics
        self.data = data

    last_payload_at = None

    def describe_last_frames(self):
        """As the coordinator: the frames of the latest payload, described."""
        return self._described

    def is_device_online(self):
        return True

    def is_can_port_available(self, _port_id):
        return True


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
    entry.runtime_data = coordinator

    loop = asyncio.new_event_loop()
    try:
        result = loop.run_until_complete(async_get_config_entry_diagnostics(None, entry))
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
POSITION = "00E1F50500A3E111"  # latitude and longitude as J1939 sends them; no real place
EEC1 = "F07D82DC2E00F482"  # engine speed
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
    ("nmea2000", 127498),  # engine parameters, static: the VIN
    ("nmea2000", 129025),  # position, rapid update
    ("nmea2000", 129027),  # position delta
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
    """Download the diagnostics of an entry; with no coordinator it is not loaded."""
    entry = ConfigEntry(data=entry_data, entry_id="entry1")
    if coordinator is not None:
        entry.runtime_data = coordinator
    loop = asyncio.new_event_loop()
    try:
        return loop.run_until_complete(async_get_config_entry_diagnostics(None, entry))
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


def _decoded_frames(protocol_id, received, selected=(), decoder=None):
    """Values and frame records as the protocol reports the ``received`` frames."""
    protocol = get_can_protocol(protocol_id)
    if decoder is None:
        decoder, _ = protocol.build_decoder([])
    values, _, _ = protocol.decode_runtime(received, "can1", set(selected), decoder)
    return values, protocol.describe_frames(received, "can1", decoder)


def _decoded(protocol_id, sent, selected=(), decoder=None):
    """The same for ``sent`` (PGN, data) pairs."""
    return _decoded_frames(
        protocol_id, [{"id": _can_id(pgn), "data": data} for pgn, data in sent], selected, decoder
    )


class _PortCoordinator(_CoordinatorStub):
    """A coordinator with a set-up CAN port: its decoder, and the frames it
    recorded with the report on them."""

    def __init__(self, data, frames, decoder, recorded=()):
        super().__init__(diagnostics={"can1": {"protocol": "j1939", "frames": frames}}, data=data)
        self._decoder = decoder
        self.can_catalogue = CANFrameCatalogue()
        if recorded:
            self.can_catalogue.record("can1", recorded, NOW)

    def get_can_runtime(self, port_id):
        return (get_can_protocol("j1939"), self._decoder) if port_id == "can1" else None

    def describe_undecoded_can(self, port_id):
        return undecoded_report(
            self.can_catalogue.frames_for(port_id), self.can_catalogue.last_seen(port_id), self._decoder
        )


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


def test_an_entry_that_is_not_loaded_gives_its_configuration():
    """Its setup failed or is being tried again: there is no coordinator."""
    result = _run(
        None,
        {
            CONF_DEVICE_ID: DEVICE,
            CONF_DEVICE_NAME: f"Senquip {DEVICE}",
            CONF_MQTT_TOPIC: f"site/{DEVICE}/data",
            CONF_SELECTED_SIGNALS: ["internal.main.vin"],
            CONF_PORT_CONFIGS: {"internal": {"family": "internal", "active": True}},
        },
    )
    assert result == {
        "loaded": False,
        "config": {
            "device_id": REDACTED,
            "device_name": f"Senquip {REDACTED}",
            "mqtt_topic": REDACTED,
            "selected_signals": ["internal.main.vin"],
            "port_configs": {"internal": {"family": "internal", "active": True}},
        },
    }


def test_a_loaded_entry_says_so():
    assert _download({CONF_DEVICE_ID: DEVICE}, data={})["loaded"] is True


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
        ("Tag 001A2B3C4D5E seen", f"Tag {REDACTED} seen"),
        ("tag_001a2b3c4d5e", f"tag_{REDACTED}"),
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
        "Count 179694532470",  # twelve digits are a number
        "Build 0123456789abcdef",
        "Hash 001A2B3C4D5E6",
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


def test_a_device_id_stored_with_spaces_around_it_is_found():
    result = _download(
        {CONF_DEVICE_ID: f" {DEVICE} "}, {"event.main.last": f"sensor.{DEVICE.lower()}_vin gone"}
    )
    assert result["current_values"] == {"event.main.last": f"sensor.{REDACTED}_vin gone"}


def test_a_word_that_holds_the_placeholder_is_a_device_id():
    result = _download({CONF_DEVICE_ID: "unknown7"}, {"event.main.last": "UNKNOWN7 started"})
    assert result["current_values"] == {"event.main.last": f"{REDACTED} started"}


@pytest.mark.parametrize("device_id", ["unknown", "Unknown", " unknown "])
def test_the_placeholder_device_id_is_not_searched_for_in_text(device_id):
    """A Senquip that sent no device ID was set up as "unknown" before 0.12.0."""
    data = {
        "event.main.last": "Unknown command",
        "can.can1.j1939.dm1.protect_lamp": "Unknown",
        "unknown_frames": 3,
    }
    result = _download({CONF_DEVICE_ID: device_id}, data)
    assert result["config"]["device_id"] == REDACTED
    assert result["current_values"] == data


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
    selected = {"can.can1.j1939.spn584", "can.can1.j1939.spn190"}
    values, frames = _decoded("j1939", [(65267, POSITION)], selected, _position_decoder())
    more_values, more_frames = _decoded("j1939", [(61444, EEC1)], selected)
    assert values["can.can1.j1939.spn584"] is not None  # the decoder does report it
    assert frames[0]["spns"]

    result = _download({CONF_DEVICE_ID: DEVICE}, {**values, **more_values}, frames + more_frames)

    assert result["current_values"] == {"can.can1.j1939.spn584": REDACTED, **more_values}
    shown = result["can_bus"]["can1"]["frames"]
    assert (shown[0]["data"], shown[0]["spns"]) == (REDACTED, REDACTED)
    assert shown[1] == more_frames[0]


def test_undecoded_report_hides_identity_and_position():
    recorded = [
        {"id": _can_id(65260), "data": SECRET},  # VIN: a PGN the decoder does not know
        {"id": _can_id(65267), "data": POSITION},  # position: the longitude is not decoded
        {"id": _can_id(129025), "data": SECRET},  # NMEA 2000 position
        {"id": _can_id(ORDINARY_PGN), "data": ORDINARY},
        {"id": 0x123, "data": ORDINARY},
    ]
    coordinator = _PortCoordinator({}, [], _position_decoder(), recorded)
    report = coordinator.describe_undecoded_can("can1")
    # The report does hold what must not be shown
    assert [(item["pgn"], item["samples"]) for item in report["unknown_standard_pgns"]] == [
        (ORDINARY_PGN, {"0x00": ORDINARY}),
        (65260, {"0x00": SECRET}),
    ]
    (position,) = report["undecoded_bits_in_known_pgns"]
    assert position["pgn"] == 65267
    assert position["samples"] == {"0x00": POSITION}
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


def _own_numbers_decoder():
    """Signals as a profile may define them: the longitude under a number of
    its own, and the VIN read from a proprietary message."""
    position = PGNDefinition(pgn=65267, name="Vehicle Position", acronym="VP", length=8, spns=(520585,))
    longitude = SPNDefinition(
        spn=520585,
        name="Longitude",
        pgn=65267,
        start_byte=5,
        start_bit=1,
        bit_length=32,
        resolution=1e-7,
        offset=-210,
        unit="deg",
    )
    identity = PGNDefinition(pgn=65280, name="Maker's Identity", acronym="MI", length=8, spns=(237, 520001))
    vin = SPNDefinition(
        spn=237, name="VIN", pgn=65280, start_byte=1, start_bit=1, bit_length=8, resolution=1, offset=0, unit=""
    )
    mode = SPNDefinition(
        spn=520001, name="Mode", pgn=65280, start_byte=2, start_bit=1, bit_length=8, resolution=1, offset=0, unit=""
    )
    return J1939Decoder(
        pgn_database={**PGN_DATABASE, 65267: position, 65280: identity},
        spn_database={**SPN_DATABASE, 520585: longitude, 237: vin, 520001: mode},
    )


def test_a_signal_of_a_hidden_message_is_hidden_under_any_number():
    """The decoder says which message a signal is read from."""
    decoder = _own_numbers_decoder()
    longitude, speed = "can.can1.j1939.spn520585", "can.can1.j1939.spn190"
    values, frames = _decoded("j1939", [(65267, POSITION), (61444, EEC1)], {longitude, speed}, decoder)
    assert values[longitude] is not None and values[speed] is not None  # both are decoded

    result = _run(_PortCoordinator(values, frames, decoder), {CONF_DEVICE_ID: DEVICE})
    assert result["current_values"] == {longitude: REDACTED, speed: values[speed]}

    # A value is kept from an earlier payload: hidden without its frame too
    result = _run(_PortCoordinator(values, [], decoder), {CONF_DEVICE_ID: DEVICE})
    assert result["current_values"] == {longitude: REDACTED, speed: values[speed]}


@pytest.mark.parametrize("decoder", [None, "broken"])
def test_a_port_without_a_usable_decoder_still_downloads(decoder):
    """A raw port has no decoder, and nothing here may stop the download."""
    data = {"can.can1.j1939.spn190": 1500.0, "can.can2.j1939.spn190": 1400.0}
    assert _run(_PortCoordinator(data, [], decoder), {CONF_DEVICE_ID: DEVICE})["current_values"] == data


def test_a_frame_that_a_hidden_signal_is_read_from_is_hidden():
    """A profile reads the VIN from a proprietary message: the message goes with it."""
    decoder = _own_numbers_decoder()
    vin, mode = "can.can1.j1939.spn237", "can.can1.j1939.spn520001"
    values, frames = _decoded("j1939", [(65280, SECRET), (61444, EEC1)], {vin, mode}, decoder)
    assert set(frames[0]["spns"]) == {"237", "520001"}

    result = _run(_PortCoordinator(values, frames, decoder), {CONF_DEVICE_ID: DEVICE})

    assert result["current_values"] == {vin: REDACTED, mode: values[mode]}
    shown = result["can_bus"]["can1"]["frames"]
    assert shown[0] == {**frames[0], "data": REDACTED, "spns": REDACTED}
    assert shown[1] == frames[1]


def test_port_settings_are_kept():
    """The settings are keyed by port, and one port is called ``gps``."""
    port_configs = serialize_port_configs(build_default_port_configs({"can1": True, "gps": True}))
    assert "gps" in port_configs
    result = _download({CONF_DEVICE_ID: DEVICE, CONF_PORT_CONFIGS: port_configs}, {})
    assert result["config"]["port_configs"] == port_configs


def test_an_ordinary_download_is_not_changed():
    """Only the device ID and the topic are private here, so nothing else may change."""
    received = [
        {"id": 0x0CF00400, "data": EEC1},
        {"id": 0x18FECA00, "data": "C0FF00000000FFFF"},  # DM1, no fault
        {"id": 0x18FF1C00, "data": "C1FFFFFFFFFFFFFF"},  # proprietary B
        {"id": 0x18EF0027, "data": "0102030405060708"},  # proprietary A
        {"id": 0x1CECFF00, "data": "200E0002FFCAFE00"},  # TP.CM announcing DM1
        {"id": _can_id(ORDINARY_PGN), "data": ORDINARY},
        {"id": 0x123, "data": "0011223344556677"},
    ]
    selected = [
        "internal.main.vin",
        "can.can1.j1939.spn190",
        "can.can1.j1939.dm1.active_fault",
        f"can.can1.j1939.raw.{ORDINARY_PGN}",
    ]
    decoder, _ = get_can_protocol("j1939").build_decoder([])
    values, frames = _decoded_frames("j1939", received, selected, decoder)
    values["internal.main.vin"] = 28.1
    values["internal.main.state"] = "2026-01-02T05:55:26+00:00 started"
    assert len(values) == 5 and len(frames) == len(received)
    coordinator = _PortCoordinator(values, frames, decoder, received)
    port_configs = serialize_port_configs(build_default_port_configs({"internal": True, "can1": True}))
    entry_data = {
        CONF_DEVICE_ID: DEVICE,
        CONF_DEVICE_NAME: "Port engine room",
        CONF_MQTT_TOPIC: "site/quad/data",
        CONF_SELECTED_SIGNALS: selected,
        CONF_PORT_CONFIGS: port_configs,
    }

    result = _run(coordinator, entry_data)

    assert result["config"] == {
        "device_id": REDACTED,
        "device_name": "Port engine room",
        "mqtt_topic": REDACTED,
        "selected_signals": selected,
        "port_configs": port_configs,
    }
    assert result["current_values"] == values
    assert result["can_bus"]["can1"]["frames"] == frames
    history = result["can_frame_history"]["can1"]
    assert history["undecoded"] == coordinator.describe_undecoded_can("can1")
    assert history["undecoded"]["unknown_standard_pgns"]  # the report is not empty
    del result["config"]
    assert REDACTED not in str(result)


def test_a_device_id_made_of_hex_digits_is_not_searched_for_in_can_data():
    device = "FEDF"  # also in the PGN and the CAN ID of the frame below
    data = "00FEDF7800FFFFFF"
    raw_key = f"can.can1.j1939.raw.{ORDINARY_PGN}"
    received = [{"id": _can_id(ORDINARY_PGN), "data": data}, {"id": 0x123, "data": data}]
    decoder, _ = get_can_protocol("j1939").build_decoder([])
    values, frames = _decoded_frames("j1939", received, {raw_key}, decoder)
    assert (frames[0]["pgn_hex"], frames[0]["can_id_hex"]) == ("0xFEDF", "0x18FEDF00")
    coordinator = _PortCoordinator(values, frames, decoder, received)

    result = _run(coordinator, {CONF_DEVICE_ID: device, CONF_DEVICE_NAME: f"Quad {device}"})

    assert result["config"]["device_name"] == f"Quad {REDACTED}"  # it is searched for in text
    assert result["current_values"] == {raw_key: data}
    assert result["can_bus"]["can1"]["frames"] == frames
    assert result["can_frame_history"]["can1"]["undecoded"] == coordinator.describe_undecoded_can("can1")


def test_a_short_frame_is_not_taken_for_an_address():
    """Six bytes of CAN data are twelve hex digits, as a MAC address is."""
    data = "001A2B3C4D5E"
    raw_key = f"can.can1.nmea2000.raw.{ORDINARY_PGN}"
    values, frames = _decoded("nmea2000", [(ORDINARY_PGN, data)], {raw_key})
    result = _download({CONF_DEVICE_ID: DEVICE}, values, frames)
    assert result["current_values"] == {raw_key: data}
    assert result["can_bus"]["can1"]["frames"] == frames


def test_keys_that_read_the_same_once_redacted_keep_their_values():
    data = {
        f"event.{DEVICE}.last": "one",
        f"event.{DEVICE.lower()}.last": "two",
        f"event.{DEVICE.title()}.last": "three",
    }
    assert _download({CONF_DEVICE_ID: DEVICE}, data)["current_values"] == {
        f"event.{REDACTED}.last": "one",
        f"event.{REDACTED}.last (2)": "two",
        f"event.{REDACTED}.last (3)": "three",
    }
