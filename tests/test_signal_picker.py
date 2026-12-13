"""The Select Signals form: sorted by port and kind, a recommended set ticked.

The form was one list of every signal, each ticked when it had a value. It
now has a section for the Senquip and one for each CAN port, a port's section
has a list for each kind of signal, and at setup only the recommended signals
are ticked.
"""

from __future__ import annotations

import asyncio
import json
import re
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest

from custom_components.senquip.can_protocols.base import (
    SIGNAL_KIND_FAULT,
    SIGNAL_KIND_FRAME,
    SIGNAL_KIND_MEASUREMENT,
    SIGNAL_KIND_STATE,
    SIGNAL_KIND_UNRECOGNISED,
)
from custom_components.senquip.can_protocols.j1939.database import (
    NOT_RECOMMENDED_SPNS,
    SPN_DATABASE,
)
from custom_components.senquip.can_protocols.registry import get_can_protocol
from custom_components.senquip.config_flow import (
    PORT_SIGNAL_FIELDS,
    RAW_SIGNALS_FIELD,
    SENQUIP_SECTION,
    VALUES_FIELD,
    DiscoveredSignal,
    SenquipConfigFlow,
    _classify_payload,
    _natural,
    _port_headings,
    _signal_label,
    _signal_place,
)
from custom_components.senquip.const import (
    CAN_PORTS,
    INTERNAL_NOT_RECOMMENDED,
    KNOWN_INTERNAL_SENSORS,
    PortConfig,
    build_default_port_configs,
    deserialize_port_configs,
    serialize_port_configs,
)
from tests.signal_form import lists, offered, place_of, signal_input, ticked
from tests.test_can_catalogue import THREE_DAYS_AGO, _catalogue, _with_history
from tests.test_options_flow_absent_ports import (
    MAN,
    PAYLOAD_CAN2_OFF,
    PAYLOAD_CAN2_ON,
    SELECTED,
    _flow,
    _run_to_signals,
)

ROOT = Path(__file__).resolve().parents[1] / "custom_components" / "senquip"
J1939 = get_can_protocol("j1939")

EEC1 = {"id": 0x0CF00400, "data": "F07D7D702EFFFFFF"}  # 1486 rpm, torque figures
ET1 = {"id": 0x18FEEE00, "data": "7BFFFFFFFFFFFFFF"}  # coolant only, the rest N/A
CLOCK = {"id": 0x18FEE600, "data": "781E0A0C3429FFFF"}  # 10:30:30 on 13 December 2026
UNKNOWN_HIGH = {"id": 0x18FDC600, "data": "FF04FFFFFFFFFFFF"}  # PGN 64966
UNKNOWN_LOW = {"id": 0x18230000, "data": "0102030405060708"}  # PGN 8960
NMEA_WIND = {"id": 0x09FD0200, "data": "00112233445566FF"}  # PGN 130306
PAYLOAD = {
    "deviceid": "DEMOSTBD1",
    "ts": 1797000000.0,
    "vin": 28.2,
    "vsys": 4.05,
    "ambient": 33.9,
    "accel_x": 1.02,
    "roll": -0.7,
    "light": 0,
    "motion": 304,
    "movement_hrs": 12.5,
    "wifi_rssi": -24,
    "wifi_ip": "192.0.2.10",
    "state": 0,
    "cp7": 0.4,
    "events": [{"msg": "Device started"}],
    "can1": [EEC1, ET1, CLOCK, UNKNOWN_HIGH, UNKNOWN_LOW],
    "can2": [NMEA_WIND],
}


def _configs(can1_name: str | None = None, can2_name: str | None = None) -> dict[str, PortConfig]:
    configs = build_default_port_configs({"internal": True, "can1": True, "can2": True})
    configs["can1"] = PortConfig(family="can", active=True, protocol="j1939", name=can1_name)
    configs["can2"] = PortConfig(family="can", active=True, protocol="nmea2000", name=can2_name)
    return configs


