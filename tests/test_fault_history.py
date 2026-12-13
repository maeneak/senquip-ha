"""Tests for the DM1 fault log, the coordinator that keeps it and its sensor entity."""

import asyncio
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from custom_components.senquip import _async_stop_coordinator, async_remove_entry
from custom_components.senquip.coordinator import SenquipDataCoordinator
from custom_components.senquip.can_profiles.loader import discover_profiles
from custom_components.senquip.fault_history import (
    FAULT_TRANSITIONS_KEPT,
    DM1FaultLog,
    PortFaults,
    fault_history_store_key,
    legacy_fault_history_store_key,
)
from custom_components.senquip.sensor import (
    SenquipDM1FaultHistorySensor,
    async_setup_entry,
)
from tests.ha_stubs import ConfigEntry, Store


@pytest.fixture(autouse=True)
def _clear_store():
    Store.saved.clear()
    yield
    Store.saved.clear()

T0 = datetime(2026, 11, 27, 8, 0, 0, tzinfo=timezone.utc)
MAN_SA = 0x27
OTHER_SA = 0x3D

_NO_LAMPS = {"protect": "Off", "amber_warning": "Off", "red_stop": "Off", "mil": "Not Available"}


def _report(source=MAN_SA, spn=0, fmi=0, oc=0, desc="No Active Fault", lamps=None):
    return {
        "source_address": source,
        "active_spn": spn,
        "active_fmi": fmi,
        "active_fault": desc,
        "occurrence_count": oc,
        "lamps": lamps if lamps is not None else _NO_LAMPS,
    }


EMERGENCY_STOP = _report(
    spn=520198,
    fmi=2,
    oc=1,
    desc="SPN 520198: Emergency Stop (FMI 2: Data Erratic/Incorrect)",
    lamps={"protect": "Active", "amber_warning": "Off", "red_stop": "Off", "mil": "Not Available"},
)


# ---------------------------------------------------------------------------
# DM1FaultLog
# ---------------------------------------------------------------------------

