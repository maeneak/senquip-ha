"""Discovery in the setup and options flows: what each failure tells the user."""

from __future__ import annotations

import asyncio
import json
import logging
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

from custom_components.senquip import config_flow
from custom_components.senquip.config_flow import (
    SenquipConfigFlow,
    SenquipOptionsFlow,
    _DiscoveryError,
)
from custom_components.senquip.const import (
    build_default_port_configs,
    deserialize_port_configs,
    serialize_port_configs,
)
from tests.ha_stubs import start_options_flow

MQTT = "custom_components.senquip.config_flow.mqtt"
TOPIC = "senquip/one/json"
TRANSLATIONS = Path("custom_components/senquip/translations/en.json")


def _setup_flow() -> SenquipConfigFlow:
    flow = SenquipConfigFlow()
    flow.hass = object()
    flow._mqtt_topic = TOPIC
    return flow


def _options_flow(*, read_entry: bool = True) -> SenquipOptionsFlow:
    entry = SimpleNamespace(
        entry_id="one",
        data={
            "mqtt_topic": TOPIC,
            "device_id": "DEV1",
            "device_name": "Senquip One",
            "selected_signals": [],
            "port_configs": serialize_port_configs(
                build_default_port_configs({"internal": True})
            ),
        },
    )
    return start_options_flow(SenquipOptionsFlow, entry, read_entry=read_entry)


def _discover(flow, *messages: str, client: bool = True) -> list[str]:
    """Run a flow's discovery with these raw messages on the topic.

    Returns the topics still subscribed afterwards (expected: none).
    """
    subscribed: list[str] = []

    async def subscribe(hass, topic, on_message, qos=0):
        subscribed.append(topic)
        for raw in messages:
            on_message(SimpleNamespace(topic=topic, payload=raw))
        return lambda: subscribed.remove(topic)

    with (
        patch(f"{MQTT}.async_wait_for_mqtt_client", AsyncMock(return_value=client)),
        patch(f"{MQTT}.async_subscribe", new=subscribe),
    ):
        try:
            asyncio.run(flow._async_discover())
        finally:
            flow.subscribed_after = list(subscribed)
    return subscribed


def _reason(flow, *messages: str, client: bool = True) -> str:
    with pytest.raises(_DiscoveryError) as raised:
        _discover(flow, *messages, client=client)
    return raised.value.reason


def _finish_discover_step(flow, error: BaseException | None = None) -> dict:
    """Call the discover step once its task has finished behind the progress screen."""

    async def scenario() -> dict:
        task = asyncio.get_running_loop().create_future()
        if error is None:
            task.set_result(None)
        else:
            task.set_exception(error)
        flow._discovery_task = task
        flow._discovery_progress_shown = True
        return await flow.async_step_discover()

    return asyncio.run(scenario())


class _Hass:
    """Starts tasks at once, as Home Assistant's async_create_task does."""

    def __init__(self) -> None:
        self.data: dict = {}

    def async_create_task(self, coro, name=None):
        return asyncio.Task(coro, loop=asyncio.get_running_loop(), eager_start=True)

    async def async_add_executor_job(self, func, *args):
        return func(*args)


def _configure(flow, step_id: str, user_input, *messages: str, client: bool = True) -> dict:
    """Call a step the way Home Assistant's flow manager does.

    The manager follows a "progress done" result by calling the step it names
    with the same input again, until a step returns something else.
    """
    known_entries = getattr(getattr(flow, "hass", None), "config_entries", None)
    flow.hass = _Hass()
    if known_entries is not None:
        # An options flow finds its entry through these
        flow.hass.config_entries = known_entries

    async def subscribe(hass, topic, on_message, qos=0):
        for raw in messages:
            on_message(SimpleNamespace(topic=topic, payload=raw))
        return lambda: None

    async def scenario() -> dict:
        result = await getattr(flow, f"async_step_{step_id}")(user_input)
        for _ in range(5):
            if "next_step_id" not in result:
                return result
            result = await getattr(flow, f"async_step_{result['next_step_id']}")(user_input)
        raise AssertionError('the flow never left "progress done"')

    with (
        patch(f"{MQTT}.async_wait_for_mqtt_client", AsyncMock(return_value=client)),
        patch(f"{MQTT}.async_subscribe", new=subscribe),
    ):
        return asyncio.run(scenario())


# ── Why discovery failed ─────────────────────────────────────────────────


@pytest.mark.parametrize("make_flow", [_setup_flow, _options_flow])
def test_mqtt_not_ready(make_flow):
    assert _reason(make_flow(), client=False) == "mqtt_unavailable"


