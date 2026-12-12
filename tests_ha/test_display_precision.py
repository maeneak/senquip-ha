"""The decimals Home Assistant shows for a sensor, and the fuel rate's device class.

An entity suggests a precision; Home Assistant keeps it with the entity in
its registry, and the user's own choice for an entity comes first. Only a
real core shows what ends up there, and what it makes of the new device
class of an entity that already exists.
"""

from __future__ import annotations

import pytest
from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er
from homeassistant.util.unit_system import US_CUSTOMARY_SYSTEM

from custom_components.senquip.can_protocols.j1939.database import SPN_DATABASE
from custom_components.senquip.const import DOMAIN
from support import DEVICE, ENGINE_ON, TOPIC, add_entry, entry_data, errors, set_up, state_of


def _frame(spn: int, value: float) -> dict:
    """A frame of the signal's message that carries this value and nothing else."""
    definition = SPN_DATABASE[spn]
    assert definition.start_bit == 1 and definition.bit_length % 8 == 0
    size = definition.bit_length // 8
    raw = round((value - definition.offset) / definition.resolution)
    data = bytearray(b"\xff" * 8)
    data[definition.start_byte - 1 : definition.start_byte - 1 + size] = raw.to_bytes(size, "little")
    return {"id": 0x18000000 | definition.pgn << 8, "data": data.hex().upper()}


FUEL_RATE = "can.can1.j1939.spn183"
SIGNALS = {
    "internal.main.vin": 2,
    "internal.main.ambient": 1,
    "can.can1.j1939.spn190": 0,  # engine speed, in steps of 0.125 rpm
    "can.can1.j1939.spn110": 0,  # coolant temperature, 1 °C
    "can.can1.j1939.spn100": 0,  # oil pressure, 4 kPa
    "can.can1.j1939.spn108": 1,  # barometric pressure, 0.5 kPa
    "can.can1.j1939.spn168": 2,  # battery, 0.05 V
    FUEL_RATE: 1,  # 0.05 L/h
    "can.can1.j1939.spn247": 1,  # engine hours, 0.05 h
}
TEXT = "can.can1.j1939.dm1.active_fault"
PAYLOAD = {
    **ENGINE_ON,
    "ambient": 33.88,
    "can1": [
        *ENGINE_ON["can1"],
        _frame(110, 85),
        _frame(100, 464),
        _frame(108, 101.5),
        _frame(168, 27.65),
        _frame(183, 45.35),
        _frame(247, 1234.55),
    ],
}


def _options(hass: HomeAssistant, unique_id: str) -> dict:
    registry = er.async_get(hass)
    entity_id = registry.async_get_entity_id("sensor", DOMAIN, f"{DEVICE}_{unique_id}")
    return dict(registry.async_get(entity_id).options.get("sensor", {}))


async def _set_up(hass: HomeAssistant, mqtt, entry=None):
    entry = entry or add_entry(hass, entry_data([*SIGNALS, TEXT]))
    await set_up(hass, entry)
    mqtt.publish(TOPIC, PAYLOAD)
    await hass.async_block_till_done()
    return entry


async def test_each_sensor_suggests_its_decimals(hass: HomeAssistant, mqtt, caplog) -> None:
    await _set_up(hass, mqtt)

    suggested = {key: _options(hass, key).get("suggested_display_precision") for key in SIGNALS}

    assert suggested == SIGNALS
    # A sensor that shows text suggests nothing
    assert _options(hass, TEXT) == {}
    # The state keeps the full value: the precision is how it is shown
    assert state_of(hass, "can.can1.j1939.spn168").state == "27.65"
    assert state_of(hass, FUEL_RATE).state == "45.35"
    assert state_of(hass, "can.can1.j1939.spn247").state == "1234.55"
    assert state_of(hass, "can.can1.j1939.spn110").state == "85"
    assert state_of(hass, "can.can1.j1939.spn100").state == "464"
    assert state_of(hass, "internal.main.ambient").state == "33.88"
    assert errors(caplog) == []


async def test_fuel_rate_is_a_volume_flow_rate(hass: HomeAssistant, mqtt, caplog) -> None:
    await _set_up(hass, mqtt)

    state = state_of(hass, FUEL_RATE)

    assert state.attributes["device_class"] == "volume_flow_rate"
    assert state.attributes["unit_of_measurement"] == "L/h"
    assert state.attributes["state_class"] == "measurement"
    # Home Assistant takes every unit as one of its device class
    assert "not a valid unit" not in caplog.text
    assert errors(caplog) == []


async def test_an_entity_that_exists_gets_the_decimals_and_keeps_its_unit(
    hass: HomeAssistant, mqtt, caplog
) -> None:
    """As after an update: fuel rate was registered without a device class."""
    registry = er.async_get(hass)
    entry = add_entry(hass, entry_data([*SIGNALS, TEXT]))
    old = registry.async_get_or_create(
        "sensor",
        DOMAIN,
        f"{DEVICE}_{FUEL_RATE}",
        config_entry=entry,
        suggested_object_id="starboard_senquip_fuel_rate_lfe",
        original_name="Fuel Rate (LFE)",
        unit_of_measurement="L/h",
    )
    assert old.options == {} and old.original_device_class is None
    # Home Assistant is set to US units after the entity was made
    hass.config.units = US_CUSTOMARY_SYSTEM

    await _set_up(hass, mqtt, entry)

    now = registry.async_get(old.entity_id)
    assert now.id == old.id
    assert now.original_device_class == "volume_flow_rate"
    assert now.options["sensor"] == {"suggested_display_precision": 1}
    state = hass.states.get("sensor.starboard_senquip_fuel_rate_lfe")
    assert (state.state, state.attributes["unit_of_measurement"]) == ("45.35", "L/h")
    assert errors(caplog) == []


async def test_the_users_own_precision_comes_first(hass: HomeAssistant, mqtt) -> None:
    registry = er.async_get(hass)
    entry = add_entry(hass, entry_data([*SIGNALS, TEXT]))
    old = registry.async_get_or_create(
        "sensor", DOMAIN, f"{DEVICE}_can.can1.j1939.spn190", config_entry=entry
    )
    registry.async_update_entity_options(old.entity_id, "sensor", {"display_precision": 3})

    await _set_up(hass, mqtt, entry)

    assert _options(hass, "can.can1.j1939.spn190") == {
        "display_precision": 3,
        "suggested_display_precision": 0,
    }


async def test_a_new_fuel_rate_sensor_follows_the_unit_system(hass: HomeAssistant, mqtt, caplog) -> None:
    """With a device class Home Assistant converts it, as it does a pressure."""
    hass.config.units = US_CUSTOMARY_SYSTEM

    await _set_up(hass, mqtt)

    fuel = state_of(hass, FUEL_RATE)
    assert fuel.attributes["unit_of_measurement"] == "gal/h"
    # The state is the full value in the new unit, as it is for a pressure
    # with or without a precision: Home Assistant rounds what it shows
    assert float(fuel.state) == pytest.approx(45.35 / 3.785411784, rel=1e-9)
    oil = state_of(hass, "can.can1.j1939.spn100")
    assert oil.attributes["unit_of_measurement"] == "psi"
    # Home Assistant takes a psi as 6894.757 Pa
    assert float(oil.state) == pytest.approx(464 / 6.894757, rel=1e-9)
    # The decimals stay: a gallon is under four litres, a psi under seven kPa
    assert _options(hass, FUEL_RATE) == {"suggested_display_precision": 1}
    assert _options(hass, "can.can1.j1939.spn100") == {"suggested_display_precision": 0}
    assert errors(caplog) == []
