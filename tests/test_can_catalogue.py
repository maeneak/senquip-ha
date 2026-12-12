"""Recorded CAN frames let the options flow offer CAN signals while engines are off.

The coordinator records the raw frames it sees; the options flow decodes them
with the live sample. These tests also pin the non-destructive guarantees:
saving the options flow without changes gives the same config as without
recorded frames, and recorded frames never switch a port on by themselves.
"""

from __future__ import annotations

import asyncio
import json
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from custom_components.senquip import async_remove_entry, async_unload_entry
from custom_components.senquip.can_catalogue import (
    CAN_CATALOGUE_FORMAT,
    LAST_SEEN_RESOLUTION,
    MAX_FRAME_AGE,
    MAX_FRAMES_PER_PORT,
    CANFrameCatalogue,
    can_catalogue_store_key,
)
from custom_components.senquip.config_flow import (
    FORGET_HISTORY_FIELD,
    SenquipConfigFlow,
    _format_last_seen,
)
from custom_components.senquip.const import (
    CONF_DEVICE_ID,
    CONF_PORT_CONFIGS,
    CONF_SELECTED_SIGNALS,
    PortConfig,
    build_default_port_configs,
    deserialize_port_configs,
    serialize_port_configs,
)
from custom_components.senquip.coordinator import SenquipDataCoordinator
from custom_components.senquip.diagnostics import _can_frame_history
from tests.ha_stubs import ConfigEntry, Store, _MQTTModels
from tests.signal_form import offered, signal_input
from tests.test_options_flow_absent_ports import (
    CAN1_AND_INTERNAL,
    EEC1,
    MAN,
    MAN_ONLY_SPN,
    PAYLOAD_CAN2_OFF,
    PAYLOAD_CAN2_ON,
    SELECTED,
    _discover,
    _flow,
    _schema_defaults_and_options,
)

T0 = datetime(2026, 11, 20, 8, 0, tzinfo=timezone.utc)
ET1 = {"id": 0x18FEEE00, "data": "7BFFFFFFFFFFFFFF"}  # coolant 83 C, rest N/A
GEARBOX_NEUTRAL = {"id": 0x18FF1C00, "data": "C1FFFFFFFFFFFFFF"}  # MAN PGN 65308
ALL_FF = "FFFFFFFFFFFFFFFF"


@pytest.fixture(autouse=True)
def _clean_store():
    Store.saved.clear()
    yield
    Store.saved.clear()


# ---------------------------------------------------------------------------
# Catalogue rules
# ---------------------------------------------------------------------------


