"""Options flow must not drop a CAN port, or its signals, that is silent while discovering.

Senquip leaves a CAN port out of the payload while the ECU on it is powered
off. Re-running Configure with the engine off used to switch the port off and
deselect its signals, leaving every entity on it unavailable.
"""

import asyncio
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from custom_components.senquip.can_profiles.loader import discover_profiles
from custom_components.senquip.can_protocols.registry import get_can_protocol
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
from tests.ha_stubs import start_options_flow

MAN = "man_d2862.json"
# SPN 800005 (MAN gearbox status) is only defined by the MAN profile
MAN_ONLY_SPN = "can.can2.j1939.spn800005"
CAN2_SIGNALS = [
    "can.can2.j1939.spn190",
    "can.can2.j1939.spn110",
    "can.can2.j1939.dm1.red_stop",
    MAN_ONLY_SPN,
]
CAN1_AND_INTERNAL = ["internal.main.vin", "can.can1.j1939.spn190"]
SELECTED = [*CAN1_AND_INTERNAL, *CAN2_SIGNALS]

# EEC1 at 1486 rpm
EEC1 = {"id": 0x0CF00400, "data": "F07D7D702EFFFFFF"}
PAYLOAD_CAN2_OFF = {"deviceid": "DEMOSTBD1", "vin": 28.2, "can1": [EEC1]}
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
            "device_id": "DEMOSTBD1",
            "device_name": "Starboard Senquip",
            "selected_signals": list(selected),
            "port_configs": serialize_port_configs(_port_configs()),
        },
    )
    return start_options_flow(SenquipOptionsFlow, entry, _Hass())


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


def _run_to_signals(flow: SenquipOptionsFlow, payload: dict, **overrides) -> dict:
    """Discover, submit Configure Ports (defaults plus overrides), return Select Signals."""
    _discover(flow, payload)
    ports_form = asyncio.run(flow.async_step_configure_ports())
    user_input = {str(marker): marker.default for marker in ports_form["data_schema"]}
    user_input.update(overrides)
    return asyncio.run(flow.async_step_configure_ports(user_input))


def _schema_defaults_and_options(form: dict) -> tuple[list[str], dict[str, str]]:
    schema = form["data_schema"]
    (marker,) = schema.keys()
    selector = schema[marker]
    labels = {opt["value"]: opt["label"] for opt in selector.config.options}
    return marker.default, labels


def _save(flow: SenquipOptionsFlow, selected: list[str]) -> tuple[list[str], PortConfig]:
    asyncio.run(flow.async_step_select_signals({"selected_signals": selected}))
    saved = flow.hass.saved
    return saved["selected_signals"], deserialize_port_configs(saved["port_configs"])["can2"]


def test_merge_keeps_active_port_missing_from_sample():
    merged, silent = _merge_detected_ports(_port_configs(), PAYLOAD_CAN2_OFF)
    assert merged["can2"].active is True
    assert merged["can2"].profiles == (MAN,)
    assert silent == ["can2"]
    # A port that was never set up stays off when it is absent
    assert merged["gps"].active is False


def test_merge_non_can_ports_follow_the_sample():
    configs = build_default_port_configs({"internal": True, "gps": True, "can2": True})
    merged, silent = _merge_detected_ports(configs, PAYLOAD_CAN2_OFF)
    assert merged["gps"].active is False
    assert merged["internal"].active is True
    assert silent == ["can2"]


def test_merge_activates_newly_present_port_and_reports_no_silent_ports():
    configs = build_default_port_configs({"internal": True, "can1": True})
    merged, silent = _merge_detected_ports(configs, PAYLOAD_CAN2_ON)
    assert merged["can2"].active is True
    assert silent == []


def test_configure_ports_keeps_silent_can2_and_offers_keep_toggle():
    flow = _flow()
    _discover(flow, PAYLOAD_CAN2_OFF)
    form = asyncio.run(flow.async_step_configure_ports())

    schema = form["data_schema"]
    markers = {str(marker): marker for marker in schema}
    assert markers["keep_can2"].default is True
    assert schema[markers["keep_can2"]] is bool
    assert "keep_can1" not in markers  # CAN1 is reporting
    assert markers["profiles_can2"].default == [MAN]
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
    assert form["description_placeholders"]["retained_note"].startswith("4 selected signals")

    selected, can2 = _save(flow, defaults)
    assert set(CAN2_SIGNALS) <= set(selected)
    assert can2.active is True
    assert can2.protocol == "j1939"
    assert can2.profiles == (MAN,)
    assert flow.hass.reloaded == "stbd"


def test_turning_off_silent_port_removes_it_and_its_signals():
    flow = _flow()
    form = _run_to_signals(flow, PAYLOAD_CAN2_OFF, keep_can2=False)
    defaults, labels = _schema_defaults_and_options(form)
    assert not any(key.startswith("can.can2.") for key in labels)

    selected, can2 = _save(flow, defaults)
    assert not any(key.startswith("can.can2.") for key in selected)
    assert can2.active is False
    # Protocol and profile remembered for when the port reports again
    assert can2.profiles == (MAN,)
    assert _merge_detected_ports({"can2": can2}, PAYLOAD_CAN2_ON)[0]["can2"].active is True


