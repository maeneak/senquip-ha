"""VEP1 (PGN 65271) decoded to the J1939-71 layout, and the 0.11.1 migration.

Up to 0.11.0 the built-in table sat two bytes late, so the battery voltage the
Cummins gensets send in bytes 5-6 (SPN 168) was offered as "Charging System
Potential" (SPN 167). Frames are verbatim from the boat.
"""

import asyncio
import logging
from pathlib import Path
from types import SimpleNamespace

import pytest

import custom_components.senquip as integration
from custom_components.senquip import (
    _async_finish_unique_id_moves,
    async_migrate_entry,
    async_remove_entry,
)
from custom_components.senquip.can_profiles.loader import CANProfile, discover_profiles
from custom_components.senquip.can_protocols.registry import get_can_protocol
from custom_components.senquip.config_flow import SenquipConfigFlow
from custom_components.senquip.const import (
    CONF_DEVICE_ID,
    CONF_PORT_CONFIGS,
    CONF_SELECTED_SIGNALS,
    CONFIG_ENTRY_MINOR_VERSION,
    CONFIG_ENTRY_VERSION,
    PortConfig,
    SensorDeviceClass,
    build_default_port_configs,
    serialize_port_configs,
)
from custom_components.senquip.migrations import (
    SUPERSEDED_UNIQUE_ID_SUFFIX,
    remap_signal_keys,
    unique_id_moves_store_key,
    vep1_signal_moves,
)
from tests.ha_stubs import ENTITY_REGISTRY, ConfigEntry, ConfigEntryNotReady, Store

J1939 = get_can_protocol("j1939")
BASE, _ = J1939.build_decoder([])
PROFILES = discover_profiles(
    Path(__file__).resolve().parent.parent / "custom_components" / "senquip" / "can_profiles"
)
MAN_PROFILE = "man_d2862.json"
MAN, _ = J1939.build_decoder([PROFILES[MAN_PROFILE]])

VEP1 = 0x18FEF700
PORT_GENSET_VEP1 = "FFFFFFFF4702FFFF"  # battery 29.15 V in bytes 5-6 only
PORT_MAN_VEP1 = "FFFF3002FFFF1F02"  # alternator 28.0 V, switched battery 27.15 V

DEVICE = "HD2EKH27F"
GENSET_OLD = "can.can1.j1939.spn167"
GENSET_BATTERY = "can.can1.j1939.spn168"
GENSET_KEYSWITCH = "can.can1.j1939.spn158"
MAN_ALTERNATOR = "can.can2.j1939.spn167"
MAN_BATTERY = "can.can2.j1939.spn168"


# --- Decoding ---------------------------------------------------------------


def test_cummins_battery_voltage_is_spn_168():
    assert BASE.decode_frame(VEP1, PORT_GENSET_VEP1) == {
        114: None,
        115: None,
        167: None,
        168: 29.15,
        158: None,
    }


def test_voltages_at_their_j1939_bytes():
    decoded = BASE.decode_frame(VEP1, PORT_MAN_VEP1)
    assert decoded[167] == 28.0
    assert decoded[168] is None
    assert decoded[158] == 27.15


def test_currents_are_one_byte_each():
    # 0x87 = 135 - 125 offset = 10 A net; 0x32 = 50 A alternator, no offset
    decoded = BASE.decode_frame(VEP1, "8732FFFFFFFFFFFF")
    assert decoded[114] == 10
    assert decoded[115] == 50
    assert BASE.decode_frame(VEP1, "FEFFFFFFFFFFFFFF")[114] is None


def test_genset_battery_signal_at_runtime():
    values, _, valid = J1939.decode_runtime(
        [{"id": VEP1, "data": PORT_GENSET_VEP1}], "can1", {GENSET_BATTERY, GENSET_OLD}, BASE
    )
    assert valid
    # Bytes 3-4 are not available on the genset, so the old key has no value
    assert values == {GENSET_BATTERY: 29.15}


def test_signal_names_and_classes():
    battery = J1939.resolve_signal_meta(GENSET_BATTERY, BASE)
    assert battery.name == "Battery Potential (VEP1)"
    assert battery.device_class == SensorDeviceClass.VOLTAGE
    assert J1939.resolve_signal_meta(GENSET_OLD, BASE).name == "Charging System Potential (VEP1)"
    assert (
        J1939.resolve_signal_meta(GENSET_KEYSWITCH, BASE).name
        == "Keyswitch Battery Potential (VEP1)"
    )
    assert (
        J1939.resolve_signal_meta("can.can1.j1939.spn114", BASE).device_class
        == SensorDeviceClass.CURRENT
    )


