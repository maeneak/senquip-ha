"""The Senquip Telemetry integration."""

from __future__ import annotations

import json
import logging
import math
import statistics
import time
from collections import deque
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from homeassistant.components import mqtt
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import ConfigEntryNotReady
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.event import async_call_later
from homeassistant.helpers.storage import Store
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator

from .can_catalogue import (
    CAN_CATALOGUE_SAVE_DELAY,
    CAN_CATALOGUE_STORE_VERSION,
    PRUNE_INTERVAL,
    CANFrameCatalogue,
    can_catalogue_store_key,
    payload_time,
)
from .can_profiles.loader import CANProfile, discover_profiles
from .can_protocols.registry import get_can_protocol
from .const import (
    CAN_PORTS,
    CAN_PROFILE_DIR,
    CAN_PROTOCOL_J1939,
    CONF_DEVICE_ID,
    CONF_MQTT_TOPIC,
    CONF_PORT_CONFIGS,
    CONF_SELECTED_SIGNALS,
    CONFIG_ENTRY_VERSION,
    DEVICE_TIMEOUT,
    DEVICE_TIMEOUT_INTERVALS,
    DEVICE_TIMEOUT_SETTLED_SAMPLES,
    DEVICE_TIMEOUT_UNSETTLED_MAX,
    DOMAIN,
    HELD_TOTAL_RISES,
    KNOWN_INTERNAL_SENSORS,
    PAYLOAD_CLOCK_BEHIND,
    PAYLOAD_CLOCK_RESET,
    PLATFORMS,
    PUBLISH_INTERVAL_SAMPLES,
    TOTAL_INCREASING_REGRESSION_TOLERANCE,
    SensorStateClass,
    deserialize_port_configs,
)
from .device import async_register_base_device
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
from .payloads import can_frames, own_payload, payload_ts
from .signal_keys import LEGACY_SELECTED_SENSORS_KEY, normalize_selected_signals

_LOGGER = logging.getLogger(__name__)

# hass.data key: entry IDs whose registry unique IDs were changed in this run
# of Home Assistant, so may not be on disk yet
DATA_UNIQUE_IDS_MOVED = f"{DOMAIN}_unique_ids_moved"

# A loaded entry carries its coordinator as `runtime_data`. Home Assistant
# removes it when the entry is unloaded
type SenquipConfigEntry = ConfigEntry[SenquipDataCoordinator]


