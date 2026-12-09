"""One-time config entry migrations.

No Home Assistant imports: the entity registry is passed in, and the config
entry and storage writes live in ``__init__.py``.
"""

from __future__ import annotations

import logging
from typing import Any, Mapping

from .can_profiles.loader import CANProfile
from .can_protocols.j1939.database import PGN_DATABASE, SPN_DATABASE
from .can_protocols.registry import get_can_protocol
from .const import CAN_PORTS, CAN_PROTOCOL_J1939, DOMAIN, PortConfig

_LOGGER = logging.getLogger(__name__)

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


# --- Entity registry unique IDs ----------------------------------------------
#
# Home Assistant writes the config entry about a second after it changes and
# the entity registry about ten seconds after. A hard stop in between would
# leave the renumbered selection with the old unique IDs: the sensors would
# come back as new entities, without their history. So the renames are saved
# as a plan first, at once, and a later start finishes or confirms them.

UNIQUE_ID_MOVES_STORE_VERSION = 1


def unique_id_moves_store_key(device_id: str) -> str:
    """Storage key of a device's planned unique ID moves."""
    return f"{DOMAIN}.unique_id_moves.{device_id}"


def plan_unique_id_moves(
    registry: Any, device_id: str, moves: list[tuple[str, str]]
) -> list[dict[str, str]]:
    """Resolve signal moves to the sensors registered for them.

    A step names its registry entry by the entry's permanent ``id``, not by
    unique ID or entity ID: both can change, and in a chain (168 -> 158,
    167 -> 168) a unique ID names a different entity once the first step is
    done. That makes a plan safe to apply more than once.
    """
    plan: list[dict[str, str]] = []
    for old_key, new_key in moves:
        entity_id = registry.async_get_entity_id("sensor", DOMAIN, f"{device_id}_{old_key}")
        if entity_id is None:
            continue
        plan.append(
            {
                "id": registry.async_get(entity_id).id,
                "entity_id": entity_id,
                "unique_id": f"{device_id}_{new_key}",
            }
        )
    return plan


def stored_unique_id_moves(stored: Any, minor_version: int | None = None) -> list[dict[str, str]]:
    """Return the usable steps of a stored plan; anything malformed is dropped.

    With *minor_version*, a plan written by another migration step is not
    returned.
    """
    if not isinstance(stored, dict):
        return []
    if minor_version is not None and stored.get("minor_version") != minor_version:
        return []
    moves = stored.get("moves")
    if not isinstance(moves, list):
        return []
    return [
        step
        for step in moves
        if isinstance(step, dict)
        and isinstance(step.get("id"), str)
        and isinstance(step.get("unique_id"), str)
    ]


def stored_signal_moves(stored: Any) -> list[tuple[str, str]] | None:
    """Return the signal moves a stored plan was made for, or None if unusable."""
    moves = stored.get("signal_moves") if isinstance(stored, dict) else None
    if not isinstance(moves, list):
        return None
    pairs: list[tuple[str, str]] = []
    for move in moves:
        if (
            not isinstance(move, (list, tuple))
            or len(move) != 2
            or not all(isinstance(key, str) for key in move)
        ):
            return None
        pairs.append((move[0], move[1]))
    return pairs


def apply_unique_id_moves(registry: Any, plan: list[dict[str, str]]) -> int:
    """Give each planned registry entry its new unique ID; return how many changed.

    Steps already done, and entries deleted since, are skipped. A rename the
    registry refuses is logged and the rest still run.
    """
    changed = 0
    for step in plan:
        entry = registry.async_get(step["id"])
        new_unique_id = step["unique_id"]
        if entry is None or entry.unique_id == new_unique_id:
            continue
        try:
            in_the_way = registry.async_get_entity_id(entry.domain, entry.platform, new_unique_id)
            if in_the_way is not None:
                # No signal continues in this entity: its key was not decoded
                # on this port before, or no longer reads the same bytes. Set
                # it aside so the moved signal's history stays in one entity
                registry.async_update_entity(
                    in_the_way, new_unique_id=f"{new_unique_id}{SUPERSEDED_UNIQUE_ID_SUFFIX}"
                )
                _LOGGER.warning(
                    "%s held the unique ID %s and was set aside for %s; it can be deleted",
                    in_the_way,
                    new_unique_id,
                    entry.entity_id,
                )
            registry.async_update_entity(entry.entity_id, new_unique_id=new_unique_id)
        except ValueError as err:
            _LOGGER.error(
                "Could not move %s from unique ID %s to %s: %s",
                entry.entity_id,
                entry.unique_id,
                new_unique_id,
                err,
            )
            continue
        _LOGGER.info(
            "Moved %s from unique ID %s to %s", entry.entity_id, entry.unique_id, new_unique_id
        )
        changed += 1
    return changed
