"""Persistent catalogue of raw CAN frames seen on each port.

Pure-Python (no Home Assistant imports). The coordinator records every CAN
frame it receives, keeping one entry per CAN ID with a sample of its data and
when it was first and last seen. The options flow decodes these frames
alongside its live sample, so signals can be selected while an engine is off.

Frames are stored raw rather than decoded, so a change of protocol or profiles
in the options flow decodes them again with the new settings.

Saving is kept rare: a change is only reported (``record`` returns True) when
a new CAN ID appears, a frame that only reported *not available* (all 0xFF)
first carries data, or an entry's ``last_seen`` is more than
``LAST_SEEN_RESOLUTION`` old. Ordinary value changes update the sample in
memory without asking for a save.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any, Iterable

from .can_protocols.base import is_all_ff_sample

_LOGGER = logging.getLogger(__name__)

# Home Assistant Store (.storage) settings. The delay batches changes into one
# write; HA also writes a pending save when it shuts down.
CAN_CATALOGUE_STORE_VERSION = 1
CAN_CATALOGUE_SAVE_DELAY = 600  # seconds
CAN_CATALOGUE_FORMAT = 1

MAX_FRAMES_PER_PORT = 256
MAX_FRAME_AGE = timedelta(days=90)
LAST_SEEN_RESOLUTION = timedelta(hours=1)
PRUNE_INTERVAL = timedelta(hours=1)
# A payload timestamp this far ahead of HA's clock is still taken as "now"
MAX_CLOCK_AHEAD = timedelta(minutes=5)
# Hex digits: a 64-byte CAN FD frame. Longer data is not a CAN frame.
MAX_DATA_LENGTH = 128


def can_catalogue_store_key(device_id: str) -> str:
    """Return the .storage key holding a device's CAN frame catalogue."""
    return f"senquip.can_catalogue.{device_id}"


def payload_time(payload: dict[str, Any], now: datetime) -> datetime:
    """When a payload's frames were seen: its ``ts`` if plausible, else ``now``.

    A retained MQTT message re-delivered on resubscribe, or a backlog sent
    after a connectivity gap, carries its original ``ts``, so old frames are
    not recorded as just seen. A ``ts`` outside the history window (device
    clock not set) or well in the future is ignored.
    """
    ts = payload.get("ts")
    if not isinstance(ts, (int, float)) or isinstance(ts, bool):
        return now
    try:
        when = datetime.fromtimestamp(ts, timezone.utc)
    except (OverflowError, OSError, ValueError):
        return now
    if now - MAX_FRAME_AGE <= when <= now + MAX_CLOCK_AHEAD:
        return min(when, now)
    return now


@dataclass
class CatalogueFrame:
    """The latest useful sample of one CAN ID."""

    data: str
    first_seen: datetime
    last_seen: datetime


def _valid_frame(frame: Any) -> tuple[int, str] | None:
    """Return (can_id, data) for a well-formed payload frame, else None."""
    if not isinstance(frame, dict):
        return None
    can_id = frame.get("id")
    data = frame.get("data")
    if not isinstance(can_id, int) or isinstance(can_id, bool) or can_id < 0:
        return None
    if not isinstance(data, str) or not data or len(data) > MAX_DATA_LENGTH:
        return None
    try:
        bytes.fromhex(data)
    except ValueError:
        return None
    return can_id, data


