"""Setup, unload, reload and removal of a config entry in a real Home Assistant core."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er

from custom_components.senquip.can_catalogue import can_catalogue_store_key
from custom_components.senquip.const import CONF_SELECTED_SIGNALS, DOMAIN, held_totals_store_key
from custom_components.senquip.coordinator import SenquipDataCoordinator
from custom_components.senquip.fault_history import (
    fault_history_store_key,
    legacy_fault_history_store_key,
)
from support import (
    DEVICE,
    ENGINE_HOURS,
    ENGINE_ON,
    ENGINE_ON_WITH_FAULT,
    SELECTED,
    TOPIC,
    add_entry,
    engine_on_at_hours,
    entry_data,
    errors,
    set_up,
    state_of,
)

ALL_UNIQUE_IDS = sorted(
    [
        f"{DEVICE}_internal.main.vin",
        f"{DEVICE}_can.can1.j1939.spn190",
        f"{DEVICE}_can.can1.j1939.dm1.active_fault",
        f"{DEVICE}_can.can1.j1939.dm1.fault_history",
        f"{DEVICE}_can.can2.j1939.spn190",
        f"{DEVICE}_can.can2.j1939.dm1.active_fault",
        f"{DEVICE}_can.can2.j1939.dm1.fault_history",
        f"{DEVICE}_connectivity",
        f"{DEVICE}_can1_connectivity",
        f"{DEVICE}_can1_device_active",
        f"{DEVICE}_can1_fault",
        f"{DEVICE}_can1_fault_event",
        f"{DEVICE}_can2_connectivity",
        f"{DEVICE}_can2_device_active",
        f"{DEVICE}_can2_fault",
        f"{DEVICE}_can2_fault_event",
    ]
)


def _unique_ids(hass: HomeAssistant, entry) -> list[str]:
    registry = er.async_get(hass)
    return sorted(e.unique_id for e in er.async_entries_for_config_entry(registry, entry.entry_id))


def _entity_ids(hass: HomeAssistant, entry) -> dict[str, str]:
    registry = er.async_get(hass)
    return {
        e.unique_id: e.entity_id for e in er.async_entries_for_config_entry(registry, entry.entry_id)
    }


async def test_setup_loads_the_entry_and_adds_every_entity(hass: HomeAssistant, mqtt, caplog) -> None:
    entry = add_entry(hass)

    assert await set_up(hass, entry) is True

    assert entry.state is ConfigEntryState.LOADED
    assert isinstance(entry.runtime_data, SenquipDataCoordinator)
    assert mqtt.subscribed(TOPIC) == 1
    assert _unique_ids(hass, entry) == ALL_UNIQUE_IDS
    # Every one of them has a state: none was refused when it was added
    assert all(hass.states.get(entity_id) for entity_id in _entity_ids(hass, entry).values())
    assert errors(caplog) == []


_LOGGED_FAULT = {
    "source_address": 0,
    "spn": 110,
    "fmi": 0,
    "description": "SPN 110: Engine Coolant Temperature (FMI 0: Data Valid - Above Normal Range)",
    "lamps": ["Amber Warning"],
    "occurrence_count": 1,
    "count": 2,
    "active": False,
    "first_seen": "2026-11-27T02:40:31.246622+00:00",
    "last_activated": "2026-11-27T03:04:56.228856+00:00",
    "cleared": "2026-11-27T03:05:06.191136+00:00",
}


@pytest.mark.storage(
    {fault_history_store_key(DEVICE, "can1"): {"format": 2, "entries": [_LOGGED_FAULT]}}
)
async def test_the_fault_logs_are_read_before_the_entities_are_added(
    hass: HomeAssistant, mqtt, caplog
) -> None:
    """The coordinator reads them, so no platform waits and every entity is added.

    Until 0.19.0 the first fault history sensor read its log while it was
    added. An entity added after that wait was refused by Home Assistant
    2026.9 on when its device info named the Senquip by identifier (fixed
    in 0.11.4).
    """
    entry = add_entry(hass)

    assert await set_up(hass, entry) is True

    assert _unique_ids(hass, entry) == ALL_UNIQUE_IDS
    history = state_of(hass, "can.can1.j1939.dm1.fault_history")
    assert (history.state, history.attributes["active_faults"]) == ("1", 0)
    assert history.attributes["faults"] == [_LOGGED_FAULT]
    assert state_of(hass, "can.can2.j1939.dm1.fault_history").state == "0"
    # What was read is no event
    assert state_of(hass, "can1_fault_event", "event").state == "unknown"
    assert errors(caplog) == []


@pytest.mark.storage(
    {
        legacy_fault_history_store_key(DEVICE, "can2"): {
            "entries": [{**_LOGGED_FAULT, "spn": 22407, "fmi": 14, "active": True, "cleared": None}]
        }
    }
)
async def test_a_log_saved_by_0_7_0_is_taken_over_and_corrected(
    hass: HomeAssistant, mqtt, tmp_path: Path, caplog
) -> None:
    """Its SPNs were read big-endian on the engine profile's port."""
    entry = add_entry(hass)

    assert await set_up(hass, entry) is True

    history = state_of(hass, "can.can2.j1939.dm1.fault_history")
    [fault] = history.attributes["faults"]
    assert (fault["spn"], fault["fmi"], fault["count"]) == (520202, 14, 2)
    assert fault["description"] == (
        "SPN 520202: Engine Start Prevented (FMI 14: Special Instructions)"
    )
    # Saved under the current key at once. The old file is left for this run
    storage = tmp_path / ".storage"
    saved = json.loads((storage / fault_history_store_key(DEVICE, "can2")).read_text())
    assert [e["spn"] for e in saved["data"]["entries"]] == [520202]
    assert (storage / legacy_fault_history_store_key(DEVICE, "can2")).exists()
    # A correction is no fault that became active
    assert state_of(hass, "can2_fault_event", "event").state == "unknown"

    # The next start finds the port's own file, and deletes the old one: it
    # would be taken over again if the new file were ever lost
    assert await hass.config_entries.async_reload(entry.entry_id) is True
    await hass.async_block_till_done()
    assert not (storage / legacy_fault_history_store_key(DEVICE, "can2")).exists()
    [fault] = state_of(hass, "can.can2.j1939.dm1.fault_history").attributes["faults"]
    assert (fault["spn"], fault["count"]) == (520202, 2)
    assert errors(caplog) == []