def _setup_form(configs: dict[str, PortConfig] | None = None, payload: dict = PAYLOAD) -> dict:
    """Select Signals as it opens when a Senquip is added."""
    configs = configs or _configs()
    flow = SenquipConfigFlow()
    flow._device_name = "Starboard Senquip"
    flow._device_id = "DEMOSTBD1"
    flow._mqtt_topic = "senquip/quad/stbd/json"
    flow._port_configs = configs
    flow._discovered_signals = _classify_payload(payload, configs, {})[0]
    form = asyncio.run(flow.async_step_select_signals())
    form["flow"] = flow
    return form


# ── Where a signal is listed ────────────────────────────────────────────


def test_the_form_has_a_section_for_the_senquip_and_each_port_and_a_list_for_each_kind():
    form = _setup_form()

    assert list(lists(form)) == [
        ("senquip", "values"),
        ("can1", "measurements"),
        ("can1", "states"),
        ("can1", "faults"),
        ("can1_raw", "raw_signals"),
        ("can2", "frames"),
    ]
    assert place_of(form, "internal.main.vin") == ("senquip", "values")
    assert place_of(form, "event.main.last") == ("senquip", "values")
    assert place_of(form, "can.can1.j1939.spn190") == ("can1", "measurements")
    assert place_of(form, "can.can1.j1939.spn899") == ("can1", "states")
    assert place_of(form, "can.can1.j1939.spn1675") == ("can1", "states")
    assert place_of(form, "can.can1.j1939.dm1.active_fault") == ("can1", "faults")
    assert place_of(form, "can.can1.j1939.raw.64966") == ("can1_raw", "raw_signals")
    assert place_of(form, "can.can2.nmea2000.raw.130306") == ("can2", "frames")


def test_a_port_without_signals_has_no_section():
    payload = {key: value for key, value in PAYLOAD.items() if key not in ("can2", "events")}
    form = _setup_form(payload=payload)
    assert {section for section, _ in lists(form)} == {"senquip", "can1", "can1_raw"}


def test_each_section_is_open_but_the_one_of_unrecognised_frames():
    form = _setup_form()
    collapsed = {str(key): part.options for key, part in form["data_schema"].items()}
    assert collapsed == {
        "senquip": {"collapsed": False},
        "can1": {"collapsed": False},
        "can1_raw": {"collapsed": True},
        "can2": {"collapsed": False},
    }


@pytest.mark.parametrize(
    ("key", "kind", "place"),
    [
        ("internal.main.vin", "", (SENQUIP_SECTION, VALUES_FIELD)),
        ("event.main.last", "", (SENQUIP_SECTION, VALUES_FIELD)),
        ("internal.main.vin", SIGNAL_KIND_FAULT, (SENQUIP_SECTION, VALUES_FIELD)),
        ("can.can1.j1939.spn190", SIGNAL_KIND_MEASUREMENT, ("can1", "measurements")),
        ("can.can2.j1939.spn1675", SIGNAL_KIND_STATE, ("can2", "states")),
        ("can.can2.j1939.dm1.mil", SIGNAL_KIND_FAULT, ("can2", "faults")),
        ("can.can1.nmea2000.raw.130306", SIGNAL_KIND_FRAME, ("can1", "frames")),
        ("can.can2.j1939.raw.65300", SIGNAL_KIND_UNRECOGNISED, ("can2_raw", RAW_SIGNALS_FIELD)),
        # A kind the form has no list for
        ("can.can1.j1939.spn190", "", ("can1", "measurements")),
        ("can.can1.j1939.spn190", "other", ("can1", "measurements")),
    ],
)
def test_the_place_of_a_signal(key, kind, place):
    assert _signal_place(key, kind) == place


def test_the_kinds_of_j1939_signals():
    decoder, _ = J1939.build_decoder([])
    kinds = {
        "can.can1.j1939.spn190": SIGNAL_KIND_MEASUREMENT,  # rpm
        "can.can1.j1939.spn110": SIGNAL_KIND_MEASUREMENT,
        "can.can1.j1939.spn964": SIGNAL_KIND_MEASUREMENT,  # the year has a unit in the table
        "can.can1.j1939.spn1675": SIGNAL_KIND_STATE,  # one of a list
        "can.can1.j1939.spn899": SIGNAL_KIND_STATE,  # a number without a unit
        "can.can1.j1939.spn999999": SIGNAL_KIND_STATE,  # not in the table
        "can.can1.j1939.spnx": SIGNAL_KIND_STATE,
        "can.can1.j1939.dm1.active_fault": SIGNAL_KIND_FAULT,
        "can.can1.j1939.dm53.active_fault_count": SIGNAL_KIND_FAULT,
        "can.can1.j1939.raw.65300": SIGNAL_KIND_UNRECOGNISED,
    }
    assert {key: J1939.signal_kind(key, decoder) for key in kinds} == kinds


