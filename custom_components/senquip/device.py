"""Device registry entries: the Senquip itself and a sub-device per port.

Each port (CAN 1, CAN 2, ...) is its own device, linked to the Senquip it is
wired to. Home Assistant 2026.8 replaced the `via_device` identifier of that
link with `via_device_id`, the registry ID of the other device, and from
2026.9 an entity that still passes `via_device` is refused when it is added
after its platform has waited for something (see `_via_base_device`).
"""

from __future__ import annotations

import logging
from dataclasses import is_dataclass
from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers.device_registry import DeviceInfo

from .const import CONF_DEVICE_ID, CONF_DEVICE_NAME, DOMAIN, PORT_DISPLAY_NAMES

_LOGGER = logging.getLogger(__name__)

MANUFACTURER = "Senquip"
BASE_MODEL = "QUAD-C2"


def _links_by_identifier() -> bool:
    """Return whether this Home Assistant only knows the `via_device` link.

    True for a core before 2026.8: its DeviceInfo is a TypedDict that lists
    `via_device` and not `via_device_id`. A TypedDict takes any key when it is
    built and the unknown ones are only refused when the entity is added, so
    this cannot be found by trying. Everything else counts as a newer core,
    also a DeviceInfo this code does not know (it is a dataclass from
    2026.11): there the old key is the one that loses entities.
    """
    if is_dataclass(DeviceInfo):
        return False
    # The key sets need no annotations to be evaluated
    keys = {
        *getattr(DeviceInfo, "__optional_keys__", ()),
        *getattr(DeviceInfo, "__required_keys__", ()),
    }
    return "via_device" in keys and "via_device_id" not in keys


def async_register_base_device(hass: HomeAssistant, entry: ConfigEntry) -> str | None:
    """Register the Senquip itself and return its device registry ID.

    `async_setup_entry` calls this once, before it loads the platforms: a
    port sub-device can only be linked to a device that is already registered,
    and the platforms are set up in no fixed order. Returns None if the
    registry refuses, which costs the link at most and no entity.
    """
    # Read outside the try: an entry without these is not a registry refusal
    device_id: str = entry.data[CONF_DEVICE_ID]
    device_name: str = entry.data[CONF_DEVICE_NAME]
    try:
        device = dr.async_get(hass).async_get_or_create(
            config_entry_id=entry.entry_id,
            identifiers={(DOMAIN, device_id)},
            name=device_name,
            manufacturer=MANUFACTURER,
            model=BASE_MODEL,
        )
    except Exception:  # noqa: BLE001 - a missing link must not cost the sensors
        _LOGGER.exception(
            "Could not register the Senquip %s as a device; "
            "its port sub-devices may not be shown under it",
            entry.title,
        )
        return None
    return device.id


def _via_base_device(device_id: str, via_device_id: str | None) -> dict[str, Any]:
    """Return the DeviceInfo field that links a port sub-device to its Senquip."""
    if _links_by_identifier():
        return {"via_device": (DOMAIN, device_id)}
    # Never `via_device` here. From 2026.9 Home Assistant reports it as
    # deprecated by looking for the integration in the call stack, and raises
    # when it finds none. That is the case for every entity added after the
    # platform's first wait (the fault history sensor reading its log), so
    # the entities after it were not added at all
    return {"via_device_id": via_device_id} if via_device_id else {}


def base_device_info(device_id: str, device_name: str) -> DeviceInfo:
    """Return DeviceInfo for the Senquip itself."""
    return DeviceInfo(
        identifiers={(DOMAIN, device_id)},
        name=device_name,
        manufacturer=MANUFACTURER,
        model=BASE_MODEL,
    )


def port_device_info(
    device_id: str,
    device_name: str,
    port_id: str,
    via_device_id: str | None = None,
) -> DeviceInfo:
    """Return DeviceInfo for a port sub-device.

    ``via_device_id`` is the registry ID from ``async_register_base_device``,
    which the coordinator keeps as ``base_device_registry_id``.
    """
    return DeviceInfo(
        identifiers={(DOMAIN, f"{device_id}_{port_id}")},
        name=device_name,
        model=PORT_DISPLAY_NAMES.get(port_id, port_id),
        manufacturer=MANUFACTURER,
        **_via_base_device(device_id, via_device_id),
    )


def signal_device_info(
    signal_key: str,
    device_id: str,
    device_name: str,
    via_device_id: str | None = None,
) -> DeviceInfo:
    """Return DeviceInfo for the device a signal key belongs to."""
    parts = signal_key.split(".")
    if len(parts) >= 2:
        category, port_id = parts[0], parts[1]
        is_port = port_id in PORT_DISPLAY_NAMES
        if is_port and (category == "can" or port_id != "internal"):
            return port_device_info(device_id, device_name, port_id, via_device_id)
    return base_device_info(device_id, device_name)