def test_silent_port_with_no_signals_stays_on_by_default():
    flow = _flow(selected=CAN1_AND_INTERNAL)
    form = _run_to_signals(flow, PAYLOAD_CAN2_OFF)
    defaults, _ = _schema_defaults_and_options(form)
    _, can2 = _save(flow, defaults)
    assert can2.active is True


def test_protocol_change_on_silent_port_keeps_port_and_drops_old_signals():
    flow = _flow()
    form = _run_to_signals(
        flow, PAYLOAD_CAN2_OFF, protocol_can2="nmea2000", profiles_can2=[]
    )
    defaults, labels = _schema_defaults_and_options(form)
    assert not any(key.startswith("can.can2.") for key in labels)

    _, can2 = _save(flow, defaults)
    assert can2.active is True
    assert can2.protocol == "nmea2000"


def test_removing_profile_drops_signals_only_it_defined():
    flow = _flow()
    form = _run_to_signals(flow, PAYLOAD_CAN2_ON, profiles_can2=[])
    defaults, labels = _schema_defaults_and_options(form)
    assert MAN_ONLY_SPN not in labels
    # Standard SPNs from the sample, and absent ones still decodable, stay
    assert "can.can2.j1939.spn190" in defaults
    assert "can.can2.j1939.spn110" in defaults


def test_profile_spn_absent_from_sample_is_kept_while_profile_stays():
    flow = _flow()
    form = _run_to_signals(flow, PAYLOAD_CAN2_ON)
    defaults, labels = _schema_defaults_and_options(form)
    assert MAN_ONLY_SPN in defaults
    assert labels[MAN_ONLY_SPN].endswith("(not reporting now)")
    # Discovered signals are not repeated as retained
    assert not labels["can.can2.j1939.spn190"].endswith("(not reporting now)")


def test_no_notes_when_every_port_and_signal_reports():
    flow = _flow(selected=[*CAN1_AND_INTERNAL, "can.can2.j1939.spn190"])
    _discover(flow, PAYLOAD_CAN2_ON)
    ports_form = asyncio.run(flow.async_step_configure_ports())
    assert ports_form["description_placeholders"]["silent_ports"] == ""
    assert "keep_can2" not in ports_form["data_schema"]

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


def test_j1939_is_signal_decodable_follows_profiles():
    profiles = discover_profiles(Path("custom_components/senquip/can_profiles"))
    j1939 = get_can_protocol("j1939")
    base, _ = j1939.build_decoder([])
    with_man, _ = j1939.build_decoder([profiles[MAN]])

    assert j1939.is_signal_decodable("can.can2.j1939.spn190", base)
    assert not j1939.is_signal_decodable(MAN_ONLY_SPN, base)
    assert j1939.is_signal_decodable(MAN_ONLY_SPN, with_man)
    assert j1939.is_signal_decodable("can.can2.j1939.dm1.red_stop", base)
    # The MAN overlay replaces the PGN carrying SPN 114: still defined, never decoded
    assert with_man.get_spn_def(114) is not None
    assert j1939.is_signal_decodable("can.can2.j1939.spn114", base)
    assert not j1939.is_signal_decodable("can.can2.j1939.spn114", with_man)
    # A raw PGN only has a value while no definition decodes it
    assert base.get_pgn_def(65308) is None
    assert j1939.is_signal_decodable("can.can2.j1939.raw.65308", base)
    assert not j1939.is_signal_decodable("can.can2.j1939.raw.65308", with_man)
    assert not j1939.is_signal_decodable("can.can2.j1939.spnX", base)


def test_raw_protocol_is_signal_decodable_only_for_its_raw_keys():
    nmea = get_can_protocol("nmea2000")
    assert nmea.is_signal_decodable("can.can1.nmea2000.raw.130306", None)
    assert not nmea.is_signal_decodable("can.can1.j1939.raw.130306", None)


def test_j1939_dm1_and_raw_decodability_match_runtime():
    j1939 = get_can_protocol("j1939")
    base, _ = j1939.build_decoder([])
    for field in ("active_fault", "active_fault_count", "red_stop", "mil", "occurrence_count"):
        assert j1939.is_signal_decodable(f"can.can2.j1939.dm1.{field}", base)
    assert not j1939.is_signal_decodable("can.can2.j1939.dm1.lamp_red", base)
    # A defined PGN whose SPNs have no definitions still publishes its raw value
    pgn_def = SimpleNamespace(spns=(999999,))
    decoder = SimpleNamespace(get_pgn_def=lambda pgn: pgn_def, get_spn_def=lambda spn: None)
    assert j1939.is_signal_decodable("can.can2.j1939.raw.65308", decoder)
