"""The Senquip Telemetry integration."""

from __future__ import annotations

import logging
from pathlib import Path
from typing import Any

from homeassistant.components import mqtt
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import ConfigEntryNotReady
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.start import async_at_started
from homeassistant.helpers.storage import Store

from .can_catalogue import CAN_CATALOGUE_STORE_VERSION, can_catalogue_store_key
from .can_profiles.loader import discover_profiles
from .const import (
    CAN_PORTS,
    CAN_PROFILE_DIR,
    CONF_DEVICE_ID,
    CONF_PORT_CONFIGS,
    CONF_SELECTED_SIGNALS,
    CONFIG_ENTRY_VERSION,
    DOMAIN,
    HELD_TOTALS_STORE_VERSION,
    PLATFORMS,
    PLATFORMS_SET_UP_LAST,
    deserialize_port_configs,
    held_totals_store_key,
)
from .coordinator import SenquipConfigEntry, SenquipDataCoordinator
from .device import async_refresh_port_device_names, async_register_base_device
from .fault_history import (
    FAULT_HISTORY_STORE_VERSION,
    fault_history_store_key,
    legacy_fault_history_store_key,
)
from .migrations import (
    UNIQUE_ID_MOVE_STEPS,
    UNIQUE_ID_MOVES_STORE_VERSION,
    apply_unique_id_moves,
    plan_unique_id_moves,
    remap_signal_keys,
    resumable_plan,
    stored_unique_id_moves,
    unique_id_moves_store_key,
    vep1_signal_moves,
)
from .signal_keys import LEGACY_SELECTED_SENSORS_KEY, normalize_selected_signals

_LOGGER = logging.getLogger(__name__)

# hass.data key: entry IDs whose registry unique IDs were changed in this run
# of Home Assistant, so may not be on disk yet
DATA_UNIQUE_IDS_MOVED = f"{DOMAIN}_unique_ids_moved"


async def async_migrate_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Bring a config entry saved by an older version up to date.

    Home Assistant calls this before setup when the entry's version differs
    from the config flow's. An entry from a newer minor version is used as
    it is; one from a newer major version cannot be read.
    """
    if entry.version > CONFIG_ENTRY_VERSION:
        _LOGGER.error(
            "Senquip entry %s was saved by a newer version of the integration", entry.title
        )
        return False
    if entry.minor_version < 2 and not await _async_renumber_vep1_signals(hass, entry):
        return False
    return True


def _unique_id_moves_store(hass: HomeAssistant, device_id: str, minor_version: int) -> Store:
    return Store(
        hass,
        UNIQUE_ID_MOVES_STORE_VERSION,
        unique_id_moves_store_key(device_id, minor_version),
        atomic_writes=True,
    )


async def _async_replace_stored_plan(
    hass: HomeAssistant, device_id: str, minor_version: int, planned: dict[str, Any] | None
) -> bool:
    """Put a step's plan on disk, or with None delete it; False if that failed."""
    store = _unique_id_moves_store(hass, device_id, minor_version)
    try:
        if planned is None:
            await store.async_remove()
        else:
            await store.async_save(planned)
        # Home Assistant logs a write that fails and does not raise, and
        # an older file then stays in place. So read the result back,
        # through a new Store, which reads the file
        on_disk = await _unique_id_moves_store(hass, device_id, minor_version).async_load()
    except Exception:  # noqa: BLE001 - any failure gets the same answer
        _LOGGER.exception("Could not write .storage/%s", store.key)
        return False
    return on_disk == planned


