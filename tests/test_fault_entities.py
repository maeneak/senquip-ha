"""The fault entities of a J1939 port: a problem sensor and an event entity.

Until 0.19.0 a fault could only be acted on through the `senquip_dm1_fault`
bus event, and only on a port with a DM1 signal selected. Each J1939 port
now has a `Fault` binary sensor, on while an ECU reports a fault, and a
`Fault Event` entity with an event for each fault that becomes active or
clears. Both go by the port's DM1 messages whatever signals are selected.
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from custom_components.senquip import binary_sensor, event
from custom_components.senquip.binary_sensor import SenquipCANFaultSensor
from custom_components.senquip.can_profiles.loader import discover_profiles
from custom_components.senquip.can_protocols.j1939.decoder import DM1_SOURCE_MAX_MISSED_PAYLOADS
from custom_components.senquip.const import (
    CONF_DEVICE_ID,
    CONF_DEVICE_NAME,
    CONF_MQTT_TOPIC,
    CONF_PORT_CONFIGS,
    CONF_SELECTED_SIGNALS,
    DOMAIN,
    EVENT_DM1_FAULT,
)
from custom_components.senquip.coordinator import SenquipDataCoordinator
from custom_components.senquip.event import SenquipFaultEvent
from custom_components.senquip.fault_history import FAULT_ACTIVE, FAULT_CLEARED
from custom_components.senquip.sensor import SenquipDM1FaultHistorySensor
from tests.ha_stubs import BinarySensorDeviceClass, ConfigEntry, Store, _MQTTModels

ROOT = Path(__file__).resolve().parents[1] / "custom_components" / "senquip"
DEVICE = "DEMOSTBD1"
NAME = "Starboard Senquip"
EEC1 = {"id": 0x0CF00400, "data": "5FFFC8A83927F4FF"}  # 1845 rpm
# DM1 of the engine ECU (source 0) and of another ECU on the bus (source 3)
ENGINE_DM1 = 0x18FECA00
OTHER_DM1 = 0x18FECA03
RED_STOP = "D0FF0AF0EE01FFFF"  # SPN 520202 FMI 14, red stop lamp, first occurrence
RED_STOP_AGAIN = "D0FF0AF0EE02FFFF"  # the same fault, second occurrence
COOLANT = "C4FF6E000001FFFF"  # SPN 110 FMI 0, amber warning lamp
NO_FAULT = "C0FF00000000FFFF"
# The engine ECU announces a DM1 of three faults: 14 bytes, sent in packets
BAM_3_FAULTS = {"id": 0x1CECFF00, "data": "200E0002FFCAFE00"}
# DM53, active service-only faults: laid out as DM1, PGN 64721
SERVICE_ONLY = {"id": 0x18FCD100, "data": "C0FF0D0E0201FFFF"}

J1939_PORT = {"family": "can", "active": True, "protocol": "j1939", "profiles": []}
MAN_PORT = {**J1939_PORT, "profiles": ["man_d2862.json"]}
RAW_PORT = {**J1939_PORT, "protocol": "nmea2000"}


@pytest.fixture(autouse=True)
def _no_saved_logs():
    Store.saved.clear()
    yield
    Store.saved.clear()


def _entry(selected=(), can1=None, can2=None, names=None) -> ConfigEntry:
    ports = {"can1": dict(can1 or J1939_PORT), "can2": dict(can2 or MAN_PORT)}
    for port_id, name in (names or {}).items():
        ports[port_id]["name"] = name
    return ConfigEntry(
        data={
            CONF_DEVICE_ID: DEVICE,
            CONF_DEVICE_NAME: NAME,
            CONF_MQTT_TOPIC: "senquip/quad/stbd/json",
            CONF_SELECTED_SIGNALS: list(selected),
            CONF_PORT_CONFIGS: ports,
        }
    )


def _coordinator(entry: ConfigEntry | None = None, logging: bool = True) -> SenquipDataCoordinator:
    """A coordinator that feeds its fault logs, as it does once the platforms are set up."""
    coordinator = SenquipDataCoordinator(
        MagicMock(), entry or _entry(), discover_profiles(ROOT / "can_profiles")
    )
    if logging:
        coordinator.async_start_fault_logging()
    return coordinator


def _send(coordinator: SenquipDataCoordinator, **payload) -> None:
    """Deliver a payload as MQTT does, so the Senquip is online."""
    coordinator._handle_message(
        _MQTTModels.ReceiveMessage(
            topic="senquip/quad/stbd/json", payload=json.dumps({"deviceid": DEVICE, **payload})
        )
    )


def _dm1(data: str, can_id: int = ENGINE_DM1) -> dict:
    return {"id": can_id, "data": data}


# ── The fault sensor ────────────────────────────────────────────────────


def _fault_sensor(coordinator, port_id="can2") -> SenquipCANFaultSensor:
    return SenquipCANFaultSensor(coordinator, DEVICE, "Main engine", port_id)


@pytest.mark.parametrize("selected", [(), ("can.can2.j1939.dm1.active_fault",)])
def test_on_while_an_ecu_reports_a_fault(selected):
    """Whatever is selected: the port's DM1 is read either way."""
    coordinator = _coordinator(_entry(selected))
    sensor = _fault_sensor(coordinator)

    _send(coordinator, can2=[EEC1, _dm1(RED_STOP)])
    assert (sensor.available, sensor.is_on) == (True, True)
    assert sensor.extra_state_attributes == {
        "active_faults": 1,
        "description": "SPN 520202: Engine Start Prevented (FMI 14: Special Instructions)",
    }

    _send(coordinator, can2=[EEC1, _dm1(NO_FAULT)])
    assert (sensor.available, sensor.is_on) == (True, False)
    assert sensor.extra_state_attributes == {"active_faults": 0, "description": "No Active Fault"}


