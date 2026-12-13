"""Tests for coordinator merge behavior and invalid value filtering."""

from __future__ import annotations

import asyncio
import json
import logging
from unittest.mock import MagicMock

import pytest

from custom_components.senquip import _async_stop_coordinator, async_remove_entry
from custom_components.senquip.coordinator import SenquipDataCoordinator
from custom_components.senquip.const import (
    CONF_DEVICE_ID,
    CONF_PORT_CONFIGS,
    CONF_SELECTED_SIGNALS,
    HELD_TOTAL_RISES,
    HELD_TOTALS_SAVE_DELAY,
    SensorMeta,
    SensorStateClass,
    held_totals_store_key,
)
from tests.ha_stubs import ConfigEntry, Store, _MQTTModels


@pytest.fixture(autouse=True)
def _empty_storage():
    """The stub .storage is shared by every test."""
    Store.saved.clear()
    yield
    Store.saved.clear()


def _build_coordinator(selected_signals: list[str]) -> SenquipDataCoordinator:
    entry = ConfigEntry(
        data={
            CONF_DEVICE_ID: "DEV1",
            CONF_SELECTED_SIGNALS: selected_signals,
            CONF_PORT_CONFIGS: {},
        }
    )
    return SenquipDataCoordinator(None, entry, {})


def _message(payload: dict) -> _MQTTModels.ReceiveMessage:
    return _MQTTModels.ReceiveMessage(topic="senquip/DEV1/data", payload=json.dumps(payload))


def test_missing_signal_does_not_clear_previous_value():
    coordinator = _build_coordinator(["internal.main.vsys", "internal.main.vin"])
    coordinator.data = {
        "internal.main.vsys": 12.3,
        "internal.main.vin": 24.1,
    }

    coordinator._handle_message(_message({"deviceid": "DEV1", "vin": 24.2}))

    assert coordinator.data["internal.main.vsys"] == 12.3
    assert coordinator.data["internal.main.vin"] == 24.2


def test_null_internal_value_is_ignored():
    coordinator = _build_coordinator(["internal.main.vin"])
    coordinator.data = {"internal.main.vin": 24.1}

    coordinator._handle_message(_message({"deviceid": "DEV1", "vin": None}))

    assert coordinator.data["internal.main.vin"] == 24.1


def test_non_finite_internal_value_is_ignored():
    coordinator = _build_coordinator(["internal.main.vin"])
    coordinator.data = {"internal.main.vin": 24.1}

    coordinator._handle_message(_message({"deviceid": "DEV1", "vin": float("nan")}))
    assert coordinator.data["internal.main.vin"] == 24.1

    coordinator._handle_message(_message({"deviceid": "DEV1", "vin": float("inf")}))
    assert coordinator.data["internal.main.vin"] == 24.1


def test_null_event_message_is_ignored():
    coordinator = _build_coordinator(["event.main.last"])
    coordinator.data = {"event.main.last": "Old Event"}

    coordinator._handle_message(
        _message(
            {
                "deviceid": "DEV1",
                "events": [{"topic": "mjs", "msg": None, "lv": 30}],
            }
        )
    )

    assert coordinator.data["event.main.last"] == "Old Event"


def test_valid_update_overwrites_previous_value():
    coordinator = _build_coordinator(["event.main.last"])
    coordinator.data = {"event.main.last": "Old Event"}

    coordinator._handle_message(
        _message(
            {
                "deviceid": "DEV1",
                "events": [{"topic": "mjs", "msg": "New Event", "lv": 30}],
            }
        )
    )

    assert coordinator.data["event.main.last"] == "New Event"


def test_small_total_increasing_regression_is_ignored_for_internal_counter():
    coordinator = _build_coordinator(["internal.main.motion"])
    coordinator.data = {"internal.main.motion": 244.0}

    coordinator._handle_message(_message({"deviceid": "DEV1", "motion": 240}))

    assert coordinator.data["internal.main.motion"] == 244.0


def test_exact_tolerance_boundary_regression_is_ignored():
    """A drop of exactly 10% (the tolerance boundary) should be suppressed."""
    coordinator = _build_coordinator(["internal.main.motion"])
    coordinator.data = {"internal.main.motion": 240.0}

    coordinator._handle_message(_message({"deviceid": "DEV1", "motion": 216}))

    assert coordinator.data["internal.main.motion"] == 240.0


