"""The diagnostics download in a real Home Assistant core."""

from __future__ import annotations

import json

from homeassistant.core import HomeAssistant

from custom_components.senquip import diagnostics
from support import DEVICE, ENGINE_ON, TOPIC, add_entry, set_up


async def test_download_of_a_loaded_entry(hass: HomeAssistant, mqtt) -> None:
    entry = add_entry(hass)
    await set_up(hass, entry)
    mqtt.publish(TOPIC, ENGINE_ON)
    await hass.async_block_till_done()

    download = await diagnostics.async_get_config_entry_diagnostics(hass, entry)

    text = json.dumps(download)  # Home Assistant sends it as JSON
    assert download["loaded"] is True
    assert download["config"]["device_id"] == diagnostics.REDACTED
    assert DEVICE not in text
    assert download["current_values"]["can.can2.j1939.spn190"] == 1845.0
    # The frames of the latest payload, described when the download is made
    port = download["can_bus"]["can2"]
    assert (port["protocol"], port["total_frames"], port["known_frames"]) == ("j1939", 1, 1)
    [frame] = port["frames"]
    assert frame["pgn_acronym"] == "EEC1"
    assert frame["spns"]["190"] == {"value": 1845.0, "name": "Engine Speed", "unit": "rpm"}
    # A second download is the same: describing the frames changes nothing
    assert await diagnostics.async_get_config_entry_diagnostics(hass, entry) == download


async def test_download_of_an_entry_that_could_not_be_set_up(hass: HomeAssistant, mqtt) -> None:
    mqtt.available = False
    entry = add_entry(hass)
    assert await set_up(hass, entry) is False

    download = await diagnostics.async_get_config_entry_diagnostics(hass, entry)

    assert download["loaded"] is False
    assert sorted(download) == ["config", "loaded"]
    assert DEVICE not in json.dumps(download)