def test_discovery_offers_only_the_battery_voltage_on_a_genset():
    by_key = {
        signal.key: signal
        for signal in J1939.discover_signals([{"id": VEP1, "data": PORT_GENSET_VEP1}], "can1", BASE)
    }
    assert by_key[GENSET_BATTERY].sample_value == 29.15
    assert by_key[GENSET_BATTERY].default_selected is True
    assert by_key[GENSET_OLD].default_selected is False
    assert by_key[GENSET_KEYSWITCH].default_selected is False


def test_man_profile_keeps_its_own_layout():
    assert MAN.decode_frame(VEP1, PORT_MAN_VEP1) == {167: 28.0, 168: 27.15}
    assert not MAN.is_spn_decoded(158)


# --- Which signals move -----------------------------------------------------


def _port_configs(**can_ports: PortConfig) -> dict[str, PortConfig]:
    """Port configs with the given CAN ports; the others have no protocol."""
    configs = build_default_port_configs({"internal": True})
    no_protocol = PortConfig(family="can", active=False)
    configs.update({"can1": no_protocol, "can2": no_protocol, **can_ports})
    return configs


def _j1939(*profiles: str, active: bool = True) -> PortConfig:
    return PortConfig(family="can", active=active, protocol="j1939", profiles=profiles)


def test_only_ports_on_the_built_in_table_move():
    moves, undecided = vep1_signal_moves(
        _port_configs(can1=_j1939(), can2=_j1939(MAN_PROFILE)), PROFILES
    )
    # 168 -> 158 first, so 167 -> 168 lands on a free key
    assert moves == [(GENSET_BATTERY, GENSET_KEYSWITCH), (GENSET_OLD, GENSET_BATTERY)]
    assert undecided == []


def test_inactive_port_with_remembered_protocol_moves():
    # Its entities stay in the registry and come back when the port does
    moves, _ = vep1_signal_moves(_port_configs(can1=_j1939(active=False)), PROFILES)
    assert moves == [(GENSET_BATTERY, GENSET_KEYSWITCH), (GENSET_OLD, GENSET_BATTERY)]


def test_ports_without_j1939_do_not_move():
    configs = _port_configs(can1=PortConfig(family="can", active=True, protocol="nmea2000"))
    assert vep1_signal_moves(configs, PROFILES) == ([], [])


def test_a_port_whose_profile_cannot_be_loaded_is_left_alone():
    # The profile may define VEP1 itself, as the MAN one does: do not guess
    moves, undecided = vep1_signal_moves(
        _port_configs(can1=_j1939(), can2=_j1939(MAN_PROFILE, "gone.json")), PROFILES
    )
    assert moves == [(GENSET_BATTERY, GENSET_KEYSWITCH), (GENSET_OLD, GENSET_BATTERY)]
    assert undecided == ["can2 (profile gone.json could not be loaded)"]


def test_a_profile_for_another_protocol_is_ignored_as_at_runtime():
    other = CANProfile(
        filename="other.json", name="Other", base_protocol="nmea2000", description="", protocol_data={}
    )
    moves, undecided = vep1_signal_moves(
        _port_configs(can1=_j1939("other.json")), {"other.json": other}
    )
    assert moves == [(GENSET_BATTERY, GENSET_KEYSWITCH), (GENSET_OLD, GENSET_BATTERY)]
    assert undecided == []


def test_a_profile_that_already_had_the_standard_layout_does_not_move():
    spn = {
        "name": "Battery Potential",
        "pgn": 65271,
        "start_byte": 5,
        "start_bit": 1,
        "bit_length": 16,
        "resolution": 0.05,
        "offset": 0,
        "unit": "V",
    }
    profile = CANProfile(
        filename="own_vep1.json",
        name="Own VEP1",
        base_protocol="j1939",
        description="",
        protocol_data={
            "j1939": {
                "pgns": {
                    "65271": {
                        "name": "Vehicle Electrical Power 1",
                        "acronym": "VEP1",
                        "length": 8,
                        "spns": [168],
                    }
                },
                "spns": {"168": spn},
            }
        },
    )
    configs = _port_configs(can1=_j1939("own_vep1.json"))
    assert vep1_signal_moves(configs, {"own_vep1.json": profile}) == ([], [])


def test_remap_moves_each_key_once():
    moves = [(GENSET_BATTERY, GENSET_KEYSWITCH), (GENSET_OLD, GENSET_BATTERY)]
    selected = ["internal.main.vin", GENSET_OLD, GENSET_BATTERY, MAN_ALTERNATOR, MAN_BATTERY]
    assert remap_signal_keys(selected, moves) == [
        "internal.main.vin",
        GENSET_BATTERY,
        GENSET_KEYSWITCH,
        MAN_ALTERNATOR,
        MAN_BATTERY,
    ]