class TestRecord:
    def test_new_id_needs_save_repeat_does_not(self):
        catalogue = CANFrameCatalogue()
        assert catalogue.record("can2", [EEC1], T0) is True
        assert catalogue.record("can2", [EEC1], T0 + timedelta(minutes=5)) is False
        assert catalogue.frames_for("can2") == [EEC1]

    def test_last_seen_refreshed_hourly(self):
        catalogue = CANFrameCatalogue()
        catalogue.record("can2", [EEC1], T0)
        later = T0 + LAST_SEEN_RESOLUTION - timedelta(seconds=1)
        assert catalogue.record("can2", [EEC1], later) is False
        assert catalogue.last_seen("can2")[EEC1["id"]] == T0
        later = T0 + LAST_SEEN_RESOLUTION
        assert catalogue.record("can2", [EEC1], later) is True
        assert catalogue.last_seen("can2")[EEC1["id"]] == later

    def test_value_change_kept_in_memory_without_save(self):
        catalogue = CANFrameCatalogue()
        catalogue.record("can2", [EEC1], T0)
        newer = {"id": EEC1["id"], "data": "F07D7D002FFFFFFF"}
        assert catalogue.record("can2", [newer], T0 + timedelta(minutes=1)) is False
        assert catalogue.frames_for("can2") == [newer]

    def test_not_available_never_replaces_data(self):
        catalogue = CANFrameCatalogue()
        catalogue.record("can2", [EEC1], T0)
        assert catalogue.record("can2", [{"id": EEC1["id"], "data": ALL_FF}], T0) is False
        assert catalogue.frames_for("can2") == [EEC1]

    def test_data_replaces_not_available_and_needs_save(self):
        catalogue = CANFrameCatalogue()
        catalogue.record("can2", [{"id": EEC1["id"], "data": ALL_FF}], T0)
        assert catalogue.record("can2", [EEC1], T0) is True
        assert catalogue.frames_for("can2") == [EEC1]

    @pytest.mark.parametrize(
        "frame",
        [
            {"id": 1, "data": "ZZ"},
            {"id": "1", "data": "AA"},
            {"id": True, "data": "AA"},
            {"id": -1, "data": "AA"},
            {"id": 1, "data": ""},
            {"id": 1, "data": "AA" * 65},
            {"id": 1},
            "AA",
        ],
    )
    def test_malformed_frames_skipped(self, frame):
        catalogue = CANFrameCatalogue()
        assert catalogue.record("can1", [frame], T0) is False
        assert catalogue.ports() == []

    def test_full_port_evicts_least_recently_seen(self):
        catalogue = CANFrameCatalogue()
        for can_id in range(MAX_FRAMES_PER_PORT):
            catalogue.record("can1", [{"id": can_id, "data": "01"}], T0 + timedelta(hours=can_id))
        late = T0 + timedelta(hours=MAX_FRAMES_PER_PORT)
        assert catalogue.record("can1", [{"id": 9999, "data": "01"}], late) is True
        seen = catalogue.last_seen("can1")
        assert len(seen) == MAX_FRAMES_PER_PORT
        assert 0 not in seen and 1 in seen and 9999 in seen

    def test_frames_most_recent_first(self):
        catalogue = CANFrameCatalogue()
        catalogue.record("can2", [ET1], T0)
        catalogue.record("can2", [EEC1], T0 + timedelta(hours=2))
        assert [frame["id"] for frame in catalogue.frames_for("can2")] == [EEC1["id"], ET1["id"]]


class TestPruneAndStorage:
    def test_prune_drops_old_frames_and_empty_ports(self):
        catalogue = CANFrameCatalogue()
        catalogue.record("can1", [ET1], T0)
        catalogue.record("can2", [EEC1], T0 + timedelta(days=30))
        now = T0 + MAX_FRAME_AGE + timedelta(days=1)
        assert catalogue.prune(now) is True
        assert catalogue.ports() == ["can2"]
        assert catalogue.prune(now) is False

    def test_round_trip(self):
        catalogue = CANFrameCatalogue()
        catalogue.record("can2", [EEC1, ET1], T0)
        catalogue.record("can2", [EEC1], T0 + timedelta(hours=3))
        loaded = CANFrameCatalogue.from_dict(json.loads(json.dumps(catalogue.as_dict())))
        assert loaded.frames_for("can2") == catalogue.frames_for("can2")
        assert loaded.last_seen("can2") == catalogue.last_seen("can2")

    @pytest.mark.parametrize(
        "stored",
        [None, [], "x", {"format": 99, "ports": {}}, {"format": CAN_CATALOGUE_FORMAT, "ports": []}],
    )
    def test_unreadable_store_gives_empty_catalogue(self, stored):
        assert CANFrameCatalogue.from_dict(stored).ports() == []

    def test_bad_entries_skipped_good_ones_kept(self):
        good = {"data": "AA", "first_seen": T0.isoformat(), "last_seen": T0.isoformat()}
        stored = {
            "format": CAN_CATALOGUE_FORMAT,
            "ports": {
                "can1": {
                    "1": good,
                    "x": good,
                    "2": {**good, "data": "ZZ"},
                    "3": {**good, "last_seen": "yesterday"},
                    "4": {**good, "last_seen": "2026-11-20T08:00:00"},  # no timezone
                    "5": {"data": "AA"},
                },
                "can2": "garbage",
            },
        }
        loaded = CANFrameCatalogue.from_dict(stored)
        assert loaded.ports() == ["can1"]
        assert loaded.frames_for("can1") == [{"id": 1, "data": "AA"}]

    def test_summary_and_diagnostics(self):
        catalogue = CANFrameCatalogue()
        catalogue.record("can2", [EEC1, ET1], T0)
        expected = {"can2": {"frames": 2, "last_seen": T0.isoformat()}}
        assert catalogue.summary() == expected
        assert _can_frame_history(SimpleNamespace(can_catalogue=catalogue)) == expected
        assert _can_frame_history(MagicMock()) == {}


