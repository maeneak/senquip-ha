"""Options flow must not drop a CAN port, or its signals, that is silent while discovering.

Senquip leaves a CAN port out of the payload while the ECU on it is powered
off. Re-running Configure with the engine off used to switch the port off and
delete every entity on it.
"""

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from custom_components.senquip.config_flow import (
    SenquipOptionsFlow,
    _merge_detected_ports,
    _retained_signal_options,
)
from custom_components.senquip.const import (
    PortConfig,
    build_default_port_configs,
    deserialize_port_configs,
    serialize_port_configs,
)

MAN = "man_d2862.json"
CAN2_SIGNALS = [
    "can.can2.j1939.spn190",
    "can.can2.j1939.spn110",
    "can.can2.j1939.dm1.red_stop",
]
SELECTED = ["internal.main.vin", "can.can1.j1939.spn190", *CAN2_SIGNALS]

# EEC1 at 1486 rpm
EEC1 = {"id": 0x0CF00400, "data": "F07D7D702EFFFFFF"}
PAYLOAD_CAN2_OFF = {"deviceid": "HE8EV12LF", "vin": 28.2, "can1": [EEC1]}
PAYLOAD_CAN2_ON = {**PAYLOAD_CAN2_OFF, "can2": [EEC1]}


def _port_configs() -> dict[str, PortConfig]:
    configs = build_default_port_configs({"internal": True, "can1": True, "can2": True})
    configs["can2"] = PortConfig(family="can", active=True, protocol="j1939", profiles=(MAN,))
    return configs


class _Hass:
    def __init__(self) -> None:
        self.saved: dict | None = None
        self.reloaded: str | None = None
        self.config_entries = SimpleNamespace(
            async_update_entry=self._update_entry,
            async_reload=self._reload,
        )

    def _update_entry(self, entry, data):
        self.saved = data

    async def _reload(self, entry_id):
        self.reloaded = entry_id

    async def async_add_executor_job(self, func, *args):
        return func(*args)


def _flow(selected: list[str] = SELECTED) -> SenquipOptionsFlow:
    entry = SimpleNamespace(
        entry_id="stbd",
        data={
            "mqtt_topic": "senquip/quad/stbd/json",
            "device_id": "HE8EV12LF",
            "device_name": "Starboard Senquip",
            "selected_signals": list(selected),
            "port_configs": serialize_port_configs(_port_configs()),
        },
    )
    flow = SenquipOptionsFlow(entry)
    flow.hass = _Hass()
    return flow


def _discover(flow: SenquipOptionsFlow, payload: dict) -> None:
    async def fake_subscribe(hass, topic, on_message, qos=0):
        on_message(SimpleNamespace(topic=topic, payload=json.dumps(payload)))
        return lambda: None

    with (
        patch(
            "custom_components.senquip.config_flow.mqtt.async_wait_for_mqtt_client",
            AsyncMock(return_value=True),
        ),
        patch("custom_components.senquip.config_flow.mqtt.async_subscribe", new=fake_subscribe),
    ):
        asyncio.run(flow._async_discover())


def _run_to_signals(flow: SenquipOptionsFlow, payload: dict) -> dict:
    """Discover, accept the Configure Ports defaults, return the Select Signals form."""
    _discover(flow, payload)
    ports_form = asyncio.run(flow.async_step_configure_ports())
    user_input = {}
    for port in ("can1", "can2"):
        if f"protocol_{port}" in ports_form["data_schema"]:
            config = flow._port_configs[port]
            user_input[f"protocol_{port}"] = config.protocol
            user_input[f"profiles_{port}"] = list(config.profiles)
    return asyncio.run(flow.async_step_configure_ports(user_input))


def _schema_defaults_and_options(form: dict) -> tuple[list[str], dict[str, str]]:
    schema = form["data_schema"]
    (marker,) = schema.keys()
    selector = schema[marker]
    labels = {opt["value"]: opt["label"] for opt in selector.config.options}
    return marker.default, labels


def test_merge_keeps_active_port_missing_from_sample():
    merged, silent = _merge_detected_ports(_port_configs(), PAYLOAD_CAN2_OFF)
    assert merged["can2"].active is True
    assert merged["can2"].profiles == (MAN,)
    assert silent == ["can2"]
    # A port that was never set up stays off when it is absent
    assert merged["gps"].active is False


def test_merge_activates_newly_present_port_and_reports_no_silent_ports():
    configs = build_default_port_configs({"internal": True, "can1": True})
    merged, silent = _merge_detected_ports(configs, PAYLOAD_CAN2_ON)
    assert merged["can2"].active is True
    assert silent == []


