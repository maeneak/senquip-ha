"""Fixtures for the tests that run in a real Home Assistant core.

These tests need Home Assistant installed, so they run on Linux (or WSL)
and on their own: ``pytest tests_ha``. The tests in ``tests/`` replace
Home Assistant with stubs and cannot share a run with these.

Everything here is Home Assistant's own: the core, the registries, the
config entry state machine, the flow managers and the entity platforms.
Only the MQTT transport is replaced, at the two functions the integration
calls (see ``FakeMqtt``). The usual pytest plugin for custom integrations
is not used: at the time of writing its newest release was built for Home
Assistant 2026.10 and does not load on 2026.12.
"""

from __future__ import annotations

import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent

if "homeassistant" in sys.modules and not hasattr(sys.modules["homeassistant"], "__file__"):
    raise RuntimeError(
        "The stubs of tests/ are loaded. Run the real-core tests on their own: pytest tests_ha"
    )
# Home Assistant finds the integration as the package custom_components.senquip
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

import json  # noqa: E402
import time  # noqa: E402
from collections.abc import AsyncIterator  # noqa: E402
from typing import Any  # noqa: E402

import pytest  # noqa: E402
from homeassistant import bootstrap, config_entries, loader  # noqa: E402
from homeassistant.components import mqtt as ha_mqtt  # noqa: E402
from homeassistant.components.mqtt.models import ReceiveMessage  # noqa: E402
from homeassistant.core import CoreState, HomeAssistant  # noqa: E402
from paho.mqtt.client import topic_matches_sub  # noqa: E402


def storage_file(config_dir: Path, key: str, data: Any) -> Path:
    """Write a .storage file as Home Assistant's Store does."""
    path = config_dir / ".storage" / key
    path.parent.mkdir(exist_ok=True)
    path.write_text(
        json.dumps({"version": 1, "minor_version": 1, "key": key, "data": data}), encoding="utf-8"
    )
    return path


@pytest.fixture
async def hass(request: pytest.FixtureRequest, tmp_path: Path) -> AsyncIterator[HomeAssistant]:
    """A Home Assistant core on a new config folder, as far as its start-up
    goes before the integrations are set up: registries, storage, restore state.

    ``@pytest.mark.storage({key: data})`` puts .storage files there first,
    as a core that is started again finds them.
    """
    marker = request.node.get_closest_marker("storage")
    for key, data in (marker.args[0] if marker else {}).items():
        storage_file(tmp_path, key, data)
    hass = HomeAssistant(str(tmp_path))
    # As Home Assistant's own test fixture does. Without it the core installs
    # what the MQTT integration requires with pip, in every test, into the
    # environment the tests run in
    hass.config.skip_pip = True
    loader.async_setup(hass)
    hass.config_entries = config_entries.ConfigEntries(hass, {})
    assert await bootstrap.async_load_base_functionality(hass) is not False
    await hass.config_entries.async_initialize()
    # A core that has started, which is when an entry is mostly set up or
    # reloaded. A test of the start itself sets the state back first
    hass.set_state(CoreState.running)
    yield hass
    await hass.async_stop(force=True)


class RunawayFlow(BaseException):
    """A flow asked for the MQTT client over and over.

    Not an ``Exception``, so that the flow's own error handling lets it
    through and the test fails where it would otherwise never end.
    """


class FakeMqtt:
    """Stands in for the MQTT integration's client.

    ``available`` is the answer to "is there a client". ``publish`` hands a
    message to every subscription its topic matches, wildcards included, as
    the broker would.
    """

    def __init__(self) -> None:
        self.available = True
        self.client_checks = 0
        self.subscriptions: dict[str, list[Any]] = {}

    async def async_wait_for_mqtt_client(self, hass: HomeAssistant) -> bool:
        self.client_checks += 1
        if self.client_checks > 100:
            raise RunawayFlow("asked for the MQTT client more than 100 times")
        return self.available

    async def async_subscribe(self, hass, topic, msg_callback, qos=0, *args, **kwargs):
        self.subscriptions.setdefault(topic, []).append(msg_callback)
        return lambda: self.subscriptions[topic].remove(msg_callback)

    def subscribed(self, topic: str) -> int:
        """How many subscriptions were made with exactly this topic."""
        return len(self.subscriptions.get(topic, []))

    def publish(self, topic: str, payload: Any) -> None:
        text = payload if isinstance(payload, str) else json.dumps(payload)
        for subscribed_topic, callbacks in list(self.subscriptions.items()):
            if not topic_matches_sub(subscribed_topic, topic):
                continue
            message = ReceiveMessage(topic, text, 0, False, subscribed_topic, time.time())
            for msg_callback in list(callbacks):
                msg_callback(message)


@pytest.fixture
def mqtt(hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch) -> FakeMqtt:
    """The MQTT integration counts as set up, with a client this test drives."""
    fake = FakeMqtt()
    monkeypatch.setattr(ha_mqtt, "async_wait_for_mqtt_client", fake.async_wait_for_mqtt_client)
    monkeypatch.setattr(ha_mqtt, "async_subscribe", fake.async_subscribe)
    # The integration depends on mqtt; this keeps Home Assistant from
    # setting the real one up, which needs a broker
    hass.config.components.add("mqtt")
    return fake
