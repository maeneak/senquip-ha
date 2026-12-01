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

# J1939-21 network management and transport (not parameter data)
NETWORK_PGNS: dict[int, str] = {
    59392: "Acknowledgement (ACK)",
    59904: "Request",
    60160: "Transport Protocol Data (TP.DT)",
    60416: "Transport Protocol Connection (TP.CM)",
    60928: "Address Claim",
}

_CATEGORY_ORDER = {"standard": 0, "proprietary_b": 1, "proprietary_a": 2}


def pgn_category(pgn: int) -> str:
    """Classify a PGN: network, proprietary_a, proprietary_b or standard."""
    if pgn in NETWORK_PGNS:
        return "network"
    if pgn in (0xEF00, 0x1EF00):
        return "proprietary_a"
    if 0xFF00 <= pgn <= 0xFFFF or 0x1FF00 <= pgn <= 0x1FFFF:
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


def undecoded_report(
    frames: list[dict[str, Any]],
    last_seen: dict[int, datetime],
    decoder: J1939Decoder,
) -> dict[str, Any]:
    """Report unknown PGNs and undecoded bits in known PGNs for one port."""
    unknown: dict[int, dict[str, Any]] = {}
    gaps: dict[int, dict[str, Any]] = {}
    covered_cache: dict[int, set[int]] = {}

    for frame in frames:
        can_id = frame.get("id")
        hex_data = frame.get("data")
        if not isinstance(can_id, int) or not isinstance(hex_data, str):
            continue
        try:
            data = bytes.fromhex(hex_data)
        except ValueError:
            continue
        _, pgn, source = decoder.extract_pgn(can_id)
        if pgn in (DM1_PGN, DM53_PGN) or pgn_category(pgn) == "network":
            continue
        seen = last_seen.get(can_id)
        pgn_def = decoder.get_pgn_def(pgn)

        if pgn_def is None:
            entry = unknown.setdefault(
                pgn,
                {"category": pgn_category(pgn), "sources": {}, "data_bytes": set(), "last_seen": None},
            )
            entry["sources"][source] = hex_data
            entry["data_bytes"].update(index + 1 for index, byte in enumerate(data) if byte != 0xFF)
            entry["last_seen"] = _latest(entry["last_seen"], seen)
            continue

        if pgn not in covered_cache:
            covered_cache[pgn] = _covered_bits(pgn_def, decoder)
        covered = covered_cache[pgn]
        data_bits = {
            bit
            for bit in range(len(data) * 8)
            if bit not in covered and not (data[bit // 8] >> (bit % 8)) & 1
        }
        if not data_bits:
            continue
        entry = gaps.setdefault(
            pgn,
            {"definition": pgn_def, "sources": {}, "data_bits": set(), "last_seen": None},
        )
        entry["sources"][source] = data
        entry["data_bits"].update(data_bits)
        entry["last_seen"] = _latest(entry["last_seen"], seen)

    unknown_pgns = [
        {
            "pgn": pgn,
            "pgn_hex": f"0x{pgn:04X}",
            "category": entry["category"],
            "sources": [f"0x{source:02X}" for source in sorted(entry["sources"])],
            "samples": {f"0x{source:02X}": data for source, data in sorted(entry["sources"].items())},
            # 1-indexed bytes that are not 0xFF in any source's frame
            "data_bytes": sorted(entry["data_bytes"]),
            "last_seen": entry["last_seen"].isoformat() if entry["last_seen"] else None,
        }
        for pgn, entry in sorted(
            unknown.items(), key=lambda item: (_CATEGORY_ORDER[item[1]["category"]], item[0])
        )
    ]

    undecoded_bits = []
    for pgn, entry in sorted(gaps.items()):
        pgn_def: PGNDefinition = entry["definition"]
        covered = covered_cache[pgn]
        # Report each whole uncovered run that carries data, with its raw value per source
        uncovered = {
            bit
            for data in entry["sources"].values()
            for bit in range(len(data) * 8)
            if bit not in covered
        }
        fields = []
        for first, last in _bit_runs(uncovered):
            if not any(first <= bit <= last for bit in entry["data_bits"]):
                continue
            fields.append(
                {
                    "bits": describe_bits(first, last),
                    "bit_length": last - first + 1,
                    "raw_values": {
                        f"0x{source:02X}": _run_value(data, first, last)
                        for source, data in sorted(entry["sources"].items())
                        if last < len(data) * 8
                    },
                }
            )
        undecoded_bits.append(
            {
                "pgn": pgn,
                "pgn_hex": f"0x{pgn:04X}",
                "name": pgn_def.name,
                "acronym": pgn_def.acronym,
                "sources": [f"0x{source:02X}" for source in sorted(entry["sources"])],
                "samples": {
                    f"0x{source:02X}": data.hex().upper()
                    for source, data in sorted(entry["sources"].items())
                },
                "fields": fields,
                "last_seen": entry["last_seen"].isoformat() if entry["last_seen"] else None,
            }
        )

    return {
        "unknown_standard_pgns": [item for item in unknown_pgns if item["category"] == "standard"],
        "unknown_proprietary_pgns": [item for item in unknown_pgns if item["category"] != "standard"],
        "undecoded_bits_in_known_pgns": undecoded_bits,
    }