# ---------------------------------------------------------------------------
# Coordinator
# ---------------------------------------------------------------------------


def _coordinator(port_configs: dict[str, PortConfig] | None = None) -> SenquipDataCoordinator:
    configs = port_configs or build_default_port_configs({"internal": True, "can1": True})
    entry = ConfigEntry(
        data={
            CONF_DEVICE_ID: "DEMOSTBD1",
            CONF_SELECTED_SIGNALS: ["internal.main.vin"],
            CONF_PORT_CONFIGS: serialize_port_configs(configs),
        }
    )
    return SenquipDataCoordinator(MagicMock(), entry, {})


def _message(payload: dict) -> _MQTTModels.ReceiveMessage:
    return _MQTTModels.ReceiveMessage(topic="senquip/x", payload=json.dumps(payload))


class TestCoordinator:
    def test_records_every_can_port_and_saves_later(self):
        coordinator = _coordinator()  # CAN2 not set up
        coordinator._handle_message(_message(PAYLOAD_CAN2_ON))
        assert coordinator.can_catalogue.ports() == ["can1", "can2"]
        key = can_catalogue_store_key("DEMOSTBD1")
        assert key not in Store.saved  # delayed
        coordinator._catalogue_store.flush()
        assert set(Store.saved[key]["ports"]) == {"can1", "can2"}

    def test_repeat_payload_does_not_schedule_save(self):
        coordinator = _coordinator()
        coordinator._handle_message(_message(PAYLOAD_CAN2_ON))
        calls = coordinator._catalogue_store.save_calls
        coordinator._handle_message(_message(PAYLOAD_CAN2_ON))
        assert coordinator._catalogue_store.save_calls == calls

    def test_recording_failure_does_not_stop_updates(self):
        coordinator = _coordinator()
        coordinator.can_catalogue.record = MagicMock(side_effect=RuntimeError("boom"))
        coordinator._handle_message(_message(PAYLOAD_CAN2_ON))
        assert coordinator.data["internal.main.vin"] == 28.2

    def test_load_prunes_and_survives_bad_store(self):
        old = CANFrameCatalogue()
        old.record("can1", [ET1], datetime.now(timezone.utc) - MAX_FRAME_AGE - timedelta(days=1))
        old.record("can2", [EEC1], datetime.now(timezone.utc))
        Store.saved[can_catalogue_store_key("DEMOSTBD1")] = old.as_dict()
        coordinator = _coordinator()
        asyncio.run(coordinator.async_load_can_catalogue())
        assert coordinator.can_catalogue.ports() == ["can2"]

        Store.saved[can_catalogue_store_key("DEMOSTBD1")] = {"format": "nonsense"}
        coordinator = _coordinator()
        asyncio.run(coordinator.async_load_can_catalogue())
        assert coordinator.can_catalogue.ports() == []

        coordinator = _coordinator()
        coordinator._catalogue_store.async_load = AsyncMock(side_effect=OSError("disk"))
        asyncio.run(coordinator.async_load_can_catalogue())
        assert coordinator.can_catalogue.ports() == []

    def test_unload_writes_at_once(self):
        coordinator = _coordinator()
        coordinator._handle_message(_message(PAYLOAD_CAN2_ON))
        entry = ConfigEntry(data={CONF_DEVICE_ID: "DEMOSTBD1"})
        entry.runtime_data = coordinator
        hass = SimpleNamespace(
            config_entries=SimpleNamespace(async_unload_platforms=AsyncMock(return_value=True)),
        )
        assert asyncio.run(async_unload_entry(hass, entry)) is True
        key = can_catalogue_store_key("DEMOSTBD1")
        assert set(Store.saved[key]["ports"]) == {"can1", "can2"}
        # Nothing left pending to land after a reload or removal
        coordinator._catalogue_store.flush()
        Store.saved.pop(key)
        coordinator._catalogue_store.flush()
        assert key not in Store.saved

    def test_remove_entry_deletes_history(self):
        Store.saved[can_catalogue_store_key("DEMOSTBD1")] = {"format": 1, "ports": {}}
        Store.saved[can_catalogue_store_key("other")] = {"format": 1, "ports": {}}
        asyncio.run(async_remove_entry(MagicMock(), ConfigEntry(data={CONF_DEVICE_ID: "DEMOSTBD1"})))
        assert list(Store.saved) == [can_catalogue_store_key("other")]


