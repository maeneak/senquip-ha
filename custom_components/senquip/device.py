"""Device registry entries: the Senquip itself and a sub-device per port.

Each port (CAN 1, CAN 2, ...) is its own device, linked to the Senquip it is
wired to by `via_device_id`, the registry ID of the Senquip's device. A port
can have a name of its own (`PortConfig.name`, asked for in both flows): its
device is then called that, and otherwise as the Senquip is. The
older `via_device` identifier is never passed: Home Assistant reports it as
deprecated by looking for the integration in the call stack and raises when
it finds none, which is the case for every entity added after the platform's
first wait (the fault history sensor reading its log).
"""

from __future__ import annotations

import logging

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers.device_registry import DeviceInfo

from .const import (
    CONF_DEVICE_ID,
    CONF_DEVICE_NAME,
    CONF_PORT_CONFIGS,
    DOMAIN,
    PORT_DISPLAY_NAMES,
    deserialize_port_configs,
)

_LOGGER = logging.getLogger(__name__)

MANUFACTURER = "Senquip"
BASE_MODEL = "QUAD-C2"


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


def async_refresh_port_device_names(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Call the device of each port what the entry says it is called.

    A device takes its name from the entities on it, and a port that is
    switched off has none: without this its device kept the name it had
    when the Senquip, or the port, was renamed. A name that the user gave a
    device in Home Assistant is another field and is left alone.
    """
    try:
        device_id: str = entry.data[CONF_DEVICE_ID]
        device_name: str = entry.data[CONF_DEVICE_NAME]
        names = port_names(entry)
        prefix = f"{device_id}_"
        registry = dr.async_get(hass)
        for registered in dr.async_entries_for_config_entry(registry, entry.entry_id):
            for domain, identifier in registered.identifiers:
                if domain != DOMAIN or not str(identifier).startswith(prefix):
                    continue
                port_id = str(identifier)[len(prefix) :]
                if port_id not in PORT_DISPLAY_NAMES:
                    continue
                name = names.get(port_id, device_name)
                if registered.name != name:
                    registry.async_update_device(registered.id, name=name)
    except Exception:  # noqa: BLE001 - a stale name must not cost the sensors
        _LOGGER.exception("Could not bring the names of the port devices of %s up to date", entry.title)


def port_names(entry: ConfigEntry) -> dict[str, str]:
    """The name given to each port of an entry, for the ports that have one."""
    configs = deserialize_port_configs(entry.data.get(CONF_PORT_CONFIGS))
    return {port_id: config.name for port_id, config in configs.items() if config.name}


def ports_with_a_device(hass: HomeAssistant, entry: ConfigEntry) -> set[str]:
    """The ports of an entry that have a device in the registry.

    A port that was set up once keeps its device, and the entities on it,
    after it is switched off.
    """
    prefix = f"{entry.data.get(CONF_DEVICE_ID)}_"
    ports: set[str] = set()
    for registered in dr.async_entries_for_config_entry(dr.async_get(hass), entry.entry_id):
        for domain, identifier in registered.identifiers:
            if domain != DOMAIN or not str(identifier).startswith(prefix):
                continue
            port_id = str(identifier)[len(prefix) :]
            if port_id in PORT_DISPLAY_NAMES:
                ports.add(port_id)
    return ports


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
    name: str,
    port_id: str,
    via_device_id: str | None = None,
) -> DeviceInfo:
    """Return DeviceInfo for a port sub-device.

    ``name`` is the port's own name, or the Senquip's when it has none.

    ``via_device_id`` is the registry ID from ``async_register_base_device``,
    which the coordinator keeps as ``base_device_registry_id``. Without one
    the link is left out, which leaves a link the registry already has alone.
    """
    link = {"via_device_id": via_device_id} if via_device_id else {}
    return DeviceInfo(
        identifiers={(DOMAIN, f"{device_id}_{port_id}")},
        name=name,
        model=PORT_DISPLAY_NAMES.get(port_id, port_id),
        manufacturer=MANUFACTURER,
        **link,
    )


def signal_device_info(
    signal_key: str,
    device_id: str,
    device_name: str,
    via_device_id: str | None = None,
    names: dict[str, str] | None = None,
) -> DeviceInfo:
    """Return DeviceInfo for the device a signal key belongs to.

    ``names`` holds the ports' own names (``port_names``).
    """
    parts = signal_key.split(".")
    if len(parts) >= 2:
        category, port_id = parts[0], parts[1]
        is_port = port_id in PORT_DISPLAY_NAMES
        if is_port and (category == "can" or port_id != "internal"):
            name = (names or {}).get(port_id) or device_name
            return port_device_info(device_id, name, port_id, via_device_id)
    return base_device_info(device_id, device_name)
