"""Which payload of an MQTT message the coordinator takes as its own."""

from __future__ import annotations

import json
import logging

from custom_components.senquip.coordinator import SenquipDataCoordinator
from custom_components.senquip.const import (
    CONF_DEVICE_ID,
    CONF_PORT_CONFIGS,
    CONF_SELECTED_SIGNALS,
)
from tests.ha_stubs import ConfigEntry, _MQTTModels

VIN = "internal.main.vin"


def _coordinator() -> SenquipDataCoordinator:
    entry = ConfigEntry(
        data={CONF_DEVICE_ID: "DEV1", CONF_SELECTED_SIGNALS: [VIN], CONF_PORT_CONFIGS: {}}
    )
    return SenquipDataCoordinator(None, entry, {})


def _send(coordinator: SenquipDataCoordinator, payload) -> None:
    coordinator._handle_message(
        _MQTTModels.ReceiveMessage(topic="senquip/DEV1/data", payload=json.dumps(payload))
    )


# ── Batches ──────────────────────────────────────────────────────────────


def test_batch_uses_the_newest_item_by_time():
    coordinator = _coordinator()
    _send(
        coordinator,
        [
            {"deviceid": "DEV1", "ts": 1010.0, "vin": 24.1},
            {"deviceid": "DEV1", "ts": 1030.0, "vin": 24.3},
            {"deviceid": "DEV1", "ts": 1020.0, "vin": 24.2},
        ],
    )
    assert coordinator.data[VIN] == 24.3


def test_batch_without_times_uses_the_last_item():
    coordinator = _coordinator()
    _send(
        coordinator,
        [{"deviceid": "DEV1", "vin": 24.1}, {"deviceid": "DEV1", "vin": 24.2}],
    )
    assert coordinator.data[VIN] == 24.2


def test_batch_item_with_a_time_beats_one_without():
    coordinator = _coordinator()
    _send(
        coordinator,
        [{"deviceid": "DEV1", "ts": 1010.0, "vin": 24.1}, {"deviceid": "DEV1", "vin": 24.2}],
    )
    assert coordinator.data[VIN] == 24.1


def test_batch_takes_only_this_devices_items():
    coordinator = _coordinator()
    _send(
        coordinator,
        [
            {"deviceid": "DEV1", "ts": 1010.0, "vin": 24.1},
            {"deviceid": "DEV2", "ts": 1030.0, "vin": 12.0},
            "not a payload",
        ],
    )
    assert coordinator.data[VIN] == 24.1


def test_batch_with_nothing_for_this_device_is_ignored():
    coordinator = _coordinator()
    _send(coordinator, [{"deviceid": "DEV2", "vin": 12.0}, {"vin": 13.0}])
    assert coordinator.data is None
    assert coordinator.is_device_online() is False

    _send(coordinator, [])
    assert coordinator.is_device_online() is False


def test_batch_from_another_senquip_alone_is_reported_once(caplog):
    coordinator = _coordinator()
    with caplog.at_level(logging.WARNING):
        _send(coordinator, [{"deviceid": "DEV2", "vin": 12.0}])
        _send(coordinator, [{"deviceid": "DEV2", "vin": 12.1}])
    assert len([r for r in caplog.records if "DEV2" in r.getMessage()]) == 1


def test_batch_holding_this_devices_item_reports_nothing(caplog):
    """A shared batch is normal: only a message with nothing for us is worth a warning."""
    coordinator = _coordinator()
    with caplog.at_level(logging.WARNING):
        _send(coordinator, [{"deviceid": "DEV2", "vin": 12.0}, {"deviceid": "DEV1", "vin": 24.0}])
    assert coordinator.data[VIN] == 24.0
    assert caplog.records == []


# ── Single payloads ──────────────────────────────────────────────────────


def test_payload_from_another_senquip_is_ignored(caplog):
    """Two Senquips on one topic must not feed one set of sensors."""
    coordinator = _coordinator()
    with caplog.at_level(logging.WARNING):
        _send(coordinator, {"deviceid": "DEV2", "vin": 12.0})
        _send(coordinator, {"deviceid": "DEV2", "vin": 12.1})

    assert coordinator.data is None
    assert coordinator.is_device_online() is False
    warnings = [r for r in caplog.records if "DEV2" in r.getMessage()]
    assert len(warnings) == 1  # said once, not every five seconds


def test_own_payload_after_a_foreign_one_is_used():
    coordinator = _coordinator()
    _send(coordinator, {"deviceid": "DEV2", "vin": 12.0})
    _send(coordinator, {"deviceid": "DEV1", "vin": 24.0})
    assert coordinator.data[VIN] == 24.0
    assert coordinator.is_device_online() is True


def test_payload_without_a_device_id_is_used():
    coordinator = _coordinator()
    _send(coordinator, {"vin": 24.0})
    assert coordinator.data[VIN] == 24.0


def test_message_that_is_not_a_payload_is_ignored():
    coordinator = _coordinator()
    for message in ("text", 42, None):
        _send(coordinator, message)
    assert coordinator.data is None
    assert coordinator.is_device_online() is False
