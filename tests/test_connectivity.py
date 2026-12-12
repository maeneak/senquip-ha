"""Tests for device and CAN port connectivity detection."""

from __future__ import annotations

from unittest.mock import MagicMock, patch

from custom_components.senquip.binary_sensor import (
    SenquipCANPortConnectivitySensor,
    SenquipCANRunningSensor,
    SenquipDeviceConnectivitySensor,
)
from tests.ha_stubs import BinarySensorDeviceClass


class _FakeCoordinator:
    """Minimal coordinator stub for binary sensor tests."""

    def __init__(self):
        self._device_online = False
        self._can_port_available: dict[str, bool] = {}
        self._engine_running: dict[str, bool] = {}

    def is_device_online(self) -> bool:
        return self._device_online

    def is_can_port_available(self, port_id: str) -> bool:
        return self._can_port_available.get(port_id, True)

    def is_engine_running(self, port_id: str) -> bool:
        return self._engine_running.get(port_id, False)


# ---------------------------------------------------------------------------
# Device connectivity sensor
# ---------------------------------------------------------------------------


class TestDeviceConnectivity:
    def test_offline_by_default(self):
        coord = _FakeCoordinator()
        sensor = SenquipDeviceConnectivitySensor(coord, "dev1", "My Senquip")
        assert sensor.is_on is False

    def test_online_when_device_online(self):
        coord = _FakeCoordinator()
        coord._device_online = True
        sensor = SenquipDeviceConnectivitySensor(coord, "dev1", "My Senquip")
        assert sensor.is_on is True

    def test_unique_id(self):
        coord = _FakeCoordinator()
        sensor = SenquipDeviceConnectivitySensor(coord, "dev1", "My Senquip")
        assert sensor._attr_unique_id == "dev1_connectivity"

    def test_named_by_its_device_class(self):
        """Home Assistant calls it "Connectivity", in the user's language."""
        coord = _FakeCoordinator()
        sensor = SenquipDeviceConnectivitySensor(coord, "dev1", "My Senquip")
        assert "_attr_name" not in vars(sensor)
        assert sensor._attr_device_class == BinarySensorDeviceClass.CONNECTIVITY


# ---------------------------------------------------------------------------
# CAN port connectivity sensor
# ---------------------------------------------------------------------------


class TestCANPortConnectivity:
    def test_offline_when_device_offline(self):
        coord = _FakeCoordinator()
        coord._device_online = False
        coord._can_port_available["can1"] = True
        sensor = SenquipCANPortConnectivitySensor(coord, "dev1", "My Senquip", "can1")
        assert sensor.is_on is False

    def test_offline_when_port_has_no_data(self):
        coord = _FakeCoordinator()
        coord._device_online = True
        coord._can_port_available["can1"] = False
        sensor = SenquipCANPortConnectivitySensor(coord, "dev1", "My Senquip", "can1")
        assert sensor.is_on is False

    def test_online_when_device_online_and_port_has_data(self):
        coord = _FakeCoordinator()
        coord._device_online = True
        coord._can_port_available["can1"] = True
        sensor = SenquipCANPortConnectivitySensor(coord, "dev1", "My Senquip", "can1")
        assert sensor.is_on is True

    def test_unique_id_includes_port(self):
        coord = _FakeCoordinator()
        sensor = SenquipCANPortConnectivitySensor(coord, "dev1", "My Senquip", "can2")
        assert sensor._attr_unique_id == "dev1_can2_connectivity"


# ---------------------------------------------------------------------------
# Running sensor
# ---------------------------------------------------------------------------


