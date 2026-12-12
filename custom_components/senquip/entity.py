"""The base of every Senquip entity."""

from __future__ import annotations

from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .coordinator import SenquipDataCoordinator


class SenquipEntity(CoordinatorEntity[SenquipDataCoordinator]):
    """An entity that a Senquip's coordinator feeds, named after its device."""

    _attr_has_entity_name = True
