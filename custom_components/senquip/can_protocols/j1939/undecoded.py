"""Find J1939 data the decoder does not interpret, from recorded frames.

Two kinds of undecoded data are reported, to show what is worth adding to
the J1939 database or a profile:

* Unknown PGNs: frames whose PGN has no definition. They are split into
  standard PGNs (look them up in the SAE J1939 Digital Annex and add them to
  ``database.py``) and proprietary PGNs (need the engine maker's interface
  document, then a profile). Network management / transport frames are left
  out, as are DM1 and DM53, which are decoded separately.
* Undecoded bits in known PGNs: bits no SPN definition covers that carry data.
  J1939 sends unused and not-available bits as 1, so an uncovered bit that is
  0 in any source's frame means a parameter the database is missing.

One sample per CAN ID is all that is recorded, so a field whose value happens
to be all 1s at that moment is not found, and nothing here says what a field
means: that still needs the Digital Annex or the maker's document.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any

from .database import PGNDefinition
from .decoder import DM1_PGN, DM53_PGN, J1939Decoder

# J1939-21 / J1939-81 network management and transport (not parameter data)
NETWORK_PGNS: dict[int, str] = {
    50944: "Extended Transport Protocol Data (ETP.DT)",
    51200: "Extended Transport Protocol Connection (ETP.CM)",
    51456: "Request2",
    51712: "Transfer",
    59392: "Acknowledgement (ACK)",
    59904: "Request",
    60160: "Transport Protocol Data (TP.DT)",
    60416: "Transport Protocol Connection (TP.CM)",
    60928: "Address Claim",
    65240: "Commanded Address",
}

# Highest 11-bit CAN identifier. Senquip reports the ID as a number only, so a
# 29-bit J1939 ID this small (priority 0, PGN 0) cannot be told apart.
MAX_11_BIT_ID = 0x7FF

_CATEGORY_ORDER = {"standard": 0, "proprietary_b": 1, "proprietary_a": 2}


def pgn_category(pgn: int) -> str:
    """Classify a PGN: network, proprietary_a, proprietary_b, data_page_1 or standard.

    J1939 reserves data page 1 (PGNs 0x10000 and up); NMEA 2000 and ISO 11783
    use it, so such a PGN is not looked up in the J1939 Digital Annex.
    """
    if pgn in NETWORK_PGNS:
        return "network"
    if pgn >= 0x10000:
        return "data_page_1"
    if pgn == 0xEF00:
        return "proprietary_a"
    if 0xFF00 <= pgn <= 0xFFFF:
        return "proprietary_b"
    return "standard"


def _covered_bits(pgn_def: PGNDefinition, decoder: J1939Decoder) -> set[int]:
    """Bit positions (0 = byte 1 bit 1) that the PGN's defined SPNs read."""
    covered: set[int] = set()
    for spn in pgn_def.spns:
        spn_def = decoder.get_spn_def(spn)
        if spn_def is None:
            continue
        start = (spn_def.start_byte - 1) * 8 + (spn_def.start_bit - 1)
        covered.update(range(start, start + spn_def.bit_length))
    return covered


def _bit_runs(bits: set[int]) -> list[tuple[int, int]]:
    """Group bit positions into contiguous (first, last) runs."""
    runs: list[tuple[int, int]] = []
    for bit in sorted(bits):
        if runs and bit == runs[-1][1] + 1:
            runs[-1] = (runs[-1][0], bit)
        else:
            runs.append((bit, bit))
    return runs


def describe_bits(first: int, last: int) -> str:
    """Name a bit run the way J1939 documents do ("byte 5", "byte 3 bits 1-4")."""
    first_byte, first_bit = divmod(first, 8)
    last_byte, last_bit = divmod(last, 8)
    if first_bit == 0 and last_bit == 7:
        if first_byte == last_byte:
            return f"byte {first_byte + 1}"
        return f"bytes {first_byte + 1}-{last_byte + 1}"
    if first_byte == last_byte:
        if first_bit == last_bit:
            return f"byte {first_byte + 1} bit {first_bit + 1}"
        return f"byte {first_byte + 1} bits {first_bit + 1}-{last_bit + 1}"
    return f"byte {first_byte + 1} bit {first_bit + 1} to byte {last_byte + 1} bit {last_bit + 1}"


def _run_value(data: bytes, first: int, last: int) -> int:
    """Raw little-endian value of a bit run, as J1939 SPNs are read."""
    return (int.from_bytes(data, "little") >> first) & ((1 << (last - first + 1)) - 1)


def _latest(current: datetime | None, seen: datetime | None) -> datetime | None:
    if seen is None:
        return current
    return seen if current is None or seen > current else current


def _is_newer(seen: datetime | None, current: datetime | None) -> bool:
    """Whether a frame seen at ``seen`` should replace one seen at ``current``."""
    return current is None or (seen is not None and seen > current)


def _source(source: int) -> str:
    return f"0x{source:02X}"


def _iso(when: datetime | None) -> str | None:
    return when.isoformat() if when else None


