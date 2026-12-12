"""Minimal Home Assistant stubs for running unit tests without a full HA install.

Only stubs the modules/classes/constants actually imported by the integration code.
"""

from __future__ import annotations

import enum
import json
from dataclasses import dataclass
from types import SimpleNamespace
from typing import Any


# ---------------------------------------------------------------------------
# homeassistant.components.sensor
# ---------------------------------------------------------------------------

class SensorDeviceClass(str, enum.Enum):
    ENUM = "enum"
    VOLTAGE = "voltage"
    TEMPERATURE = "temperature"
    ILLUMINANCE = "illuminance"
    SIGNAL_STRENGTH = "signal_strength"
    DURATION = "duration"
    SPEED = "speed"
    VOLUME = "volume"
    PRESSURE = "pressure"
    CURRENT = "current"
    VOLUME_FLOW_RATE = "volume_flow_rate"


class SensorStateClass(str, enum.Enum):
    MEASUREMENT = "measurement"
    TOTAL_INCREASING = "total_increasing"
    TOTAL = "total"


class SensorEntity:
    _attr_has_entity_name: bool = False
    _attr_should_poll: bool = True
    _attr_unique_id: str | None = None
    _attr_name: str | None = None
    _attr_device_class: SensorDeviceClass | None = None
    _attr_state_class: SensorStateClass | None = None
    _attr_native_unit_of_measurement: str | None = None
    _attr_entity_category: Any = None
    _attr_icon: str | None = None
    _attr_device_info: Any = None

    @property
    def native_value(self):
        return None


# ---------------------------------------------------------------------------
# homeassistant.components.binary_sensor
# ---------------------------------------------------------------------------

class BinarySensorDeviceClass(str, enum.Enum):
    CONNECTIVITY = "connectivity"
    RUNNING = "running"
    BATTERY = "battery"
    MOTION = "motion"


class BinarySensorEntity:
    _attr_has_entity_name: bool = False
    _attr_unique_id: str | None = None
    _attr_name: str | None = None
    _attr_device_class: BinarySensorDeviceClass | None = None
    _attr_entity_category: Any = None
    _attr_device_info: Any = None

    @property
    def is_on(self) -> bool | None:
        return None


# ---------------------------------------------------------------------------
# homeassistant.const
# ---------------------------------------------------------------------------

DEGREE = "°"
LIGHT_LUX = "lx"
PERCENTAGE = "%"
SIGNAL_STRENGTH_DECIBELS_MILLIWATT = "dBm"


class EntityCategory(str, enum.Enum):
    CONFIG = "config"
    DIAGNOSTIC = "diagnostic"


class UnitOfElectricPotential(str, enum.Enum):
    VOLT = "V"
    MILLIVOLT = "mV"


class UnitOfSpeed(str, enum.Enum):
    KILOMETERS_PER_HOUR = "km/h"
    MILES_PER_HOUR = "mph"
    METERS_PER_SECOND = "m/s"


class UnitOfTemperature(str, enum.Enum):
    CELSIUS = "°C"
    FAHRENHEIT = "°F"
    KELVIN = "K"


class UnitOfTime(str, enum.Enum):
    HOURS = "h"
    MINUTES = "min"
    SECONDS = "s"
    MILLISECONDS = "ms"


class UnitOfPressure(str, enum.Enum):
    KPA = "kPa"
    BAR = "bar"
    PSI = "psi"


class UnitOfVolume(str, enum.Enum):
    LITERS = "L"
    GALLONS = "gal"


class UnitOfVolumeFlowRate(str, enum.Enum):
    LITERS_PER_HOUR = "L/h"
    GALLONS_PER_HOUR = "gal/h"


# ---------------------------------------------------------------------------
# homeassistant.helpers
# ---------------------------------------------------------------------------

class DeviceInfo(dict):
    def __init__(self, **kwargs):
        super().__init__(**kwargs)


class DeviceRegistry:
    """Stub device registry; ``devices`` maps device id to a device object.

    ``async_get_or_create`` finds a device that shares an identifier and
    gives it the fields passed, as Home Assistant does; a new one gets the
    next ``device-id-<n>``. An ID is
    never given twice, also after ``clear``. ``tests/conftest.py`` clears the
    registry around every test.
    """

    def __init__(self):
        self.devices = {}
        self._created = 0

    def clear(self):
        self.devices.clear()

    def async_get(self, device_id):
        return self.devices.get(device_id)

    def async_get_or_create(self, *, config_entry_id, identifiers, **fields):
        for device in self.devices.values():
            if getattr(device, "identifiers", set()) & identifiers:
                for name, value in fields.items():
                    setattr(device, name, value)
                return device
        self._created += 1
        device = SimpleNamespace(
            id=f"device-id-{self._created}",
            config_entry_id=config_entry_id,
            identifiers=identifiers,
            name_by_user=None,
            **fields,
        )
        self.devices[device.id] = device
        return device