@pytest.mark.parametrize(
    ("states", "unit", "kind"),
    [
        (None, "rpm", SIGNAL_KIND_MEASUREMENT),
        (None, None, SIGNAL_KIND_STATE),
        (None, "", SIGNAL_KIND_STATE),
        ({0: "Off", 1: "On"}, None, SIGNAL_KIND_STATE),
        # A profile can give a signal both: its sensor shows one of the states
        ({0: "Off", 1: "On"}, "rpm", SIGNAL_KIND_STATE),
    ],
)
def test_a_signal_with_a_list_of_states_is_a_state_whatever_its_unit(states, unit, kind):
    decoder = SimpleNamespace(get_spn_def=lambda spn: SimpleNamespace(states=states, unit=unit))
    assert J1939.signal_kind("can.can1.j1939.spn700001", decoder) == kind


@pytest.mark.parametrize("protocol_id", ["nmea2000", "iso11783", "canopen"])
def test_a_protocol_that_decodes_nothing_lists_frames(protocol_id):
    protocol = get_can_protocol(protocol_id)
    if protocol is None:
        pytest.skip(f"no {protocol_id} protocol")
    decoder, _ = protocol.build_decoder([])
    assert protocol.signal_kind(f"can.can1.{protocol_id}.raw.130306", decoder) == SIGNAL_KIND_FRAME


# ── The order and the labels ────────────────────────────────────────────


def test_a_label_is_the_name_and_the_sample_without_the_port():
    labels = offered(_setup_form())
    assert labels["can.can1.j1939.spn190"] == "Engine Speed (1486 rpm)"
    assert labels["internal.main.vin"] == "Input Voltage (28.20 V)"
    assert labels["event.main.last"] == "Last Event (Device started)"
    assert labels["can.can1.j1939.spn175"] == "Engine Oil Temperature 1 (not available)"
    assert not [label for label in labels.values() if label.startswith(("CAN", "Internal:", "Events:"))]


def test_only_a_can_signal_without_a_value_is_called_not_available():
    signal = DiscoveredSignal(
        key="can.can1.j1939.spn175", name="Oil", sample_value=None, unit="deg C", default_selected=False
    )
    assert _signal_label(signal) == "Oil (not available)"
    assert _signal_label(signal, "last seen 3 days ago") == "Oil (not available, last seen 3 days ago)"
    assert _signal_label(replace(signal, key="internal.main.cp7")) == "Oil"
    assert _signal_label(replace(signal, key="event.main.last")) == "Oil"


def test_a_value_is_listed_as_its_entity_shows_it():
    """With the unit and the decimals of the entity, not of the J1939 tables."""
    labels = offered(_setup_form())

    # The tables write "deg C", and a decoded speed has three decimals
    assert labels["can.can1.j1939.spn110"] == "Engine Coolant Temperature (83 °C)"
    assert labels["can.can1.j1939.spn190"] == "Engine Speed (1486 rpm)"
    assert not [label for label in labels.values() if "deg C" in label]
    # The entity of the year has no unit, so the tables' "year" is not shown
    assert labels["can.can1.j1939.spn964"] == "Year (2026)"
    # The Senquip's own values have the decimals of their entities too
    assert labels["internal.main.vin"] == "Input Voltage (28.20 V)"
    # A value the integration has no description for is listed as received
    assert labels["internal.main.cp7"] == "Cp7 (0.4)"


