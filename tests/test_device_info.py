"""Device info of the Senquip and its port sub-devices.

A port sub-device links to its Senquip by `via_device_id`, the registry ID
of the Senquip's device. The older `via_device` identifier is never passed:
Home Assistant refuses an entity that passes it when the entity is added
after its platform has waited for something. Seen on 2026.12.1: with DM1
selected on both CAN ports, the second port's fault history sensor was never
added ("Error adding entity None for domain sensor with platform senquip").
"""

import asyncio
import importlib
import pkgutil
from dataclasses import KW_ONLY, dataclass
from types import SimpleNamespace

import pytest

import custom_components.senquip as integration
from custom_components.senquip import binary_sensor, device, event, sensor
from custom_components.senquip.const import (
    CONF_DEVICE_ID,
    CONF_DEVICE_NAME,
    CONF_MQTT_TOPIC,
    CONF_PORT_CONFIGS,
    CONF_SELECTED_SIGNALS,
    DOMAIN,
    build_default_port_configs,
    serialize_port_configs,
)
from custom_components.senquip.sensor import SenquipDM1FaultHistorySensor
from tests.ha_stubs import DEVICE_REGISTRY, ConfigEntry, Store
from tests.ha_stubs import DeviceInfo as _DictStub

DEVICE = "DEMOSTBD1"
NAME = "Starboard Senquip Quad"
_UNSET = object()


@dataclass(eq=False, slots=True)
class _Dataclass:
    """DeviceInfo as Home Assistant has it: a dataclass that still has the deprecated field."""

    _: KW_ONLY
    identifiers: object = _UNSET
    manufacturer: object = _UNSET
    model: object = _UNSET
    name: object = _UNSET
    via_device_id: object = _UNSET
    via_device: object = _UNSET


def _field(info, name):
    """A device info field, or None when it is not set (dict or dataclass)."""
    if isinstance(info, dict):
        return info.get(name)
    value = getattr(info, name)
    return None if value is _UNSET else value


@pytest.fixture(autouse=True)
def _empty_storage():
    Store.saved.clear()
    yield
    Store.saved.clear()


@pytest.fixture(autouse=True)
def _mqtt_client(monkeypatch):
    """An MQTT client that is there and takes the subscription."""

    async def wait_for_client(hass) -> bool:
        return True

    async def subscribe(hass, topic, callback, qos=0):
        return lambda: None

    monkeypatch.setattr(integration.mqtt, "async_wait_for_mqtt_client", wait_for_client)
    monkeypatch.setattr(integration.mqtt, "async_subscribe", subscribe)


@pytest.fixture(params=[_Dataclass, _DictStub], ids=["dataclass", "dict"])
def with_via_device_id(request, monkeypatch):
    """DeviceInfo as the dataclass Home Assistant has, and as the test stub."""
    monkeypatch.setattr(device, "DeviceInfo", request.param)


class TestLinkToTheSenquip:
    def test_the_link_is_the_registry_id(self, with_via_device_id):
        info = device.port_device_info(DEVICE, NAME, "can2", "device-id-1")
        assert _field(info, "via_device_id") == "device-id-1"
        assert _field(info, "via_device") is None

    def test_no_link_without_a_registry_id(self, with_via_device_id):
        """The deprecated key is never a fallback: it is what loses entities.

        The field is left unset, not set to None, so a link that the registry
        already has is not taken away.
        """
        info = device.port_device_info(DEVICE, NAME, "can2", None)
        assert _field(info, "via_device_id") is None
        assert _field(info, "via_device") is None
        if isinstance(info, _Dataclass):
            assert info.via_device_id is _UNSET
        else:
            assert "via_device_id" not in info

    def test_the_senquip_itself_has_no_link(self, with_via_device_id):
        info = device.base_device_info(DEVICE, NAME)
        assert _field(info, "identifiers") == {(DOMAIN, DEVICE)}
        assert _field(info, "model") == "QUAD-C2"
        assert _field(info, "via_device_id") is None
        assert _field(info, "via_device") is None

    def test_port_sub_device_fields(self):
        info = device.port_device_info(DEVICE, NAME, "can2")
        assert info["identifiers"] == {(DOMAIN, f"{DEVICE}_can2")}
        assert info["name"] == NAME
        assert info["model"] == "CAN 2"
        assert info["manufacturer"] == "Senquip"