DEVICE_REGISTRY = DeviceRegistry()


def device_registry_entries_for_config_entry(registry, config_entry_id):
    return [
        device
        for device in registry.devices.values()
        if getattr(device, "config_entry_id", None) == config_entry_id
    ]


def device_registry_async_get(hass):
    return DEVICE_REGISTRY


class EntityRegistry:
    """Stub entity registry; ``entities`` maps entity id to (domain, platform, unique id).

    Like Home Assistant's, each entry also has a permanent ``id`` that
    ``async_get`` accepts in place of the entity id.
    """

    def __init__(self):
        self.entities = {}
        self._ids = {}
        self._next_id = 1

    def clear(self):
        self.entities.clear()
        self._ids.clear()

    def async_get(self, entity_id_or_uuid):
        entity_id = entity_id_or_uuid
        if entity_id not in self.entities:
            entity_id = next(
                (key for key, value in self._ids.items() if value == entity_id_or_uuid), None
            )
            if entity_id not in self.entities:
                return None
        domain, platform, unique_id = self.entities[entity_id]
        if entity_id not in self._ids:
            self._ids[entity_id] = f"registry-id-{self._next_id}"
            self._next_id += 1
        return SimpleNamespace(
            id=self._ids[entity_id],
            entity_id=entity_id,
            domain=domain,
            platform=platform,
            unique_id=unique_id,
        )

    def async_get_entity_id(self, domain, platform, unique_id):
        for entity_id, key in self.entities.items():
            if key == (domain, platform, unique_id):
                return entity_id
        return None

    def async_update_entity(self, entity_id, *, new_unique_id):
        domain, platform, _ = self.entities[entity_id]
        if self.async_get_entity_id(domain, platform, new_unique_id) is not None:
            # Home Assistant refuses a unique id that is already registered
            raise ValueError(f"Unique id '{new_unique_id}' is already in use")
        self.entities[entity_id] = (domain, platform, new_unique_id)


ENTITY_REGISTRY = EntityRegistry()


def entity_registry_async_get(hass):
    return ENTITY_REGISTRY


class AddConfigEntryEntitiesCallback:
    pass


class StateType:
    pass


# ---------------------------------------------------------------------------
# homeassistant.helpers.update_coordinator
# ---------------------------------------------------------------------------

class DataUpdateCoordinator:
    def __init__(self, hass=None, logger=None, *, name=""):
        self.hass = hass
        self.data = None
        self.name = name

    def async_set_updated_data(self, data):
        self.data = data

    def __class_getitem__(cls, item):
        return cls


class CoordinatorEntity:
    def __init__(self, coordinator, *args, **kwargs):
        self.coordinator = coordinator
        self.state_writes = 0

    def __class_getitem__(cls, item):
        return cls

    @property
    def should_poll(self) -> bool:
        """As in Home Assistant: the coordinator says when there is data."""
        return False

    async def async_added_to_hass(self):
        pass

    async def async_will_remove_from_hass(self):
        pass

    def _handle_coordinator_update(self):
        self.async_write_ha_state()

    def async_write_ha_state(self):
        self.state_writes += 1


# ---------------------------------------------------------------------------
# homeassistant.helpers.storage
# ---------------------------------------------------------------------------

class ConfigEntryNotReady(Exception):
    """Stub of homeassistant.exceptions.ConfigEntryNotReady."""


class Store:
    """In-memory stand-in for HA's Store. ``Store.saved`` is shared across instances.

    Like the real one, what is loaded has been through JSON: tuples come back
    as lists, and data that JSON cannot hold fails the save.
    """

    saved: dict[str, Any] = {}

    def __init__(self, hass, version, key, **kwargs):
        self.key = key
        self.version = version
        self.kwargs = kwargs
        self.save_calls = 0
        self._pending = None

    async def async_load(self):
        return Store.saved.get(self.key)

    def async_delay_save(self, data_func, delay=0):
        """Like HA, ``data_func`` is only called when the write happens (``flush``)."""
        self.save_calls += 1
        self.delay = delay
        self._pending = data_func

    def flush(self):
        """Run a pending delayed save, as HA's timer would."""
        if self._pending is not None:
            Store.saved[self.key] = json.loads(json.dumps(self._pending()))
            self._pending = None

    async def async_save(self, data):
        self._pending = None
        Store.saved[self.key] = json.loads(json.dumps(data))

    async def async_remove(self):
        Store.saved.pop(self.key, None)


# ---------------------------------------------------------------------------
# homeassistant.config_entries
# ---------------------------------------------------------------------------

