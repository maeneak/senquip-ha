"""Signals added from the 30 Nov engines-running capture, and the not-available fix.

Frames are verbatim from the boat: Cummins QSB4.5 gensets on CAN1, MAN D2862
on CAN2.
"""

from dataclasses import replace
from pathlib import Path

from custom_components.senquip.can_profiles.loader import discover_profiles
from custom_components.senquip.can_protocols.j1939.database import SPN_DATABASE
from custom_components.senquip.can_protocols.j1939.decoder import J1939Decoder
from custom_components.senquip.can_protocols.registry import get_can_protocol

J1939 = get_can_protocol("j1939")
BASE, _ = J1939.build_decoder([])
PROFILES = discover_profiles(Path("custom_components/senquip/can_profiles"))
MAN, _ = J1939.build_decoder([PROFILES["man_d2862.json"]])

EOI = 0x0CFD9200
SHUTDN = 0x18FEE400
OI = 0x18FEFF00
DM53 = 0x18FCD100
TP_CM = 0x1CECFF00
TC5 = 0x18FE9700
LFE1 = 0x18FEF200

STBD_GENSET_DM53 = "03FF0D0E0203FFFF"  # SPN 3597 FMI 2 OC 3 (Cummins 1117)
PORT_GENSET_DM53 = "03FF00000000FFFF"


def _runtime(frames, selected, port="can1", decoder=BASE):
    frames = [{"id": can_id, "data": data} for can_id, data in frames]
    values, _, valid = J1939.decode_runtime(frames, port, set(selected), decoder)
    return values, J1939.describe_frames(frames, port, decoder), valid


# --- J1939 not-available ranges -------------------------------------------


def test_two_byte_values_above_valid_range_are_not_available():
    spn = SPN_DATABASE[177]  # 16-bit temperature, bytes 5-6
    for raw, expected in ((0xFAFF, 0xFAFF * 0.03125 - 273), (0xFB00, None), (0xFE00, None), (0xFF00, None)):
        data = bytes([0xFF] * 4) + raw.to_bytes(2, "little") + b"\xff\xff"
        value = J1939Decoder.decode_spn(spn, data)
        assert value == (round(expected, 4) if expected is not None else None), hex(raw)


def test_four_byte_values_above_valid_range_are_not_available():
    hours = SPN_DATABASE[247]
    start = hours.start_byte - 1
    for raw, available in ((0xFAFFFFFF, True), (0xFB000000, False), (0xFF000000, False)):
        data = bytearray(b"\xff" * 8)
        data[start : start + 4] = raw.to_bytes(4, "little")
        assert (J1939Decoder.decode_spn(hours, bytes(data)) is not None) is available


def test_single_byte_values_keep_full_range():
    # Source addresses 251-253 are valid, so 8-bit values are not range-limited
    spn = replace(SPN_DATABASE[1483])
    data = bytearray(b"\xff" * 8)
    data[spn.start_byte - 1] = 0xFB
    assert J1939Decoder.decode_spn(spn, bytes(data)) == 251


def test_man_tc5_after_turbo_2_not_available():
    decoded = MAN.decode_frame(TC5, "6D9600FFFFFFFFFF")
    assert decoded[1184] == round(0x966D * 0.03125 - 273, 4)
    assert decoded[1185] is None  # raw 0xFF00, was shown as 1767 deg C


def test_genset_instantaneous_fuel_economy_reserved_value_not_available():
    # Starboard genset (stopped) sends 0xFB00 for SPN 184, was shown as 125.5 km/L
    data = bytearray(b"\x00" * 8)
    data[2:4] = (0xFB00).to_bytes(2, "little")
    assert BASE.decode_frame(LFE1, bytes(data).hex())[184] is None


# --- New Cummins PGNs ------------------------------------------------------


def test_eoi_engine_operating_state():
    assert BASE.decode_frame(EOI, "F40100FFFFFFFFFF") == {3543: "Running"}  # port genset
    assert BASE.decode_frame(EOI, "F00100FFFFFFFFFF") == {3543: "Engine Stopped"}  # stbd genset
    assert BASE.decode_frame(EOI, "F50100FFFFFFFFFF") == {3543: "Cool-Down"}


def test_shutdown_engine_protection_flags():
    assert BASE.decode_frame(SHUTDN, "FF3FFFFF007FFFFF") == {1110: "No", 1109: "No"}
    assert BASE.decode_frame(SHUTDN, "FF3FFFFF017FFFFF")[1110] == "Yes"
    assert BASE.decode_frame(SHUTDN, "FF3FFFFF047FFFFF")[1109] == "Yes"
    assert BASE.decode_frame(SHUTDN, "FF3FFFFFFF7FFFFF") == {1110: None, 1109: None}


def test_water_in_fuel_indicator():
    assert BASE.decode_frame(OI, "FCC0FFFFFFFFFFFF") == {97: "No"}
    assert BASE.decode_frame(OI, "FDC0FFFFFFFFFFFF") == {97: "Yes"}