@pytest.mark.parametrize("make_flow", [_setup_flow, _options_flow])
def test_nothing_published_in_time(make_flow, monkeypatch):
    monkeypatch.setattr(config_flow, "DISCOVERY_TIMEOUT", 0.01)
    flow = make_flow()
    assert _reason(flow) == "no_data"
    assert flow.subscribed_after == []


@pytest.mark.parametrize("make_flow", [_setup_flow, _options_flow])
def test_only_messages_that_are_not_json_are_not_called_no_data(make_flow, monkeypatch):
    """Something did arrive: the topic carries the wrong thing."""
    monkeypatch.setattr(config_flow, "DISCOVERY_TIMEOUT", 0.01)
    flow = make_flow()
    assert _reason(flow, "hello", "{broken") == "invalid_payload"
    assert flow.subscribed_after == []


@pytest.mark.parametrize("make_flow", [_setup_flow, _options_flow])
def test_json_after_messages_that_are_not_json_is_used(make_flow):
    flow = make_flow()
    _discover(flow, "hello", json.dumps({"deviceid": "DEV1", "vin": 24.0}))
    assert flow._device_payload["vin"] == 24.0


@pytest.mark.parametrize("make_flow", [_setup_flow, _options_flow])
@pytest.mark.parametrize("message", ["[]", '"text"', "42", "[1, 2]", "null"])
def test_json_that_is_not_a_payload(make_flow, message, monkeypatch):
    monkeypatch.setattr(config_flow, "DISCOVERY_TIMEOUT", 0.01)
    assert _reason(make_flow(), message) == "invalid_payload"


@pytest.mark.parametrize(
    "payload",
    [{"vin": 24.0}, {"deviceid": None}, {"deviceid": ""}, {"deviceid": "  "}, {"deviceid": True}],
)
def test_setup_refuses_a_payload_without_a_device_id(payload):
    """It was once registered as "unknown", which a second such Senquip then hit."""
    flow = _setup_flow()
    assert _reason(flow, json.dumps(payload)) == "no_device_id"
    assert flow._device_id == ""


def test_setup_reads_the_device_id():
    flow = _setup_flow()
    _discover(flow, json.dumps({"deviceid": "DEV1", "vin": 24.0}))
    assert flow._device_id == "DEV1"
    assert flow._device_payload == {"deviceid": "DEV1", "vin": 24.0}
    assert flow.subscribed_after == []


def test_setup_accepts_a_numeric_device_id():
    flow = _setup_flow()
    _discover(flow, json.dumps({"deviceid": 12345, "vin": 24.0}))
    assert flow._device_id == "12345"


def test_setup_takes_the_newest_item_of_a_batch():
    """The item the sensors are fed from, not the oldest: its ports may be silent."""
    flow = _setup_flow()
    batch = [
        {"deviceid": "DEV1", "ts": 1005.0, "vin": 2},
        {"deviceid": "DEV1", "ts": 1010.0, "vin": 3, "can1": [{"id": 0x0CF00400, "data": "AA"}]},
        {"deviceid": "DEV1", "ts": 1000.0, "vin": 1},
    ]
    _discover(flow, json.dumps(batch))
    assert flow._device_payload["vin"] == 3
    assert flow._port_configs["can1"].active is True


def test_setup_takes_the_last_item_of_a_batch_without_times():
    flow = _setup_flow()
    _discover(flow, json.dumps([{"deviceid": "DEV1", "vin": 1}, {"deviceid": "DEV1", "vin": 2}]))
    assert flow._device_payload["vin"] == 2


def test_setup_passes_over_batch_items_that_name_no_device():
    """Among them the first item, the newest item and items that are no payload."""
    flow = _setup_flow()
    batch = [
        {"ts": 1000.0, "vin": 1},
        5,
        {"deviceid": "DEV1", "ts": 1005.0, "vin": 2},
        None,
        {"deviceid": " ", "ts": 9999.0, "vin": 9},
        {"deviceid": True, "ts": 9999.0, "vin": 9},
    ]
    _discover(flow, json.dumps(batch))
    assert flow._device_id == "DEV1"
    assert flow._device_payload["vin"] == 2


def test_setup_refuses_a_batch_in_which_no_item_names_a_device():
    flow = _setup_flow()
    assert _reason(flow, json.dumps([{"vin": 1}, 5, {"deviceid": None}])) == "no_device_id"
    assert flow._device_id == ""


def test_options_take_their_own_item_of_a_batch():
    flow = _options_flow()
    _discover(flow, json.dumps([{"deviceid": "DEV2", "vin": 1}, {"deviceid": "DEV1", "vin": 2}]))
    assert flow._live_payload == {"deviceid": "DEV1", "vin": 2}