class ConfigEntry:
    def __init__(self, data=None, entry_id="test_entry", version=1, minor_version=1):
        self.data = data or {}
        self.entry_id = entry_id
        self.title = entry_id
        self.version = version
        self.minor_version = minor_version


class _FlowHandler:
    """What both stub flows have of Home Assistant's flow handler."""

    def add_suggested_values_to_schema(self, data_schema, suggested_values):
        """As Home Assistant: a copy of the schema in which every field with
        a suggested value is filled in with it. The stub schema is a dict."""
        filled = {}
        for marker, field in data_schema.items():
            if marker in suggested_values:
                marker = type(marker)(
                    str(marker),
                    default=marker.default,
                    description={"suggested_value": suggested_values[marker]},
                )
            filled[marker] = field
        return filled


class ConfigFlow(_FlowHandler):
    domain: str = ""
    VERSION: int = 1
    MINOR_VERSION: int = 1

    def __init_subclass__(cls, *, domain: str = "", **kwargs):
        super().__init_subclass__(**kwargs)
        cls.domain = domain

    def __init__(self):
        self.hass = None

    def async_show_form(self, **kwargs):
        return kwargs

    def async_show_progress(self, **kwargs):
        return kwargs

    def async_show_progress_done(self, **kwargs):
        return kwargs

    def async_create_entry(self, **kwargs):
        return kwargs

    async def async_set_unique_id(self, unique_id):
        pass

    def _abort_if_unique_id_configured(self):
        pass


class OptionsFlow(_FlowHandler):
    """Stub options flow.

    As in Home Assistant, it is built without its entry: it gets the entry
    ID as ``handler`` and looks the entry up through ``hass.config_entries``.
    """

    handler = None

    def __init__(self):
        self.hass = None

    @property
    def config_entry(self):
        if self.hass is None:
            raise ValueError("The config entry is not available during initialisation")
        return self.hass.config_entries.async_get_known_entry(self.handler)

    def async_show_form(self, **kwargs):
        return kwargs

    def async_show_progress(self, **kwargs):
        return kwargs

    def async_show_progress_done(self, **kwargs):
        return kwargs

    def async_create_entry(self, **kwargs):
        return kwargs


def start_options_flow(flow_class, entry, hass=None, *, read_entry=True):
    """Create an options flow for an entry the way Home Assistant does.

    ``hass`` may be any object; it is given the entry lookup the flow uses.
    The flow then reads the entry as its first step does, so a test can go
    to a later step directly. With ``read_entry=False`` that is left to the
    first step, as in Home Assistant.
    """
    hass = SimpleNamespace() if hass is None else hass
    if not hasattr(hass, "config_entries"):
        hass.config_entries = SimpleNamespace()
    entry_id = getattr(entry, "entry_id", "test_entry")

    def known_entry(wanted):
        assert wanted == entry_id
        return entry

    hass.config_entries.async_get_known_entry = known_entry
    flow = flow_class()
    flow.hass = hass
    flow.handler = entry_id
    if read_entry:
        flow._read_entry()
    return flow


ConfigFlowResult = dict


# ---------------------------------------------------------------------------
# homeassistant.core
# ---------------------------------------------------------------------------

def callback(func):
    """Decorator stub — just returns the function."""
    return func


class HomeAssistant:
    pass


# ---------------------------------------------------------------------------
# homeassistant.data_entry_flow
# ---------------------------------------------------------------------------


class section:  # noqa: N801 - mirrors homeassistant.data_entry_flow.section
    """Collapsible group of form fields."""

    def __init__(self, schema, options=None):
        self.schema = schema
        self.options = options or {}


# ---------------------------------------------------------------------------
# homeassistant.helpers.selector
# ---------------------------------------------------------------------------

class SelectOptionDict(dict):
    def __init__(self, *, value, label):
        super().__init__(value=value, label=label)


class SelectSelectorMode(str, enum.Enum):
    LIST = "list"
    DROPDOWN = "dropdown"


@dataclass
class SelectSelectorConfig:
    options: list = None
    multiple: bool = False
    mode: SelectSelectorMode = SelectSelectorMode.LIST


class SelectSelector:
    def __init__(self, config: SelectSelectorConfig):
        self.config = config


# ---------------------------------------------------------------------------
# homeassistant.components.mqtt
# ---------------------------------------------------------------------------

class _MQTTModels:
    class ReceiveMessage:
        def __init__(self, topic="", payload="", qos=0, retain=False):
            self.topic = topic
            self.payload = payload
            self.qos = qos
            self.retain = retain


mqtt_models = _MQTTModels()


# ---------------------------------------------------------------------------
# homeassistant.helpers.event
# ---------------------------------------------------------------------------

def async_call_later(hass, delay, callback):
    """Stub — returns a cancel callback. Does not actually schedule."""
    def cancel():
        pass
    return cancel
