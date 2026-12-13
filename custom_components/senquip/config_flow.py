"""Config flow for Senquip Telemetry integration."""

from __future__ import annotations

import asyncio
import json
import logging
import re
from collections.abc import Mapping
from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone
from decimal import ROUND_HALF_UP, Decimal
from pathlib import Path
from typing import TYPE_CHECKING, Any

import voluptuous as vol

from homeassistant import config_entries
from homeassistant.components import mqtt
from homeassistant.config_entries import ConfigFlowResult
from homeassistant.core import callback
from homeassistant.data_entry_flow import section
from homeassistant.helpers.selector import (
    SelectOptionDict,
    SelectSelector,
    SelectSelectorConfig,
    SelectSelectorMode,
)

if TYPE_CHECKING:
    from .coordinator import SenquipDataCoordinator

from .can_catalogue import CANFrameCatalogue
from .can_profiles.loader import CANProfile, discover_profiles
from .can_protocols.base import (
    SIGNAL_KIND_FAULT,
    SIGNAL_KIND_FRAME,
    SIGNAL_KIND_MEASUREMENT,
    SIGNAL_KIND_STATE,
    SIGNAL_KIND_UNRECOGNISED,
    is_all_ff_sample,
)
from .can_protocols.registry import get_can_protocol, list_can_protocol_options
from .const import (
    CAN_PORTS,
    CAN_PROFILE_DIR,
    CAN_PROTOCOL_J1939,
    CONF_DEVICE_ID,
    CONF_DEVICE_NAME,
    CONF_MQTT_TOPIC,
    CONF_PORT_CONFIGS,
    CONF_SELECTED_SIGNALS,
    CONFIG_ENTRY_MINOR_VERSION,
    CONFIG_ENTRY_VERSION,
    DISCOVERY_TIMEOUT,
    DOMAIN,
    INTERNAL_NOT_RECOMMENDED,
    KNOWN_INTERNAL_SENSORS,
    KNOWN_PORT_FAMILIES,
    PORT_DISPLAY_NAMES,
    PORT_NAME_MAX_LENGTH,
    PortConfig,
    build_default_port_configs,
    clean_port_name,
    deserialize_port_configs,
    serialize_port_configs,
)
from .device import ports_with_a_device
from .payloads import can_frames, has_device_id, newest_payload, own_payload
from .signal_keys import normalize_selected_signals

_LOGGER = logging.getLogger(__name__)

# The name and the topic of a Senquip: asked for at setup, changed in reconfigure
STEP_USER_SCHEMA = vol.Schema(
    {
        vol.Required("device_name"): str,
        vol.Required("mqtt_topic"): str,
    }
)


def _options_flow_writes(data: Mapping[str, Any]) -> tuple[Any, Any]:
    """The parts of an entry's data that the options flow saves."""
    return (
        json.loads(json.dumps(data.get(CONF_PORT_CONFIGS))),
        list(data.get(CONF_SELECTED_SIGNALS) or []),
    )


def _clean_name(raw: Any) -> str:
    """A Senquip's name as it is saved: without spare spaces."""
    return " ".join(str(raw).split())


def _name_and_topic_errors(name: str, topic: str) -> dict[str, str]:
    """The errors of a name and a topic as typed, by field."""
    errors: dict[str, str] = {}
    if not name:
        errors["device_name"] = "name_required"
    try:
        # Home Assistant's own check: what it refuses here, it cannot subscribe to
        mqtt.valid_subscribe_topic(topic)
    except vol.Invalid:
        errors["mqtt_topic"] = "invalid_topic"
    return errors


@dataclass
class DiscoveredSignal:
    """A signal discovered during MQTT discovery."""

    key: str
    name: str
    sample_value: Any
    unit: str | None
    # One of the recommended set: ticked when its port is set up
    default_selected: bool
    # For a CAN signal, which of its port's lists it is in (SIGNAL_KIND_*)
    kind: str = ""
    # The decimals its entity suggests showing (None: the value as received)
    precision: int | None = None


@dataclass
class DiscoveredPort:
    """Active/inactive state for a known Senquip port."""

    port_id: str
    family: str
    active: bool


def _profile_dir() -> Path:
    return Path(__file__).parent / CAN_PROFILE_DIR


def _detect_active_ports(payload: dict[str, Any]) -> dict[str, bool]:
    active = {port_id: False for port_id in KNOWN_PORT_FAMILIES}

    for key, value in payload.items():
        if key in ("deviceid", "ts", "time"):
            continue

        if key in CAN_PORTS and isinstance(value, list):
            active[key] = True
            continue

        if isinstance(value, (int, float, str)):
            active["internal"] = True
            if key.startswith("gps_") or key in ("lat", "lon", "latitude", "longitude"):
                active["gps"] = True
            if key.startswith("ble"):
                active["ble"] = True
            if key.startswith("serial1"):
                active["serial1"] = True
            if key.startswith("input1"):
                active["input1"] = True
            if key.startswith("input2"):
                active["input2"] = True
            if key.startswith("output1"):
                active["output1"] = True
            if key.startswith("current1"):
                active["current1"] = True
            if key.startswith("current2"):
                active["current2"] = True
            continue

        # A CAN port reports with a list of frames only (see above): one
        # that holds null or an object is not a port to set up
        if key in active and key not in CAN_PORTS:
            active[key] = True

    return active


def _build_decoder_for_port(
    port_config: PortConfig,
    available_profiles: dict[str, CANProfile],
) -> tuple[Any, Any, list[str]] | None:
    if port_config.protocol is None:
        return None
    protocol = get_can_protocol(port_config.protocol)
    if protocol is None:
        return None
    selected_profiles: list[CANProfile] = []
    for profile_name in port_config.profiles:
        profile = available_profiles.get(profile_name)
        if profile is None:
            continue
        if profile.base_protocol != port_config.protocol:
            continue
        selected_profiles.append(profile)
    decoder, errors = protocol.build_decoder(selected_profiles)
    return protocol, decoder, errors