def test_configure_ports_keeps_silent_can2_and_says_why():
    flow = _flow()
    _discover(flow, PAYLOAD_CAN2_OFF)
    form = asyncio.run(flow.async_step_configure_ports())

    schema = form["data_schema"]
    assert "protocol_can2" in schema
    profiles_marker = next(key for key in schema if key == "profiles_can2")
    assert profiles_marker.default == [MAN]
    assert "CAN 2" in form["description_placeholders"]["silent_ports"]


def test_engine_off_reconfigure_keeps_can2_signals():
    """The 27 Nov starboard regression: Configure with the MAN ECU off."""
    flow = _flow()
    form = _run_to_signals(flow, PAYLOAD_CAN2_OFF)
    assert form["step_id"] == "select_signals"

    defaults, labels = _schema_defaults_and_options(form)
    for key in CAN2_SIGNALS:
        assert key in defaults
        assert labels[key].startswith("CAN2: ")
        assert labels[key].endswith("(not reporting now)")
    assert "Engine Speed" in labels["can.can2.j1939.spn190"]
    assert "DM1 Red Stop" in labels["can.can2.j1939.dm1.red_stop"]
    assert form["description_placeholders"]["retained_note"].startswith("3 selected signals")

    asyncio.run(flow.async_step_select_signals({"selected_signals": defaults}))
    saved = flow.hass.saved
    assert set(CAN2_SIGNALS) <= set(saved["selected_signals"])
    can2 = deserialize_port_configs(saved["port_configs"])["can2"]
    assert can2.active is True
    assert can2.protocol == "j1939"
    assert can2.profiles == (MAN,)
    assert flow.hass.reloaded == "stbd"


def test_unticking_every_signal_of_a_silent_port_switches_it_off():
    flow = _flow()
    _run_to_signals(flow, PAYLOAD_CAN2_OFF)
    asyncio.run(
        flow.async_step_select_signals(
            {"selected_signals": ["internal.main.vin", "can.can1.j1939.spn190"]}
        )
    )
    can2 = deserialize_port_configs(flow.hass.saved["port_configs"])["can2"]
    assert can2.active is False
    # Profile kept so turning the port back on later restores it
    assert can2.profiles == (MAN,)


def test_silent_port_with_no_signals_before_stays_on():
    flow = _flow(selected=["internal.main.vin", "can.can1.j1939.spn190"])
    _run_to_signals(flow, PAYLOAD_CAN2_OFF)
    asyncio.run(
        flow.async_step_select_signals(
            {"selected_signals": ["internal.main.vin", "can.can1.j1939.spn190"]}
        )
    )
    can2 = deserialize_port_configs(flow.hass.saved["port_configs"])["can2"]
    assert can2.active is True


def test_no_notes_when_every_port_and_signal_reports():
    flow = _flow(selected=["internal.main.vin", "can.can1.j1939.spn190", "can.can2.j1939.spn190"])
    _discover(flow, PAYLOAD_CAN2_ON)
    ports_form = asyncio.run(flow.async_step_configure_ports())
    assert ports_form["description_placeholders"]["silent_ports"] == ""

    form = _run_to_signals(flow, PAYLOAD_CAN2_ON)
    defaults, labels = _schema_defaults_and_options(form)
    assert form["description_placeholders"]["retained_note"] == ""
    assert not any(label.endswith("(not reporting now)") for label in labels.values())
    assert "can.can2.j1939.spn190" in defaults


def test_retained_options_cover_internal_and_event_keys_once():
    options = _retained_signal_options(
        ["internal.main.vin", "internal.main.custom_x", "event.main.last", "internal.main.vsys"],
        {"internal.main.vsys"},
        _port_configs(),
        {},
    )
    labels = {opt["value"]: opt["label"] for opt in options}
    assert labels == {
        "internal.main.vin": "Internal: Input Voltage (not reporting now)",
        "internal.main.custom_x": "Internal: Custom X (not reporting now)",
        "event.main.last": "Events: Last Event (not reporting now)",
    }


def test_retained_options_drop_can_keys_for_inactive_port_or_changed_protocol():
    configs = _port_configs()
    configs["can1"] = PortConfig(family="can", active=False, protocol="j1939", profiles=())
    configs["can2"] = PortConfig(family="can", active=True, protocol="nmea2000", profiles=())
    options = _retained_signal_options(
        ["can.can1.j1939.spn190", "can.can2.j1939.spn190", "can.can2.nmea2000.raw.130306"],
        set(),
        configs,
        {},
    )
    assert [opt["value"] for opt in options] == ["can.can2.nmea2000.raw.130306"]
