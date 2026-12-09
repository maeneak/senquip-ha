"""One-time config entry migrations.

No Home Assistant imports: the entity registry is passed in, and the config
entry and storage writes live in ``__init__.py``.
"""

from __future__ import annotations

import itertools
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

# Appended, with a number, to the unique ID of an entity that sat on a moved
# signal's new unique ID, to set it aside
SUPERSEDED_UNIQUE_ID_SUFFIX = ".superseded_"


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
# come back as new entities, without their history. So a migration step saves
# its renames as a plan first, at once, and a later start finishes or confirms
# them. Each step has its own plan file.

UNIQUE_ID_MOVES_STORE_VERSION = 1

# Config entry minor versions whose migration renames unique IDs, oldest first
UNIQUE_ID_MOVE_STEPS: tuple[int, ...] = (2,)


def unique_id_moves_store_key(device_id: str, minor_version: int) -> str:
    """Storage key of the unique ID moves one migration step planned for a device."""
    return f"{DOMAIN}.unique_id_moves.{device_id}.{minor_version}"


def plan_unique_id_moves(
    registry: Any, device_id: str, moves: list[tuple[str, str]]
) -> list[dict[str, str]]:
    """Resolve signal moves to the sensors registered for them.

    A step names its registry entry by the entry's permanent ``id``, not by
    unique ID or entity ID: both can change, and in a chain (168 -> 158,
    167 -> 168) a unique ID names a different entity once the first step is
    done. ``from`` is the unique ID the entry has now; a step only applies
    while the entry still has it, so a plan can be applied again and plans of
    several migration steps do not undo each other.
    """
    plan: list[dict[str, str]] = []
    for old_key, new_key in moves:
        old_unique_id = f"{device_id}_{old_key}"
        entity_id = registry.async_get_entity_id("sensor", DOMAIN, old_unique_id)
        if entity_id is None:
            continue
        plan.append(
            {
                "id": registry.async_get(entity_id).id,
                "entity_id": entity_id,
                "from": old_unique_id,
                "unique_id": f"{device_id}_{new_key}",
            }
        )
    return plan


def stored_unique_id_moves(stored: Any, entry_id: str) -> list[dict[str, str]]:
    """Return the usable steps of a stored plan made for this config entry.

    A plan of another entry is left over from a device that was removed and
    added again; its registry entries are gone. Anything malformed is dropped.
    """
    if not isinstance(stored, dict) or stored.get("entry_id") != entry_id:
        return []
    moves = stored.get("moves")
    if not isinstance(moves, list):
        return []
    return [
        step
        for step in moves
        if isinstance(step, dict)
        and all(isinstance(step.get(field), str) for field in ("id", "from", "unique_id"))
    ]


def resumable_plan(
    stored: Any, entry_id: str, registry: Any
) -> tuple[list[tuple[str, str]], list[str], list[dict[str, str]]] | None:
    """Return ``(signal_moves, undecided, plan)`` of a stored plan to carry on with.

    A migration that runs again finds the plan of its interrupted run. It
    must carry on with it when the registry already holds some of its
    renames: planning again from the unique IDs would move those sensors a
    second time. With none of them in the registry nothing has been done, and
    the plan may be out of date (the ports or sensors changed on an older
    version in between), so None is returned and the migration plans afresh.
    None also for a plan of another entry or an incomplete one: the selection
    has to follow the same signal moves as the registry.
    """
    plan = stored_unique_id_moves(stored, entry_id)
    if not plan or len(plan) != len(stored["moves"]):
        return None
    signal_moves = stored.get("signal_moves")
    if not isinstance(signal_moves, list):
        return None
    pairs: list[tuple[str, str]] = []
    for move in signal_moves:
        if (
            not isinstance(move, (list, tuple))
            or len(move) != 2
            or not all(isinstance(key, str) for key in move)
        ):
            return None
        pairs.append((move[0], move[1]))
    if not any(
        (entry := registry.async_get(step["id"])) is not None
        and entry.unique_id == step["unique_id"]
        for step in plan
    ):
        return None
    undecided = stored.get("undecided")
    if not isinstance(undecided, list):
        undecided = []
    return pairs, [port for port in undecided if isinstance(port, str)], plan


def _unused_unique_id(registry: Any, domain: str, platform: str, unique_id: str) -> str:
    """Return a unique ID nothing uses, to set aside the entity on *unique_id*."""
    for number in itertools.count(1):
        candidate = f"{unique_id}{SUPERSEDED_UNIQUE_ID_SUFFIX}{number}"
        if registry.async_get_entity_id(domain, platform, candidate) is None:
            return candidate
    raise AssertionError("unreachable")


def apply_unique_id_moves(registry: Any, plan: list[dict[str, str]]) -> tuple[int, int]:
    """Give each planned registry entry its new unique ID.

    Returns ``(changed, pending)``. A step is skipped when its entry was
    deleted or no longer has the unique ID the step starts from (already
    moved, moved on by a later migration, or set aside). A rename the
    registry refuses is logged, counted as pending, and the rest still run.
    """
    changed = 0
    pending = 0
    for step in plan:
        entry = registry.async_get(step["id"])
        if entry is None or entry.unique_id != step["from"]:
            continue
        new_unique_id = step["unique_id"]
        try:
            in_the_way = registry.async_get_entity_id(entry.domain, entry.platform, new_unique_id)
            if in_the_way is not None:
                # No signal continues in this entity: its key was not decoded
                # on this port before, or no longer reads the same bytes. Set
                # it aside so the moved signal's history stays in one entity
                registry.async_update_entity(
                    in_the_way,
                    new_unique_id=_unused_unique_id(
                        registry, entry.domain, entry.platform, new_unique_id
                    ),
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
            pending += 1
            continue
        _LOGGER.info(
            "Moved %s from unique ID %s to %s", entry.entity_id, entry.unique_id, new_unique_id
        )
        changed += 1
    return changed, pending