def test_remap_drops_a_duplicate_target():
    moves = [(GENSET_OLD, GENSET_BATTERY)]
    assert remap_signal_keys([GENSET_BATTERY, GENSET_OLD], moves) == [GENSET_BATTERY]


# --- async_migrate_entry ----------------------------------------------------


class _Hass:
    """One run of Home Assistant: ``data`` starts empty at every start."""

    def __init__(self) -> None:
        self.data = {}
        self.config_entries = SimpleNamespace(async_update_entry=self._update_entry)

    async def async_add_executor_job(self, func, *args):
        return func(*args)

    @staticmethod
    def _update_entry(entry, *, data, version, minor_version) -> bool:
        entry.data = data
        entry.version = version
        entry.minor_version = minor_version
        return True


@pytest.fixture(autouse=True)
def _empty_registry_and_storage():
    ENTITY_REGISTRY.clear()
    Store.saved.clear()
    yield
    ENTITY_REGISTRY.clear()
    Store.saved.clear()


def _entry(selected: list[str], **kwargs) -> ConfigEntry:
    return ConfigEntry(
        data={
            CONF_DEVICE_ID: DEVICE,
            CONF_SELECTED_SIGNALS: list(selected),
            CONF_PORT_CONFIGS: serialize_port_configs(
                _port_configs(can1=_j1939(), can2=_j1939(MAN_PROFILE))
            ),
        },
        **kwargs,
    )


def _register(**entities: str) -> None:
    for name, signal_key in entities.items():
        ENTITY_REGISTRY.entities[f"sensor.{name}"] = ("sensor", "senquip", f"{DEVICE}_{signal_key}")


def _unique_ids() -> dict[str, str]:
    return {
        entity_id: unique_id.removeprefix(f"{DEVICE}_")
        for entity_id, (_, _, unique_id) in ENTITY_REGISTRY.entities.items()
    }


def _migrate(entry: ConfigEntry, hass: _Hass | None = None) -> bool:
    return asyncio.run(async_migrate_entry(hass or _Hass(), entry))


def _start(entry: ConfigEntry, hass: _Hass | None = None) -> None:
    """The part of setup that finishes or confirms planned unique ID moves."""
    asyncio.run(_async_finish_unique_id_moves(hass or _Hass(), entry))


PLAN_KEY = unique_id_moves_store_key(DEVICE, 2)


def test_config_flow_saves_new_entries_at_the_current_version():
    assert SenquipConfigFlow.VERSION == CONFIG_ENTRY_VERSION == 1
    assert SenquipConfigFlow.MINOR_VERSION == CONFIG_ENTRY_MINOR_VERSION == 2


def test_genset_entity_keeps_its_entity_id_and_moves_to_spn_168():
    selected = ["internal.main.vin", "can.can1.j1939.spn190", GENSET_OLD, MAN_ALTERNATOR, MAN_BATTERY]
    entry = _entry(selected)
    _register(
        genset_charging_system_potential_vep1=GENSET_OLD,
        man_alternator=MAN_ALTERNATOR,
        man_battery=MAN_BATTERY,
    )

    assert _migrate(entry) is True

    assert entry.data[CONF_SELECTED_SIGNALS] == [
        "internal.main.vin",
        "can.can1.j1939.spn190",
        GENSET_BATTERY,
        MAN_ALTERNATOR,
        MAN_BATTERY,
    ]
    assert (entry.version, entry.minor_version) == (1, 2)
    assert _unique_ids() == {
        "sensor.genset_charging_system_potential_vep1": GENSET_BATTERY,
        "sensor.man_alternator": MAN_ALTERNATOR,
        "sensor.man_battery": MAN_BATTERY,
    }


def test_both_old_signals_selected():
    entry = _entry([GENSET_OLD, GENSET_BATTERY])
    # Registered 167 first: it must still wait for 168 to move out of the way
    _register(old_167=GENSET_OLD, old_168=GENSET_BATTERY)

    assert _migrate(entry) is True

    assert entry.data[CONF_SELECTED_SIGNALS] == [GENSET_BATTERY, GENSET_KEYSWITCH]
    assert _unique_ids() == {
        "sensor.old_167": GENSET_BATTERY,
        "sensor.old_168": GENSET_KEYSWITCH,
    }


def test_migration_runs_once():
    entry = _entry([GENSET_OLD])
    _register(genset=GENSET_OLD)
    _migrate(entry)

    assert _migrate(entry) is True

    assert entry.data[CONF_SELECTED_SIGNALS] == [GENSET_BATTERY]
    assert _unique_ids() == {"sensor.genset": GENSET_BATTERY}


def test_unregistered_entities_are_not_needed():
    entry = _entry([GENSET_OLD])

    assert _migrate(entry) is True

    assert entry.data[CONF_SELECTED_SIGNALS] == [GENSET_BATTERY]
    assert _unique_ids() == {}


