"""Diagnostics support for the Senquip Telemetry integration."""

from __future__ import annotations

import logging
import re
from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant

from .can_catalogue import CANFrameCatalogue
from .const import (
    CONF_DEVICE_ID,
    CONF_DEVICE_NAME,
    CONF_MQTT_TOPIC,
    CONF_PORT_CONFIGS,
    CONF_SELECTED_SIGNALS,
    DIAGNOSTICS_MAX_FRAMES,
    DOMAIN,
)

_LOGGER = logging.getLogger(__name__)

REDACTED = "**REDACTED**"

# Values that say which Senquip this is, where it is or how to reach it. A
# download is often posted in a public issue.
_PRIVATE_NAMES = frozenset(
    {
        "device_id",
        "deviceid",
        "mqtt_topic",
        "ip",
        "lat",
        "lon",
        "latitude",
        "longitude",
        "imei",
        "iccid",
        "imsi",
        "mac",
        "ssid",
        "bssid",
    }
)
_PRIVATE_SUFFIXES = tuple(
    f"_{name}" for name in sorted(_PRIVATE_NAMES - {"device_id", "deviceid", "mqtt_topic"})
)
_PRIVATE_PREFIX = "gps_"
_IPV4 = re.compile(r"(?<![\d.])(?:\d{1,3}\.){3}\d{1,3}(?![\d.])")

# Messages that identify a vehicle or a component. J1939: address claimed (the
# ECU's NAME), ECU identification, component identification and the VIN.
# NMEA 2000: product and configuration information, which carry serial numbers.
_IDENTITY_PGNS = frozenset({60928, 64965, 65259, 65260, 126996, 126998})
_TP_CM_PGN = 60416
_TP_DT_PGN = 60160
_FRAME_CONTENT_KEYS = frozenset({"data", "sample", "samples", "spns"})


async def async_get_config_entry_diagnostics(
    hass: HomeAssistant, entry: ConfigEntry
) -> dict[str, Any]:
    """Return diagnostics for a config entry."""
    coordinator = hass.data[DOMAIN][entry.entry_id]
    can_diag = coordinator.diagnostics
    can_summary: dict[str, Any] = {}

    for port, port_data in can_diag.items():
        protocol = port_data.get("protocol")
        all_frames = port_data.get("frames", [])
        frames = all_frames[-DIAGNOSTICS_MAX_FRAMES:]
        known_frames = [frame for frame in all_frames if frame.get("known")]
        unknown_frames = [frame for frame in all_frames if not frame.get("known")]

        null_spns: list[dict[str, Any]] = []
        for frame in known_frames:
            for spn_id, spn_info in frame.get("spns", {}).items():
                if spn_info.get("value") is None:
                    null_spns.append(
                        {
                            "spn": spn_id,
                            "name": spn_info.get("name", "Unknown"),
                            "pgn": frame.get("pgn"),
                            "pgn_acronym": frame.get("pgn_acronym", ""),
                        }
                    )

        can_summary[port] = {
            "protocol": protocol,
            "total_frames": len(all_frames),
            "known_frames": len(known_frames),
            "unknown_frames": len(unknown_frames),
            "frames": frames,
            "unavailable_spns": null_spns,
        }

    report = {
        "config": {
            "device_id": entry.data.get(CONF_DEVICE_ID),
            "device_name": entry.data.get(CONF_DEVICE_NAME),
            "mqtt_topic": entry.data.get(CONF_MQTT_TOPIC),
            "selected_signals": entry.data.get(CONF_SELECTED_SIGNALS, []),
            "port_configs": entry.data.get(CONF_PORT_CONFIGS, {}),
        },
        "current_values": coordinator.data or {},
        "can_bus": can_summary,
        "profile_errors": getattr(coordinator, "_profile_errors", {}),
        "can_frame_history": _can_frame_history(coordinator),
    }
    return _redact(report, _device_id_pattern(entry.data.get(CONF_DEVICE_ID)))


