"""How long a Senquip may stay silent before it is shown offline."""

from __future__ import annotations

import json

import pytest

import custom_components.senquip as integration
from custom_components.senquip.const import (
    CONF_DEVICE_ID,
    CONF_PORT_CONFIGS,
    CONF_SELECTED_SIGNALS,
    DEVICE_TIMEOUT,
)
from tests.ha_stubs import ConfigEntry, _MQTTModels


@pytest.fixture
def timeouts(monkeypatch) -> list[float]:
    """The delay of every offline timer the coordinator arms."""
    armed: list[float] = []

    def call_later(_hass, delay, _callback):
        armed.append(delay)
        return lambda: None

    monkeypatch.setattr(integration, "async_call_later", call_later)
    return armed


@pytest.fixture
def clock(monkeypatch) -> list[float]:
    """Arrival time of the next message: set clock[0]."""
    now = [1000.0]
    monkeypatch.setattr(integration.time, "monotonic", lambda: now[0])
    return now


def _coordinator() -> integration.SenquipDataCoordinator:
    entry = ConfigEntry(
        data={
            CONF_DEVICE_ID: "DEV1",
            CONF_SELECTED_SIGNALS: ["internal.main.vin"],
            CONF_PORT_CONFIGS: {},
        }
    )
    return integration.SenquipDataCoordinator(None, entry, {})


def _send(coordinator, **payload) -> None:
    coordinator._handle_message(
        _MQTTModels.ReceiveMessage(
            topic="senquip/DEV1/data", payload=json.dumps({"deviceid": "DEV1", **payload})
        )
    )


def test_first_message_arms_the_minimum(timeouts):
    coordinator = _coordinator()
    _send(coordinator, ts=1000.0, vin=24.0)
    assert timeouts == [DEVICE_TIMEOUT]


def test_a_fast_publisher_keeps_the_minimum(timeouts):
    coordinator = _coordinator()
    for ts in (1000.0, 1005.0, 1010.0, 1015.0):
        _send(coordinator, ts=ts, vin=24.0)
    assert set(timeouts) == {DEVICE_TIMEOUT}


def test_a_slow_publisher_is_given_three_of_its_intervals(timeouts):
    """Publishing every minute: offline after three minutes of silence."""
    coordinator = _coordinator()
    _send(coordinator, ts=1000.0, vin=24.0)
    _send(coordinator, ts=1060.0, vin=24.0)
    assert timeouts[-1] == 180.0

    _send(coordinator, ts=1120.0, vin=24.0)
    assert timeouts[-1] == 180.0


def test_one_long_gap_does_not_stretch_the_timeout(timeouts):
    """An hour without power is not an interval to wait three of."""
    coordinator = _coordinator()
    for ts in (1000.0, 1005.0, 1010.0, 1015.0, 4615.0):
        _send(coordinator, ts=ts, vin=24.0)
    assert timeouts[-1] == DEVICE_TIMEOUT


def test_only_recent_intervals_count(timeouts):
    """A Senquip set to publish faster is followed after a few messages."""
    coordinator = _coordinator()
    ts = 1000.0
    for step in (60.0,) * 5 + (5.0,) * 5:
        _send(coordinator, ts=ts, vin=24.0)
        ts += step
    _send(coordinator, ts=ts, vin=24.0)
    assert timeouts[-1] == DEVICE_TIMEOUT


def test_arrival_time_is_used_without_a_payload_time(timeouts, clock):
    coordinator = _coordinator()
    _send(coordinator, vin=24.0)
    clock[0] += 90.0
    _send(coordinator, vin=24.0)
    assert timeouts == [DEVICE_TIMEOUT, 270.0]


def test_a_backlog_sent_in_a_burst_shows_its_real_interval(timeouts, clock):
    """Stored payloads arrive together; their own times are a minute apart."""
    coordinator = _coordinator()
    for ts in (1000.0, 1060.0, 1120.0):
        _send(coordinator, ts=ts, vin=24.0)
    assert timeouts[-1] == 180.0


def test_an_older_payload_adds_no_interval(timeouts):
    coordinator = _coordinator()
    _send(coordinator, ts=1060.0, vin=24.0)
    _send(coordinator, ts=1000.0, vin=24.0)
    assert timeouts == [DEVICE_TIMEOUT, DEVICE_TIMEOUT]


@pytest.mark.parametrize("ts", ["soon", True, None, float("nan")])
def test_an_unusable_payload_time_falls_back_to_arrival(timeouts, clock, ts):
    coordinator = _coordinator()
    _send(coordinator, ts=ts, vin=24.0)
    clock[0] += 120.0
    _send(coordinator, ts=ts, vin=24.0)
    assert timeouts[-1] == 360.0
