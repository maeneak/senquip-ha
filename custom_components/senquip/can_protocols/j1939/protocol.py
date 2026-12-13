"""J1939 protocol adapter for generic CAN architecture."""

from __future__ import annotations

from dataclasses import replace
from typing import Any

from ...const import (
    MAX_STATE_LENGTH,
    SPN_STATE_CLASS_OVERRIDES,
    SPN_UNIT_TO_HA,
    EntityCategory,
    SensorDeviceClass,
    SensorMeta,
    SensorStateClass,
    spn_display_precision,
)
from ...can_profiles.loader import CANProfile
from ..base import (
    SIGNAL_KIND_FAULT,
    SIGNAL_KIND_MEASUREMENT,
    SIGNAL_KIND_STATE,
    SIGNAL_KIND_UNRECOGNISED,
    PortDecode,
    ProtocolDiscoveredSignal,
    ReportedFaults,
    is_all_ff_sample,
)
from .database import NOT_RECOMMENDED_SPNS, PGN_DATABASE, SPN_DATABASE
from .decoder import (
    DM1_PGN,
    DM53_PGN,
    TP_CM_PGN,
    J1939Decoder,
    dm1_fault_count_text,
    dm1_lamp_state,
)
from .overlay import merge_j1939_databases
from .undecoded import NETWORK_PGNS, undecoded_report


_DM1_META_BY_FIELD: dict[str, SensorMeta] = {
    "active_fault": SensorMeta(
        name="DM1 Active Fault", state_class=None,
    ),
    "protect_lamp": SensorMeta(
        name="DM1 Protect Lamp", state_class=None,
        entity_category=EntityCategory.DIAGNOSTIC,
    ),
    "amber_warning": SensorMeta(
        name="DM1 Amber Warning", state_class=None,
        entity_category=EntityCategory.DIAGNOSTIC,
    ),
    "red_stop": SensorMeta(
        name="DM1 Red Stop", state_class=None,
        entity_category=EntityCategory.DIAGNOSTIC,
    ),
    "mil": SensorMeta(
        name="DM1 MIL Lamp", state_class=None,
        entity_category=EntityCategory.DIAGNOSTIC,
    ),
    "active_spn": SensorMeta(
        name="DM1 Active SPN", state_class=None,
        entity_category=EntityCategory.DIAGNOSTIC,
    ),
    "active_fmi": SensorMeta(
        name="DM1 Active FMI", state_class=None,
        entity_category=EntityCategory.DIAGNOSTIC,
    ),
    "occurrence_count": SensorMeta(
        name="DM1 Occurrence Count",
        state_class=SensorStateClass.MEASUREMENT,
        entity_category=EntityCategory.DIAGNOSTIC,
    ),
    "active_fault_count": SensorMeta(
        name="DM1 Active Fault Count",
        state_class=SensorStateClass.MEASUREMENT,
    ),
}

# Each has the translation key "dm1_<field>"
_DM1_META: dict[str, SensorMeta] = {
    field: replace(meta, translation_key=f"dm1_{field}")
    for field, meta in _DM1_META_BY_FIELD.items()
}

_DM1_LAMP_FIELDS: dict[str, str] = {
    "protect": "protect_lamp",
    "amber_warning": "amber_warning",
    "red_stop": "red_stop",
    "mil": "mil",
}

# Every port-level DM1 field _combine_dm1_reports can write
_DM1_RUNTIME_FIELDS: frozenset[str] = frozenset(
    {
        *_DM1_LAMP_FIELDS.values(),
        "active_fault",
        "active_fault_count",
        "active_spn",
        "active_fmi",
        "occurrence_count",
    }
)

# The DM1 fields as the signal list offers them, in its order: the value
# shown as a sample, and whether the field is ticked
_DM1_OFFERED: tuple[tuple[str, str | int, bool], ...] = (
    ("active_fault", "No Active Fault", True),
    ("active_fault_count", 0, True),
    ("protect_lamp", "Off", True),
    ("amber_warning", "Off", True),
    ("red_stop", "Off", True),
    ("mil", "Off", False),
    ("active_spn", 0, False),
    ("active_fmi", 0, False),
    ("occurrence_count", 0, False),
)

