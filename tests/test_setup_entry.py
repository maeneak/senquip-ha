"""async_setup_entry with and without an MQTT client."""

import asyncio
from types import SimpleNamespace

import pytest

import custom_components.senquip as integration
from custom_components.senquip.const import (
    CONF_DEVICE_ID,
    CONF_MQTT_TOPIC,
    CONF_PORT_CONFIGS,
    CONF_SELECTED_SIGNALS,
    DOMAIN,
    PLATFORMS,
    build_default_port_configs,
    serialize_port_configs,
)
from tests.ha_stubs import ConfigEntry, ConfigEntryNotReady, Store

TOPIC = "senquip/quad/pt/json"


class _Hass:
    def __init__(self) -> None:
        self.data = {}
        self.forwarded = []
        self.config_entries = SimpleNamespace(
            async_forward_entry_setups=self._forward, async_update_entry=lambda *a, **k: True
        )

    async def async_add_executor_job(self, func, *args):
        return func(*args)

    async def _forward(self, entry, platforms) -> None:
        self.forwarded.append((entry.entry_id, list(platforms)))


@pytest.fixture(autouse=True)
def _empty_storage():
    Store.saved.clear()
    yield
    Store.saved.clear()


def _entry() -> ConfigEntry:
    return ConfigEntry(
        data={
            CONF_DEVICE_ID: "HD2EKH27F",
            CONF_MQTT_TOPIC: TOPIC,
            CONF_SELECTED_SIGNALS: ["internal.main.vin"],
            CONF_PORT_CONFIGS: serialize_port_configs(build_default_port_configs({"internal": True})),
        }
    )


def _mqtt(monkeypatch, *, available: bool) -> list[str]:
    subscribed: list[str] = []

    async def wait_for_client(hass) -> bool:
        return available

    async def subscribe(hass, topic, callback, qos=0):
        subscribed.append(topic)
        return lambda: None

    monkeypatch.setattr(integration.mqtt, "async_wait_for_mqtt_client", wait_for_client)
    monkeypatch.setattr(integration.mqtt, "async_subscribe", subscribe)
    return subscribed


def test_setup_is_tried_again_when_mqtt_is_not_available(monkeypatch):
    subscribed = _mqtt(monkeypatch, available=False)
    hass = _Hass()

    with pytest.raises(ConfigEntryNotReady, match="MQTT client not available"):
        asyncio.run(integration.async_setup_entry(hass, _entry()))

    # Nothing is left behind that would make the entry look loaded
    assert subscribed == []
    assert hass.forwarded == []
    assert hass.data.get(DOMAIN, {}) == {}


def test_setup_subscribes_and_loads_the_platforms(monkeypatch):
    subscribed = _mqtt(monkeypatch, available=True)
    hass = _Hass()
    entry = _entry()

    assert asyncio.run(integration.async_setup_entry(hass, entry)) is True

    assert subscribed == [TOPIC]
    assert hass.forwarded == [(entry.entry_id, list(PLATFORMS))]
    assert isinstance(hass.data[DOMAIN][entry.entry_id], integration.SenquipDataCoordinator)