class TestCANRunning:
    """The sensor shows what the coordinator says about the port's engine.

    The rule itself (engine speed above zero) is tested in
    tests/test_engine_running.py.
    """

    def test_off_when_the_engine_is_not_running(self):
        coord = _FakeCoordinator()
        coord._device_online = True
        coord._can_port_available["can1"] = True
        coord._engine_running["can1"] = False
        sensor = SenquipCANRunningSensor(coord, "dev1", "My Senquip", "can1")
        assert sensor.is_on is False

    def test_on_when_the_engine_is_running(self):
        coord = _FakeCoordinator()
        coord._engine_running["can1"] = True
        sensor = SenquipCANRunningSensor(coord, "dev1", "My Senquip", "can1")
        assert sensor.is_on is True

    def test_follows_its_own_port(self):
        coord = _FakeCoordinator()
        coord._engine_running["can1"] = True
        sensor = SenquipCANRunningSensor(coord, "dev1", "My Senquip", "can2")
        assert sensor.is_on is False

    def test_unique_id_is_the_one_device_active_had(self):
        """Renamed in 0.12.0: the ID must not change, or the entity is recreated."""
        coord = _FakeCoordinator()
        sensor = SenquipCANRunningSensor(coord, "dev1", "My Senquip", "can2")
        assert sensor._attr_unique_id == "dev1_can2_device_active"

    def test_named_by_its_device_class(self):
        """Home Assistant calls it "Running", in the user's language."""
        coord = _FakeCoordinator()
        sensor = SenquipCANRunningSensor(coord, "dev1", "My Senquip", "can1")
        assert "_attr_name" not in vars(sensor)
        assert sensor._attr_device_class == BinarySensorDeviceClass.RUNNING

    def test_no_entity_category(self):
        """The running sensor should NOT be diagnostic — visible in dashboards."""
        coord = _FakeCoordinator()
        sensor = SenquipCANRunningSensor(coord, "dev1", "My Senquip", "can1")
        assert not hasattr(sensor, "_attr_entity_category") or sensor._attr_entity_category is None


# ---------------------------------------------------------------------------
# Coordinator staleness timer
# ---------------------------------------------------------------------------


class TestCoordinatorStaleness:
    def _make_coordinator(self):
        """Create a coordinator with mocked HA dependencies."""
        from custom_components.senquip.coordinator import SenquipDataCoordinator
        from tests.ha_stubs import ConfigEntry

        entry = ConfigEntry(
            data={
                "device_id": "test_dev",
                "mqtt_topic": "senquip/test",
                "selected_signals": [],
                "port_configs": {},
            }
        )
        hass = MagicMock()
        return SenquipDataCoordinator(hass, entry, {})

    def test_device_starts_offline(self):
        coord = self._make_coordinator()
        assert coord.is_device_online() is False

    def test_handle_message_sets_online(self):
        coord = self._make_coordinator()
        msg = MagicMock()
        msg.payload = '{"deviceid": "test_dev", "vsys": 12.5}'

        with patch(
            "custom_components.senquip.coordinator.async_call_later", return_value=lambda: None
        ):
            coord._handle_message(msg)

        assert coord.is_device_online() is True

    def test_mark_device_offline(self):
        coord = self._make_coordinator()
        coord._device_online = True
        coord._can_port_available["can1"] = True
        coord._can_port_available["can2"] = True
        coord.data = {}

        coord._mark_device_offline()

        assert coord.is_device_online() is False
        assert coord._can_port_available["can1"] is False
        assert coord._can_port_available["can2"] is False

    def test_timer_cancelled_on_new_message(self):
        coord = self._make_coordinator()
        cancel_mock = MagicMock()
        coord._offline_timer = cancel_mock

        msg = MagicMock()
        msg.payload = '{"deviceid": "test_dev", "vsys": 12.5}'

        with patch(
            "custom_components.senquip.coordinator.async_call_later", return_value=lambda: None
        ):
            coord._handle_message(msg)

        cancel_mock.assert_called_once()

    def test_timer_cancelled_on_unsubscribe(self):
        import asyncio

        coord = self._make_coordinator()
        cancel_mock = MagicMock()
        coord._offline_timer = cancel_mock

        loop = asyncio.new_event_loop()
        try:
            loop.run_until_complete(coord.async_unsubscribe())
        finally:
            loop.close()

        cancel_mock.assert_called_once()
        assert coord._offline_timer is None