def _classify_payload(
    payload: dict[str, Any],
    port_configs: dict[str, PortConfig],
    available_profiles: dict[str, CANProfile] | None = None,
) -> tuple[dict[str, list[DiscoveredSignal]], set[str]]:
    """Classify payload fields into discoverable signal categories."""
    available_profiles = available_profiles or {}
    discovered: dict[str, list[DiscoveredSignal]] = {}
    active_can_ports: set[str] = set()

    for key, value in payload.items():
        if key in ("deviceid", "ts", "time"):
            continue

        if key in CAN_PORTS and isinstance(value, list):
            config = port_configs.get(key)
            if config is None or not config.active:
                continue
            protocol_decoder = _build_decoder_for_port(config, available_profiles)
            if protocol_decoder is None:
                continue
            protocol, decoder, profile_errors = protocol_decoder
            for err_msg in profile_errors:
                _LOGGER.warning("Port %s: %s", key, err_msg)
            signals = protocol.discover_signals(can_frames(value), key, decoder)
            port_signals: list[DiscoveredSignal] = []
            for signal in signals:
                # Listed with the unit and the decimals of the signal's entity:
                # the J1939 tables write "deg C", and a decoded value has every
                # decimal of its scale
                signal_meta = protocol.resolve_signal_meta(signal.key, decoder)
                port_signals.append(
                    DiscoveredSignal(
                        key=signal.key,
                        name=signal.name,
                        sample_value=signal.sample_value,
                        unit=signal_meta.unit,
                        default_selected=signal.default_selected,
                        kind=protocol.signal_kind(signal.key, decoder),
                        precision=signal_meta.suggested_display_precision,
                    )
                )
            discovered[key.upper()] = port_signals
            active_can_ports.add(key)
            continue

        if key == "events" and isinstance(value, list):
            sample_msg = ""
            if value:
                last_event = value[-1]
                if isinstance(last_event, dict):
                    sample_msg = last_event.get("msg", "")
            discovered["Events"] = [
                DiscoveredSignal(
                    key="event.main.last",
                    name="Last Event",
                    sample_value=sample_msg,
                    unit=None,
                    default_selected=True,
                )
            ]
            continue

        if isinstance(value, (int, float, str)):
            meta = KNOWN_INTERNAL_SENSORS.get(key)
            name = meta.name if meta else key.replace("_", " ").title()
            unit = meta.unit if meta else None
            discovered.setdefault("Internal", []).append(
                DiscoveredSignal(
                    key=f"internal.main.{key}",
                    name=name,
                    sample_value=value,
                    unit=unit,
                    default_selected=key not in INTERNAL_NOT_RECOMMENDED,
                    precision=meta.suggested_display_precision if meta else None,
                )
            )

    return discovered, active_can_ports


def _merge_detected_ports(
    port_configs: dict[str, PortConfig],
    payload: dict[str, Any],
) -> tuple[dict[str, PortConfig], list[str]]:
    """Combine saved port configs with the ports present in a sampled payload.

    An active CAN port stays active when it is missing from the sample:
    Senquip leaves a CAN port out of the payload while the ECU on it is powered
    off, so one silent sample is no reason to drop the port's settings and
    signals. Other port families follow the sample. Returns the merged configs
    and the active CAN ports that sent no data in the sample.
    """
    detected = _detect_active_ports(payload)
    silent_can_ports = [
        port_id
        for port_id in CAN_PORTS
        if port_id in port_configs
        and port_configs[port_id].active
        and not detected.get(port_id, False)
    ]
    merged = {
        port_id: PortConfig(
            family=config.family,
            active=detected.get(port_id, False) or port_id in silent_can_ports,
            protocol=config.protocol,
            profiles=config.profiles,
            name=config.name,
        )
        for port_id, config in port_configs.items()
    }
    return merged, silent_can_ports


def _default_port_name(device_name: str, port_id: str) -> str:
    """The name offered for a port that has none: "<Senquip> CAN 1"."""
    return f"{device_name} {PORT_DISPLAY_NAMES.get(port_id, port_id)}".strip()


def _ports_after_rename(
    configs: dict[str, PortConfig], old_name: str, new_name: str
) -> dict[str, PortConfig]:
    """The port configs once the Senquip has another name.

    A port that is still called what setup suggested for it, the Senquip's
    name and the port ("Starboard CAN 1"), is called after the new name. A
    port with a name of its own keeps it; a port without one is called as
    the Senquip is in any case. A port also keeps its name when the new one
    would be too long, or is what another port is called.
    """
    renamed = dict(configs)
    for port_id in CAN_PORTS:
        config = configs.get(port_id)
        if config is None or not config.name:
            continue
        if config.name != clean_port_name(_default_port_name(old_name, port_id)):
            continue
        name = clean_port_name(_default_port_name(new_name, port_id))
        if name is None or len(name) > PORT_NAME_MAX_LENGTH:
            continue
        taken = {
            other.name.casefold()
            for other_id, other in renamed.items()
            if other_id != port_id and other.name
        }
        if name.casefold() not in taken:
            renamed[port_id] = replace(config, name=name)
    return renamed


def _port_name_field(port_id: str, suggested: str | None) -> vol.Optional:
    """The key of a port's name field, filled in with ``suggested``.

    A suggestion and not a default: the field can be emptied, and a port
    without a name has the Senquip's.
    """
    description = {"suggested_value": suggested} if suggested else None
    return vol.Optional(f"name_{port_id}", description=description)


def _port_name_errors(user_input: dict[str, Any] | None, ports: list[str]) -> dict[str, str]:
    """What is wrong with the names typed for these ports, by field.

    Two ports with one name are as hard to tell apart as two without.
    """
    errors: dict[str, str] = {}
    taken: set[str] = set()
    for port_id in ports:
        name = clean_port_name((user_input or {}).get(f"name_{port_id}"))
        if name is None:
            continue
        if len(name) > PORT_NAME_MAX_LENGTH:
            errors[f"name_{port_id}"] = "port_name_too_long"
        elif name.casefold() in taken:
            errors[f"name_{port_id}"] = "duplicate_port_name"
        taken.add(name.casefold())
    return errors


def _ports_form_schema(
    flow: Any, fields: dict[Any, Any], user_input: dict[str, Any] | None, ports: list[str]
) -> vol.Schema:
    """The Configure Ports form. Shown again after an error, it is filled
    in with what was typed, and a name field that was emptied stays empty."""
    schema = vol.Schema(fields)
    if user_input is None:
        return schema
    typed = {**{f"name_{port_id}": "" for port_id in ports}, **user_input}
    return flow.add_suggested_values_to_schema(schema, typed)


# The Select Signals form: a section for the Senquip's own values, then for
# each CAN port a section with a list for each kind of signal the port has,
# and a section for the frames its decoder does not recognise
SENQUIP_SECTION = "senquip"
VALUES_FIELD = "values"
RAW_SIGNALS_FIELD = "raw_signals"
FORGET_HISTORY_FIELD = "forget_can_history"
# The lists of a CAN port's section, in the order they are shown
PORT_SIGNAL_FIELDS: tuple[str, ...] = (
    SIGNAL_KIND_MEASUREMENT,
    SIGNAL_KIND_STATE,
    SIGNAL_KIND_FAULT,
    SIGNAL_KIND_FRAME,
)


def _raw_section(port_id: str) -> str:
    """The key of the section that lists a port's unrecognised frames."""
    return f"{port_id}_raw"


