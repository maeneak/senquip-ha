"""Conftest providing sys.path setup and HA stubs for standalone test execution."""

import sys
from pathlib import Path
from types import ModuleType
from unittest.mock import MagicMock

import pytest

# Ensure the repo root is on sys.path so `custom_components.senquip` resolves
ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

# The tests in tests_ha/ run in Home Assistant itself. The stubs below would
# replace its modules under them, so the two sets cannot share a run
if hasattr(sys.modules.get("homeassistant"), "__file__"):
    raise RuntimeError(
        "Home Assistant itself is loaded. Run the unit tests on their own: pytest tests"
    )

# ---------------------------------------------------------------------------
# Install minimal HA stubs so our integration modules can be imported
# without a full Home Assistant installation.
# ---------------------------------------------------------------------------

from tests import ha_stubs  # noqa: E402

# Build the module tree that the integration imports from
_ha = ModuleType("homeassistant")
_ha.__path__ = []

# homeassistant.const
_ha_const = ModuleType("homeassistant.const")
for name in (
    "DEGREE", "LIGHT_LUX", "PERCENTAGE", "SIGNAL_STRENGTH_DECIBELS_MILLIWATT",
    "EntityCategory", "UnitOfElectricPotential", "UnitOfSpeed",
    "UnitOfTemperature", "UnitOfTime", "UnitOfPressure", "UnitOfVolume",
    "UnitOfVolumeFlowRate",
):
    setattr(_ha_const, name, getattr(ha_stubs, name))

# homeassistant.core
_ha_core = ModuleType("homeassistant.core")
_ha_core.HomeAssistant = ha_stubs.HomeAssistant
_ha_core.callback = ha_stubs.callback

# homeassistant.components
_ha_components = ModuleType("homeassistant.components")
_ha_components.__path__ = []

# homeassistant.components.mqtt
_ha_mqtt = ModuleType("homeassistant.components.mqtt")
_ha_mqtt.async_subscribe = MagicMock()
_ha_mqtt.async_wait_for_mqtt_client = MagicMock()
_ha_mqtt.valid_subscribe_topic = ha_stubs.valid_subscribe_topic
_ha_mqtt.models = ha_stubs.mqtt_models
_ha_mqtt_models = ModuleType("homeassistant.components.mqtt.models")
_ha_mqtt_models.ReceiveMessage = ha_stubs._MQTTModels.ReceiveMessage

# homeassistant.components.sensor
_ha_sensor = ModuleType("homeassistant.components.sensor")
_ha_sensor.SensorDeviceClass = ha_stubs.SensorDeviceClass
_ha_sensor.SensorStateClass = ha_stubs.SensorStateClass
_ha_sensor.SensorEntity = ha_stubs.SensorEntity

# homeassistant.components.binary_sensor
_ha_binary_sensor = ModuleType("homeassistant.components.binary_sensor")
_ha_binary_sensor.BinarySensorDeviceClass = ha_stubs.BinarySensorDeviceClass
_ha_binary_sensor.BinarySensorEntity = ha_stubs.BinarySensorEntity

# homeassistant.components.event
_ha_event = ModuleType("homeassistant.components.event")
_ha_event.EventEntity = ha_stubs.EventEntity

# homeassistant.config_entries
_ha_config_entries = ModuleType("homeassistant.config_entries")
_ha_config_entries.ConfigEntry = ha_stubs.ConfigEntry
_ha_config_entries.ConfigFlowResult = ha_stubs.ConfigFlowResult
_ha_config_entries.ConfigFlow = ha_stubs.ConfigFlow
_ha_config_entries.OptionsFlow = ha_stubs.OptionsFlow

# homeassistant.data_entry_flow
_ha_flow = ModuleType("homeassistant.data_entry_flow")
_ha_flow.section = ha_stubs.section

# homeassistant.helpers
_ha_helpers = ModuleType("homeassistant.helpers")
_ha_helpers.__path__ = []

_ha_helpers_selector = ModuleType("homeassistant.helpers.selector")
_ha_helpers_selector.SelectOptionDict = ha_stubs.SelectOptionDict
_ha_helpers_selector.SelectSelector = ha_stubs.SelectSelector
_ha_helpers_selector.SelectSelectorConfig = ha_stubs.SelectSelectorConfig
_ha_helpers_selector.SelectSelectorMode = ha_stubs.SelectSelectorMode