def test_options_take_the_newest_of_their_items_in_a_batch():
    """The same item the sensors are fed from."""
    flow = _options_flow()
    batch = [
        {"deviceid": "DEV1", "ts": 1005.0, "vin": 2},
        {"deviceid": "DEV1", "ts": 1010.0, "vin": 3},
        {"deviceid": "DEV1", "ts": 1000.0, "vin": 1},
    ]
    _discover(flow, json.dumps(batch))
    assert flow._live_payload["vin"] == 3


def test_options_wait_for_their_own_senquip():
    """Two Senquips on one topic: ports and signals are not built from the other's data."""
    flow = _options_flow()
    _discover(
        flow,
        json.dumps({"deviceid": "DEV2", "vin": 1, "can1": []}),
        json.dumps([{"deviceid": "DEV2", "vin": 1}]),
        json.dumps({"deviceid": "DEV1", "vin": 2}),
    )
    assert flow._live_payload == {"deviceid": "DEV1", "vin": 2}
    assert flow.subscribed_after == []


@pytest.mark.parametrize(
    "message",
    [{"deviceid": "DEV2", "vin": 1}, [{"deviceid": "DEV2"}, {"deviceid": 7}], {"deviceid": 1}],
)
def test_options_say_when_only_another_senquip_is_heard(message, monkeypatch):
    monkeypatch.setattr(config_flow, "DISCOVERY_TIMEOUT", 0.01)
    flow = _options_flow()
    assert _reason(flow, json.dumps(message)) == "wrong_device"
    assert flow.subscribed_after == []


def test_options_match_a_numeric_device_id():
    """The entry stores the ID as text; a Senquip may send it as a number."""
    flow = _options_flow()
    flow._device_id = "12345"
    _discover(flow, json.dumps([{"deviceid": 99, "vin": 1}, {"deviceid": 12345, "vin": 2}]))
    assert flow._live_payload["vin"] == 2


def test_options_take_a_payload_that_names_no_device():
    flow = _options_flow()
    _discover(flow, json.dumps({"vin": 24.0}))
    assert flow._live_payload == {"vin": 24.0}


def test_wrong_device_is_shown_to_the_user():
    flow = _options_flow()
    done = _finish_discover_step(flow, _DiscoveryError("wrong_device"))
    assert done == {"next_step_id": "discovery_failed"}
    form = asyncio.run(flow.async_step_discovery_failed())
    assert form == {"step_id": "discovery_failed", "errors": {"base": "wrong_device"}}


# ── What the user is shown ───────────────────────────────────────────────


@pytest.mark.parametrize("make_flow", [_setup_flow, _options_flow])
@pytest.mark.parametrize("reason", ["no_data", "mqtt_unavailable", "invalid_payload"])
def test_failed_discovery_shows_its_reason(make_flow, reason):
    flow = make_flow()
    done = _finish_discover_step(flow, _DiscoveryError(reason))
    assert done == {"next_step_id": "discovery_failed"}
    assert flow._discovery_task is None

    form = asyncio.run(flow.async_step_discovery_failed())
    assert form == {"step_id": "discovery_failed", "errors": {"base": reason}}


@pytest.mark.parametrize("make_flow", [_setup_flow, _options_flow])
def test_unexpected_failure_is_logged_and_shown_as_unknown(make_flow, caplog):
    flow = make_flow()
    with caplog.at_level(logging.ERROR):
        done = _finish_discover_step(flow, ValueError("boom"))

    assert done == {"next_step_id": "discovery_failed"}
    form = asyncio.run(flow.async_step_discovery_failed())
    assert form["errors"] == {"base": "unknown"}
    logged = [r for r in caplog.records if r.exc_info and isinstance(r.exc_info[1], ValueError)]
    assert len(logged) == 1


def test_expected_failure_is_not_logged_as_an_error(caplog):
    with caplog.at_level(logging.WARNING):
        _finish_discover_step(_setup_flow(), _DiscoveryError("no_data"))
    assert caplog.records == []


def test_every_reason_has_a_text():
    strings = json.loads(TRANSLATIONS.read_text(encoding="utf-8"))
    shared = {"no_data", "mqtt_unavailable", "invalid_payload", "unknown"}
    assert shared | {"no_device_id"} <= set(strings["config"]["error"])
    assert shared | {"wrong_device"} <= set(strings["options"]["error"])


# ── A Senquip that is already set up ─────────────────────────────────────


class _Abort(Exception):
    """Stands in for Home Assistant's AbortFlow."""