# ---------------------------------------------------------------------------
# Options flow
# ---------------------------------------------------------------------------


def _catalogue(port_frames: dict[str, list[dict]], seen: datetime) -> CANFrameCatalogue:
    catalogue = CANFrameCatalogue()
    for port_id, frames in port_frames.items():
        catalogue.record(port_id, frames, seen)
    return catalogue


def _with_history(flow, catalogue: CANFrameCatalogue):
    coordinator = SimpleNamespace(
        can_catalogue=catalogue, async_clear_can_catalogue=AsyncMock()
    )
    flow.config_entry.runtime_data = coordinator
    return coordinator


def _ports_form(flow, payload: dict) -> dict:
    _discover(flow, payload)
    return asyncio.run(flow.async_step_configure_ports())


def _submit_ports(flow, form: dict, **overrides) -> dict:
    user_input = {str(marker): marker.default for marker in form["data_schema"]}
    user_input.update(overrides)
    return asyncio.run(flow.async_step_configure_ports(user_input))


def _save_defaults(flow, form: dict) -> dict:
    defaults, _ = _schema_defaults_and_options(form)
    asyncio.run(flow.async_step_select_signals(signal_input(form, defaults)))
    return flow.hass.saved


THREE_DAYS_AGO = datetime.now(timezone.utc) - timedelta(days=3, hours=1)


class TestOptionsFlowWithHistory:
    def test_engine_off_lists_can2_signals_from_recorded_frames(self):
        flow = _flow()
        _with_history(flow, _catalogue({"can2": [EEC1, ET1]}, THREE_DAYS_AGO))
        form = _submit_ports(flow, _ports_form(flow, PAYLOAD_CAN2_OFF))
        defaults, labels = _schema_defaults_and_options(form)

        assert "can.can2.j1939.spn190" in defaults
        assert labels["can.can2.j1939.spn190"].endswith("rpm, last seen 3 days ago)")
        assert "last seen 3 days ago" in labels["can.can2.j1939.spn110"]
        # Not in the recorded frames either: still kept as before
        assert labels[MAN_ONLY_SPN].endswith("(not reporting now)")
        placeholders = form["description_placeholders"]
        assert placeholders["retained_note"].startswith("1 selected signal")
        assert "listed from CAN frames recorded earlier" in placeholders["recorded_note"]
        # Live CAN1 signals carry no history marker
        assert "last seen" not in labels["can.can1.j1939.spn190"]

    def test_saving_unchanged_gives_same_config_as_without_history(self):
        plain = _flow()
        plain_saved = _save_defaults(plain, _submit_ports(plain, _ports_form(plain, PAYLOAD_CAN2_OFF)))

        flow = _flow()
        _with_history(flow, _catalogue({"can2": [EEC1, ET1, GEARBOX_NEUTRAL]}, THREE_DAYS_AGO))
        saved = _save_defaults(flow, _submit_ports(flow, _ports_form(flow, PAYLOAD_CAN2_OFF)))

        assert sorted(saved["selected_signals"]) == sorted(plain_saved["selected_signals"])
        assert sorted(saved["selected_signals"]) == sorted(SELECTED)
        assert saved["port_configs"] == plain_saved["port_configs"]

    def test_live_value_wins_over_recorded_one(self):
        flow = _flow()
        idle = {"id": EEC1["id"], "data": "F07D7D002FFFFFFF"}  # different rpm
        _with_history(flow, _catalogue({"can2": [idle, ET1]}, THREE_DAYS_AGO))
        form = _submit_ports(flow, _ports_form(flow, PAYLOAD_CAN2_ON))
        _, labels = _schema_defaults_and_options(form)
        assert labels["can.can2.j1939.spn190"].endswith("(1486.0 rpm)")
        assert "last seen" in labels["can.can2.j1939.spn110"]

    def test_profile_change_decodes_recorded_frames_again(self):
        flow = _flow()
        _with_history(flow, _catalogue({"can2": [EEC1, GEARBOX_NEUTRAL]}, THREE_DAYS_AGO))
        form = _submit_ports(flow, _ports_form(flow, PAYLOAD_CAN2_OFF))
        _, labels = _schema_defaults_and_options(form)
        assert "Neutral, last seen" in labels[MAN_ONLY_SPN]

        flow = _flow()
        _with_history(flow, _catalogue({"can2": [EEC1, GEARBOX_NEUTRAL]}, THREE_DAYS_AGO))
        form = _submit_ports(flow, _ports_form(flow, PAYLOAD_CAN2_OFF), profiles_can2=[])
        raw_labels = offered(form, "can2_raw", "raw_signals")
        assert "last seen" in raw_labels["can.can2.j1939.raw.65308"]
        assert MAN_ONLY_SPN not in offered(form)