def test_entity_on_the_new_unique_id_is_set_aside():
    entry = _entry([GENSET_OLD, GENSET_BATTERY])
    # A leftover spn158 entity: nothing on this port decoded that key before
    _register(old_167=GENSET_OLD, old_168=GENSET_BATTERY, stray_158=GENSET_KEYSWITCH)

    assert _migrate(entry) is True

    assert entry.data[CONF_SELECTED_SIGNALS] == [GENSET_BATTERY, GENSET_KEYSWITCH]
    assert _unique_ids() == {
        "sensor.old_167": GENSET_BATTERY,
        "sensor.old_168": GENSET_KEYSWITCH,
        "sensor.stray_158": GENSET_KEYSWITCH + SUPERSEDED_UNIQUE_ID_SUFFIX + "1",
    }


def test_setting_aside_picks_a_unique_id_that_is_free():
    entry = _entry([GENSET_BATTERY])
    _register(
        old_168=GENSET_BATTERY,
        stray_158=GENSET_KEYSWITCH,
        set_aside_before=GENSET_KEYSWITCH + SUPERSEDED_UNIQUE_ID_SUFFIX + "1",
    )

    assert _migrate(entry) is True

    assert _unique_ids() == {
        "sensor.old_168": GENSET_KEYSWITCH,
        "sensor.stray_158": GENSET_KEYSWITCH + SUPERSEDED_UNIQUE_ID_SUFFIX + "2",
        "sensor.set_aside_before": GENSET_KEYSWITCH + SUPERSEDED_UNIQUE_ID_SUFFIX + "1",
    }


def test_a_rename_the_registry_refuses_does_not_stop_the_migration(caplog, monkeypatch):
    entry = _entry([GENSET_OLD, GENSET_BATTERY])
    _register(old_167=GENSET_OLD, old_168=GENSET_BATTERY)
    update = ENTITY_REGISTRY.async_update_entity

    def refuse_old_168(entity_id, *, new_unique_id):
        if entity_id == "sensor.old_168" and new_unique_id.endswith("spn158"):
            raise ValueError("refused")
        update(entity_id, new_unique_id=new_unique_id)

    monkeypatch.setattr(ENTITY_REGISTRY, "async_update_entity", refuse_old_168)

    with caplog.at_level(logging.ERROR, logger="custom_components.senquip"):
        assert _migrate(entry) is True

    assert entry.data[CONF_SELECTED_SIGNALS] == [GENSET_BATTERY, GENSET_KEYSWITCH]
    assert entry.minor_version == 2
    assert "Could not move sensor.old_168" in caplog.text
    # 167 -> 168 still goes through: old_168 is in its way and is set aside
    assert _unique_ids() == {
        "sensor.old_167": GENSET_BATTERY,
        "sensor.old_168": GENSET_BATTERY + SUPERSEDED_UNIQUE_ID_SUFFIX + "1",
    }


def test_port_with_a_missing_profile_keeps_its_signals(caplog):
    # can2 names the MAN profile and one that is gone; can1 is still migrated
    entry = _entry([GENSET_OLD, MAN_ALTERNATOR, MAN_BATTERY])
    entry.data[CONF_PORT_CONFIGS] = serialize_port_configs(
        _port_configs(can1=_j1939(), can2=_j1939("gone.json"))
    )
    _register(genset=GENSET_OLD, man_alternator=MAN_ALTERNATOR, man_battery=MAN_BATTERY)

    with caplog.at_level(logging.WARNING, logger="custom_components.senquip"):
        assert _migrate(entry) is True

    assert entry.data[CONF_SELECTED_SIGNALS] == [GENSET_BATTERY, MAN_ALTERNATOR, MAN_BATTERY]
    assert entry.minor_version == 2
    assert _unique_ids() == {
        "sensor.genset": GENSET_BATTERY,
        "sensor.man_alternator": MAN_ALTERNATOR,
        "sensor.man_battery": MAN_BATTERY,
    }
    assert "can2 (profile gone.json could not be loaded)" in caplog.text


def test_entry_from_a_newer_minor_version_is_left_alone():
    entry = _entry([GENSET_OLD], minor_version=3)
    _register(genset=GENSET_OLD)

    assert _migrate(entry) is True

    assert entry.data[CONF_SELECTED_SIGNALS] == [GENSET_OLD]
    assert entry.minor_version == 3
    assert _unique_ids() == {"sensor.genset": GENSET_OLD}


def test_entry_from_a_newer_major_version_is_refused():
    entry = _entry([GENSET_OLD], version=2)
    _register(genset=GENSET_OLD)

    assert _migrate(entry) is False

    assert entry.data[CONF_SELECTED_SIGNALS] == [GENSET_OLD]
    assert _unique_ids() == {"sensor.genset": GENSET_OLD}