class TestDeviceOfASignal:
    @pytest.mark.parametrize(
        "signal_key, identifier",
        [
            ("can.can1.j1939.spn190", f"{DEVICE}_can1"),
            ("can.can2.j1939.dm1.fault_history", f"{DEVICE}_can2"),
            ("can.can2.nmea2000.raw.127488", f"{DEVICE}_can2"),
            ("serial.serial1.value", f"{DEVICE}_serial1"),
            ("internal.main.vin", DEVICE),
            ("event.main.last", DEVICE),
            ("internal.internal.vin", DEVICE),
            ("can.can9.j1939.spn190", DEVICE),  # not a known port
            ("odd", DEVICE),
        ],
    )
    def test_device(self, signal_key, identifier):
        info = device.signal_device_info(signal_key, DEVICE, NAME, "device-id-1")
        assert info["identifiers"] == {(DOMAIN, identifier)}
        assert info.get("via_device_id") == ("device-id-1" if identifier != DEVICE else None)


PLATFORM_MODULES = {"sensor": sensor, "binary_sensor": binary_sensor, "event": event}


class _Hass:
    """Loads the platforms where Home Assistant does: from `async_setup_entry`."""

    def __init__(self) -> None:
        self.data = {}
        self.added: dict[str, list] = {}
        self.config_entries = SimpleNamespace(
            async_forward_entry_setups=self._forward, async_update_entry=lambda *a, **k: True
        )

    async def async_add_executor_job(self, func, *args):
        return func(*args)

    async def _forward(self, entry, platforms) -> None:
        for name in platforms:
            await PLATFORM_MODULES[name].async_setup_entry(
                self, entry, self.added.setdefault(name, []).extend
            )

    @property
    def entities(self) -> list:
        return self.added["sensor"] + self.added["binary_sensor"] + self.added["event"]


def _entry() -> ConfigEntry:
    """Both CAN ports are J1939, so each has its fault entities."""
    ports = build_default_port_configs({"internal": True, "can1": True, "can2": True})
    return ConfigEntry(
        data={
            CONF_DEVICE_ID: DEVICE,
            CONF_DEVICE_NAME: NAME,
            CONF_MQTT_TOPIC: "senquip/quad/stbd/json",
            CONF_SELECTED_SIGNALS: [
                "can.can1.j1939.spn190",
                "can.can1.j1939.dm1.active_fault",
                "internal.main.vin",
                "can.can2.j1939.spn190",
                "can.can2.j1939.dm1.active_fault",
            ],
            CONF_PORT_CONFIGS: serialize_port_configs(ports),
        }
    )


def _set_up(hass: _Hass | None = None, entry: ConfigEntry | None = None) -> _Hass:
    """Set the entry up as Home Assistant does, platforms included."""
    hass = hass or _Hass()
    assert asyncio.run(integration.async_setup_entry(hass, entry or _entry())) is True
    return hass


def _is_port_device(info) -> bool:
    return _field(info, "identifiers") != {(DOMAIN, DEVICE)}


class TestRegisteringTheSenquip:
    def test_registered_with_its_identifier(self):
        registry_id = device.async_register_base_device(None, _entry())
        registered = DEVICE_REGISTRY.devices[registry_id]
        assert registered.identifiers == {(DOMAIN, DEVICE)}
        assert registered.config_entry_id == "test_entry"
        assert (registered.name, registered.manufacturer, registered.model) == (
            NAME,
            "Senquip",
            "QUAD-C2",
        )

    def test_registering_again_gives_the_same_device(self):
        registry_id = device.async_register_base_device(None, _entry())
        renamed = _entry()
        renamed.data[CONF_DEVICE_NAME] = "Renamed Senquip"

        assert device.async_register_base_device(None, renamed) == registry_id
        assert list(DEVICE_REGISTRY.devices) == [registry_id]
        assert DEVICE_REGISTRY.devices[registry_id].name == "Renamed Senquip"

    def test_an_entry_without_a_name_is_not_a_registry_refusal(self, caplog):
        entry = _entry()
        del entry.data[CONF_DEVICE_NAME]
        with pytest.raises(KeyError):
            device.async_register_base_device(None, entry)
        assert "Could not register the Senquip" not in caplog.text

    def test_setup_registers_it_once_before_the_platforms(self):
        """`via_device_id` must name a device that is already in the registry."""
        hass = _Hass()
        seen = []
        forward = hass.config_entries.async_forward_entry_setups

        async def look_then_forward(entry, platforms) -> None:
            coordinator = entry.runtime_data
            seen.append((dict(DEVICE_REGISTRY.devices), coordinator.base_device_registry_id))
            await forward(entry, platforms)

        hass.config_entries.async_forward_entry_setups = look_then_forward
        _set_up(hass)

        # The event platform is set up after the others
        (devices, registry_id), _ = seen
        assert list(devices) == [registry_id]
        assert devices[registry_id].identifiers == {(DOMAIN, DEVICE)}
        assert list(DEVICE_REGISTRY.devices) == [registry_id]

    def test_a_refusing_registry_costs_the_link_and_no_entity(
        self, with_via_device_id, monkeypatch, caplog
    ):
        def refuse(**kwargs):
            raise TypeError("async_get_or_create() got unexpected keyword arguments")

        monkeypatch.setattr(DEVICE_REGISTRY, "async_get_or_create", refuse)
        entry = _entry()
        hass = _set_up(entry=entry)

        assert caplog.text.count("Could not register the Senquip") == 1
        assert entry.runtime_data.base_device_registry_id is None
        assert {name: len(added) for name, added in hass.added.items()} == {
            "sensor": 7,
            "binary_sensor": 7,
            "event": 2,
        }
        for entity in hass.entities:
            assert _field(entity._attr_device_info, "via_device_id") is None
            assert _field(entity._attr_device_info, "via_device") is None