@pytest.mark.parametrize(
    ("sample", "precision", "shown"),
    [
        (1500.375, 0, "1500"),
        (36.9375, 1, "36.9"),
        (87, 1, "87.0"),
        (0.0938, 2, "0.09"),
        (-0.03, 1, "-0.0"),
        (1500.375, None, "1500.375"),
        # A half is rounded away from zero, as the frontend rounds a state:
        # the speed has a resolution of 0.125 rpm, so 1486.5 is a usual value
        (1486.5, 0, "1487"),
        (2.5, 0, "3"),
        (-2.5, 0, "-3"),
        (0.125, 2, "0.13"),
        # A number in text is a number to its sensor, and here
        ("28.2", 2, "28.20"),
        (" 28.25 ", 1, "28.3"),
        # As the number that its sensor makes of it: 28.15 is a little less
        # than that in binary, and the frontend rounds what it is
        ("28.15", 1, "28.1"),
        (28.15, 1, "28.1"),
        # Only a number: a state, and a switch, are listed as received
        ("Running", 1, "Running"),
        ("", 1, None),
        (True, 1, "True"),
        (False, 0, "False"),
        # What cannot be written out is listed as received, not refused
        (10**400, 2, str(10**400)),
        (1e30, 2, "1e+30"),
        (float("inf"), 1, "inf"),
        (float("nan"), 1, "nan"),
        ("1e999", 1, "1e999"),
        ("nan", 1, "nan"),
    ],
)
def test_a_number_is_written_with_the_decimals_of_its_entity(sample, precision, shown):
    signal = DiscoveredSignal(
        key="can.can1.j1939.spn190",
        name="Speed",
        sample_value=sample,
        unit=None,
        default_selected=True,
        precision=precision,
    )
    # A CAN signal without a sample is "not available"
    assert _signal_label(signal) == f"Speed ({shown or 'not available'})"


def test_a_senquip_that_has_logged_no_event_lists_the_event_by_its_name():
    form = _setup_form(payload={**PAYLOAD, "events": []})
    assert offered(form)["event.main.last"] == "Last Event"
    assert "event.main.last" in ticked(form)


def test_each_list_is_in_the_order_of_its_names():
    form = _setup_form()
    for (section, field), (_, selector) in lists(form).items():
        if field == "faults":
            continue
        names = [option["label"].split(" (")[0] for option in selector.config.options]
        assert names == sorted(names, key=_natural), (section, field)
        assert len(names) == len(set(names))
    measurements = list(offered(form, "can1", "measurements").values())
    assert measurements[0].startswith("Actual Engine Torque")


def test_the_fault_fields_keep_their_order():
    faults = list(offered(_setup_form(), "can1", "faults"))
    assert faults[:2] == ["can.can1.j1939.dm1.active_fault", "can.can1.j1939.dm1.active_fault_count"]
    assert faults[-1] == "can.can1.j1939.dm1.occurrence_count"


def test_frames_are_in_the_order_of_their_numbers():
    raw = list(offered(_setup_form(), "can1_raw"))
    assert raw == ["can.can1.j1939.raw.8960", "can.can1.j1939.raw.64966"]


@pytest.mark.parametrize(
    ("names", "ordered"),
    [
        (["Unknown PGN 65300", "Unknown PGN 900"], ["Unknown PGN 900", "Unknown PGN 65300"]),
        (["Turbo 10", "Turbo 2", "turbo 1"], ["turbo 1", "Turbo 2", "Turbo 10"]),
        (["b", "A", "c"], ["A", "b", "c"]),
        (["2 Stroke", "Engine", "10 Bar"], ["2 Stroke", "10 Bar", "Engine"]),
        (["Engine", "", "Engine Speed"], ["", "Engine", "Engine Speed"]),
        # A raised or lowered figure is a digit to Python, and no number
        (["Volume x10³", "Volume x2", "CO₂ 1"], ["CO₂ 1", "Volume x2", "Volume x10³"]),
        (["Tank ٣", "Tank 12"], ["Tank ٣", "Tank 12"]),
    ],
)
def test_names_are_sorted_with_their_numbers_as_numbers(names, ordered):
    assert sorted(names, key=_natural) == ordered


# ── The recommended set ─────────────────────────────────────────────────