def test_off_on_a_port_whose_ecus_send_no_dm1():
    """An ECU sends an active fault every second, so silence is no fault."""
    coordinator = _coordinator()
    sensor = _fault_sensor(coordinator)
    _send(coordinator, can2=[EEC1])
    assert (sensor.available, sensor.is_on) == (True, False)
    assert sensor.extra_state_attributes == {"active_faults": 0, "description": "No DM1 Received"}


def test_the_faults_of_every_ecu_on_the_port_count():
    coordinator = _coordinator()
    sensor = _fault_sensor(coordinator)
    _send(coordinator, can2=[EEC1, _dm1(RED_STOP), _dm1(COOLANT, OTHER_DM1)])
    assert sensor.is_on is True
    attributes = sensor.extra_state_attributes
    assert attributes["active_faults"] == 2
    assert attributes["description"].startswith("2 Active Faults: SPN 520202: Engine Start")
    assert "; SPN 110: " in attributes["description"]

    # One ECU's fault clears; the other's is still a fault
    _send(coordinator, can2=[EEC1, _dm1(NO_FAULT), _dm1(COOLANT, OTHER_DM1)])
    assert sensor.is_on is True
    assert sensor.extra_state_attributes["active_faults"] == 1

    _send(coordinator, can2=[EEC1, _dm1(NO_FAULT), _dm1(NO_FAULT, OTHER_DM1)])
    assert sensor.is_on is False


def test_the_fault_of_another_port_is_not_this_ports():
    coordinator = _coordinator()
    can1, can2 = _fault_sensor(coordinator, "can1"), _fault_sensor(coordinator, "can2")
    _send(coordinator, can1=[EEC1, _dm1(NO_FAULT)], can2=[EEC1, _dm1(RED_STOP)])
    assert (can1.is_on, can2.is_on) == (False, True)


def test_a_multi_packet_dm1_is_a_fault():
    """Its faults cannot be read, but there are at least two."""
    coordinator = _coordinator()
    sensor = _fault_sensor(coordinator)
    _send(coordinator, can2=[EEC1, BAM_3_FAULTS])
    assert sensor.is_on is True
    assert sensor.extra_state_attributes == {
        "active_faults": 3,
        "description": "3 Active Faults (details not decoded)",
    }


def test_a_service_only_fault_is_no_problem():
    """DM53 lights no lamp: it has sensors of its own."""
    coordinator = _coordinator()
    sensor = _fault_sensor(coordinator)
    _send(coordinator, can2=[EEC1, SERVICE_ONLY])
    assert coordinator._can_runtime["can2"][1].dm53_tracker.reports[0]["dtc_count"] == 1
    assert sensor.is_on is False


