"""A name for each CAN port.

The Senquip and the device of each of its CAN ports had one name, so an
engine could only be told from a generator after renaming the devices by
hand. Both flows now ask for a name for each CAN port.
"""

from __future__ import annotations

import asyncio
import json
from dataclasses import FrozenInstanceError
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

import custom_components.senquip as integration
from custom_components.senquip import binary_sensor, device, event, sensor
from custom_components.senquip.config_flow import (
    SenquipConfigFlow,
    SenquipOptionsFlow,
    _merge_detected_ports,
)
from custom_components.senquip.const import (
    CONF_DEVICE_ID,
    CONF_DEVICE_NAME,
    CONF_MQTT_TOPIC,
    CONF_PORT_CONFIGS,
    CONF_SELECTED_SIGNALS,
    DOMAIN,
    EVENT_DM1_FAULT,
    PORT_NAME_MAX_LENGTH,
    PortConfig,
    build_default_port_configs,
    clean_port_name,
    deserialize_port_configs,
    serialize_port_configs,
)
from custom_components.senquip.diagnostics import REDACTED, async_get_config_entry_diagnostics
from custom_components.senquip.sensor import SenquipDM1FaultHistorySensor
from tests.ha_stubs import DEVICE_REGISTRY, ConfigEntry, Store, start_options_flow
from tests.signal_form import unplaced_input

DEVICE = "DEMOSTBD1"
NAME = "Starboard Senquip"
TOPIC = "senquip/quad/stbd/json"
EEC1 = {"id": 0x0CF00400, "data": "F07D7D702EFFFFFF"}
BOTH_PORTS = {"deviceid": DEVICE, "vin": 28.2, "can1": [EEC1], "can2": [EEC1]}
CAN1_ONLY = {"deviceid": DEVICE, "vin": 28.2, "can1": [EEC1]}
SELECTED = [
    "internal.main.vin",
    "can.can1.j1939.spn190",
    "can.can2.j1939.spn190",
    "can.can2.j1939.dm1.active_fault",
]
TRANSLATIONS = (
    Path(__file__).resolve().parents[1] / "custom_components/senquip/translations/en.json"
)


def _ports(**names: str | None) -> dict[str, PortConfig]:
    """Both CAN ports set up as J1939, with these names."""
    configs = build_default_port_configs({"internal": True, "can1": True, "can2": True})
    for port_id, name in names.items():
        configs[port_id] = PortConfig(family="can", active=True, protocol="j1939", name=name)
    return configs


# ── What is saved ───────────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("typed", "saved"),
    [
        ("Main engine", "Main engine"),
        ("  Main engine ", "Main engine"),
        ("Main \t engine", "Main engine"),
        ("", None),
        ("   ", None),
        (None, None),
        (5, None),
        (["Main engine"], None),
    ],
)
def test_a_name_is_saved_without_spare_spaces(typed, saved):
    assert clean_port_name(typed) == saved


def test_a_port_config_has_no_name_unless_given_one():
    config = PortConfig(family="can", active=True, protocol="j1939")
    assert config.name is None
    with pytest.raises(FrozenInstanceError):
        config.name = "Main engine"


def test_the_name_is_saved_with_the_port():
    saved = serialize_port_configs(_ports(can2="Main engine"))

    assert saved["can2"] == {
        "family": "can",
        "active": True,
        "protocol": "j1939",
        "profiles": [],
        "name": "Main engine",
    }
    # A port without a name is saved as before
    assert saved["can1"] == {"family": "can", "active": True, "protocol": "j1939", "profiles": []}
    assert "name" not in saved["internal"]
    assert deserialize_port_configs(saved) == _ports(can2="Main engine")


@pytest.mark.parametrize("stored", [None, "", "  ", 7, ["Main engine"]])
def test_a_stored_name_that_is_no_text_is_no_name(stored):
    saved = serialize_port_configs(_ports())
    saved["can2"]["name"] = stored
    assert deserialize_port_configs(saved)["can2"].name is None


def test_an_entry_saved_before_ports_had_names_reads_as_before():
    saved = {"can2": {"family": "can", "active": True, "protocol": "j1939", "profiles": []}}
    assert deserialize_port_configs(saved)["can2"] == PortConfig(
        family="can", active=True, protocol="j1939"
    )