def test_large_total_increasing_drop_is_kept_as_possible_new_cycle():
    coordinator = _build_coordinator(["internal.main.motion"])
    coordinator.data = {"internal.main.motion": 244.0}

    coordinator._handle_message(_message({"deviceid": "DEV1", "motion": 10}))

    assert coordinator.data["internal.main.motion"] == 10


class _ProtocolStub:
    """Stub that always returns a valid SPN value."""

    def decode_runtime(self, _frames, _port_id, _selected_signals, _decoder):
        return {"can.can1.j1939.spn247": 62395000}, [], True

    def resolve_signal_meta(self, _signal_key, _decoder):
        return SensorMeta(
            name="Engine Total Revolutions",
            state_class=SensorStateClass.TOTAL_INCREASING,
            unit="h",
        )


class _EmptyProtocolStub:
    """Stub that returns no valid values (simulates device shutdown)."""

    def decode_runtime(self, _frames, _port_id, _selected_signals, _decoder):
        return {}, [], False

    def reset_runtime_state(self, _decoder):
        pass

    def resolve_signal_meta(self, _signal_key, _decoder):
        return SensorMeta(name="Engine Speed")


class _ToggleProtocolStub:
    """Stub whose decode_runtime returns can be controlled externally."""

    def __init__(self):
        self.values: dict = {}

    def decode_runtime(self, _frames, _port_id, _selected_signals, _decoder):
        return dict(self.values), [], bool(self.values)

    def reset_runtime_state(self, _decoder):
        pass

    def resolve_signal_meta(self, _signal_key, _decoder):
        return SensorMeta(name="Engine Speed")


class _AvailableWithoutSelectedSignalsProtocolStub:
    """Stub that reports valid runtime data even when no CAN values are selected."""

    def decode_runtime(self, _frames, _port_id, _selected_signals, _decoder):
        return {}, [], True

    def resolve_signal_meta(self, _signal_key, _decoder):
        return SensorMeta(name="Engine Speed")


def test_small_total_increasing_regression_is_ignored_for_can_counter():
    coordinator = _build_coordinator(["can.can1.j1939.spn247"])
    coordinator._can_runtime = {"can1": (_ProtocolStub(), None)}
    coordinator.data = {"can.can1.j1939.spn247": 62396000.0}

    coordinator._handle_message(
        _message({"deviceid": "DEV1", "can1": [{"id": 1, "data": "00"}]})
    )

    assert coordinator.data["can.can1.j1939.spn247"] == 62396000.0


# ── CAN port availability tracking ──────────────────────────────────────


def test_can_port_unavailable_when_all_spns_invalid():
    """Port with no valid decoded values is marked unavailable."""
    coordinator = _build_coordinator(["can.can1.j1939.spn190"])
    coordinator._can_runtime = {"can1": (_EmptyProtocolStub(), None)}

    coordinator._handle_message(
        _message({"deviceid": "DEV1", "can1": [{"id": 1, "data": "FFFFFFFFFFFFFFFF"}]})
    )

    assert coordinator.is_can_port_available("can1") is False


def test_can_port_available_when_spns_valid():
    """Port with valid decoded values is marked available."""
    coordinator = _build_coordinator(["can.can1.j1939.spn247"])
    coordinator._can_runtime = {"can1": (_ProtocolStub(), None)}

    coordinator._handle_message(
        _message({"deviceid": "DEV1", "can1": [{"id": 1, "data": "00"}]})
    )

    assert coordinator.is_can_port_available("can1") is True


def test_can_port_defaults_to_available_when_unseen():
    """A port that hasn't appeared in any payload defaults to available."""
    coordinator = _build_coordinator(["can.can1.j1939.spn190"])
    assert coordinator.is_can_port_available("can1") is True