def test_setup_ticks_the_recommended_signals_only():
    form = _setup_form()
    on = set(ticked(form))

    # What an engine is watched by
    assert {"can.can1.j1939.spn190", "can.can1.j1939.spn110", "can.can1.j1939.spn513"} <= on
    # Sent with a value, but the clock and the detail of the control are not
    clock = {f"can.can1.j1939.spn{spn}" for spn in (959, 960, 961, 962, 963, 964)}
    assert clock <= set(offered(form)) and not clock & on
    assert offered(form)["can.can1.j1939.spn964"] == "Year (2026)"
    assert "can.can1.j1939.spn512" not in on and "can.can1.j1939.spn899" not in on
    # Not available now
    assert "can.can1.j1939.spn175" not in on
    # The Senquip's own: the supply, the temperature, what the user scripted
    senquip = {key for key in on if place_of(form, key)[0] == "senquip"}
    assert senquip == {
        "internal.main.vin",
        "internal.main.ambient",
        "internal.main.movement_hrs",
        "internal.main.wifi_rssi",
        "internal.main.cp7",
        "event.main.last",
    }
    # Faults as before: the fault and the lamps a panel shows
    assert {key for key in on if ".dm1." in key} == {
        f"can.can1.j1939.dm1.{field}"
        for field in ("active_fault", "active_fault_count", "protect_lamp", "amber_warning", "red_stop")
    }
    # No unrecognised frame; every frame of a protocol that decodes nothing
    assert not [key for key in on if ".j1939.raw." in key]
    assert "can.can2.nmea2000.raw.130306" in on


def test_a_signal_two_units_send_is_recommended_as_one_is():
    """The first unit reports not available, the second a value."""
    idle = "FFFFFFFFFFFFFFFF"
    frames = [
        {"id": 0x18FEE600, "data": idle},
        {"id": 0x18FEE601, "data": CLOCK["data"]},
        {"id": 0x0CF00400, "data": idle},
        {"id": 0x0CF00401, "data": EEC1["data"]},
    ]
    decoder, _ = J1939.build_decoder([])

    signals = {signal.key: signal for signal in J1939.discover_signals(frames, "can1", decoder)}

    year = signals["can.can1.j1939.spn964"]
    assert (year.sample_value, year.default_selected) == (2026, False)
    assert not [spn for spn in (959, 960, 961, 962, 963) if signals[f"can.can1.j1939.spn{spn}"].default_selected]
    speed = signals["can.can1.j1939.spn190"]
    assert (speed.sample_value, speed.default_selected) == (1486.0, True)
    # The same, with the value first
    again = {s.key: s for s in J1939.discover_signals(frames[::-1], "can1", decoder)}
    assert again["can.can1.j1939.spn964"].default_selected is False
    assert again["can.can1.j1939.spn190"].default_selected is True


def test_what_is_not_recommended_is_still_offered():
    form = _setup_form()
    labels = offered(form)
    for key in ("vsys", "accel_x", "roll", "light", "motion", "wifi_ip", "state"):
        assert f"internal.main.{key}" in labels
        assert f"internal.main.{key}" not in ticked(form)


def test_saving_the_form_as_it_opens_saves_the_recommended_set():
    form = _setup_form()
    recommended = ticked(form)

    result = asyncio.run(form["flow"].async_step_select_signals(signal_input(form, recommended)))

    assert result["data"]["selected_signals"] == recommended
    assert len(recommended) == len(set(recommended)) > 10


def test_the_lists_of_what_is_not_recommended_name_signals_that_exist():
    assert NOT_RECOMMENDED_SPNS <= set(SPN_DATABASE)
    decoder, _ = J1939.build_decoder([])
    assert all(decoder.is_spn_decoded(spn) for spn in NOT_RECOMMENDED_SPNS)
    assert INTERNAL_NOT_RECOMMENDED <= set(KNOWN_INTERNAL_SENSORS)
    # Most of the table is recommended
    assert len(NOT_RECOMMENDED_SPNS) < len(SPN_DATABASE) / 3


def test_a_signal_of_a_profile_is_recommended():
    from custom_components.senquip.can_profiles.loader import discover_profiles

    profiles = discover_profiles(ROOT / "can_profiles")
    decoder, errors = J1939.build_decoder([profiles[MAN]])
    assert not errors
    gearbox = {"id": 0x18FF1C00, "data": "01FFFFFFFFFFFFFF"}  # PGN 65308, neutral
    signals = {signal.key: signal for signal in J1939.discover_signals([gearbox], "can2", decoder)}
    assert signals["can.can2.j1939.spn800005"].default_selected is True