def test_unavailable_without_data_and_not_on_from_memory():
    """A fault that was active when the engine was switched off is not shown
    as one when the engine is back, until an ECU reports it again."""
    coordinator = _coordinator()
    sensor = _fault_sensor(coordinator)
    _send(coordinator, can2=[EEC1, _dm1(RED_STOP)])
    assert sensor.is_on is True

    _send(coordinator, vin=27.9)  # the ECUs are off: the Senquip leaves the port out
    assert sensor.available is False

    _send(coordinator, can2=[EEC1])
    assert (sensor.available, sensor.is_on) == (True, False)
    # The log has not seen it clear, and still has it active
    assert coordinator.get_port_faults("can2").log.active_count == 1

    _send(coordinator, can2=[EEC1, _dm1(RED_STOP)])
    assert sensor.is_on is True


def test_unavailable_while_the_senquip_is_offline():
    coordinator = _coordinator()
    sensor = _fault_sensor(coordinator)
    assert sensor.available is False  # no payload yet
    _send(coordinator, can2=[EEC1, _dm1(RED_STOP)])
    assert sensor.available is True
    coordinator._mark_device_offline()
    assert sensor.available is False


def test_an_ecu_that_stops_sending_dm1_reports_no_fault():
    """Its last report is kept over a few payloads, as for the DM1 sensors."""
    coordinator = _coordinator()
    sensor = _fault_sensor(coordinator)
    _send(coordinator, can2=[EEC1, _dm1(RED_STOP)])
    for _ in range(DM1_SOURCE_MAX_MISSED_PAYLOADS):
        _send(coordinator, can2=[EEC1])
        assert sensor.is_on is True
    _send(coordinator, can2=[EEC1])
    assert (sensor.available, sensor.is_on) == (True, False)
    assert sensor.extra_state_attributes["description"] == "No DM1 Received"


def test_a_port_without_fault_reports_has_no_state():
    coordinator = _coordinator(_entry(can1=RAW_PORT))
    sensor = _fault_sensor(coordinator, "can1")
    _send(coordinator, can1=[EEC1, _dm1(RED_STOP)])
    assert coordinator.get_reported_faults("can1") is None
    assert (sensor.is_on, sensor.extra_state_attributes) == (None, None)


def test_the_fault_sensor_is_a_problem_sensor_called_fault():
    sensor = _fault_sensor(_coordinator())
    assert sensor._attr_device_class is BinarySensorDeviceClass.PROBLEM
    assert sensor._attr_translation_key == "fault"
    assert sensor._attr_has_entity_name is True
    assert "_attr_name" not in vars(sensor)
    # Shown with the port's sensors, not among its diagnostics
    assert sensor._attr_entity_category is None
    assert sensor._attr_unique_id == f"{DEVICE}_can2_fault"
    assert sensor._attr_device_info["identifiers"] == {(DOMAIN, f"{DEVICE}_can2")}
    assert sensor._attr_device_info["name"] == "Main engine"


def _added(platform, entry: ConfigEntry, registry_id: str | None = "device-id-1") -> list:
    coordinator = _coordinator(entry)
    coordinator.base_device_registry_id = registry_id
    entry.runtime_data = coordinator
    added: list = []
    asyncio.run(platform.async_setup_entry(MagicMock(), entry, added.extend))
    return added


def test_every_j1939_port_gets_a_fault_sensor():
    added = _added(binary_sensor, _entry(names={"can1": "Generator", "can2": "Main engine"}))
    faults = [entity for entity in added if isinstance(entity, SenquipCANFaultSensor)]
    assert [entity._attr_unique_id for entity in faults] == [
        f"{DEVICE}_can1_fault",
        f"{DEVICE}_can2_fault",
    ]
    assert [entity._attr_device_info["name"] for entity in faults] == ["Generator", "Main engine"]
    assert {entity._attr_device_info["via_device_id"] for entity in faults} == {"device-id-1"}
    assert len(added) == 7