# --- A hard stop during the upgrade -----------------------------------------
#
# Home Assistant writes the config entry about a second after it changes and
# the entity registry about ten seconds after. The renames are saved as a
# plan first, so a start after a hard stop can finish them.


def _lose_registry_changes(**entities: str) -> None:
    """Put unique IDs back, as if the registry had not been written."""
    for name, signal_key in entities.items():
        ENTITY_REGISTRY.entities[f"sensor.{name}"] = ("sensor", "senquip", f"{DEVICE}_{signal_key}")


def test_plan_is_saved_and_kept_for_the_run_that_made_it():
    entry = _entry([GENSET_OLD, GENSET_BATTERY])
    _register(old_167=GENSET_OLD, old_168=GENSET_BATTERY)
    hass = _Hass()

    _migrate(entry, hass)

    plan = Store.saved[PLAN_KEY]
    assert PLAN_KEY == f"senquip.unique_id_moves.{DEVICE}.2"
    assert plan["entry_id"] == entry.entry_id
    assert plan["signal_moves"] == [
        [GENSET_BATTERY, GENSET_KEYSWITCH],
        [GENSET_OLD, GENSET_BATTERY],
    ]
    assert [(step["entity_id"], step["from"], step["unique_id"]) for step in plan["moves"]] == [
        ("sensor.old_168", f"{DEVICE}_{GENSET_BATTERY}", f"{DEVICE}_{GENSET_KEYSWITCH}"),
        ("sensor.old_167", f"{DEVICE}_{GENSET_OLD}", f"{DEVICE}_{GENSET_BATTERY}"),
    ]
    # Setup in the same run: the registry may not be on disk yet
    _start(entry, hass)
    assert PLAN_KEY in Store.saved


def test_no_plan_without_registered_sensors():
    entry = _entry([GENSET_OLD])

    _migrate(entry)

    assert PLAN_KEY not in Store.saved


def test_next_start_confirms_the_renames_and_deletes_the_plan():
    entry = _entry([GENSET_OLD])
    _register(genset=GENSET_OLD)
    _migrate(entry)

    _start(entry)

    assert PLAN_KEY not in Store.saved
    assert _unique_ids() == {"sensor.genset": GENSET_BATTERY}


def test_hard_stop_before_the_registry_was_written(caplog):
    entry = _entry([GENSET_OLD, GENSET_BATTERY])
    _register(old_167=GENSET_OLD, old_168=GENSET_BATTERY)
    _migrate(entry)
    # The entry was written (minor 2, renumbered), the registry was not
    _lose_registry_changes(old_167=GENSET_OLD, old_168=GENSET_BATTERY)
    restarted = _Hass()

    with caplog.at_level(logging.WARNING, logger="custom_components.senquip"):
        _start(entry, restarted)

    assert _unique_ids() == {
        "sensor.old_167": GENSET_BATTERY,
        "sensor.old_168": GENSET_KEYSWITCH,
    }
    assert "completed 2 sensor unique ID change(s)" in caplog.text
    # Kept until a later start finds the registry right, also across a reload
    _start(entry, restarted)
    assert PLAN_KEY in Store.saved
    _start(entry)
    assert PLAN_KEY not in Store.saved
    assert _unique_ids() == {
        "sensor.old_167": GENSET_BATTERY,
        "sensor.old_168": GENSET_KEYSWITCH,
    }


@pytest.mark.parametrize("registry_was_written", [False, True])
def test_hard_stop_before_the_entry_was_written(registry_was_written):
    selected = [GENSET_OLD, GENSET_BATTERY]
    _register(old_167=GENSET_OLD, old_168=GENSET_BATTERY)
    _migrate(_entry(selected))
    if not registry_was_written:
        _lose_registry_changes(old_167=GENSET_OLD, old_168=GENSET_BATTERY)
    # The entry on disk is still the old one, so the migration runs again
    entry = _entry(selected)

    assert _migrate(entry) is True

    # Planning again from the unique IDs would have moved old_167 on to 158
    assert _unique_ids() == {
        "sensor.old_167": GENSET_BATTERY,
        "sensor.old_168": GENSET_KEYSWITCH,
    }
    assert entry.data[CONF_SELECTED_SIGNALS] == [GENSET_BATTERY, GENSET_KEYSWITCH]
    assert entry.minor_version == 2