def test_new_spns_are_enums_in_home_assistant():
    meta = J1939.resolve_signal_meta("can.can1.j1939.spn3543", BASE)
    assert meta.name == "Engine Operating State (EOI)"
    assert "Running" in meta.options
    assert J1939.resolve_signal_meta("can.can1.j1939.spn97", BASE).options == ["No", "Yes"]


# --- DM53 active service-only DTCs -----------------------------------------


def test_dm53_is_discovered_instead_of_a_raw_pgn():
    signals = {
        s.key: s
        for s in J1939.discover_signals([{"id": DM53, "data": STBD_GENSET_DM53}], "can1", BASE)
    }
    assert "can.can1.j1939.raw.64721" not in signals
    fault = signals["can.can1.j1939.dm53.active_fault"]
    assert fault.name == "Service-Only Fault"
    assert fault.sample_value.startswith("SPN 3597:")
    assert "FMI 2" in fault.sample_value
    assert signals["can.can1.j1939.dm53.active_fault_count"].sample_value == 1


def test_dm53_not_offered_without_a_dm53_frame():
    signals = J1939.discover_signals([{"id": EOI, "data": "F40100FFFFFFFFFF"}], "can1", BASE)
    assert not any(".dm53." in s.key for s in signals)


DM53_KEYS = ["can.can1.j1939.dm53.active_fault", "can.can1.j1939.dm53.active_fault_count"]


def _fresh():
    return J1939.build_decoder([])[0]


def test_dm53_runtime_values():
    keys = DM53_KEYS
    decoder = _fresh()
    values, diagnostics, valid = _runtime([(DM53, STBD_GENSET_DM53)], keys, decoder=decoder)
    assert valid
    assert values[keys[0]].startswith("SPN 3597:")
    assert values[keys[1]] == 1
    assert diagnostics[0]["known"] is True
    assert diagnostics[0]["dm53"]["occurrence_count"] == 3

    values, _, _ = _runtime([(DM53, PORT_GENSET_DM53)], keys, decoder=decoder)
    assert values == {keys[0]: "No Active Fault", keys[1]: 0}

    # No DM53 in the payload: values are left as they were
    values, _, _ = _runtime([(EOI, "F40100FFFFFFFFFF")], keys, decoder=decoder)
    assert values == {}


def test_dm53_fault_ages_out_when_ecu_stops_sending():
    decoder = _fresh()
    values, _, _ = _runtime([(DM53, STBD_GENSET_DM53)], DM53_KEYS, decoder=decoder)
    assert values[DM53_KEYS[1]] == 1
    for _ in range(5):  # tolerated misses
        values, _, _ = _runtime([(EOI, "F00100FFFFFFFFFF")], DM53_KEYS, decoder=decoder)
        assert values == {}
    values, _, _ = _runtime([(EOI, "F00100FFFFFFFFFF")], DM53_KEYS, decoder=decoder)
    assert values == {DM53_KEYS[0]: "No DM53 Received"}


def test_dm53_tracker_reset_with_runtime_state():
    decoder = _fresh()
    _runtime([(DM53, STBD_GENSET_DM53)], DM53_KEYS, decoder=decoder)
    J1939.reset_runtime_state(decoder)
    assert decoder.dm53_tracker.update({}) == ([], False)


def test_dm53_discovery_counts_one_report_per_source():
    frames = [
        {"id": DM53, "data": STBD_GENSET_DM53},  # 1 DTC, SA 0x00
        {"id": TP_CM, "data": "200E0002FFD1FC00"},  # BAM: 3 DTCs, SA 0x00
    ]
    signals = {s.key: s for s in J1939.discover_signals(frames, "can1", _fresh())}
    assert signals["can.can1.j1939.dm53.active_fault_count"].sample_value == 3


def test_dm53_multi_packet_is_counted():
    # BAM: 14 bytes = 2 lamp bytes + 3 DTCs, announcing PGN 64721 (0x00FCD1)
    bam = "200E0002FFD1FC00"
    keys = ["can.can1.j1939.dm53.active_fault", "can.can1.j1939.dm53.active_fault_count"]
    values, _, _ = _runtime([(TP_CM, bam)], keys, decoder=_fresh())
    assert values == {keys[0]: "3 Active Faults (details not decoded)", keys[1]: 3}
    # A DM53 BAM is not a DM1
    assert J1939Decoder.decode_dm1_bam(bytes.fromhex(bam)) is None


def test_dm1_and_dm53_raw_keys_never_decodable():
    # Selected as raw before 0.9.0; never published raw, so Configure drops them
    assert not J1939.is_signal_decodable("can.can1.j1939.raw.64721", BASE)
    assert not J1939.is_signal_decodable("can.can1.j1939.raw.65226", BASE)
    assert J1939.is_signal_decodable("can.can1.j1939.raw.64966", BASE)