@pytest.mark.parametrize("can1", [RAW_PORT, {**J1939_PORT, "active": False}])
def test_a_port_that_is_not_decoded_as_j1939_gets_none(can1):
    added = _added(binary_sensor, _entry(can1=can1))
    assert [
        entity._attr_unique_id for entity in added if isinstance(entity, SenquipCANFaultSensor)
    ] == [f"{DEVICE}_can2_fault"]
    assert [entity._attr_unique_id for entity in _added(event, _entry(can1=can1))] == [
        f"{DEVICE}_can2_fault_event"
    ]


# ── The fault event entity ──────────────────────────────────────────────


def _fault_event(coordinator, port_id="can2") -> SenquipFaultEvent:
    return SenquipFaultEvent(coordinator, DEVICE, "Main engine", port_id)


def _next(coordinator, entity, **payload) -> None:
    """A payload, and the update that the coordinator sends its entities."""
    _send(coordinator, **payload)
    entity._handle_coordinator_update()


def test_an_event_when_a_fault_becomes_active_and_one_when_it_clears():
    coordinator = _coordinator()
    entity = _fault_event(coordinator)
    assert not hasattr(entity, "events")

    _next(coordinator, entity, can2=[EEC1, _dm1(RED_STOP)])
    [(event_type, attributes)] = entity.events
    assert event_type == FAULT_ACTIVE == "active"
    seen = attributes["first_seen"]
    assert attributes == {
        "source_address": 0,
        "spn": 520202,
        "fmi": 14,
        "description": "SPN 520202: Engine Start Prevented (FMI 14: Special Instructions)",
        "lamps": ["Red Stop"],
        "occurrence_count": 1,
        "count": 1,
        "first_seen": seen,
        "last_activated": seen,
        "cleared": None,
    }
    assert entity.state_writes == 1

    # Still active: no event, and no state either
    _next(coordinator, entity, can2=[EEC1, _dm1(RED_STOP)])
    assert (len(entity.events), entity.state_writes) == (1, 1)

    _next(coordinator, entity, can2=[EEC1, _dm1(NO_FAULT)])
    event_type, attributes = entity.events[1]
    assert event_type == FAULT_CLEARED == "cleared"
    assert (attributes["spn"], attributes["first_seen"]) == (520202, seen)
    assert attributes["cleared"] is not None
    assert (len(entity.events), entity.state_writes) == (2, 2)

    # Active again: the log counts it a second time
    _next(coordinator, entity, can2=[EEC1, _dm1(RED_STOP_AGAIN)])
    event_type, attributes = entity.events[2]
    assert (event_type, attributes["count"], attributes["occurrence_count"]) == ("active", 2, 2)


def test_each_event_gets_a_state_of_its_own():
    """Two faults in one payload: an automation triggers on each state."""
    coordinator = _coordinator()
    entity = _fault_event(coordinator)
    events_at_each_write = []
    entity.async_write_ha_state = lambda: events_at_each_write.append(len(entity.events))

    _next(coordinator, entity, can2=[EEC1, _dm1(RED_STOP), _dm1(COOLANT, OTHER_DM1)])
    assert [(kind, attributes["spn"]) for kind, attributes in entity.events] == [
        ("active", 520202),
        ("active", 110),
    ]
    assert events_at_each_write == [1, 2]


def test_a_change_of_an_active_fault_is_no_event():
    coordinator = _coordinator()
    entity = _fault_event(coordinator)
    _next(coordinator, entity, can2=[EEC1, _dm1(RED_STOP)])
    _next(coordinator, entity, can2=[EEC1, _dm1(RED_STOP_AGAIN)])
    assert coordinator.get_port_faults("can2").revision == 2
    assert (len(entity.events), entity.state_writes) == (1, 1)


def test_no_state_is_written_without_an_event():
    coordinator = _coordinator()
    entity = _fault_event(coordinator)
    for _ in range(3):
        _next(coordinator, entity, can2=[EEC1, _dm1(NO_FAULT)])
    coordinator._mark_device_offline()
    entity._handle_coordinator_update()
    assert entity.state_writes == 0
    assert not hasattr(entity, "events")


def test_an_event_needs_no_dm1_signal_and_no_other_entity():
    coordinator = _coordinator(_entry(selected=()))
    entity = _fault_event(coordinator)
    _next(coordinator, entity, can2=[EEC1, _dm1(RED_STOP)])
    assert [kind for kind, _ in entity.events] == ["active"]