_ha_helpers_coordinator = ModuleType("homeassistant.helpers.update_coordinator")
_ha_helpers_coordinator.DataUpdateCoordinator = ha_stubs.DataUpdateCoordinator
_ha_helpers_coordinator.CoordinatorEntity = ha_stubs.CoordinatorEntity

_ha_helpers_device = ModuleType("homeassistant.helpers.device_registry")
_ha_helpers_device.DeviceInfo = ha_stubs.DeviceInfo
_ha_helpers_device.async_get = ha_stubs.device_registry_async_get
_ha_helpers_device.async_entries_for_config_entry = (
    ha_stubs.device_registry_entries_for_config_entry
)

_ha_exceptions = ModuleType("homeassistant.exceptions")
_ha_exceptions.ConfigEntryNotReady = ha_stubs.ConfigEntryNotReady

_ha_helpers_entity_registry = ModuleType("homeassistant.helpers.entity_registry")
_ha_helpers_entity_registry.async_get = ha_stubs.entity_registry_async_get

_ha_helpers_platform = ModuleType("homeassistant.helpers.entity_platform")
_ha_helpers_platform.AddConfigEntryEntitiesCallback = ha_stubs.AddConfigEntryEntitiesCallback


_ha_helpers_storage = ModuleType("homeassistant.helpers.storage")
_ha_helpers_storage.Store = ha_stubs.Store

_ha_helpers_typing = ModuleType("homeassistant.helpers.typing")
_ha_helpers_typing.StateType = ha_stubs.StateType

_ha_helpers_event = ModuleType("homeassistant.helpers.event")
_ha_helpers_event.async_call_later = ha_stubs.async_call_later

_ha_helpers_start = ModuleType("homeassistant.helpers.start")
_ha_helpers_start.async_at_started = ha_stubs.async_at_started

# voluptuous stub
class _VolMarker(str):
    """Schema key that compares and hashes as its name but keeps the default
    and the description (which holds a field's suggested value)."""

    def __new__(cls, key, default=None, description=None, **kw):
        marker = super().__new__(cls, key)
        marker.default = default
        marker.description = description
        return marker


_vol = MagicMock()
_vol.Schema = lambda x: x
_vol.Required = _VolMarker
_vol.Optional = _VolMarker
_vol.Invalid = ha_stubs.Invalid

# Register all modules
sys.modules.update({
    "homeassistant": _ha,
    "homeassistant.const": _ha_const,
    "homeassistant.core": _ha_core,
    "homeassistant.components": _ha_components,
    "homeassistant.components.mqtt": _ha_mqtt,
    "homeassistant.components.mqtt.models": _ha_mqtt_models,
    "homeassistant.components.sensor": _ha_sensor,
    "homeassistant.components.binary_sensor": _ha_binary_sensor,
    "homeassistant.components.event": _ha_event,
    "homeassistant.config_entries": _ha_config_entries,
    "homeassistant.data_entry_flow": _ha_flow,
    "homeassistant.exceptions": _ha_exceptions,
    "homeassistant.helpers": _ha_helpers,
    "homeassistant.helpers.selector": _ha_helpers_selector,
    "homeassistant.helpers.update_coordinator": _ha_helpers_coordinator,
    "homeassistant.helpers.device_registry": _ha_helpers_device,
    "homeassistant.helpers.entity_registry": _ha_helpers_entity_registry,
    "homeassistant.helpers.entity_platform": _ha_helpers_platform,
    "homeassistant.helpers.storage": _ha_helpers_storage,
    "homeassistant.helpers.typing": _ha_helpers_typing,
    "homeassistant.helpers.event": _ha_helpers_event,
    "homeassistant.helpers.start": _ha_helpers_start,
    "voluptuous": _vol,
})


@pytest.fixture(autouse=True)
def _empty_device_registry():
    """Setting up an entry registers its Senquip in the one stub registry."""
    ha_stubs.DEVICE_REGISTRY.clear()
    yield
    ha_stubs.DEVICE_REGISTRY.clear()
