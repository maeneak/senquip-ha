"""Tests for generic CAN profile loading and J1939 overlay parsing."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from custom_components.senquip.can_profiles.loader import discover_profiles
from custom_components.senquip.can_protocols.j1939.database import PGN_DATABASE, SPN_DATABASE
from custom_components.senquip.can_protocols.j1939.overlay import (
    merge_j1939_databases,
    parse_j1939_profile,
)


def _write_json(path: Path, payload: dict) -> None:
    path.write_text(json.dumps(payload), encoding="utf-8")


class TestDiscoverProfiles:
    def test_empty_directory(self, tmp_path: Path):
        assert discover_profiles(tmp_path) == {}

    def test_single_profile(self, tmp_path: Path):
        _write_json(
            tmp_path / "test.json",
            {
                "name": "Test Profile",
                "base_protocol": "j1939",
                "protocol_data": {"j1939": {"pgns": {}, "spns": {}}},
            },
        )
        profiles = discover_profiles(tmp_path)
        assert profiles["test.json"].name == "Test Profile"
        assert profiles["test.json"].base_protocol == "j1939"

    def test_invalid_profile_is_skipped(self, tmp_path: Path):
        _write_json(tmp_path / "invalid.json", {"name": "Broken"})
        profiles = discover_profiles(tmp_path)
        assert profiles == {}


class TestJ1939Overlay:
    def test_parse_man_profile(self):
        repo_root = Path(__file__).resolve().parents[1]
        profile_path = (
            repo_root
            / "custom_components"
            / "senquip"
            / "can_profiles"
            / "man_d2862.json"
        )
        profiles = discover_profiles(profile_path.parent)
        profile = profiles["man_d2862.json"]

        pgn_db, _, dm1_config = parse_j1939_profile(profile)
        assert pgn_db[65271].spns == (167, 168)
        assert dm1_config is not None
        assert dm1_config.spn_encoding == "little_endian"

    def test_merge_overrides_base_database(self):
        repo_root = Path(__file__).resolve().parents[1]
        profile_path = (
            repo_root
            / "custom_components"
            / "senquip"
            / "can_profiles"
            / "man_d2862.json"
        )
        profiles = discover_profiles(profile_path.parent)
        profile = profiles["man_d2862.json"]

        merged_pgn, merged_spn, dm1_config, errors = merge_j1939_databases(
            PGN_DATABASE,
            SPN_DATABASE,
            [profile],
        )
        assert merged_pgn[65271].spns == (167, 168)
        assert 800001 in merged_spn
        assert dm1_config is not None
        assert errors == []

    def test_profile_with_states_mapping(self, tmp_path: Path):
        """Profile SPN with a states mapping is parsed correctly."""
        _write_json(
            tmp_path / "gearbox.json",
            {
                "name": "Gearbox Test",
                "base_protocol": "j1939",
                "protocol_data": {
                    "j1939": {
                        "pgns": {
                            "65308": {
                                "name": "Aux MAN Engine",
                                "acronym": "MAN_AUX",
                                "length": 8,
                                "spns": [800005],
                            }
                        },
                        "spns": {
                            "800005": {
                                "name": "Gearbox Status",
                                "pgn": 65308,
                                "start_byte": 1,
                                "start_bit": 1,
                                "bit_length": 6,
                                "resolution": 1,
                                "offset": 0,
                                "unit": "",
                                "states": {
                                    "1": "Neutral",
                                    "4": "Forward",
                                    "16": "Reverse",
                                },
                            }
                        },
                    }
                },
            },
        )
        profiles = discover_profiles(tmp_path)
        pgn_db, spn_db, _ = parse_j1939_profile(profiles["gearbox.json"])
        assert 800005 in spn_db
        assert spn_db[800005].states == {1: "Neutral", 4: "Forward", 16: "Reverse"}

    def test_man_profile_gearbox_spn(self):
        """Real MAN profile includes gearbox SPN 800005 with states."""
        repo_root = Path(__file__).resolve().parents[1]
        profile_path = (
            repo_root / "custom_components" / "senquip" / "can_profiles" / "man_d2862.json"
        )
        profiles = discover_profiles(profile_path.parent)
        _, spn_db, _ = parse_j1939_profile(profiles["man_d2862.json"])
        assert 800005 in spn_db
        assert spn_db[800005].states is not None
        assert spn_db[800005].states[4] == "Forward"

    def test_cross_reference_validation_raises(self, tmp_path: Path):
        _write_json(
            tmp_path / "bad.json",
            {
                "name": "Bad",
                "base_protocol": "j1939",
                "protocol_data": {
                    "j1939": {
                        "pgns": {
                            "100": {
                                "name": "Test PGN",
                                "acronym": "TP",
                                "length": 8,
                                "spns": [1],
                            }
                        },
                        "spns": {},
                    }
                },
            },
        )
        profiles = discover_profiles(tmp_path)
        with pytest.raises(ValueError):
            parse_j1939_profile(profiles["bad.json"])


def _profile_with(tmp_path: Path, *, pgn: dict | None = None, spn: dict | None = None):
    """A profile with one message and one signal, changed as the test asks."""
    _write_json(
        tmp_path / "maker.json",
        {
            "name": "Maker",
            "base_protocol": "j1939",
            "protocol_data": {
                "j1939": {
                    "pgns": {
                        "65300": {
                            "name": "Maker 1",
                            "acronym": "MAKER1",
                            "length": 8,
                            "spns": [800009],
                            **(pgn or {}),
                        }
                    },
                    "spns": {
                        "800009": {
                            "name": "Gear Oil Pressure",
                            "pgn": 65300,
                            "start_byte": 1,
                            "start_bit": 1,
                            "bit_length": 8,
                            "resolution": 0.1,
                            "offset": 0,
                            "unit": "bar",
                            **(spn or {}),
                        }
                    },
                }
            },
        },
    )
    return discover_profiles(tmp_path)["maker.json"]


class TestNumbersOfAProfile:
    """Python takes true as 1 and reads NaN from a JSON file. Neither is a number here."""

    def test_the_profile_is_read_as_it_stands(self, tmp_path: Path):
        _, spn_db, _ = parse_j1939_profile(_profile_with(tmp_path))
        assert (spn_db[800009].resolution, spn_db[800009].offset) == (0.1, 0)

    @pytest.mark.parametrize("field", ["resolution", "offset", "min_value", "max_value"])
    @pytest.mark.parametrize("value", [True, False, float("nan"), float("inf"), "0.1"])
    def test_a_value_that_is_not_a_number_is_refused(self, tmp_path: Path, field, value):
        profile = _profile_with(tmp_path, spn={field: value})
        with pytest.raises(ValueError, match=f"SPN '{field}' must be a number"):
            parse_j1939_profile(profile)

    @pytest.mark.parametrize("field", ["pgn", "start_byte", "start_bit", "bit_length"])
    @pytest.mark.parametrize("value", [True, False, 1.5, "1"])
    def test_a_position_that_is_not_a_whole_number_is_refused(self, tmp_path: Path, field, value):
        profile = _profile_with(tmp_path, spn={field: value})
        with pytest.raises(ValueError, match=f"SPN '{field}' must be an integer"):
            parse_j1939_profile(profile)

    @pytest.mark.parametrize("value", [True, 8.0, "8"])
    def test_a_length_that_is_not_a_whole_number_is_refused(self, tmp_path: Path, value):
        profile = _profile_with(tmp_path, pgn={"length": value})
        with pytest.raises(ValueError, match="PGN 'length' must be an integer"):
            parse_j1939_profile(profile)

    def test_a_signal_listed_as_true_is_refused(self, tmp_path: Path):
        profile = _profile_with(tmp_path, pgn={"spns": [800009, True]})
        with pytest.raises(ValueError, match="PGN 'spns' entries must be integers"):
            parse_j1939_profile(profile)

    @pytest.mark.parametrize("field", ["min_value", "max_value"])
    def test_a_limit_may_be_left_out_or_empty(self, tmp_path: Path, field):
        _, spn_db, _ = parse_j1939_profile(_profile_with(tmp_path, spn={field: None}))
        assert getattr(spn_db[800009], field) is None

    def test_a_refused_profile_is_reported_and_the_built_in_table_is_used(self, tmp_path: Path):
        profile = _profile_with(tmp_path, spn={"offset": False})

        pgn_db, spn_db, _, errors = merge_j1939_databases(PGN_DATABASE, SPN_DATABASE, [profile])

        assert len(errors) == 1 and "SPN 'offset' must be a number" in errors[0]
        assert 800009 not in spn_db and 65300 not in pgn_db
