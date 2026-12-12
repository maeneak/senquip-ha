"""What the entities are called.

A J1939 signal was called by its name and the acronym of its message
("Engine Speed (EEC1)"). The acronym is now left out unless two signals
would have one name. The sensors that the integration names itself are
named through translation keys, and their icons are in icons.json.
"""

from __future__ import annotations

import json
import re
from dataclasses import fields
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from custom_components.senquip.binary_sensor import (
    SenquipCANPortConnectivitySensor,
    SenquipCANRunningSensor,
    SenquipDeviceConnectivitySensor,
)
from custom_components.senquip.can_profiles.loader import discover_profiles
from custom_components.senquip.can_protocols.j1939 import protocol as j1939_protocol
from custom_components.senquip.can_protocols.j1939.database import (
    PGN_DATABASE,
    SPN_DATABASE,
    PGNDefinition,
    SPNDefinition,
)
from custom_components.senquip.can_protocols.j1939.decoder import J1939Decoder
from custom_components.senquip.can_protocols.registry import get_can_protocol
from custom_components.senquip.const import KNOWN_INTERNAL_SENSORS, SensorMeta
from custom_components.senquip.sensor import (
    SenquipDM1FaultHistorySensor,
    SenquipSensorEntity,
    _resolve_sensor_meta,
)

ROOT = Path(__file__).resolve().parents[1] / "custom_components" / "senquip"
J1939 = get_can_protocol("j1939")
EEC1 = {"id": 0x0CF00400, "data": "5FFFC8A83927F4FF"}  # 1845 rpm


def _texts() -> dict[str, dict[str, str]]:
    return json.loads((ROOT / "translations" / "en.json").read_text(encoding="utf-8"))["entity"]["sensor"]


def _icons() -> dict[str, dict[str, str]]:
    return json.loads((ROOT / "icons.json").read_text(encoding="utf-8"))["entity"]["sensor"]


# ── J1939 signals: the name, and the acronym only to tell two apart ─────


def _decoders() -> dict[str, J1939Decoder]:
    profiles = discover_profiles(ROOT / "can_profiles")
    decoders = {"built in": J1939.build_decoder([])[0]}
    for filename, profile in profiles.items():
        decoders[filename], errors = J1939.build_decoder([profile])
        assert not errors
    return decoders


@pytest.mark.parametrize("label", sorted(_decoders()))
def test_no_signal_of_the_bundled_tables_needs_its_acronym(label):
    decoder = _decoders()[label]
    decoded = [spn for spn in decoder._spn_db if decoder.is_spn_decoded(spn)]
    assert len(decoded) > 80

    names = [decoder.spn_display_name(spn) for spn in decoded]

    assert names == [decoder.get_spn_def(spn).name for spn in decoded]
    assert not [name for name in names if "(" in name]
    assert len({name.casefold() for name in names}) == len(names)


def test_a_signal_is_called_by_its_name():
    decoder, _ = J1939.build_decoder([])
    assert decoder.spn_display_name(190) == "Engine Speed"
    assert J1939.resolve_signal_meta("can.can1.j1939.spn190", decoder).name == "Engine Speed"
    assert decoder.spn_display_name(999999) is None
    assert J1939.resolve_signal_meta("can.can1.j1939.spn999999", decoder).name == "SPN 999999"


def _spn(number: int, name: str, pgn: int) -> SPNDefinition:
    return SPNDefinition(
        spn=number, name=name, pgn=pgn, start_byte=1, start_bit=1, bit_length=8,
        resolution=1, offset=0, unit="%",
    )


def _decoder_with(*spns: SPNDefinition, pgns: dict[int, tuple[str, tuple[int, ...]]]) -> J1939Decoder:
    """The built-in tables and these, as a profile adds them."""
    pgn_db = dict(PGN_DATABASE)
    for number, (acronym, carried) in pgns.items():
        pgn_db[number] = PGNDefinition(pgn=number, name=acronym, acronym=acronym, length=8, spns=carried)
    spn_db = {**SPN_DATABASE, **{spn.spn: spn for spn in spns}}
    return J1939Decoder(pgn_db, spn_db)


def test_two_signals_with_one_name_are_told_apart_by_their_message():
    """A profile defines a second engine speed, in a message of its own."""
    decoder = _decoder_with(
        _spn(800001, "Engine speed", 65300), pgns={65300: ("MAKER1", (800001,))}
    )

    # Whatever the case: Home Assistant makes one entity ID of both
    assert decoder.spn_display_name(190) == "Engine Speed (EEC1)"
    assert decoder.spn_display_name(800001) == "Engine speed (MAKER1)"
    assert J1939.resolve_signal_meta("can.can1.j1939.spn190", decoder).name == "Engine Speed (EEC1)"
    # Every other signal keeps its name alone
    assert decoder.spn_display_name(110) == decoder.get_spn_def(110).name
    assert "(" not in decoder.spn_display_name(110)


