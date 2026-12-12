"""A payload value that arrives as text, on a sensor Home Assistant takes for a number.

Home Assistant raises ValueError when a sensor with a state class, a unit or a
measuring device class reports a state that is not a number. Seen in a real
core (2024.8.3 and 2026.12.2): a text parameter with no description was given
the default state class, so its sensor stayed unavailable and an error was
logged on every payload. Home Assistant also refuses a state longer than 255
characters.
"""

import pytest

from custom_components.senquip.can_protocols.j1939.protocol import J1939CANProtocol
from custom_components.senquip.const import (
    KNOWN_INTERNAL_SENSORS,
    SensorDeviceClass,
    SensorMeta,
    SensorStateClass,
)
from custom_components.senquip.sensor import SenquipSensorEntity, _resolve_sensor_meta

DEVICE = "DEMOPORT1"
NAME = "Port Senquip Quad"
UNDESCRIBED = "internal.main.note"

TEXT = [
    "Lost link at 05:55",
    "00:1A:2B:3C:4D:5E",
    "N/A",
    "",
    "12 V",
    "1,5",
    "0x1F",
    "nan",
    "inf",
    "-Infinity",
]
NUMBER_TEXT = ["12", "12.5", "-3", " 7 ", "1e3", "1E3", "1_000"]
NUMBERS = [0, 12, -3.5, 1e9]
LONG_TEXT = "Pump 3 tripped. " * 20  # 320 characters
LONG_DIGITS = "9" * 300  # reads as a number, and is longer than a state may be
MAX_STATE = 255


class _Coordinator:
    def __init__(self, data=None):
        self.data = data
        protocol = J1939CANProtocol()
        decoder, _errors = protocol.build_decoder([])
        self._runtime = (protocol, decoder)

    def get_can_runtime(self, port_id):
        return self._runtime

    def is_device_online(self):
        return True

    def is_can_port_available(self, port_id):
        return True


def _sensor(key, value=None, meta=None):
    coordinator = _Coordinator(None if value is None else {key: value})
    if meta is None:
        meta = _resolve_sensor_meta(key, coordinator)
    return SenquipSensorEntity(coordinator, key, meta, DEVICE, NAME)


def _refused_by_home_assistant(entity) -> bool:
    """Home Assistant's check in SensorEntity.state, for the traits these sensors use."""
    value = entity.native_value
    if value is None:
        return False
    if isinstance(value, str) and len(value) > MAX_STATE:
        return True
    expects_number = (
        entity.state_class is not None
        or entity._attr_native_unit_of_measurement is not None
        or entity._attr_device_class not in (None, SensorDeviceClass.ENUM)
    )
    if not expects_number or isinstance(value, (int, float)):
        return False
    try:
        if "." not in value and "e" not in value:
            try:
                int(value)
            except ValueError:
                float(value)
        else:
            float(value)
    except ValueError:
        return True
    return False


def test_the_check_refuses_what_home_assistant_refuses():
    """The stand-in for Home Assistant's check is not blind."""

    class _Old(SenquipSensorEntity):
        state_class = SensorStateClass.MEASUREMENT

        @property
        def native_value(self):
            return self.coordinator.data.get(self._sensor_key)

    coordinator = _Coordinator({UNDESCRIBED: "Lost link at 05:55"})
    entity = _Old(coordinator, UNDESCRIBED, SensorMeta(name="Note"), DEVICE, NAME)
    assert _refused_by_home_assistant(entity)
    coordinator.data = {UNDESCRIBED: "12.5"}
    assert not _refused_by_home_assistant(entity)


