"""Running totals in a real Home Assistant core: held across a reload and a restart."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from homeassistant.core import HomeAssistant

from custom_components.senquip.const import held_totals_store_key
from support import (
    DEVICE,
    ENGINE_HOURS,
    TOPIC,
    add_entry,
    engine_on_at_hours,
    entry_data,
    errors,
    set_up,
    state_of,
)


async def _hours_shown(hass: HomeAssistant, mqtt, hours: float, seconds_later: float) -> str:
    """Publish a payload with these engine hours; return what the sensor shows."""
    mqtt.publish(TOPIC, engine_on_at_hours(hours, seconds_later))
    await hass.async_block_till_done()
    return state_of(hass, ENGINE_HOURS).state


async def test_a_running_total_is_held_across_a_reload(
    hass: HomeAssistant, mqtt, tmp_path: Path, caplog
) -> None:
    entry = add_entry(hass, entry_data([ENGINE_HOURS]))
    await set_up(hass, entry)
    assert await _hours_shown(hass, mqtt, 1000.5, 1) == "1000.5"
    assert state_of(hass, ENGINE_HOURS).attributes["state_class"] == "total_increasing"

    await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()

    stored = json.loads((tmp_path / ".storage" / held_totals_store_key(DEVICE)).read_text())
    assert stored["data"] == {"totals": {ENGINE_HOURS: 1000.5}}
    # The engine control unit comes back ten counts lower, then counts on
    assert await _hours_shown(hass, mqtt, 1000.0, 2) == "1000.5"
    assert await _hours_shown(hass, mqtt, 1001.0, 3) == "1001.0"
    assert errors(caplog) == []


@pytest.mark.storage({held_totals_store_key(DEVICE): {"totals": {ENGINE_HOURS: 1000.5}}})
async def test_a_running_total_is_held_across_a_restart(hass: HomeAssistant, mqtt, caplog) -> None:
    """Home Assistant starts while the engine is off. The total held before
    is there for the first reading, which comes back ten counts lower."""
    await set_up(hass, add_entry(hass, entry_data([ENGINE_HOURS])))

    assert await _hours_shown(hass, mqtt, 1000.0, 1) == "1000.5"
    assert await _hours_shown(hass, mqtt, 1001.0, 2) == "1001.0"
    assert errors(caplog) == []