# ── The devices ─────────────────────────────────────────────────────────


def _entry(**names: str | None) -> ConfigEntry:
    return ConfigEntry(
        data={
            CONF_DEVICE_ID: DEVICE,
            CONF_DEVICE_NAME: NAME,
            CONF_MQTT_TOPIC: TOPIC,
            CONF_SELECTED_SIGNALS: list(SELECTED),
            CONF_PORT_CONFIGS: serialize_port_configs(_ports(**names)),
        }
    )


def test_the_names_of_an_entry():
    assert device.port_names(_entry(can2="Main engine")) == {"can2": "Main engine"}
    assert device.port_names(_entry()) == {}
    assert device.port_names(ConfigEntry(data={})) == {}


@pytest.mark.parametrize(
    ("signal_key", "name"),
    [
        ("can.can2.j1939.spn190", "Main engine"),
        ("can.can2.j1939.dm1.fault_history", "Main engine"),
        ("can.can1.j1939.spn190", NAME),  # a port without a name: the Senquip's
        ("internal.main.vin", NAME),  # the Senquip itself
        ("event.main.last", NAME),
    ],
)
def test_a_signal_is_on_a_device_with_the_name_of_its_port(signal_key, name):
    info = device.signal_device_info(signal_key, DEVICE, NAME, "device-id-1", {"can2": "Main engine"})
    assert info["name"] == name


def test_without_names_every_device_has_the_name_of_the_senquip():
    for names in (None, {}):
        info = device.signal_device_info("can.can2.j1939.spn190", DEVICE, NAME, None, names)
        assert info["name"] == NAME


@pytest.fixture
def _platforms(monkeypatch):
    """An MQTT client that is there, and empty storage."""

    async def wait_for_client(hass) -> bool:
        return True

    async def subscribe(hass, topic, callback, qos=0):
        return lambda: None

    monkeypatch.setattr(integration.mqtt, "async_wait_for_mqtt_client", wait_for_client)
    monkeypatch.setattr(integration.mqtt, "async_subscribe", subscribe)
    Store.saved.clear()
    yield
    Store.saved.clear()


class _Hass:
    """Loads the platforms where Home Assistant does: from `async_setup_entry`."""

    def __init__(self) -> None:
        self.data = {}
        self.entities: list = []
        self.config_entries = SimpleNamespace(
            async_forward_entry_setups=self._forward, async_update_entry=lambda *a, **k: True
        )

    async def async_add_executor_job(self, func, *args):
        return func(*args)

    async def _forward(self, entry, platforms) -> None:
        modules = {"sensor": sensor, "binary_sensor": binary_sensor, "event": event}
        for name in platforms:
            await modules[name].async_setup_entry(self, entry, self.entities.extend)


def _device_names(entry: ConfigEntry) -> dict[str, set[str]]:
    """The device name that the entities of each device give, by device identifier."""
    hass = _Hass()
    assert asyncio.run(integration.async_setup_entry(hass, entry)) is True
    names: dict[str, set[str]] = {}
    for entity in hass.entities:
        info = entity._attr_device_info
        [(domain, identifier)] = info["identifiers"]
        assert domain == DOMAIN
        names.setdefault(identifier, set()).add(info["name"])
    return names


def test_every_entity_of_a_port_names_its_device_after_the_port(_platforms):
    assert _device_names(_entry(can1="Generator", can2="Main engine")) == {
        DEVICE: {NAME},
        f"{DEVICE}_can1": {"Generator"},
        f"{DEVICE}_can2": {"Main engine"},
    }


def test_a_port_without_a_name_keeps_the_name_of_the_senquip(_platforms):
    """As before, and as for an entry saved before ports had names."""
    assert _device_names(_entry(can2="Main engine")) == {
        DEVICE: {NAME},
        f"{DEVICE}_can1": {NAME},
        f"{DEVICE}_can2": {"Main engine"},
    }
    assert _device_names(_entry()) == {
        DEVICE: {NAME},
        f"{DEVICE}_can1": {NAME},
        f"{DEVICE}_can2": {NAME},
    }


