"""async_setup_entry with and without an MQTT client, and when a platform fails."""

import asyncio
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

import custom_components.senquip as integration
from custom_components.senquip.can_catalogue import (
    CAN_CATALOGUE_FORMAT,
    MAX_FRAME_AGE,
    can_catalogue_store_key,
)
from custom_components.senquip.const import (
    CONF_DEVICE_ID,
    CONF_DEVICE_NAME,
    CONF_MQTT_TOPIC,
    CONF_PORT_CONFIGS,
    CONF_SELECTED_SIGNALS,
    DOMAIN,
    PLATFORMS,
    build_default_port_configs,
    serialize_port_configs,
)
from tests.ha_stubs import DEVICE_REGISTRY, ConfigEntry, ConfigEntryNotReady, Store

TOPIC = "senquip/quad/pt/json"
DEVICE = "DEMOPORT1"
CATALOGUE_KEY = can_catalogue_store_key(DEVICE)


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
            CONF_DEVICE_ID: DEVICE,
            CONF_DEVICE_NAME: "Port Senquip Quad",
            CONF_MQTT_TOPIC: TOPIC,
            CONF_SELECTED_SIGNALS: ["internal.main.vin"],
            CONF_PORT_CONFIGS: serialize_port_configs(build_default_port_configs({"internal": True})),
        }
    )


def _mqtt(monkeypatch, *, available: bool) -> list[str]:
    """Stub MQTT; the returned list holds the topics currently subscribed."""
    subscribed: list[str] = []

    async def wait_for_client(hass) -> bool:
        return available

    async def subscribe(hass, topic, callback, qos=0):
        subscribed.append(topic)
        return lambda: subscribed.remove(topic)

    monkeypatch.setattr(integration.mqtt, "async_wait_for_mqtt_client", wait_for_client)
    monkeypatch.setattr(integration.mqtt, "async_subscribe", subscribe)
    return subscribed


def _store_an_aged_frame() -> None:
    """A recorded frame past its age limit: loading prunes it and schedules a save."""
    seen = (datetime.now(timezone.utc) - MAX_FRAME_AGE - timedelta(days=1)).isoformat()
    Store.saved[CATALOGUE_KEY] = {
        "format": CAN_CATALOGUE_FORMAT,
        "ports": {
            "can1": {
                str(0x18FEF700): {
                    "data": "FFFFFFFF4702FFFF",
                    "first_seen": seen,
                    "last_seen": seen,
                }
            }
        },
    }


def test_setup_is_tried_again_when_mqtt_is_not_available(monkeypatch):
    subscribed = _mqtt(monkeypatch, available=False)
    hass = _Hass()
    _store_an_aged_frame()
    stored = dict(Store.saved)

    def must_not_be_built(*args, **kwargs):
        raise AssertionError("a coordinator was built before MQTT was known to be available")

    # A coordinator that is built and then dropped keeps a delayed save of the
    # CAN frame history, which would land after the history is deleted
    monkeypatch.setattr(integration, "SenquipDataCoordinator", must_not_be_built)

    entry = _entry()
    with pytest.raises(ConfigEntryNotReady, match="MQTT client not available"):
        asyncio.run(integration.async_setup_entry(hass, entry))

    assert subscribed == []
    assert hass.forwarded == []
    assert not hasattr(entry, "runtime_data")
    assert Store.saved == stored


def test_failed_platform_setup_stops_the_coordinator(monkeypatch):
    subscribed = _mqtt(monkeypatch, available=True)
    hass = _Hass()
    entry = _entry()
    _store_an_aged_frame()
    built = []

    async def platform_fails(entry, platforms) -> None:
        built.append(entry.runtime_data)
        assert subscribed == [TOPIC]
        raise ImportError("cannot import name 'gone' from 'homeassistant'")

    hass.config_entries.async_forward_entry_setups = platform_fails

    with pytest.raises(ImportError):
        asyncio.run(integration.async_setup_entry(hass, entry))

    # Home Assistant does not unload an entry that failed to set up, so the
    # stopped coordinator must not stay on the entry for `Configure` or a
    # diagnostics download to find
    assert subscribed == []
    assert not hasattr(entry, "runtime_data")
    # Nothing left pending to land after a reload or removal of the entry
    Store.saved.pop(CATALOGUE_KEY)
    built[0]._catalogue_store.flush()
    assert CATALOGUE_KEY not in Store.saved


def test_setup_subscribes_and_loads_the_platforms(monkeypatch):
    subscribed = _mqtt(monkeypatch, available=True)
    hass = _Hass()
    entry = _entry()

    assert asyncio.run(integration.async_setup_entry(hass, entry)) is True

    assert subscribed == [TOPIC]
    # The event entities last: they are updated after the sensors, so a
    # fault is an event when those already show the payload it came in
    assert hass.forwarded == [
        (entry.entry_id, ["sensor", "binary_sensor"]),
        (entry.entry_id, ["event"]),
    ]
    assert [name for _, names in hass.forwarded for name in names] == list(PLATFORMS)
    coordinator = entry.runtime_data
    assert isinstance(coordinator, integration.SenquipDataCoordinator)
    # The Senquip itself is registered, for its port sub-devices to link to
    [registered] = DEVICE_REGISTRY.devices.values()
    assert registered.identifiers == {(DOMAIN, DEVICE)}
    assert coordinator.base_device_registry_id == registered.id


# ── Unloading ────────────────────────────────────────────────────────────


def _loaded(monkeypatch) -> tuple[_Hass, ConfigEntry, list[str]]:
    subscribed = _mqtt(monkeypatch, available=True)
    hass, entry = _Hass(), _entry()
    assert asyncio.run(integration.async_setup_entry(hass, entry)) is True
    assert subscribed == [TOPIC]
    return hass, entry, subscribed


def test_unload_stops_the_coordinator_after_the_platforms(monkeypatch):
    hass, entry, subscribed = _loaded(monkeypatch)
    subscribed_during_unload: list[list[str]] = []

    async def unload_platforms(_entry, platforms) -> bool:
        assert list(platforms) == list(PLATFORMS)
        subscribed_during_unload.append(list(subscribed))
        return True

    hass.config_entries.async_unload_platforms = unload_platforms

    assert asyncio.run(integration.async_unload_entry(hass, entry)) is True
    assert subscribed_during_unload == [[TOPIC]]
    # Home Assistant takes `runtime_data` off the entry after this
    assert subscribed == []


def test_failed_unload_leaves_the_coordinator_running(monkeypatch):
    """The entry stays loaded, so its entities still need their data."""
    hass, entry, subscribed = _loaded(monkeypatch)

    async def unload_platforms(_entry, _platforms) -> bool:
        return False

    hass.config_entries.async_unload_platforms = unload_platforms

    assert asyncio.run(integration.async_unload_entry(hass, entry)) is False
    assert subscribed == [TOPIC]
    assert isinstance(entry.runtime_data, integration.SenquipDataCoordinator)
