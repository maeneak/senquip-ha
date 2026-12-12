"""The running state of an engine on a CAN port: engine speed above zero."""

from __future__ import annotations

import json

from custom_components.senquip.coordinator import SenquipDataCoordinator
from custom_components.senquip.can_protocols.registry import get_can_protocol
from custom_components.senquip.const import (
    CONF_DEVICE_ID,
    CONF_PORT_CONFIGS,
    CONF_SELECTED_SIGNALS,
    SensorMeta,
)
from tests.ha_stubs import ConfigEntry, _MQTTModels

# EEC1 (PGN 61444) from source address 0. Bytes 4-5 hold the engine speed at
# 0.125 rpm per bit, low byte first
EEC1 = 0x0CF00400
EEC1_1845_RPM = {"id": EEC1, "data": "5FFFC8A83927F4FF"}
EEC1_0_RPM = {"id": EEC1, "data": "5FFFC800002700FF"}
EEC1_SPEED_NOT_AVAILABLE = {"id": EEC1, "data": "5FFFC8FFFF27F4FF"}
# Engine temperature 1 (PGN 65262): carries no engine speed
ET1 = {"id": 0x18FEEE00, "data": "A2FFFFA9FFFF94FA"}

ENGINE_SPEED_KEY = "can.can1.j1939.spn190"


def _j1939():
    protocol = get_can_protocol("j1939")
    decoder, errors = protocol.build_decoder([])
    assert not errors
    return protocol, decoder


def _coordinator(selected: list[str] | None = None) -> SenquipDataCoordinator:
    entry = ConfigEntry(
        data={
            CONF_DEVICE_ID: "DEV1",
            CONF_SELECTED_SIGNALS: selected or [],
            CONF_PORT_CONFIGS: {},
        }
    )
    coordinator = SenquipDataCoordinator(None, entry, {})
    coordinator._can_runtime = {"can1": _j1939()}
    return coordinator


def _send(coordinator: SenquipDataCoordinator, **payload) -> None:
    message = _MQTTModels.ReceiveMessage(
        topic="senquip/DEV1/data", payload=json.dumps({"deviceid": "DEV1", **payload})
    )
    coordinator._handle_message(message)


# ── Reading the speed from frames ────────────────────────────────────────


def test_engine_speed_is_read_from_eec1():
    protocol, decoder = _j1939()
    assert protocol.engine_speed([ET1, EEC1_1845_RPM], decoder) == 1845.0


def test_engine_speed_of_a_stopped_engine_is_zero():
    protocol, decoder = _j1939()
    assert protocol.engine_speed([EEC1_0_RPM], decoder) == 0.0


def test_no_engine_speed_when_the_ecu_reports_it_not_available():
    protocol, decoder = _j1939()
    assert protocol.engine_speed([EEC1_SPEED_NOT_AVAILABLE], decoder) is None


def test_no_engine_speed_without_a_frame_that_carries_it():
    protocol, decoder = _j1939()
    assert protocol.engine_speed([ET1], decoder) is None
    assert protocol.engine_speed([], decoder) is None


def test_highest_speed_wins_when_two_ecus_report_one():
    protocol, decoder = _j1939()
    from_another_ecu = {"id": EEC1 | 0x03, "data": EEC1_0_RPM["data"]}
    assert protocol.engine_speed([from_another_ecu, EEC1_1845_RPM], decoder) == 1845.0


def test_raw_protocol_knows_no_engine_speed():
    protocol = get_can_protocol("nmea2000")
    assert protocol.engine_speed([EEC1_1845_RPM], None) is None


# ── The coordinator's answer ─────────────────────────────────────────────


def test_running_while_the_engine_turns():
    coordinator = _coordinator()
    _send(coordinator, can1=[EEC1_1845_RPM, ET1])
    assert coordinator.is_engine_running("can1") is True


def test_running_does_not_need_the_speed_signal_selected():
    coordinator = _coordinator(selected=[])
    _send(coordinator, can1=[EEC1_1845_RPM])
    assert ENGINE_SPEED_KEY not in coordinator.data
    assert coordinator.is_engine_running("can1") is True


def test_not_running_with_the_ecu_on_and_the_engine_stopped():
    """Ignition on at standstill: the port has data, the engine does not turn."""
    coordinator = _coordinator()
    _send(coordinator, can1=[EEC1_0_RPM, ET1])
    assert coordinator.is_can_port_available("can1") is True
    assert coordinator.is_engine_running("can1") is False


def test_data_without_engine_speed_means_stopped_once_a_speed_was_seen():
    """The engine's ECU has gone quiet while another keeps the bus alive."""
    coordinator = _coordinator()
    _send(coordinator, can1=[EEC1_1845_RPM, ET1])
    _send(coordinator, can1=[ET1])
    assert coordinator.is_can_port_available("can1") is True
    assert coordinator.is_engine_running("can1") is False

    _send(coordinator, can1=[EEC1_1845_RPM, ET1])
    assert coordinator.is_engine_running("can1") is True


def test_speed_not_available_means_stopped_once_a_speed_was_seen():
    coordinator = _coordinator()
    _send(coordinator, can1=[EEC1_1845_RPM])
    _send(coordinator, can1=[EEC1_SPEED_NOT_AVAILABLE, ET1])
    assert coordinator.is_engine_running("can1") is False


def test_j1939_port_that_never_reports_a_speed_runs_while_it_has_data():
    coordinator = _coordinator()
    _send(coordinator, can1=[ET1])
    assert coordinator.is_engine_running("can1") is True


def test_not_running_once_the_port_goes_quiet():
    coordinator = _coordinator()
    _send(coordinator, can1=[EEC1_1845_RPM])
    _send(coordinator, vin=24.0)
    assert coordinator.is_engine_running("can1") is False


def test_port_back_without_a_speed_is_not_running():
    """Running before the gap, back with data but no engine speed: the last
    answer is not kept, and the port is known to report a speed."""
    coordinator = _coordinator()
    _send(coordinator, can1=[EEC1_1845_RPM])
    _send(coordinator, vin=24.0)
    _send(coordinator, can1=[ET1])
    assert coordinator.is_engine_running("can1") is False


def test_senquip_back_online_without_a_speed_is_not_running():
    coordinator = _coordinator()
    _send(coordinator, can1=[EEC1_1845_RPM])
    coordinator._mark_device_offline()
    _send(coordinator, can1=[ET1])
    assert coordinator.is_engine_running("can1") is False


def test_not_running_when_the_senquip_goes_offline():
    coordinator = _coordinator()
    _send(coordinator, can1=[EEC1_1845_RPM])
    coordinator._mark_device_offline()
    assert coordinator.is_engine_running("can1") is False


def test_not_running_before_any_message():
    assert _coordinator().is_engine_running("can1") is False


class _NoSpeedProtocol:
    """A protocol that decodes data but has no notion of engine speed."""

    def decode_runtime(self, _frames, _port_id, _selected, _decoder):
        return {}, [], True

    def reset_runtime_state(self, _decoder):
        pass

    def resolve_signal_meta(self, _signal_key, _decoder):
        return SensorMeta(name="Anything")


def test_port_without_engine_speed_runs_while_it_has_data():
    coordinator = _coordinator()
    coordinator._can_runtime = {"can1": (_NoSpeedProtocol(), None)}
    _send(coordinator, can1=[{"id": 1, "data": "00"}])
    assert coordinator.is_engine_running("can1") is True

    _send(coordinator, vin=24.0)
    assert coordinator.is_engine_running("can1") is False