def test_a_fault_event_names_the_port(_platforms):
    """With no device in the registry to ask, the event has the port's name."""
    hass = _Hass()
    hass.bus = MagicMock()
    entry = _entry(can2="Main engine")
    assert asyncio.run(integration.async_setup_entry(hass, entry)) is True
    [_, history] = [e for e in hass.entities if isinstance(e, SenquipDM1FaultHistorySensor)]
    coordinator = entry.runtime_data

    coordinator._parse_payload(
        {"deviceid": DEVICE, "can2": [{"id": 0x18FECA00, "data": "D0FF0AF0EE01FFFF"}]}
    )
    history._handle_coordinator_update()

    [fired] = [c.args[1] for c in hass.bus.async_fire.call_args_list if c.args[0] == EVENT_DM1_FAULT]
    assert (fired["device_name"], fired["port"]) == ("Main engine", "can2")


# ── Adding a Senquip ────────────────────────────────────────────────────


class _FlowHass:
    def __init__(self) -> None:
        self.saved: dict | None = None
        self.reloaded: str | None = None
        self.config_entries = SimpleNamespace(
            async_update_entry=self._update_entry, async_reload=self._reload
        )

    def _update_entry(self, entry, data):
        self.saved = data

    async def _reload(self, entry_id):
        self.reloaded = entry_id

    async def async_add_executor_job(self, func, *args):
        return func(*args)


def _setup_flow(active=("internal", "can1", "can2")) -> SenquipConfigFlow:
    flow = SenquipConfigFlow()
    flow.hass = _FlowHass()
    flow._device_name = NAME
    flow._device_id = DEVICE
    flow._mqtt_topic = TOPIC
    flow._device_payload = BOTH_PORTS
    flow._port_configs = build_default_port_configs(dict.fromkeys(active, True))
    return flow


def _suggested(form: dict) -> dict[str, str | None]:
    """What each name field of a form is filled in with (None: left empty)."""
    return {
        str(marker): (marker.description or {}).get("suggested_value")
        for marker in form["data_schema"]
        if str(marker).startswith("name_")
    }


def _as_shown(form: dict) -> dict:
    """The input of a user who changes nothing: defaults and suggestions."""
    shown = {}
    for marker in form["data_schema"]:
        suggested = (marker.description or {}).get("suggested_value")
        if suggested is not None:
            shown[str(marker)] = suggested
        elif not str(marker).startswith("name_"):
            shown[str(marker)] = marker.default
    return shown


def test_setup_offers_every_active_port_a_name_of_its_own():
    form = asyncio.run(_setup_flow().async_step_configure_ports())

    assert _suggested(form) == {
        "name_can1": "Starboard Senquip CAN 1",
        "name_can2": "Starboard Senquip CAN 2",
    }
    # Each port's name comes before its protocol and profiles
    assert [str(marker) for marker in form["data_schema"]] == [
        "name_can1",
        "protocol_can1",
        "profiles_can1",
        "name_can2",
        "protocol_can2",
        "profiles_can2",
    ]
    # The name can be left out, the protocol not
    assert all(marker.default is None for marker in form["data_schema"] if "name_" in marker)


def test_setup_asks_no_name_for_a_port_that_is_not_active():
    form = asyncio.run(_setup_flow(active=("internal", "can1")).async_step_configure_ports())
    assert _suggested(form) == {"name_can1": "Starboard Senquip CAN 1"}


def _add(flow: SenquipConfigFlow, **typed) -> dict:
    """Submit the ports form with these fields typed over, then pick a signal."""
    form = asyncio.run(flow.async_step_configure_ports())
    user_input = {**_as_shown(form), **typed}
    asyncio.run(flow.async_step_configure_ports(user_input))
    return asyncio.run(flow.async_step_select_signals(unplaced_input(["internal.main.vin"])))


def test_setup_saves_the_names_that_were_typed():
    result = _add(_setup_flow(), name_can1="  Generator ", name_can2="Main engine")

    saved = deserialize_port_configs(result["data"][CONF_PORT_CONFIGS])
    assert (saved["can1"].name, saved["can2"].name) == ("Generator", "Main engine")
    assert (saved["can1"].protocol, saved["can1"].active) == ("j1939", True)
    assert result["title"] == NAME