def test_rerun_keeps_the_decision_the_plan_was_made_with(caplog):
    selected = [GENSET_OLD]
    _register(genset=GENSET_OLD)
    _migrate(_entry(selected))
    # Hard stop before the entry was written; at the next start can1 names a
    # profile that cannot be loaded, so the port would now be left alone
    entry = _entry(selected)
    entry.data[CONF_PORT_CONFIGS] = serialize_port_configs(
        _port_configs(can1=_j1939("gone.json"), can2=_j1939(MAN_PROFILE))
    )

    with caplog.at_level(logging.WARNING, logger="custom_components.senquip"):
        assert _migrate(entry) is True

    # The registry already follows the plan, so the selection must too
    assert _unique_ids() == {"sensor.genset": GENSET_BATTERY}
    assert entry.data[CONF_SELECTED_SIGNALS] == [GENSET_BATTERY]
    assert "were not renumbered" not in caplog.text


def test_plan_follows_the_registry_entry_not_the_entity_id():
    entry = _entry([GENSET_OLD])
    _register(genset=GENSET_OLD)
    _migrate(entry)
    # The user frees the entity ID, then selects the new spn167: a different
    # registry entry now has the planned entity ID and the old unique ID
    ENTITY_REGISTRY.entities["sensor.battery"] = ENTITY_REGISTRY.entities.pop("sensor.genset")
    ENTITY_REGISTRY._ids["sensor.battery"] = ENTITY_REGISTRY._ids.pop("sensor.genset")
    _register(genset=GENSET_OLD)

    _start(entry)

    assert _unique_ids() == {"sensor.battery": GENSET_BATTERY, "sensor.genset": GENSET_OLD}
    assert PLAN_KEY not in Store.saved


def test_deleted_sensor_is_skipped():
    entry = _entry([GENSET_OLD])
    _register(genset=GENSET_OLD)
    _migrate(entry)
    ENTITY_REGISTRY.clear()

    _start(entry)

    assert _unique_ids() == {}
    assert PLAN_KEY not in Store.saved


@pytest.mark.parametrize(
    "stored",
    [
        "not a plan",
        {},
        {"entry_id": "test_entry", "moves": "none"},
        {"entry_id": "test_entry", "moves": [1, {"id": 3}, {"id": "x", "unique_id": "y"}]},
    ],
)
def test_malformed_plan_is_dropped(stored):
    entry = _entry([GENSET_BATTERY], minor_version=2)
    _register(genset=GENSET_BATTERY)
    Store.saved[PLAN_KEY] = stored

    _start(entry)

    assert _unique_ids() == {"sensor.genset": GENSET_BATTERY}
    assert PLAN_KEY not in Store.saved


def _leftover_plan_of_a_removed_entry() -> None:
    """The device was upgraded once, then removed and added again on 0.11.0."""
    first = _entry([GENSET_OLD, GENSET_BATTERY], entry_id="first_entry")
    _register(first_167=GENSET_OLD, first_168=GENSET_BATTERY)
    _migrate(first)
    ENTITY_REGISTRY.clear()
    _register(new_167=GENSET_OLD, new_168=GENSET_BATTERY)


def test_migration_does_not_reuse_the_plan_of_a_removed_entry():
    _leftover_plan_of_a_removed_entry()
    entry = _entry([GENSET_OLD, GENSET_BATTERY])

    assert _migrate(entry) is True

    # The old plan names registry entries that are gone: plan again
    assert _unique_ids() == {"sensor.new_167": GENSET_BATTERY, "sensor.new_168": GENSET_KEYSWITCH}
    assert entry.data[CONF_SELECTED_SIGNALS] == [GENSET_BATTERY, GENSET_KEYSWITCH]
    assert Store.saved[PLAN_KEY]["entry_id"] == entry.entry_id


def test_setup_deletes_the_plan_of_a_removed_entry():
    _leftover_plan_of_a_removed_entry()
    entry = _entry([GENSET_OLD, GENSET_BATTERY], minor_version=2)

    _start(entry)

    assert _unique_ids() == {"sensor.new_167": GENSET_OLD, "sensor.new_168": GENSET_BATTERY}
    assert PLAN_KEY not in Store.saved


def test_plan_without_signal_moves_is_not_carried_on_with():
    entry = _entry([GENSET_OLD])
    # The sensor is on the plan's target, so the plan counts as started and
    # only the missing signal moves stop the migration carrying on with it
    _register(genset="elsewhere")
    registry_id = ENTITY_REGISTRY.async_get("sensor.genset").id
    Store.saved[PLAN_KEY] = {
        "entry_id": entry.entry_id,
        "moves": [
            {
                "id": registry_id,
                "entity_id": "sensor.genset",
                "from": f"{DEVICE}_{GENSET_OLD}",
                "unique_id": f"{DEVICE}_elsewhere",
            }
        ],
    }

    assert _migrate(entry) is True

    # Planned afresh: the selection is renumbered (carrying on without signal
    # moves would have left it), and the plan nothing came of is gone
    assert entry.data[CONF_SELECTED_SIGNALS] == [GENSET_BATTERY]
    assert _unique_ids() == {"sensor.genset": "elsewhere"}
    assert PLAN_KEY not in Store.saved