class CANFrameCatalogue:
    """Raw CAN frames seen per port, keyed by CAN ID."""

    def __init__(self) -> None:
        self._ports: dict[str, dict[int, CatalogueFrame]] = {}

    def record(self, port_id: str, frames: Iterable[Any], now: datetime) -> bool:
        """Record frames from one payload. Return whether a save is needed."""
        port = self._ports.setdefault(port_id, {})
        changed = False
        for frame in frames:
            valid = _valid_frame(frame)
            if valid is None:
                continue
            can_id, data = valid
            entry = port.get(can_id)
            if entry is None:
                if len(port) >= MAX_FRAMES_PER_PORT:
                    oldest = min(port, key=lambda key: (port[key].last_seen, port[key].first_seen))
                    del port[oldest]
                port[can_id] = CatalogueFrame(data=data, first_seen=now, last_seen=now)
                changed = True
                continue
            if now < entry.last_seen:
                continue  # replayed frame, older than what is recorded
            if not is_all_ff_sample(data):
                if is_all_ff_sample(entry.data):
                    changed = True
                entry.data = data
            if now - entry.last_seen >= LAST_SEEN_RESOLUTION:
                entry.last_seen = now
                changed = True
        if not port:
            del self._ports[port_id]
        return changed

    def prune(self, now: datetime) -> bool:
        """Drop frames not seen for ``MAX_FRAME_AGE``. Return whether any were."""
        changed = False
        for port_id in list(self._ports):
            port = self._ports[port_id]
            for can_id in [key for key, entry in port.items() if now - entry.last_seen > MAX_FRAME_AGE]:
                del port[can_id]
                changed = True
            if not port:
                del self._ports[port_id]
        return changed

    def ports(self) -> list[str]:
        """Return the ports with recorded frames."""
        return sorted(self._ports)

    def frames_for(self, port_id: str) -> list[dict[str, Any]]:
        """Return a port's frames as payload frames, most recently seen first."""
        port = self._ports.get(port_id, {})
        ordered = sorted(port.items(), key=lambda item: item[1].last_seen, reverse=True)
        return [{"id": can_id, "data": entry.data} for can_id, entry in ordered]

    def last_seen(self, port_id: str) -> dict[int, datetime]:
        """Return when each of a port's CAN IDs was last seen."""
        return {can_id: entry.last_seen for can_id, entry in self._ports.get(port_id, {}).items()}

    def clear(self) -> bool:
        """Forget every frame. Return whether there were any."""
        had_frames = bool(self._ports)
        self._ports.clear()
        return had_frames

    def summary(self) -> dict[str, dict[str, Any]]:
        """Per-port frame count and last time any frame was seen (diagnostics)."""
        return {
            port_id: {
                "frames": len(port),
                "last_seen": max(entry.last_seen for entry in port.values()).isoformat(),
            }
            for port_id, port in sorted(self._ports.items())
        }

    def as_dict(self) -> dict[str, Any]:
        """Serialise for the Store."""
        return {
            "format": CAN_CATALOGUE_FORMAT,
            "ports": {
                port_id: {
                    str(can_id): {
                        "data": entry.data,
                        "first_seen": entry.first_seen.isoformat(),
                        "last_seen": entry.last_seen.isoformat(),
                    }
                    for can_id, entry in port.items()
                }
                for port_id, port in self._ports.items()
            },
        }

    @classmethod
    def from_dict(cls, stored: Any) -> CANFrameCatalogue:
        """Load a saved catalogue. Anything unreadable is skipped, never raised."""
        catalogue = cls()
        if not isinstance(stored, dict):
            return catalogue
        if stored.get("format") != CAN_CATALOGUE_FORMAT:
            _LOGGER.warning("Ignoring CAN frame history in unknown format %r", stored.get("format"))
            return catalogue
        ports = stored.get("ports")
        if not isinstance(ports, dict):
            return catalogue
        for port_id, frames in ports.items():
            if not isinstance(port_id, str) or not isinstance(frames, dict):
                continue
            port: dict[int, CatalogueFrame] = {}
            for raw_id, raw_entry in frames.items():
                try:
                    can_id = int(raw_id)
                    valid = _valid_frame({"id": can_id, "data": raw_entry["data"]})
                    first_seen = datetime.fromisoformat(raw_entry["first_seen"])
                    last_seen = datetime.fromisoformat(raw_entry["last_seen"])
                except (KeyError, TypeError, ValueError):
                    continue
                if valid is None or first_seen.tzinfo is None or last_seen.tzinfo is None:
                    continue
                port[can_id] = CatalogueFrame(data=valid[1], first_seen=first_seen, last_seen=last_seen)
            # A port saved over the limit (limit lowered) keeps its newest frames
            if len(port) > MAX_FRAMES_PER_PORT:
                newest = sorted(port, key=lambda key: port[key].last_seen, reverse=True)
                port = {key: port[key] for key in newest[:MAX_FRAMES_PER_PORT]}
            if port:
                catalogue._ports[port_id] = port
        return catalogue