def test_setup_saves_the_suggested_names_when_nothing_is_typed():
    result = _add(_setup_flow())

    saved = deserialize_port_configs(result["data"][CONF_PORT_CONFIGS])
    assert (saved["can1"].name, saved["can2"].name) == (
        "Starboard Senquip CAN 1",
        "Starboard Senquip CAN 2",
    )


@pytest.mark.parametrize("emptied", ["", "   ", None])
def test_setup_with_an_emptied_name_field_gives_the_port_no_name(emptied):
    flow = _setup_flow()
    form = asyncio.run(flow.async_step_configure_ports())
    user_input = _as_shown(form)
    if emptied is None:
        del user_input["name_can1"]  # the frontend leaves an empty field out
    else:
        user_input["name_can1"] = emptied
    asyncio.run(flow.async_step_configure_ports(user_input))
    result = asyncio.run(flow.async_step_select_signals(unplaced_input([])))

    assert "name" not in result["data"][CONF_PORT_CONFIGS]["can1"]
    assert result["data"][CONF_PORT_CONFIGS]["can2"]["name"] == "Starboard Senquip CAN 2"


# ── Configure ───────────────────────────────────────────────────────────


def _options_flow(configs: dict[str, PortConfig]) -> SenquipOptionsFlow:
    entry = SimpleNamespace(
        entry_id="stbd",
        data={
            CONF_MQTT_TOPIC: TOPIC,
            CONF_DEVICE_ID: DEVICE,
            CONF_DEVICE_NAME: NAME,
            CONF_SELECTED_SIGNALS: list(SELECTED),
            CONF_PORT_CONFIGS: serialize_port_configs(configs),
        },
    )
    return start_options_flow(SenquipOptionsFlow, entry, _FlowHass())


def _discover(flow: SenquipOptionsFlow, payload: dict) -> None:
    async def subscribe(hass, topic, on_message, qos=0):
        on_message(SimpleNamespace(topic=topic, payload=json.dumps(payload)))
        return lambda: None

    mqtt = "custom_components.senquip.config_flow.mqtt"
    with (
        patch(f"{mqtt}.async_wait_for_mqtt_client", AsyncMock(return_value=True)),
        patch(f"{mqtt}.async_subscribe", new=subscribe),
    ):
        asyncio.run(flow._async_discover())


def _reconfigure(flow: SenquipOptionsFlow, payload: dict = BOTH_PORTS, **typed) -> dict[str, PortConfig]:
    """Run Configure to the end and return the port settings it saved."""
    _discover(flow, payload)
    form = asyncio.run(flow.async_step_configure_ports())
    asyncio.run(flow.async_step_configure_ports({**_as_shown(form), **typed}))
    asyncio.run(flow.async_step_select_signals(unplaced_input(list(SELECTED))))
    assert flow.hass.reloaded == "stbd"
    return deserialize_port_configs(flow.hass.saved[CONF_PORT_CONFIGS])


def test_configure_shows_the_name_a_port_has():
    flow = _options_flow(_ports(can1="Generator", can2="Main engine"))
    _discover(flow, BOTH_PORTS)
    form = asyncio.run(flow.async_step_configure_ports())
    assert _suggested(form) == {"name_can1": "Generator", "name_can2": "Main engine"}


def test_configure_leaves_the_field_empty_for_a_port_that_is_set_up_without_a_name():
    """It has the Senquip's name, which is what an empty field means."""
    flow = _options_flow(_ports(can2="Main engine"))
    _discover(flow, BOTH_PORTS)
    form = asyncio.run(flow.async_step_configure_ports())
    assert _suggested(form) == {"name_can1": None, "name_can2": "Main engine"}


def test_configure_changes_no_name_that_was_not_typed():
    """An entry saved before ports had names is saved as it was."""
    before = _ports()
    after = _reconfigure(_options_flow(before))
    assert after == before
    assert (after["can1"].name, after["can2"].name) == (None, None)

    named = _ports(can1="Generator", can2="Main engine")
    assert _reconfigure(_options_flow(named)) == named