async def test_port_devices_are_linked_to_the_senquip(hass: HomeAssistant, mqtt) -> None:
    entry = add_entry(hass)
    await set_up(hass, entry)

    registry = dr.async_get(hass)
    devices = {
        next(iter(device.identifiers))[1]: device
        for device in dr.async_entries_for_config_entry(registry, entry.entry_id)
    }
    assert sorted(devices) == [DEVICE, f"{DEVICE}_can1", f"{DEVICE}_can2"]
    senquip = devices[DEVICE]
    assert senquip.via_device_id is None
    assert (senquip.manufacturer, senquip.model) == ("Senquip", "QUAD-C2")
    for port, model in (("can1", "CAN 1"), ("can2", "CAN 2")):
        device = devices[f"{DEVICE}_{port}"]
        assert device.via_device_id == senquip.id
        assert device.model == model


async def test_setup_is_tried_again_while_mqtt_is_not_available(hass: HomeAssistant, mqtt) -> None:
    mqtt.available = False
    entry = add_entry(hass)

    assert await set_up(hass, entry) is False

    assert entry.state is ConfigEntryState.SETUP_RETRY
    assert not hasattr(entry, "runtime_data")
    assert mqtt.subscribed(TOPIC) == 0
    assert _unique_ids(hass, entry) == []

    mqtt.available = True
    await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()

    assert entry.state is ConfigEntryState.LOADED
    assert _unique_ids(hass, entry) == ALL_UNIQUE_IDS


async def test_a_refused_subscription_fails_the_setup(hass: HomeAssistant, mqtt, monkeypatch) -> None:
    refused: list[str] = []

    async def refuse(hass, topic, *args, **kwargs):
        refused.append(topic)
        raise HomeAssistantError("the broker refused the subscription")

    entry = add_entry(hass)
    with monkeypatch.context() as patched:
        patched.setattr("homeassistant.components.mqtt.async_subscribe", refuse)
        assert await set_up(hass, entry) is False

    assert refused == [TOPIC]
    assert entry.state is ConfigEntryState.SETUP_ERROR
    assert not hasattr(entry, "runtime_data")
    assert _unique_ids(hass, entry) == []

    # Once the subscription is accepted, a reload sets the entry up
    await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()

    assert entry.state is ConfigEntryState.LOADED
    assert mqtt.subscribed(TOPIC) == 1
    assert _unique_ids(hass, entry) == ALL_UNIQUE_IDS


async def test_a_platform_that_cannot_be_loaded_leaves_nothing_running(
    hass: HomeAssistant, mqtt, monkeypatch
) -> None:
    """Home Assistant does not unload an entry whose setup failed.

    By then the coordinator is subscribed and on the entry, where
    ``Configure`` and a diagnostics download would find it.
    """
    monkeypatch.setattr("custom_components.senquip.PLATFORMS", ["sensor", "no_such_platform"])
    entry = add_entry(hass)

    assert await set_up(hass, entry) is False

    assert entry.state is ConfigEntryState.SETUP_ERROR
    assert not hasattr(entry, "runtime_data")
    assert mqtt.subscribed(TOPIC) == 0