# ── The headings ────────────────────────────────────────────────────────


def test_a_port_is_headed_by_its_name_and_the_port():
    assert _port_headings(_configs("Generator", None)) == {
        "can1_name": "Generator (CAN 1)",
        "can2_name": "CAN 2",
    }
    # Both are given whatever is shown: the texts of the sections name them
    assert _port_headings({}) == {"can1_name": "CAN 1", "can2_name": "CAN 2"}


def test_the_form_is_given_the_headings():
    form = _setup_form(_configs("Generator", "Wind"))
    placeholders = form["description_placeholders"]
    assert placeholders["can1_name"] == "Generator (CAN 1)"
    assert placeholders["can2_name"] == "Wind (CAN 2)"
    assert placeholders["signal_count"] == str(len(offered(form)))


def _texts(flow: str) -> dict:
    data = json.loads((ROOT / "translations" / "en.json").read_text(encoding="utf-8"))
    return data[flow]["step"]["select_signals"]


@pytest.mark.parametrize("flow", ["config", "options"])
def test_every_section_and_list_has_a_text(flow):
    texts = _texts(flow)
    assert "data" not in texts
    expected = {"senquip": {VALUES_FIELD}}
    for port_id in CAN_PORTS:
        expected[port_id] = set(PORT_SIGNAL_FIELDS)
        expected[f"{port_id}_raw"] = {RAW_SIGNALS_FIELD}
    assert {key: set(part["data"]) for key, part in texts["sections"].items()} == expected
    for key, part in texts["sections"].items():
        assert part["name"], key
        assert all(part["data"].values()), key


@pytest.mark.parametrize("flow", ["config", "options"])
def test_the_texts_use_only_what_the_form_is_given(flow):
    """A text with a name the form does not give is shown as an error."""
    texts = _texts(flow)
    given = set(_setup_form()["description_placeholders"]) if flow == "config" else None
    if given is None:
        given = set(_run_to_signals(_flow(), PAYLOAD_CAN2_ON)["description_placeholders"])
    used = set(re.findall(r"\{(\w+)\}", json.dumps(texts)))
    assert used <= given
    assert {"can1_name", "can2_name"} <= used
    assert texts["sections"]["can1"]["name"] == "{can1_name}"
    assert texts["sections"]["can2_raw"]["name"].startswith("{can2_name}")


# ── Configure ───────────────────────────────────────────────────────────


def test_configure_ticks_what_is_selected_and_nothing_else():
    form = _run_to_signals(_flow(), PAYLOAD_CAN2_ON)

    assert set(ticked(form)) == set(SELECTED)
    # Recommended, has a value, on a port that was set up before: not ticked
    labels = offered(form)
    assert labels["can.can1.j1939.spn513"].startswith("Actual Engine Torque (")
    assert labels["can.can2.j1939.dm1.active_fault"]
    assert place_of(form, "can.can2.j1939.spn800005") == ("can2", "states")
    assert labels["can.can2.j1939.spn800005"] == "Gearbox Status (not reporting now)"
    placeholders = form["description_placeholders"]
    assert placeholders["can2_name"] == "CAN 2"
    # The count is of what the Senquip reports: not the two that are kept
    kept = [label for label in labels.values() if label.endswith("(not reporting now)")]
    assert len(kept) == 2
    assert placeholders["retained_note"].startswith("2 selected signals")
    assert placeholders["signal_count"] == str(len(labels) - 2)


def _flow_with_can2_off(selected: list[str]):
    """The entry was saved with CAN 2 switched off."""
    flow = _flow(selected=selected)
    configs = deserialize_port_configs(flow.config_entry.data["port_configs"])
    configs["can2"] = PortConfig(family="can", active=False, protocol="j1939", profiles=(MAN,))
    flow.config_entry.data["port_configs"] = serialize_port_configs(configs)
    # The flow starts with the entry as it is now
    flow._read_entry()
    return flow


