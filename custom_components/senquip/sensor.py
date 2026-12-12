"""Sensor platform for the Senquip Telemetry integration."""

from __future__ import annotations

import logging
import math
from datetime import datetime, timezone
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from .coordinator import SenquipConfigEntry, SenquipDataCoordinator

from homeassistant.components.sensor import SensorDeviceClass, SensorEntity, SensorStateClass
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback
from homeassistant.helpers.storage import Store
from homeassistant.helpers.typing import StateType

from .const import (
    CAN_PORTS,
    CONF_DEVICE_ID,
    CONF_DEVICE_NAME,
    CONF_SELECTED_SIGNALS,
    EVENT_DM1_FAULT,
    KNOWN_INTERNAL_SENSORS,
    MAX_STATE_LENGTH,
    SensorMeta,
)
from .device import port_names, signal_device_info
from .entity import SenquipEntity
from .fault_history import (
    FAULT_HISTORY_SAVE_DELAY,
    FAULT_HISTORY_STORE_VERSION,
    LEGACY_BIG_ENDIAN_PORTS,
    LEGACY_BIG_ENDIAN_PROFILE,
    LEGACY_BIG_ENDIAN_SOURCES,
    DM1FaultLog,
    fault_history_store_key,
    legacy_fault_history_store_key,
)

_LOGGER = logging.getLogger(__name__)

# The coordinator pushes every state, so there are no updates to limit
PARALLEL_UPDATES = 0

def _resolve_sensor_meta(sensor_key: str, coordinator: SenquipDataCoordinator) -> SensorMeta:
    """Determine HA sensor attributes from a canonical signal key."""
    if sensor_key.startswith("internal.main."):
        json_key = sensor_key.removeprefix("internal.main.")
        if json_key in KNOWN_INTERNAL_SENSORS:
            return KNOWN_INTERNAL_SENSORS[json_key]
        return SensorMeta(name=json_key.replace("_", " ").title())

    if sensor_key == "event.main.last":
        return SensorMeta(
            name="Last Event",
            state_class=None,
            entity_category=EntityCategory.DIAGNOSTIC,
            translation_key="last_event",
        )

    if sensor_key.startswith("can."):
        parts = sensor_key.split(".")
        if len(parts) < 4:
            return SensorMeta(name=sensor_key, state_class=None)
        port_id = parts[1]
        runtime = coordinator.get_can_runtime(port_id)
        if runtime is None:
            return SensorMeta(name=sensor_key, state_class=None)
        protocol, decoder = runtime
        return protocol.resolve_signal_meta(sensor_key, decoder)

    return SensorMeta(name=sensor_key)


def _is_text(value: Any) -> bool:
    """Return whether a value is text that Home Assistant cannot take as a number."""
    if not isinstance(value, str):
        return False
    if len(value) > MAX_STATE_LENGTH:
        return True
    try:
        return not math.isfinite(float(value))
    except ValueError:
        return True


