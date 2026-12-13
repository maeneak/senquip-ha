"""The coordinator: takes a Senquip's MQTT payloads and keeps its current values."""

from __future__ import annotations

import json
import logging
import math
import statistics
import time
from collections import deque
from datetime import datetime, timezone
from typing import Any

from homeassistant.components import mqtt
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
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
from .can_profiles.loader import CANProfile
from .can_protocols.base import ReportedFaults
from .can_protocols.registry import get_can_protocol
from .const import (
    CAN_PORTS,
    CAN_PROTOCOL_J1939,
    CONF_DEVICE_ID,
    CONF_MQTT_TOPIC,
    CONF_PORT_CONFIGS,
    CONF_SELECTED_SIGNALS,
    DEVICE_TIMEOUT,
    DEVICE_TIMEOUT_INTERVALS,
    DEVICE_TIMEOUT_SETTLED_SAMPLES,
    DEVICE_TIMEOUT_UNSETTLED_MAX,
    HELD_TOTAL_RISES,
    HELD_TOTALS_SAVE_DELAY,
    HELD_TOTALS_STORE_VERSION,
    KNOWN_INTERNAL_SENSORS,
    PAYLOAD_CLOCK_BEHIND,
    PAYLOAD_CLOCK_RESET,
    PUBLISH_INTERVAL_SAMPLES,
    TOTAL_INCREASING_REGRESSION_TOLERANCE,
    SensorStateClass,
    deserialize_port_configs,
    held_totals_store_key,
)
from .fault_history import (
    FAULT_HISTORY_SAVE_DELAY,
    FAULT_HISTORY_STORE_VERSION,
    LEGACY_BIG_ENDIAN_PORTS,
    LEGACY_BIG_ENDIAN_PROFILE,
    LEGACY_BIG_ENDIAN_SOURCES,
    DM1FaultLog,
    PortFaults,
    fault_history_store_key,
    legacy_fault_history_store_key,
)
from .payloads import can_frames, own_payload, payload_ts