async def test_unload_stops_listening(hass: HomeAssistant, mqtt, caplog) -> None:
    entry = add_entry(hass)
    await set_up(hass, entry)
    mqtt.publish(TOPIC, ENGINE_ON)
    await hass.async_block_till_done()

    assert await hass.config_entries.async_unload(entry.entry_id) is True
    await hass.async_block_till_done()

    assert entry.state is ConfigEntryState.NOT_LOADED
    assert not hasattr(entry, "runtime_data")
    assert mqtt.subscribed(TOPIC) == 0
    assert state_of(hass, "can.can2.j1939.spn190").state == "unavailable"
    assert errors(caplog) == []


async def test_reload_keeps_the_entities_and_goes_on_reading(hass: HomeAssistant, mqtt, caplog) -> None:
    entry = add_entry(hass)
    await set_up(hass, entry)
    before = _entity_ids(hass, entry)

    assert await hass.config_entries.async_reload(entry.entry_id) is True
    await hass.async_block_till_done()

    assert entry.state is ConfigEntryState.LOADED
    assert _entity_ids(hass, entry) == before
    assert mqtt.subscribed(TOPIC) == 1
    mqtt.publish(TOPIC, ENGINE_ON)
    await hass.async_block_till_done()
    assert state_of(hass, "can.can2.j1939.spn190").state == "1845.0"
    assert errors(caplog) == []


async def test_removing_the_entry_deletes_what_it_stored(
    hass: HomeAssistant, mqtt, tmp_path: Path
) -> None:
    entry = add_entry(hass, entry_data([*SELECTED, ENGINE_HOURS]))
    await set_up(hass, entry)
    mqtt.publish(TOPIC, ENGINE_ON_WITH_FAULT)
    mqtt.publish(TOPIC, engine_on_at_hours(1000.5))
    await hass.async_block_till_done()
    # Unloading writes the recorded CAN frames, the fault log and the held
    # totals at once
    await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()
    stored = [
        tmp_path / ".storage" / can_catalogue_store_key(DEVICE),
        tmp_path / ".storage" / fault_history_store_key(DEVICE, "can2"),
        tmp_path / ".storage" / held_totals_store_key(DEVICE),
    ]
    assert [path.exists() for path in stored] == [True, True, True]

    await hass.config_entries.async_remove(entry.entry_id)
    await hass.async_block_till_done()

    assert [path.exists() for path in stored] == [False, False, False]
    assert sorted(p.name for p in (tmp_path / ".storage").glob("senquip.*")) == []


async def test_a_second_senquip_on_another_topic_is_set_up_beside_the_first(
    hass: HomeAssistant, mqtt
) -> None:
    first = add_entry(hass)
    other = entry_data(["internal.main.vin"], device_id="DEMOPORT1", ports=("internal",))
    other["mqtt_topic"] = "senquip/quad/port/json"
    second = add_entry(hass, other, entry_id="senquipport")

    # Setting up the first entry of an integration sets up all of its entries
    assert await set_up(hass, first) is True

    assert (first.state, second.state) == (ConfigEntryState.LOADED, ConfigEntryState.LOADED)
    assert first.runtime_data is not second.runtime_data
    assert _unique_ids(hass, second) == ["DEMOPORT1_connectivity", "DEMOPORT1_internal.main.vin"]


async def test_an_entry_from_before_0_11_1_is_brought_up_to_date(hass: HomeAssistant, mqtt, caplog) -> None:
    """Its battery voltage signals on a port without a profile get their J1939 numbers.

    The sensor keeps its entity ID, and so its history: only the unique ID
    in the entity registry moves with the signal.
    """
    selected = ["internal.main.vin", "can.can1.j1939.spn167", "can.can1.j1939.spn168"]
    entry = add_entry(hass, entry_data(selected, ports=("internal", "can1")), minor_version=1)
    registry = er.async_get(hass)
    charging = registry.async_get_or_create(
        "sensor", DOMAIN, f"{DEVICE}_can.can1.j1939.spn167", config_entry=entry,
        suggested_object_id="genset_charging_system_potential",
    )
    battery = registry.async_get_or_create(
        "sensor", DOMAIN, f"{DEVICE}_can.can1.j1939.spn168", config_entry=entry,
        suggested_object_id="genset_battery_potential",
    )

    assert await set_up(hass, entry) is True

    assert entry.state is ConfigEntryState.LOADED
    assert entry.minor_version == 2
    assert entry.data[CONF_SELECTED_SIGNALS] == [
        "internal.main.vin",
        "can.can1.j1939.spn168",
        "can.can1.j1939.spn158",
    ]
    assert registry.async_get(charging.entity_id).unique_id == f"{DEVICE}_can.can1.j1939.spn168"
    assert registry.async_get(battery.entity_id).unique_id == f"{DEVICE}_can.can1.j1939.spn158"
    assert errors(caplog) == []