def test_can_port_availability_transitions():
    """Port availability updates correctly when device shuts down and restarts."""
    stub = _ToggleProtocolStub()
    coordinator = _build_coordinator(["can.can1.j1939.spn190"])
    coordinator._can_runtime = {"can1": (stub, None)}

    # Device running — valid data
    stub.values = {"can.can1.j1939.spn190": 1841.0}
    coordinator._handle_message(
        _message({"deviceid": "DEV1", "can1": [{"id": 1, "data": "00"}]})
    )
    assert coordinator.is_can_port_available("can1") is True
    assert coordinator.data["can.can1.j1939.spn190"] == 1841.0

    # Device shuts down — no valid data
    stub.values = {}
    coordinator._handle_message(
        _message({"deviceid": "DEV1", "can1": [{"id": 1, "data": "FFFFFFFFFFFFFFFF"}]})
    )
    assert coordinator.is_can_port_available("can1") is False
    assert "can.can1.j1939.spn190" not in coordinator.data

    # Device restarts — valid data again
    stub.values = {"can.can1.j1939.spn190": 900.0}
    coordinator._handle_message(
        _message({"deviceid": "DEV1", "can1": [{"id": 1, "data": "00"}]})
    )
    assert coordinator.is_can_port_available("can1") is True
    assert coordinator.data["can.can1.j1939.spn190"] == 900.0


def test_stale_can_values_cleared_when_port_unavailable():
    """Previous CAN values are removed when port becomes unavailable."""
    stub = _ToggleProtocolStub()
    coordinator = _build_coordinator(
        ["can.can1.j1939.spn190", "can.can1.j1939.spn247", "internal.main.vin"]
    )
    coordinator._can_runtime = {"can1": (stub, None)}

    # Populate with valid CAN and internal data
    stub.values = {
        "can.can1.j1939.spn190": 1841.0,
        "can.can1.j1939.spn247": 503.95,
    }
    coordinator._handle_message(
        _message({"deviceid": "DEV1", "vin": 28.0, "can1": [{"id": 1, "data": "00"}]})
    )
    assert "can.can1.j1939.spn190" in coordinator.data
    assert "can.can1.j1939.spn247" in coordinator.data
    assert coordinator.data["internal.main.vin"] == 28.0

    # CAN device shuts down
    stub.values = {}
    coordinator._handle_message(
        _message({"deviceid": "DEV1", "vin": 28.1, "can1": [{"id": 1, "data": "FF"}]})
    )

    # CAN values cleared, internal values unaffected
    assert "can.can1.j1939.spn190" not in coordinator.data
    assert "can.can1.j1939.spn247" not in coordinator.data
    assert coordinator.data["internal.main.vin"] == 28.1


def test_internal_sensors_unaffected_by_can_port_availability():
    """Internal sensor availability is independent of CAN port state."""
    coordinator = _build_coordinator(["internal.main.vin", "can.can1.j1939.spn190"])
    coordinator._can_runtime = {"can1": (_EmptyProtocolStub(), None)}

    coordinator._handle_message(
        _message({"deviceid": "DEV1", "vin": 28.0, "can1": [{"id": 1, "data": "FF"}]})
    )

    assert coordinator.is_can_port_available("can1") is False
    assert coordinator.data["internal.main.vin"] == 28.0


def test_can_port_availability_not_tied_to_selected_can_entities():
    """Port can be available even if no CAN entities are selected."""
    coordinator = _build_coordinator(["internal.main.vin"])
    coordinator._can_runtime = {"can1": (_AvailableWithoutSelectedSignalsProtocolStub(), None)}

    coordinator._handle_message(
        _message({"deviceid": "DEV1", "vin": 28.0, "can1": [{"id": 1, "data": "00"}]})
    )

    assert coordinator.is_can_port_available("can1") is True
    assert coordinator.data["internal.main.vin"] == 28.0


# ── Running totals across a port outage ─────────────────────────────────


class _TotalProtocolStub:
    """Stub for one total_increasing signal whose reading can be changed."""

    KEY = "can.can1.j1939.spn250"

    def __init__(self):
        self.reading: float | None = None

    def decode_runtime(self, _frames, _port_id, _selected_signals, _decoder):
        if self.reading is None:
            return {}, [], False
        return {self.KEY: self.reading}, [], True

    def reset_runtime_state(self, _decoder):
        pass

    def resolve_signal_meta(self, _signal_key, _decoder):
        return SensorMeta(
            name="Engine Total Fuel Used",
            state_class=SensorStateClass.TOTAL_INCREASING,
            unit="L",
        )


def _total_coordinator() -> tuple[SenquipDataCoordinator, _TotalProtocolStub]:
    stub = _TotalProtocolStub()
    coordinator = _build_coordinator([stub.KEY])
    coordinator._can_runtime = {"can1": (stub, None)}
    return coordinator, stub


def _can_message() -> _MQTTModels.ReceiveMessage:
    return _message({"deviceid": "DEV1", "can1": [{"id": 1, "data": "00"}]})


