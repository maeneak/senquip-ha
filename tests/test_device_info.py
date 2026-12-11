"""Device info of the Senquip and its port sub-devices, across Home Assistant versions.

Home Assistant 2026.8 added `via_device_id` and deprecated `via_device`. From
2026.9 an entity that still passes `via_device` is refused when it is added
after its platform has waited for something. Seen on 2026.12.1: with DM1
selected on both CAN ports, the second port's fault history sensor was never
added ("Error adding entity None for domain sensor with platform senquip").
"""

import asyncio
from dataclasses import KW_ONLY, dataclass
from types import SimpleNamespace
from typing import TypedDict

import pytest

import custom_components.senquip as integration
from custom_components.senquip import binary_sensor, device, sensor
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
from tests.ha_stubs import DeviceInfo as _UnknownShape

DEVICE = "HE8EV12LF"
NAME = "Starboard Senquip Quad"
_UNSET = object()


class _TypedDictBefore2026_8(TypedDict, total=False):
    """DeviceInfo up to 2026.7: the link is the other device's identifier."""

    identifiers: set
    name: str
    manufacturer: str
    model: str
    via_device: tuple


class _TypedDictOf2026_8(TypedDict, total=False):
    """DeviceInfo of 2026.8: both keys, `via_device` deprecated."""

    identifiers: set
    name: str
    manufacturer: str
    model: str
    via_device: tuple
    via_device_id: str


class _TypedDictFrom2026_9(TypedDict, total=False):
    """DeviceInfo of 2026.9 and 2026.10: `via_device` is no longer a key.

    It is still taken when passed, and is what gets an entity refused.
    """

    identifiers: set
    name: str
    manufacturer: str
    model: str
    via_device_id: str


@dataclass(eq=False, slots=True)
class _DataclassFrom2026_11:
    """DeviceInfo from 2026.11: a dataclass that still has the deprecated field."""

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


@pytest.fixture(
    params=[_TypedDictOf2026_8, _TypedDictFrom2026_9, _DataclassFrom2026_11, _UnknownShape],
    ids=["2026.8", "2026.9", "2026.11", "unknown"],
)
def with_via_device_id(request, monkeypatch):
    """A Home Assistant that is not known to need `via_device`.

    `unknown` is a DeviceInfo that is neither a dataclass nor a TypedDict
    (here the test stub): a later core must not get the key that loses entities.
    """
    monkeypatch.setattr(device, "DeviceInfo", request.param)


@pytest.fixture
def before_2026_8(monkeypatch):
    """A Home Assistant whose DeviceInfo only has `via_device`."""
    monkeypatch.setattr(device, "DeviceInfo", _TypedDictBefore2026_8)


class TestLinkToTheSenquip:
    def test_before_2026_8_the_link_is_the_identifier(self, before_2026_8):
        info = device.port_device_info(DEVICE, NAME, "can2", "device-id-1")
        assert info["via_device"] == (DOMAIN, DEVICE)
        assert "via_device_id" not in info

    def test_before_2026_8_the_link_needs_no_registry_id(self, before_2026_8):
        info = device.port_device_info(DEVICE, NAME, "can2", None)
        assert info["via_device"] == (DOMAIN, DEVICE)

    def test_from_2026_8_the_link_is_the_registry_id(self, with_via_device_id):
        info = device.port_device_info(DEVICE, NAME, "can2", "device-id-1")
        assert _field(info, "via_device_id") == "device-id-1"
        assert _field(info, "via_device") is None

    def test_from_2026_8_no_link_without_a_registry_id(self, with_via_device_id):
        """The deprecated key is never a fallback: it is what loses entities."""
        info = device.port_device_info(DEVICE, NAME, "can2", None)
        assert _field(info, "via_device_id") is None
        assert _field(info, "via_device") is None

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


PLATFORM_MODULES = {"sensor": sensor, "binary_sensor": binary_sensor}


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
        return self.added["sensor"] + self.added["binary_sensor"]


def _entry() -> ConfigEntry:
    """Both CAN ports are J1939 with DM1 selected, so each has a fault history sensor."""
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


def _set_up(hass: _Hass | None = None) -> _Hass:
    """Set the entry up as Home Assistant does, platforms included."""
    hass = hass or _Hass()
    assert asyncio.run(integration.async_setup_entry(hass, _entry())) is True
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
            coordinator = hass.data[DOMAIN][entry.entry_id]
            seen.append((dict(DEVICE_REGISTRY.devices), coordinator.base_device_registry_id))
            await forward(entry, platforms)

        hass.config_entries.async_forward_entry_setups = look_then_forward
        _set_up(hass)

        [(devices, registry_id)] = seen
        assert list(devices) == [registry_id]
        assert devices[registry_id].identifiers == {(DOMAIN, DEVICE)}
        assert list(DEVICE_REGISTRY.devices) == [registry_id]

    def test_a_refusing_registry_costs_the_link_and_no_entity(
        self, with_via_device_id, monkeypatch, caplog
    ):
        def refuse(**kwargs):
            raise TypeError("async_get_or_create() got unexpected keyword arguments")

        monkeypatch.setattr(DEVICE_REGISTRY, "async_get_or_create", refuse)
        hass = _set_up()

        assert caplog.text.count("Could not register the Senquip") == 1
        assert hass.data[DOMAIN]["test_entry"].base_device_registry_id is None
        assert (len(hass.added["sensor"]), len(hass.added["binary_sensor"])) == (7, 5)
        for entity in hass.entities:
            assert _field(entity._attr_device_info, "via_device_id") is None
            assert _field(entity._attr_device_info, "via_device") is None


class TestPlatformEntities:
    @pytest.mark.parametrize("platform, count", [("sensor", 7), ("binary_sensor", 5)])
    def test_no_entity_passes_the_deprecated_link(self, with_via_device_id, platform, count):
        """Each one links to the registered Senquip by its registry ID.

        `via_device` on any of them is refused by Home Assistant 2026.9 on
        once the platform has waited, which the first fault history sensor
        does when it reads its log.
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

    def test_old_home_assistant_keeps_the_identifier_link(self, before_2026_8):
        for entity in _set_up().entities:
            info = entity._attr_device_info
            assert "via_device_id" not in info
            assert info.get("via_device") == ((DOMAIN, DEVICE) if _is_port_device(info) else None)