def test_discovery_leaves_the_already_configured_check_to_the_next_step():
    """Raised inside the discovery task, the abort was reported as a failed discovery."""
    flow = _setup_flow()

    def abort() -> None:
        raise _Abort

    flow._abort_if_unique_id_configured = abort
    _discover(flow, json.dumps({"deviceid": "DEV1"}))  # does not raise


def test_successful_discovery_goes_to_the_already_configured_check():
    flow = _setup_flow()
    assert _finish_discover_step(flow) == {"next_step_id": "discovered"}


def test_already_configured_senquip_aborts_the_flow():
    flow = _setup_flow()
    flow._device_id = "DEV1"
    unique_ids: list[str] = []

    async def set_unique_id(unique_id: str) -> None:
        unique_ids.append(unique_id)

    def abort() -> None:
        raise _Abort

    flow.async_set_unique_id = set_unique_id
    flow._abort_if_unique_id_configured = abort

    with pytest.raises(_Abort):
        asyncio.run(flow.async_step_discovered())
    assert unique_ids == ["DEV1"]


def test_new_senquip_goes_on_to_its_ports():
    flow = _setup_flow()
    _discover(flow, json.dumps({"deviceid": "DEV1", "vin": 24.0}))
    result = asyncio.run(flow.async_step_discovered())
    # No CAN port in the payload, so the ports step passes straight to the signals
    assert result["step_id"] == "select_signals"


# ── Discovery that ends before any progress is shown ─────────────────────
#
# Without an MQTT integration the discovery task fails as it is created. The
# flows used to answer "progress done" to the very call that submitted the
# form, and Home Assistant then called discovery_failed with that form's
# input, which it took as a retry: an endless loop that froze Home Assistant.

USER_INPUT = {"device_name": "Senquip One", "mqtt_topic": TOPIC}
FAILED_WITHOUT_MQTT = {"step_id": "discovery_failed", "errors": {"base": "mqtt_unavailable"}}


def test_setup_without_mqtt_shows_the_error():
    flow = SenquipConfigFlow()
    assert _configure(flow, "user", USER_INPUT, client=False) == FAILED_WITHOUT_MQTT


def test_options_read_their_entry_in_the_first_step():
    """Home Assistant builds an options flow without its entry.

    Without the device ID every payload is another Senquip's, and without
    the port settings a save would switch every port off.
    """
    flow = _options_flow(read_entry=False)
    assert (flow._device_id, flow._port_configs) == ("", {})

    result = _configure(flow, "init", None, json.dumps({"deviceid": "DEV1", "vin": 24.0}))

    assert "errors" not in result
    assert flow._device_id == "DEV1"
    assert flow._port_configs == deserialize_port_configs(flow.config_entry.data["port_configs"])
    assert flow._port_configs["internal"].active is True


def test_options_without_mqtt_show_the_error():
    assert _configure(_options_flow(), "init", None, client=False) == FAILED_WITHOUT_MQTT


@pytest.mark.parametrize("make_flow", [_setup_flow, _options_flow])
def test_retry_without_mqtt_shows_the_error_again(make_flow):
    flow = make_flow()
    assert _configure(flow, "discovery_failed", {}, client=False) == FAILED_WITHOUT_MQTT


def test_retry_that_works_goes_on_with_setup():
    flow = SenquipConfigFlow()
    _configure(flow, "user", USER_INPUT, client=False)

    result = _configure(flow, "discovery_failed", {}, json.dumps({"deviceid": "DEV1", "vin": 24.0}))
    assert result["step_id"] == "select_signals"
    assert flow._device_id == "DEV1"


def test_already_configured_check_still_runs_when_discovery_ends_at_once():
    flow = SenquipConfigFlow()

    def abort() -> None:
        raise _Abort

    flow._abort_if_unique_id_configured = abort
    with pytest.raises(_Abort):
        _configure(flow, "user", USER_INPUT, json.dumps({"deviceid": "DEV1"}))


def test_slow_discovery_shows_progress_and_then_progress_done():
    """The usual case: the task is still waiting for a message when the step returns."""

    async def scenario() -> tuple[dict, dict]:
        flow = _setup_flow()
        flow.hass = _Hass()
        message_arrived = asyncio.Event()
        flow._async_discover = message_arrived.wait
        waiting = await flow.async_step_discover()
        message_arrived.set()
        await flow._discovery_task
        return waiting, await flow.async_step_discover()

    waiting, done = asyncio.run(scenario())
    assert waiting["step_id"] == "discover"
    assert waiting["progress_action"] == "discovering"
    assert done == {"next_step_id": "discovered"}