def _integration_classes() -> set[type]:
    """Every class that a module of the integration defines."""
    modules = [integration]
    for info in pkgutil.walk_packages(integration.__path__, f"{integration.__name__}."):
        modules.append(importlib.import_module(info.name))
    return {
        member
        for module in modules
        for member in vars(module).values()
        if isinstance(member, type) and member.__module__ == module.__name__
    }


class TestPlatformEntities:
    @pytest.mark.parametrize(
        "platform, count", [("sensor", 7), ("binary_sensor", 7), ("event", 2)]
    )
    def test_no_entity_passes_the_deprecated_link(self, with_via_device_id, platform, count):
        """Each one links to the registered Senquip by its registry ID.

        `via_device` on any of them is refused by Home Assistant once the
        platform has waited, which the first fault history sensor did when
        it read its log (the coordinator reads the logs now, before the
        platforms are loaded).
        """
        entities = _set_up().added[platform]
        assert len(entities) == count
        [registry_id] = DEVICE_REGISTRY.devices
        for entity in entities:
            info = entity._attr_device_info
            assert _field(info, "via_device") is None
            assert _field(info, "via_device_id") == (
                registry_id if _is_port_device(info) else None
            )

    def test_no_entity_is_polled(self):
        """Every entity gets its data from the coordinator."""
        entities = _set_up().entities
        assert len(entities) == 16
        assert [entity for entity in entities if entity.should_poll] == []

    def test_a_class_with_add_or_remove_hooks_takes_a_new_entity_id_in_place(self):
        """Home Assistant's rule for custom integrations, until 2027.11.

        An entity whose class defines one of these hooks is removed and added
        again when its entity ID is changed, unless that class or a subclass
        of it defines ``async_entity_id_changed``. Checked for every class in
        the integration, not only for those that a test happens to create.
        No class has such a hook since 0.19.0: the fault history sensor had
        both until the coordinator took over its log.
        """
        hooks = (
            "async_prepare_to_add_to_hass",
            "async_added_to_hass",
            "async_will_remove_from_hass",
        )
        classes = _integration_classes()
        # Home Assistant applies the rule to the class of the entity itself
        leaves = [
            cls
            for cls in classes
            # Not issubclass: some of the classes are typing protocols
            if not any(other is not cls and cls in other.__mro__ for other in classes)
        ]
        for leaf in leaves:
            own = [cls for cls in leaf.__mro__ if cls in classes]
            opted_in = [cls for cls in own if "async_entity_id_changed" in cls.__dict__]
            for cls in own:
                if any(hook in cls.__dict__ for hook in hooks):
                    assert any(cls in owner.__mro__ for owner in opted_in), cls.__name__
        # The entity classes are among those that were checked
        assert SenquipDM1FaultHistorySensor in leaves

    def test_both_fault_history_sensors_are_linked(self, with_via_device_id):
        histories = [
            e for e in _set_up().added["sensor"] if isinstance(e, SenquipDM1FaultHistorySensor)
        ]
        assert [_field(e._attr_device_info, "identifiers") for e in histories] == [
            {(DOMAIN, f"{DEVICE}_can1")},
            {(DOMAIN, f"{DEVICE}_can2")},
        ]
        assert {_field(e._attr_device_info, "via_device_id") for e in histories} == set(
            DEVICE_REGISTRY.devices
        )