def _signal_place(signal_key: str, kind: str) -> tuple[str, str]:
    """Return the section and the list of the form that a signal is in."""
    parts = signal_key.split(".")
    if parts[0] != "can" or len(parts) < 2:
        return SENQUIP_SECTION, VALUES_FIELD
    if kind == SIGNAL_KIND_UNRECOGNISED:
        return _raw_section(parts[1]), RAW_SIGNALS_FIELD
    return parts[1], kind if kind in PORT_SIGNAL_FIELDS else SIGNAL_KIND_MEASUREMENT


def _port_headings(port_configs: dict[str, PortConfig]) -> dict[str, str]:
    """What the section of each CAN port is headed: its name and the port.

    The texts of the sections take these as ``{can1_name}`` and
    ``{can2_name}``, so both are given whether or not a port is shown.
    """
    headings: dict[str, str] = {}
    for port_id in CAN_PORTS:
        port = PORT_DISPLAY_NAMES.get(port_id, port_id)
        config = port_configs.get(port_id)
        name = config.name if config is not None else None
        headings[f"{port_id}_name"] = f"{name} ({port})" if name else port
    return headings


def _with_decimals(sample: Any, decimals: int) -> Any:
    """Return a number written with so many decimals, and anything else as it is.

    A half is rounded away from zero, as the frontend rounds a state, so the
    list and the entity agree on a value such as 1486.5 rpm. A number that
    arrives as text is a number to its sensor, and is one here. A switch
    (true, false) is not.
    """
    if isinstance(sample, bool) or not isinstance(sample, (int, float, str)):
        return sample
    try:
        number = Decimal(float(sample) if isinstance(sample, str) else sample)
        if not number.is_finite():
            return sample
        return f"{number.quantize(Decimal(1).scaleb(-decimals), rounding=ROUND_HALF_UP):f}"
    except (ArithmeticError, ValueError):
        # Text that is not a number, or a number too large to write out
        return sample


def _signal_label(signal: DiscoveredSignal, seen: str | None = None) -> str:
    """Option label: name, then the sample and, for recorded frames, when seen.

    A number is written with the decimals that the signal's entity suggests.
    """
    sample = signal.sample_value
    if sample == "":
        # A Senquip that has logged no event yet
        sample = None
    if signal.precision is not None:
        sample = _with_decimals(sample, signal.precision)
    detail: str | None = None
    if sample is not None and signal.unit:
        detail = f"{sample} {signal.unit}"
    elif sample is not None:
        detail = str(sample)
    elif signal.key.startswith("can."):
        detail = "not available"
    parts = [part for part in (detail, seen) if part is not None]
    if not parts:
        return signal.name
    return f"{signal.name} ({', '.join(parts)})"


def _format_last_seen(seen: datetime, now: datetime) -> str:
    """Describe when a recorded frame was last seen (to the hour at best)."""
    age = now - seen
    if age < timedelta(hours=1):
        return "seen in the last hour"
    if age < timedelta(hours=48):
        return f"last seen {int(age.total_seconds() // 3600)} h ago"
    return f"last seen {age.days} days ago"


def _with_cached_frames(
    payload: dict[str, Any], cached_frames: dict[str, list[dict[str, Any]]]
) -> dict[str, Any]:
    """Add recorded frames to a live payload, for CAN IDs it does not carry.

    Live frames stay first, so where several frames give the same signal the
    live value is the one shown.
    """
    merged = dict(payload)
    for port_id, frames in cached_frames.items():
        live_frames = can_frames(payload.get(port_id))
        live_ids = {frame["id"] for frame in live_frames}
        extra = [frame for frame in frames if frame["id"] not in live_ids]
        if extra:
            merged[port_id] = [*live_frames, *extra]
    return merged


def _recorded_signal_times(
    live_payload: dict[str, Any],
    cached_frames: dict[str, list[dict[str, Any]]],
    cached_last_seen: dict[str, dict[int, datetime]],
    port_configs: dict[str, PortConfig],
    available_profiles: dict[str, CANProfile],
) -> dict[str, datetime]:
    """Signals whose shown sample comes from recorded frames, with when seen.

    A signal the live sample gives with a value is not included. One the live
    sample only reports as not available is included when a recorded frame
    has a value, since discovery then shows the recorded value. Signals a
    protocol lists without any frame (the J1939 DM1 placeholders) are not.
    """
    times: dict[str, datetime] = {}
    for port_id, frames in cached_frames.items():
        config = port_configs.get(port_id)
        if config is None or not config.active:
            continue
        built = _build_decoder_for_port(config, available_profiles)
        if built is None:
            continue
        protocol, decoder, _ = built
        placeholders = {signal.key for signal in protocol.discover_signals([], port_id, decoder)}
        live = live_payload.get(port_id)
        live_samples = (
            {
                signal.key: signal.sample_value
                for signal in protocol.discover_signals(can_frames(live), port_id, decoder)
            }
            if isinstance(live, list)
            else {}
        )
        port_seen = cached_last_seen.get(port_id, {})
        for frame in frames:
            seen = port_seen.get(frame["id"])
            if seen is None:
                continue
            for signal in protocol.discover_signals([frame], port_id, decoder):
                if signal.key in placeholders:
                    continue
                if signal.key in live_samples and (
                    _has_sample(live_samples[signal.key]) or not _has_sample(signal.sample_value)
                ):
                    continue
                if signal.key not in times or seen > times[signal.key]:
                    times[signal.key] = seen
    return times


def _signal_keys(discovered: dict[str, list[DiscoveredSignal]]) -> set[str]:
    return {signal.key for signals in discovered.values() for signal in signals}


def _has_sample(sample: Any) -> bool:
    """Whether a discovered sample carries a value (not N/A or all 0xFF)."""
    return sample is not None and not is_all_ff_sample(sample)


@dataclass(frozen=True)
class _RetainedSignal:
    """A selected signal that the sample did not have."""

    key: str
    name: str
    kind: str = ""


@dataclass(frozen=True)
class _SignalGroup:
    """One list of the Select Signals form."""

    section: str
    field: str
    options: list[SelectOptionDict]
    defaults: list[str]


@dataclass(frozen=True)
class _SignalChoices:
    """The lists of the Select Signals form, in the order they are shown."""

    groups: list[_SignalGroup]
    hidden_empty: int = 0

    @property
    def keys(self) -> list[str]:
        """Every signal the form offers."""
        return [option["value"] for group in self.groups for option in group.options]

    @property
    def has_unrecognised(self) -> bool:
        return any(group.field == RAW_SIGNALS_FIELD for group in self.groups)


def _natural(text: str) -> list[Any]:
    """Sort key that takes the numbers in a name as numbers: PGN 900 before PGN 65300."""
    return [
        # isdecimal, as the pattern splits on: isdigit also takes "³", which is no number
        (0, int(part), "") if part.isdecimal() else (1, 0, part)
        for part in re.split(r"(\d+)", text.casefold())
        if part
    ]