class SenquipDataCoordinator(DataUpdateCoordinator[dict[str, Any]]):
    """Coordinate MQTT data for a single Senquip device."""

    def __init__(
        self,
        hass: HomeAssistant,
        entry: ConfigEntry,
        available_profiles: dict[str, CANProfile],
    ) -> None:
        super().__init__(
            hass,
            _LOGGER,
            name=f"Senquip {entry.data[CONF_DEVICE_ID]}",
        )
        self._entry = entry
        self._device_id: str = entry.data[CONF_DEVICE_ID]
        self._selected: set[str] = set(entry.data[CONF_SELECTED_SIGNALS])
        self._port_configs = deserialize_port_configs(entry.data.get(CONF_PORT_CONFIGS))
        self._available_profiles = available_profiles
        # Device registry ID of the Senquip itself, which the port sub-devices
        # link to. Set by async_setup_entry before it loads the platforms;
        # None if the registry refused the device
        self.base_device_registry_id: str | None = None

        self._can_runtime: dict[str, tuple[Any, Any]] = {}
        self._can_port_available: dict[str, bool] = {}
        self._profile_errors: dict[str, list[str]] = {}
        self._state_class_cache: dict[str, SensorStateClass | None] = {}
        for port in CAN_PORTS:
            config = self._port_configs.get(port)
            if config is None or not config.active or config.protocol is None:
                continue
            protocol = get_can_protocol(config.protocol)
            if protocol is None:
                _LOGGER.warning("Unsupported protocol %s on %s", config.protocol, port)
                continue
            selected_profiles = []
            for profile_name in config.profiles:
                profile = self._available_profiles.get(profile_name)
                if profile is None:
                    continue
                if profile.base_protocol != config.protocol:
                    continue
                selected_profiles.append(profile)
            decoder, errors = protocol.build_decoder(selected_profiles)
            if errors:
                self._profile_errors[port] = errors
                for err_msg in errors:
                    _LOGGER.error("Port %s: %s", port, err_msg)
            self._can_runtime[port] = (protocol, decoder)

        self._unsubscribe: Any = None
        self._device_online: bool = False
        self._offline_timer: Any = None
        # Seconds between recent payloads, which size the offline timeout
        self._publish_intervals: deque[float] = deque(maxlen=PUBLISH_INTERVAL_SAMPLES)
        self._last_payload_ts: float | None = None
        self._last_payload_received: float | None = None
        self._payloads_behind = 0
        # Device IDs of other Senquips seen on this topic, each logged once
        self._foreign_device_ids: set[str] = set()
        # Last accepted value of each running total. Kept while its port is
        # unavailable, so a slightly lower reading after an ECU restart is
        # still recognised as a regression
        self._held_totals: dict[str, Any] = {}
        # Running totals reading below the held one: the reading, and how
        # many times it has risen since the hold began
        self._lower_totals: dict[str, tuple[float, int]] = {}
        # CAN ports that report an engine speed: whether it is above zero
        self._engine_turning: dict[str, bool] = {}
        # CAN ports that have reported an engine speed since start-up
        self._engine_speed_seen: set[str] = set()
        self.diagnostics: dict[str, Any] = {}
        self._dm1_reports: dict[str, list[dict[str, Any]]] = {}

        # Raw CAN frames seen on every port (active or not), so the options
        # flow can offer CAN signals while the engines are off
        self.can_catalogue = CANFrameCatalogue()
        self._catalogue_store: Store = Store(
            hass,
            CAN_CATALOGUE_STORE_VERSION,
            can_catalogue_store_key(self._device_id),
            atomic_writes=True,
        )
        self._catalogue_save_pending = False
        self._catalogue_pruned_at: datetime | None = None

    async def async_load_can_catalogue(self) -> None:
        """Load recorded CAN frames. A failure starts an empty catalogue."""
        try:
            stored = await self._catalogue_store.async_load()
        except Exception:  # noqa: BLE001 - never block setup on the history
            _LOGGER.exception("Could not load CAN frame history for %s", self._device_id)
            stored = None
        self.can_catalogue = CANFrameCatalogue.from_dict(stored)
        self.prune_can_catalogue()

    def prune_can_catalogue(self, now: datetime | None = None) -> None:
        """Drop frames past their age limit, saving later if any were."""
        now = now or datetime.now(timezone.utc)
        self._catalogue_pruned_at = now
        if self.can_catalogue.prune(now):
            self._schedule_catalogue_save()

    async def async_save_can_catalogue(self) -> None:
        """Write recorded CAN frames now, replacing any pending delayed save."""
        self._catalogue_save_pending = False
        await self._catalogue_store.async_save(self.can_catalogue.as_dict())

    async def async_clear_can_catalogue(self) -> None:
        """Forget recorded CAN frames and save at once."""
        self.can_catalogue.clear()
        await self.async_save_can_catalogue()

    def _schedule_catalogue_save(self) -> None:
        # HA restarts a delayed save's timer on every call, so a steady stream
        # of changes would postpone the write indefinitely. Schedule once and
        # let the write (which calls _catalogue_data) allow the next one.
        if self._catalogue_save_pending:
            return
        self._catalogue_save_pending = True
        self._catalogue_store.async_delay_save(self._catalogue_data, CAN_CATALOGUE_SAVE_DELAY)

    def _catalogue_data(self) -> dict[str, Any]:
        self._catalogue_save_pending = False
        return self.can_catalogue.as_dict()

    def _record_can_frames(self, payload: dict[str, Any]) -> None:
        """Add a payload's CAN frames to the catalogue. Never raises."""
        try:
            now = datetime.now(timezone.utc)
            seen_at = payload_time(payload, now)
            changed = False
            for port_id in CAN_PORTS:
                frames = payload.get(port_id)
                if isinstance(frames, list) and self.can_catalogue.record(port_id, frames, seen_at):
                    changed = True
            if changed:
                self._schedule_catalogue_save()
            if self._catalogue_pruned_at is None or now - self._catalogue_pruned_at >= PRUNE_INTERVAL:
                self.prune_can_catalogue(now)
        except Exception:  # noqa: BLE001 - recording must not stop sensor updates
            _LOGGER.exception("Could not record CAN frames for %s", self._device_id)

    def describe_undecoded_can(self, port_id: str) -> dict[str, Any] | None:
        """Report recorded data on a port that the decoder does not interpret.

        Uses the port's running decoder, or for a port that is not set up, a
        decoder built from its remembered protocol and profiles (J1939 when
        it has none). Returns None without recorded frames or a report.
        """
        frames = self.can_catalogue.frames_for(port_id)
        if not frames:
            return None
        runtime = self._can_runtime.get(port_id)
        if runtime is not None:
            protocol, decoder = runtime
        else:
            config = self._port_configs.get(port_id)
            protocol_id = (config.protocol if config else None) or CAN_PROTOCOL_J1939
            protocol = get_can_protocol(protocol_id)
            if protocol is None:
                return None
            profiles = [
                profile
                for name in (config.profiles if config else ())
                if (profile := self._available_profiles.get(name)) is not None
                and profile.base_protocol == protocol_id
            ]
            decoder, _ = protocol.build_decoder(profiles)
        describe = getattr(protocol, "describe_undecoded", None)
        if describe is None:
            return None
        report = describe(frames, self.can_catalogue.last_seen(port_id), decoder)
        if report is None:
            return None
        return {"protocol": protocol.protocol_id, "port_set_up": runtime is not None, **report}

    def get_can_runtime(self, port_id: str) -> tuple[Any, Any] | None:
        """Return protocol/decoder tuple for a CAN port if available."""
        return self._can_runtime.get(port_id)

    def get_port_profile_names(self, port_id: str) -> list[str]:
        """Return the profile file names configured for a port."""
        config = self._port_configs.get(port_id)
        return list(config.profiles) if config is not None else []

    def get_dm1_reports(self, port_id: str) -> list[dict[str, Any]]:
        """Return the DM1 frames decoded on a port in the latest payload.

        Each report carries ``source_address`` plus the decoded DM1 fields.
        Populated regardless of which DM1 signals are selected.
        """
        return self._dm1_reports.get(port_id, [])

    def is_device_online(self) -> bool:
        """Return whether the device is online (receiving MQTT messages)."""
        return self._device_online

    def is_can_port_available(self, port_id: str) -> bool:
        """Return whether a CAN port is producing valid data."""
        return self._can_port_available.get(port_id, True)

    def is_engine_running(self, port_id: str) -> bool:
        """Return whether the engine on a CAN port is turning.

        A port that has never reported an engine speed counts as running
        while it has data, since there is nothing better to go on.
        """
        if not self._device_online or not self.is_can_port_available(port_id):
            return False
        return self._engine_turning.get(port_id, True)

    def _offline_timeout(self) -> float:
        """Seconds of silence after which the Senquip is shown offline.

        Three of its publish intervals, never less than DEVICE_TIMEOUT. Until
        enough intervals are measured to tell an outage from the publish
        interval, the shortest one is used and the timeout is capped: the
        first interval after a restart can be the outage that the restart
        ended.
        """
        intervals = self._publish_intervals
        if not intervals:
            return DEVICE_TIMEOUT
        if len(intervals) < DEVICE_TIMEOUT_SETTLED_SAMPLES:
            return min(
                max(DEVICE_TIMEOUT, DEVICE_TIMEOUT_INTERVALS * min(intervals)),
                DEVICE_TIMEOUT_UNSETTLED_MAX,
            )
        return max(DEVICE_TIMEOUT, DEVICE_TIMEOUT_INTERVALS * statistics.median(intervals))

    def _note_payload_time(self, payload: dict[str, Any]) -> None:
        """Record the time since the previous payload.

        Uses the payloads' own ``ts`` when both carry one, so a backlog sent
        in a burst still shows the real interval; otherwise the arrival time.
        A payload older than the previous one (an old message delivered
        again) adds no interval and does not move the reference back. One
        that is more than PAYLOAD_CLOCK_RESET older, or the
        PAYLOAD_CLOCK_BEHIND-th in a row, does: the Senquip's clock was set
        back, and no interval could be measured until it caught up.
        """
        received = time.monotonic()
        ts = payload_ts(payload)
        last_ts = self._last_payload_ts
        if ts is not None and last_ts is not None:
            interval = ts - last_ts
        elif self._last_payload_received is not None:
            interval = received - self._last_payload_received
        else:
            interval = 0.0
        if interval > 0:
            self._publish_intervals.append(interval)
        behind = ts is not None and last_ts is not None and ts < last_ts
        if behind:
            self._payloads_behind += 1
        if (
            not behind
            or last_ts - ts > PAYLOAD_CLOCK_RESET
            or self._payloads_behind >= PAYLOAD_CLOCK_BEHIND
        ):
            self._last_payload_ts = ts
            self._payloads_behind = 0
        self._last_payload_received = received

    def _own_payload(self, message: Any) -> dict[str, Any] | None:
        """Return this device's payload from a message, or None.

        See ``own_payload``. Data from another Senquip is ignored, with one
        warning for each device ID.
        """
        payload, other_id = own_payload(message, self._device_id)
        if other_id is not None and other_id not in self._foreign_device_ids:
            self._foreign_device_ids.add(other_id)
            _LOGGER.warning(
                "Ignoring data from Senquip %s on the topic set up for %s. "
                "Give each Senquip a topic of its own; if this one replaces "
                "%s, remove that device and add the new one",
                other_id,
                self._device_id,
                self._device_id,
            )
        return payload

    async def async_subscribe(self) -> None:
        """Subscribe to the device's MQTT topic.

        The caller has waited for the MQTT client (see async_setup_entry).
        """
        self._unsubscribe = await mqtt.async_subscribe(
            self.hass,
            self._entry.data[CONF_MQTT_TOPIC],
            self._handle_message,
            qos=0,
        )
        _LOGGER.debug(
            "Subscribed to %s for device %s",
            self._entry.data[CONF_MQTT_TOPIC],
            self._device_id,
        )

    async def async_unsubscribe(self) -> None:
        """Unsubscribe from MQTT."""
        if self._offline_timer is not None:
            self._offline_timer()
            self._offline_timer = None
        if self._unsubscribe:
            self._unsubscribe()
            self._unsubscribe = None

    @callback
    def _mark_device_offline(self, _now: Any = None) -> None:
        """Mark device as offline after timeout with no MQTT messages."""
        self._device_online = False
        self._offline_timer = None
        for port_id in self._can_port_available:
            self._can_port_available[port_id] = False
        self._engine_turning.clear()
        for protocol, decoder in self._can_runtime.values():
            protocol.reset_runtime_state(decoder)
        # Push an update so binary sensors refresh
        if self.data is not None:
            self.async_set_updated_data(self.data)

    @callback
    def _handle_message(self, msg: mqtt.models.ReceiveMessage) -> None:
        """Process an incoming MQTT message."""
        try:
            payload = json.loads(msg.payload)
        except (json.JSONDecodeError, ValueError):
            _LOGGER.warning("Invalid JSON on topic %s", msg.topic)
            return

        payload = self._own_payload(payload)
        if payload is None:
            return

        # Reset watchdog timer
        self._device_online = True
        self._note_payload_time(payload)
        if self._offline_timer is not None:
            self._offline_timer()
        self._offline_timer = async_call_later(
            self.hass, self._offline_timeout(), self._mark_device_offline
        )

        self._record_can_frames(payload)
        data = self._parse_payload(payload)
        current_data: dict[str, Any] = {}
        if isinstance(self.data, dict):
            current_data = self.data

        updates = self._sanitize_updates(data, current_data)

        merged_data = dict(current_data)
        merged_data.update(updates)

        # Remove stale CAN values for ports that are now unavailable
        for port_id, available in self._can_port_available.items():
            if not available:
                prefix = f"can.{port_id}."
                for sig_key in list(merged_data):
                    if sig_key.startswith(prefix):
                        del merged_data[sig_key]

        self.async_set_updated_data(merged_data)

    @staticmethod
    def _is_valid_state_value(value: Any) -> bool:
        """Return whether a parsed value can be published as sensor state."""
        if value is None:
            return False
        if isinstance(value, float) and not math.isfinite(value):
            return False
        return isinstance(value, (str, int, float, bool))

    @staticmethod
    def _is_numeric_state_value(value: Any) -> bool:
        """Return whether a state value can be compared numerically."""
        if isinstance(value, bool):
            return False
        if isinstance(value, (int, float)):
            return math.isfinite(float(value))
        return False

    def _resolve_state_class(self, signal_key: str) -> SensorStateClass | None:
        """Resolve and cache the state class for a signal key."""
        if signal_key in self._state_class_cache:
            return self._state_class_cache[signal_key]

        state_class: SensorStateClass | None = None

        if signal_key.startswith("internal.main."):
            json_key = signal_key.removeprefix("internal.main.")
            meta = KNOWN_INTERNAL_SENSORS.get(json_key)
            if meta is not None:
                state_class = meta.state_class
        elif signal_key.startswith("can."):
            parts = signal_key.split(".")
            if len(parts) >= 4:
                port_id = parts[1]
                runtime = self._can_runtime.get(port_id)
                if runtime is not None:
                    protocol, decoder = runtime
                    meta = protocol.resolve_signal_meta(signal_key, decoder)
                    state_class = meta.state_class

        self._state_class_cache[signal_key] = state_class
        return state_class

    def _is_erroneous_total_increasing_regression(
        self,
        signal_key: str,
        old_value: Any,
        new_value: Any,
    ) -> bool:
        """Return whether a small regression should be ignored for total_increasing."""
        if self._resolve_state_class(signal_key) != SensorStateClass.TOTAL_INCREASING:
            return False
        if not self._is_numeric_state_value(old_value):
            return False
        if not self._is_numeric_state_value(new_value):
            return False

        previous = float(old_value)
        current = float(new_value)
        if current >= previous:
            return False

        # Mirror HA meter-cycle tolerance: treat small drops as noisy regressions.
        if previous > 0 and current >= previous * TOTAL_INCREASING_REGRESSION_TOLERANCE:
            _LOGGER.debug(
                "Ignoring small regression for total_increasing sensor %s: %s -> %s",
                signal_key,
                old_value,
                new_value,
            )
            return True
        return False

    def _sanitize_updates(
        self,
        updates: dict[str, Any],
        current_data: dict[str, Any],
    ) -> dict[str, Any]:
        """Filter invalid values from a partial payload update."""
        sanitized: dict[str, Any] = {}
        for key, value in updates.items():
            if not self._is_valid_state_value(value):
                continue
            if self._resolve_state_class(key) == SensorStateClass.TOTAL_INCREASING:
                # The held total outlives current_data, which loses a port's
                # values while the port is unavailable
                held = self._held_totals.get(key, current_data.get(key))
                if self._is_erroneous_total_increasing_regression(
                    key, held, value
                ) and not self._lower_total_is_real(key, held, value):
                    # Publish the held total: the key may be gone from the data
                    sanitized[key] = held
                    continue
                self._held_totals[key] = value
                self._lower_totals.pop(key, None)
            sanitized[key] = value
        return sanitized

    def _lower_total_is_real(self, key: str, held: Any, value: Any) -> bool:
        """Return whether a total reading below the held one should replace it.

        A reading slightly below the held total is normally an ECU that lost
        its last few counts over a restart, and passes the held total within
        a few counts. One that keeps counting without reaching it is a
        different count, such as a replaced or corrected ECU: holding on
        would leave the sensor at a figure the engine no longer reports.
        """
        reading = float(value)
        previous, rises = self._lower_totals.get(key, (reading, 0))
        if reading > previous:
            rises += 1
        elif reading < previous:
            rises = 0
        if rises < HELD_TOTAL_RISES:
            self._lower_totals[key] = (reading, rises)
            return False
        _LOGGER.warning(
            "%s reads %s and has kept counting below the %s it read before. "
            "Taking the lower figure as the real count",
            key,
            value,
            held,
        )
        return True

    def _note_engine_speed(
        self, port_id: str, protocol: Any, frames: list[dict[str, Any]], decoder: Any
    ) -> None:
        """Record whether a port's engine is turning.

        On a port that has reported an engine speed before, data without one
        means the engine's ECU has gone quiet while something else on the bus
        is still sending: not running. A port that never reports a speed is
        left alone.
        """
        read_speed = getattr(protocol, "engine_speed", None)
        speed = read_speed(frames, decoder) if callable(read_speed) else None
        if speed is not None:
            self._engine_speed_seen.add(port_id)
            self._engine_turning[port_id] = speed > 0
        elif port_id in self._engine_speed_seen:
            self._engine_turning[port_id] = False

    def _parse_payload(self, payload: dict[str, Any]) -> dict[str, Any]:
        """Parse raw JSON into a flat {signal_key: value} dict."""
        data: dict[str, Any] = {}
        diag: dict[str, Any] = {}
        dm1_reports: dict[str, list[dict[str, Any]]] = {}

        for key, value in payload.items():
            if key in ("deviceid", "ts", "time"):
                continue

            if key in CAN_PORTS and isinstance(value, list):
                runtime = self._can_runtime.get(key)
                if runtime is None:
                    continue
                protocol, decoder = runtime
                frames = can_frames(value)
                port_values, port_diag, port_has_valid_data = protocol.decode_runtime(
                    frames,
                    key,
                    self._selected,
                    decoder,
                )
                data.update(port_values)
                self._can_port_available[key] = port_has_valid_data
                if port_has_valid_data:
                    self._note_engine_speed(key, protocol, frames, decoder)
                else:
                    protocol.reset_runtime_state(decoder)
                    self._engine_turning.pop(key, None)
                if port_diag:
                    diag[key] = {
                        "protocol": protocol.protocol_id,
                        "frames": port_diag,
                    }
                    reports = [
                        {"source_address": frame.get("source_address"), **frame["dm1"]}
                        for frame in port_diag
                        if isinstance(frame.get("dm1"), dict)
                    ]
                    if reports:
                        dm1_reports[key] = reports
                continue

            if key == "events" and isinstance(value, list):
                if "event.main.last" in self._selected and value:
                    last_event = value[-1]
                    if isinstance(last_event, dict):
                        msg_value = last_event.get("msg")
                        if msg_value is not None:
                            data["event.main.last"] = str(msg_value)
                continue

            if isinstance(value, (int, float, str)):
                signal_key = f"internal.main.{key}"
                if signal_key in self._selected:
                    data[signal_key] = value

        # Mark configured CAN ports as unavailable when absent from payload
        for port_id, (protocol, decoder) in self._can_runtime.items():
            if port_id not in payload:
                self._can_port_available[port_id] = False
                self._engine_turning.pop(port_id, None)
                protocol.reset_runtime_state(decoder)

        self.diagnostics = diag
        self._dm1_reports = dm1_reports
        return data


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
    try:
        await coordinator.async_subscribe()
        # Once, and before the platforms: a port sub-device can only link to a
        # device the registry already has
        coordinator.base_device_registry_id = async_register_base_device(hass, entry)
        entry.runtime_data = coordinator
        await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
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


async def async_unload_entry(hass: HomeAssistant, entry: SenquipConfigEntry) -> bool:
    """Unload a Senquip config entry."""
    # Stop the coordinator only once the platforms are gone: an entry whose
    # unload failed stays loaded and still needs its data
    unload_ok = await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
    if unload_ok:
        await _async_stop_coordinator(entry.runtime_data)

    return unload_ok


async def async_remove_entry(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Delete persisted DM1 fault logs and CAN frame history with the entry."""
    device_id = entry.data.get(CONF_DEVICE_ID)
    if not device_id:
        return
    await Store(
        hass, CAN_CATALOGUE_STORE_VERSION, can_catalogue_store_key(device_id), atomic_writes=True
    ).async_remove()
    for port_id in CAN_PORTS:
        for key in (
            fault_history_store_key(device_id, port_id),
            legacy_fault_history_store_key(device_id, port_id),
        ):
            await Store(hass, FAULT_HISTORY_STORE_VERSION, key, atomic_writes=True).async_remove()
    for minor_version in UNIQUE_ID_MOVE_STEPS:
        await _unique_id_moves_store(hass, device_id, minor_version).async_remove()