class TestDM1FaultLog:
    def test_new_fault_logged(self):
        log = DM1FaultLog()
        assert log.observe([EMERGENCY_STOP], T0) is True
        [entry] = log.entries
        assert entry["spn"] == 520198
        assert entry["fmi"] == 2
        assert entry["source_address"] == MAN_SA
        assert entry["lamps"] == ["Protect"]
        assert entry["active"] is True
        assert entry["count"] == 1
        assert entry["first_seen"] == entry["last_activated"] == "2026-11-27T08:00:00+00:00"
        assert entry["cleared"] is None
        assert log.active_count == 1

    def test_no_fault_frames_log_nothing(self):
        log = DM1FaultLog()
        assert log.observe([_report()], T0) is False
        assert log.entries == []

    def test_still_active_fault_is_not_a_change(self):
        log = DM1FaultLog()
        log.observe([EMERGENCY_STOP], T0)
        assert log.observe([EMERGENCY_STOP], T0 + timedelta(seconds=5)) is False
        assert log.entries[0]["last_activated"] == "2026-11-27T08:00:00+00:00"

    def test_cleared_when_same_source_reports_no_fault(self):
        log = DM1FaultLog()
        log.observe([EMERGENCY_STOP], T0)
        assert log.observe([_report()], T0 + timedelta(minutes=1)) is True
        entry = log.entries[0]
        assert entry["active"] is False
        assert entry["cleared"] == "2026-11-27T08:01:00+00:00"
        assert log.active_count == 0

    def test_not_cleared_by_other_source_or_missing_dm1(self):
        log = DM1FaultLog()
        log.observe([EMERGENCY_STOP], T0)
        assert log.observe([], T0 + timedelta(minutes=1)) is False
        assert log.observe([_report(source=OTHER_SA)], T0 + timedelta(minutes=2)) is False
        assert log.entries[0]["active"] is True

    def test_reactivation_increments_count(self):
        log = DM1FaultLog()
        log.observe([EMERGENCY_STOP], T0)
        log.observe([_report()], T0 + timedelta(minutes=1))
        assert log.observe([dict(EMERGENCY_STOP, occurrence_count=2)], T0 + timedelta(minutes=2)) is True
        [entry] = log.entries
        assert entry["active"] is True
        assert entry["count"] == 2
        assert entry["occurrence_count"] == 2
        assert entry["first_seen"] == "2026-11-27T08:00:00+00:00"
        assert entry["last_activated"] == "2026-11-27T08:02:00+00:00"
        assert entry["cleared"] is None

    def test_occurrence_count_change_while_active_is_recorded(self):
        log = DM1FaultLog()
        log.observe([EMERGENCY_STOP], T0)
        assert log.observe([dict(EMERGENCY_STOP, occurrence_count=3)], T0 + timedelta(seconds=5)) is True
        assert log.entries[0]["occurrence_count"] == 3
        assert log.entries[0]["count"] == 1

    def test_faults_from_two_sources_tracked_separately(self):
        log = DM1FaultLog()
        other = _report(source=OTHER_SA, spn=110, fmi=0, oc=1, desc="Coolant")
        log.observe([EMERGENCY_STOP, other], T0)
        assert log.active_count == 2
        # MAN clears; other source still reports its fault
        log.observe([_report(), other], T0 + timedelta(minutes=1))
        active = {(e["source_address"], e["spn"]) for e in log.entries if e["active"]}
        assert active == {(OTHER_SA, 110)}

    def test_entries_ordered_most_recent_first(self):
        log = DM1FaultLog()
        log.observe([_report(spn=100, fmi=1, desc="Oil")], T0)
        log.observe([_report(spn=110, fmi=0, desc="Coolant")], T0 + timedelta(minutes=1))
        assert [e["spn"] for e in log.entries] == [110, 100]

    def test_trim_drops_oldest_inactive_and_keeps_active(self):
        log = DM1FaultLog(max_entries=3)
        # Long-running active fault from another source, logged first (oldest)
        log.observe([_report(source=OTHER_SA, spn=1, fmi=1, desc="Long")], T0)
        for i in range(2, 6):
            log.observe([_report(spn=i, fmi=1, desc=f"F{i}")], T0 + timedelta(minutes=i))
        spns = {e["spn"] for e in log.entries}
        assert len(log.entries) == 3
        assert 1 in spns  # active entry kept despite being oldest
        assert spns == {1, 4, 5}

    def test_trim_keeps_recently_cleared_long_running_fault(self):
        """Eviction uses most recent activity, not activation time."""
        log = DM1FaultLog(max_entries=3)
        log.observe([_report(source=OTHER_SA, spn=999, fmi=1, desc="Long")], T0)
        for i in range(1, 4):
            log.observe([_report(spn=i, fmi=1, desc=f"F{i}")], T0 + timedelta(hours=i))
        log.observe([_report()], T0 + timedelta(hours=4))  # MAN fault 3 clears
        log.observe([_report(source=OTHER_SA)], T0 + timedelta(days=5))  # 999 clears
        log.observe([_report(spn=50, fmi=1, desc="New")], T0 + timedelta(days=5, minutes=1))
        spns = {e["spn"] for e in log.entries}
        assert 999 in spns
        assert spns == {999, 3, 50}

    def test_last_frame_per_source_wins_within_payload(self):
        log = DM1FaultLog()
        log.observe([EMERGENCY_STOP], T0)
        assert log.observe([EMERGENCY_STOP, _report()], T0 + timedelta(seconds=5)) is True
        assert log.entries[0]["active"] is False
        # And a fault in the last frame is logged even if an earlier frame had none
        log2 = DM1FaultLog()
        log2.observe([_report(), EMERGENCY_STOP], T0)
        assert log2.active_count == 1

    def test_subsecond_activations_order_most_recent_first(self):
        log = DM1FaultLog()
        log.observe([_report(spn=10, fmi=1, desc="A")], T0)
        log.observe([_report(source=OTHER_SA, spn=20, fmi=1, desc="B")], T0 + timedelta(milliseconds=500))
        assert [e["spn"] for e in log.entries] == [20, 10]
        restored = DM1FaultLog.from_dict(log.as_dict())
        assert [e["spn"] for e in restored.entries] == [20, 10]

    def test_round_trip_serialization(self):
        log = DM1FaultLog()
        log.observe([EMERGENCY_STOP], T0)
        log.observe([_report()], T0 + timedelta(minutes=1))
        restored = DM1FaultLog.from_dict(log.as_dict())
        assert restored.entries == log.entries
        # Restored log keeps tracking the same key
        assert restored.observe([EMERGENCY_STOP], T0 + timedelta(minutes=2)) is True
        assert restored.entries[0]["count"] == 2

    def test_from_dict_skips_malformed(self):
        good = DM1FaultLog()
        good.observe([EMERGENCY_STOP], T0)
        data = {"entries": [{"spn": "bad"}, "junk", *good.as_dict()["entries"]]}
        assert len(DM1FaultLog.from_dict(data).entries) == 1
        assert DM1FaultLog.from_dict(None).entries == []
        assert DM1FaultLog.from_dict({"entries": "nope"}).entries == []


# ---------------------------------------------------------------------------
# PortFaults
# ---------------------------------------------------------------------------