class TestValueWithNoDescription:
    @pytest.mark.parametrize("text", TEXT)
    def test_text_is_shown_as_text(self, text):
        entity = _sensor(UNDESCRIBED, text)
        assert entity.native_value == text
        assert entity.state_class is None
        assert not _refused_by_home_assistant(entity)

    @pytest.mark.parametrize("number", NUMBERS + NUMBER_TEXT)
    def test_a_number_keeps_its_state_class(self, number):
        entity = _sensor(UNDESCRIBED, number)
        assert entity.native_value == number
        assert entity.state_class == SensorStateClass.MEASUREMENT
        assert not _refused_by_home_assistant(entity)

    def test_a_number_after_text_makes_it_a_number_sensor(self):
        entity = _sensor(UNDESCRIBED, "starting")
        assert entity.state_class is None
        entity.coordinator.data = {UNDESCRIBED: 4.2}
        assert entity.state_class == SensorStateClass.MEASUREMENT
        assert entity.native_value == 4.2

    @pytest.mark.parametrize("number", NUMBERS + NUMBER_TEXT)
    @pytest.mark.parametrize("text", TEXT + [LONG_TEXT, LONG_DIGITS])
    def test_text_after_a_number_is_a_gap_in_the_readings(self, number, text):
        """A value that is sometimes "N/A": the sensor stays a number sensor."""
        entity = _sensor(UNDESCRIBED, number)
        assert entity.state_class == SensorStateClass.MEASUREMENT
        entity.coordinator.data = {UNDESCRIBED: text}
        assert entity.state_class == SensorStateClass.MEASUREMENT
        assert entity.native_value is None
        assert not _refused_by_home_assistant(entity)

    @pytest.mark.parametrize("data", [{}, {"internal.main.other": 4.2}])
    def test_text_after_data_without_the_value_is_still_text(self, data):
        """A first payload that does not carry the parameter settles nothing."""
        entity = _sensor(UNDESCRIBED)
        entity.coordinator.data = data
        assert entity.native_value is None
        assert entity.state_class == SensorStateClass.MEASUREMENT
        entity.coordinator.data = {UNDESCRIBED: "starting"}
        assert entity.native_value == "starting"
        assert entity.state_class is None

    @pytest.mark.parametrize("read_first", ["state_class", "native_value"])
    def test_a_number_is_noticed_whichever_is_read_first(self, read_first):
        entity = _sensor(UNDESCRIBED, 4.2)
        getattr(entity, read_first)
        entity.coordinator.data = {UNDESCRIBED: "stopped"}
        assert entity.state_class == SensorStateClass.MEASUREMENT
        assert entity.native_value is None

    def test_the_state_class_changes_at_most_twice(self):
        """Home Assistant stores it with the entity, and warns when it changes often."""
        entity = _sensor(UNDESCRIBED)
        seen = [entity.state_class]
        for value in ["starting", "idle", 4.2, "N/A", 4.3, "stopped", None, "N/A", 4.4] * 5:
            entity.coordinator.data = {} if value is None else {UNDESCRIBED: value}
            entity.native_value
            if entity.state_class != seen[-1]:
                seen.append(entity.state_class)
        assert seen == [SensorStateClass.MEASUREMENT, None, SensorStateClass.MEASUREMENT]

    def test_long_text_is_cut_to_what_a_state_may_hold(self):
        entity = _sensor(UNDESCRIBED, LONG_TEXT)
        assert entity.native_value == LONG_TEXT[:252] + "..."
        assert len(entity.native_value) == MAX_STATE
        assert entity.state_class is None

    def test_text_of_the_longest_length_is_not_cut(self):
        text = "x" * MAX_STATE
        assert _sensor(UNDESCRIBED, text).native_value == text

    def test_digits_too_long_for_a_state_are_text(self):
        entity = _sensor(UNDESCRIBED, LONG_DIGITS)
        assert entity.native_value == LONG_DIGITS[:252] + "..."
        assert entity.state_class is None
        assert not _refused_by_home_assistant(entity)

    @pytest.mark.parametrize("data", [None, {}, {"internal.main.other": "text"}])
    def test_no_value_keeps_the_state_class(self, data):
        entity = _sensor(UNDESCRIBED)
        entity.coordinator.data = data
        assert entity.native_value is None
        assert entity.state_class == SensorStateClass.MEASUREMENT


