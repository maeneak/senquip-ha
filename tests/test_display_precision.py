"""How many decimals a sensor shows, and the device class of fuel rate.

Without a suggested precision Home Assistant goes by the device class: a
voltage is shown without decimals and a pressure in kPa with two. Each
sensor with a unit now says how many decimals it is worth showing.
"""

from __future__ import annotations

from pathlib import Path
from unittest.mock import MagicMock

import pytest

from custom_components.senquip.can_profiles.loader import discover_profiles
from custom_components.senquip.can_protocols.j1939.database import (
    PGN_DATABASE,
    SPN_DATABASE,
    PGNDefinition,
    SPNDefinition,
)
from custom_components.senquip.can_protocols.j1939.decoder import J1939Decoder
from custom_components.senquip.can_protocols.registry import get_can_protocol
from custom_components.senquip.const import (
    KNOWN_INTERNAL_SENSORS,
    SPN_MAX_DECIMALS,
    SPN_UNIT_MAX_DECIMALS,
    SPN_UNIT_TO_HA,
    SensorMeta,
    spn_display_precision,
)
from custom_components.senquip.sensor import SenquipSensorEntity, _resolve_sensor_meta
from tests.ha_stubs import SensorDeviceClass, SensorStateClass

ROOT = Path(__file__).resolve().parents[1] / "custom_components" / "senquip"
J1939 = get_can_protocol("j1939")


def _decoder() -> J1939Decoder:
    """The built-in table with every bundled profile."""
    profiles = discover_profiles(ROOT / "can_profiles")
    decoder, errors = J1939.build_decoder(list(profiles.values()))
    assert not errors
    return decoder


def _meta(spn: int, decoder: J1939Decoder | None = None) -> SensorMeta:
    return J1939.resolve_signal_meta(f"can.can1.j1939.spn{spn}", decoder or _decoder())


# ── The rule ────────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("resolution", "offset", "unit", "decimals"),
    [
        # As many decimals as the values have
        (4, 0, "kPa", 0),
        (0.5, 0, "kPa", 1),
        (0.05, 0, "kPa", 2),
        (0.4, 0, "%", 1),
        (1, -125, "%", 0),
        (0.05, 0, "V", 2),
        (0.25, 0, "s", 2),
        (1000, 0, "rev", 0),
        (1, 1985, "year", 0),
        # ...but no more than two
        (0.0078125, -250, "kPa", 2),
        (0.00390625, 0, "MPa", 2),
        (0.001953125, 0, "km/L", 2),
        # ...and fewer for a unit that a gauge shows with fewer
        (0.125, 0, "rpm", 0),
        (1, -40, "deg C", 0),
        (0.03125, -273, "deg C", 1),
        (0.05, 0, "h", 1),
        (1, 0, "h", 0),
        (0.5, 0, "L", 1),
        (0.01, 0, "L", 1),
        (0.05, 0, "L/h", 1),
        (0.00390625, 0, "km/h", 1),
        # A unit the table does not know, and none
        (0.01, 0, "bar", 2),
        (0.001, 0, "bar", 2),
        (1, 0, None, 0),
        (0.1, 0, "", 1),
    ],
)
def test_decimals_for_a_resolution_and_a_unit(resolution, offset, unit, decimals):
    assert spn_display_precision(resolution, offset, unit) == decimals


def test_an_offset_with_decimals_counts():
    """Whole steps from 0.5 on: every value ends in .5."""
    assert spn_display_precision(1, 0.5, "kPa") == 1
    assert spn_display_precision(1, -273.15, "K") == 2
    assert spn_display_precision(1, -273.15, "deg C") == 1


@pytest.mark.parametrize("resolution", [-0.5, 0.5, 0.50, 5e-1])
def test_however_the_resolution_is_written(resolution):
    assert spn_display_precision(resolution, 0, "kPa") == 1
    assert spn_display_precision(resolution, 0.0, "kPa") == 1


@pytest.mark.parametrize("odd", [0, 0.0, float("inf"), float("nan"), 1e-9, 1e9, 1 / 3])
def test_an_odd_resolution_or_offset_gives_a_number_within_the_limit(odd):
    for unit in ("kPa", "rpm", None):
        most = SPN_UNIT_MAX_DECIMALS.get(unit or "", SPN_MAX_DECIMALS)
        assert 0 <= spn_display_precision(odd, 0, unit) <= most
        assert 0 <= spn_display_precision(1, odd, unit) <= most