def test_configure_saves_a_name_that_was_typed():
    after = _reconfigure(_options_flow(_ports(can2="Main engine")), name_can1=" Generator ")
    assert (after["can1"].name, after["can2"].name) == ("Generator", "Main engine")


def test_configure_renames_a_port():
    after = _reconfigure(_options_flow(_ports(can2="Main engine")), name_can2="Port main engine")
    assert after["can2"].name == "Port main engine"
    assert after["can2"].protocol == "j1939" and after["can2"].active is True


def test_configure_with_an_emptied_field_takes_the_name_away():
    flow = _options_flow(_ports(can1="Generator", can2="Main engine"))
    _discover(flow, BOTH_PORTS)
    form = asyncio.run(flow.async_step_configure_ports())
    user_input = _as_shown(form)
    del user_input["name_can2"]
    asyncio.run(flow.async_step_configure_ports(user_input))
    asyncio.run(flow.async_step_select_signals(unplaced_input(list(SELECTED))))

    saved = flow.hass.saved[CONF_PORT_CONFIGS]
    assert "name" not in saved["can2"]
    assert saved["can1"]["name"] == "Generator"


def test_a_port_that_is_silent_keeps_its_name():
    """The engine on CAN 2 is off: the port is not in the sample."""
    merged, silent = _merge_detected_ports(_ports(can1="Generator", can2="Main engine"), CAN1_ONLY)
    assert silent == ["can2"]
    assert (merged["can1"].name, merged["can2"].name) == ("Generator", "Main engine")

    flow = _options_flow(_ports(can1="Generator", can2="Main engine"))
    _discover(flow, CAN1_ONLY)
    form = asyncio.run(flow.async_step_configure_ports())
    assert _suggested(form) == {"name_can1": "Generator", "name_can2": "Main engine"}
    # ...also when the user switches the silent port off
    after = _reconfigure(
        _options_flow(_ports(can1="Generator", can2="Main engine")), CAN1_ONLY, keep_can2=False
    )
    assert (after["can2"].active, after["can2"].name) == (False, "Main engine")


def test_a_port_that_is_switched_on_is_offered_a_name_of_its_own():
    """CAN 2 is not set up, and frames were recorded on it: it can be enabled."""
    configs = _ports(can1="Generator")
    configs["can2"] = PortConfig(family="can", active=False, protocol="j1939")
    flow = _options_flow(configs)
    _discover(flow, CAN1_ONLY)
    flow._history_ports = ["can2"]

    form = asyncio.run(flow.async_step_configure_ports())

    assert _suggested(form) == {"name_can1": "Generator", "name_can2": "Starboard Senquip CAN 2"}
    assert [str(marker) for marker in form["data_schema"]][:6] == [
        "name_can1",
        "protocol_can1",
        "profiles_can1",
        "enable_can2",
        "name_can2",
        "protocol_can2",
    ]
    asyncio.run(flow.async_step_configure_ports({**_as_shown(form), "enable_can2": True}))
    assert flow._port_configs["can2"] == PortConfig(
        family="can", active=True, protocol="j1939", name="Starboard Senquip CAN 2"
    )


def test_a_port_that_the_form_does_not_show_keeps_its_name():
    """CAN 2 is off and nothing was recorded on it, so the form leaves it out."""
    configs = _ports(can1="Generator")
    configs["can2"] = PortConfig(family="can", active=False, protocol="j1939", name="Main engine")
    flow = _options_flow(configs)
    _discover(flow, CAN1_ONLY)
    form = asyncio.run(flow.async_step_configure_ports())
    assert _suggested(form) == {"name_can1": "Generator"}

    after = _reconfigure(_options_flow(configs), CAN1_ONLY)
    assert after["can2"] == configs["can2"]