def _device_id_pattern(device_id: Any) -> re.Pattern[str] | None:
    """Match the device ID wherever it is written, such as inside a name."""
    if not isinstance(device_id, str) or len(device_id.strip()) < 4:
        return None
    return re.compile(re.escape(device_id.strip()), re.IGNORECASE)


def _is_private_key(key: Any) -> bool:
    """True for a key whose value is private. Signal keys are judged by their
    last part: ``internal.main.wifi_ip`` is ``wifi_ip``."""
    name = str(key).rsplit(".", 1)[-1].lower()
    return (
        name in _PRIVATE_NAMES
        or name.startswith(_PRIVATE_PREFIX)
        or name.endswith(_PRIVATE_SUFFIXES)
    )


def _redact_text(text: str, device_id: re.Pattern[str] | None) -> str:
    text = _IPV4.sub(REDACTED, text)
    if device_id is not None:
        text = device_id.sub(REDACTED, text)
    return text


def _announced_pgn(frame: dict[str, Any]) -> int | None:
    """PGN that a transport protocol connection message says will follow."""
    try:
        data = bytes.fromhex(frame["data"])
    except (KeyError, TypeError, ValueError):
        return None
    return int.from_bytes(data[5:8], "little") if len(data) >= 8 else None


def _identity_transfers(frames: list[Any]) -> set[Any]:
    """Source addresses whose multi-packet data must be hidden: the source
    announced an identity message, or nothing says what it is sending."""
    announced: dict[Any, int | None] = {}
    senders: set[Any] = set()
    for frame in frames:
        if not isinstance(frame, dict):
            continue
        source = frame.get("source_address")
        if frame.get("pgn") == _TP_CM_PGN:
            announced[source] = _announced_pgn(frame)
        elif frame.get("pgn") == _TP_DT_PGN:
            senders.add(source)
    return {
        source
        for source in senders
        if announced.get(source) is None or announced[source] in _IDENTITY_PGNS
    }


def _redact(value: Any, device_id: re.Pattern[str] | None, hide_content: bool = False) -> Any:
    """Copy ``value`` without the device ID, MQTT topic, addresses, position
    or the content of J1939 identity messages."""
    if isinstance(value, dict):
        identity = hide_content or value.get("pgn") in _IDENTITY_PGNS
        redacted: dict[Any, Any] = {}
        for key, item in value.items():
            if isinstance(key, str):
                key = _redact_text(key, device_id)
            if item is None or item == "":
                redacted[key] = item
            elif _is_private_key(key) or (identity and key in _FRAME_CONTENT_KEYS):
                redacted[key] = REDACTED
            else:
                redacted[key] = _redact(item, device_id)
        return redacted
    if isinstance(value, (list, tuple)):
        hidden = _identity_transfers(list(value))
        return [
            _redact(
                item,
                device_id,
                hide_content=isinstance(item, dict)
                and item.get("pgn") == _TP_DT_PGN
                and item.get("source_address") in hidden,
            )
            for item in value
        ]
    if isinstance(value, str):
        return _redact_text(value, device_id)
    return value


def _can_frame_history(coordinator: Any) -> dict[str, Any]:
    """Recorded CAN frames per port: how many, when last seen, and what of
    them the decoder does not interpret (``undecoded``)."""
    catalogue = getattr(coordinator, "can_catalogue", None)
    if not isinstance(catalogue, CANFrameCatalogue):
        return {}
    history = catalogue.summary()
    describe = getattr(coordinator, "describe_undecoded_can", None)
    if not callable(describe):
        return history
    for port_id, port in history.items():
        try:
            report = describe(port_id)
        except Exception:  # noqa: BLE001 - diagnostics must still download
            _LOGGER.exception("Could not analyse recorded frames on %s", port_id)
            continue
        if report is not None:
            port["undecoded"] = report
    return history