_LOGGER = logging.getLogger(__name__)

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
        # ...and by the clock, for a diagnostics download
        self._last_payload_at: datetime | None = None
        self._payloads_behind = 0
        # Device IDs of other Senquips seen on this topic, each logged once
        self._foreign_device_ids: set[str] = set()
        # Last accepted value of each running total. Kept while its port is
        # unavailable, so a slightly lower reading after an ECU restart is
        # still recognised as a regression. Saved to .storage, so that it is
        # kept across a restart of Home Assistant and a reload as well
        self._held_totals: dict[str, Any] = {}
        # Running totals reading below the held one: the reading, and how
        # many times it has risen since the hold began
        self._lower_totals: dict[str, tuple[float, int]] = {}
        # CAN ports that report an engine speed: whether it is above zero
        self._engine_turning: dict[str, bool] = {}
        # CAN ports that have reported an engine speed since start-up
        self._engine_speed_seen: set[str] = set()
        # The CAN frames of the latest payload, by port. A diagnostics
        # download describes them; nothing is built from them before that
        self._last_frames: dict[str, list[dict[str, Any]]] = {}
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
        self._held_totals_store: Store = Store(
            hass,
            HELD_TOTALS_STORE_VERSION,
            held_totals_store_key(self._device_id),
            atomic_writes=True,
        )
        # Whether a delayed save of the held totals is waiting
        self._held_totals_save_pending = False
        # Whether a held total has changed since the totals were read, or
        # since async_save_held_totals last wrote them
        self._held_totals_changed = False

        # The faults of every port that is decoded as J1939: a log of its
        # ECUs' DM1 reports, kept in .storage, which the port's fault
        # entities show. Kept whatever signals are selected
        self._port_faults: dict[str, PortFaults] = {}
        # Where each log is saved. A port whose file could not be read has
        # none, and is not saved
        self._fault_stores: dict[str, Store] = {}
        # Ports whose log has changed since it was read, or since
        # async_save_fault_logs last wrote it
        self._fault_logs_changed: set[str] = set()
        # Ports with a delayed save that is waiting
        self._fault_saves_scheduled: set[str] = set()
        # Whether payloads are fed into the fault logs: only while the
        # entities are there to tell of a change
        self._fault_logging = False
        for port, (protocol, _decoder) in self._can_runtime.items():
            if protocol.protocol_id != CAN_PROTOCOL_J1939:
                continue
            self._port_faults[port] = PortFaults()
            self._fault_stores[port] = Store(
                hass,
                FAULT_HISTORY_STORE_VERSION,
                fault_history_store_key(self._device_id, port),
                atomic_writes=True,
            )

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

    async def async_load_held_totals(self) -> None:
        """Take over the running totals held before a restart or a reload.

        Called before the subscription, so that the first reading is already
        compared with them. A total whose signal is no longer selected, or
        that is not a number, is dropped, and the file is written again
        without it: left there, it would be held again when its signal is
        selected later, however old it is by then. A failure starts with
        none held.
        """
        try:
            stored = await self._held_totals_store.async_load()
            totals = stored.get("totals") if isinstance(stored, dict) else None
            kept = {
                key: value
                for key, value in (totals.items() if isinstance(totals, dict) else ())
                if key in self._selected and self._is_numeric_state_value(value)
            }
        except Exception:  # noqa: BLE001 - never block setup on the held totals
            _LOGGER.exception("Could not load the held running totals for %s", self._device_id)
            return
        self._held_totals.update(kept)
        if stored is not None and kept != totals:
            self._schedule_held_totals_save()

    async def async_save_held_totals(self) -> None:
        """Write the held totals now, if any has changed since they were read.

        Also when the delayed save has written them already: that write may
        still be under way, and the store takes its writes in turn, so this
        one returns when nothing is left to land later. It replaces a
        delayed save that is waiting. Home Assistant logs a write that
        fails and does not raise, so a failure cannot be seen here: the
        file then stays as old as the last write, as it does after a power
        cut.
        """
        if not self._held_totals_changed:
            return
        self._held_totals_changed = False
        self._held_totals_save_pending = False
        await self._held_totals_store.async_save(self._held_totals_data())

    def _schedule_held_totals_save(self) -> None:
        self._held_totals_changed = True
        # As for the catalogue: a delayed save's timer restarts on every call,
        # and a running engine changes its totals with every payload
        if self._held_totals_save_pending:
            return
        self._held_totals_save_pending = True
        self._held_totals_store.async_delay_save(
            self._pending_held_totals, HELD_TOTALS_SAVE_DELAY
        )

    def _pending_held_totals(self) -> dict[str, Any]:
        self._held_totals_save_pending = False
        return self._held_totals_data()

    def _held_totals_data(self) -> dict[str, Any]:
        return {"totals": dict(self._held_totals)}

    async def async_load_fault_logs(self) -> None:
        """Read the fault log of each port from .storage.

        Called before the subscription. A log that cannot be read stays on
        disk as it is: its port starts with an empty log that is not saved,
        because a write would replace the history.
        """
        for port_id, faults in self._port_faults.items():
            try:
                stored = await self._fault_stores[port_id].async_load()
                log = None if stored is None else DM1FaultLog.from_dict(stored)
            except Exception:  # noqa: BLE001 - never block setup on the fault log
                _LOGGER.exception(
                    "Could not read the fault log of %s on %s. The file is left as it "
                    "is, and the faults of this port are not saved until the entry is "
                    "loaded again",
                    port_id,
                    self._device_id,
                )
                del self._fault_stores[port_id]
                continue
            if log is None:
                await self._async_take_over_legacy_fault_log(port_id, faults)
            else:
                faults.log = log
                await self._async_remove_legacy_fault_log(port_id)

    def _legacy_fault_store(self, port_id: str) -> Store:
        return Store(
            self.hass,
            FAULT_HISTORY_STORE_VERSION,
            legacy_fault_history_store_key(self._device_id, port_id),
        )

    async def _async_take_over_legacy_fault_log(self, port_id: str, faults: PortFaults) -> None:
        """Take over the log that 0.7.0 saved: correct its SPNs and save it.

        0.7.0 kept the log under the legacy store key, in format 1 (big-endian
        SPNs on the MAN profile's port). The result is saved to the current
        key at once, so the correction can never be applied twice. A log that
        only 0.6.0 saved, in restore-state data, is no longer read.

        Never raises. A legacy log that cannot be read costs the old history
        only: the port starts with an empty log, which is saved like any other.
        """
        try:
            legacy = await self._legacy_fault_store(port_id).async_load()
            if legacy is None:
                return
            log = DM1FaultLog.from_dict(legacy)
            self._convert_big_endian_spns(port_id, log)
        except Exception:  # noqa: BLE001 - the port's own log is still kept
            _LOGGER.exception(
                "Could not take over the fault log that 0.7.0 saved for %s on %s. "
                "The port starts with an empty log",
                port_id,
                self._device_id,
            )
            return
        faults.log = log
        await self._async_save_fault_log(port_id)
        # ...and once more when the coordinator stops: Home Assistant logs a
        # write that fails and does not raise
        self._fault_logs_changed.add(port_id)

    async def _async_remove_legacy_fault_log(self, port_id: str) -> None:
        """Delete the file that 0.7.0 saved, now that the port has a file of its own.

        Its faults were taken over when the port's own file was first
        written. Left in place it would be taken over once more should that
        file ever be lost, with faults long gone that it still has as active.
        Not in the run that takes it over: a write that fails is not seen
        there, and the next start then takes it over again.
        """
        try:
            await self._legacy_fault_store(port_id).async_remove()
        except Exception:  # noqa: BLE001 - a file that stays does this run no harm
            _LOGGER.warning(
                "Could not delete the fault log that 0.7.0 saved for %s on %s",
                port_id,
                self._device_id,
                exc_info=True,
            )

    def _convert_big_endian_spns(self, port_id: str, log: DM1FaultLog) -> bool:
        """Correct SPNs that 0.7.0 decoded big-endian.

        Only the bundled MAN profile ever used big-endian, with DM1 options
        fixed in that release: on can2, for the MAN source addresses. The
        decision uses those fixed rules, not today's decoder, so it holds
        even if the profile fails to load. A 0.7.0 store may also hold
        entries that 0.6.0 logged; they get the same rule.
        """
        if (
            port_id not in LEGACY_BIG_ENDIAN_PORTS
            or LEGACY_BIG_ENDIAN_PROFILE not in self.get_port_profile_names(port_id)
        ):
            return False
        decoder = self._can_runtime[port_id][1]

        def describe(source: int, spn: int, fmi: int) -> str:
            return decoder.get_fault_description(
                spn, fmi, decoder.get_dm1_custom_fault_spns(port_id, source)
            )

        return log.convert_big_endian_spns(
            lambda source: source in LEGACY_BIG_ENDIAN_SOURCES,
            describe,
        )

    async def async_save_fault_logs(self) -> None:
        """Write now every fault log that has changed since it was read.

        Also one that its delayed save has written already: that write may
        still be under way, and the store takes its writes in turn, so this
        returns when nothing is left to land later, after the file is deleted
        or the next coordinator has read it. Each write replaces a delayed
        save that is waiting. A log that cannot be written is logged and does
        not stop the others.
        """
        await self._async_save_fault_logs(sorted(self._fault_logs_changed))

    async def _async_save_fault_logs(self, ports: list[str]) -> None:
        """Write the logs of these ports, the later ones also when a write is cancelled."""
        if not ports:
            return
        try:
            await self._async_save_fault_log(ports[0])
        finally:
            await self._async_save_fault_logs(ports[1:])

    async def _async_save_fault_log(self, port_id: str) -> None:
        """Write one port's log now. A failure is logged."""
        self._fault_logs_changed.discard(port_id)
        self._fault_saves_scheduled.discard(port_id)
        store = self._fault_stores.get(port_id)
        if store is None:
            return
        try:
            await store.async_save(self._port_faults[port_id].log.as_dict())
        except Exception:  # noqa: BLE001 - the other logs are still written
            _LOGGER.exception(
                "Could not save the fault log of %s on %s", port_id, self._device_id
            )

    def _schedule_fault_log_save(self, port_id: str) -> None:
        """Write a port's log to .storage after a short delay.

        The data is read when the write happens, so it is always the
        current log.
        """
        if port_id not in self._fault_stores:
            return
        self._fault_logs_changed.add(port_id)
        # As for the catalogue: a delayed save's timer restarts on every call,
        # so a log that changes with every payload would never be written
        if port_id in self._fault_saves_scheduled:
            return
        self._fault_saves_scheduled.add(port_id)
        self._fault_stores[port_id].async_delay_save(
            lambda: self._scheduled_fault_log(port_id), FAULT_HISTORY_SAVE_DELAY
        )

    def _scheduled_fault_log(self, port_id: str) -> dict[str, Any]:
        self._fault_saves_scheduled.discard(port_id)
        return self._port_faults[port_id].log.as_dict()

    @callback
    def async_start_fault_logging(self) -> None:
        """Feed the fault logs from now on: the entities are there to tell of a change.

        Called when the platforms are set up and Home Assistant has started.
        A change that is logged while no entity listens, or before the
        automations are armed, is in the saved log without ever having been
        an event that something could act on, and the coordinator that
        follows this one reads it as nothing new. So the reports of the
        latest payload that came before are logged here, and the entities
        are told at once.
        """
        self._fault_logging = True
        if self._log_faults(self._dm1_reports):
            self.async_update_listeners()

    @callback
    def async_stop_fault_logging(self) -> bool:
        """Feed the fault logs no longer: the entities are being removed.

        What a payload reports from now on is logged by the coordinator that
        follows this one, as a change. Returns whether the logs were fed.
        """
        were_fed = self._fault_logging
        self._fault_logging = False
        return were_fed

    def _log_faults(self, dm1_reports: dict[str, list[dict[str, Any]]]) -> bool:
        """Feed a payload's DM1 reports into the fault logs. Never raises.

        Returns True if a log changed.
        """
        now = datetime.now(timezone.utc)
        any_changed = False
        for port_id, faults in self._port_faults.items():
            try:
                changed = faults.observe(dm1_reports.get(port_id, ()), now)
            except Exception:  # noqa: BLE001 - the log must not stop sensor updates
                _LOGGER.exception(
                    "Could not log the faults of %s on %s", port_id, self._device_id
                )
                continue
            if changed:
                any_changed = True
                self._schedule_fault_log_save(port_id)
        return any_changed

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
        Populated regardless of which DM1 signals are selected. The fault
        log of the port has taken them in already, if the logs are fed.
        """
        return self._dm1_reports.get(port_id, [])

    @property
    def fault_ports(self) -> list[str]:
        """The CAN ports whose faults are logged: those decoded as J1939."""
        return list(self._port_faults)

    def get_port_faults(self, port_id: str) -> PortFaults | None:
        """Return a port's fault log and its changes, or None if it has none."""
        return self._port_faults.get(port_id)

    def get_reported_faults(self, port_id: str) -> ReportedFaults | None:
        """Return the faults that the ECUs on a port report as active now.

        As of the latest payload, whatever signals are selected. None for a
        port without a fault log.
        """
        runtime = self._can_runtime.get(port_id)
        if runtime is None or port_id not in self._port_faults:
            return None
        protocol, decoder = runtime
        return protocol.reported_faults(decoder)

    def describe_last_frames(self) -> dict[str, dict[str, Any]]:
        """Describe the CAN frames of the latest payload, port by port.

        For a diagnostics download, and built when one asks: describing
        every frame of every payload cost more than decoding it. A port
        with no frame to describe is left out. One whose frames could not
        be described has an ``error`` and no frames, or it would look the
        same as a port that sent nothing.
        """
        described: dict[str, dict[str, Any]] = {}
        for port_id, frames in self._last_frames.items():
            runtime = self._can_runtime.get(port_id)
            if runtime is None:
                continue
            protocol, decoder = runtime
            try:
                port_frames = protocol.describe_frames(frames, port_id, decoder)
            except Exception as err:  # noqa: BLE001 - the download must still be built
                _LOGGER.exception("Could not describe the CAN frames on %s", port_id)
                # The kind of error only: its text can quote a frame
                described[port_id] = {
                    "protocol": protocol.protocol_id,
                    "frames": [],
                    "error": f"Could not describe {len(frames)} frames ({type(err).__name__})",
                }
                continue
            if port_frames:
                described[port_id] = {"protocol": protocol.protocol_id, "frames": port_frames}
        return described

    @property
    def last_payload_at(self) -> datetime | None:
        """When the latest payload of this device arrived; None before the first."""
        return self._last_payload_at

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
        self._last_payload_at = datetime.now(timezone.utc)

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
        if isinstance(value, (str, bool)):
            return True
        # A number has to be finite, and an integer has to fit a float
        return SenquipDataCoordinator._is_numeric_state_value(value)

    @staticmethod
    def _is_numeric_state_value(value: Any) -> bool:
        """Return whether a state value can be compared numerically."""
        if isinstance(value, bool):
            return False
        if isinstance(value, (int, float)):
            try:
                return math.isfinite(float(value))
            except OverflowError:  # an integer too large for a float
                return False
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
                if self._held_totals.get(key) != value:
                    self._held_totals[key] = value
                    self._schedule_held_totals_save()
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

        The rises are counted from the start of this coordinator. The held
        total is kept across a restart and a reload, the count is not, so
        after either the lower reading has to rise that many times again.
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
        """Parse raw JSON into a flat {signal_key: value} dict.

        Also takes in what a payload says beside its values: which ports
        have data, whether an engine is turning, and the DM1 reports,
        which go into the fault logs while those are fed.
        """
        data: dict[str, Any] = {}
        last_frames: dict[str, list[dict[str, Any]]] = {}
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
                port_values, port_dm1_reports, port_has_valid_data = protocol.decode_runtime(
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
                last_frames[key] = frames
                if port_dm1_reports:
                    dm1_reports[key] = port_dm1_reports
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

        self._last_frames = last_frames
        self._dm1_reports = dm1_reports
        if self._fault_logging:
            self._log_faults(dm1_reports)
        return data
