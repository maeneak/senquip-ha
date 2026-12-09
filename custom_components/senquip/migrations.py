"""One-time config entry migrations.

Pure Python: the entity registry and config entry writes live in
``async_migrate_entry``.
"""

from __future__ import annotations

from typing import Mapping

from .can_profiles.loader import CANProfile
from .can_protocols.j1939.database import PGN_DATABASE, SPN_DATABASE
from .can_protocols.registry import get_can_protocol
from .const import CAN_PORTS, CAN_PROTOCOL_J1939, PortConfig

VEP1_PGN = 65271

# Up to 0.11.0 the built-in VEP1 (PGN 65271) table sat two bytes late: "SPN
# 167" read bytes 5-6, which J1939-71 assigns to SPN 168, and "SPN 168" read
# bytes 7-8, which are SPN 158. Signals saved under the old numbers move to
# the SPN that now reads the same bytes. Ordered so that each target is free
# before something moves onto it
VEP1_SPN_MOVES: tuple[tuple[int, int], ...] = ((168, 158), (167, 168))

# Appended to the unique ID of an entity that sat on a moved signal's new
# unique ID, to set it aside
SUPERSEDED_UNIQUE_ID_SUFFIX = ".superseded_0_11_1"


def vep1_signal_moves(
    port_configs: Mapping[str, PortConfig],
    available_profiles: Mapping[str, CANProfile],
) -> tuple[list[tuple[str, str]], list[str]]:
    """Return ``(moves, undecided)`` for the corrected VEP1 table.

    *moves* lists ``(old_key, new_key)`` for the signals to renumber. Only
    J1939 ports that decode VEP1 from the built-in table are affected. A
    profile that defines the PGN (such as the MAN profile) or one of the SPNs
    kept its own layout, so its signals stay as they are. Inactive ports with
    a remembered protocol are included, for entities left in the registry.

    *undecided* names each port left alone because a profile it uses could
    not be loaded. What that profile defines is unknown, and treating the
    port as built-in by mistake would put one signal's history into another
    signal's entity for good.
    """
    protocol = get_can_protocol(CAN_PROTOCOL_J1939)
    if protocol is None:
        return [], []

    moves: list[tuple[str, str]] = []
    undecided: list[str] = []
    for port_id in CAN_PORTS:
        config = port_configs.get(port_id)
        if config is None or config.protocol != CAN_PROTOCOL_J1939:
            continue
        missing = [name for name in config.profiles if name not in available_profiles]
        if missing:
            undecided.append(f"{port_id} (profile {', '.join(missing)} could not be loaded)")
            continue
        profiles = [
            profile
            for name in config.profiles
            if (profile := available_profiles[name]).base_protocol == CAN_PROTOCOL_J1939
        ]
        # A profile that fails validation is skipped here as it is at runtime
        decoder, _ = protocol.build_decoder(profiles)
        if decoder.get_pgn_def(VEP1_PGN) is not PGN_DATABASE.get(VEP1_PGN):
            continue
        for old_spn, new_spn in VEP1_SPN_MOVES:
            if decoder.get_spn_def(old_spn) is not SPN_DATABASE.get(old_spn):
                continue
            if decoder.get_spn_def(new_spn) is not SPN_DATABASE.get(new_spn):
                continue
            prefix = f"can.{port_id}.{CAN_PROTOCOL_J1939}.spn"
            moves.append((f"{prefix}{old_spn}", f"{prefix}{new_spn}"))
    return moves, undecided


def remap_signal_keys(selected: list[str], moves: list[tuple[str, str]]) -> list[str]:
    """Apply every move to a list of signal keys at once, keeping the order.

    Each key is looked up once, so a chain (168 -> 158, 167 -> 168) cannot
    move a key twice.
    """
    mapping = dict(moves)
    remapped: list[str] = []
    seen: set[str] = set()
    for key in selected:
        new_key = mapping.get(key, key)
        if new_key in seen:
            continue
        seen.add(new_key)
        remapped.append(new_key)
    return remapped