async def _async_renumber_vep1_signals(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Move signals of the old built-in VEP1 table to their J1939-71 SPNs.

    A sensor's unique ID is built from its signal key, so the registry entry
    is renamed with it: the entity keeps its entity ID, and so its history.
    Returns False, with nothing changed, when the plan of the renames cannot
    be read or written (see migrations.py); the migration then runs again at
    the next start.
    """
    device_id = entry.data.get(CONF_DEVICE_ID)
    registry = er.async_get(hass)
    store = _unique_id_moves_store(hass, device_id, 2)
    try:
        stored = await store.async_load()
    except Exception:  # noqa: BLE001 - any unreadable file gets the same answer
        _LOGGER.exception(
            "Senquip %s: could not read .storage/%s, so its sensors were not moved to the "
            "0.11.1 signal numbers. Repair the file and restart Home Assistant. Do not "
            "delete it unless this is the first start on this version: an earlier start "
            "may have renamed sensors already, and starting over would rename them again",
            entry.title,
            store.key,
        )
        return False

    resumed = resumable_plan(stored, entry.entry_id, registry)
    if resumed is not None:
        # An earlier run of this step got its renames into the registry but
        # not the entry. Carry on with its decisions: planning again from the
        # unique IDs would move those sensors a second time
        moves, undecided, plan = resumed
    else:
        available_profiles = await hass.async_add_executor_job(
            discover_profiles, Path(__file__).parent / CAN_PROFILE_DIR
        )
        moves, undecided = vep1_signal_moves(
            deserialize_port_configs(entry.data.get(CONF_PORT_CONFIGS)), available_profiles
        )
        plan = plan_unique_id_moves(registry, device_id, moves)
        planned = None
        if plan:
            planned = {
                "entry_id": entry.entry_id,
                "signal_moves": [list(move) for move in moves],
                "undecided": undecided,
                "moves": plan,
            }
        # With no renames to make, a stored plan is one nothing came of:
        # remove it, or setup would act on it later
        if (planned is not None or stored is not None) and not await _async_replace_stored_plan(
            hass, device_id, 2, planned
        ):
            _LOGGER.error(
                "Senquip %s: could not write .storage/%s, so its sensors were not moved to "
                "the 0.11.1 signal numbers. This is tried again at the next start",
                entry.title,
                store.key,
            )
            return False
    for port in undecided:
        _LOGGER.warning(
            "Senquip %s: Vehicle Electrical Power (PGN 65271) signals on %s were not "
            "renumbered for 0.11.1. If they read wrong, select them again in Configure",
            entry.title,
            port,
        )
    if plan:
        apply_unique_id_moves(registry, plan)
        hass.data.setdefault(DATA_UNIQUE_IDS_MOVED, set()).add(entry.entry_id)

    new_data = dict(entry.data)
    new_data[CONF_SELECTED_SIGNALS] = remap_signal_keys(
        normalize_selected_signals(entry.data), moves
    )
    new_data.pop(LEGACY_SELECTED_SENSORS_KEY, None)
    hass.config_entries.async_update_entry(
        entry, data=new_data, version=CONFIG_ENTRY_VERSION, minor_version=2
    )
    return True


async def _async_finish_unique_id_moves(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Complete or confirm the unique ID moves that migrations planned.

    Runs at every setup. A stored plan with renames missing from the registry
    means an earlier start did not get them written, usually a hard stop:
    they are made again and the plan is kept. A plan with nothing left to do
    is deleted, but not in the run that changed the registry, which may still
    be unwritten. Raises if a plan cannot be read: its renames may be
    missing, and the sensors would then attach to the wrong registry entries.
    """
    if entry.entry_id in hass.data.get(DATA_UNIQUE_IDS_MOVED, ()):
        return
    device_id = entry.data.get(CONF_DEVICE_ID)
    if not device_id:
        return
    registry = er.async_get(hass)
    for minor_version in UNIQUE_ID_MOVE_STEPS:
        store = _unique_id_moves_store(hass, device_id, minor_version)
        stored = await store.async_load()
        if stored is None:
            continue
        changed, pending = apply_unique_id_moves(
            registry, stored_unique_id_moves(stored, entry.entry_id)
        )
        if changed:
            _LOGGER.warning(
                "Senquip %s: completed %d sensor unique ID change(s) of an upgrade that an "
                "earlier start left unfinished",
                entry.title,
                changed,
            )
            hass.data.setdefault(DATA_UNIQUE_IDS_MOVED, set()).add(entry.entry_id)
        if changed or pending:
            # Pending: the registry refused a rename; try again next start
            continue
        try:
            await store.async_remove()
        except Exception:  # noqa: BLE001 - a plan with nothing to do is harmless
            _LOGGER.exception("Could not delete .storage/%s", store.key)


async def async_setup_entry(hass: HomeAssistant, entry: SenquipConfigEntry) -> bool:
    """Set up Senquip Telemetry from a config entry."""
    # Checked before anything is built or loaded, so the retries cost nothing
    # and leave nothing behind. Loading without a subscription left every
    # sensor unavailable until a manual reload
    if not await mqtt.async_wait_for_mqtt_client(hass):
        raise ConfigEntryNotReady("MQTT client not available")

    try:
        await _async_finish_unique_id_moves(hass, entry)
    except Exception as err:  # noqa: BLE001 - any unreadable plan gets the same answer
        # Home Assistant tries the setup again later
        raise ConfigEntryNotReady(
            f"Could not check the sensor unique ID moves planned by an upgrade: {err}"
        ) from err

    normalized_selected = normalize_selected_signals(entry.data)
    legacy_present = LEGACY_SELECTED_SENSORS_KEY in entry.data
    current_selected = entry.data.get(CONF_SELECTED_SIGNALS)
    if legacy_present or current_selected != normalized_selected:
        new_data = dict(entry.data)
        new_data[CONF_SELECTED_SIGNALS] = normalized_selected
        new_data.pop(LEGACY_SELECTED_SENSORS_KEY, None)
        hass.config_entries.async_update_entry(entry, data=new_data)

    available_profiles = await hass.async_add_executor_job(
        discover_profiles, Path(__file__).parent / CAN_PROFILE_DIR
    )
    coordinator = SenquipDataCoordinator(hass, entry, available_profiles)
    await coordinator.async_load_can_catalogue()
    await coordinator.async_load_held_totals()
    await coordinator.async_load_fault_logs()
    try:
        await coordinator.async_subscribe()
        # Once, and before the platforms: a port sub-device can only link to a
        # device the registry already has
        coordinator.base_device_registry_id = async_register_base_device(hass, entry)
        # A port that is switched off has no entity to rename its device
        async_refresh_port_device_names(hass, entry)
        entry.runtime_data = coordinator
        # The coordinator updates its entities in the order they were added.
        # With the event entities added last, a fault is an event when the
        # sensors already show the payload that it came in
        await hass.config_entries.async_forward_entry_setups(
            entry, [name for name in PLATFORMS if name not in PLATFORMS_SET_UP_LAST]
        )
        await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS_SET_UP_LAST)
        # Only now: a fault that is logged with no entity to tell of it would
        # never be an event. And only when Home Assistant has started:
        # automations arm their triggers at the end of its start, so an
        # event that is made before that triggers none of them
        @callback
        def start_fault_logging(_hass: HomeAssistant) -> None:
            coordinator.async_start_fault_logging()

        entry.async_on_unload(async_at_started(hass, start_fault_logging))
    except BaseException:
        # Home Assistant does not unload an entry that failed to set up, so
        # nothing else would stop this coordinator or take it off the entry
        if getattr(entry, "runtime_data", None) is coordinator:
            del entry.runtime_data
        await _async_stop_coordinator(coordinator)
        raise
    return True