@pytest.mark.parametrize("registry_was_written", [False, True])
def test_plans_of_two_steps_for_one_sensor_do_not_undo_each_other(
    monkeypatch, registry_was_written
):
    # A later migration step moves the same sensor on; both plans are still stored
    monkeypatch.setattr(integration, "UNIQUE_ID_MOVE_STEPS", (2, 3))
    entry = _entry([], minor_version=3)
    _register(genset=GENSET_KEYSWITCH if registry_was_written else GENSET_OLD)
    registry_id = ENTITY_REGISTRY.async_get("sensor.genset").id

    def plan(old_key: str, new_key: str) -> dict:
        return {
            "entry_id": entry.entry_id,
            "signal_moves": [[old_key, new_key]],
            "moves": [
                {
                    "id": registry_id,
                    "entity_id": "sensor.genset",
                    "from": f"{DEVICE}_{old_key}",
                    "unique_id": f"{DEVICE}_{new_key}",
                }
            ],
        }

    later_key = unique_id_moves_store_key(DEVICE, 3)
    Store.saved[PLAN_KEY] = plan(GENSET_OLD, GENSET_BATTERY)
    Store.saved[later_key] = plan(GENSET_BATTERY, GENSET_KEYSWITCH)

    _start(entry)

    assert _unique_ids() == {"sensor.genset": GENSET_KEYSWITCH}
    assert (PLAN_KEY in Store.saved, later_key in Store.saved) == (
        (False, False) if registry_was_written else (True, True)
    )
    _start(entry)
    assert _unique_ids() == {"sensor.genset": GENSET_KEYSWITCH}
    assert PLAN_KEY not in Store.saved and later_key not in Store.saved


def test_migration_stops_when_the_plan_was_not_written(caplog, monkeypatch):
    entry = _entry([GENSET_OLD])
    _register(genset=GENSET_OLD)

    async def write_fails(self, data):
        """Home Assistant logs a failed write and returns."""

    monkeypatch.setattr(Store, "async_save", write_fails)

    with caplog.at_level(logging.ERROR, logger="custom_components.senquip"):
        assert _migrate(entry) is False

    assert f"could not write .storage/{PLAN_KEY}" in caplog.text
    assert _unique_ids() == {"sensor.genset": GENSET_OLD}
    assert entry.data[CONF_SELECTED_SIGNALS] == [GENSET_OLD]
    assert entry.minor_version == 1


def test_migration_stops_when_the_write_raises(caplog, monkeypatch):
    # Newer Home Assistant cores raise from async_save instead of logging
    entry = _entry([GENSET_OLD])
    _register(genset=GENSET_OLD)

    async def write_raises(self, data):
        raise OSError("No space left on device")

    monkeypatch.setattr(Store, "async_save", write_raises)

    with caplog.at_level(logging.ERROR, logger="custom_components.senquip"):
        assert _migrate(entry) is False

    assert f"could not write .storage/{PLAN_KEY}" in caplog.text
    assert _unique_ids() == {"sensor.genset": GENSET_OLD}
    assert entry.minor_version == 1


def test_failed_write_is_noticed_when_an_older_plan_is_on_disk(monkeypatch):
    _leftover_plan_of_a_removed_entry()
    leftover = Store.saved[PLAN_KEY]
    entry = _entry([GENSET_OLD, GENSET_BATTERY])

    async def write_fails(self, data):
        """Home Assistant logs a failed write and returns; the old file stays."""

    monkeypatch.setattr(Store, "async_save", write_fails)

    assert _migrate(entry) is False

    assert Store.saved[PLAN_KEY] is leftover
    assert _unique_ids() == {"sensor.new_167": GENSET_OLD, "sensor.new_168": GENSET_BATTERY}
    assert entry.minor_version == 1


def test_untouched_plan_is_dropped_when_the_ports_changed_since():
    selected = [GENSET_OLD, GENSET_BATTERY]
    _register(old_167=GENSET_OLD, old_168=GENSET_BATTERY)
    _migrate(_entry(selected))
    # Hard stop before the entry and the registry were written. Back on
    # 0.11.0 the MAN profile is put on can1, which keeps its own layout
    _lose_registry_changes(old_167=GENSET_OLD, old_168=GENSET_BATTERY)
    entry = _entry(selected)
    entry.data[CONF_PORT_CONFIGS] = serialize_port_configs(
        _port_configs(can1=_j1939(MAN_PROFILE), can2=_j1939(MAN_PROFILE))
    )

    assert _migrate(entry) is True

    assert _unique_ids() == {"sensor.old_167": GENSET_OLD, "sensor.old_168": GENSET_BATTERY}
    assert entry.data[CONF_SELECTED_SIGNALS] == selected
    assert entry.minor_version == 2
    # Nothing for a later setup to act on
    assert PLAN_KEY not in Store.saved
    _start(entry)
    assert _unique_ids() == {"sensor.old_167": GENSET_OLD, "sensor.old_168": GENSET_BATTERY}