class TestPortKnownOnlyFromHistory:
    def _inactive_can2_flow(self):
        flow = _flow(selected=CAN1_AND_INTERNAL)
        configs = deserialize_port_configs(flow.config_entry.data["port_configs"])
        configs["can2"] = PortConfig(family="can", active=False, protocol="j1939", profiles=(MAN,))
        flow.config_entry.data["port_configs"] = serialize_port_configs(configs)
        # The flow starts with the entry as it is now
        flow._read_entry()
        _with_history(flow, _catalogue({"can2": [EEC1, ET1]}, THREE_DAYS_AGO))
        return flow

    def test_offered_off_by_default_and_saving_changes_nothing(self):
        flow = self._inactive_can2_flow()
        form = _ports_form(flow, PAYLOAD_CAN2_OFF)
        markers = {str(marker): marker for marker in form["data_schema"]}
        assert markers["enable_can2"].default is False
        assert "keep_can2" not in markers
        assert "Enable CAN 2" in form["description_placeholders"]["history_note"]

        signals = _submit_ports(flow, form)
        _, labels = _schema_defaults_and_options(signals)
        assert not any(key.startswith("can.can2.") for key in labels)
        saved = _save_defaults(flow, signals)
        assert saved["port_configs"] == flow.config_entry.data["port_configs"]
        assert sorted(saved["selected_signals"]) == sorted(CAN1_AND_INTERNAL)

    def test_enabling_lists_its_recorded_signals(self):
        flow = self._inactive_can2_flow()
        signals = _submit_ports(flow, _ports_form(flow, PAYLOAD_CAN2_OFF), enable_can2=True)
        defaults, labels = _schema_defaults_and_options(signals)
        assert "last seen" in labels["can.can2.j1939.spn190"]
        # Switched on by the user in this run: set up like a new port, with
        # the recommended signals of its recorded frames ticked
        new = set(defaults) - set(CAN1_AND_INTERNAL)
        assert {"can.can2.j1939.spn190", "can.can2.j1939.spn110"} <= new
        assert new and all(key.startswith("can.can2.") for key in new)
        # ET1 gives the oil temperature as not available
        assert "can.can2.j1939.spn175" in labels and "can.can2.j1939.spn175" not in new
        saved = _save_defaults(flow, signals)
        can2 = deserialize_port_configs(saved["port_configs"])["can2"]
        assert can2.active is True and can2.profiles == (MAN,)
        assert set(saved["selected_signals"]) == set(defaults)

    def test_live_port_needs_no_enable_toggle(self):
        flow = self._inactive_can2_flow()
        form = _ports_form(flow, PAYLOAD_CAN2_ON)
        assert "enable_can2" not in {str(marker) for marker in form["data_schema"]}