def test_a_port_switched_on_in_configure_gets_its_recommended_signals_ticked():
    selected = ["internal.main.vin", "can.can1.j1939.spn190"]
    flow = _flow_with_can2_off(selected)

    form = _run_to_signals(flow, PAYLOAD_CAN2_ON)

    on = set(ticked(form))
    assert set(selected) <= on
    new = on - set(selected)
    assert new and all(key.startswith("can.can2.") for key in new)
    assert {"can.can2.j1939.spn190", "can.can2.j1939.spn513", "can.can2.j1939.dm1.active_fault"} <= new
    # Not recommended, on the new port too
    assert "can.can2.j1939.spn512" in offered(form) and "can.can2.j1939.spn512" not in on
    assert "can.can2.j1939.dm1.mil" not in on
    # The port that was set up before keeps its selection
    assert "can.can1.j1939.spn513" in offered(form) and "can.can1.j1939.spn513" not in on


def test_a_port_given_another_protocol_gets_its_recommended_signals_ticked():
    flow = _flow(selected=["internal.main.vin", "can.can1.j1939.spn190"])

    form = _run_to_signals(flow, PAYLOAD_CAN2_ON, protocol_can1="nmea2000")

    on = set(ticked(form))
    frames = set(offered(form, "can1", "frames"))
    assert frames == {"can.can1.nmea2000.raw.61444"}
    assert frames <= on
    # What it had under the other protocol is gone
    assert "can.can1.j1939.spn190" not in offered(form)


def test_a_port_saved_without_a_protocol_is_not_a_new_port():
    """Configure Ports takes such a port as J1939: that is no change of protocol."""
    selected = ["internal.main.vin", "can.can1.j1939.spn190"]
    flow = _flow(selected=selected)
    saved = flow.config_entry.data["port_configs"]
    saved["can1"]["protocol"] = None
    flow._read_entry()
    assert flow._port_configs["can1"].protocol is None

    form = _run_to_signals(flow, PAYLOAD_CAN2_ON)

    assert set(ticked(form)) == set(selected)
    assert "can.can1.j1939.spn513" in offered(form)


def test_a_port_that_was_on_with_nothing_selected_stays_unticked():
    flow = _flow(selected=["internal.main.vin"])

    form = _run_to_signals(flow, PAYLOAD_CAN2_ON)

    assert ticked(form) == ["internal.main.vin"]
    assert "can.can1.j1939.spn190" in offered(form)
    # A port's section is open, with or without a tick: only the section of
    # unrecognised frames is closed while none of them is ticked
    closed = {str(key): part.options["collapsed"] for key, part in form["data_schema"].items()}
    assert closed == {"senquip": False, "can1": False, "can2": False}


def test_an_entry_without_signals_opens_like_setup():
    form = _run_to_signals(_flow(selected=[]), PAYLOAD_CAN2_ON)

    on = set(ticked(form))
    assert {"internal.main.vin", "can.can1.j1939.spn190", "can.can2.j1939.spn190"} <= on
    assert "can.can1.j1939.spn512" in offered(form) and "can.can1.j1939.spn512" not in on


def test_an_entry_without_signals_does_not_tick_what_only_recorded_frames_give():
    """Both ports were set up before: saving as it opens must not add a silent engine."""
    flow = _flow(selected=[])
    _with_history(flow, _catalogue({"can2": [EEC1, ET1]}, THREE_DAYS_AGO))

    form = _run_to_signals(flow, PAYLOAD_CAN2_OFF)

    on = set(ticked(form))
    assert "last seen" in offered(form)["can.can2.j1939.spn190"]
    assert not [key for key in on if key.startswith("can.can2.")]
    assert {"internal.main.vin", "can.can1.j1939.spn190"} <= on


def test_a_silent_port_given_another_protocol_has_its_recorded_frames_ticked():
    flow = _flow(selected=["internal.main.vin", "can.can2.j1939.spn190"])
    _with_history(flow, _catalogue({"can2": [EEC1]}, THREE_DAYS_AGO))

    form = _run_to_signals(flow, PAYLOAD_CAN2_OFF, protocol_can2="nmea2000")

    frames = offered(form, "can2", "frames")
    assert list(frames) == ["can.can2.nmea2000.raw.61444"]
    assert "last seen" in frames["can.can2.nmea2000.raw.61444"]
    assert set(ticked(form)) == {"internal.main.vin", "can.can2.nmea2000.raw.61444"}
