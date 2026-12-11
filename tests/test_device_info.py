"""Device info of the Senquip and its port sub-devices, across Home Assistant versions.

Home Assistant 2026.8 added `via_device_id` and deprecated `via_device`. From
2026.9 an entity that still passes `via_device` is refused when it is added
after its platform has waited for something. Seen on 2026.12.1: with DM1
selected on both CAN ports, the second port's fault history sensor was never
added ("Error adding entity None for domain sensor with platform senquip").
"""

import asyncio
from dataclasses import KW_ONLY, dataclass
from typing import TypedDict

import pytest

from custom_components.senquip import binary_sensor, device, sensor
from custom_components.senquip.const import (
    CONF_DEVICE_ID,
    CONF_DEVICE_NAME,
    CONF_PORT_CONFIGS,
    CONF_SELECTED_SIGNALS,
    DOMAIN,
    build_default_port_configs,
    serialize_port_configs,
)
from custom_components.senquip.sensor import SenquipDM1FaultHistorySensor
from tests.ha_stubs import DEVICE_REGISTRY, ConfigEntry, Store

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


class _TypedDictFrom2026_8(TypedDict, total=False):
    """DeviceInfo of 2026.8 to 2026.10: both keys, `via_device` deprecated."""

    identifiers: set
    name: str
    manufacturer: str
    model: str
    via_device: tuple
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
def _clean():
    DEVICE_REGISTRY.clear()
    Store.saved.clear()
    yield
    DEVICE_REGISTRY.clear()
    Store.saved.clear()


@pytest.fixture(params=[_TypedDictFrom2026_8, _DataclassFrom2026_11], ids=["2026.8", "2026.11"])
def with_via_device_id(request, monkeypatch):
    """A Home Assistant whose DeviceInfo takes `via_device_id`."""
    monkeypatch.setattr(device, "DeviceInfo", request.param)


class TestLinkToTheSenquip:
    def test_before_2026_8_the_link_is_the_identifier(self, monkeypatch):
        monkeypatch.setattr(device, "DeviceInfo", _TypedDictBefore2026_8)
        info = device.port_device_info(DEVICE, NAME, "can2", "device-id-1")
        assert info["via_device"] == (DOMAIN, DEVICE)
        assert "via_device_id" not in info

    def test_the_test_stub_counts_as_an_old_home_assistant(self):
        info = device.port_device_info(DEVICE, NAME, "can2", "device-id-1")
        assert info["via_device"] == (DOMAIN, DEVICE)
        assert "via_device_id" not in info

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
        assert ("via_device" in info) == (identifier != DEVICE)


class _Hass:
    def __init__(self, coordinator) -> None:
        self.data = {DOMAIN: {"test_entry": coordinator}}


class _Coordinator:
    """Both CAN ports are J1939, as on the vessel."""

    hass = None
    data = None

    def get_can_runtime(self, port_id):
        from custom_components.senquip.can_protocols.j1939.protocol import J1939CANProtocol

        protocol = J1939CANProtocol()
        return protocol, protocol.build_decoder([])[0]

    def get_dm1_reports(self, port_id):
        return []


def _entry() -> ConfigEntry:
    ports = build_default_port_configs({"internal": True, "can1": True, "can2": True})
    return ConfigEntry(
        data={
            CONF_DEVICE_ID: DEVICE,
            CONF_DEVICE_NAME: NAME,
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


def _set_up(platform) -> list:
    added: list = []
    asyncio.run(platform.async_setup_entry(_Hass(_Coordinator()), _entry(), added.extend))
    return added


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

    def test_both_platforms_get_the_same_device(self):
        assert device.async_register_base_device(None, _entry()) == (
            device.async_register_base_device(None, _entry())
        )
        assert len(DEVICE_REGISTRY.devices) == 1

    def test_a_refusing_registry_does_not_stop_the_platform(self, monkeypatch, caplog):
        def refuse(**kwargs):
            raise TypeError("async_get_or_create() got unexpected keyword arguments")

        monkeypatch.setattr(DEVICE_REGISTRY, "async_get_or_create", refuse)
        assert device.async_register_base_device(None, _entry()) is None
        assert "Could not register the Senquip" in caplog.text
        assert len(_set_up(sensor)) == 7


class TestPlatformEntities:
    @pytest.mark.parametrize("platform, count", [(sensor, 7), (binary_sensor, 5)])
    def test_no_entity_passes_the_deprecated_link(self, with_via_device_id, platform, count):
        """Each one links to the registered Senquip by its registry ID.

        `via_device` on any of them is refused by Home Assistant 2026.9 on
        once the platform has waited, which the first fault history sensor
        does when it reads its log.
        """
        entities = _set_up(platform)
        assert len(entities) == count
        [registry_id] = DEVICE_REGISTRY.devices
        for entity in entities:
            info = entity._attr_device_info
            assert _field(info, "via_device") is None
            assert _field(info, "via_device_id") == (
                registry_id if _is_port_device(info) else None
            )

    def test_both_fault_history_sensors_are_linked(self, with_via_device_id):
        histories = [e for e in _set_up(sensor) if isinstance(e, SenquipDM1FaultHistorySensor)]
        assert [_field(e._attr_device_info, "identifiers") for e in histories] == [
            {(DOMAIN, f"{DEVICE}_can1")},
            {(DOMAIN, f"{DEVICE}_can2")},
        ]
        assert {_field(e._attr_device_info, "via_device_id") for e in histories} == set(
            DEVICE_REGISTRY.devices
        )

    def test_the_senquip_is_registered_before_any_entity_is_built(self, with_via_device_id):
        """`via_device_id` must name a device that is already in the registry."""
        _set_up(binary_sensor)
        [registered] = DEVICE_REGISTRY.devices.values()
        assert registered.identifiers == {(DOMAIN, DEVICE)}

    def test_old_home_assistant_keeps_the_identifier_link(self):
        for entity in _set_up(sensor) + _set_up(binary_sensor):
            info = entity._attr_device_info
            assert "via_device_id" not in info
            assert info.get("via_device") == ((DOMAIN, DEVICE) if _is_port_device(info) else None)