class TestForgetHistory:
    def test_toggle_only_shown_with_history(self):
        flow = _flow()
        form = _ports_form(flow, PAYLOAD_CAN2_OFF)
        assert FORGET_HISTORY_FIELD not in {str(marker) for marker in form["data_schema"]}

        flow = _flow()
        _with_history(flow, _catalogue({"can2": [EEC1]}, THREE_DAYS_AGO))
        form = _ports_form(flow, PAYLOAD_CAN2_OFF)
        markers = {str(marker): marker for marker in form["data_schema"]}
        assert markers[FORGET_HISTORY_FIELD].default is False

    def test_forget_lists_live_data_only_and_clears_on_save(self):
        flow = _flow()
        coordinator = _with_history(flow, _catalogue({"can2": [EEC1, ET1]}, THREE_DAYS_AGO))
        form = _submit_ports(flow, _ports_form(flow, PAYLOAD_CAN2_OFF), **{FORGET_HISTORY_FIELD: True})
        _, labels = _schema_defaults_and_options(form)
        assert not any("last seen" in label for label in labels.values())
        assert labels["can.can2.j1939.spn190"].endswith("(not reporting now)")
        coordinator.async_clear_can_catalogue.assert_not_awaited()  # nothing until saved

        _save_defaults(flow, form)
        coordinator.async_clear_can_catalogue.assert_awaited_once()

    def test_not_cleared_when_left_off(self):
        flow = _flow()
        coordinator = _with_history(flow, _catalogue({"can2": [EEC1]}, THREE_DAYS_AGO))
        _save_defaults(flow, _submit_ports(flow, _ports_form(flow, PAYLOAD_CAN2_OFF)))
        coordinator.async_clear_can_catalogue.assert_not_awaited()


# ---------------------------------------------------------------------------
# Labels and initial flow note
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "age, text",
    [
        (timedelta(minutes=59), "seen in the last hour"),
        (timedelta(hours=5, minutes=30), "last seen 5 h ago"),
        (timedelta(hours=47), "last seen 47 h ago"),
        (timedelta(days=3, hours=2), "last seen 3 days ago"),
    ],
)
def test_format_last_seen(age, text):
    assert _format_last_seen(T0 - age, T0) == text


def test_initial_flow_notes_silent_can_ports():
    flow = SenquipConfigFlow()
    flow._device_id = "DEV001"
    flow._port_configs = build_default_port_configs({"internal": True, "can1": True})
    form = asyncio.run(flow.async_step_select_signals())
    note = form["description_placeholders"]["can_note"]
    assert "**CAN 2**" in note and "CAN 1" not in note and "Configure" in note

    flow._port_configs = build_default_port_configs({"can1": True, "can2": True})
    form = asyncio.run(flow.async_step_select_signals())
    assert form["description_placeholders"]["can_note"] == ""


# ---------------------------------------------------------------------------
# Review follow-ups
# ---------------------------------------------------------------------------


def test_steady_changes_do_not_postpone_the_save():
    """HA restarts a delayed save's timer per call: schedule only once."""
    coordinator = _coordinator()
    for can_id in range(5):
        coordinator._handle_message(_message({"deviceid": "DEMOSTBD1", "can1": [{"id": can_id, "data": "01"}]}))
    assert coordinator._catalogue_store.save_calls == 1
    coordinator._catalogue_store.flush()  # the write lets the next change schedule again
    coordinator._handle_message(_message({"deviceid": "DEMOSTBD1", "can1": [{"id": 99, "data": "01"}]}))
    assert coordinator._catalogue_store.save_calls == 2
    asyncio.run(coordinator.async_save_can_catalogue())
    coordinator._handle_message(_message({"deviceid": "DEMOSTBD1", "can1": [{"id": 100, "data": "01"}]}))
    assert coordinator._catalogue_store.save_calls == 3