# DM53 (active service-only DTCs): faults that light no lamp and so never
# appear in DM1. Same frame layout as DM1; exposed as two signals per port
_DM53_META_BY_FIELD: dict[str, SensorMeta] = {
    "active_fault": SensorMeta(
        name="Service-Only Fault", state_class=None,
    ),
    "active_fault_count": SensorMeta(
        name="Service-Only Fault Count",
        state_class=SensorStateClass.MEASUREMENT,
        entity_category=EntityCategory.DIAGNOSTIC,
    ),
}

# Each has the translation key "dm53_<field>"
_DM53_META: dict[str, SensorMeta] = {
    field: replace(meta, translation_key=f"dm53_{field}")
    for field, meta in _DM53_META_BY_FIELD.items()
}

# J1939-21 network management / transport frames: not data, named so they are
# recognisable among the unrecognised frames offered as raw data
_NETWORK_PGN_NAMES = NETWORK_PGNS

# What is said of a port's faults while none of its ECUs sends DM1
NO_DM1_RECEIVED = "No DM1 Received"

# When sources disagree, the port-level lamp shows the most severe state
_LAMP_SEVERITY: dict[str, int] = {"Active": 3, "Unknown": 2, "Off": 1, "Not Available": 0}



# SPN 190, engine speed: above zero means the engine is turning
ENGINE_SPEED_SPN = 190


def _raw_sample(hex_data: str) -> str:
    return hex_data[:16] + ("..." if len(hex_data) > 16 else "")


def _describe_faults(reports: list[dict[str, Any]]) -> tuple[int, list[dict[str, Any]], str]:
    """Total DTC count, single-frame reports with a fault, and a description.

    Works for any DM1-layout message (DM1, DM53). A multi-packet report only
    carries a DTC count, so its faults are counted but not described.
    """
    total = sum(report["dtc_count"] for report in reports)
    decoded = [r for r in reports if not r["multi_packet"] and r["dtc_count"] > 0]

    if total == 0:
        description = "No Active Fault"
    elif total == 1 and decoded:
        description = decoded[0]["active_fault"]
    elif decoded:
        description = dm1_fault_count_text(total, ": ") + "; ".join(
            r["active_fault"] for r in decoded
        )
    else:
        description = dm1_fault_count_text(total, " (details not decoded)")
    if len(description) > MAX_STATE_LENGTH:
        description = description[: MAX_STATE_LENGTH - 3] + "..."
    return total, decoded, description


def _combine_dm53_reports(port_id: str, reports: list[dict[str, Any]]) -> dict[str, Any]:
    """Port-level service-only fault values from the latest DM53 per source.

    With no reports (every source aged out while the port is still live) the
    state is unknown; the count is numeric and left unchanged.
    """
    prefix = f"can.{port_id}.j1939.dm53."
    if not reports:
        return {prefix + "active_fault": "No DM53 Received"}
    total, _, description = _describe_faults(reports)
    return {prefix + "active_fault": description, prefix + "active_fault_count": total}


def _dm53_report(
    decoder: J1939Decoder, port_id: str, can_id: int, hex_data: str
) -> dict[str, Any] | None:
    """Decode a DM53 frame, or a TP.CM BAM announcing one, into a report.

    Returns None for any other frame. Uses the port's DM1 SPN encoding and
    proprietary fault names, since the same ECU sends both.
    """
    _, pgn, source = decoder.extract_pgn(can_id)
    if pgn not in (DM53_PGN, TP_CM_PGN):
        return None
    try:
        data = bytes.fromhex(hex_data)
    except ValueError:
        return None
    if pgn == TP_CM_PGN:
        count = decoder.decode_dm1_bam(data, DM53_PGN)
        if count is None:
            return None
        return {
            "multi_packet": True,
            "dtc_count": count,
            "active_fault": dm1_fault_count_text(count, " (details not decoded)"),
        }
    dtc = decoder.decode_dm1(data, big_endian_spn=decoder.is_dm1_big_endian(port_id, source))
    if dtc is None:
        return None
    has_fault = not (dtc.active_spn == 0 and dtc.active_fmi == 0)
    return {
        "multi_packet": False,
        "dtc_count": 1 if has_fault else 0,
        "active_spn": dtc.active_spn,
        "active_fmi": dtc.active_fmi,
        "occurrence_count": dtc.occurrence_count,
        "active_fault": decoder.get_fault_description(
            dtc.active_spn,
            dtc.active_fmi,
            decoder.get_dm1_custom_fault_spns(port_id, source),
        ),
    }