def test_newly_decoded_pgns_raw_keys_no_longer_decodable():
    for pgn in (64914, 65252, 65279):
        assert not J1939.is_signal_decodable(f"can.can1.j1939.raw.{pgn}", BASE)


def test_dm53_keys_decodable_and_named():
    assert J1939.is_signal_decodable("can.can1.j1939.dm53.active_fault", BASE)
    assert J1939.is_signal_decodable("can.can1.j1939.dm53.active_fault_count", BASE)
    assert not J1939.is_signal_decodable("can.can1.j1939.dm53.red_stop", BASE)
    assert J1939.resolve_signal_meta("can.can1.j1939.dm53.active_fault", BASE).name == "Service-Only Fault"


# --- Discovery tidy-ups ----------------------------------------------------


def test_raw_pgn_from_several_sources_offered_once_with_data_sample():
    frames = [
        {"id": 0x18E0FF00, "data": "FFFFFFFFFFFFFFFF"},  # CM1 from 0x00, no data
        {"id": 0x18E0002B, "data": "FFFFFFFFFFF0FFFF"},  # CM1 from 0x2B
    ]
    raw = [s for s in J1939.discover_signals(frames, "can1", BASE) if ".raw." in s.key]
    assert [s.key for s in raw] == ["can.can1.j1939.raw.57344"]
    assert raw[0].sample_value == "FFFFFFFFFFF0FFFF"


def test_network_frames_named():
    frames = [
        {"id": 0x1CECFF00, "data": "20220005FFE3FE00"},  # TP.CM BAM for EC1
        {"id": 0x18EAFF2B, "data": "8CFE00"},  # Request
    ]
    names = {s.key: s.name for s in J1939.discover_signals(frames, "can1", BASE) if ".raw." in s.key}
    assert names["can.can1.j1939.raw.60416"] == "Transport Protocol Connection (TP.CM), PGN 60416 (network frame)"
    assert names["can.can1.j1939.raw.59904"] == "Request, PGN 59904 (network frame)"


def test_service_only_fault_named():
    values, _, _ = _runtime([(DM53, STBD_GENSET_DM53)], ["can.can1.j1939.dm53.active_fault"], decoder=_fresh())
    assert values["can.can1.j1939.dm53.active_fault"] == (
        "SPN 3597: ECU Power Output Supply Voltage #1 (FMI 2: Data Erratic/Incorrect)"
    )


def test_hacs_minimum_supports_config_flow_sections():
    import json

    minimum = json.loads(Path("hacs.json").read_text(encoding="utf-8"))["homeassistant"]
    assert tuple(int(part) for part in minimum.split(".")[:2]) >= (2024, 8)


def test_spn_sample_taken_from_a_source_with_a_value():
    frames = [
        {"id": 0x18FEEE00, "data": "7BFFFFFFFFFFFFFF"},  # ET1 SA 0x00: oil temp N/A
        {"id": 0x18FEEE01, "data": "7BFFC026FFFFFFFF"},  # ET1 SA 0x01: oil temp set
    ]
    signals = {s.key: s for s in J1939.discover_signals(frames, "can2", MAN)}
    oil = signals["can.can2.j1939.spn175"]
    assert oil.sample_value is not None
    assert oil.default_selected is True


def test_profile_fault_name_beats_built_in_name():
    from custom_components.senquip.can_protocols.j1939.decoder import FAULT_SPN_NAMES

    assert 3597 in FAULT_SPN_NAMES
    text = BASE.get_fault_description(3597, 2, {3597: "Cummins 1117"})
    assert text.startswith("SPN 3597: Cummins 1117")


def test_raw_value_prefers_source_with_data():
    frames = [(0x18E0002B, "FFFFFFFFFFF0FFFF"), (0x18E0FF00, "FFFFFFFFFFFFFFFF")]
    values, _, _ = _runtime(frames, ["can.can1.j1939.raw.57344"])
    assert values["can.can1.j1939.raw.57344"] == "FFFFFFFFFFF0FFFF"


def test_dm53_bam_frame_counted_as_known_in_diagnostics():
    _, diagnostics, _ = _runtime([(TP_CM, "200E0002FFD1FC00")], [], decoder=_fresh())
    assert diagnostics[0]["known"] is True


def test_truncated_sample_never_counts_as_all_ff():
    from custom_components.senquip.can_protocols.base import is_all_ff_sample

    assert is_all_ff_sample("FFFFFFFFFFFFFFFF")
    assert not is_all_ff_sample("FFFFFFFFFFFFFFFF...")
    assert not is_all_ff_sample("FF04FFFFFFFFFFFF")
    assert not is_all_ff_sample(None)


def test_dm1_bam_frame_counted_as_known_in_diagnostics():
    # BAM announcing a 2-DTC DM1 (PGN 65226 = 0x00FECA)
    _, diagnostics, _ = _runtime([(TP_CM, "200A0002FFCAFE00")], [], decoder=_fresh())
    assert diagnostics[0]["known"] is True