def test_total_slightly_lower_after_port_outage_shows_the_held_total():
    """An ECU can come back half a litre lower: the total must not step back."""
    coordinator, stub = _total_coordinator()

    stub.reading = 48210.5
    coordinator._handle_message(_can_message())

    # Engine off: the port goes quiet and its values leave the data
    stub.reading = None
    coordinator._handle_message(_can_message())
    assert stub.KEY not in coordinator.data

    stub.reading = 48210.0
    coordinator._handle_message(_can_message())
    assert coordinator.data[stub.KEY] == 48210.5


def test_total_moves_on_once_the_reading_passes_the_held_total():
    coordinator, stub = _total_coordinator()
    for reading in (48210.5, None, 48210.0, 48210.5, 48211.0):
        stub.reading = reading
        coordinator._handle_message(_can_message())

    assert coordinator.data[stub.KEY] == 48211.0


def test_total_far_lower_after_port_outage_is_a_new_count():
    """A replaced or reset ECU starts again: that reading is kept."""
    coordinator, stub = _total_coordinator()
    for reading in (48210.5, None, 12.0):
        stub.reading = reading
        coordinator._handle_message(_can_message())

    assert coordinator.data[stub.KEY] == 12.0

    # ...and it is the new reference for later small drops
    stub.reading = 11.5
    coordinator._handle_message(_can_message())
    assert coordinator.data[stub.KEY] == 12.0


def test_total_held_through_an_absent_port():
    """The port key missing from the payload is the same outage."""
    coordinator, stub = _total_coordinator()
    stub.reading = 48210.5
    coordinator._handle_message(_can_message())

    coordinator._handle_message(_message({"deviceid": "DEV1", "vin": 24.0}))
    assert stub.KEY not in coordinator.data

    stub.reading = 48210.0
    coordinator._handle_message(_can_message())
    assert coordinator.data[stub.KEY] == 48210.5


def _feed(coordinator, stub, readings) -> list[float | None]:
    """Send one payload per reading; return what the sensor showed after each."""
    shown = []
    for reading in readings:
        stub.reading = reading
        coordinator._handle_message(_can_message())
        shown.append(coordinator.data.get(stub.KEY))
    return shown


def test_lower_total_that_keeps_counting_is_taken_as_the_real_count(caplog):
    """A corrected or replaced ECU, 4% lower: not held at the old figure for
    the hundreds of hours it would take to pass it."""
    coordinator, stub = _total_coordinator()
    lower = [4800.0 + 0.5 * step for step in range(HELD_TOTAL_RISES + 1)]

    with caplog.at_level(logging.WARNING):
        shown = _feed(coordinator, stub, [5000.0, None, *lower, lower[-1] + 0.5])

    assert shown[2:-2] == [5000.0] * HELD_TOTAL_RISES  # held while it might catch up
    assert shown[-2] == lower[-1]  # the tenth rise: the lower count is real
    assert shown[-1] == lower[-1] + 0.5
    warnings = [r for r in caplog.records if r.levelno == logging.WARNING]
    assert len(warnings) == 1
    assert stub.KEY in warnings[0].getMessage()


def test_lower_total_that_stands_still_stays_held():
    """Ignition on, engine stopped: the count does not move, nor does the sensor."""
    coordinator, stub = _total_coordinator()
    shown = _feed(coordinator, stub, [5000.0, None] + [4999.5] * (HELD_TOTAL_RISES * 3))
    assert set(shown[2:]) == {5000.0}


def test_lower_total_that_catches_up_is_never_taken_early():
    coordinator, stub = _total_coordinator()
    shown = _feed(coordinator, stub, [5000.0, None, 4999.0, 4999.5, 5000.0, 5000.5])
    assert shown[2:] == [5000.0, 5000.0, 5000.0, 5000.5]
    assert coordinator._lower_totals == {}


def test_rises_are_counted_afresh_for_each_hold():
    """Nine rises, caught up, then another dip: the count starts again."""
    coordinator, stub = _total_coordinator()
    first = [4990.0 + step for step in range(HELD_TOTAL_RISES)]  # nine rises
    second = [5009.0 + 0.1 * step for step in range(HELD_TOTAL_RISES)]  # nine more
    shown = _feed(coordinator, stub, [5000.0, None, *first, 5010.0, None, *second])
    assert set(shown[2 : 2 + len(first)]) == {5000.0}
    assert set(shown[-len(second) :]) == {5010.0}