def _combine_dm1_reports(port_id: str, reports: list[dict[str, Any]]) -> dict[str, Any]:
    """Combine the latest DM1 report from each source into port-level values.

    With no reports (every source aged out while the port is still live) the
    fault state is unknown: lamps and SPN/FMI are Unknown and the description
    says so. Fault count and occurrence count are numeric and left unchanged.
    """
    prefix = f"can.{port_id}.j1939.dm1."
    values: dict[str, Any] = {}

    if not reports:
        for field in _DM1_LAMP_FIELDS.values():
            values[prefix + field] = "Unknown"
        values[prefix + "active_fault"] = NO_DM1_RECEIVED
        values[prefix + "active_spn"] = "Unknown"
        values[prefix + "active_fmi"] = "Unknown"
        return values

    for lamp, field in _DM1_LAMP_FIELDS.items():
        states = [
            report["lamps"].get(lamp, "Unknown") if report.get("lamps") else "Unknown"
            for report in reports
        ]
        values[prefix + field] = max(states, key=lambda state: _LAMP_SEVERITY.get(state, 2))

    total, decoded, description = _describe_faults(reports)
    values[prefix + "active_fault"] = description
    values[prefix + "active_fault_count"] = total
    if decoded:
        first = decoded[0]
        values[prefix + "active_spn"] = first["active_spn"]
        values[prefix + "active_fmi"] = first["active_fmi"]
        values[prefix + "occurrence_count"] = first["occurrence_count"]
    elif total == 0:
        values[prefix + "active_spn"] = 0
        values[prefix + "active_fmi"] = 0
        values[prefix + "occurrence_count"] = 0
    else:
        # Faults are active but none could be decoded (multi-packet only).
        # 0 would mean "no fault", so report SPN/FMI as Unknown. Occurrence
        # count is a measurement (numeric only) and is left unchanged.
        values[prefix + "active_spn"] = "Unknown"
        values[prefix + "active_fmi"] = "Unknown"
    return values


