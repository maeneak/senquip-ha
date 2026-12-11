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

# A download is often posted in a public issue, so everything in it that says
# which Senquip this is, where it is or how to reach it is replaced.

# Keys whose value is private, by full name
_PRIVATE_KEYS = frozenset({"device_id", "mqtt_topic"})
# ...and by a word in the name: ``wifi_ip``, ``gps_lat``, ``gsm_ccid``. A signal
# key is judged by its last part, so ``internal.main.wifi_ip`` is ``wifi_ip``
_PRIVATE_WORDS = frozenset(
    {
        "deviceid",
        # addresses and networks
        "ip",
        "ipv4",
        "ipv6",
        "mac",
        "addr",
        "ssid",
        "bssid",
        "apn",
        # modem and SIM
        "imei",
        "imsi",
        "iccid",
        "ccid",
        # position
        "gps",
        "gnss",
        "lat",
        "lon",
        "lng",
        "latitude",
        "longitude",
        "position",
        "location",
    }
)
_WORD_BREAK = re.compile(r"[^a-z0-9]+")

# Addresses inside text, such as an event message
_IPV4 = re.compile(r"(?<![\d.])(?:\d{1,3}\.){3}\d{1,3}(?!\d|\.\d)")
_MAC = re.compile(r"(?<![0-9A-Fa-f:-])(?:[0-9A-Fa-f]{2}[:-]){5,}[0-9A-Fa-f]{2}(?![0-9A-Fa-f:-])")
_HEX_GROUPS = r"[0-9A-Fa-f]{1,4}(?::[0-9A-Fa-f]{1,4})*"
# Written in full (eight groups) or with "::". A time of day has neither
_IPV6 = re.compile(
    r"(?<![\w:.])(?:"
    r"(?:[0-9A-Fa-f]{1,4}:){7}[0-9A-Fa-f]{1,4}"
    rf"|{_HEX_GROUPS}::(?:{_HEX_GROUPS})?"
    rf"|::{_HEX_GROUPS}"
    r")(?![\w:])"
)

# CAN messages whose content is hidden. The numbers are PGNs.
_HIDDEN_PGNS = frozenset(
    {
        # J1939 identity: address claimed and commanded address (the ECU's
        # NAME), ECU identification, driver's identification, component
        # identification, VIN
        60928,
        65240,
        64965,
        65131,
        65259,
        65260,
        # NMEA 2000 identity: product and configuration information
        126996,
        126998,
        # J1939 vehicle position
        65267,
        # NMEA 2000 position: rapid update, GNSS, man overboard
        129025,
        129029,
        127233,
        # NMEA 2000 navigation: destination, routes and waypoints
        129284,
        129285,
        *range(130064, 130075),
        # NMEA 2000 station reports (tide, weather, buoy) give the station's
        # position. A vessel's own weather station gives the vessel's
        *range(130320, 130325),
        # NMEA 2000 AIS and DSC: positions, vessel names, call signs, MMSI
        129038,
        129039,
        129040,
        129041,
        *range(129792, 129811),
        # J1939 multi-packet data (TP.DT, ETP.DT). A Senquip payload holds one
        # packet per CAN ID, so what it belongs to cannot be told: it may be
        # part of a VIN
        60160,
        50944,
    }
)
# J1939 signals with the same content, when a profile decodes them: VIN,
# latitude, longitude, make, model, serial number, the ECU's part number,
# serial number, location, type and manufacturer
_HIDDEN_SPNS = frozenset({237, 584, 585, 586, 587, 588, 2901, 2902, 2903, 2904, 4304})
# What a frame record or an undecoded-data report holds of a message's content
_FRAME_CONTENT_KEYS = frozenset({"data", "samples", "spns", "fields"})
_RAW_SIGNAL_KEY = re.compile(r"\.raw\.(\d+)$")
_SPN_SIGNAL_KEY = re.compile(r"\.spn(\d+)$")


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


def _is_hidden_pgn(pgn: Any) -> bool:
    """True for the PGN of a message whose content is hidden."""
    if isinstance(pgn, str) and pgn.isdecimal():
        pgn = int(pgn)
    return isinstance(pgn, int) and pgn in _HIDDEN_PGNS


def _is_private_key(key: Any) -> bool:
    """True for a key whose value is private."""
    text = str(key).lower()
    if (match := _RAW_SIGNAL_KEY.search(text)) is not None:
        return _is_hidden_pgn(match.group(1))
    if (match := _SPN_SIGNAL_KEY.search(text)) is not None:
        return int(match.group(1)) in _HIDDEN_SPNS
    name = text.rsplit(".", 1)[-1]
    return name in _PRIVATE_KEYS or not _PRIVATE_WORDS.isdisjoint(_WORD_BREAK.split(name))


def _redact_text(text: str, device_id: re.Pattern[str] | None) -> str:
    for pattern in (_IPV4, _MAC, _IPV6):
        text = pattern.sub(REDACTED, text)
    if device_id is not None:
        text = device_id.sub(REDACTED, text)
    return text


def _redact(value: Any, device_id: re.Pattern[str] | None) -> Any:
    """Copy ``value`` without the device ID, MQTT topic, addresses, position
    or the content of CAN messages that carry an identity or a position.

    A value under a private key is replaced whole, whatever it holds. An unset
    value (``None`` or ``""``) stays as it is, so the download still shows that
    it was unset.
    """
    if isinstance(value, dict):
        hidden = _is_hidden_pgn(value.get("pgn"))
        redacted: dict[Any, Any] = {}
        for key, item in value.items():
            shown_key = _redact_text(key, device_id) if isinstance(key, str) else key
            if item is None or item == "":
                redacted[shown_key] = item
            elif _is_private_key(key) or (hidden and key in _FRAME_CONTENT_KEYS):
                redacted[shown_key] = REDACTED
            else:
                redacted[shown_key] = _redact(item, device_id)
        return redacted
    if isinstance(value, (list, tuple)):
        return [_redact(item, device_id) for item in value]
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