class TestSensorThatIsAlwaysANumber:
    @pytest.mark.parametrize("text", TEXT)
    def test_text_on_a_sensor_with_a_unit_is_unknown(self, text):
        entity = _sensor("internal.main.vin", text)
        assert entity.native_value is None
        assert entity.state_class == SensorStateClass.MEASUREMENT
        assert not _refused_by_home_assistant(entity)

    @pytest.mark.parametrize("text", TEXT)
    def test_text_on_a_sensor_with_a_measuring_device_class_is_unknown(self, text):
        meta = SensorMeta(name="Supply", device_class=SensorDeviceClass.VOLTAGE, state_class=None)
        entity = _sensor("internal.main.supply", text, meta)
        assert entity.native_value is None
        assert entity.state_class is None
        assert not _refused_by_home_assistant(entity)

    @pytest.mark.parametrize("number", NUMBERS + NUMBER_TEXT)
    def test_a_number_is_passed_on(self, number):
        entity = _sensor("internal.main.vin", number)
        assert entity.native_value == number
        assert entity.state_class == SensorStateClass.MEASUREMENT

    def test_digits_too_long_for_a_state_are_unknown(self):
        entity = _sensor("internal.main.vin", LONG_DIGITS)
        assert entity.native_value is None
        assert not _refused_by_home_assistant(entity)

    def test_a_decoded_can_signal_keeps_its_description(self):
        entity = _sensor("can.can1.j1939.spn247", 1234.5)
        assert entity.native_value == 1234.5
        assert entity.state_class == SensorStateClass.TOTAL_INCREASING
        entity.coordinator.data = {"can.can1.j1939.spn247": "not a number"}
        assert entity.native_value is None
        assert entity.state_class == SensorStateClass.TOTAL_INCREASING


class TestSensorThatIsText:
    @pytest.mark.parametrize("key", ["internal.main.wifi_ip", "internal.main.state", "event.main.last"])
    @pytest.mark.parametrize("value", TEXT + NUMBER_TEXT + NUMBERS)
    def test_every_value_is_passed_on(self, key, value):
        entity = _sensor(key, value)
        assert entity.native_value == value
        assert entity.state_class is None

    def test_a_named_state_is_passed_on(self):
        meta = SensorMeta(
            name="Gearbox Status",
            device_class=SensorDeviceClass.ENUM,
            state_class=None,
            options=["Forward", "Neutral", "Reverse"],
        )
        entity = _sensor("can.can2.j1939.spn800005", "Forward", meta)
        assert entity.native_value == "Forward"
        assert entity.state_class is None
        assert not _refused_by_home_assistant(entity)

    def test_raw_can_data_is_passed_on(self):
        entity = _sensor("can.can1.j1939.raw.65308", "12E45678FFFFFFFF")
        assert entity.native_value == "12E45678FFFFFFFF"
        assert entity.state_class is None

    @pytest.mark.parametrize(
        "key, number_like, text",
        [
            ("can.can1.j1939.raw.65308", "1234567812345678", "FFFFFFFFFFFFFFFF"),
            ("event.main.last", "12", "Engine started"),
            ("internal.main.state", 3, "sleeping"),
            ("internal.main.wifi_ip", "10", "192.168.1.20"),
        ],
    )
    def test_text_that_reads_as_a_number_does_not_make_it_a_number_sensor(
        self, key, number_like, text
    ):
        """CAN data made of digits only, or an event message that is a number."""
        entity = _sensor(key, number_like)
        assert entity.native_value == number_like
        assert entity.state_class is None
        entity.coordinator.data = {key: text}
        assert entity.native_value == text
        assert entity.state_class is None

    @pytest.mark.parametrize("key", ["event.main.last", "internal.main.state"])
    def test_long_text_is_cut(self, key):
        entity = _sensor(key, LONG_TEXT)
        assert entity.native_value == LONG_TEXT[:252] + "..."
        assert not _refused_by_home_assistant(entity)


EVERY_VALUE = TEXT + NUMBER_TEXT + NUMBERS + [LONG_TEXT, LONG_DIGITS]


@pytest.mark.parametrize("key", [*KNOWN_INTERNAL_SENSORS, "note", "cp1"])
@pytest.mark.parametrize("value", EVERY_VALUE)
def test_no_such_value_is_refused(key, value):
    """Text, numbers and long text on every known parameter and on unknown ones."""
    entity = _sensor(f"internal.main.{key}", value)
    assert not _refused_by_home_assistant(entity)


@pytest.mark.parametrize("key", ["vin", "motion", "state", "note"])
@pytest.mark.parametrize("first", EVERY_VALUE)
@pytest.mark.parametrize("second", EVERY_VALUE)
def test_no_value_is_refused_after_another(key, first, second):
    signal = f"internal.main.{key}"
    entity = _sensor(signal, first)
    assert not _refused_by_home_assistant(entity)
    entity.coordinator.data = {signal: second}
    assert not _refused_by_home_assistant(entity)
