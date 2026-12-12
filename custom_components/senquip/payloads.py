"""Pure helpers for reading a Senquip MQTT message."""

from __future__ import annotations

import math
from typing import Any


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