def test_a_port_that_is_switched_on_again_is_not_renamed():
    """CAN 2 was set up without a name and then switched off. Its device is
    still in the registry, called as the Senquip is. Switching the port on
    again must not rename it: the field is left empty."""
    configs = _ports()
    configs["can2"] = PortConfig(family="can", active=False, protocol="j1939")
    DEVICE_REGISTRY.async_get_or_create(
        config_entry_id="stbd", identifiers={(DOMAIN, f"{DEVICE}_can2")}, name=NAME
    )

    flow = _options_flow(configs)
    _discover(flow, BOTH_PORTS)  # the engine is on: CAN 2 is back
    form = asyncio.run(flow.async_step_configure_ports())
    assert _suggested(form) == {"name_can1": None, "name_can2": None}

    after = _reconfigure(_options_flow(configs))
    assert (after["can2"].active, after["can2"].name) == (True, None)


def test_only_devices_of_the_entry_and_its_ports_count_as_set_up():
    registry = DEVICE_REGISTRY
    registry.async_get_or_create(config_entry_id="stbd", identifiers={(DOMAIN, DEVICE)}, name=NAME)
    registry.async_get_or_create(
        config_entry_id="stbd", identifiers={(DOMAIN, f"{DEVICE}_can1")}, name=NAME
    )
    # Another Senquip's port, a device of another integration, and no port at all
    registry.async_get_or_create(
        config_entry_id="stbd", identifiers={(DOMAIN, "DEMOPORT1_can2")}, name="Port Senquip"
    )
    registry.async_get_or_create(
        config_entry_id="stbd", identifiers={("other", f"{DEVICE}_can2")}, name="Other"
    )
    registry.async_get_or_create(
        config_entry_id="stbd", identifiers={(DOMAIN, f"{DEVICE}_can9")}, name="No port"
    )
    entry = SimpleNamespace(entry_id="stbd", data={CONF_DEVICE_ID: DEVICE})

    assert device.ports_with_a_device(None, entry) == {"can1"}


def test_a_port_that_is_only_offered_gains_no_name():
    """CAN 2 has recorded frames and is offered with its switch off. Saving
    the form without switching it on leaves the entry as it was."""
    configs = _ports(can1="Generator")
    configs["can2"] = PortConfig(family="can", active=False, protocol="j1939")
    flow = _options_flow(configs)
    _discover(flow, CAN1_ONLY)
    flow._history_ports = ["can2"]
    form = asyncio.run(flow.async_step_configure_ports())
    assert _suggested(form)["name_can2"] == "Starboard Senquip CAN 2"

    asyncio.run(flow.async_step_configure_ports(_as_shown(form)))  # enable_can2 stays off
    asyncio.run(flow.async_step_select_signals(unplaced_input(list(SELECTED))))

    assert flow.hass.saved[CONF_PORT_CONFIGS] == serialize_port_configs(configs)


def test_a_port_that_is_switched_off_keeps_the_name_it_had():
    """It has no entity left to carry a new name to its device."""
    after = _reconfigure(
        _options_flow(_ports(can1="Generator", can2="Main engine")),
        CAN1_ONLY,
        keep_can2=False,
        name_can2="Old engine",
    )
    assert (after["can2"].active, after["can2"].name) == (False, "Main engine")


# ── Names that are refused ──────────────────────────────────────────────


@pytest.mark.parametrize("second", ["Main engine", "main ENGINE", "  Main   engine "])
def test_setup_refuses_one_name_for_two_ports(second):
    flow = _setup_flow()
    form = asyncio.run(flow.async_step_configure_ports())
    typed = {**_as_shown(form), "name_can1": "Main engine", "name_can2": second, "protocol_can2": "nmea2000"}

    again = asyncio.run(flow.async_step_configure_ports(typed))

    assert again["step_id"] == "configure_ports"
    assert again["errors"] == {"name_can2": "duplicate_port_name"}
    # Nothing is saved, and the form is shown again with what was typed
    assert flow._port_configs["can1"].name is None
    assert _suggested(again) == {"name_can1": "Main engine", "name_can2": second}
    shown = {str(m): (m.description or {}).get("suggested_value") for m in again["data_schema"]}
    assert shown["protocol_can2"] == "nmea2000"

    # With a name of its own the form is taken
    asyncio.run(flow.async_step_configure_ports({**typed, "name_can2": "Generator"}))
    assert (flow._port_configs["can1"].name, flow._port_configs["can2"].name) == (
        "Main engine",
        "Generator",
    )
    assert flow._port_configs["can2"].protocol == "nmea2000"


