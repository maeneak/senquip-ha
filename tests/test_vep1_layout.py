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

from custom_components.senquip import async_migrate_entry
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
    vep1_signal_moves,
)
from tests.ha_stubs import ENTITY_REGISTRY, ConfigEntry

J1939 = get_can_protocol("j1939")
BASE, _ = J1939.build_decoder([])
PROFILES = discover_profiles(Path("custom_components/senquip/can_profiles"))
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
    def __init__(self) -> None:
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
def _empty_entity_registry():
    ENTITY_REGISTRY.entities.clear()
    yield
    ENTITY_REGISTRY.entities.clear()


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


def _migrate(entry: ConfigEntry) -> bool:
    return asyncio.run(async_migrate_entry(_Hass(), entry))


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
        "sensor.stray_158": GENSET_KEYSWITCH + SUPERSEDED_UNIQUE_ID_SUFFIX,
    }


def test_a_rename_the_registry_refuses_does_not_stop_the_migration(caplog):
    entry = _entry([GENSET_OLD])
    _register(
        old_167=GENSET_OLD,
        old_168=GENSET_BATTERY,
        stray_158=GENSET_KEYSWITCH,
        set_aside_before=GENSET_KEYSWITCH + SUPERSEDED_UNIQUE_ID_SUFFIX,
    )

    with caplog.at_level(logging.ERROR, logger="custom_components.senquip"):
        assert _migrate(entry) is True

    assert entry.data[CONF_SELECTED_SIGNALS] == [GENSET_BATTERY]
    assert entry.minor_version == 2
    # 168 -> 158 fails (the stray entity cannot be set aside a second time);
    # 167 -> 168 still goes through, so the selected signal keeps its history
    assert "Could not move sensor.old_168" in caplog.text
    assert _unique_ids() == {
        "sensor.old_167": GENSET_BATTERY,
        "sensor.old_168": GENSET_BATTERY + SUPERSEDED_UNIQUE_ID_SUFFIX,
        "sensor.stray_158": GENSET_KEYSWITCH,
        "sensor.set_aside_before": GENSET_KEYSWITCH + SUPERSEDED_UNIQUE_ID_SUFFIX,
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
