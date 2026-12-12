"""How long a Senquip may stay silent before it is shown offline."""

from __future__ import annotations

import json

import pytest

import custom_components.senquip.coordinator as coordinator_module
from custom_components.senquip.const import (
    CONF_DEVICE_ID,
    CONF_PORT_CONFIGS,
    CONF_SELECTED_SIGNALS,
    DEVICE_TIMEOUT,
    DEVICE_TIMEOUT_UNSETTLED_MAX,
)
from tests.ha_stubs import ConfigEntry, _MQTTModels


@pytest.fixture
def timeouts(monkeypatch) -> list[float]:
    """The delay of every offline timer the coordinator arms."""
    armed: list[float] = []

    def call_later(_hass, delay, _callback):
        armed.append(delay)
        return lambda: None

    monkeypatch.setattr(coordinator_module, "async_call_later", call_later)
    return armed


@pytest.fixture
def clock(monkeypatch) -> list[float]:
    """Arrival time of the next message: set clock[0]."""
    now = [1000.0]
    monkeypatch.setattr(coordinator_module.time, "monotonic", lambda: now[0])
    return now


def _coordinator() -> coordinator_module.SenquipDataCoordinator:
    entry = ConfigEntry(
        data={
            CONF_DEVICE_ID: "DEV1",
            CONF_SELECTED_SIGNALS: ["internal.main.vin"],
            CONF_PORT_CONFIGS: {},
        }
    )
    return coordinator_module.SenquipDataCoordinator(None, entry, {})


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
    clock[0] += 80.0
    _send(coordinator, ts=ts, vin=24.0)
    assert timeouts[-1] == 240.0


# ── Before the interval is known ─────────────────────────────────────────


def test_an_outage_measured_first_is_capped(timeouts):
    """Restart, one message, eight hours without power: not a day's grace."""
    coordinator = _coordinator()
    _send(coordinator, ts=1000.0, vin=24.0)
    _send(coordinator, ts=29800.0, vin=24.0)
    assert timeouts[-1] == DEVICE_TIMEOUT_UNSETTLED_MAX

    _send(coordinator, ts=29805.0, vin=24.0)
    assert timeouts[-1] == DEVICE_TIMEOUT  # the shorter of the two intervals

    _send(coordinator, ts=29810.0, vin=24.0)
    assert timeouts[-1] == DEVICE_TIMEOUT  # three intervals: the median


def test_a_very_slow_publisher_is_capped_until_three_intervals(timeouts):
    """Every ten minutes: five minutes at first, then three intervals."""
    coordinator = _coordinator()
    ts = 1000.0
    for _ in range(3):
        _send(coordinator, ts=ts, vin=24.0)
        ts += 600.0
    assert timeouts[-1] == DEVICE_TIMEOUT_UNSETTLED_MAX

    _send(coordinator, ts=ts, vin=24.0)
    assert timeouts[-1] == 1800.0


def test_an_old_message_delivered_again_does_not_stretch_the_next_interval(timeouts):
    """Live, a stale copy from an hour ago, live again five seconds on."""
    coordinator = _coordinator()
    for ts in (5000.0, 5005.0, 5010.0, 1400.0, 5015.0, 5020.0):
        _send(coordinator, ts=ts, vin=24.0)
    assert list(coordinator._publish_intervals) == [5.0, 5.0, 5.0, 5.0]
    assert timeouts[-1] == DEVICE_TIMEOUT


def test_a_clock_set_back_is_followed(timeouts):
    """The Senquip lost its time: intervals are measured from the new clock."""
    coordinator = _coordinator()
    for ts in (1_800_000_000.0, 1_800_000_060.0, 500.0, 560.0, 620.0, 680.0):
        _send(coordinator, ts=ts, vin=24.0)
    assert list(coordinator._publish_intervals) == [60.0, 60.0, 60.0, 60.0]
    assert timeouts[-1] == 180.0


def test_a_clock_set_back_by_less_than_a_day_is_followed(timeouts):
    """Two hours back: the third payload in a row behind the reference moves it."""
    coordinator = _coordinator()
    for ts in (10_000.0, 10_060.0, 2_860.0, 2_920.0, 2_980.0, 3_040.0, 3_100.0):
        _send(coordinator, ts=ts, vin=24.0)
    assert list(coordinator._publish_intervals) == [60.0, 60.0, 60.0]
    assert timeouts[-1] == 180.0


def test_a_clock_that_started_fast_does_not_stop_the_interval_being_learned(timeouts):
    """First payload with the clock two hours fast, then the right time every five minutes.

    No interval was learned until the clock caught up, so the Senquip was
    shown offline 30 seconds after every payload for two hours.
    """
    coordinator = _coordinator()
    for ts in (17_200.0, 10_300.0, 10_600.0, 10_900.0, 11_200.0):
        _send(coordinator, ts=ts, vin=24.0)
    assert list(coordinator._publish_intervals) == [300.0]
    assert timeouts[-1] == DEVICE_TIMEOUT_UNSETTLED_MAX

    for ts in (11_500.0, 11_800.0):
        _send(coordinator, ts=ts, vin=24.0)
    assert timeouts[-1] == 900.0


def test_two_old_messages_in_a_row_do_not_move_the_reference(timeouts):
    coordinator = _coordinator()
    for ts in (5000.0, 5005.0, 1400.0, 1405.0, 5010.0, 5015.0):
        _send(coordinator, ts=ts, vin=24.0)
    assert list(coordinator._publish_intervals) == [5.0, 5.0, 5.0]


def test_old_messages_are_counted_in_a_row_only(timeouts):
    """Three stale copies with live payloads between them are still stale copies."""
    coordinator = _coordinator()
    for ts in (5000.0, 1400.0, 5005.0, 1405.0, 5010.0, 1410.0, 5015.0):
        _send(coordinator, ts=ts, vin=24.0)
    assert list(coordinator._publish_intervals) == [5.0, 5.0, 5.0]


def test_copies_of_the_newest_message_are_not_behind_it(timeouts):
    """Two copies and one stale message are not three payloads behind."""
    coordinator = _coordinator()
    for ts in (5000.0, 5005.0, 5005.0, 5005.0, 1400.0, 5010.0):
        _send(coordinator, ts=ts, vin=24.0)
    assert list(coordinator._publish_intervals) == [5.0, 5.0]


def test_a_followed_clock_starts_a_new_count(timeouts):
    """After the clock was followed back, one stale message does not move it again."""
    coordinator = _coordinator()
    for ts in (10_000.0, 2_860.0, 2_920.0, 2_980.0, 3_040.0, 100.0, 3_100.0):
        _send(coordinator, ts=ts, vin=24.0)
    assert list(coordinator._publish_intervals) == [60.0, 60.0]


def test_a_payload_time_too_large_for_a_float_is_ignored(timeouts, clock):
    coordinator = _coordinator()
    coordinator._handle_message(
        _MQTTModels.ReceiveMessage(
            topic="senquip/DEV1/data",
            payload='{"deviceid": "DEV1", "vin": 24.0, "ts": ' + "9" * 400 + "}",
        )
    )
    assert coordinator.is_device_online() is True
    assert timeouts == [DEVICE_TIMEOUT]