def undecoded_report(
    frames: list[dict[str, Any]],
    last_seen: dict[int, datetime],
    decoder: J1939Decoder,
) -> dict[str, Any]:
    """Report unknown PGNs and undecoded bits in known PGNs for one port.

    Several CAN IDs can carry one PGN from one source (another priority, or a
    PDU1 frame sent to several destinations). Each source is then represented
    by its most recently seen frame, and every field is worked out from those
    frames, so a sample always matches what is reported about it.
    """
    # PGN -> source -> (last seen, data) of the newest frame
    unknown: dict[int, dict[int, tuple[datetime | None, bytes]]] = {}
    known: dict[int, dict[int, tuple[datetime | None, bytes]]] = {}
    # 11-bit identifiers: not J1939 at all, keyed by CAN ID
    short_ids: dict[int, tuple[datetime | None, bytes]] = {}

    for frame in frames:
        can_id = frame.get("id")
        hex_data = frame.get("data")
        if not isinstance(can_id, int) or isinstance(can_id, bool) or not isinstance(hex_data, str):
            continue
        try:
            data = bytes.fromhex(hex_data)
        except ValueError:
            continue
        seen = last_seen.get(can_id)
        if can_id <= MAX_11_BIT_ID:
            if can_id not in short_ids or _is_newer(seen, short_ids[can_id][0]):
                short_ids[can_id] = (seen, data)
            continue
        _, pgn, source = decoder.extract_pgn(can_id)
        if pgn in (DM1_PGN, DM53_PGN) or pgn_category(pgn) == "network":
            continue
        target = unknown if decoder.get_pgn_def(pgn) is None else known
        by_source = target.setdefault(pgn, {})
        if source not in by_source or _is_newer(seen, by_source[source][0]):
            by_source[source] = (seen, data)

    unknown_pgns: list[dict[str, Any]] = []
    not_j1939: list[dict[str, Any]] = []
    for pgn, by_source in unknown.items():
        category = pgn_category(pgn)
        latest = None
        for seen, _ in by_source.values():
            latest = _latest(latest, seen)
        item = {
            "pgn": pgn,
            "pgn_hex": f"0x{pgn:04X}",
            "category": category,
            "sources": [_source(source) for source in sorted(by_source)],
            "samples": {_source(source): data.hex().upper() for source, (_, data) in sorted(by_source.items())},
            # 1-indexed bytes that are not 0xFF in any source's sample
            "data_bytes": sorted(
                {index + 1 for _, data in by_source.values() for index, byte in enumerate(data) if byte != 0xFF}
            ),
            "last_seen": _iso(latest),
        }
        (not_j1939 if category == "data_page_1" else unknown_pgns).append(item)
    unknown_pgns.sort(key=lambda item: (_CATEGORY_ORDER[item["category"]], item["pgn"]))
    not_j1939.sort(key=lambda item: item["pgn"])
    not_j1939.extend(
        {
            "can_id_hex": f"0x{can_id:03X}",
            "category": "11_bit_id",
            "sample": data.hex().upper(),
            "last_seen": _iso(seen),
        }
        for can_id, (seen, data) in sorted(short_ids.items())
    )

    undecoded_bits: list[dict[str, Any]] = []
    for pgn, by_source in sorted(known.items()):
        pgn_def: PGNDefinition = decoder.get_pgn_def(pgn)
        covered = _covered_bits(pgn_def, decoder)
        # Sources whose sample has a 0 in a bit no SPN covers
        with_data: dict[int, tuple[datetime | None, bytes]] = {}
        data_bits: set[int] = set()
        for source, (seen, data) in by_source.items():
            bits = {
                bit
                for bit in range(len(data) * 8)
                if bit not in covered and not (data[bit // 8] >> (bit % 8)) & 1
            }
            if bits:
                with_data[source] = (seen, data)
                data_bits |= bits
        if not with_data:
            continue
        uncovered = {
            bit for _, data in with_data.values() for bit in range(len(data) * 8) if bit not in covered
        }
        fields = [
            {
                "bits": describe_bits(first, last),
                "bit_length": last - first + 1,
                "raw_values": {
                    _source(source): _run_value(data, first, last)
                    for source, (_, data) in sorted(with_data.items())
                    if last < len(data) * 8
                },
            }
            for first, last in _bit_runs(uncovered)
            if any(first <= bit <= last for bit in data_bits)
        ]
        latest = None
        for seen, _ in with_data.values():
            latest = _latest(latest, seen)
        undecoded_bits.append(
            {
                "pgn": pgn,
                "pgn_hex": f"0x{pgn:04X}",
                "name": pgn_def.name,
                "acronym": pgn_def.acronym,
                "sources": [_source(source) for source in sorted(with_data)],
                "samples": {_source(source): data.hex().upper() for source, (_, data) in sorted(with_data.items())},
                "fields": fields,
                "last_seen": _iso(latest),
            }
        )

    return {
        "unknown_standard_pgns": [item for item in unknown_pgns if item["category"] == "standard"],
        "unknown_proprietary_pgns": [item for item in unknown_pgns if item["category"] != "standard"],
        "undecoded_bits_in_known_pgns": undecoded_bits,
        # Data page 1 PGNs (NMEA 2000 / ISO 11783) and 11-bit IDs: not J1939,
        # so the port is probably not a J1939 bus (or carries other traffic)
        "not_j1939": not_j1939,
    }