def test_a_multi_packet_dm1_is_an_event_without_a_fault_number():
    coordinator = _coordinator()
    entity = _fault_event(coordinator)
    _next(coordinator, entity, can2=[EEC1, BAM_3_FAULTS])
    [(event_type, attributes)] = entity.events
    assert event_type == "active"
    assert (attributes["spn"], attributes["fmi"]) == (None, None)
    assert attributes["description"] == "3 Active Faults (details not decoded)"


def test_the_event_of_another_port_is_not_this_ports():
    coordinator = _coordinator()
    can1 = _fault_event(coordinator, "can1")
    _next(coordinator, can1, can1=[EEC1, _dm1(NO_FAULT)], can2=[EEC1, _dm1(RED_STOP)])
    assert (can1.state_writes, hasattr(can1, "events")) == (0, False)


def test_a_fault_in_a_payload_before_the_entities_is_an_event_once_the_logs_are_fed():
    """The coordinator subscribes before the platforms add their entities.

    Nothing is done while the entity is added: Home Assistant drops a state
    that is written then, and the event would be one that no trigger sees.
    """
    coordinator = _coordinator(logging=False)
    _send(coordinator, can2=[EEC1, _dm1(RED_STOP)])
    entity = _fault_event(coordinator)
    asyncio.run(entity.async_added_to_hass())
    entity._handle_coordinator_update()
    assert (entity.state_writes, hasattr(entity, "events")) == (0, False)

    coordinator.async_start_fault_logging()  # setup does, with the platforms in place
    assert coordinator.listener_updates == 1
    entity._handle_coordinator_update()
    assert [kind for kind, _ in entity.events] == ["active"]
    assert entity.state_writes == 1
    # ...once
    entity._handle_coordinator_update()
    assert (len(entity.events), entity.state_writes) == (1, 1)


def test_an_event_that_cannot_be_made_does_not_cost_the_next(caplog):
    """Both are taken from the log in one go, so the second would be lost for good."""
    coordinator = _coordinator()
    entity = _fault_event(coordinator)
    entity.entity_id = "event.main_engine_fault_event"
    made = SenquipFaultEvent._trigger_event

    def fail_on_the_engine(event_type, attributes=None):
        if attributes["source_address"] == 0:
            raise ValueError("refused")
        made(entity, event_type, attributes)

    entity._trigger_event = fail_on_the_engine
    _next(coordinator, entity, can2=[EEC1, _dm1(RED_STOP), _dm1(COOLANT, OTHER_DM1)])
    assert [(kind, attributes["spn"]) for kind, attributes in entity.events] == [("active", 110)]
    assert entity.state_writes == 1
    assert "Could not make an event of a fault on event.main_engine_fault_event" in caplog.text


def test_a_bus_event_that_cannot_be_fired_does_not_cost_the_next(caplog):
    coordinator = _coordinator()
    history = SenquipDM1FaultHistorySensor(coordinator, "can2", DEVICE, "Main engine")
    fired = []

    def fail_on_the_engine(event_type, data):
        if data["source_address"] == 0:
            raise ValueError("refused")
        fired.append(data["spn"])

    coordinator.hass.bus.async_fire.side_effect = fail_on_the_engine
    _next(coordinator, history, can2=[EEC1, _dm1(RED_STOP), _dm1(COOLANT, OTHER_DM1)])
    assert fired == [110]
    assert f"Could not fire {EVENT_DM1_FAULT} for a fault on can2" in caplog.text


def test_the_fault_entities_have_no_add_hook_of_their_own():
    """So Home Assistant changes their entity IDs in place, with no opt-in."""
    for cls in (SenquipFaultEvent, SenquipDM1FaultHistorySensor, SenquipCANFaultSensor):
        for hook in ("async_added_to_hass", "async_will_remove_from_hass"):
            assert all(hook not in vars(base) for base in cls.__mro__ if "senquip" in base.__module__)


