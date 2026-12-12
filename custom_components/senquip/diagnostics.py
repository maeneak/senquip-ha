"""Diagnostics support for the Senquip Telemetry integration."""

from __future__ import annotations

import copy
import logging
import re
from typing import TYPE_CHECKING, Any

from homeassistant.core import HomeAssistant

if TYPE_CHECKING:
    from .coordinator import SenquipConfigEntry

from .can_catalogue import CANFrameCatalogue
from .const import (
    CONF_DEVICE_ID,
    CONF_DEVICE_NAME,
    CONF_MQTT_TOPIC,
    CONF_PORT_CONFIGS,
    CONF_SELECTED_SIGNALS,
    DIAGNOSTICS_MAX_FRAMES,
    KNOWN_PORT_FAMILIES,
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
# ...and written without separators: twelve hex digits, at least one a letter.
# Not after or before a hyphen: that is the end of a UUID
_MAC_BARE = re.compile(r"(?<![0-9A-Za-z-])(?=[0-9]*[A-Fa-f])[0-9A-Fa-f]{12}(?![0-9A-Za-z-])")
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
        # NMEA 2000 identity: product and configuration information, and the
        # engine's static parameters, which hold its VIN
        126996,
        126998,
        127498,
        # J1939 vehicle position
        65267,
        # NMEA 2000 position: rapid update and its delta, GNSS, man overboard
        129025,
        129027,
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
# ...and what holds hex or a number written as hex. It is shown as it is and
# never searched, so a device ID made of hex digits is not found inside it
_HEX_KEYS = frozenset({"data", "sample", "samples", "can_id_hex", "pgn_hex"})
_RAW_SIGNAL_KEY = re.compile(r"\.raw\.(\d+)$")
_SPN_SIGNAL_KEY = re.compile(r"\.spn(\d+)$")
_DECODED_SIGNAL_KEY = re.compile(r"can\.(?P<port>[^.]+)\.[^.]+\.spn(?P<spn>\d+)")


async def async_get_config_entry_diagnostics(
    hass: HomeAssistant, entry: SenquipConfigEntry
) -> dict[str, Any]:
    """Return diagnostics for a config entry.

    An entry that is not loaded has no coordinator: its setup failed or is
    being tried again, which is when a download is wanted. It gets its
    configuration and ``"loaded": False``.
    """
    device_id = _device_id_pattern(entry.data.get(CONF_DEVICE_ID))
    config = {
        "device_id": entry.data.get(CONF_DEVICE_ID),
        "device_name": entry.data.get(CONF_DEVICE_NAME),
        "mqtt_topic": entry.data.get(CONF_MQTT_TOPIC),
        "selected_signals": entry.data.get(CONF_SELECTED_SIGNALS, []),
        "port_configs": entry.data.get(CONF_PORT_CONFIGS, {}),
    }
    coordinator = getattr(entry, "runtime_data", None)
    if coordinator is None:
        return _redact({"loaded": False, "config": config}, device_id)

    can_diag = coordinator.describe_last_frames()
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
            # False when the frames are not current: the Senquip is
            # offline, or the latest payload held no data for the port
            "available": coordinator.is_can_port_available(port),
            "total_frames": len(all_frames),
            "known_frames": len(known_frames),
            "unknown_frames": len(unknown_frames),
            "frames": frames,
            "unavailable_spns": null_spns,
        }
        if "error" in port_data:
            can_summary[port]["error"] = port_data["error"]

    current_values = coordinator.data or {}
    last_payload_at = coordinator.last_payload_at
    report = {
        "loaded": True,
        # ``can_bus`` and ``current_values`` are of the latest payload,
        # however long ago that was
        "online": coordinator.is_device_online(),
        "last_payload_received": last_payload_at.isoformat() if last_payload_at else None,
        "config": config,
        "current_values": current_values,
        "can_bus": can_summary,
        "profile_errors": getattr(coordinator, "_profile_errors", {}),
        "can_frame_history": _can_frame_history(coordinator),
    }
    return _redact(report, device_id, _signals_of_hidden_messages(coordinator, current_values))


def _device_id_pattern(device_id: Any) -> re.Pattern[str] | None:
    """Match the device ID wherever it is written, such as inside a name.

    A Senquip that sent no device ID was set up as "unknown" before 0.12.0.
    That names no device, and the report uses the word itself.
    """
    if not isinstance(device_id, str):
        return None
    written = device_id.strip()
    if len(written) < 4 or written.lower() == "unknown":
        return None
    return re.compile(re.escape(written), re.IGNORECASE)


