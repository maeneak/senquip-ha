"""Scaling and layout of the transmission and intake/exhaust signals.

The MAN frames are verbatim from the boat. Transmission oil pressure was
decoded at 4 kPa per bit, the engine oil pressure scale, where J1939 and the
MAN interface document give 16 kPa per bit: the gearbox read 4.6 bar where the
engine display showed about 16. The same frames now read about 18 bar.
"""

from pathlib import Path

from custom_components.senquip.can_profiles.loader import discover_profiles
from custom_components.senquip.can_protocols.j1939.database import SPN_DATABASE
from custom_components.senquip.can_protocols.j1939.decoder import J1939Decoder
from custom_components.senquip.can_protocols.registry import get_can_protocol

J1939 = get_can_protocol("j1939")
BASE, _ = J1939.build_decoder([])
PROFILES = discover_profiles(Path("custom_components/senquip/can_profiles"))
MAN, _ = J1939.build_decoder([PROFILES["man_d2862.json"]])

TF = 0x18FEF800
IC1 = 0x18FEF600

MAN_TF_CRUISING = "FFFFFF723A2AFFFF"  # 1845 rpm, in gear
MAN_TF_IDLE = "FFFFFF1E2022FFFF"  # byte 4 = 30, as seen at idle out of gear


def test_transmission_oil_pressure_is_16_kpa_per_bit():
    for decoder in (BASE, MAN):
        assert decoder.decode_frame(TF, MAN_TF_CRUISING)[127] == 0x72 * 16  # 1824 kPa, 18.24 bar
        assert decoder.decode_frame(TF, MAN_TF_IDLE)[127] == 30 * 16  # 480 kPa, 4.8 bar


def test_transmission_oil_pressure_covers_the_j1939_range():
    spn = SPN_DATABASE[127]
    assert (spn.min_value, spn.max_value) == (0, 4000)
    data = bytes.fromhex("FFFFFFFAFFFFFFFF")  # 250, the highest valid one-byte value
    assert J1939Decoder.decode_spn(spn, data) == 4000


def test_transmission_fluids_other_signals_are_unchanged():
    decoded = MAN.decode_frame(TF, MAN_TF_CRUISING)
    assert decoded[177] == round(0x2A3A * 0.03125 - 273, 4)  # 64.8125 deg C
    assert decoded[124] is None  # level and filter pressure are not sent
    assert decoded[126] is None


def test_particulate_trap_inlet_pressure_is_half_a_kpa_per_bit():
    # MAN calls this exhaust back pressure: 5 mbar per bit, 0 to 1.25 bar
    spn = SPN_DATABASE[81]
    assert (spn.min_value, spn.max_value) == (0, 125)
    decoded = BASE.decode_frame(IC1, "28544FFFFFFFFFFF")  # byte 1 = 40, made up
    assert decoded[81] == 20
    assert decoded[102] == 0x54 * 2  # boost pressure stays at 2 kPa per bit


def test_exhaust_gas_temperature_is_in_bytes_6_and_7():
    # Byte 5 is the air filter differential pressure, not part of the temperature
    spn = SPN_DATABASE[173]
    assert (spn.start_byte, spn.bit_length) == (6, 16)
    decoded = BASE.decode_frame(IC1, "FF107AFF14803EFF")  # bytes 6-7 = 0x3E80, made up
    assert decoded[173] == round(0x3E80 * 0.03125 - 273, 4)  # 227 deg C


def test_exhaust_gas_temperature_not_sent_by_the_boat_engines():
    for decoder, frame in ((MAN, "00544FFFFFFFFFFF"), (BASE, "FF0F79FFFFFFFFFF")):
        assert decoder.decode_frame(IC1, frame)[173] is None
