"""Pure helpers for reading a Senquip MQTT message."""

from __future__ import annotations

import math
from typing import Any

# Hex digits: a 64-byte CAN FD frame. Longer data is not a CAN frame.
MAX_CAN_DATA_LENGTH = 128


def payload_ts(payload: dict[str, Any]) -> float | None:
    """A payload's ``ts`` (seconds since the epoch), or None if it has none."""
    ts = payload.get("ts")
    if isinstance(ts, bool) or not isinstance(ts, (int, float)):
        return None
    try:
        value = float(ts)
    except OverflowError:  # an integer too large for a float
        return None
    return value if math.isfinite(value) else None


def has_device_id(payload: dict[str, Any]) -> bool:
    """Return whether a payload names the Senquip it is from."""
    device_id = payload.get("deviceid")
    if isinstance(device_id, bool) or not isinstance(device_id, (str, int)):
        return False
    return bool(str(device_id).strip())


def newest_payload(message: Any) -> dict[str, Any] | None:
    """Pick the payload to set a Senquip up from.

    A message is one payload or a batch of them. From a batch the newest
    item that names its device is used: by ``ts``, or the last one when they
    carry none. Where no item names a device the last item is returned, so
    the caller can say what is missing. None when the message holds no
    payload at all.
    """
    if isinstance(message, dict):
        return message
    if not isinstance(message, list):
        return None
    newest: dict[str, Any] | None = None
    newest_rank = (False, -math.inf)
    for item in message:
        if not isinstance(item, dict):
            continue
        ts = payload_ts(item)
        rank = (has_device_id(item), -math.inf if ts is None else ts)
        if newest is None or rank >= newest_rank:
            newest, newest_rank = item, rank
    return newest


def can_frame(frame: Any) -> tuple[int, str] | None:
    """Return (can_id, data) for a well-formed frame of a CAN port's list, else None."""
    if not isinstance(frame, dict):
        return None
    can_id = frame.get("id")
    data = frame.get("data")
    if not isinstance(can_id, int) or isinstance(can_id, bool) or can_id < 0:
        return None
    if not isinstance(data, str) or not data or len(data) > MAX_CAN_DATA_LENGTH:
        return None
    try:
        bytes.fromhex(data)
    except ValueError:
        return None
    return can_id, data


def can_frames(frames: Any) -> list[dict[str, Any]]:
    """The well-formed frames of a payload's CAN port.

    The decoders read ``id`` and ``data`` from every item without checking
    them, so anything else is dropped here first.
    """
    if not isinstance(frames, list):
        return []
    return [frame for frame in frames if can_frame(frame) is not None]


def own_payload(message: Any, device_id: str) -> tuple[dict[str, Any] | None, str | None]:
    """Pick one device's payload out of a message.

    A message is one payload or a batch of them. From a batch the newest of
    the device's items is used: by ``ts``, or the last one when they carry
    none. A single payload that names no device is taken as the device's.

    Returns ``(payload, None)``. Without a payload for the device it returns
    ``(None, other_id)``, where ``other_id`` is the device the message is
    from, or None when the message is not Senquip data at all.
    """
    if isinstance(message, list):
        newest: dict[str, Any] | None = None
        newest_ts = -math.inf
        other_id: str | None = None
        for item in message:
            if not isinstance(item, dict):
                continue
            reported_id = item.get("deviceid")
            if str(reported_id) != device_id:
                if reported_id is not None and other_id is None:
                    other_id = str(reported_id)
                continue
            ts = payload_ts(item)
            item_ts = -math.inf if ts is None else ts
            if item_ts >= newest_ts:
                newest, newest_ts = item, item_ts
        return newest, None if newest is not None else other_id

    if not isinstance(message, dict):
        return None, None
    reported_id = message.get("deviceid")
    if reported_id is not None and str(reported_id) != device_id:
        return None, str(reported_id)
    return message, None