def test_pruned_while_running():
    coordinator = _coordinator()
    now = datetime.now(timezone.utc)
    coordinator.can_catalogue.record("can2", [EEC1], now - MAX_FRAME_AGE - timedelta(days=1))
    coordinator._catalogue_pruned_at = now - timedelta(hours=2)
    coordinator._handle_message(_message({"deviceid": "DEMOSTBD1", "vin": 28.2}))
    assert coordinator.can_catalogue.ports() == []


class TestPayloadTime:
    def test_replayed_payload_keeps_its_own_time(self):
        coordinator = _coordinator()
        sent = datetime.now(timezone.utc) - timedelta(days=5)
        coordinator._handle_message(_message({**PAYLOAD_CAN2_ON, "ts": sent.timestamp()}))
        seen = coordinator.can_catalogue.last_seen("can2")[EEC1["id"]]
        assert abs(seen - sent) < timedelta(seconds=1)

    def test_replay_never_moves_last_seen_back_or_overwrites(self):
        catalogue = CANFrameCatalogue()
        catalogue.record("can2", [EEC1], T0)
        old = {"id": EEC1["id"], "data": "F07D7D002FFFFFFF"}
        assert catalogue.record("can2", [old], T0 - timedelta(days=2)) is False
        assert catalogue.frames_for("can2") == [EEC1]
        assert catalogue.last_seen("can2")[EEC1["id"]] == T0

    @pytest.mark.parametrize("ts", [0, 1e12, "1770605573.1", True, float("nan"), None])
    def test_implausible_ts_uses_now(self, ts):
        from custom_components.senquip.can_catalogue import payload_time

        assert payload_time({"ts": ts}, T0) == T0

    def test_slightly_ahead_clock_is_now(self):
        from custom_components.senquip.can_catalogue import payload_time

        ahead = T0 + timedelta(minutes=2)
        assert payload_time({"ts": ahead.timestamp()}, T0) == T0


def test_live_not_available_shows_recorded_value_as_last_seen():
    """Two sources: live SA 0x00 reports N/A, a recorded SA 0x01 had rpm."""
    flow = _flow()
    recorded = {"id": 0x0CF00401, "data": EEC1["data"]}
    _with_history(flow, _catalogue({"can2": [recorded]}, THREE_DAYS_AGO))
    live = {**PAYLOAD_CAN2_OFF, "can2": [{"id": 0x0CF00400, "data": ALL_FF}]}
    form = _submit_ports(flow, _ports_form(flow, live))
    _, labels = _schema_defaults_and_options(form)
    assert labels["can.can2.j1939.spn190"].endswith("rpm, last seen 3 days ago)")


def test_dm1_placeholders_not_marked_or_counted():
    flow = _flow()
    _with_history(flow, _catalogue({"can2": [EEC1]}, THREE_DAYS_AGO))
    form = _submit_ports(flow, _ports_form(flow, PAYLOAD_CAN2_OFF))
    _, labels = _schema_defaults_and_options(form)
    assert "last seen" not in labels["can.can2.j1939.dm1.red_stop"]
    marked = sum("last seen" in label for label in labels.values())
    assert form["description_placeholders"]["recorded_note"].startswith(f"{marked} signals are")
    assert all(key.startswith("can.can2.j1939.spn") for key, label in labels.items() if "last seen" in label)


def test_empty_selection_does_not_tick_recorded_signals():
    flow = _flow(selected=[])
    _with_history(flow, _catalogue({"can2": [EEC1, ET1]}, THREE_DAYS_AGO))
    form = _submit_ports(flow, _ports_form(flow, PAYLOAD_CAN2_OFF))
    defaults, _ = _schema_defaults_and_options(form)
    assert "can.can1.j1939.spn190" in defaults  # live signals still default on
    assert not any(key.startswith("can.can2.") for key in defaults)


def test_forget_keeps_history_port_off_even_if_enabled():
    flow = TestPortKnownOnlyFromHistory()._inactive_can2_flow()
    signals = _submit_ports(
        flow, _ports_form(flow, PAYLOAD_CAN2_OFF), enable_can2=True, **{FORGET_HISTORY_FIELD: True}
    )
    saved = _save_defaults(flow, signals)
    assert deserialize_port_configs(saved["port_configs"])["can2"].active is False
