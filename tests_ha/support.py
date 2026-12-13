"""What the real-core tests share: a made-up Senquip, its entry and its payloads."""

from __future__ import annotations

import time
from types import MappingProxyType
from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er

from custom_components.senquip.const import (
    CONFIG_ENTRY_MINOR_VERSION,
    CONFIG_ENTRY_VERSION,
    CONF_DEVICE_ID,
    CONF_DEVICE_NAME,
    CONF_MQTT_TOPIC,
    CONF_PORT_CONFIGS,
    CONF_SELECTED_SIGNALS,
    DOMAIN,
    build_default_port_configs,
    serialize_port_configs,
)

DEVICE = "DEMOSTBD1"
NAME = "Starboard Senquip"
TOPIC = "senquip/quad/stbd/json"

# Both CAN ports are J1939, CAN 2 with the bundled engine profile, so each
# port has its fault entities. A DM1 signal is selected on both
SELECTED = [
    "internal.main.vin",
    "can.can1.j1939.spn190",
    "can.can1.j1939.dm1.active_fault",
    "can.can2.j1939.spn190",
    "can.can2.j1939.dm1.active_fault",
]

# The integration takes a payload's own time only while that is recent, so
# the payloads are dated now, a few seconds apart, and not on a fixed day
_NOW = round(time.time(), 1)

EEC1_1845_RPM = "F07D82A83900F482"
ENGINE_ON = {
    "deviceid": DEVICE,
    "ts": _NOW - 15.3,
    "vin": 28.1,
    "can1": [{"id": 0x0CF00400, "data": "F07D82DC2E00F482"}],
    "can2": [{"id": 0x0CF00400, "data": EEC1_1845_RPM}],
}
ENGINE_OFF = {"deviceid": DEVICE, "ts": _NOW - 10.0, "vin": 27.9}
# The engine control unit on CAN 2 reports one active fault: SPN 520198, FMI 2
DM1_FAULT_FRAME = {"id": 0x1CFECA27, "data": "C1FF06F0E201FFFF"}
ENGINE_ON_WITH_FAULT = {**ENGINE_ON, "ts": _NOW - 5.0, "can2": [*ENGINE_ON["can2"], DM1_FAULT_FRAME]}
# Then it reports that no fault is active any more
DM1_NO_FAULT_FRAME = {"id": 0x1CFECA27, "data": "C0FF00000000FFFF"}
ENGINE_ON_FAULT_CLEARED = {**ENGINE_ON, "ts": _NOW, "can2": [*ENGINE_ON["can2"], DM1_NO_FAULT_FRAME]}


ENGINE_HOURS = "can.can2.j1939.spn247"


def engine_on_at_hours(hours: float, seconds_later: float = 0.0) -> dict[str, Any]:
    """ENGINE_ON, with the engine on CAN 2 also reporting its total hours.

    SPN 247 in PGN 65253: four bytes, the least significant first, 0.05 h a count.
    """
    counts = round(hours / 0.05)
    frame = {"id": 0x18FEE500, "data": counts.to_bytes(4, "little").hex().upper() + "FFFFFFFF"}
    return {
        **ENGINE_ON,
        "ts": ENGINE_ON["ts"] + seconds_later,
        "can2": [*ENGINE_ON["can2"], frame],
    }


def entry_data(
    selected: list[str] | None = None,
    *,
    device_id: str = DEVICE,
    topic: str = TOPIC,
    ports: tuple[str, ...] = ("internal", "can1", "can2"),
) -> dict[str, Any]:
    port_configs = serialize_port_configs(build_default_port_configs(dict.fromkeys(ports, True)))
    if "can2" in ports:
        port_configs["can2"]["profiles"] = ["man_d2862.json"]
    return {
        CONF_DEVICE_ID: device_id,
        CONF_DEVICE_NAME: NAME,
        CONF_MQTT_TOPIC: topic,
        CONF_SELECTED_SIGNALS: list(SELECTED if selected is None else selected),
        CONF_PORT_CONFIGS: port_configs,
    }


def add_entry(
    hass: HomeAssistant,
    data: dict[str, Any] | None = None,
    *,
    entry_id: str = "senquiptest",
    minor_version: int = CONFIG_ENTRY_MINOR_VERSION,
) -> ConfigEntry:
    """Put an entry in Home Assistant without setting it up.

    It is of the version the integration writes now, unless a test of the
    migration asks for an older one.
    """
    data = entry_data() if data is None else data
    entry = ConfigEntry(
        data=data,
        discovery_keys=MappingProxyType({}),
        domain=DOMAIN,
        entry_id=entry_id,
        minor_version=minor_version,
        options={},
        source="user",
        subentries_data=None,
        title=NAME,
        unique_id=data.get(CONF_DEVICE_ID),
        version=CONFIG_ENTRY_VERSION,
    )
    hass.config_entries._entries[entry.entry_id] = entry  # noqa: SLF001 - as Home Assistant's own tests do
    return entry


async def set_up(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Set an entry up the way Home Assistant does at start or after a flow."""
    result = await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    return result


def state_of(hass: HomeAssistant, unique_id: str, domain: str = "sensor"):
    """The state object of the entity with this unique ID (after the device ID)."""
    registry = er.async_get(hass)
    entity_id = registry.async_get_entity_id(domain, DOMAIN, f"{DEVICE}_{unique_id}")
    assert entity_id is not None, f"no {domain} entity for {unique_id}"
    return hass.states.get(entity_id)


def errors(caplog) -> list[str]:
    """Errors logged so far, by anything."""
    return [
        f"{record.name}: {record.getMessage()}"
        for record in caplog.records
        if record.levelname in ("ERROR", "CRITICAL")
    ]


# ── The Select Signals form ─────────────────────────────────────────────
# It has a section for the Senquip and one for each CAN port, a port's section
# has a list for each kind of signal, and unrecognised frames are in a section
# of their own. These find a signal wherever it is listed.


def form_lists(result: dict[str, Any]) -> dict[tuple[str, str], tuple[Any, Any]]:
    """Every list of the form, by section and field: its key and its selector."""
    return {
        (str(section_key), str(field)): (field, selector)
        for section_key, part in result["data_schema"].schema.items()
        for field, selector in part.schema.schema.items()
    }


def offered(result: dict[str, Any], section: str | None = None) -> dict[str, str]:
    """The label of every signal the form offers, by key; of one section if given."""
    return {
        option["value"]: option["label"]
        for (in_section, _), (_, selector) in form_lists(result).items()
        if section in (None, in_section)
        for option in selector.config["options"]
    }


def ticked(result: dict[str, Any]) -> list[str]:
    """The signals that are ticked when the form opens."""
    return [key for field, _ in form_lists(result).values() for key in field.default()]


def signal_input(result: dict[str, Any], chosen: list[str]) -> dict[str, dict[str, list[str]]]:
    """What a user sends who ticks exactly these signals."""
    data: dict[str, dict[str, list[str]]] = {}
    left = list(chosen)
    for (section, field), (_, selector) in form_lists(result).items():
        here = [option["value"] for option in selector.config["options"]]
        data.setdefault(section, {})[field] = [key for key in chosen if key in here]
        left = [key for key in left if key not in here]
    assert not left, f"the form does not offer {left}"
    return data