def test_a_falling_lower_total_starts_the_count_again():
    coordinator, stub = _total_coordinator()
    rising = [4800.0 + step for step in range(HELD_TOTAL_RISES)]  # nine rises
    shown = _feed(coordinator, stub, [5000.0, None, *rising, 4799.0, 4799.5])
    assert set(shown[2:]) == {5000.0}


# ── Running totals across a restart of Home Assistant ───────────────────

TOTALS_KEY = held_totals_store_key("DEV1")


def _started_again(stub: _TotalProtocolStub) -> SenquipDataCoordinator:
    """A new coordinator for the same Senquip, as after a restart or a reload."""
    coordinator = _build_coordinator([stub.KEY])
    coordinator._can_runtime = {"can1": (stub, None)}
    asyncio.run(coordinator.async_load_held_totals())
    return coordinator


def test_total_is_held_across_a_restart():
    """Home Assistant restarts while the engine is off, and the ECU comes
    back half a litre lower."""
    coordinator, stub = _total_coordinator()
    _feed(coordinator, stub, [48210.5, None])
    asyncio.run(_async_stop_coordinator(coordinator))

    again = _started_again(stub)

    assert _feed(again, stub, [48210.0, 48210.5, 48211.0]) == [48210.5, 48210.5, 48211.0]


def test_after_a_power_cut_the_total_of_the_last_write_is_held():
    """Nothing is written when the power goes: the hold is as old as the last write."""
    coordinator, stub = _total_coordinator()
    _feed(coordinator, stub, [48210.5])
    coordinator._held_totals_store.flush()  # the delayed save is written
    _feed(coordinator, stub, [48211.5])  # ...and this one never is

    again = _started_again(stub)

    assert _feed(again, stub, [48210.0, 48211.0]) == [48210.5, 48211.0]


def test_totals_that_keep_changing_are_written_once_per_delay():
    """Home Assistant restarts a delayed save's timer on every call, so a
    running engine would put the write off for as long as it runs."""
    coordinator, stub = _total_coordinator()
    store = coordinator._held_totals_store

    _feed(coordinator, stub, [100.0, 100.5, 101.0])
    assert (store.save_calls, store.delay) == (1, HELD_TOTALS_SAVE_DELAY)
    store.flush()
    assert Store.saved[TOTALS_KEY] == {"totals": {stub.KEY: 101.0}}  # as it is when written

    _feed(coordinator, stub, [101.0])  # the same reading: nothing to write
    assert store.save_calls == 1
    _feed(coordinator, stub, [101.5, 102.0])
    assert store.save_calls == 2


def test_stopping_writes_the_totals_at_once_if_one_has_changed():
    coordinator, stub = _total_coordinator()
    asyncio.run(_async_stop_coordinator(coordinator))
    assert TOTALS_KEY not in Store.saved  # none held: no file

    _feed(coordinator, stub, [100.0])
    asyncio.run(_async_stop_coordinator(coordinator))
    assert Store.saved[TOTALS_KEY] == {"totals": {stub.KEY: 100.0}}

    # Written, and nothing has changed since
    del Store.saved[TOTALS_KEY]
    asyncio.run(_async_stop_coordinator(coordinator))
    assert TOTALS_KEY not in Store.saved


def test_stopping_also_writes_totals_that_the_delayed_save_has_written():
    """That write may still be under way. The stop's own write waits for it, so
    nothing lands after the file is deleted or read by the next coordinator."""
    coordinator, stub = _total_coordinator()
    _feed(coordinator, stub, [100.0])
    coordinator._held_totals_store.flush()  # the delayed save has run
    del Store.saved[TOTALS_KEY]

    asyncio.run(_async_stop_coordinator(coordinator))

    assert Store.saved[TOTALS_KEY] == {"totals": {stub.KEY: 100.0}}


def test_a_held_total_is_not_written_while_a_lower_reading_is_refused():
    coordinator, stub = _total_coordinator()
    _feed(coordinator, stub, [5000.0])
    coordinator._held_totals_store.flush()

    _feed(coordinator, stub, [4999.5, 4999.5])

    assert coordinator._held_totals_store.save_calls == 1