@pytest.mark.parametrize("not_a_number", [True, False, None, "0.05", "abc", [0.05]])
def test_what_is_not_a_number_does_not_break_the_sensor(not_a_number):
    """A profile is checked when it is read; a table in code is not."""
    assert spn_display_precision(not_a_number, 0, "kPa") in (0, 2)
    assert spn_display_precision(0.5, not_a_number, "kPa") in (1, 2)
    assert spn_display_precision(True, False, "kPa") == 0


def test_the_limits_are_for_units_the_tables_use():
    units = {definition.unit for definition in _decoder()._spn_db.values()}
    assert set(SPN_UNIT_MAX_DECIMALS) <= units
    assert all(0 <= most <= SPN_MAX_DECIMALS for most in SPN_UNIT_MAX_DECIMALS.values())


# ── The bundled signals ─────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("spn", "name", "decimals"),
    [
        (190, "Engine Speed", 0),
        (110, "Engine Coolant Temperature", 0),
        (173, "Exhaust Gas Temperature", 1),
        (100, "Engine Oil Pressure", 0),
        (127, "Transmission Oil Pressure", 0),
        (108, "Barometric Pressure", 1),
        (101, "Crankcase Pressure", 2),
        (157, "Engine Fuel 1 Injector Metering Rail 1 Pressure", 2),
        (168, "Battery Potential", 2),
        (183, "Fuel Rate", 1),
        (247, "Engine Total Hours of Operation", 1),
        (250, "Engine Total Fuel Used", 1),
        (91, "Accelerator Pedal Position 1", 1),
        (92, "Engine Percent Load At Current Speed", 0),
        (249, "Engine Total Revolutions", 0),
    ],
)
def test_what_a_signal_shows(spn, name, decimals):
    meta = _meta(spn)
    assert meta.name == name
    assert meta.suggested_display_precision == decimals


def test_every_signal_with_a_unit_has_a_precision_and_no_other_has_one():
    """Only a sensor that always gives a number may have one."""
    decoder = _decoder()
    with_unit = without = lists = 0
    for spn, definition in decoder._spn_db.items():
        if not decoder.is_spn_decoded(spn):
            continue
        meta = _meta(spn, decoder)
        if definition.states is not None:
            lists += 1
            assert meta.device_class is SensorDeviceClass.ENUM
            assert meta.suggested_display_precision is None, definition.name
        elif meta.unit is None and meta.device_class is None:
            without += 1
            assert meta.suggested_display_precision is None, definition.name
        else:
            with_unit += 1
            assert meta.suggested_display_precision == spn_display_precision(
                definition.resolution, definition.offset, definition.unit
            ), definition.name
    assert with_unit > 60 and without > 5 and lists > 3


@pytest.mark.parametrize("spn", [899, 963, 964, 1483])
def test_a_number_signal_without_a_unit_has_no_precision(spn):
    """A torque mode, a month, a year, an address: shown as they arrive."""
    meta = _meta(spn)
    assert (meta.unit, meta.device_class) == (None, None)
    assert meta.suggested_display_precision is None


def test_a_signal_of_a_profile_goes_by_the_same_rule():
    spn = SPNDefinition(
        spn=800009, name="Gear Oil Pressure", pgn=65300, start_byte=1, start_bit=1,
        bit_length=8, resolution=0.1, offset=0, unit="bar",
    )
    pgn = PGNDefinition(pgn=65300, name="Maker 1", acronym="MAKER1", length=8, spns=(800009,))
    decoder = J1939Decoder({**PGN_DATABASE, 65300: pgn}, {**SPN_DATABASE, 800009: spn})

    meta = _meta(800009, decoder)

    assert (meta.unit, meta.device_class) == ("bar", None)
    assert meta.suggested_display_precision == 1


def test_a_signal_without_a_definition_has_no_precision():
    assert _meta(999999).suggested_display_precision is None


# ── Fuel rate ───────────────────────────────────────────────────────────


def test_fuel_rate_is_a_volume_flow_rate():
    meta = _meta(183)
    assert meta.device_class is SensorDeviceClass.VOLUME_FLOW_RATE
    assert meta.unit == "L/h"
    assert meta.state_class is SensorStateClass.MEASUREMENT