def test_two_signals_with_one_name_in_one_message_are_told_apart_by_number():
    decoder = _decoder_with(
        _spn(800001, "Oil Level", 65300),
        _spn(800002, "Oil Level", 65300),
        _spn(800003, "Oil Level", 65301),
        pgns={65300: ("MAKER1", (800001, 800002)), 65301: ("MAKER2", (800003,))},
    )

    assert decoder.spn_display_name(800001) == "Oil Level (SPN 800001)"
    assert decoder.spn_display_name(800002) == "Oil Level (SPN 800002)"
    assert decoder.spn_display_name(800003) == "Oil Level (MAKER2)"


def test_a_message_without_an_acronym_gives_the_number():
    decoder = _decoder_with(
        _spn(800001, "Engine Speed", 65300), pgns={65300: ("", (800001,))}
    )
    assert decoder.spn_display_name(800001) == "Engine Speed (SPN 800001)"
    assert decoder.spn_display_name(190) == "Engine Speed (EEC1)"


def test_a_signal_that_no_message_carries_takes_no_name_away():
    """Defined, but in no message: it can never be an entity."""
    decoder = _decoder_with(_spn(800001, "Engine Speed", 65300), pgns={})
    assert decoder.is_spn_decoded(800001) is False
    assert decoder.spn_display_name(190) == "Engine Speed"


def test_the_signal_list_shows_the_name_the_entity_gets():
    for decoder in (
        J1939.build_decoder([])[0],
        _decoder_with(_spn(800001, "Engine Speed", 65300), pgns={65300: ("MAKER1", (800001,))}),
    ):
        frames = [EEC1, {"id": 0x18FF1400, "data": "32FFFFFFFFFFFFFF"}]  # PGN 65300
        listed = {
            signal.key: signal.name
            for signal in J1939.discover_signals(frames, "can1", decoder)
            if ".spn" in signal.key
        }
        assert "can.can1.j1939.spn190" in listed
        assert listed == {key: J1939.resolve_signal_meta(key, decoder).name for key in listed}
    assert listed["can.can1.j1939.spn190"] == "Engine Speed (EEC1)"
    assert listed["can.can1.j1939.spn800001"] == "Engine Speed (MAKER1)"


# ── The sensors the integration names itself ────────────────────────────


def _keyed() -> dict[str, SensorMeta]:
    """Every sensor description that has a translation key, by that key."""
    coordinator = MagicMock()
    coordinator.get_can_runtime.return_value = (J1939, J1939.build_decoder([])[0])
    raw_coordinator = MagicMock()
    nmea = get_can_protocol("nmea2000")
    raw_coordinator.get_can_runtime.return_value = (nmea, nmea.build_decoder([])[0])
    metas = [
        *KNOWN_INTERNAL_SENSORS.values(),
        *j1939_protocol._DM1_META.values(),
        *j1939_protocol._DM53_META.values(),
        _resolve_sensor_meta("event.main.last", coordinator),
        _resolve_sensor_meta("can.can1.j1939.raw.65300", coordinator),
        _resolve_sensor_meta("can.can1.nmea2000.raw.127488", raw_coordinator),
    ]
    keyed = {meta.translation_key: meta for meta in metas}
    assert None not in keyed and len(keyed) == len(metas)
    return keyed


def test_every_keyed_sensor_has_the_name_the_flows_show():
    """The signal lists show ``SensorMeta.name``; the entity is named by the texts."""
    texts = _texts()
    for key, meta in _keyed().items():
        assert re.fullmatch(r"[a-z0-9_]+", key), key
        name = texts[key]["name"].format(**(meta.translation_placeholders or {}))
        assert name == meta.name, key


def test_the_texts_name_no_sensor_that_does_not_exist():
    assert set(_texts()) == {*_keyed(), "dm1_fault_history"}
    assert _texts()["dm1_fault_history"]["name"] == "DM1 Fault History"


def test_a_raw_frame_is_named_with_its_number():
    keyed = _keyed()
    assert keyed["j1939_raw_pgn"].name == "PGN 65300 (Raw)"
    assert keyed["j1939_raw_pgn"].translation_placeholders == {"pgn": "65300"}
    assert _texts()["j1939_raw_pgn"]["name"] == "PGN {pgn} (Raw)"
    assert keyed["raw_pgn"].name == "Raw PGN 127488"
    assert keyed["raw_pgn"].translation_placeholders == {"pgn": "127488"}