def test_a_total_whose_signal_is_no_longer_selected_is_dropped():
    stub = _TotalProtocolStub()
    Store.saved[TOTALS_KEY] = {"totals": {stub.KEY: 500.0, "can.can1.j1939.spn247": 9.0}}

    again = _started_again(stub)

    assert again._held_totals == {stub.KEY: 500.0}
    # ...and from the file: left there, it would be held again, however old,
    # when the signal is selected later
    again._held_totals_store.flush()
    assert Store.saved[TOTALS_KEY] == {"totals": {stub.KEY: 500.0}}


def test_loading_totals_that_are_all_kept_writes_nothing():
    stub = _TotalProtocolStub()
    Store.saved[TOTALS_KEY] = {"totals": {stub.KEY: 500.0}}

    again = _started_again(stub)

    assert again._held_totals_store.save_calls == 0
    asyncio.run(_async_stop_coordinator(again))
    assert again._held_totals_store.save_calls == 0


@pytest.mark.parametrize(
    "stored",
    [
        None,
        [],
        "totals",
        {},
        {"totals": [_TotalProtocolStub.KEY]},
        {"totals": {_TotalProtocolStub.KEY: "48210.5"}},
        {"totals": {_TotalProtocolStub.KEY: True}},
        {"totals": {_TotalProtocolStub.KEY: None}},
        {"totals": {_TotalProtocolStub.KEY: float("nan")}},
        {"totals": {_TotalProtocolStub.KEY: 10**400}},  # too large for a float
    ],
)
def test_stored_totals_that_cannot_be_used_are_left_out(stored):
    stub = _TotalProtocolStub()
    if stored is not None:
        Store.saved[TOTALS_KEY] = stored

    again = _started_again(stub)

    assert again._held_totals == {}
    # A file that held something unusable is replaced. No file: none is made
    store = again._held_totals_store
    assert store.save_calls == (0 if stored is None else 1)
    store.flush()
    assert Store.saved.get(TOTALS_KEY) == (None if stored is None else {"totals": {}})
    assert _feed(again, stub, [48210.0]) == [48210.0]


def test_totals_that_cannot_be_read_do_not_stop_the_setup(caplog):
    coordinator, _ = _total_coordinator()

    async def unreadable():
        raise OSError("no such disk")

    coordinator._held_totals_store.async_load = unreadable
    with caplog.at_level(logging.ERROR):
        asyncio.run(coordinator.async_load_held_totals())

    assert coordinator._held_totals == {}
    assert "held running totals for DEV1" in caplog.text


def test_totals_that_cannot_be_written_do_not_stop_the_unload(caplog):
    coordinator, stub = _total_coordinator()
    _feed(coordinator, stub, [100.0])

    async def unwritable(_data):
        raise OSError("disk full")

    coordinator._held_totals_store.async_save = unwritable
    with caplog.at_level(logging.ERROR):
        asyncio.run(_async_stop_coordinator(coordinator))

    assert "Could not save the held running totals" in caplog.text


def test_removing_the_entry_deletes_the_held_totals():
    Store.saved[TOTALS_KEY] = {"totals": {"can.can1.j1939.spn250": 500.0}}

    asyncio.run(async_remove_entry(MagicMock(), ConfigEntry(data={CONF_DEVICE_ID: "DEV1"})))

    assert TOTALS_KEY not in Store.saved


def test_a_cancelled_stop_still_takes_the_delayed_save_of_the_totals(caplog):
    """Left pending, it would be written later over the file of the
    coordinator that follows this one."""
    coordinator, stub = _total_coordinator()
    _feed(coordinator, stub, [100.0])

    async def cancelled():
        raise asyncio.CancelledError

    coordinator.async_save_can_catalogue = cancelled
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(_async_stop_coordinator(coordinator))

    assert Store.saved[TOTALS_KEY] == {"totals": {stub.KEY: 100.0}}
    assert coordinator._held_totals_save_pending is False


# ── Numbers that are not usable ─────────────────────────────────────────


def test_an_integer_too_large_for_a_float_is_ignored():
    """JSON can hold one. It is not a reading, and must not stop the payload."""
    coordinator = _build_coordinator(["internal.main.vin", "internal.main.vsys"])

    coordinator._handle_message(_message({"deviceid": "DEV1", "vin": 10**400, "vsys": 12.3}))

    assert coordinator.data == {"internal.main.vsys": 12.3}


def test_a_total_too_large_for_a_float_is_ignored():
    coordinator, stub = _total_coordinator()

    assert _feed(coordinator, stub, [5000.0, 10**400, 5000.5]) == [5000.0, 5000.0, 5000.5]