class J1939CANProtocol:
    """Protocol adapter implementing J1939 decoding/discovery."""

    protocol_id = "j1939"
    display_name = "J1939"

    def build_decoder(self, profiles: list[CANProfile]) -> tuple[J1939Decoder, list[str]]:
        pgn_db, spn_db, dm1_config, errors = merge_j1939_databases(PGN_DATABASE, SPN_DATABASE, profiles)
        return J1939Decoder(pgn_db, spn_db, dm1_config), errors

    def discover_signals(
        self,
        frames: list[dict[str, Any]],
        port_id: str,
        decoder: J1939Decoder,
    ) -> list[ProtocolDiscoveredSignal]:
        discovered: list[ProtocolDiscoveredSignal] = []
        spn_index: dict[int, int] = {}  # SPN -> index of its signal
        raw_index: dict[int, int] = {}  # PGN -> index of its raw signal
        dm53_by_source: dict[int, dict[str, Any]] = {}

        for frame in frames:
            can_id = frame.get("id")
            hex_data = frame.get("data")
            if can_id is None or hex_data is None:
                continue

            _, pgn, source = decoder.extract_pgn(can_id)
            if pgn == DM1_PGN:
                continue

            dm53 = _dm53_report(decoder, port_id, can_id, hex_data)
            if dm53 is not None:
                previous = dm53_by_source.get(source)
                if previous is None or not previous["multi_packet"]:
                    dm53_by_source[source] = dm53
            if pgn == DM53_PGN:
                continue

            decoded = decoder.decode_frame(can_id, hex_data)

            if decoded:
                for spn_num, spn_value in decoded.items():
                    if spn_num in spn_index:
                        # Several sources send this SPN: use a value if any has one
                        index = spn_index[spn_num]
                        if discovered[index].sample_value is None and spn_value is not None:
                            discovered[index] = replace(
                                discovered[index],
                                sample_value=spn_value,
                                default_selected=spn_num not in NOT_RECOMMENDED_SPNS,
                            )
                        continue
                    spn_index[spn_num] = len(discovered)
                    spn_def = decoder.get_spn_def(spn_num)
                    # The name the entity will have (see resolve_signal_meta)
                    name = decoder.spn_display_name(spn_num) or f"SPN {spn_num}"
                    unit = spn_def.unit if spn_def is not None else None
                    discovered.append(
                        ProtocolDiscoveredSignal(
                            key=f"can.{port_id}.j1939.spn{spn_num}",
                            name=name,
                            sample_value=spn_value,
                            unit=unit,
                            # Recommended: it has a value, and it is not one
                            # of the signals that few want
                            default_selected=spn_value is not None
                            and spn_num not in NOT_RECOMMENDED_SPNS,
                        )
                    )
            elif pgn in raw_index:
                # One raw key per PGN even when several sources send it; show
                # a sample with data if any source has one
                index = raw_index[pgn]
                if is_all_ff_sample(discovered[index].sample_value) and not is_all_ff_sample(hex_data):
                    discovered[index] = replace(
                        discovered[index], sample_value=_raw_sample(hex_data)
                    )
            else:
                raw_index[pgn] = len(discovered)
                network = _NETWORK_PGN_NAMES.get(pgn)
                discovered.append(
                    ProtocolDiscoveredSignal(
                        key=f"can.{port_id}.j1939.raw.{pgn}",
                        name=(
                            f"{network}, PGN {pgn} (network frame)"
                            if network
                            else f"Unknown PGN {pgn} (0x{pgn:04X})"
                        ),
                        sample_value=_raw_sample(hex_data),
                        unit=None,
                        default_selected=False,
                    )
                )

        discovered.extend(
            ProtocolDiscoveredSignal(
                key=f"can.{port_id}.j1939.dm1.{field}",
                # The name the entity has
                name=_DM1_META[field].name,
                sample_value=sample,
                unit=None,
                default_selected=selected,
            )
            for field, sample, selected in _DM1_OFFERED
        )

        # Service-only faults are offered only when the ECU sends DM53
        if dm53_by_source:
            combined = _combine_dm53_reports(port_id, list(dm53_by_source.values()))
            prefix = f"can.{port_id}.j1939.dm53."
            for field, meta in _DM53_META.items():
                discovered.append(
                    ProtocolDiscoveredSignal(
                        key=prefix + field,
                        name=meta.name,
                        sample_value=combined[prefix + field],
                        unit=None,
                        default_selected=True,
                    )
                )
        return discovered

    def decode_runtime(
        self,
        frames: list[dict[str, Any]],
        port_id: str,
        selected_signals: set[str],
        decoder: J1939Decoder,
    ) -> PortDecode:
        """Decode one payload's frames on a port.

        Runs on every payload. What only a diagnostics download shows is
        built by ``describe_frames``, when one asks for it.
        """
        values, dm1_by_source, dm53_by_source, dm1_reports, has_valid_data = self._read_frames(
            frames, port_id, selected_signals, decoder, None
        )

        # Age sources on every payload; publish when this payload had DM1 or a
        # source aged out (so the last source going silent is not frozen)
        reports, dropped = decoder.dm1_tracker.update(dm1_by_source)
        if dm1_by_source or dropped:
            combined = _combine_dm1_reports(port_id, reports)
            for key, value in combined.items():
                if key in selected_signals:
                    values[key] = value

        # DM53 sources age out like DM1, so a fault cannot stick after its ECU
        # stops sending DM53 while the port stays live
        reports, dropped = decoder.dm53_tracker.update(dm53_by_source)
        if dm53_by_source or dropped:
            combined = _combine_dm53_reports(port_id, reports)
            for key, value in combined.items():
                if key in selected_signals:
                    values[key] = value

        return PortDecode(values, dm1_reports, has_valid_data)

    def describe_frames(
        self, frames: list[dict[str, Any]], port_id: str, decoder: J1939Decoder
    ) -> list[dict[str, Any]]:
        """Describe each frame of a payload for a diagnostics download.

        The same pass over the frames as ``decode_runtime`` makes, without
        the state that is carried between payloads: no DM1 or DM53 source
        is aged by it.
        """
        described: list[dict[str, Any]] = []
        self._read_frames(frames, port_id, frozenset(), decoder, described)
        return described

    def _read_frames(
        self,
        frames: list[dict[str, Any]],
        port_id: str,
        selected_signals: set[str] | frozenset[str],
        decoder: J1939Decoder,
        described: list[dict[str, Any]] | None,
    ) -> tuple[
        dict[str, Any],
        dict[int, dict[str, Any]],
        dict[int, dict[str, Any]],
        list[dict[str, Any]],
        bool,
    ]:
        """Read a payload's frames once, to decode them or to describe them.

        Returns the selected values, the DM1 report and the DM53 report of
        each source, the DM1 reports in frame order (each with its
        ``source_address``), and whether any frame carried data.

        Given a list in ``described``, a description of each frame is added
        to it. Building that is the costly part of the pass, and it is left
        out on every payload.
        """
        values: dict[str, Any] = {}
        has_valid_data = False
        # DM1 report per source address in this payload (multi-packet wins)
        dm1_by_source: dict[int, dict[str, Any]] = {}
        # DM53 (service-only DTC) report per source address in this payload
        dm53_by_source: dict[int, dict[str, Any]] = {}
        dm1_reports: list[dict[str, Any]] = []

        for frame in frames:
            can_id = frame.get("id")
            hex_data = frame.get("data")
            if can_id is None or hex_data is None:
                continue

            _, pgn, source = decoder.extract_pgn(can_id)
            pgn_def = decoder.get_pgn_info(can_id)
            # The description of this frame, when the frames are described
            frame_diag: dict[str, Any] | None = None
            if described is not None:
                frame_diag = {
                    "protocol": self.protocol_id,
                    "can_id": can_id,
                    "can_id_hex": f"0x{can_id:08X}",
                    "pgn": pgn,
                    "pgn_hex": f"0x{pgn:04X}",
                    "source_address": source,
                    "data": hex_data,
                    "known": pgn_def is not None or pgn in (DM1_PGN, DM53_PGN),
                }
                described.append(frame_diag)

            dm53 = _dm53_report(decoder, port_id, can_id, hex_data)
            if dm53 is not None:
                has_valid_data = True
                if frame_diag is not None:
                    frame_diag["known"] = True
                    frame_diag["dm53"] = dm53
                previous = dm53_by_source.get(source)
                if previous is None or not previous["multi_packet"]:
                    dm53_by_source[source] = dm53
            if pgn == DM53_PGN:
                if frame_diag is not None:
                    frame_diag["pgn_name"] = "DM53 - Active Service Only DTCs"
                    frame_diag["pgn_acronym"] = "DM53"
                continue

            if pgn == DM1_PGN:
                try:
                    dm1_bytes = bytes.fromhex(hex_data)
                except ValueError:
                    continue

                big_endian = decoder.is_dm1_big_endian(port_id, source)
                dm1 = decoder.decode_dm1(dm1_bytes, big_endian_spn=big_endian)
                if dm1 is not None:
                    has_valid_data = True
                    custom_faults = decoder.get_dm1_custom_fault_spns(port_id, source)
                    fault_desc = decoder.get_fault_description(
                        dm1.active_spn,
                        dm1.active_fmi,
                        custom_faults,
                    )
                    has_fault = not (dm1.active_spn == 0 and dm1.active_fmi == 0)
                    report = {
                        "multi_packet": False,
                        "dtc_count": 1 if has_fault else 0,
                        "active_spn": dm1.active_spn,
                        "active_fmi": dm1.active_fmi,
                        "active_fault": fault_desc,
                        "occurrence_count": dm1.occurrence_count,
                        "encoding": "big_endian" if big_endian else "little_endian",
                        "lamps": {
                            "protect": dm1_lamp_state(dm1.lamp_protect),
                            "amber_warning": dm1_lamp_state(dm1.lamp_amber),
                            "red_stop": dm1_lamp_state(dm1.lamp_red),
                            "mil": dm1_lamp_state(dm1.lamp_mil),
                        },
                    }
                    if frame_diag is not None:
                        frame_diag["pgn_name"] = "DM1 - Active DTCs"
                        frame_diag["pgn_acronym"] = "DM1"
                        frame_diag["dm1"] = report
                    dm1_reports.append({"source_address": source, **report})
                    # Payload order is CAN-ID slot order, not time order. If a
                    # source sent both a single frame and a BAM this interval,
                    # its state changed mid-interval; report the multi-packet
                    # one (more faults) and let the next payload settle it.
                    previous = dm1_by_source.get(source)
                    if previous is None or not previous["multi_packet"]:
                        dm1_by_source[source] = report
                continue

            if pgn == TP_CM_PGN:
                try:
                    dtc_count = decoder.decode_dm1_bam(bytes.fromhex(hex_data))
                except ValueError:
                    dtc_count = None
                if dtc_count is not None:
                    has_valid_data = True
                    report = {
                        "multi_packet": True,
                        "dtc_count": dtc_count,
                        "active_spn": None,
                        "active_fmi": None,
                        "active_fault": dm1_fault_count_text(dtc_count, " (details not decoded)"),
                        "occurrence_count": None,
                        "lamps": None,
                    }
                    if frame_diag is not None:
                        frame_diag["known"] = True
                        frame_diag["dm1"] = report
                    dm1_reports.append({"source_address": source, **report})
                    dm1_by_source[source] = report

            decoded = decoder.decode_frame(can_id, hex_data)
            if pgn_def is not None:
                if any(spn_value is not None for spn_value in decoded.values()):
                    has_valid_data = True
                if frame_diag is not None:
                    frame_diag["pgn_name"] = pgn_def.name
                    frame_diag["pgn_acronym"] = pgn_def.acronym
                    spns: dict[str, Any] = {}
                    for spn_num, spn_value in decoded.items():
                        spn_def = decoder.get_spn_def(spn_num)
                        spn_entry: dict[str, Any] = {"value": spn_value}
                        if spn_def is not None:
                            spn_entry["name"] = spn_def.name
                            spn_entry["unit"] = spn_def.unit
                        spns[str(spn_num)] = spn_entry
                    frame_diag["spns"] = spns

            for spn_num, spn_value in decoded.items():
                key = f"can.{port_id}.j1939.spn{spn_num}"
                if key in selected_signals and spn_value is not None:
                    values[key] = spn_value
            if not decoded:
                raw_key = f"can.{port_id}.j1939.raw.{pgn}"
                # Several sources can share a raw key; one with data wins over
                # an all-FF frame in the same payload (as in discovery)
                if raw_key in selected_signals and (
                    raw_key not in values or not is_all_ff_sample(hex_data)
                ):
                    values[raw_key] = hex_data

        return values, dm1_by_source, dm53_by_source, dm1_reports, has_valid_data

    def engine_speed(
        self, frames: list[dict[str, Any]], decoder: J1939Decoder
    ) -> float | None:
        """Engine speed in rpm from a payload's frames, or None if none report it.

        Read whether or not the signal is selected. The highest value wins
        when several ECUs report one.
        """
        speeds: list[float] = []
        for frame in frames:
            can_id = frame.get("id")
            hex_data = frame.get("data")
            if can_id is None or hex_data is None:
                continue
            pgn_def = decoder.get_pgn_info(can_id)
            if pgn_def is None or ENGINE_SPEED_SPN not in pgn_def.spns:
                continue
            value = decoder.decode_frame(can_id, hex_data).get(ENGINE_SPEED_SPN)
            if isinstance(value, (int, float)) and not isinstance(value, bool):
                speeds.append(float(value))
        return max(speeds) if speeds else None

    def describe_undecoded(
        self,
        frames: list[dict[str, Any]],
        last_seen: dict[int, Any],
        decoder: J1939Decoder,
    ) -> dict[str, Any]:
        """Unknown PGNs and undecoded bits in known PGNs, from recorded frames."""
        return undecoded_report(frames, last_seen, decoder)

    def reported_faults(self, decoder: J1939Decoder) -> ReportedFaults:
        """The faults in the latest DM1 of each ECU on the port.

        The count and the description of the port's active fault sensors,
        whether or not those are selected. An ECU that has sent no DM1 for
        a while reports none: J1939 has an active fault sent every second.
        With no ECU left the count is zero, and the description says that
        no DM1 was received. Service-only faults (DM53) light no lamp and
        are not counted.
        """
        reports = decoder.dm1_tracker.reports
        if not reports:
            return ReportedFaults(0, NO_DM1_RECEIVED)
        total, _, description = _describe_faults(reports)
        return ReportedFaults(total, description)

    def reset_runtime_state(self, decoder: J1939Decoder) -> None:
        """Forget tracked DM1 / DM53 sources (device offline / port unavailable)."""
        decoder.dm1_tracker.reset()
        decoder.dm53_tracker.reset()

    def signal_kind(self, signal_key: str, decoder: J1939Decoder) -> str:
        """Return the kind of a J1939 signal, for the lists of the flows."""
        if ".dm1." in signal_key or ".dm53." in signal_key:
            return SIGNAL_KIND_FAULT
        if ".raw." in signal_key:
            return SIGNAL_KIND_UNRECOGNISED
        try:
            spn_def = decoder.get_spn_def(int(signal_key.rsplit(".spn", 1)[1]))
        except (IndexError, ValueError):
            spn_def = None
        if spn_def is not None and spn_def.states is None and spn_def.unit:
            return SIGNAL_KIND_MEASUREMENT
        # One of a list of states, a switch, or a number that counts nothing
        return SIGNAL_KIND_STATE

    def is_signal_decodable(self, signal_key: str, decoder: J1939Decoder) -> bool:
        """Return whether the decoder can still produce values for a signal key.

        An SPN needs a definition carried by some PGN (a profile SPN is lost
        when its profile is removed, and a profile can replace the PGN that
        carried a standard SPN). A raw PGN value is only produced while
        decode_frame yields nothing for the PGN: undefined, or none of its SPNs
        defined. A DM1 / DM53 key must be a field its combiner writes.
        """
        try:
            if ".spn" in signal_key:
                return decoder.is_spn_decoded(int(signal_key.rsplit(".spn", 1)[1]))
            if ".raw." in signal_key:
                pgn = int(signal_key.rsplit(".raw.", 1)[1])
                if pgn in (DM1_PGN, DM53_PGN):
                    return False  # decoded as DM1 / DM53, never published raw
                pgn_def = decoder.get_pgn_def(pgn)
                return pgn_def is None or not any(
                    decoder.get_spn_def(spn) is not None for spn in pgn_def.spns
                )
        except ValueError:
            return False
        if ".dm1." in signal_key:
            return signal_key.rsplit(".dm1.", 1)[1] in _DM1_RUNTIME_FIELDS
        if ".dm53." in signal_key:
            return signal_key.rsplit(".dm53.", 1)[1] in _DM53_META
        return False

    def resolve_signal_meta(self, signal_key: str, decoder: J1939Decoder) -> SensorMeta:
        if ".spn" in signal_key:
            spn_num = int(signal_key.rsplit(".spn", 1)[1])
            spn_def = decoder.get_spn_def(spn_num)
            if spn_def is None:
                return SensorMeta(name=f"SPN {spn_num}")
            # Without the acronym of its message, unless two signals of
            # the port would have one name (J1939Decoder.spn_display_name)
            name = decoder.spn_display_name(spn_num) or spn_def.name
            if spn_def.states is not None:
                return SensorMeta(
                    name=name,
                    device_class=SensorDeviceClass.ENUM,
                    state_class=None,
                    unit=None,
                    options=list(spn_def.states.values()),
                )
            mapping = SPN_UNIT_TO_HA.get(spn_def.unit)
            if mapping:
                device_class, unit, state_class = mapping
            else:
                device_class, unit, state_class = (
                    None,
                    spn_def.unit or None,
                    SensorStateClass.MEASUREMENT,
                )
            state_class = SPN_STATE_CLASS_OVERRIDES.get(spn_num, state_class)
            precision = None
            if unit is not None or device_class is not None:
                # Not for a signal without a unit: its sensor may show text,
                # which Home Assistant refuses from one with a precision
                precision = spn_display_precision(
                    spn_def.resolution, spn_def.offset, spn_def.unit
                )
            return SensorMeta(
                name=name,
                device_class=device_class,
                state_class=state_class,
                unit=unit,
                suggested_display_precision=precision,
            )

        if ".raw." in signal_key:
            pgn = signal_key.rsplit(".raw.", 1)[1]
            return SensorMeta(
                name=f"PGN {pgn} (Raw)",
                state_class=None,
                translation_key="j1939_raw_pgn",
                translation_placeholders={"pgn": pgn},
            )

        if ".dm53." in signal_key:
            field = signal_key.rsplit(".dm53.", 1)[1]
            return _DM53_META.get(
                field, SensorMeta(name=f"DM53 {field}", state_class=None)
            )

        if ".dm1." in signal_key:
            field = signal_key.rsplit(".dm1.", 1)[1]
            return _DM1_META.get(
                field,
                SensorMeta(
                    name=f"DM1 {field}", state_class=None,
                    entity_category=EntityCategory.DIAGNOSTIC,
                ),
            )

        return SensorMeta(name=signal_key, state_class=None)