def test_untouched_plan_is_replaced_when_the_sensors_changed_since():
    selected = [GENSET_OLD]
    _register(genset=GENSET_OLD)
    _migrate(_entry(selected))
    # Hard stop before anything was written; the sensor is then deleted and
    # created again on 0.11.0, so the plan names a registry entry that is gone
    ENTITY_REGISTRY.clear()
    _register(genset_again=GENSET_OLD)
    entry = _entry(selected)

    assert _migrate(entry) is True

    assert _unique_ids() == {"sensor.genset_again": GENSET_BATTERY}
    assert entry.data[CONF_SELECTED_SIGNALS] == [GENSET_BATTERY]
    assert [step["entity_id"] for step in Store.saved[PLAN_KEY]["moves"]] == [
        "sensor.genset_again"
    ]


def test_carrying_on_repeats_the_warning_about_ports_left_alone(caplog):
    def entry_with_a_missing_profile() -> ConfigEntry:
        entry = _entry([GENSET_OLD])
        entry.data[CONF_PORT_CONFIGS] = serialize_port_configs(
            _port_configs(can1=_j1939(), can2=_j1939("gone.json"))
        )
        return entry

    _register(genset=GENSET_OLD)
    _migrate(entry_with_a_missing_profile())
    # The registry was written, the entry was not: the migration carries on
    entry = entry_with_a_missing_profile()

    with caplog.at_level(logging.WARNING, logger="custom_components.senquip"):
        assert _migrate(entry) is True

    assert _unique_ids() == {"sensor.genset": GENSET_BATTERY}
    assert "can2 (profile gone.json could not be loaded)" in caplog.text


def test_migration_stops_when_the_plan_cannot_be_read(caplog, monkeypatch):
    entry = _entry([GENSET_OLD])
    _register(genset=GENSET_OLD)

    async def read_fails(self):
        raise OSError("Input/output error")

    monkeypatch.setattr(Store, "async_load", read_fails)

    with caplog.at_level(logging.ERROR, logger="custom_components.senquip"):
        assert _migrate(entry) is False

    assert f"could not read .storage/{PLAN_KEY}" in caplog.text
    assert _unique_ids() == {"sensor.genset": GENSET_OLD}
    assert entry.minor_version == 1


def test_refused_rename_is_tried_again_at_later_starts(monkeypatch):
    entry = _entry([GENSET_OLD])
    _register(genset=GENSET_OLD)
    _migrate(entry)
    # Hard stop: the registry lost the rename, and now refuses it
    _lose_registry_changes(genset=GENSET_OLD)
    update = ENTITY_REGISTRY.async_update_entity

    def refuse(entity_id, *, new_unique_id):
        raise ValueError("refused")

    monkeypatch.setattr(ENTITY_REGISTRY, "async_update_entity", refuse)
    _start(entry)
    assert _unique_ids() == {"sensor.genset": GENSET_OLD}
    assert PLAN_KEY in Store.saved

    monkeypatch.setattr(ENTITY_REGISTRY, "async_update_entity", update)
    _start(entry)
    assert _unique_ids() == {"sensor.genset": GENSET_BATTERY}


def test_setup_waits_when_a_plan_cannot_be_read(monkeypatch):
    # Its renames may be missing; sensors must not attach to the old unique IDs
    entry = _entry([GENSET_BATTERY], minor_version=2)

    async def read_fails(self):
        raise OSError("Input/output error")

    async def mqtt_is_available(hass) -> bool:
        return True

    monkeypatch.setattr(Store, "async_load", read_fails)
    monkeypatch.setattr(integration.mqtt, "async_wait_for_mqtt_client", mqtt_is_available)

    with pytest.raises(ConfigEntryNotReady, match="Input/output error"):
        asyncio.run(integration.async_setup_entry(_Hass(), entry))


def test_plan_survives_json():
    entry = _entry([GENSET_OLD, GENSET_BATTERY])
    _register(old_167=GENSET_OLD, old_168=GENSET_BATTERY)

    # The stub Store keeps what JSON gives back; the migration compares that
    # with what it saved, so a value JSON changes would stop every upgrade
    assert _migrate(entry) is True
    assert isinstance(Store.saved[PLAN_KEY]["signal_moves"][0], list)


def test_removing_the_entry_deletes_the_plan():
    entry = _entry([GENSET_OLD])
    _register(genset=GENSET_OLD)
    hass = _Hass()
    _migrate(entry, hass)

    asyncio.run(async_remove_entry(hass, entry))

    assert PLAN_KEY not in Store.saved