async def _async_stop_coordinator(coordinator: SenquipDataCoordinator) -> None:
    """Unsubscribe a coordinator and leave it nothing to write later."""
    await coordinator.async_unsubscribe()
    # Write now: a delayed save left pending would land after the reloaded
    # coordinator's saves, or after the store is deleted on removal
    try:
        await coordinator.async_save_can_catalogue()
    except Exception:  # noqa: BLE001 - stopping must not fail on the history
        _LOGGER.exception("Could not save CAN frame history")
    finally:
        # Also when the write above is cancelled: the delayed save of the
        # held totals must not stay pending either
        try:
            await coordinator.async_save_held_totals()
        except Exception:  # noqa: BLE001 - nor on the held totals
            _LOGGER.exception("Could not save the held running totals")
        finally:
            # Nor those of the fault logs, which log their own failures
            await coordinator.async_save_fault_logs()


async def async_unload_entry(hass: HomeAssistant, entry: SenquipConfigEntry) -> bool:
    """Unload a Senquip config entry."""
    # Stop the coordinator only once the platforms are gone: an entry whose
    # unload failed stays loaded and still needs its data
    coordinator = entry.runtime_data
    # While the entities go, a payload changes no fault log: there would be
    # no event for the change, and the coordinator that follows would not
    # see one
    were_fed = coordinator.async_stop_fault_logging()
    unload_ok = await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
    if unload_ok:
        await _async_stop_coordinator(coordinator)
    elif were_fed:
        # Not if Home Assistant has yet to start: they are fed when it has
        coordinator.async_start_fault_logging()

    return unload_ok


async def async_remove_entry(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Delete what the entry saved: fault logs, CAN frame history, held totals."""
    device_id = entry.data.get(CONF_DEVICE_ID)
    if not device_id:
        return
    await Store(
        hass, CAN_CATALOGUE_STORE_VERSION, can_catalogue_store_key(device_id), atomic_writes=True
    ).async_remove()
    await Store(
        hass, HELD_TOTALS_STORE_VERSION, held_totals_store_key(device_id), atomic_writes=True
    ).async_remove()
    for port_id in CAN_PORTS:
        for key in (
            fault_history_store_key(device_id, port_id),
            legacy_fault_history_store_key(device_id, port_id),
        ):
            await Store(hass, FAULT_HISTORY_STORE_VERSION, key, atomic_writes=True).async_remove()
    for minor_version in UNIQUE_ID_MOVE_STEPS:
        await _unique_id_moves_store(hass, device_id, minor_version).async_remove()
