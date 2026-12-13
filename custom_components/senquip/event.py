"""Event platform for the Senquip Telemetry integration."""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from .coordinator import SenquipConfigEntry, SenquipDataCoordinator

from homeassistant.components.event import EventEntity
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .const import CONF_DEVICE_ID, CONF_DEVICE_NAME
from .device import port_device_info, port_names
from .entity import SenquipEntity
from .fault_history import FAULT_ACTIVE, FAULT_CLEARED, PortFaults

_LOGGER = logging.getLogger(__name__)

# The coordinator pushes every event, so there are no updates to limit
PARALLEL_UPDATES = 0

# What a transition of the fault log says beside the fault itself: its
# ``status`` is the event type, and ``active`` says the same again
_NOT_EVENT_ATTRIBUTES = frozenset({"status", "active"})


async def async_setup_entry(
    hass: HomeAssistant,
    entry: SenquipConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Set up a fault event entity for each port whose faults are logged."""
    coordinator = entry.runtime_data
    device_id: str = entry.data[CONF_DEVICE_ID]
    device_name: str = entry.data[CONF_DEVICE_NAME]
    via_device_id = coordinator.base_device_registry_id
    names = port_names(entry)

    async_add_entities(
        [
            SenquipFaultEvent(
                coordinator, device_id, names.get(port_id, device_name), port_id, via_device_id
            )
            for port_id in coordinator.fault_ports
        ]
    )


class SenquipFaultEvent(SenquipEntity, EventEntity):
    """An event for each fault on a CAN port that becomes active or clears.

    The event type is ``active`` or ``cleared``, and the attributes are the
    fault's entry in the log: description, SPN and FMI, the ECU's source
    address, its lamps, and when it was seen. A fault that stays active is
    no event, nor is a change of its lamps or its description.

    The events are the transitions of the port's fault log, which the
    coordinator keeps (``PortFaults``). They are made when the coordinator
    has an update, never while the entity is being added: Home Assistant
    drops a state that is written then, and a trigger takes an event as a
    change from one state to the next. The coordinator feeds the logs only
    once the entities are added, and updates them for what a payload
    before that reported.

    The event platform is set up after the others, so this entity is
    updated after the sensors of the same payload: an automation that an
    event triggers reads them at once.
    """

    # Its name and its event types are in translations/, its icon in icons.json
    _attr_translation_key = "fault"
    _attr_event_types = [FAULT_ACTIVE, FAULT_CLEARED]

    def __init__(
        self,
        coordinator: SenquipDataCoordinator,
        device_id: str,
        port_name: str,
        port_id: str,
        via_device_id: str | None = None,
    ) -> None:
        super().__init__(coordinator)
        self._attr_unique_id = f"{device_id}_{port_id}_fault_event"
        self._attr_device_info = port_device_info(
            device_id, port_name, port_id, via_device_id
        )
        self._faults: PortFaults = coordinator.get_port_faults(port_id)
        # The number of the last transition that was made an event
        self._last_transition = 0

    @property
    def available(self) -> bool:
        """An event is history, so it stays as it is while the port has no data."""
        return True

    @callback
    def _handle_coordinator_update(self) -> None:
        """Make an event of each transition that has not been one yet.

        A state is written only for an event, not for every payload.
        """
        self._last_transition, transitions = self._faults.transitions_after(
            self._last_transition
        )
        for transition in transitions:
            attributes: dict[str, Any] = {
                key: value
                for key, value in transition.items()
                if key not in _NOT_EVENT_ATTRIBUTES
            }
            try:
                self._trigger_event(transition["status"], attributes)
                # One state for each event: a state is what an automation triggers on
                self.async_write_ha_state()
            except Exception:  # noqa: BLE001 - the other events are still made
                _LOGGER.exception(
                    "Could not make an event of a fault on %s", self.entity_id
                )
