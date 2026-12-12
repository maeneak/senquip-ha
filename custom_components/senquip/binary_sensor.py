"""Binary sensor platform for the Senquip Telemetry integration."""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from . import SenquipConfigEntry, SenquipDataCoordinator

from homeassistant.components.binary_sensor import (
    BinarySensorDeviceClass,
    BinarySensorEntity,
)
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .const import (
    CONF_DEVICE_ID,
    CONF_DEVICE_NAME,
    CONF_PORT_CONFIGS,
    deserialize_port_configs,
)
from .device import base_device_info, port_device_info

_LOGGER = logging.getLogger(__name__)

# The coordinator pushes every state, so there are no updates to limit
PARALLEL_UPDATES = 0


async def async_setup_entry(
    hass: HomeAssistant,
    entry: SenquipConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Set up Senquip connectivity binary sensors from a config entry."""
    coordinator = entry.runtime_data
    device_id: str = entry.data[CONF_DEVICE_ID]
    device_name: str = entry.data[CONF_DEVICE_NAME]
    port_configs = deserialize_port_configs(entry.data.get(CONF_PORT_CONFIGS))
    via_device_id = coordinator.base_device_registry_id

    entities: list[BinarySensorEntity] = [
        SenquipDeviceConnectivitySensor(coordinator, device_id, device_name),
    ]

    for port_id, config in port_configs.items():
        if config.family == "can" and config.active:
            entities.append(
                SenquipCANPortConnectivitySensor(
                    coordinator, device_id, device_name, port_id, via_device_id
                )
            )
            entities.append(
                SenquipCANRunningSensor(
                    coordinator, device_id, device_name, port_id, via_device_id
                )
            )

    async_add_entities(entities)


class SenquipDeviceConnectivitySensor(CoordinatorEntity, BinarySensorEntity):
    """Binary sensor showing whether the Senquip device is online."""

    _attr_has_entity_name = True
    _attr_device_class = BinarySensorDeviceClass.CONNECTIVITY
    _attr_entity_category = EntityCategory.DIAGNOSTIC

    def __init__(
        self,
        coordinator: SenquipDataCoordinator,
        device_id: str,
        device_name: str,
    ) -> None:
        super().__init__(coordinator)
        self._attr_unique_id = f"{device_id}_connectivity"
        self._attr_name = "Connectivity"
        self._attr_device_info = base_device_info(device_id, device_name)

    @property
    def is_on(self) -> bool:
        """Return True if the device is online."""
        return self.coordinator.is_device_online()


class SenquipCANPortConnectivitySensor(CoordinatorEntity, BinarySensorEntity):
    """Binary sensor showing whether a CAN bus port is online."""

    _attr_has_entity_name = True
    _attr_device_class = BinarySensorDeviceClass.CONNECTIVITY
    _attr_entity_category = EntityCategory.DIAGNOSTIC

    def __init__(
        self,
        coordinator: SenquipDataCoordinator,
        device_id: str,
        device_name: str,
        port_id: str,
        via_device_id: str | None = None,
    ) -> None:
        super().__init__(coordinator)
        self._port_id = port_id
        self._attr_unique_id = f"{device_id}_{port_id}_connectivity"
        self._attr_name = "Connectivity"
        self._attr_device_info = port_device_info(
            device_id, device_name, port_id, via_device_id
        )

    @property
    def is_on(self) -> bool:
        """Return True if the device is online and the CAN port has data."""
        return (
            self.coordinator.is_device_online()
            and self.coordinator.is_can_port_available(self._port_id)
        )


class SenquipCANRunningSensor(CoordinatorEntity, BinarySensorEntity):
    """Binary sensor showing whether the engine on a CAN port is running.

    On while the port reports an engine speed above zero. A port that reports
    no engine speed is on while it has data, as the connectivity sensor is.

    Unlike the connectivity sensor (diagnostic), this has no entity_category
    so it appears in dashboards by default — useful for overlaying operating
    windows on history graphs.
    """

    _attr_has_entity_name = True
    _attr_device_class = BinarySensorDeviceClass.RUNNING

    def __init__(
        self,
        coordinator: SenquipDataCoordinator,
        device_id: str,
        device_name: str,
        port_id: str,
        via_device_id: str | None = None,
    ) -> None:
        super().__init__(coordinator)
        self._port_id = port_id
        # The ID predates the name: until 0.12.0 this was "Device Active"
        self._attr_unique_id = f"{device_id}_{port_id}_device_active"
        self._attr_name = "Running"
        self._attr_device_info = port_device_info(
            device_id, device_name, port_id, via_device_id
        )

    @property
    def is_on(self) -> bool:
        """Return True if the engine on the port is turning."""
        return self.coordinator.is_engine_running(self._port_id)
