"""Changing a Senquip's name or topic, and what setup takes for them.

Reconfigure is the entry's own step for the two things setup asks first: what
the Senquip is called and the MQTT topic it publishes to. Ports and signals
stay with the options flow.
"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from custom_components.senquip import device
from custom_components.senquip.config_flow import (
    FORGET_HISTORY_FIELD,
    SenquipConfigFlow,
    _clean_name,
    _name_and_topic_errors,
    _ports_after_rename,
)
from custom_components.senquip.const import (
    PORT_NAME_MAX_LENGTH,
    PortConfig,
    build_default_port_configs,
    deserialize_port_configs,
    serialize_port_configs,
)
from tests.ha_stubs import DEVICE_REGISTRY, start_reconfigure_flow
from tests.signal_form import signal_input, ticked
from tests.test_can_catalogue import THREE_DAYS_AGO, _catalogue, _with_history
from tests.test_options_flow_absent_ports import EEC1, PAYLOAD_CAN2_ON, SELECTED, _flow, _run_to_signals

NAME = "Starboard Senquip"
TOPIC = "senquip/quad/stbd/json"


def _ports(can1: str | None = None, can2: str | None = None) -> dict[str, PortConfig]:
    configs = build_default_port_configs({"internal": True, "can1": True, "can2": True})
    configs["can1"] = PortConfig(family="can", active=True, protocol="j1939", name=can1)
    configs["can2"] = PortConfig(
        family="can", active=True, protocol="j1939", profiles=("man_d2862.json",), name=can2
    )
    return configs


def _entry(ports: dict[str, PortConfig] | None = None, title: str = NAME) -> SimpleNamespace:
    return SimpleNamespace(
        entry_id="stbd",
        title=title,
        data={
            "mqtt_topic": TOPIC,
            "device_id": "DEMOSTBD1",
            "device_name": NAME,
            "selected_signals": ["internal.main.vin", "can.can2.j1939.spn190"],
            "port_configs": serialize_port_configs(ports or _ports()),
        },
    )


def _reconfigure(entry, user_input: dict | None = None):
    flow = start_reconfigure_flow(SenquipConfigFlow, entry)
    return flow, asyncio.run(flow.async_step_reconfigure(user_input))


def _suggested(form: dict) -> dict[str, str]:
    """What each field of a form is filled in with."""
    return {
        str(marker): marker.description["suggested_value"]
        for marker in form["data_schema"]
        if marker.description
    }


# ── What is taken for a name and a topic ────────────────────────────────


@pytest.mark.parametrize(
    "topic",
    ["senquip/quad/stbd/json", "senquip/+/json", "senquip/#", "#", "+", "/", "a b/c", "senquip//json"],
)
def test_a_topic_that_can_be_subscribed_to_is_taken(topic):
    assert _name_and_topic_errors(NAME, topic) == {}


@pytest.mark.parametrize(
    "topic",
    [
        "",
        "senquip/a+/json",
        "senquip/+a/json",
        "senquip/#/json",
        "senquip#",
        "senquip/\x00/json",
        "senquip/\x07",
        "s" * 65536,
        # Code points that are no characters, and half of a pair
        "senquip/\ufdd0/json",
        "senquip/\uffff",
        "senquip/\ud800",
    ],
)
def test_a_topic_that_cannot_be_subscribed_to_is_refused(topic):
    assert _name_and_topic_errors(NAME, topic) == {"mqtt_topic": "invalid_topic"}


def test_a_senquip_needs_a_name():
    assert _name_and_topic_errors("", TOPIC) == {"device_name": "name_required"}
    assert _name_and_topic_errors("", "") == {
        "device_name": "name_required",
        "mqtt_topic": "invalid_topic",
    }


def test_a_name_is_saved_without_spare_spaces():
    assert _clean_name("  Starboard   Senquip ") == "Starboard Senquip"
    assert _clean_name(" \t ") == ""


# ── Setup ───────────────────────────────────────────────────────────────


def _setup(user_input: dict):
    flow = SenquipConfigFlow()
    flow.async_step_discover = AsyncMock(return_value={"step_id": "discover"})
    return flow, asyncio.run(flow.async_step_user(user_input))


def test_setup_takes_the_name_and_the_topic_without_the_spaces_around_them():
    flow, result = _setup({"device_name": " Starboard  Senquip ", "mqtt_topic": f"  {TOPIC}\n"})

    assert result == {"step_id": "discover"}
    assert (flow._device_name, flow._mqtt_topic) == (NAME, TOPIC)


@pytest.mark.parametrize(
    ("typed", "errors"),
    [
        ({"device_name": NAME, "mqtt_topic": "senquip/a+/json"}, {"mqtt_topic": "invalid_topic"}),
        ({"device_name": NAME, "mqtt_topic": "   "}, {"mqtt_topic": "invalid_topic"}),
        ({"device_name": "  ", "mqtt_topic": TOPIC}, {"device_name": "name_required"}),
    ],
)
def test_setup_refuses_a_bad_topic_or_no_name_and_shows_what_was_typed(typed, errors):
    flow, form = _setup(typed)

    assert form["step_id"] == "user"
    assert form["errors"] == errors
    assert _suggested(form) == typed
    flow.async_step_discover.assert_not_awaited()


def test_setup_opens_with_an_empty_form():
    form = asyncio.run(SenquipConfigFlow().async_step_user())
    assert form["errors"] == {}
    assert _suggested(form) == {}
    assert [str(marker) for marker in form["data_schema"]] == ["device_name", "mqtt_topic"]


# ── Reconfigure ─────────────────────────────────────────────────────────


def test_the_form_opens_with_the_name_and_the_topic_of_the_entry():
    _, form = _reconfigure(_entry())

    assert form["step_id"] == "reconfigure"
    assert form["errors"] == {}
    assert _suggested(form) == {"device_name": NAME, "mqtt_topic": TOPIC}
    assert form["description_placeholders"] == {"device_id": "DEMOSTBD1"}


def test_another_topic_is_saved_and_the_entry_reloaded():
    entry = _entry()
    before = dict(entry.data)

    flow, result = _reconfigure(entry, {"device_name": NAME, "mqtt_topic": " senquip/new/json "})

    assert result == {"type": "abort", "reason": "reconfigure_successful"}
    assert entry.data == {**before, "mqtt_topic": "senquip/new/json"}
    assert entry.title == NAME
    assert flow.reloaded is True


def test_another_name_is_saved_and_is_the_title():
    entry = _entry()
    before = dict(entry.data)

    flow, _ = _reconfigure(entry, {"device_name": "Engine room", "mqtt_topic": TOPIC})

    assert entry.data == {**before, "device_name": "Engine room"}
    assert entry.title == "Engine room"
    assert flow.reloaded is True


def test_a_title_that_the_user_gave_the_entry_stays():
    entry = _entry(title="My boat")

    _reconfigure(entry, {"device_name": "Engine room", "mqtt_topic": TOPIC})

    assert entry.data["device_name"] == "Engine room"
    assert entry.title == "My boat"


def test_saving_the_form_as_it_opens_changes_and_reloads_nothing():
    entry = _entry(_ports("Generator", f"{NAME} CAN 2"))
    before = dict(entry.data)

    flow, result = _reconfigure(entry, {"device_name": NAME, "mqtt_topic": TOPIC})

    assert result["reason"] == "reconfigure_successful"
    assert entry.data == before
    assert flow.reloaded is False


@pytest.mark.parametrize(
    ("typed", "errors"),
    [
        ({"device_name": "Engine room", "mqtt_topic": "senquip/#/json"}, {"mqtt_topic": "invalid_topic"}),
        ({"device_name": " ", "mqtt_topic": "senquip/new/json"}, {"device_name": "name_required"}),
    ],
)
def test_what_is_refused_is_shown_again_and_changes_nothing(typed, errors):
    entry = _entry()
    before = dict(entry.data)

    flow, form = _reconfigure(entry, typed)

    assert form["step_id"] == "reconfigure"
    assert form["errors"] == errors
    assert _suggested(form) == typed
    assert entry.data == before and entry.title == NAME
    assert not hasattr(flow, "reloaded")


# ── The ports of a Senquip that is renamed ──────────────────────────────


def test_a_port_still_called_what_setup_suggested_follows_the_new_name():
    entry = _entry(_ports(f"{NAME} CAN 1", "Main engine"))

    _reconfigure(entry, {"device_name": "Engine room", "mqtt_topic": TOPIC})

    ports = deserialize_port_configs(entry.data["port_configs"])
    assert ports["can1"].name == "Engine room CAN 1"
    assert ports["can2"].name == "Main engine"
    # All else of a port is as it was
    assert ports["can2"].profiles == ("man_d2862.json",)
    assert (ports["can1"].active, ports["can1"].protocol) == (True, "j1939")


def test_ports_without_a_name_are_left_without_one():
    entry = _entry()
    before = entry.data["port_configs"]

    _reconfigure(entry, {"device_name": "Engine room", "mqtt_topic": TOPIC})

    assert entry.data["port_configs"] is before


def test_the_ports_are_left_alone_when_only_the_topic_changes():
    entry = _entry(_ports(f"{NAME} CAN 1", f"{NAME} CAN 2"))
    before = entry.data["port_configs"]

    _reconfigure(entry, {"device_name": NAME, "mqtt_topic": "senquip/new/json"})

    assert entry.data["port_configs"] is before


def _names(configs: dict[str, PortConfig]) -> tuple[str | None, str | None]:
    return configs["can1"].name, configs["can2"].name


def test_both_ports_follow():
    renamed = _ports_after_rename(_ports(f"{NAME} CAN 1", f"{NAME} CAN 2"), NAME, "Engine room")
    assert _names(renamed) == ("Engine room CAN 1", "Engine room CAN 2")


def test_a_port_named_like_the_other_port_would_be_keeps_its_name():
    # CAN 2 is called what CAN 1 would be called after the new name
    ports = _ports(f"{NAME} CAN 1", "engine room can 1")
    assert _names(_ports_after_rename(ports, NAME, "Engine room")) == (
        f"{NAME} CAN 1",
        "engine room can 1",
    )


def test_a_port_keeps_its_name_when_the_new_one_is_too_long():
    long_name = "E" * (PORT_NAME_MAX_LENGTH - len(" CAN 1") + 1)
    ports = _ports(f"{NAME} CAN 1", f"{NAME} CAN 2")
    assert _names(_ports_after_rename(ports, NAME, long_name)) == (f"{NAME} CAN 1", f"{NAME} CAN 2")
    # One character less fits
    fits = long_name[1:]
    assert _names(_ports_after_rename(ports, NAME, fits)) == (f"{fits} CAN 1", f"{fits} CAN 2")


def test_a_name_that_only_looks_like_the_suggestion_is_the_users_own():
    ports = _ports(f"{NAME} CAN 2", f"{NAME} CAN1")
    # CAN 1 is called after the other port, CAN 2 has no space before the 1
    assert _names(_ports_after_rename(ports, NAME, "Engine room")) == (f"{NAME} CAN 2", f"{NAME} CAN1")


def test_a_port_follows_a_name_that_only_changes_its_capitals():
    """The port's own old name is not another port's: it does not stand in the way."""
    ports = _ports("starboard senquip CAN 1", None)
    renamed = _ports_after_rename(ports, "starboard senquip", NAME)
    assert _names(renamed) == (f"{NAME} CAN 1", None)


def test_a_port_that_is_switched_off_follows_too():
    ports = _ports(f"{NAME} CAN 1", None)
    ports["can1"] = PortConfig(family="can", active=False, protocol="j1939", name=f"{NAME} CAN 1")
    renamed = _ports_after_rename(ports, NAME, "Engine room")
    assert renamed["can1"] == PortConfig(
        family="can", active=False, protocol="j1939", name="Engine room CAN 1"
    )
    assert renamed["internal"] == ports["internal"]


# ── A port that is switched off ─────────────────────────────────────────


def _registered(identifier: str, name: str, entry_id: str = "stbd", name_by_user: str | None = None):
    registered = DEVICE_REGISTRY.async_get_or_create(
        config_entry_id=entry_id, identifiers={("senquip", identifier)}, name=name
    )
    registered.name_by_user = name_by_user
    return registered


def test_the_device_of_a_port_is_called_what_the_entry_says():
    """A port that is switched off has no entity to rename its device."""
    entry = _entry(_ports(None, "Main engine"))
    entry.data["device_name"] = "Engine room"
    senquip = _registered("DEMOSTBD1", "Engine room")
    can1 = _registered("DEMOSTBD1_can1", NAME, name_by_user="Aft")
    can2 = _registered("DEMOSTBD1_can2", "Old name")
    other = _registered("DEMOPORT1_can1", NAME, entry_id="port")
    unknown = _registered("DEMOSTBD1_can9", NAME)

    device.async_refresh_port_device_names(None, entry)

    # Without a name of its own a port is called as the Senquip is
    assert (can1.name, can1.name_by_user) == ("Engine room", "Aft")
    assert can2.name == "Main engine"
    assert senquip.name == "Engine room"
    # Not a port of this entry, and not a port at all
    assert other.name == NAME and unknown.name == NAME


def test_a_registry_that_refuses_costs_no_setup(monkeypatch, caplog):
    entry = _entry()
    entry.data["device_name"] = "Engine room"
    _registered("DEMOSTBD1_can1", NAME)

    def refuse(*args, **kwargs):
        raise RuntimeError("no")

    monkeypatch.setattr(DEVICE_REGISTRY, "async_update_device", refuse)

    device.async_refresh_port_device_names(None, entry)

    assert "Could not bring the names of the port devices" in caplog.text


# ── A Configure form that was open meanwhile ────────────────────────────


def test_configure_does_not_save_over_ports_that_were_changed_meanwhile():
    flow = _flow()
    history = _with_history(flow, _catalogue({"can2": [EEC1]}, THREE_DAYS_AGO))
    form = _run_to_signals(flow, PAYLOAD_CAN2_ON, **{FORGET_HISTORY_FIELD: True})
    # Reconfigure renames a port while the form is open
    entry = flow.config_entry
    ports = deserialize_port_configs(entry.data["port_configs"])
    ports["can1"] = PortConfig(family="can", active=True, protocol="j1939", name="Engine room CAN 1")
    entry.data = {**entry.data, "port_configs": serialize_port_configs(ports)}

    result = asyncio.run(flow.async_step_select_signals(signal_input(form, ticked(form))))

    assert result == {"type": "abort", "reason": "entry_changed"}
    assert flow.hass.saved is None and flow.hass.reloaded is None
    # Nothing of what the form asked for is done, the forgetting included
    history.async_clear_can_catalogue.assert_not_awaited()


def test_configure_does_not_save_over_signals_that_were_changed_meanwhile():
    flow = _flow()
    form = _run_to_signals(flow, PAYLOAD_CAN2_ON)
    entry = flow.config_entry
    entry.data = {**entry.data, "selected_signals": [*SELECTED, "internal.main.ambient"]}

    result = asyncio.run(flow.async_step_select_signals(signal_input(form, ticked(form))))

    assert result == {"type": "abort", "reason": "entry_changed"}
    assert flow.hass.saved is None


def test_configure_saves_when_only_the_name_or_the_topic_changed_meanwhile():
    flow = _flow()
    form = _run_to_signals(flow, PAYLOAD_CAN2_ON)
    entry = flow.config_entry
    entry.data = {**entry.data, "device_name": "Engine room", "mqtt_topic": "senquip/new/json"}

    result = asyncio.run(flow.async_step_select_signals(signal_input(form, ticked(form))))

    assert result.get("reason") != "entry_changed"
    # What Reconfigure saved is kept
    assert flow.hass.saved["device_name"] == "Engine room"
    assert flow.hass.saved["mqtt_topic"] == "senquip/new/json"
    assert flow.hass.reloaded == "stbd"
