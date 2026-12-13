"""The names and icons of the entities, as Home Assistant resolves them.

The sensors that the integration names itself have a translation key and no
name of their own: Home Assistant reads the name from translations/en.json
and the icon from icons.json. Only a real core shows whether it finds them.
"""

from __future__ import annotations

from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.icon import async_get_icons

from custom_components.senquip.const import CONF_PORT_CONFIGS, DOMAIN
from support import DEVICE, ENGINE_ON, NAME, SELECTED, TOPIC, add_entry, entry_data, errors, set_up, state_of

# A frame that the J1939 table does not know (PGN 65300), and one event
UNKNOWN_FRAME = {"id": 0x18FF1400, "data": "32FFFFFFFFFFFFFF"}
PAYLOAD = {
    **ENGINE_ON,
    "can1": [*ENGINE_ON["can1"], UNKNOWN_FRAME],
    "events": [{"msg": "Device started"}],
}
ALL_KINDS = [*SELECTED, "event.main.last", "can.can1.j1939.raw.65300", "can.can2.j1939.dm53.active_fault"]


async def _set_up_with_every_kind(hass: HomeAssistant, mqtt, *, can2_name: str | None = None):
    data = entry_data(ALL_KINDS)
    if can2_name:
        data[CONF_PORT_CONFIGS]["can2"]["name"] = can2_name
    entry = add_entry(hass, data)
    await set_up(hass, entry)
    mqtt.publish(TOPIC, PAYLOAD)
    await hass.async_block_till_done()
    return entry


async def test_every_kind_of_entity_has_its_name(hass: HomeAssistant, mqtt, caplog) -> None:
    await _set_up_with_every_kind(hass, mqtt)

    def shown(unique_id: str, domain: str = "sensor") -> str:
        name = state_of(hass, unique_id, domain).name
        assert name.startswith(f"{NAME} "), name
        return name.removeprefix(f"{NAME} ")

    # A J1939 signal: its name, without the acronym of its message
    assert shown("can.can2.j1939.spn190") == "Engine Speed"
    # Named by a translation key
    assert shown("internal.main.vin") == "Input Voltage"
    assert shown("can2_fault", "binary_sensor") == "Fault"
    assert shown("can2_fault_event", "event") == "Fault Event"
    assert shown("event.main.last") == "Last Event"
    assert shown("can.can2.j1939.dm1.active_fault") == "DM1 Active Fault"
    assert shown("can.can2.j1939.dm53.active_fault") == "Service-Only Fault"
    assert shown("can.can2.j1939.dm1.fault_history") == "DM1 Fault History"
    # ...with the number of the frame filled in
    assert shown("can.can1.j1939.raw.65300") == "PGN 65300 (Raw)"
    # Named by their device class
    assert shown("connectivity", "binary_sensor") == "Connectivity"
    assert shown("can2_connectivity", "binary_sensor") == "Connectivity"
    assert shown("can2_device_active", "binary_sensor") == "Running"
    assert state_of(hass, "event.main.last").state == "Device started"
    assert errors(caplog) == []


async def test_the_icons_come_from_the_icons_file(hass: HomeAssistant, mqtt) -> None:
    entry = await _set_up_with_every_kind(hass, mqtt)

    icons = (await async_get_icons(hass, "entity", [DOMAIN]))[DOMAIN]["sensor"]

    assert icons["dm1_fault_history"] == {"default": "mdi:clipboard-text-clock"}
    assert icons["last_event"] == {"default": "mdi:alert-circle-outline"}
    assert icons["j1939_raw_pgn"] == {"default": "mdi:numeric"}
    registry = er.async_get(hass)
    entities = er.async_entries_for_config_entry(registry, entry.entry_id)
    # Eight signals, five binary sensors and, for each CAN port, a fault
    # history, a fault sensor and a fault event entity
    assert len(entities) == 19
    keyed = {entity.unique_id: entity.translation_key for entity in entities if entity.translation_key}
    assert keyed[f"{DEVICE}_can.can2.j1939.dm1.fault_history"] == "dm1_fault_history"
    assert keyed[f"{DEVICE}_can.can1.j1939.raw.65300"] == "j1939_raw_pgn"
    assert keyed[f"{DEVICE}_internal.main.vin"] == "internal_vin"
    assert keyed[f"{DEVICE}_can2_fault"] == keyed[f"{DEVICE}_can2_fault_event"] == "fault"
    all_icons = (await async_get_icons(hass, "entity", [DOMAIN]))[DOMAIN]
    assert all_icons["event"] == {"fault": {"default": "mdi:alert-decagram-outline"}}
    # Every icon in use belongs to a key that an entity has, and no entity
    # sets an icon of its own, which would be shown in place of the file's
    assert set(keyed.values()) & set(icons) == {
        "dm1_active_fault",
        "dm1_fault_history",
        "dm53_active_fault",
        "j1939_raw_pgn",
        "last_event",
    }
    for entity in entities:
        assert entity.original_icon is None, entity.entity_id
        assert "icon" not in hass.states.get(entity.entity_id).attributes, entity.entity_id


async def test_new_entity_ids_have_no_acronym(hass: HomeAssistant, mqtt) -> None:
    entry = await _set_up_with_every_kind(hass, mqtt, can2_name="Main engine")

    registry = er.async_get(hass)
    ids = {
        entity.unique_id.removeprefix(f"{DEVICE}_"): entity.entity_id
        for entity in er.async_entries_for_config_entry(registry, entry.entry_id)
    }

    assert ids["can.can2.j1939.spn190"] == "sensor.main_engine_engine_speed"
    assert ids["can.can2.j1939.dm1.active_fault"] == "sensor.main_engine_dm1_active_fault"
    assert ids["can.can2.j1939.dm1.fault_history"] == "sensor.main_engine_dm1_fault_history"
    assert ids["can2_device_active"] == "binary_sensor.main_engine_running"
    assert ids["can2_connectivity"] == "binary_sensor.main_engine_connectivity"
    assert ids["can.can1.j1939.raw.65300"] == "sensor.starboard_senquip_pgn_65300_raw"
    assert ids["internal.main.vin"] == "sensor.starboard_senquip_input_voltage"


async def test_an_entity_that_exists_keeps_its_id_and_loses_the_acronym(hass: HomeAssistant, mqtt) -> None:
    """As after an update: the entity was registered under its old name."""
    registry = er.async_get(hass)
    entry = add_entry(hass)
    old = registry.async_get_or_create(
        "sensor",
        DOMAIN,
        f"{DEVICE}_can.can2.j1939.spn190",
        config_entry=entry,
        suggested_object_id="starboard_senquip_engine_speed_eec1",
        original_name="Engine Speed (EEC1)",
    )
    assert old.entity_id == "sensor.starboard_senquip_engine_speed_eec1"

    await set_up(hass, entry)
    mqtt.publish(TOPIC, ENGINE_ON)
    await hass.async_block_till_done()

    state = hass.states.get("sensor.starboard_senquip_engine_speed_eec1")
    assert state.state == "1845.0"
    assert state.name == f"{NAME} Engine Speed"
