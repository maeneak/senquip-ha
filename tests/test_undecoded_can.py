"""Undecoded J1939 data found in recorded frames, reported in diagnostics."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from custom_components.senquip import SenquipDataCoordinator
from custom_components.senquip.can_catalogue import CANFrameCatalogue
from custom_components.senquip.can_profiles.loader import discover_profiles
from custom_components.senquip.can_protocols.j1939.undecoded import (
    describe_bits,
    pgn_category,
    undecoded_report,
)
from custom_components.senquip.can_protocols.registry import get_can_protocol
from custom_components.senquip.const import (
    CONF_DEVICE_ID,
    CONF_PORT_CONFIGS,
    CONF_SELECTED_SIGNALS,
    PortConfig,
    build_default_port_configs,
    serialize_port_configs,
)
from custom_components.senquip.diagnostics import _can_frame_history
from tests.ha_stubs import ConfigEntry

MAN = "man_d2862.json"
PROFILES = discover_profiles(Path("custom_components/senquip/can_profiles"))
J1939 = get_can_protocol("j1939")
T0 = datetime(2026, 11, 20, 8, 0, tzinfo=timezone.utc)

EEC1 = {"id": 0x0CF00400, "data": "F07D7D702EFFFFFF"}  # every uncovered bit is 1
EEC1_GAPS = {"id": 0x0CF00400, "data": "307D7D702EFF0FFF"}  # byte 1 bits 5-8 = 3, byte 7 bits 5-8 = 0
GEARBOX = {"id": 0x18FF1C00, "data": "C1FFFFFFFFFFFFFF"}  # MAN proprietary B, PGN 65308
PROP_A = {"id": 0x18EF0027, "data": "0102030405060708"}  # proprietary A from SA 0x27
UNKNOWN_STD = {"id": 0x18FEDF00, "data": "7D2040FFFFFFFFFF"}  # PGN 65247, not in the database
UNKNOWN_STD_SA1 = {"id": 0x18FEDF01, "data": "FFFF41FFFFFFFF00"}
TP_CM = {"id": 0x1CECFF00, "data": "200E0002FFCAFE00"}
DM1 = {"id": 0x18FECA00, "data": "C0FF00000000FFFF"}


def _report(frames, profiles=(), seen=None):
    decoder, _ = J1939.build_decoder(list(profiles))
    return undecoded_report(frames, seen or {}, decoder)


@pytest.mark.parametrize(
    "pgn, category",
    [
        (65247, "standard"),
        (61444, "standard"),
        (0xEF00, "proprietary_a"),
        (0xFF00, "proprietary_b"),
        (65308, "proprietary_b"),
        (0x1EF00, "data_page_1"),
        (0x1FFFF, "data_page_1"),
        (127488, "data_page_1"),  # NMEA 2000 Engine Parameters, Rapid
        (60416, "network"),
        (60928, "network"),
        (65240, "network"),  # Commanded Address
        (51456, "network"),  # Request2
        (51712, "network"),  # Transfer
        (50944, "network"),  # ETP.DT
        (51200, "network"),  # ETP.CM
    ],
)
def test_pgn_category(pgn, category):
    assert pgn_category(pgn) == category


@pytest.mark.parametrize(
    "first, last, text",
    [
        (32, 39, "byte 5"),
        (32, 47, "bytes 5-6"),
        (4, 7, "byte 1 bits 5-8"),
        (10, 10, "byte 2 bit 3"),
        (6, 9, "byte 1 bit 7 to byte 2 bit 2"),
    ],
)
def test_describe_bits(first, last, text):
    assert describe_bits(first, last) == text


class TestUnknownPGNs:
    def test_standard_and_proprietary_split_network_and_dm_left_out(self):
        report = _report([UNKNOWN_STD, GEARBOX, PROP_A, TP_CM, DM1, EEC1])
        assert [item["pgn"] for item in report["unknown_standard_pgns"]] == [65247]
        proprietary = report["unknown_proprietary_pgns"]
        # Proprietary B before proprietary A
        assert [(item["pgn"], item["category"]) for item in proprietary] == [
            (65308, "proprietary_b"),
            (61184, "proprietary_a"),
        ]
        assert proprietary[1]["sources"] == ["0x27"]
        assert report["undecoded_bits_in_known_pgns"] == []

    def test_sources_merged_with_data_bytes_and_latest_time(self):
        seen = {UNKNOWN_STD["id"]: T0, UNKNOWN_STD_SA1["id"]: T0 + timedelta(hours=3)}
        [item] = _report([UNKNOWN_STD, UNKNOWN_STD_SA1], seen=seen)["unknown_standard_pgns"]
        assert item["pgn_hex"] == "0xFEDF"
        assert item["sources"] == ["0x00", "0x01"]
        assert item["samples"] == {"0x00": UNKNOWN_STD["data"], "0x01": UNKNOWN_STD_SA1["data"]}
        assert item["data_bytes"] == [1, 2, 3, 8]
        assert item["last_seen"] == (T0 + timedelta(hours=3)).isoformat()

    def test_all_not_available_frame_listed_without_data_bytes(self):
        [item] = _report([{"id": 0x18FEDF00, "data": "FFFFFFFFFFFFFFFF"}])["unknown_standard_pgns"]
        assert item["data_bytes"] == []

    def test_profile_that_decodes_the_pgn_removes_it(self):
        assert _report([GEARBOX])["unknown_proprietary_pgns"]
        assert _report([GEARBOX], [PROFILES[MAN]])["unknown_proprietary_pgns"] == []

    def test_malformed_frames_skipped(self):
        report = _report([{"id": 1, "data": "ZZ"}, {"id": "x", "data": "00"}, {"data": "00"}])
        assert report == {
            "unknown_standard_pgns": [],
            "unknown_proprietary_pgns": [],
            "undecoded_bits_in_known_pgns": [],
            "not_j1939": [],
        }


class TestUndecodedBits:
    def test_uncovered_bits_with_data_reported_per_field(self):
        [item] = _report([EEC1_GAPS], seen={EEC1_GAPS["id"]: T0})["undecoded_bits_in_known_pgns"]
        assert (item["pgn"], item["acronym"]) == (61444, "EEC1")
        assert item["fields"] == [
            {"bits": "byte 1 bits 5-8", "bit_length": 4, "raw_values": {"0x00": 3}},
            {"bits": "byte 7 bits 5-8", "bit_length": 4, "raw_values": {"0x00": 0}},
        ]
        assert item["samples"] == {"0x00": EEC1_GAPS["data"]}
        assert item["last_seen"] == T0.isoformat()

    def test_uncovered_bits_all_ones_are_not_data(self):
        assert _report([EEC1])["undecoded_bits_in_known_pgns"] == []

    def test_only_sources_with_data_in_a_gap_are_listed(self):
        other = {"id": 0x0CF00401, "data": EEC1["data"]}
        [item] = _report([EEC1_GAPS, other])["undecoded_bits_in_known_pgns"]
        assert item["sources"] == ["0x00"]

    def test_whole_uncovered_byte(self):
        lfe1 = {"id": 0x18FEF200, "data": "0102030405060700"}
        [item] = _report([lfe1])["undecoded_bits_in_known_pgns"]
        assert item["fields"] == [{"bits": "byte 8", "bit_length": 8, "raw_values": {"0x00": 0}}]


def test_raw_protocols_report_nothing():
    nmea = get_can_protocol("nmea2000")
    assert nmea.describe_undecoded([UNKNOWN_STD], {}, None) is None


# ---------------------------------------------------------------------------
# Coordinator and diagnostics
# ---------------------------------------------------------------------------


def _coordinator(configs: dict[str, PortConfig]) -> SenquipDataCoordinator:
    entry = ConfigEntry(
        data={
            CONF_DEVICE_ID: "HE8EV12LF",
            CONF_SELECTED_SIGNALS: [],
            CONF_PORT_CONFIGS: serialize_port_configs(configs),
        }
    )
    coordinator = SenquipDataCoordinator(MagicMock(), entry, PROFILES)
    return coordinator


def test_set_up_port_uses_its_profiles():
    configs = build_default_port_configs({"can2": True})
    configs["can2"] = PortConfig(family="can", active=True, protocol="j1939", profiles=(MAN,))
    coordinator = _coordinator(configs)
    coordinator.can_catalogue.record("can2", [GEARBOX, UNKNOWN_STD], T0)
    report = coordinator.describe_undecoded_can("can2")
    assert report["protocol"] == "j1939" and report["port_set_up"] is True
    assert report["unknown_proprietary_pgns"] == []  # MAN profile decodes 65308
    assert [item["pgn"] for item in report["unknown_standard_pgns"]] == [65247]


def test_port_not_set_up_uses_remembered_protocol_and_profiles():
    configs = build_default_port_configs({})
    configs["can2"] = PortConfig(family="can", active=False, protocol="j1939", profiles=(MAN,))
    coordinator = _coordinator(configs)
    coordinator.can_catalogue.record("can2", [GEARBOX], T0)
    report = coordinator.describe_undecoded_can("can2")
    assert report["port_set_up"] is False
    assert report["unknown_proprietary_pgns"] == []

    configs["can2"] = PortConfig(family="can", active=False, protocol="j1939", profiles=())
    coordinator = _coordinator(configs)
    coordinator.can_catalogue.record("can2", [GEARBOX], T0)
    assert coordinator.describe_undecoded_can("can2")["unknown_proprietary_pgns"]


def test_no_report_for_raw_protocol_or_without_frames():
    configs = build_default_port_configs({"can1": True})
    configs["can1"] = PortConfig(family="can", active=True, protocol="nmea2000", profiles=())
    coordinator = _coordinator(configs)
    assert coordinator.describe_undecoded_can("can1") is None
    coordinator.can_catalogue.record("can1", [UNKNOWN_STD], T0)
    assert coordinator.describe_undecoded_can("can1") is None


def test_diagnostics_attach_report_and_survive_errors():
    coordinator = _coordinator(build_default_port_configs({"can1": True}))
    coordinator.can_catalogue.record("can1", [UNKNOWN_STD, EEC1_GAPS], T0)
    history = _can_frame_history(coordinator)
    assert history["can1"]["frames"] == 2
    undecoded = history["can1"]["undecoded"]
    assert undecoded["unknown_standard_pgns"][0]["pgn"] == 65247
    assert undecoded["undecoded_bits_in_known_pgns"][0]["acronym"] == "EEC1"

    failing = SimpleNamespace(
        can_catalogue=coordinator.can_catalogue,
        describe_undecoded_can=MagicMock(side_effect=RuntimeError("boom")),
    )
    assert _can_frame_history(failing) == {"can1": {"frames": 2, "last_seen": T0.isoformat()}}


# ---------------------------------------------------------------------------
# Review follow-ups
# ---------------------------------------------------------------------------


def test_newest_frame_per_source_is_the_sample():
    """Two CAN IDs, one PGN and source: the newest frame alone is reported."""
    newest = {"id": 0x18FEDF00, "data": "00112233445566FF"}
    older = {"id": 0x0CFEDF00, "data": "FFFFFFFFFFFFFF00"}
    seen = {newest["id"]: T0 + timedelta(hours=2), older["id"]: T0}
    for frames in ([newest, older], [older, newest]):
        [item] = _report(frames, seen=seen)["unknown_standard_pgns"]
        assert item["samples"] == {"0x00": newest["data"]}
        assert item["data_bytes"] == [1, 2, 3, 4, 5, 6, 7]  # not the older frame's byte 8
        assert item["last_seen"] == (T0 + timedelta(hours=2)).isoformat()


def test_newest_frame_per_source_decides_gaps():
    older_gap = {"id": 0x08F00400, "data": EEC1_GAPS["data"]}  # EEC1, priority 2
    seen = {EEC1["id"]: T0 + timedelta(hours=2), older_gap["id"]: T0}
    # The newest EEC1 from SA 0x00 has no data in its gaps: nothing to report
    assert _report([older_gap, EEC1], seen=seen)["undecoded_bits_in_known_pgns"] == []
    seen = {EEC1["id"]: T0, older_gap["id"]: T0 + timedelta(hours=2)}
    [item] = _report([EEC1, older_gap], seen=seen)["undecoded_bits_in_known_pgns"]
    assert item["fields"][0]["raw_values"] == {"0x00": 3}


def test_non_j1939_traffic_is_kept_apart():
    nmea = {"id": 0x09F20000, "data": "00E02E7DFFFFFFFF"}  # PGN 127488 (data page 1)
    canopen = {"id": 0x181, "data": "0102"}  # 11-bit ID
    report = _report([nmea, canopen, UNKNOWN_STD], seen={canopen["id"]: T0})
    assert [item["pgn"] for item in report["unknown_standard_pgns"]] == [65247]
    assert report["unknown_proprietary_pgns"] == []
    first, second = report["not_j1939"]
    assert (first["pgn"], first["category"]) == (127488, "data_page_1")
    assert second == {
        "can_id_hex": "0x181",
        "category": "11_bit_id",
        "sample": "0102",
        "last_seen": T0.isoformat(),
    }


def test_new_network_pgns_left_out():
    commanded_address = {"id": 0x18FED8FE, "data": "0102030405060708"}
    report = _report([commanded_address])
    assert report["unknown_standard_pgns"] == []