async def async_setup_entry(
    hass: HomeAssistant,
    entry: SenquipConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Set up Senquip sensor entities from a config entry."""
    coordinator = entry.runtime_data
    device_id: str = entry.data[CONF_DEVICE_ID]
    device_name: str = entry.data[CONF_DEVICE_NAME]
    selected: list[str] = entry.data[CONF_SELECTED_SIGNALS]
    via_device_id = coordinator.base_device_registry_id
    names = port_names(entry)

    entities: list[SensorEntity] = []
    for sensor_key in selected:
        meta = _resolve_sensor_meta(sensor_key, coordinator)
        entities.append(
            SenquipSensorEntity(
                coordinator=coordinator,
                sensor_key=sensor_key,
                sensor_meta=meta,
                device_id=device_id,
                device_name=device_name,
                via_device_id=via_device_id,
                port_names=names,
            )
        )

    for port_id in CAN_PORTS:
        runtime = coordinator.get_can_runtime(port_id)
        if runtime is None or runtime[0].protocol_id != "j1939":
            continue
        dm1_prefix = f"can.{port_id}.j1939.dm1."
        if any(key.startswith(dm1_prefix) for key in selected):
            entities.append(
                SenquipDM1FaultHistorySensor(
                    coordinator, port_id, device_id, names.get(port_id, device_name), via_device_id
                )
            )

    if entities:
        async_add_entities(entities)


class SenquipSensorEntity(SenquipEntity, SensorEntity):
    """A single sensor value from a Senquip telemetry device."""

    def __init__(
        self,
        coordinator: SenquipDataCoordinator,
        sensor_key: str,
        sensor_meta: SensorMeta,
        device_id: str,
        device_name: str,
        via_device_id: str | None = None,
        port_names: dict[str, str] | None = None,
    ) -> None:
        super().__init__(coordinator)
        self._sensor_key = sensor_key
        self._attr_unique_id = f"{device_id}_{sensor_key}"
        if sensor_meta.translation_key is not None:
            # Named by translations/ and given its icon by icons.json. A
            # name set here would be used in place of the translation
            self._attr_translation_key = sensor_meta.translation_key
            if sensor_meta.translation_placeholders is not None:
                self._attr_translation_placeholders = sensor_meta.translation_placeholders
        else:
            self._attr_name = sensor_meta.name

        if sensor_meta.device_class is not None:
            self._attr_device_class = sensor_meta.device_class
        self._state_class = sensor_meta.state_class
        # Whether the value is a number. Home Assistant expects one from a
        # sensor with a unit or a measuring device class. A sensor with
        # neither and no state class is text. One with only a state class is
        # not settled (None) until a number arrives: a payload value the
        # integration has no description for gets that state class, because
        # most are numbers and nothing says so beforehand
        self._is_number: bool | None = None
        if sensor_meta.unit is not None or sensor_meta.device_class not in (
            None,
            SensorDeviceClass.ENUM,
        ):
            self._is_number = True
        elif sensor_meta.state_class is None:
            self._is_number = False
        if sensor_meta.unit is not None:
            self._attr_native_unit_of_measurement = sensor_meta.unit
        if sensor_meta.entity_category is not None:
            self._attr_entity_category = sensor_meta.entity_category
        if sensor_meta.options is not None:
            self._attr_options = sensor_meta.options
        if sensor_meta.suggested_display_precision is not None and self._is_number:
            # Only on a sensor that always gives a number: Home Assistant
            # takes a precision as a promise of one, and then refuses text
            self._attr_suggested_display_precision = (
                sensor_meta.suggested_display_precision
            )

        self._attr_device_info = signal_device_info(
            sensor_key, device_id, device_name, via_device_id, port_names
        )

    @property
    def available(self) -> bool:
        """Return whether the sensor is available."""
        if not self.coordinator.is_device_online():
            return False
        if self._sensor_key.startswith("can."):
            parts = self._sensor_key.split(".")
            if len(parts) >= 2:
                port_id = parts[1]
                if not self.coordinator.is_can_port_available(port_id):
                    return False
        return True

    def _latest_value(self) -> StateType:
        """Return the value in the latest data, settling a sensor that gets a number."""
        if self.coordinator.data is None:
            return None
        value = self.coordinator.data.get(self._sensor_key)
        if self._is_number is None and value is not None and not _is_text(value):
            self._is_number = True
        return value

    @property
    def state_class(self) -> SensorStateClass | None:
        """Return the state class, or none while an unsettled sensor shows text.

        Home Assistant refuses a text state from a sensor that has a state
        class. Once a number has arrived the sensor keeps its state class and
        text is a gap in its readings, so the state class changes at most
        twice in the life of the entity.
        """
        value = self._latest_value()
        if self._is_number is None and _is_text(value):
            return None
        return self._state_class

    @property
    def native_value(self) -> StateType:
        """Return current sensor value from coordinator data.

        Text on a number sensor is reported as unknown. Home Assistant
        refuses a state longer than MAX_STATE_LENGTH, so longer text is cut.
        """
        value = self._latest_value()
        if not isinstance(value, str):
            return value
        if self._is_number and _is_text(value):
            return None
        if len(value) > MAX_STATE_LENGTH:
            return value[: MAX_STATE_LENGTH - 3] + "..."
        return value



class SenquipDM1FaultHistorySensor(SenquipEntity, SensorEntity):
    """Persistent log of DM1 faults seen on a J1939 CAN port.

    State is the number of logged faults; the log itself is exposed in the
    ``faults`` attribute. The log is saved to its own .storage file shortly
    after every change so it survives restarts and power loss.

    Each fault becoming active or clearing fires an ``EVENT_DM1_FAULT`` event.
    """

    # Its name is in translations/, its icon in icons.json
    _attr_translation_key = "dm1_fault_history"
    # The full log is persisted in .storage; recording it on every change would
    # bloat the database. Count, active_faults and last_fault are recorded.
    _unrecorded_attributes = frozenset({"faults"})

    def __init__(
        self,
        coordinator: SenquipDataCoordinator,
        port_id: str,
        device_id: str,
        port_name: str,
        via_device_id: str | None = None,
    ) -> None:
        super().__init__(coordinator)
        self._port_id = port_id
        self._device_id = device_id
        # The port's own name, or the Senquip's when it has none
        self._device_name = port_name
        signal_key = f"can.{port_id}.j1939.dm1.fault_history"
        self._attr_unique_id = f"{device_id}_{signal_key}"
        self._attr_device_info = signal_device_info(
            signal_key, device_id, port_name, via_device_id
        )
        self._log = DM1FaultLog()
        self._store: Store = Store(
            coordinator.hass,
            FAULT_HISTORY_STORE_VERSION,
            fault_history_store_key(device_id, port_id),
            atomic_writes=True,
        )

    async def async_added_to_hass(self) -> None:
        """Load the persisted fault log, then start listening for updates.

        Loading first means no coordinator update can land on the empty
        placeholder log while the file is being read.
        """
        stored = await self._store.async_load()
        if stored is not None:
            self._log = DM1FaultLog.from_dict(stored)
        else:
            await self._migrate_legacy_log()
        await super().async_added_to_hass()
        # Catch a payload that arrived before this entity was listening
        if self._observe_latest():
            self._schedule_save()
            self.async_write_ha_state()
            self._fire_transitions()

    async def _migrate_legacy_log(self) -> None:
        """Load the log that 0.7.0 saved, correct its SPNs and save it.

        0.7.0 kept the log under the legacy store key, in format 1 (big-endian
        SPNs on the MAN profile's port). The result is saved to the current
        key at once, so the correction can never be applied twice. A log that
        only 0.6.0 saved, in restore-state data, is no longer read.
        """
        legacy = await Store(
            self.coordinator.hass,
            FAULT_HISTORY_STORE_VERSION,
            legacy_fault_history_store_key(self._device_id, self._port_id),
        ).async_load()
        if legacy is None:
            return
        self._log = DM1FaultLog.from_dict(legacy)
        self._convert_big_endian_spns()
        await self._store.async_save(self._log.as_dict())

    async def async_will_remove_from_hass(self) -> None:
        """Flush any pending save so it cannot land after the file is deleted."""
        await super().async_will_remove_from_hass()
        await self._store.async_save(self._log.as_dict())

    @callback
    def async_entity_id_changed(self, old_entity_id: str) -> None:
        """Nothing to move: nothing here is kept under the entity ID.

        The log's file is named after the Senquip and the port, and an event
        takes the entity ID at the moment it is fired.

        That this method is defined is what matters. This class has add and
        remove hooks, and until 2027.11 Home Assistant removes such a sensor
        of a custom integration and adds it again when its entity ID is
        changed, unless the class defines this method. Then the ID is changed
        in place, and the log is not written and read back for it.
        """

    def _convert_big_endian_spns(self) -> bool:
        """Correct SPNs that 0.7.0 decoded big-endian.

        Only the bundled MAN profile ever used big-endian, with DM1 options
        fixed in that release: on can2, for the MAN source addresses. The
        decision uses those fixed rules, not today's decoder, so it holds
        even if the profile fails to load. A 0.7.0 store may also hold
        entries that 0.6.0 logged; they get the same rule.
        """
        port = self._port_id
        if (
            port not in LEGACY_BIG_ENDIAN_PORTS
            or LEGACY_BIG_ENDIAN_PROFILE not in self.coordinator.get_port_profile_names(port)
        ):
            return False
        runtime = self.coordinator.get_can_runtime(port)
        decoder = runtime[1] if runtime is not None else None

        def describe(source: int, spn: int, fmi: int) -> str:
            if decoder is None:
                return f"SPN {spn} (FMI {fmi})"
            return decoder.get_fault_description(
                spn, fmi, decoder.get_dm1_custom_fault_spns(port, source)
            )

        return self._log.convert_big_endian_spns(
            lambda source: source in LEGACY_BIG_ENDIAN_SOURCES,
            describe,
        )

    def _schedule_save(self) -> None:
        """Write the log to .storage after a short delay.

        The data is read when the write happens, so it is always the current log.
        """
        self._store.async_delay_save(lambda: self._log.as_dict(), FAULT_HISTORY_SAVE_DELAY)

    def _observe_latest(self) -> bool:
        """Feed the latest payload's DM1 frames into the log."""
        return self._log.observe(
            self.coordinator.get_dm1_reports(self._port_id),
            datetime.now(timezone.utc),
        )

    def _fire_transitions(self) -> None:
        """Fire an event for each fault that became active or cleared."""
        transitions = self._log.pop_transitions()
        if not transitions:
            return
        registry_entry = getattr(self, "registry_entry", None)
        ha_device_id = registry_entry.device_id if registry_entry else None
        device_name = self._device_name
        if ha_device_id:
            device = dr.async_get(self.coordinator.hass).async_get(ha_device_id)
            if device is not None:
                device_name = device.name_by_user or device.name or device_name
        for transition in transitions:
            self.coordinator.hass.bus.async_fire(
                EVENT_DM1_FAULT,
                {
                    **transition,
                    "device_id": ha_device_id,
                    "device_name": device_name,
                    "senquip_id": self._device_id,
                    "port": self._port_id,
                    "entity_id": getattr(self, "entity_id", None),
                },
            )

    @property
    def available(self) -> bool:
        """The log is history, so it stays available while the device is offline."""
        return True

    @callback
    def _handle_coordinator_update(self) -> None:
        """Update the log; write state only when it changed."""
        if self._observe_latest():
            self._schedule_save()
            # State first, so automations triggered by the event read the new log
            self.async_write_ha_state()
            self._fire_transitions()

    @property
    def native_value(self) -> StateType:
        """Return the number of logged faults."""
        return len(self._log.entries)

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """Expose the fault log."""
        entries = self._log.entries
        latest = entries[0] if entries else None
        return {
            "active_faults": self._log.active_count,
            "last_fault": latest["description"] if latest else None,
            "last_fault_time": latest["last_activated"] if latest else None,
            "faults": entries,
        }