def test_a_fault_that_was_active_before_the_restart_is_no_new_event():
    coordinator = _coordinator()
    _send(coordinator, can2=[EEC1, _dm1(RED_STOP)])
    asyncio.run(coordinator.async_save_fault_logs())

    restarted = _coordinator()
    asyncio.run(restarted.async_load_fault_logs())
    entity = _fault_event(restarted)
    _next(restarted, entity, can2=[EEC1, _dm1(RED_STOP)])
    assert not hasattr(entity, "events")
    _next(restarted, entity, can2=[EEC1, _dm1(NO_FAULT)])
    assert [kind for kind, _ in entity.events] == ["cleared"]


@pytest.mark.parametrize("history_first", [True, False])
def test_the_bus_event_and_the_entity_each_tell_of_every_fault_once(history_first):
    """Both read the one log; neither takes a transition from the other."""
    coordinator = _coordinator()
    entity = _fault_event(coordinator)
    history = SenquipDM1FaultHistorySensor(coordinator, "can2", DEVICE, "Main engine")
    readers = [history, entity] if history_first else [entity, history]

    def fired() -> list[str]:
        return [
            call.args[1]["status"]
            for call in coordinator.hass.bus.async_fire.call_args_list
            if call.args[0] == EVENT_DM1_FAULT
        ]

    for data, expected in ((RED_STOP, ["active"]), (NO_FAULT, ["active", "cleared"])):
        _send(coordinator, can2=[EEC1, _dm1(data)])
        for _ in range(2):  # a second update, as when the Senquip goes offline
            for reader in readers:
                reader._handle_coordinator_update()
        assert fired() == expected
        assert [kind for kind, _ in entity.events] == expected


def test_an_event_stays_while_the_port_has_no_data():
    """Going unavailable and back would be two state changes that are no event."""
    coordinator = _coordinator()
    entity = _fault_event(coordinator)
    assert entity.available is True
    _next(coordinator, entity, can2=[EEC1, _dm1(RED_STOP)])
    coordinator._mark_device_offline()
    assert entity.available is True


def test_the_fault_event_entity_is_keyed_and_belongs_to_its_port():
    entity = _fault_event(_coordinator())
    assert entity._attr_event_types == ["active", "cleared"]
    assert entity._attr_translation_key == "fault"
    assert entity._attr_has_entity_name is True
    assert "_attr_name" not in vars(entity)
    assert entity._attr_unique_id == f"{DEVICE}_can2_fault_event"
    assert entity._attr_device_info["identifiers"] == {(DOMAIN, f"{DEVICE}_can2")}
    assert entity._attr_device_info["name"] == "Main engine"
    assert entity.should_poll is False


def test_every_j1939_port_gets_a_fault_event_entity():
    added = _added(event, _entry(names={"can2": "Main engine"}))
    assert [type(entity) for entity in added] == [SenquipFaultEvent, SenquipFaultEvent]
    assert [entity._attr_unique_id for entity in added] == [
        f"{DEVICE}_can1_fault_event",
        f"{DEVICE}_can2_fault_event",
    ]
    # A port without a name is called as its Senquip is
    assert [entity._attr_device_info["name"] for entity in added] == [NAME, "Main engine"]
    assert {entity._attr_device_info["via_device_id"] for entity in added} == {"device-id-1"}


def test_without_a_registered_senquip_the_entities_are_not_linked():
    for platform in (binary_sensor, event):
        for entity in _added(platform, _entry(), registry_id=None):
            assert "via_device_id" not in entity._attr_device_info


# ── Their texts ─────────────────────────────────────────────────────────


def _json(name: str) -> dict:
    return json.loads((ROOT / name).read_text(encoding="utf-8"))["entity"]


def test_the_fault_entities_have_their_texts():
    texts = _json("translations/en.json")
    assert texts["binary_sensor"] == {"fault": {"name": "Fault"}}
    assert set(texts["event"]) == {"fault"}
    assert texts["event"]["fault"]["name"] == "Fault Event"
    # A text for each event type, and for nothing else
    assert texts["event"]["fault"]["state_attributes"]["event_type"]["state"] == {
        "active": "Fault active",
        "cleared": "Fault cleared",
    }
    assert set(SenquipFaultEvent._attr_event_types) == {"active", "cleared"}


def test_the_fault_event_has_an_icon_and_the_fault_sensor_that_of_its_class():
    icons = _json("icons.json")
    assert icons["event"] == {"fault": {"default": "mdi:alert-decagram-outline"}}
    assert "binary_sensor" not in icons