class TestPortFaults:
    def test_the_revision_counts_the_changes_to_the_log(self):
        faults = PortFaults()
        assert faults.revision == 0
        assert faults.observe([_report()], T0) is False
        assert faults.revision == 0
        assert faults.observe([EMERGENCY_STOP], T0) is True
        assert faults.revision == 1
        assert faults.observe([EMERGENCY_STOP], T0 + timedelta(seconds=5)) is False
        assert faults.revision == 1
        # A change that is no transition counts as well
        assert faults.observe([dict(EMERGENCY_STOP, occurrence_count=3)], T0) is True
        assert faults.revision == 2
        assert faults.transitions_after(1) == (1, [])

    def test_every_reader_takes_each_transition_once(self):
        faults = PortFaults()
        faults.observe([EMERGENCY_STOP], T0)
        last, [raised] = faults.transitions_after(0)
        assert (last, raised["status"], raised["spn"]) == (1, "active", 520198)
        assert faults.transitions_after(last) == (1, [])
        # Another reader, which has taken none yet, still gets it
        assert [t["status"] for t in faults.transitions_after(0)[1]] == ["active"]

        faults.observe([_report()], T0 + timedelta(minutes=1))
        last, [cleared] = faults.transitions_after(last)
        assert (last, cleared["status"]) == (2, "cleared")
        assert [t["status"] for t in faults.transitions_after(0)[1]] == ["active", "cleared"]

    def test_a_reader_gets_copies(self):
        faults = PortFaults()
        faults.observe([EMERGENCY_STOP], T0)
        [first] = faults.transitions_after(0)[1]
        first["lamps"].append("changed")
        first["status"] = "changed"
        [second] = faults.transitions_after(0)[1]
        assert (second["status"], second["lamps"]) == ("active", ["Protect"])

    def test_only_the_latest_transitions_are_kept(self):
        faults = PortFaults()
        for step in range(FAULT_TRANSITIONS_KEPT):
            report = EMERGENCY_STOP if step % 2 == 0 else _report()
            faults.observe([report], T0 + timedelta(minutes=step))
        assert len(faults.transitions_after(0)[1]) == FAULT_TRANSITIONS_KEPT
        faults.observe([EMERGENCY_STOP], T0 + timedelta(days=1))
        last, kept = faults.transitions_after(0)
        assert (last, len(kept)) == (FAULT_TRANSITIONS_KEPT + 1, FAULT_TRANSITIONS_KEPT)
        # The numbers go on, so a reader that was up to date gets only the new one
        assert len(faults.transitions_after(FAULT_TRANSITIONS_KEPT)[1]) == 1

    def test_a_log_that_is_read_in_brings_no_transition(self):
        stored = DM1FaultLog()
        stored.observe([EMERGENCY_STOP], T0)
        faults = PortFaults()
        faults.log = DM1FaultLog.from_dict(stored.as_dict())
        assert faults.observe([EMERGENCY_STOP], T0 + timedelta(minutes=1)) is False
        assert (faults.revision, faults.transitions_after(0)) == (0, (0, []))


# ---------------------------------------------------------------------------
# Coordinator + entity integration
# ---------------------------------------------------------------------------

def _man_profiles():
    return discover_profiles(Path("custom_components/senquip/can_profiles"))


def _coordinator(selected, can1=None, logging=True):
    """A coordinator that feeds its fault logs, as it does once the platforms are set up."""
    entry = ConfigEntry(
        data={
            "device_id": "test_dev",
            "device_name": "Test",
            "mqtt_topic": "senquip/test",
            "selected_signals": selected,
            "port_configs": {
                "can1": can1
                or {"family": "can", "active": True, "protocol": "j1939", "profiles": []},
                "can2": {
                    "family": "can",
                    "active": True,
                    "protocol": "j1939",
                    "profiles": ["man_d2862.json"],
                },
            },
        }
    )
    coordinator = SenquipDataCoordinator(MagicMock(), entry, _man_profiles())
    if logging:
        coordinator.async_start_fault_logging()
    return entry, coordinator


def _payload(can2_dm1):
    return {
        "deviceid": "test_dev",
        "can2": [
            {"id": 217056256, "data": "3FFFCD883927F4FF"},
            {"id": 0x1CFECA27, "data": can2_dm1},
        ],
    }


FAULT = "C1FF06F0E201FFFF"
NO_FAULT = "C0FF00000000FFFF"
CAN2_KEY = fault_history_store_key("test_dev", "can2")


class TestCoordinatorDM1Reports:
    def test_reports_collected_without_dm1_signals_selected(self):
        _, coord = _coordinator(["can.can2.j1939.spn190"])
        coord._parse_payload(_payload(FAULT))
        [report] = coord.get_dm1_reports("can2")
        assert report["source_address"] == MAN_SA
        assert report["active_spn"] == 520198
        assert report["active_fmi"] == 2
        assert report["lamps"]["protect"] == "Active"
        assert coord.get_dm1_reports("can1") == []

    def test_reports_reset_when_payload_has_no_dm1(self):
        _, coord = _coordinator(["can.can2.j1939.spn190"])
        coord._parse_payload(_payload(FAULT))
        coord._parse_payload({"deviceid": "test_dev", "can2": [{"id": 217056256, "data": "3FFFCD883927F4FF"}]})
        assert coord.get_dm1_reports("can2") == []