def test_two_ports_without_a_name_are_not_refused():
    """Both then have the Senquip's name, as before ports had names."""
    flow = _setup_flow()
    form = asyncio.run(flow.async_step_configure_ports())
    typed = {key: value for key, value in _as_shown(form).items() if not key.startswith("name_")}

    result = asyncio.run(flow.async_step_configure_ports(typed))

    assert result["step_id"] == "select_signals"
    assert (flow._port_configs["can1"].name, flow._port_configs["can2"].name) == (None, None)


def test_a_name_that_is_too_long_is_refused():
    flow = _setup_flow()
    form = asyncio.run(flow.async_step_configure_ports())
    longest = "E" * PORT_NAME_MAX_LENGTH

    again = asyncio.run(flow.async_step_configure_ports({**_as_shown(form), "name_can1": longest + "E"}))
    assert again["errors"] == {"name_can1": "port_name_too_long"}

    asyncio.run(flow.async_step_configure_ports({**_as_shown(form), "name_can1": longest}))
    assert flow._port_configs["can1"].name == longest


def test_a_form_shown_again_keeps_an_emptied_name_field_empty():
    flow = _setup_flow()
    form = asyncio.run(flow.async_step_configure_ports())
    typed = _as_shown(form)
    del typed["name_can1"]  # emptied: the frontend leaves it out
    typed["name_can2"] = "E" * (PORT_NAME_MAX_LENGTH + 1)

    again = asyncio.run(flow.async_step_configure_ports(typed))

    assert again["errors"] == {"name_can2": "port_name_too_long"}
    assert _suggested(again)["name_can1"] == ""


def test_configure_refuses_one_name_for_two_ports():
    flow = _options_flow(_ports(can1="Generator", can2="Main engine"))
    _discover(flow, BOTH_PORTS)
    form = asyncio.run(flow.async_step_configure_ports())

    again = asyncio.run(
        flow.async_step_configure_ports({**_as_shown(form), "name_can2": "generator"})
    )

    assert again["step_id"] == "configure_ports"
    assert again["errors"] == {"name_can2": "duplicate_port_name"}
    assert flow._port_configs["can2"].name == "Main engine"
    assert flow.hass.saved is None
    # The notes of the form are still there
    assert set(again["description_placeholders"]) == {"silent_ports", "history_note"}


@pytest.mark.parametrize("flow", ["config", "options"])
@pytest.mark.parametrize("error", ["duplicate_port_name", "port_name_too_long"])
def test_every_refusal_has_a_text(flow, error):
    texts = json.loads(TRANSLATIONS.read_text(encoding="utf-8"))
    assert texts[flow]["error"][error]
    if error == "port_name_too_long":
        assert str(PORT_NAME_MAX_LENGTH) in texts[flow]["error"][error]


# ── The diagnostics download ────────────────────────────────────────────


def test_a_download_keeps_the_port_names_and_hides_a_device_id_in_one():
    entry = _entry(can1="Generator", can2=f"Main engine {DEVICE.lower()}")

    download = asyncio.run(async_get_config_entry_diagnostics(None, entry))

    ports = download["config"]["port_configs"]
    assert ports["can1"]["name"] == "Generator"
    assert ports["can2"]["name"] == f"Main engine {REDACTED}"
    assert DEVICE.lower() not in json.dumps(download).lower()


# ── Texts ───────────────────────────────────────────────────────────────


@pytest.mark.parametrize("flow", ["config", "options"])
@pytest.mark.parametrize("port", ["can1", "can2"])
def test_the_name_field_has_a_label_and_a_description(flow, port):
    step = json.loads(TRANSLATIONS.read_text(encoding="utf-8"))[flow]["step"]["configure_ports"]
    number = port[-1]
    assert step["data"][f"name_{port}"] == f"CAN {number} Name"
    description = step["data_description"][f"name_{port}"]
    assert f"CAN {number}" in description
    assert "Leave empty to use the Senquip's name" in description
    # The name comes before the protocol, as in the form
    keys = list(step["data"])
    assert keys.index(f"name_{port}") < keys.index(f"protocol_{port}")