def _signal_choices(
    discovered: dict[str, list[DiscoveredSignal]],
    is_default: Any,
    keep_keys: set[str],
    retained: list[_RetainedSignal] | None = None,
    seen: dict[str, str] | None = None,
) -> _SignalChoices:
    """Sort the discovered signals into the lists of the Select Signals form.

    Each list is in the order of its names, but for the fault fields, which
    keep the order they come in. Unrecognised J1939 frames whose sample is
    all 0xFF carry no data and are hidden, unless already selected
    (``keep_keys``). ``retained`` signals (selected before, absent from the
    sample) are added ticked. ``seen`` gives, for signals found only in
    recorded frames, when they were seen.
    """
    seen = seen or {}
    hidden_empty = 0
    # By section and list: the name to sort by, the option, and its tick
    listed: dict[tuple[str, str], list[tuple[str, SelectOptionDict, bool]]] = {}
    for signals in discovered.values():
        for signal in signals:
            if (
                signal.kind == SIGNAL_KIND_UNRECOGNISED
                and is_all_ff_sample(signal.sample_value)
                and signal.key not in keep_keys
            ):
                hidden_empty += 1
                continue
            option = SelectOptionDict(
                value=signal.key, label=_signal_label(signal, seen.get(signal.key))
            )
            listed.setdefault(_signal_place(signal.key, signal.kind), []).append(
                (signal.name, option, bool(is_default(signal)))
            )
    for signal in retained or []:
        option = SelectOptionDict(
            value=signal.key, label=f"{signal.name} (not reporting now)"
        )
        listed.setdefault(_signal_place(signal.key, signal.kind), []).append(
            (signal.name, option, True)
        )

    places = [(SENQUIP_SECTION, VALUES_FIELD)]
    for port_id in CAN_PORTS:
        places += [(port_id, field) for field in PORT_SIGNAL_FIELDS]
        places.append((_raw_section(port_id), RAW_SIGNALS_FIELD))
    groups: list[_SignalGroup] = []
    for place in places:
        entries = listed.get(place)
        if not entries:
            continue
        if place[1] != SIGNAL_KIND_FAULT:
            entries = sorted(entries, key=lambda entry: _natural(entry[0]))
        groups.append(
            _SignalGroup(
                section=place[0],
                field=place[1],
                options=[option for _, option, _ in entries],
                defaults=[option["value"] for _, option, ticked in entries if ticked],
            )
        )
    return _SignalChoices(groups, hidden_empty)


def _signal_schema(choices: _SignalChoices) -> vol.Schema:
    """Select Signals form: a section for each group of lists.

    A section of unrecognised frames is closed unless one of them is ticked.
    """
    fields: dict[str, dict[Any, Any]] = {}
    ticked: set[str] = set()
    for group in choices.groups:
        fields.setdefault(group.section, {})[
            vol.Optional(group.field, default=group.defaults)
        ] = SelectSelector(
            SelectSelectorConfig(
                options=group.options,
                multiple=True,
                mode=SelectSelectorMode.LIST,
            )
        )
        if group.defaults:
            ticked.add(group.section)
    raw_sections = {_raw_section(port_id) for port_id in CAN_PORTS}
    return vol.Schema(
        {
            vol.Required(key): section(
                vol.Schema(lists),
                {"collapsed": key in raw_sections and key not in ticked},
            )
            for key, lists in fields.items()
        }
    )


def _unrecognised_note(choices: _SignalChoices) -> str:
    parts: list[str] = []
    if choices.has_unrecognised:
        parts.append(
            "Frames the decoder does not recognise are listed as raw data in a "
            "closed section below their port's."
        )
    if choices.hidden_empty:
        count = choices.hidden_empty
        parts.append(
            "1 unrecognised frame that only reports *not available* (all FF) is hidden."
            if count == 1
            else f"{count} unrecognised frames that only report *not available* (all FF) "
            "are hidden."
        )
    return " ".join(parts)


def _selected_from_input(user_input: dict[str, Any]) -> list[str]:
    """Return the ticked keys of every list of the form, in the form's order."""
    selected: dict[str, None] = {}
    for lists in user_input.values():
        if not isinstance(lists, dict):
            continue
        for keys in lists.values():
            if isinstance(keys, list):
                selected.update(dict.fromkeys(keys))
    return list(selected)


def _retained_signals(
    selected: list[str],
    discovered_keys: set[str],
    port_configs: dict[str, PortConfig],
    available_profiles: dict[str, CANProfile],
) -> list[_RetainedSignal]:
    """Return the selected signals that were missing from the sample.

    These stay ticked so saving the options flow does not delete their
    entities because a port was silent or a frame was not sent at that moment.
    A CAN signal is kept only while its port is active with the same protocol
    and the port's decoder (with its current profiles) can still produce it.
    """
    runtimes: dict[str, tuple[Any, Any] | None] = {}
    retained: list[_RetainedSignal] = []
    for key in selected:
        if key in discovered_keys:
            continue
        parts = key.split(".")
        name = key
        kind = ""
        if parts[0] == "can":
            if len(parts) < 4:
                continue
            port_id = parts[1]
            config = port_configs.get(port_id)
            if config is None or not config.active or config.protocol != parts[2]:
                continue
            if port_id not in runtimes:
                built = _build_decoder_for_port(config, available_profiles)
                runtimes[port_id] = (built[0], built[1]) if built is not None else None
            runtime = runtimes[port_id]
            if runtime is None:
                continue
            protocol, decoder = runtime
            if not protocol.is_signal_decodable(key, decoder):
                continue
            try:
                name = protocol.resolve_signal_meta(key, decoder).name
            except (ValueError, IndexError):
                name = key
            kind = protocol.signal_kind(key, decoder)
        elif key == "event.main.last":
            name = "Last Event"
        elif key.startswith("internal.main."):
            json_key = key.removeprefix("internal.main.")
            meta = KNOWN_INTERNAL_SENSORS.get(json_key)
            name = meta.name if meta else json_key.replace("_", " ").title()
        retained.append(_RetainedSignal(key=key, name=name, kind=kind))
    return retained