def _is_hidden_pgn(pgn: Any) -> bool:
    """True for the PGN of a message whose content is hidden."""
    if isinstance(pgn, str) and pgn.isdecimal():
        pgn = int(pgn)
    return isinstance(pgn, int) and pgn in _HIDDEN_PGNS


def _holds_hidden_spn(spns: Any) -> bool:
    """True for a frame's decoded signals when one of them is hidden."""
    if not isinstance(spns, dict):
        return False
    return any(str(spn).isdecimal() and int(spn) in _HIDDEN_SPNS for spn in spns)


def _signals_of_hidden_messages(coordinator: Any, keys: Any) -> frozenset[str]:
    """Decoded signals that belong to a hidden message.

    A profile can give such a signal any SPN number, so the port's decoder is
    asked which message each signal is read from.
    """
    get_runtime = getattr(coordinator, "get_can_runtime", None)
    if not callable(get_runtime):
        return frozenset()
    hidden: set[str] = set()
    for key in keys:
        match = _DECODED_SIGNAL_KEY.fullmatch(key) if isinstance(key, str) else None
        if match is None:
            continue
        try:
            runtime = get_runtime(match.group("port"))
            definition = runtime[1].get_spn_def(int(match.group("spn"))) if runtime else None
        except Exception:  # noqa: BLE001 - diagnostics must still download
            continue
        if definition is not None and _is_hidden_pgn(getattr(definition, "pgn", None)):
            hidden.add(key)
    return frozenset(hidden)


def _is_private_key(key: Any) -> bool:
    """True for a key whose value is private."""
    text = str(key).lower()
    if text in KNOWN_PORT_FAMILIES:
        # A port's own name ("gps"), as a key of the port settings
        return False
    if (match := _RAW_SIGNAL_KEY.search(text)) is not None:
        return _is_hidden_pgn(match.group(1))
    if (match := _SPN_SIGNAL_KEY.search(text)) is not None:
        return int(match.group(1)) in _HIDDEN_SPNS
    name = text.rsplit(".", 1)[-1]
    return name in _PRIVATE_KEYS or not _PRIVATE_WORDS.isdisjoint(_WORD_BREAK.split(name))


def _is_hex_content(key: Any) -> bool:
    """True for a key whose value is hex by construction."""
    return isinstance(key, str) and (key in _HEX_KEYS or _RAW_SIGNAL_KEY.search(key.lower()) is not None)


def _redact_text(text: str, device_id: re.Pattern[str] | None) -> str:
    for pattern in (_IPV4, _MAC, _MAC_BARE, _IPV6):
        text = pattern.sub(REDACTED, text)
    if device_id is not None:
        text = device_id.sub(REDACTED, text)
    return text


def _unused_key(key: Any, taken: dict[Any, Any]) -> Any:
    """Two keys can read the same once redacted. The later one is numbered,
    so that no value is lost."""
    if key not in taken:
        return key
    number = 2
    while f"{key} ({number})" in taken:
        number += 1
    return f"{key} ({number})"


def _redact(
    value: Any,
    device_id: re.Pattern[str] | None,
    hidden_signals: frozenset[str] = frozenset(),
) -> Any:
    """Copy ``value`` without the device ID, MQTT topic, addresses, position
    or the content of CAN messages that carry an identity or a position.

    A value under a private key is replaced whole, whatever it holds. An unset
    value (``None`` or ``""``) stays as it is, so the download still shows that
    it was unset.
    """
    if isinstance(value, dict):
        # A frame record or a report entry on a hidden message, or a frame
        # that a profile decodes a hidden signal from
        hidden = _is_hidden_pgn(value.get("pgn")) or _holds_hidden_spn(value.get("spns"))
        redacted: dict[Any, Any] = {}
        for key, item in value.items():
            shown_key = _unused_key(_redact_text(key, device_id) if isinstance(key, str) else key, redacted)
            if item is None or item == "":
                redacted[shown_key] = item
            elif key in hidden_signals or _is_private_key(key) or (hidden and key in _FRAME_CONTENT_KEYS):
                redacted[shown_key] = REDACTED
            elif _is_hex_content(key):
                redacted[shown_key] = copy.deepcopy(item)
            else:
                redacted[shown_key] = _redact(item, device_id, hidden_signals)
        return redacted
    if isinstance(value, (list, tuple)):
        return [_redact(item, device_id, hidden_signals) for item in value]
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