class TestCoordinatorFaultLogs:
    def test_every_j1939_port_is_logged_whatever_is_selected(self):
        _, coord = _coordinator(["can.can2.j1939.spn190"])
        assert coord.fault_ports == ["can1", "can2"]
        coord._parse_payload(_payload(FAULT))
        [entry] = coord.get_port_faults("can2").log.entries
        assert (entry["source_address"], entry["spn"], entry["fmi"]) == (MAN_SA, 520198, 2)
        assert entry["active"] is True
        assert coord.get_port_faults("can1").log.entries == []

    @pytest.mark.parametrize(
        "can1",
        [
            {"family": "can", "active": True, "protocol": "nmea2000", "profiles": []},
            {"family": "can", "active": False, "protocol": "j1939", "profiles": []},
        ],
        ids=["not decoded", "switched off"],
    )
    def test_a_port_that_is_not_decoded_as_j1939_has_no_log(self, can1):
        _, coord = _coordinator([], can1=can1)
        assert coord.fault_ports == ["can2"]
        assert coord.get_port_faults("can1") is None
        assert coord.get_reported_faults("can1") is None

    def test_cleared_by_the_next_payload_without_the_fault(self):
        _, coord = _coordinator([])
        coord._parse_payload(_payload(FAULT))
        coord._parse_payload(_payload(NO_FAULT))
        faults = coord.get_port_faults("can2")
        assert faults.log.active_count == 0
        assert [t["status"] for t in faults.transitions_after(0)[1]] == ["active", "cleared"]

    def test_saved_on_change_and_loaded_at_the_next_start(self):
        _, coord = _coordinator([])
        store = coord._fault_stores["can2"]
        assert store.key == CAN2_KEY
        assert store.kwargs.get("atomic_writes") is True
        coord._parse_payload(_payload(NO_FAULT))
        assert store.save_calls == 0  # nothing changed, nothing saved
        coord._parse_payload(_payload(FAULT))
        assert (store.save_calls, store.delay) == (1, 1)
        coord._parse_payload(_payload(FAULT))
        assert store.save_calls == 1
        store.flush()

        # A new coordinator (after a restart or a reload) reads the log
        _, restarted = _coordinator([])
        assert restarted.get_port_faults("can2").log.entries == []
        asyncio.run(restarted.async_load_fault_logs())
        faults = restarted.get_port_faults("can2")
        assert faults.log.entries == coord.get_port_faults("can2").log.entries
        # What was read is no change to tell the entities of
        assert (faults.revision, faults.transitions_after(0)) == (0, (0, []))
        assert restarted._fault_stores["can2"].save_calls == 0
        # The fault is still active: carrying on is no change either
        restarted._parse_payload(_payload(FAULT))
        assert faults.revision == 0

    def test_a_port_without_a_saved_log_starts_empty_and_writes_no_file(self):
        _, coord = _coordinator([])
        asyncio.run(coord.async_load_fault_logs())
        assert coord.get_port_faults("can2").log.entries == []
        assert Store.saved == {}

    def test_a_log_that_cannot_be_read_is_left_on_disk(self, caplog):
        """Its port logs faults for this run and never writes over the file."""
        Store.saved[CAN2_KEY] = {"entries": ["what is on disk"]}
        _, coord = _coordinator([])

        async def fail():
            raise OSError("cannot read")

        coord._fault_stores["can2"].async_load = fail
        asyncio.run(coord.async_load_fault_logs())
        assert "Could not read the fault log of can2 on test_dev" in caplog.text
        assert list(coord._fault_stores) == ["can1"]

        coord._parse_payload(_payload(FAULT))
        assert coord.get_port_faults("can2").log.active_count == 1
        assert coord._fault_logs_changed == set()
        asyncio.run(_async_stop_coordinator(coord))
        assert Store.saved[CAN2_KEY] == {"entries": ["what is on disk"]}

    def test_a_log_that_cannot_be_read_does_not_cost_the_other(self):
        can1_key = fault_history_store_key("test_dev", "can1")
        stored = DM1FaultLog()
        stored.observe([EMERGENCY_STOP], T0)
        Store.saved[CAN2_KEY] = stored.as_dict()
        _, coord = _coordinator([])

        async def fail():
            raise OSError("cannot read")

        coord._fault_stores["can1"].async_load = fail
        asyncio.run(coord.async_load_fault_logs())
        assert len(coord.get_port_faults("can2").log.entries) == 1
        assert list(coord._fault_stores) == ["can2"]
        assert can1_key not in Store.saved

    def test_pending_save_written_when_the_coordinator_stops(self):
        """Stopping writes at once, so no delayed save lands after a removal."""
        _, coord = _coordinator([])
        coord._parse_payload(_payload(FAULT))
        assert CAN2_KEY not in Store.saved  # still pending
        asyncio.run(_async_stop_coordinator(coord))
        assert len(Store.saved[CAN2_KEY]["entries"]) == 1
        assert coord._fault_logs_changed == set()
        asyncio.run(async_remove_entry(MagicMock(), ConfigEntry(data={"device_id": "test_dev"})))
        coord._fault_stores["can2"].flush()  # nothing pending any more
        assert CAN2_KEY not in Store.saved

    def test_a_stop_writes_only_the_logs_that_changed(self):
        _, coord = _coordinator([])
        asyncio.run(_async_stop_coordinator(coord))
        assert Store.saved.keys() & {CAN2_KEY, fault_history_store_key("test_dev", "can1")} == set()

        coord._parse_payload(_payload(FAULT))
        asyncio.run(_async_stop_coordinator(coord))
        assert list(Store.saved.keys() & {CAN2_KEY, fault_history_store_key("test_dev", "can1")}) == [CAN2_KEY]
        # Written, and nothing has changed since
        del Store.saved[CAN2_KEY]
        asyncio.run(_async_stop_coordinator(coord))
        assert CAN2_KEY not in Store.saved

    def test_a_stop_also_writes_a_log_that_its_delayed_save_has_written(self):
        """That write may still be under way. The stop's own write waits for it,
        so nothing lands after the file is deleted or read by the next coordinator."""
        _, coord = _coordinator([])
        coord._parse_payload(_payload(FAULT))
        coord._fault_stores["can2"].flush()  # the delayed save has run
        del Store.saved[CAN2_KEY]
        asyncio.run(_async_stop_coordinator(coord))
        assert len(Store.saved[CAN2_KEY]["entries"]) == 1

    def test_totals_that_cannot_be_written_do_not_cost_the_fault_logs(self, caplog):
        _, coord = _coordinator([])
        coord._parse_payload(_payload(FAULT))

        async def unwritable():
            raise OSError("disk full")

        coord.async_save_held_totals = unwritable
        asyncio.run(_async_stop_coordinator(coord))
        assert "Could not save the held running totals" in caplog.text
        assert len(Store.saved[CAN2_KEY]["entries"]) == 1

    def test_a_cancelled_stop_still_writes_the_fault_logs(self):
        """Left pending, the delayed save would land after the next coordinator's."""
        _, coord = _coordinator([])
        coord._parse_payload(_payload(FAULT))

        async def cancelled():
            raise asyncio.CancelledError

        coord.async_save_held_totals = cancelled
        with pytest.raises(asyncio.CancelledError):
            asyncio.run(_async_stop_coordinator(coord))
        assert len(Store.saved[CAN2_KEY]["entries"]) == 1
        assert coord._fault_logs_changed == set()

    def test_one_log_that_cannot_be_saved_does_not_stop_the_other(self, caplog):
        _, coord = _coordinator([])
        dm1 = {"id": 0x18FECA00, "data": FAULT}
        coord._parse_payload({"deviceid": "test_dev", "can1": [dm1], "can2": [dm1]})
        assert coord._fault_logs_changed == {"can1", "can2"}

        async def fail(data):
            raise OSError("disk full")

        coord._fault_stores["can1"].async_save = fail
        asyncio.run(coord.async_save_fault_logs())
        assert "Could not save the fault log of can1 on test_dev" in caplog.text
        assert len(Store.saved[CAN2_KEY]["entries"]) == 1
        assert coord._fault_logs_changed == set()

    def test_one_write_that_is_cancelled_does_not_stop_the_other(self):
        """Its delayed save would otherwise land after the coordinator has stopped."""
        _, coord = _coordinator([])
        dm1 = {"id": 0x18FECA00, "data": FAULT}
        coord._parse_payload({"deviceid": "test_dev", "can1": [dm1], "can2": [dm1]})

        async def cancelled(data):
            raise asyncio.CancelledError

        coord._fault_stores["can1"].async_save = cancelled
        with pytest.raises(asyncio.CancelledError):
            asyncio.run(coord.async_save_fault_logs())
        assert len(Store.saved[CAN2_KEY]["entries"]) == 1
        assert coord._fault_stores["can2"]._pending is None

    def test_a_change_after_a_write_at_once_is_scheduled_again(self):
        """The write at once replaces the delayed save that was waiting."""
        _, coord = _coordinator([])
        store = coord._fault_stores["can2"]
        coord._parse_payload(_payload(FAULT))
        asyncio.run(coord.async_save_fault_logs())
        coord._parse_payload(_payload(NO_FAULT))
        assert store.save_calls == 2
        store.flush()
        assert Store.saved[CAN2_KEY]["entries"][0]["active"] is False

    def test_a_log_that_keeps_changing_is_written_once_per_delay(self):
        """Home Assistant restarts a delayed save's timer on every call, so a fault
        that comes and goes with every payload would never be written."""
        _, coord = _coordinator([])
        store = coord._fault_stores["can2"]
        for dm1 in (FAULT, NO_FAULT, FAULT):
            coord._parse_payload(_payload(dm1))
        assert store.save_calls == 1
        store.flush()
        [entry] = Store.saved[CAN2_KEY]["entries"]
        assert (entry["count"], entry["active"]) == (2, True)  # as it is when written

        coord._parse_payload(_payload(NO_FAULT))
        assert store.save_calls == 2

    def test_a_log_that_fails_does_not_cost_the_values(self, caplog):
        _, coord = _coordinator(["can.can2.j1939.spn190"])

        def fail(reports, now):
            raise RuntimeError("broken log")

        coord.get_port_faults("can1").observe = fail
        data = coord._parse_payload(_payload(FAULT))
        assert "can.can2.j1939.spn190" in data
        assert "Could not log the faults of can1 on test_dev" in caplog.text
        # ...nor the log of the other port
        assert coord.get_port_faults("can2").log.active_count == 1

    def test_setup_reads_the_logs_first_and_feeds_them_last(self, monkeypatch):
        """No payload is logged while a file is being read, and none before the
        entities are there to tell of it. The event entities are added last."""
        import custom_components.senquip as integration

        order = []

        async def loaded(self):
            order.append("logs read")

        async def subscribed(self):
            order.append("subscribed")

        async def ready(hass):
            return True

        async def forward(entry, platforms):
            order.append(list(platforms))

        monkeypatch.setattr(SenquipDataCoordinator, "async_load_fault_logs", loaded)
        monkeypatch.setattr(SenquipDataCoordinator, "async_subscribe", subscribed)
        monkeypatch.setattr(
            SenquipDataCoordinator,
            "async_start_fault_logging",
            lambda self: order.append("logs fed"),
        )
        monkeypatch.setattr(integration.mqtt, "async_wait_for_mqtt_client", ready)
        entry, _ = _coordinator([], logging=False)

        async def run_now(func, *args):
            return func(*args)

        hass = MagicMock()
        hass.async_add_executor_job = run_now
        hass.config_entries.async_forward_entry_setups = forward
        assert asyncio.run(integration.async_setup_entry(hass, entry)) is True
        assert order == [
            "logs read",
            "subscribed",
            ["sensor", "binary_sensor"],
            ["event"],
            "logs fed",
        ]

    def test_a_payload_before_the_entities_is_logged_when_they_are_there(self):
        """Logged with no entity to tell of it, a fault would be in the saved log
        without ever having been an event."""
        _, coord = _coordinator([], logging=False)
        coord._parse_payload(_payload(FAULT))
        faults = coord.get_port_faults("can2")
        assert (faults.log.entries, faults.revision) == ([], 0)
        assert len(coord.get_dm1_reports("can2")) == 1
        asyncio.run(_async_stop_coordinator(coord))  # as when a platform fails
        assert CAN2_KEY not in Store.saved

        coord.async_start_fault_logging()
        assert faults.log.active_count == 1
        assert [t["status"] for t in faults.transitions_after(0)[1]] == ["active"]
        # ...and the entities are told at once, not with the next payload
        assert coord.listener_updates == 1

    def test_starting_to_log_with_nothing_new_tells_the_entities_nothing(self):
        _, coord = _coordinator([], logging=False)
        coord.async_start_fault_logging()
        coord._parse_payload(_payload(NO_FAULT))
        coord.async_stop_fault_logging()
        coord.async_start_fault_logging()
        assert coord.listener_updates == 0

    def test_no_payload_is_logged_while_the_entities_are_removed(self):
        _, coord = _coordinator([])
        coord.async_stop_fault_logging()
        coord._parse_payload(_payload(FAULT))
        assert coord.get_port_faults("can2").log.entries == []
        asyncio.run(_async_stop_coordinator(coord))
        assert CAN2_KEY not in Store.saved

    @pytest.mark.parametrize("unloaded", [True, False])
    def test_an_unload_stops_the_logging_and_a_failed_one_starts_it_again(self, unloaded):
        import custom_components.senquip as integration

        entry, coord = _coordinator([])
        entry.runtime_data = coord
        fed = []

        async def unload(entry, platforms):
            # A payload that arrives while the entities are being removed
            fed.append(coord._fault_logging)
            coord._parse_payload(_payload(FAULT))
            return unloaded

        hass = MagicMock()
        hass.config_entries.async_unload_platforms = unload
        assert asyncio.run(integration.async_unload_entry(hass, entry)) is unloaded
        assert fed == [False]
        if unloaded:
            assert coord.get_port_faults("can2").log.entries == []
            assert CAN2_KEY not in Store.saved
        else:
            # Still loaded: the entities are there, and are told of what they missed
            assert coord.get_port_faults("can2").log.active_count == 1
            assert coord.listener_updates == 1

    def test_a_failed_unload_does_not_start_logging_that_had_not_begun(self):
        """Home Assistant has yet to start: the logs are fed when it has."""
        import custom_components.senquip as integration

        entry, coord = _coordinator([], logging=False)
        entry.runtime_data = coord

        async def unload(entry, platforms):
            coord._parse_payload(_payload(FAULT))
            return False

        hass = MagicMock()
        hass.config_entries.async_unload_platforms = unload
        assert asyncio.run(integration.async_unload_entry(hass, entry)) is False
        assert coord._fault_logging is False
        assert coord.get_port_faults("can2").log.entries == []

    def test_the_logs_are_fed_once_home_assistant_has_started(self, monkeypatch):
        """Automations arm their triggers at the end of the start, so an event
        that is made before that triggers none of them."""
        import custom_components.senquip as integration

        waiting = []

        def at_started(hass, job):
            waiting.append(job)
            return "what ends the wait"

        async def subscribed(self):
            pass

        async def ready(hass):
            return True

        async def forward(entry, platforms):
            pass

        async def run_now(func, *args):
            return func(*args)

        monkeypatch.setattr(integration, "async_at_started", at_started)
        monkeypatch.setattr(SenquipDataCoordinator, "async_subscribe", subscribed)
        monkeypatch.setattr(integration.mqtt, "async_wait_for_mqtt_client", ready)
        entry, _ = _coordinator([], logging=False)
        hass = MagicMock()
        hass.async_add_executor_job = run_now
        hass.config_entries.async_forward_entry_setups = forward
        assert asyncio.run(integration.async_setup_entry(hass, entry)) is True

        coord = entry.runtime_data
        # An unload before Home Assistant has started ends the wait
        assert entry.on_unload == ["what ends the wait"]
        coord._parse_payload(_payload(FAULT))
        assert coord.get_port_faults("can2").log.entries == []

        [job] = waiting
        job(hass)
        assert coord.get_port_faults("can2").log.active_count == 1
        assert coord.listener_updates == 1