class _DiscoveryError(Exception):
    """Discovery got no usable payload. ``reason`` is the form's error key."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


async def _async_wait_for_payload(hass: Any, topic: str, device_id: str | None = None) -> Any:
    """Return the first usable message published on a topic.

    Without ``device_id`` that is the first JSON message, whatever it holds.
    With one it is that device's payload (see ``own_payload``): messages from
    another Senquip, and JSON that is no payload, are passed over.

    Raises _DiscoveryError when MQTT is not ready or nothing usable arrives
    in time. The reason says what did arrive, if anything.
    """
    received = asyncio.Event()
    payload_holder: dict[str, Any] = {}
    passed_over: set[str] = set()

    @callback
    def on_message(msg: mqtt.models.ReceiveMessage) -> None:
        try:
            data = json.loads(msg.payload)
        except (json.JSONDecodeError, ValueError):
            _LOGGER.debug("Non-JSON message on %s during discovery", msg.topic)
            passed_over.add("invalid_payload")
            return
        if device_id is not None:
            data, other_id = own_payload(data, device_id)
            if data is None:
                passed_over.add("invalid_payload" if other_id is None else "wrong_device")
                return
        payload_holder["data"] = data
        received.set()

    if not await mqtt.async_wait_for_mqtt_client(hass):
        raise _DiscoveryError("mqtt_unavailable")

    unsub = await mqtt.async_subscribe(hass, topic, on_message, qos=0)
    try:
        async with asyncio.timeout(DISCOVERY_TIMEOUT):
            await received.wait()
    except TimeoutError as err:
        for reason in ("wrong_device", "invalid_payload"):
            if reason in passed_over:
                raise _DiscoveryError(reason) from err
        raise _DiscoveryError("no_data") from err
    finally:
        unsub()
    return payload_holder["data"]


def _discovery_failure(err: BaseException) -> str:
    """Return the error key for a failed discovery task, logging the unexpected."""
    if isinstance(err, _DiscoveryError):
        _LOGGER.debug("Discovery failed: %s", err.reason)
        return err.reason
    _LOGGER.error("Discovery failed", exc_info=err)
    return "unknown"


class _DiscoverySteps:
    """The ``discover`` and ``discovery_failed`` steps of both flows.

    A flow supplies ``_async_discover`` and names, in ``_after_discovery``,
    the step that follows a discovery that worked.
    """

    _after_discovery: str
    _discovery_task: asyncio.Task | None = None
    _discovery_error = "no_data"
    # Whether the progress screen has been returned for the current task
    _discovery_progress_shown = False

    async def async_step_discover(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        if self._discovery_task is None:
            self._discovery_task = self.hass.async_create_task(
                self._async_discover(),
                "Senquip MQTT discovery",
            )
            self._discovery_progress_shown = False

        if not self._discovery_task.done():
            self._discovery_progress_shown = True
            return self.async_show_progress(
                step_id="discover",
                progress_action="discovering",
                progress_task=self._discovery_task,
            )

        next_step = self._after_discovery
        try:
            await self._discovery_task
        except Exception as err:  # noqa: BLE001 - every failure ends in the retry form
            self._discovery_error = _discovery_failure(err)
            next_step = "discovery_failed"
        self._discovery_task = None

        if self._discovery_progress_shown:
            return self.async_show_progress_done(next_step_id=next_step)
        # The task ended before any progress was shown: without an MQTT
        # integration it fails at once. Home Assistant follows "progress done"
        # by calling the next step with the input of this call, which
        # discovery_failed would take as a request to retry, without end.
        # Nothing is on screen to be done with, so go to the step directly
        return await getattr(self, f"async_step_{next_step}")()

    async def async_step_discovery_failed(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        if user_input is not None:
            self._discovery_task = None
            return await self.async_step_discover()
        return self.async_show_form(
            step_id="discovery_failed", errors={"base": self._discovery_error}
        )


class SenquipConfigFlow(_DiscoverySteps, config_entries.ConfigFlow, domain=DOMAIN):
    """Handle config flow for Senquip Telemetry."""

    # An entry saved with a lower minor version goes through async_migrate_entry
    VERSION = CONFIG_ENTRY_VERSION
    MINOR_VERSION = CONFIG_ENTRY_MINOR_VERSION

    _after_discovery = "discovered"

    @staticmethod
    @callback
    def async_get_options_flow(
        config_entry: config_entries.ConfigEntry,
    ) -> "SenquipOptionsFlow":
        return SenquipOptionsFlow()

    def __init__(self) -> None:
        self._device_name = ""
        self._mqtt_topic = ""
        self._device_id = ""
        self._device_payload: dict[str, Any] | None = None
        self._discovered_signals: dict[str, list[DiscoveredSignal]] = {}
        self._discovered_ports: dict[str, DiscoveredPort] = {}
        self._available_profiles: dict[str, CANProfile] = {}
        self._port_configs = build_default_port_configs()

    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        errors: dict[str, str] = {}
        if user_input is not None:
            self._device_name = _clean_name(user_input["device_name"])
            self._mqtt_topic = str(user_input["mqtt_topic"]).strip()
            errors = _name_and_topic_errors(self._device_name, self._mqtt_topic)
            if not errors:
                return await self.async_step_discover()

        return self.async_show_form(
            step_id="user",
            # Shown again with what was typed, when it is refused
            data_schema=self.add_suggested_values_to_schema(STEP_USER_SCHEMA, user_input or {}),
            errors=errors,
        )

    async def async_step_reconfigure(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Change what a Senquip is called, or the topic it publishes to.

        Its ports and signals are changed in the options flow. The device ID
        stays, and with it every unique ID: entities keep their IDs.
        """
        entry = self._get_reconfigure_entry()
        old_name = str(entry.data.get(CONF_DEVICE_NAME, ""))
        errors: dict[str, str] = {}
        if user_input is not None:
            name = _clean_name(user_input["device_name"])
            topic = str(user_input["mqtt_topic"]).strip()
            errors = _name_and_topic_errors(name, topic)
            if not errors:
                updates: dict[str, Any] = {CONF_DEVICE_NAME: name, CONF_MQTT_TOPIC: topic}
                if name != old_name:
                    ports = deserialize_port_configs(entry.data.get(CONF_PORT_CONFIGS))
                    renamed = _ports_after_rename(ports, old_name, name)
                    if renamed != ports:
                        updates[CONF_PORT_CONFIGS] = serialize_port_configs(renamed)
                return self.async_update_reload_and_abort(
                    entry,
                    # A title that the user gave the entry is theirs
                    title=name if entry.title == old_name else entry.title,
                    data_updates=updates,
                    reload_even_if_entry_is_unchanged=False,
                )

        shown = user_input or {
            "device_name": old_name,
            "mqtt_topic": entry.data.get(CONF_MQTT_TOPIC, ""),
        }
        return self.async_show_form(
            step_id="reconfigure",
            data_schema=self.add_suggested_values_to_schema(STEP_USER_SCHEMA, shown),
            errors=errors,
            description_placeholders={"device_id": str(entry.data.get(CONF_DEVICE_ID, ""))},
        )

    async def async_step_discovered(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Refuse a Senquip that is already set up, then go on to its ports.

        A step of its own, because a progress step may only end in "progress
        done": the abort has to be raised by the step that follows it.
        """
        await self.async_set_unique_id(self._device_id)
        self._abort_if_unique_id_configured()
        return await self.async_step_configure_ports()

    async def async_step_configure_ports(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        active_can_ports = [
            port_id
            for port_id in CAN_PORTS
            if self._port_configs.get(port_id, PortConfig("", False)).active
        ]
        if not active_can_ports:
            if self._device_payload is not None and not self._discovered_signals:
                self._discovered_signals, _ = _classify_payload(
                    self._device_payload,
                    self._port_configs,
                    self._available_profiles,
                )
            return await self.async_step_select_signals()

        if not self._available_profiles:
            self._available_profiles = await self.hass.async_add_executor_job(
                discover_profiles, _profile_dir()
            )

        errors = _port_name_errors(user_input, active_can_ports)
        if user_input is not None and not errors:
            for port in active_can_ports:
                protocol = str(user_input.get(f"protocol_{port}", CAN_PROTOCOL_J1939))
                raw_profiles = user_input.get(f"profiles_{port}", [])
                selected_profiles = raw_profiles if isinstance(raw_profiles, list) else []
                allowed_profiles = {
                    profile_name
                    for profile_name, profile in self._available_profiles.items()
                    if profile.base_protocol == protocol
                }
                filtered_profiles = tuple(
                    profile for profile in selected_profiles if profile in allowed_profiles
                )
                self._port_configs[port] = PortConfig(
                    family="can",
                    active=True,
                    protocol=protocol,
                    profiles=filtered_profiles,
                    name=clean_port_name(user_input.get(f"name_{port}")),
                )

            if self._device_payload is not None:
                self._discovered_signals, _ = _classify_payload(
                    self._device_payload,
                    self._port_configs,
                    self._available_profiles,
                )
            return await self.async_step_select_signals()

        protocol_options = [
            SelectOptionDict(value=protocol_id, label=label)
            for protocol_id, label in list_can_protocol_options()
        ]

        protocol_display = dict(list_can_protocol_options())
        all_profile_options = [
            SelectOptionDict(
                value=filename,
                label=f"{profile.name} ({protocol_display.get(profile.base_protocol, profile.base_protocol)})",
            )
            for filename, profile in sorted(
                self._available_profiles.items(),
                key=lambda item: item[1].name.lower(),
            )
        ]
        all_profile_filenames = {opt["value"] for opt in all_profile_options}

        schema_dict: dict[Any, Any] = {}

        for port in active_can_ports:
            config = self._port_configs[port]
            # Three devices with one name are hard to tell apart, so every
            # port of a new Senquip is offered a name of its own
            suggested = config.name or _default_port_name(self._device_name, port)
            schema_dict[_port_name_field(port, suggested)] = str
            protocol_id = config.protocol or CAN_PROTOCOL_J1939
            schema_dict[vol.Required(f"protocol_{port}", default=protocol_id)] = SelectSelector(
                SelectSelectorConfig(
                    options=protocol_options,
                    multiple=False,
                    mode=SelectSelectorMode.DROPDOWN,
                )
            )

            current_profiles = [
                profile_name
                for profile_name in config.profiles
                if profile_name in all_profile_filenames
            ]
            schema_dict[vol.Optional(f"profiles_{port}", default=current_profiles)] = SelectSelector(
                SelectSelectorConfig(
                    options=all_profile_options,
                    multiple=True,
                    mode=SelectSelectorMode.LIST,
                )
            )

        return self.async_show_form(
            step_id="configure_ports",
            data_schema=_ports_form_schema(self, schema_dict, user_input, active_can_ports),
            errors=errors,
        )

    async def async_step_select_signals(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        if user_input is not None:
            return self.async_create_entry(
                title=self._device_name,
                data={
                    CONF_MQTT_TOPIC: self._mqtt_topic,
                    CONF_DEVICE_ID: self._device_id,
                    CONF_DEVICE_NAME: self._device_name,
                    CONF_SELECTED_SIGNALS: _selected_from_input(user_input),
                    CONF_PORT_CONFIGS: serialize_port_configs(self._port_configs),
                },
            )

        choices = _signal_choices(
            self._discovered_signals,
            lambda signal: signal.default_selected,
            set(),
        )
        silent = [
            PORT_DISPLAY_NAMES.get(port_id, port_id)
            for port_id in CAN_PORTS
            if not self._port_configs.get(port_id, PortConfig("", False)).active
        ]
        can_note = ""
        if silent:
            names = " and ".join(f"**{name}**" for name in silent)
            can_note = (
                f"No data from {names} now. If an engine is connected, add its signals "
                "later from **Configure**: the integration records CAN frames whenever "
                "the engine runs, so this works with the engine off."
            )
        return self.async_show_form(
            step_id="select_signals",
            data_schema=_signal_schema(choices),
            description_placeholders={
                "signal_count": str(len(choices.keys)),
                "device_id": self._device_id,
                "unrecognised_note": _unrecognised_note(choices),
                "can_note": can_note,
                **_port_headings(self._port_configs),
            },
        )

    async def _async_discover(self) -> None:
        device_payload = newest_payload(
            await _async_wait_for_payload(self.hass, self._mqtt_topic)
        )
        if device_payload is None:
            raise _DiscoveryError("invalid_payload")

        # The device ID is the entry's unique ID: without one, two Senquips
        # could not be told apart
        if not has_device_id(device_payload):
            raise _DiscoveryError("no_device_id")
        self._device_id = str(device_payload["deviceid"])

        self._device_payload = device_payload
        active_ports = _detect_active_ports(device_payload)
        self._port_configs = build_default_port_configs(active_ports)
        self._discovered_ports = {
            port_id: DiscoveredPort(
                port_id=port_id,
                family=config.family,
                active=config.active,
            )
            for port_id, config in self._port_configs.items()
        }
        self._discovered_signals, _ = _classify_payload(device_payload, self._port_configs, {})


class SenquipOptionsFlow(_DiscoverySteps, config_entries.OptionsFlow):
    """Options flow for Senquip Telemetry."""

    _after_discovery = "configure_ports"

    def __init__(self) -> None:
        self._device_payload: dict[str, Any] | None = None
        # Read from the entry by _read_entry: Home Assistant only gives a
        # flow its entry (`self.config_entry`) once it has been created
        self._device_id = ""
        self._device_name = ""
        self._port_configs: dict[str, PortConfig] = {}
        # The ports that are set up in the saved entry, or were: a port
        # that was switched off keeps its device
        self._ports_set_up: set[str] = set()
        self._discovered_signals: dict[str, list[DiscoveredSignal]] = {}
        self._available_profiles: dict[str, CANProfile] = {}
        self._silent_ports: list[str] = []
        # Live sample, and CAN frames the coordinator recorded earlier
        self._live_payload: dict[str, Any] | None = None
        self._cached_frames: dict[str, list[dict[str, Any]]] = {}
        self._cached_last_seen: dict[str, dict[int, datetime]] = {}
        # Inactive CAN ports with recorded frames, offered to switch on
        self._history_ports: list[str] = []
        self._forget_history = False
        self._recorded_times: dict[str, datetime] = {}
        # Discovered signals absent from the live sample (recorded frames only)
        self._recorded_only: set[str] = set()

    def _read_entry(self) -> None:
        """Take the device ID and the port settings from the entry."""
        data = self.config_entry.data
        self._device_id = str(data.get(CONF_DEVICE_ID, "unknown"))
        self._device_name = str(data.get(CONF_DEVICE_NAME, ""))
        self._port_configs = deserialize_port_configs(data.get(CONF_PORT_CONFIGS))
        # What this flow will write, as it was when the flow started
        self._entry_as_read = _options_flow_writes(data)
        self._ports_set_up = {
            port_id for port_id, config in self._port_configs.items() if config.active
        } | ports_with_a_device(self.hass, self.config_entry)

    def _suggested_port_name(self, port_id: str) -> str | None:
        """What a port's name field is filled in with.

        The name it has. A port that is set up without one is called as
        the Senquip is, which is what an empty field means, so its field
        is left empty: saving the form changes no name the user did not
        type. That holds for a port that was switched off and is switched
        on again too, because its device is still there. A port that is
        switched on for the first time is offered a name of its own.
        """
        config = self._port_configs[port_id]
        if config.name:
            return config.name
        if port_id in self._ports_set_up:
            return None
        return _default_port_name(self._device_name, port_id)

    def _coordinator(self) -> SenquipDataCoordinator | None:
        """The entry's running coordinator, if it is loaded."""
        # An entry that is not loaded has no `runtime_data` at all
        return getattr(self.config_entry, "runtime_data", None)

    def _load_cached_frames(self) -> None:
        """Snapshot the coordinator's recorded CAN frames for this flow."""
        coordinator = self._coordinator()
        prune = getattr(coordinator, "prune_can_catalogue", None)
        if callable(prune):
            prune()
        catalogue = getattr(coordinator, "can_catalogue", None)
        self._cached_frames = {}
        self._cached_last_seen = {}
        if not isinstance(catalogue, CANFrameCatalogue):
            return
        for port_id in catalogue.ports():
            if port_id in CAN_PORTS:
                self._cached_frames[port_id] = catalogue.frames_for(port_id)
                self._cached_last_seen[port_id] = catalogue.last_seen(port_id)

    def _history_note(self) -> str:
        """Describe CAN ports whose signals come from recorded frames."""
        parts: list[str] = []
        silent_recorded = [port_id for port_id in self._silent_ports if port_id in self._cached_frames]
        if silent_recorded:
            names = " and ".join(
                f"**{PORT_DISPLAY_NAMES.get(port_id, port_id)}**" for port_id in silent_recorded
            )
            parts.append(
                f"Signals on {names} are listed from CAN frames recorded while the "
                "port was reporting."
            )
        for port_id in self._history_ports:
            name = PORT_DISPLAY_NAMES.get(port_id, port_id)
            parts.append(
                f"**{name}** is not set up, but CAN frames were recorded on it while it "
                f"was reporting. Turn on *Enable {name}* to use it and choose its signals "
                "from those frames."
            )
        return " ".join(parts)

    def _silent_ports_note(self) -> str:
        """Describe active CAN ports that sent no data during discovery."""
        if not self._silent_ports:
            return ""
        names = ", ".join(
            f"**{PORT_DISPLAY_NAMES.get(port_id, port_id)}**" for port_id in self._silent_ports
        )
        return (
            f"No data from {names} during discovery (is the engine ECU powered off?). "
            "While kept enabled, a silent port keeps its selected signals, except any "
            "that a change of protocol or profiles means it can no longer produce. "
            "Turn the port off below to stop using it; its entities then become "
            "unavailable and can be deleted."
        )

    async def async_step_init(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        self._read_entry()
        return await self.async_step_discover()

    async def async_step_configure_ports(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        active_can_ports = [
            port_id
            for port_id in CAN_PORTS
            if self._port_configs.get(port_id, PortConfig("", False)).active
            or port_id in self._history_ports
        ]

        if not active_can_ports:
            return await self.async_step_select_signals()

        if not self._available_profiles:
            self._available_profiles = await self.hass.async_add_executor_job(
                discover_profiles, _profile_dir()
            )

        errors = _port_name_errors(user_input, active_can_ports)
        if user_input is not None and not errors:
            self._forget_history = bool(user_input.get(FORGET_HISTORY_FIELD, False))
            for port in active_can_ports:
                protocol = str(user_input.get(f"protocol_{port}", CAN_PROTOCOL_J1939))
                raw_profiles = user_input.get(f"profiles_{port}", [])
                selected_profiles = raw_profiles if isinstance(raw_profiles, list) else []
                allowed_profiles = {
                    profile_name
                    for profile_name, profile in self._available_profiles.items()
                    if profile.base_protocol == protocol
                }
                # Only a silent port offers the keep toggle; turning it off
                # switches the port off but remembers its protocol and profiles.
                # A port known only from recorded frames stays off unless
                # enabled, and when they are being forgotten (nothing to list).
                if port in self._history_ports:
                    keep = not self._forget_history and bool(
                        user_input.get(f"enable_{port}", False)
                    )
                else:
                    keep = port not in self._silent_ports or bool(
                        user_input.get(f"keep_{port}", True)
                    )
                self._port_configs[port] = PortConfig(
                    family="can",
                    active=keep,
                    protocol=protocol,
                    profiles=tuple(profile for profile in selected_profiles if profile in allowed_profiles),
                    # A port that ends up off keeps the name it had. It has
                    # no entity to carry a new one to its device, and a
                    # port that was only offered must not gain a name
                    name=(
                        clean_port_name(user_input.get(f"name_{port}"))
                        if keep
                        else self._port_configs[port].name
                    ),
                )

            if self._live_payload is not None:
                cached = {} if self._forget_history else self._cached_frames
                self._device_payload = _with_cached_frames(self._live_payload, cached)
                self._recorded_times = _recorded_signal_times(
                    self._live_payload,
                    cached,
                    self._cached_last_seen,
                    self._port_configs,
                    self._available_profiles,
                )
            if self._device_payload is not None:
                self._discovered_signals, _ = _classify_payload(
                    self._device_payload,
                    self._port_configs,
                    self._available_profiles,
                )
            self._recorded_only = set()
            if self._live_payload is not None and self._device_payload is not self._live_payload:
                live_signals, _ = _classify_payload(
                    self._live_payload, self._port_configs, self._available_profiles
                )
                self._recorded_only = _signal_keys(self._discovered_signals) - _signal_keys(
                    live_signals
                )
            return await self.async_step_select_signals()

        protocol_options = [
            SelectOptionDict(value=protocol_id, label=label)
            for protocol_id, label in list_can_protocol_options()
        ]

        protocol_display = dict(list_can_protocol_options())
        all_profile_options = [
            SelectOptionDict(
                value=filename,
                label=f"{profile.name} ({protocol_display.get(profile.base_protocol, profile.base_protocol)})",
            )
            for filename, profile in sorted(
                self._available_profiles.items(),
                key=lambda item: item[1].name.lower(),
            )
        ]
        all_profile_filenames = {opt["value"] for opt in all_profile_options}

        schema_dict: dict[Any, Any] = {}
        for port in active_can_ports:
            config = self._port_configs[port]
            if port in self._silent_ports:
                schema_dict[vol.Required(f"keep_{port}", default=True)] = bool
            if port in self._history_ports:
                schema_dict[vol.Required(f"enable_{port}", default=False)] = bool
            schema_dict[_port_name_field(port, self._suggested_port_name(port))] = str
            protocol_id = config.protocol or CAN_PROTOCOL_J1939
            schema_dict[vol.Required(f"protocol_{port}", default=protocol_id)] = SelectSelector(
                SelectSelectorConfig(
                    options=protocol_options,
                    multiple=False,
                    mode=SelectSelectorMode.DROPDOWN,
                )
            )
            current_profiles = [
                profile_name
                for profile_name in config.profiles
                if profile_name in all_profile_filenames
            ]
            schema_dict[vol.Optional(f"profiles_{port}", default=current_profiles)] = SelectSelector(
                SelectSelectorConfig(
                    options=all_profile_options,
                    multiple=True,
                    mode=SelectSelectorMode.LIST,
                )
            )

        if self._cached_frames:
            schema_dict[vol.Required(FORGET_HISTORY_FIELD, default=False)] = bool

        return self.async_show_form(
            step_id="configure_ports",
            data_schema=_ports_form_schema(self, schema_dict, user_input, active_can_ports),
            errors=errors,
            description_placeholders={
                "silent_ports": self._silent_ports_note(),
                "history_note": self._history_note(),
            },
        )

    async def async_step_select_signals(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        previous_selected = normalize_selected_signals(self.config_entry.data)

        if user_input is not None:
            if _options_flow_writes(self.config_entry.data) != self._entry_as_read:
                # Reconfigure, or another Configure, saved while this form was
                # open. Its ports and signals are from before that: saving
                # them would undo the change
                return self.async_abort(reason="entry_changed")
            if self._forget_history:
                coordinator = self._coordinator()
                if coordinator is not None:
                    try:
                        await coordinator.async_clear_can_catalogue()
                    except Exception:  # noqa: BLE001 - still save the options
                        _LOGGER.exception("Could not clear recorded CAN frames")
            new_data = {
                **self.config_entry.data,
                CONF_SELECTED_SIGNALS: _selected_from_input(user_input),
                CONF_PORT_CONFIGS: serialize_port_configs(self._port_configs),
            }
            self.hass.config_entries.async_update_entry(self.config_entry, data=new_data)
            await self.hass.config_entries.async_reload(self.config_entry.entry_id)
            return self.async_create_entry(title="", data={})

        if not self._available_profiles and any(
            self._port_configs.get(port_id, PortConfig("", False)).active
            for port_id in CAN_PORTS
        ):
            self._available_profiles = await self.hass.async_add_executor_job(
                discover_profiles, _profile_dir()
            )

        current_selected = set(previous_selected)
        discovered_keys = {
            signal.key for signals in self._discovered_signals.values() for signal in signals
        }
        retained = _retained_signals(
            previous_selected,
            discovered_keys,
            self._port_configs,
            self._available_profiles,
        )
        # A CAN port switched on in this run, or given another protocol, is
        # set up like a new one: its recommended signals are ticked, those
        # that only recorded frames give as well
        saved_ports = deserialize_port_configs(self.config_entry.data.get(CONF_PORT_CONFIGS))

        def protocol_of(config: PortConfig) -> str:
            # A port saved without a protocol is J1939, as Configure Ports takes it
            return config.protocol or CAN_PROTOCOL_J1939

        new_ports = {
            port_id
            for port_id in CAN_PORTS
            if (now_config := self._port_configs.get(port_id)) is not None
            and now_config.active
            and not (
                saved_ports[port_id].active
                and protocol_of(saved_ports[port_id]) == protocol_of(now_config)
            )
        }

        def on_a_new_port(signal: DiscoveredSignal) -> bool:
            parts = signal.key.split(".")
            return parts[0] == "can" and len(parts) > 1 and parts[1] in new_ports

        now = datetime.now(timezone.utc)
        seen = {key: _format_last_seen(when, now) for key, when in self._recorded_times.items()}
        choices = _signal_choices(
            self._discovered_signals,
            # On a port that was set up before, only what is selected is
            # ticked. An entry with no signal at all opens like setup, but a
            # signal only recorded frames give is not ticked for that
            lambda signal: signal.key in current_selected
            or (
                signal.default_selected
                and (
                    on_a_new_port(signal)
                    or (not current_selected and signal.key not in self._recorded_only)
                )
            ),
            current_selected,
            retained,
            seen,
        )
        recorded = sum(1 for key in choices.keys if key in seen)
        recorded_note = ""
        if recorded:
            subject = "1 signal is" if recorded == 1 else f"{recorded} signals are"
            recorded_note = (
                f"{subject} not in the live sample and listed from CAN frames recorded "
                "earlier, marked *last seen*. The value shown is from that time."
            )
        retained_note = ""
        if retained:
            subject = (
                "1 selected signal sent no data during discovery and is"
                if len(retained) == 1
                else f"{len(retained)} selected signals sent no data during discovery and are"
            )
            retained_note = (
                f"{subject} marked *not reporting now*. "
                "They stay selected; untick any you no longer want."
            )

        shown = len(choices.keys) - len(retained)
        return self.async_show_form(
            step_id="select_signals",
            data_schema=_signal_schema(choices),
            description_placeholders={
                "signal_count": str(shown),
                "device_id": self._device_id,
                "retained_note": retained_note,
                "recorded_note": recorded_note,
                "unrecognised_note": _unrecognised_note(choices),
                **_port_headings(self._port_configs),
            },
        )

    async def _async_discover(self) -> None:
        # Only this Senquip's own payload: ports and signals must not be
        # built from another device that publishes on the same topic
        device_payload = await _async_wait_for_payload(
            self.hass, self.config_entry.data[CONF_MQTT_TOPIC], str(self._device_id)
        )

        self._live_payload = device_payload
        self._load_cached_frames()
        # Ports are detected from the live sample only: recorded frames never
        # switch a port on by themselves
        self._port_configs, self._silent_ports = _merge_detected_ports(
            self._port_configs, device_payload
        )
        self._history_ports = [
            port_id
            for port_id in CAN_PORTS
            if port_id in self._cached_frames
            and (config := self._port_configs.get(port_id)) is not None
            and config.family == "can"
            and not config.active
        ]
        self._device_payload = _with_cached_frames(device_payload, self._cached_frames)
        self._discovered_signals, _ = _classify_payload(
            self._device_payload, self._port_configs, {}
        )