def test_no_other_unit_changed_its_device_class():
    """What each unit of the tables maps to, as Home Assistant spells it."""
    classes = {
        unit: (getattr(device_class, "value", None), str(getattr(ha_unit, "value", ha_unit)))
        for unit, (device_class, ha_unit, _) in SPN_UNIT_TO_HA.items()
    }
    assert classes == {
        "rpm": (None, "rpm"),
        "deg C": ("temperature", "°C"),
        "km/h": ("speed", "km/h"),
        "h": ("duration", "h"),
        "L": ("volume", "L"),
        "V": ("voltage", "V"),
        "kPa": ("pressure", "kPa"),
        "%": (None, "%"),
        "s": (None, "s"),
        "min": (None, "min"),
        "rev": (None, "rev"),
        "day": (None, "day"),
        "month": (None, "None"),
        "year": (None, "None"),
        "L/h": ("volume_flow_rate", "L/h"),
        "km/L": (None, "km/L"),
        "A": ("current", "A"),
    }


# ── The values of the payload ───────────────────────────────────────────


def test_what_the_payload_values_show():
    shown = {
        key: meta.suggested_display_precision
        for key, meta in KNOWN_INTERNAL_SENSORS.items()
        if meta.suggested_display_precision is not None
    }
    assert shown == {
        "vsys": 2,
        "vin": 2,
        "ambient": 1,
        "light": 0,
        "accel_x": 2,
        "accel_y": 2,
        "accel_z": 2,
        "roll": 1,
        "pitch": 1,
        "angle": 1,
        "movement_hrs": 1,
        "wifi_rssi": 0,
        "analog1": 2,
        "analog2": 2,
        "current1": 2,
        "current2": 2,
    }


def test_a_precision_is_only_on_a_payload_value_with_a_unit():
    """A precision makes Home Assistant expect a number, whatever arrives."""
    for key, meta in KNOWN_INTERNAL_SENSORS.items():
        assert (meta.suggested_display_precision is not None) == (meta.unit is not None), key


# ── The entity ──────────────────────────────────────────────────────────


def _entity(sensor_key: str, meta: SensorMeta) -> SenquipSensorEntity:
    return SenquipSensorEntity(MagicMock(), sensor_key, meta, "DEMOSTBD1", "Starboard Senquip")


def test_the_entity_suggests_the_precision_of_its_signal():
    assert _entity("can.can1.j1939.spn190", _meta(190))._attr_suggested_display_precision == 0
    assert _entity("can.can1.j1939.spn168", _meta(168))._attr_suggested_display_precision == 2
    vin = _entity("internal.main.vin", KNOWN_INTERNAL_SENSORS["vin"])
    assert vin._attr_suggested_display_precision == 2


def test_a_sensor_that_can_show_text_suggests_none():
    """Home Assistant refuses text from a sensor that has a precision."""
    coordinator = MagicMock()
    coordinator.get_can_runtime.return_value = (J1939, _decoder())
    for key in (
        "can.can1.j1939.spn899",  # a number without a unit: text until one arrives
        "can.can1.j1939.spn1483",  # an identifier, no state class
        "can.can1.j1939.dm1.active_fault",
        "can.can1.j1939.raw.65300",
        "event.main.last",
        "internal.main.wifi_ip",
        "internal.main.motion",
        "internal.main.cp7",  # a value the integration has no description for
    ):
        entity = _entity(key, _resolve_sensor_meta(key, coordinator))
        assert "_attr_suggested_display_precision" not in vars(entity), key


def test_a_list_signal_suggests_none():
    decoder = _decoder()
    spn = next(
        number for number, definition in decoder._spn_db.items()
        if definition.states is not None and decoder.is_spn_decoded(number)
    )
    entity = _entity(f"can.can1.j1939.spn{spn}", _meta(spn, decoder))
    assert "_attr_suggested_display_precision" not in vars(entity)
    assert entity._attr_device_class is SensorDeviceClass.ENUM


def test_a_precision_on_a_sensor_without_a_unit_is_left_out():
    """Whatever its description says: the entity would refuse text."""
    meta = SensorMeta(name="Count", suggested_display_precision=0)
    assert "_attr_suggested_display_precision" not in vars(_entity("internal.main.count", meta))
    text = SensorMeta(name="Text", state_class=None, suggested_display_precision=0)
    assert "_attr_suggested_display_precision" not in vars(_entity("internal.main.text", text))