class TestFaultHistorySensor:
    def test_created_for_every_j1939_port(self):
        """Also for a port without a DM1 signal: its faults are logged all the same."""
        entry, coord = _coordinator(["can.can1.j1939.spn190", "can.can2.j1939.dm1.active_fault"])
        entry.runtime_data = coord
        added = []
        asyncio.run(async_setup_entry(MagicMock(), entry, added.extend))
        history = [e for e in added if isinstance(e, SenquipDM1FaultHistorySensor)]
        assert [e._attr_unique_id for e in history] == [
            "test_dev_can.can1.j1939.dm1.fault_history",
            "test_dev_can.can2.j1939.dm1.fault_history",
        ]

    def test_not_created_for_a_port_without_a_log(self):
        entry, coord = _coordinator(
            [], can1={"family": "can", "active": True, "protocol": "nmea2000", "profiles": []}
        )
        entry.runtime_data = coord
        added = []
        asyncio.run(async_setup_entry(MagicMock(), entry, added.extend))
        assert [e._attr_unique_id for e in added] == ["test_dev_can.can2.j1939.dm1.fault_history"]

    def test_logs_and_clears_from_coordinator_updates(self):
        _, coord = _coordinator(["can.can2.j1939.dm1.active_fault"])
        sensor = SenquipDM1FaultHistorySensor(coord, "can2", "test_dev", "Test")
        assert sensor.native_value == 0
        assert sensor.available is True

        coord._parse_payload(_payload(FAULT))
        sensor._handle_coordinator_update()
        assert sensor.native_value == 1
        attrs = sensor.extra_state_attributes
        assert attrs["active_faults"] == 1
        assert attrs["last_fault"].startswith("SPN 520198: Emergency Stop")
        assert attrs["faults"][0]["lamps"] == ["Protect"]

        coord._parse_payload(_payload(NO_FAULT))
        sensor._handle_coordinator_update()
        attrs = sensor.extra_state_attributes
        assert sensor.native_value == 1
        assert attrs["active_faults"] == 0
        assert attrs["faults"][0]["cleared"] is not None

    def test_state_written_only_on_change(self):
        _, coord = _coordinator(["can.can2.j1939.dm1.active_fault"])
        sensor = SenquipDM1FaultHistorySensor(coord, "can2", "test_dev", "Test")
        coord._parse_payload(_payload(NO_FAULT))
        sensor._handle_coordinator_update()
        assert sensor.state_writes == 0
        coord._parse_payload(_payload(FAULT))
        sensor._handle_coordinator_update()
        sensor._handle_coordinator_update()
        assert sensor.state_writes == 1
        # A change of the log that is no transition is shown as well
        coord._parse_payload(_payload("C1FF06F0E203FFFF"))
        sensor._handle_coordinator_update()
        assert sensor.state_writes == 2
        assert sensor.extra_state_attributes["faults"][0]["occurrence_count"] == 3

    def test_the_log_of_the_other_port_writes_no_state(self):
        _, coord = _coordinator([])
        can1 = SenquipDM1FaultHistorySensor(coord, "can1", "test_dev", "Test")
        coord._parse_payload(_payload(FAULT))
        can1._handle_coordinator_update()
        assert (can1.state_writes, can1.native_value) == (0, 0)

    def test_faults_attribute_excluded_from_recorder(self):
        assert "faults" in SenquipDM1FaultHistorySensor._unrecorded_attributes

    def test_a_payload_before_the_entity_is_shown_and_fired_once_the_logs_are_fed(self):
        _, coord = _coordinator(["can.can2.j1939.dm1.active_fault"], logging=False)
        coord._parse_payload(_payload(FAULT))
        sensor = SenquipDM1FaultHistorySensor(coord, "can2", "test_dev", "Test")
        asyncio.run(sensor.async_added_to_hass())
        # The entity writes no state itself while it is added, and fires no event
        assert (sensor.native_value, sensor.state_writes) == (0, 0)
        assert coord.hass.bus.async_fire.call_count == 0

        coord.async_start_fault_logging()
        assert coord.listener_updates == 1
        sensor._handle_coordinator_update()
        assert (sensor.native_value, sensor.extra_state_attributes["active_faults"]) == (1, 1)
        assert sensor.state_writes == 1
        assert coord.hass.bus.async_fire.call_count == 1

    def test_a_loaded_log_is_shown_without_a_change_to_write(self):
        stored = DM1FaultLog()
        stored.observe([EMERGENCY_STOP], T0)
        Store.saved[CAN2_KEY] = stored.as_dict()
        _, coord = _coordinator([])
        asyncio.run(coord.async_load_fault_logs())
        sensor = SenquipDM1FaultHistorySensor(coord, "can2", "test_dev", "Test")
        sensor._handle_coordinator_update()
        assert sensor.native_value == 1
        assert sensor.extra_state_attributes["faults"] == stored.entries
        assert sensor.state_writes == 0
        assert coord.hass.bus.async_fire.call_count == 0

    def test_multi_packet_dm1_logged_and_cleared(self):
        _, coord = _coordinator(["can.can2.j1939.dm1.active_fault"])
        sensor = SenquipDM1FaultHistorySensor(coord, "can2", "test_dev", "Test")
        # MAN at SA 0x00 announces a 3-DTC DM1 (14 bytes) via BAM
        coord._parse_payload({"deviceid": "test_dev", "can2": [
            {"id": 0x1CECFF00, "data": "200E0002FFCAFE00"},
        ]})
        sensor._handle_coordinator_update()
        [entry] = sensor.extra_state_attributes["faults"]
        assert entry["spn"] is None and entry["fmi"] is None
        assert entry["source_address"] == 0x00
        assert entry["description"] == "3 Active Faults (details not decoded)"
        assert entry["active"] is True
        # Back to a single-frame no-fault DM1 from the same source clears it
        coord._parse_payload({"deviceid": "test_dev", "can2": [
            {"id": 0x18FECA00, "data": NO_FAULT},
        ]})
        sensor._handle_coordinator_update()
        assert sensor.extra_state_attributes["faults"][0]["active"] is False


class TestRemoveEntry:
    def test_remove_entry_deletes_fault_logs(self):
        Store.saved[fault_history_store_key("test_dev", "can1")] = {"entries": []}
        Store.saved[fault_history_store_key("test_dev", "can2")] = {"entries": []}
        Store.saved[fault_history_store_key("other_dev", "can2")] = {"entries": []}
        Store.saved[legacy_fault_history_store_key("test_dev", "can2")] = {"entries": []}
        entry = ConfigEntry(data={"device_id": "test_dev"})
        asyncio.run(async_remove_entry(MagicMock(), entry))
        assert list(Store.saved) == [fault_history_store_key("other_dev", "can2")]