def test_every_known_payload_value_and_fault_field_is_keyed():
    assert {meta.translation_key for meta in KNOWN_INTERNAL_SENSORS.values()} == {
        f"internal_{key}" for key in KNOWN_INTERNAL_SENSORS
    }
    assert {meta.translation_key for meta in j1939_protocol._DM1_META.values()} == {
        f"dm1_{field}" for field in j1939_protocol._DM1_RUNTIME_FIELDS
    }
    assert {meta.translation_key for meta in j1939_protocol._DM53_META.values()} == {
        "dm53_active_fault",
        "dm53_active_fault_count",
    }


def test_a_signal_and_an_unknown_payload_value_have_no_key():
    """Their names come from the J1939 table, a profile or the payload."""
    coordinator = MagicMock()
    coordinator.get_can_runtime.return_value = (J1939, J1939.build_decoder([])[0])
    for key, name in (
        ("can.can1.j1939.spn190", "Engine Speed"),
        ("internal.main.tank_level", "Tank Level"),
        ("can.can1.j1939.dm1.not_a_field", "DM1 not_a_field"),
    ):
        meta = _resolve_sensor_meta(key, coordinator)
        assert (meta.name, meta.translation_key) == (name, None)


# ── Icons ───────────────────────────────────────────────────────────────


def test_icons_are_in_the_icons_file_only():
    assert "icon" not in {field.name for field in fields(SensorMeta)}
    icons = _icons()
    assert all(re.fullmatch(r"mdi:[a-z0-9-]+", entry["default"]) for entry in icons.values())
    # An icon is found by the sensor's translation key, so each must be one
    assert set(icons) <= set(_texts())
    assert icons["dm1_fault_history"] == {"default": "mdi:clipboard-text-clock"}
    assert icons["internal_wifi_ip"] == {"default": "mdi:ip-network"}
    assert icons["dm1_red_stop"] == {"default": "mdi:alert-octagon"}
    assert icons["j1939_raw_pgn"] == icons["raw_pgn"] == {"default": "mdi:numeric"}
    # A sensor with a device class has that class's icon
    assert "internal_vsys" not in icons


# ── The entities ────────────────────────────────────────────────────────


def _entity(sensor_key: str, meta: SensorMeta) -> SenquipSensorEntity:
    return SenquipSensorEntity(MagicMock(), sensor_key, meta, "DEMOSTBD1", "Starboard Senquip")


def test_a_keyed_sensor_sets_its_key_and_no_name():
    """A name set on the entity would be used in place of the translation."""
    entity = _entity("internal.main.wifi_ip", KNOWN_INTERNAL_SENSORS["wifi_ip"])
    assert entity._attr_translation_key == "internal_wifi_ip"
    assert "_attr_name" not in vars(entity)
    assert "_attr_icon" not in vars(entity)
    assert "_attr_translation_placeholders" not in vars(entity)


def test_a_raw_frame_sensor_gives_its_number_to_the_name():
    meta = _keyed()["j1939_raw_pgn"]
    entity = _entity("can.can1.j1939.raw.65300", meta)
    assert entity._attr_translation_key == "j1939_raw_pgn"
    assert entity._attr_translation_placeholders == {"pgn": "65300"}
    assert "_attr_name" not in vars(entity)


def test_a_sensor_without_a_key_is_named_by_its_description():
    entity = _entity("can.can1.j1939.spn190", SensorMeta(name="Engine Speed", unit="rpm"))
    assert entity._attr_name == "Engine Speed"
    assert "_attr_translation_key" not in vars(entity)


def test_the_fault_history_sensor_is_keyed():
    history = SenquipDM1FaultHistorySensor(MagicMock(), "can2", "DEMOSTBD1", "Main engine")
    assert history._attr_translation_key == "dm1_fault_history"
    assert "_attr_name" not in vars(history)
    assert "_attr_icon" not in vars(type(history))


@pytest.mark.parametrize(
    "make",
    [
        lambda c: SenquipDeviceConnectivitySensor(c, "DEMOSTBD1", "Starboard Senquip"),
        lambda c: SenquipCANPortConnectivitySensor(c, "DEMOSTBD1", "Main engine", "can2"),
        lambda c: SenquipCANRunningSensor(c, "DEMOSTBD1", "Main engine", "can2"),
    ],
)
def test_the_binary_sensors_are_named_by_their_device_class(make):
    entity = make(MagicMock())
    assert "_attr_name" not in vars(entity)
    assert entity._attr_device_class is not None
    assert entity._attr_has_entity_name is True
