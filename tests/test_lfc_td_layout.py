"""LFC (PGN 65257) and TD (PGN 65254) decoded to the J1939-71 layout.

Up to 0.11.1 the built-in tables had trip and total fuel, and day and month,
the wrong way round. Frames are verbatim from the boat: the MAN engines send
different trip and total figures, the Cummins gensets the same figure twice.
"""

from pathlib import Path

from custom_components.senquip.can_profiles.loader import discover_profiles
from custom_components.senquip.can_protocols.registry import get_can_protocol

J1939 = get_can_protocol("j1939")
BASE, _ = J1939.build_decoder([])
PROFILES = discover_profiles(
    Path(__file__).resolve().parent.parent / "custom_components" / "senquip" / "can_profiles"
)
MAN, _ = J1939.build_decoder([PROFILES["man_d2862.json"]])

LFC = 0x18FEE900
TD = 0x18FEE600
MAN_LFC = "89040000B15C0700"  # trip 580.5 L, total 241240.5 L
GENSET_LFC = "A89D0000A89D0000"  # 20180 L in both
MAN_TD = "98310F0C1C297D7D"  # captured 7 December 2026


def test_trip_fuel_comes_first():
    assert BASE.decode_frame(LFC, MAN_LFC) == {182: 580.5, 250: 241240.5}


def test_genset_fuel_figures_do_not_change():
    assert BASE.decode_frame(LFC, GENSET_LFC) == {182: 20180.0, 250: 20180.0}


def test_month_comes_before_day():
    decoded = BASE.decode_frame(TD, MAN_TD)
    assert decoded[963] == 12
    assert decoded[962] == 7
    assert decoded[964] == 2026


def test_built_in_tables_now_agree_with_the_man_profile():
    for can_id, data in ((LFC, MAN_LFC), (TD, MAN_TD)):
        base = BASE.decode_frame(can_id, data)
        man = MAN.decode_frame(can_id, data)
        assert {spn: base[spn] for spn in man} == man


def test_fuel_signals_keep_their_names():
    assert J1939.resolve_signal_meta("can.can1.j1939.spn250", BASE).name == (
        "Engine Total Fuel Used (LFC)"
    )
    assert J1939.resolve_signal_meta("can.can1.j1939.spn182", BASE).name == "Engine Trip Fuel (LFC)"
