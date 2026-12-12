# Copilot Instructions - Senquip HA Integration

## What This Is

A Home Assistant custom integration for Senquip QUAD-C2 telemetry devices. It subscribes to MQTT JSON payloads, decodes internal signals and CAN data, and exposes selected signals as HA sensors.

The CAN stack is now protocol-first:

- J1939 decoded mode
- NMEA2000 raw mode
- ISO11783 raw mode
- CANopen raw mode

No backward compatibility is required for pre-refactor config/signal formats.

The minimum Home Assistant version is 2026.11 (`hacs.json`), which runs on Python 3.14. Do not add code for older cores. An entity class that defines `async_added_to_hass`, `async_will_remove_from_hass` or `async_prepare_to_add_to_hass` also defines `async_entity_id_changed` and moves there whatever it keeps under its entity ID. Until 2027.11 Home Assistant removes and adds again an entity of a custom integration whose class has such a hook and not this method, when its entity ID is changed; from then on the ID is changed in place and the hooks are not called. `SenquipDM1FaultHistorySensor` keeps nothing under its entity ID, so its method is empty. A loaded entry carries its coordinator as `entry.runtime_data` (`SenquipConfigEntry`); `hass.data` only holds `DATA_UNIQUE_IDS_MOVED`. An options flow is built without its entry and reads it from `self.config_entry`, which is not there yet in `__init__`: `SenquipOptionsFlow._read_entry` runs in the first step. Tests create one with `tests.ha_stubs.start_options_flow`.

## Architecture

Data flow:

- MQTT -> `SenquipDataCoordinator._parse_payload()` -> protocol adapter decode -> flat `{signal_key: value}` -> `CoordinatorEntity` sensors

### Core modules

| Module | Role |
| --- | --- |
| `custom_components/senquip/__init__.py` | Setup, unload, removal and migration of a config entry. `async_setup_entry` first waits for the MQTT client and raises `ConfigEntryNotReady` without it, so Home Assistant retries instead of loading the entry without a subscription; this comes before the coordinator is built, because a coordinator that is built and dropped keeps a delayed save of the CAN frame history that would land later. If subscribing or a platform fails after that, `_async_stop_coordinator` (also used by unload) unsubscribes and writes the history at once, since Home Assistant does not unload an entry that failed to set up. `async_unload_entry` stops the coordinator only after the platforms have unloaded: an entry whose unload failed stays loaded. |
| `custom_components/senquip/coordinator.py` | `SenquipDataCoordinator` and the `SenquipConfigEntry` type. Builds per-port protocol decoders from `port_configs`; parses payload to canonical signal keys. `_last_frames` keeps the CAN frames of the latest payload by port, and `describe_last_frames()` describes them through each protocol's `describe_frames` when a diagnostics download asks; nothing is described while a payload is read. A port that cannot be described is logged and gets an `error` and no frames; the error names the kind of exception only, because its text can quote a frame. `last_payload_at` is when the latest payload arrived. A test that replaces `async_call_later` or `time.monotonic` for the coordinator patches them on this module. `_own_payload` picks the payload of a message with `payloads.own_payload`, the same rule the options flow uses: from a batch the newest item of this device (by `ts`, else the last), and a message that holds only another device's data is ignored with one warning per device ID. The offline timeout is `_offline_timeout()`: `DEVICE_TIMEOUT` (30 s) or `DEVICE_TIMEOUT_INTERVALS` (3) times the median of the last `PUBLISH_INTERVAL_SAMPLES` (5) intervals, whichever is longer; intervals come from the payloads' `ts` when both carry one, else from arrival time. With fewer than `DEVICE_TIMEOUT_SETTLED_SAMPLES` (3) intervals the shortest one is used and the timeout is capped at `DEVICE_TIMEOUT_UNSETTLED_MAX` (300 s), because the first interval after a restart can be an outage. A payload older than the previous one adds no interval and does not move the reference back, unless it is more than `PAYLOAD_CLOCK_RESET` behind (the Senquip's clock was set back). `_held_totals` keeps the last accepted value of every `total_increasing` signal, because a port's values are deleted from `data` while the port is unavailable; a reading up to 10% lower publishes the held value instead. The held totals are saved with a `Store` (`held_totals_store_key`, `senquip.held_totals.<device_id>`): `async_setup_entry` loads them (`async_load_held_totals`) before it subscribes, so that the first reading after a restart or a reload is compared with them; a change schedules one delayed save (`HELD_TOTALS_SAVE_DELAY`, 900 s as for Home Assistant's own restore states, not restarted by later changes, as for the catalogue); `_async_stop_coordinator` writes at once if one has changed, in a `finally`, so that a cancelled stop does not leave the delayed save to be written over the next coordinator's file; `async_remove_entry` deletes the store. A stored total is dropped on loading when its signal is no longer selected or it is not a number, and the file is then written again without it. `_lower_totals` (the count of rises) is not saved, so the count starts again after a restart. `_is_valid_state_value` and `_is_numeric_state_value` refuse an integer too large for a float, which JSON can hold. They are not taken from the sensors' restored states: a total's sensor is unavailable while its engine is off, which is when the hold matters, and a sensor is added after the subscription, so a payload could get in first. A lower reading that rises `HELD_TOTAL_RISES` (10) times without reaching the held total is taken as the real count, with a warning (`_lower_total_is_real`): it is a replaced or corrected ECU, not lost counts. `is_engine_running(port)` is true while the port's last reported engine speed (`CANProtocol.engine_speed`, read whether or not the signal is selected) is above zero. A port that has never reported a speed is running while it has data; once it has reported one (`_engine_speed_seen`), data without a speed means not running. The answer is forgotten when the port goes unavailable or the device offline. There is deliberately no grace period for a CAN port missing from one payload: see `docs/work-plan.md`. |
| `custom_components/senquip/entity.py` | `SenquipEntity`, the base of every entity: a `CoordinatorEntity` of the coordinator, named after its device (`_attr_has_entity_name`). Put what all entities share here, not in a platform. |
| `custom_components/senquip/config_flow.py` | Config flow and options flow: `user -> discover -> configure_ports -> select_signals`. Discovery samples one payload. `configure_ports` has a `name_<port>` text field for every CAN port it shows (`_port_name_field`). It carries a suggested value, not a default, so the field can be emptied: an empty field means no name. Setup suggests `_default_port_name` (`<device name> CAN n`). The options flow (`_suggested_port_name`) suggests the name the port has, nothing for a port that is set up without one (saving the form must not rename what the user did not type), and the default for a port that is switched on for the first time. "Set up" means active in the saved entry or with a device in the registry (`device.ports_with_a_device`): a port that was switched off keeps its device. A port that ends up off keeps the name it had. `_port_name_errors` refuses a name that another port has (ignoring case) and one over `PORT_NAME_MAX_LENGTH`; the form is then shown again with what was typed (`_ports_form_schema`). Every place that builds a `PortConfig` from another passes `name` on. In the options flow, `_merge_detected_ports` keeps already-active ports active when absent from the sample (Senquip omits a CAN port while its ECU is off) and lists them as silent; `configure_ports` shows a `keep_<port>` toggle for silent ports only (off = port inactive, protocol/profiles remembered; HA leaves the old entities unavailable in the registry). Non-CAN ports follow the sample. Recorded frames from the coordinator's `can_catalogue` are appended to the live payload by `_with_cached_frames` (live frames first, so live values win) before classifying; ports are still detected from the live sample only. An inactive CAN port with recorded frames is a history port with an `enable_<port>` toggle defaulting off. `_recorded_signal_times` finds signals whose shown sample comes from recorded frames (including where the live sample only has N/A), labelled `last seen ...`; protocol placeholders such as the J1939 DM1 signals are never labelled. Signals absent from the live sample (`_recorded_only`) are never ticked by default, even with an empty previous selection. Forgetting keeps history ports off. `forget_can_history` drops recorded frames from the flow and clears the catalogue only when Select Signals is saved. `_retained_signal_options` keeps previously selected signals missing from the sample ticked as `(not reporting now)`; CAN keys only while the port is active with the same protocol and `CANProtocol.is_signal_decodable` is true for the current decoder (J1939: `J1939Decoder.is_spn_decoded`, an SPN defined and listed by some PGN, so profile SPNs drop with their profile and a standard SPN drops when a profile replaces its PGN; a J1939 raw PGN drops once a definition decodes it). Both flows take their `discover` and `discovery_failed` steps from `_DiscoverySteps` (the flow supplies `_async_discover` and names the next step in `_after_discovery`). A discovery task can end as it is created: without an MQTT integration `mqtt.async_wait_for_mqtt_client` returns False without suspending, and Home Assistant starts tasks eagerly. `async_step_discover` must then call the next step directly and not return progress done, because Home Assistant's `async_configure` follows progress done by calling the named step with the same `user_input`, which `discovery_failed` takes as a retry: before 0.12.0 that looped for ever and blocked the event loop. Progress done is returned only once the progress screen has been returned for the current task (`_discovery_progress_shown`). Discovery in both flows goes through `_async_wait_for_payload` and fails with `_DiscoveryError(reason)`; the reason (`no_data`, `mqtt_unavailable`, `invalid_payload`, `no_device_id`, `wrong_device`, or `unknown` for anything unexpected, which is logged) is the error key shown on the `discovery_failed` form, so each needs a text under `config.error` and `options.error` (`no_device_id` only for setup, `wrong_device` only for options). The options flow passes its device ID, so it waits for that Senquip's own payload and passes over another device's messages; at the timeout the reason says what did arrive (`wrong_device`, else `invalid_payload`, else `no_data`). The setup flow checks for an already configured Senquip in its own `discovered` step, after the progress step: never raise `AbortFlow` inside the discovery task (it was reported as a failed discovery) or from the progress step itself (Home Assistant only lets that step end in progress done). |
| `custom_components/senquip/const.py` | Config keys, known port families, `PortConfig`, `SensorMeta`, internal sensor metadata, SPN-to-HA unit mapping. A sensor that the integration names itself has a `SensorMeta.translation_key`: `internal_<json key>` for `KNOWN_INTERNAL_SENSORS`, `dm1_<field>` and `dm53_<field>` for the fault fields, `last_event`, `j1939_raw_pgn` and `raw_pgn` (with `translation_placeholders={"pgn": ...}`), and `dm1_fault_history` on its class. Such an entity sets no `_attr_name` (it would be used in place of the translation): Home Assistant reads `entity.sensor.<key>.name` from `translations/en.json` and the icon from `icons.json`. `SensorMeta.name` is still what the flows show for a payload value, a DM1 or DM53 field and a signal kept from an earlier setup, so the two texts must be equal; `tests/test_entity_names.py` compares them and checks that every icon belongs to a key. A raw frame is the exception: the signal list gives it a longer label of its own (`Unknown PGN 65300 (0xFF14)`, `Raw PGN 127488 (0x1F200)`), not its entity name. `SensorMeta` has no icon field: add an icon to `icons.json`. A J1939 signal and a payload value that is not known have no key and are named by `SensorMeta.name`. The binary sensors set no name and are named by their device class. `SensorMeta.suggested_display_precision` is how many decimals Home Assistant shows by default (without one it goes by the device class: no decimals for a voltage, two for a pressure in kPa). The payload values set it in `_INTERNAL_SENSORS`; a J1939 number signal gets it from `spn_display_precision(resolution, offset, unit)`: the decimals of its resolution and offset, at most `SPN_UNIT_MAX_DECIMALS[unit]`, or `SPN_MAX_DECIMALS` for a unit not listed. The entity uses it only when the sensor has a unit or a measuring device class, because Home Assistant refuses text from a sensor with a precision. A unit in `SPN_UNIT_TO_HA` must be one that Home Assistant accepts for its device class: it has no `MPa` pressure unit, so the rail pressures have no device class. |
| `custom_components/senquip/sensor.py` | Sensor entities and metadata resolution from canonical keys. Which device a signal belongs to is decided in `device.py`. Home Assistant raises on a text state from a sensor with a state class, a unit or a measuring device class, so `SenquipSensorEntity` never reports one. A payload value with no description gets the default `SensorMeta` (state class `measurement`); its `state_class` is none while it shows text, until a number arrives, after which text is reported as unknown (the state class changes at most twice, since Home Assistant stores it in the entity registry). A sensor with a unit or a measuring device class always reports unknown for text. A sensor with neither and no state class is text and is never treated as a number, even when its text reads as one (raw CAN data made of digits). Text over `MAX_STATE_LENGTH` is cut. |
| `custom_components/senquip/binary_sensor.py` | `Connectivity` for the Senquip and for each CAN port (diagnostic), and `Running` for each CAN port (`SenquipCANRunningSensor`, shows `coordinator.is_engine_running`). The running sensor's unique ID still ends in `_device_active`, its name until 0.12.0: do not change it. |
| `custom_components/senquip/device.py` | Device registry entries: the Senquip itself (`base_device_info`) and one sub-device per port (`port_device_info`, `signal_device_info`). A port's device is called by the port's name (`port_names(entry)`, passed to `signal_device_info` as `names`), or by the Senquip's when it has none. Home Assistant takes a new name from the `DeviceInfo` of the entities when the entry is reloaded, keeps the entity IDs, and leaves `name_by_user` alone. A sub-device links to its Senquip by `via_device_id`, the registry ID of the Senquip's device. Never build a `DeviceInfo` with `via_device`: Home Assistant reports it by looking for the integration in the call stack and raises when there is none, which is the case for every entity added after the platform's first wait. With DM1 selected on both CAN ports the first fault history sensor waits to read its log, so the second was never added (`Error adding entity None for domain sensor with platform senquip`). `async_setup_entry` therefore calls `async_register_base_device` once, before it loads the platforms (the Senquip must be registered before a sub-device can name it; returns None, and leaves the sub-devices unlinked, if the registry refuses), and keeps the ID on the coordinator as `base_device_registry_id`, which each platform passes to its entities. Without an ID the field is left out, not set to None. |
| `custom_components/senquip/fault_history.py` | Pure-Python persistent DM1 fault log used by the fault history sensor. |
| `custom_components/senquip/can_catalogue.py` | Pure-Python `CANFrameCatalogue`: latest raw frame per CAN ID per port, with first/last seen. The coordinator records every CAN port (set up or not) in `_handle_message` and saves to `.storage` (`senquip.can_catalogue.<device_id>`) with a delayed save only on a new ID, an all-FF frame first carrying data, or `last_seen` over an hour old; only one delayed save is pending at a time (HA restarts a delayed save's timer on every call, so rescheduling would postpone the write forever); frames are timed by the payload's `ts` when plausible (`payload_time`), so replayed retained messages do not refresh `last_seen`; pruned hourly while running and before the options flow snapshots it; it saves at once on unload and is deleted in `async_remove_entry`. Recording and loading never raise. |
| `custom_components/senquip/migrations.py` | Pure helpers for `async_migrate_entry` (config entry minor version 2, 0.11.1): `vep1_signal_moves` returns `(moves, undecided)`: `(old_key, new_key)` for J1939 ports whose VEP1 definitions are the built-in ones (compared by identity, so a profile that defines PGN 65271 or the SPN, such as MAN, is skipped; inactive ports with a remembered protocol are included), and the ports left alone because a profile they name could not be loaded (never treat such a port as built-in: a wrong rename mixes two signals' histories for good). `remap_signal_keys` applies the moves to `selected_signals` in one pass. `_async_renumber_vep1_signals` in `__init__.py` renames the sensors' registry unique IDs in that order (168 -> 158 before 167 -> 168); an entity already on the new unique ID is set aside first (`SUPERSEDED_UNIQUE_ID_SUFFIX` plus the first free number) with a warning; it then saves the entry with `minor_version=2` (a literal per migration step, not `CONFIG_ENTRY_MINOR_VERSION`). Home Assistant writes the config entry about 1 s after a change and the entity registry about 10 s after, so the renames are first saved, at once, as a plan in `.storage` (`senquip.unique_id_moves.<device_id>.<minor_version>`, one file per migration step, listed in `UNIQUE_ID_MOVE_STEPS`). Home Assistant logs a failed write and does not raise (`Store._async_handle_write_data`, checked on 2026.11 and 2026.12), and any older file stays in place, so `_async_replace_stored_plan` reads the plan back with a new `Store` and compares it; if that fails, or the file cannot be read, the step returns False with nothing changed and runs again at the next start (the entry is in migration error for that run: chosen over renaming without the plan). A plan holds the config entry ID, the signal moves and one step per registered sensor: the registry entry's permanent `id`, the unique ID it starts `from` and the new one. A step applies only while the entry still has its `from` unique ID, so `apply_unique_id_moves` can be repeated and plans of several migration steps do not undo each other. A migration that runs again carries on with its stored plan, signal moves and `undecided` ports (`resumable_plan`) only when the registry already holds at least one of the plan's renames: planning from unique IDs would then move a sensor twice. With none in the registry nothing was done, so it plans afresh from the current ports and sensors and replaces or deletes the old plan. A plan made for another config entry (device removed and added again) is never used. `_async_finish_unique_id_moves` runs at every `async_setup_entry`: it redoes renames the registry lost in a hard stop, and deletes a plan once a later run of Home Assistant finds nothing left to do (never in the run that changed the registry, tracked in `hass.data[DATA_UNIQUE_IDS_MOVED]`; a plan with a rename the registry refused is kept and tried again). If a plan cannot be read there, setup raises `ConfigEntryNotReady` rather than create sensors that might attach to the old unique IDs. Plans are also deleted in `async_remove_entry`, after the other stores. The stub `Store` in `tests/ha_stubs.py` keeps what JSON gives back, as the real one does, because the migration compares the plan it reads back with the one it saved. A new migration step that renames unique IDs adds its minor version to `UNIQUE_ID_MOVE_STEPS` and follows `_async_renumber_vep1_signals`. |
| `custom_components/senquip/payloads.py` | Pure helpers for reading a message: `payload_ts` and `own_payload(message, device_id)`, shared by the coordinator and the options flow; `newest_payload(message)` and `has_device_id` for setup, where no device ID is known yet; `can_frame` and `can_frames`, which drop items of a CAN port's list that are no frames. The decoders do not check `id` and `data`: give them a list that went through `can_frames`. |
| `custom_components/senquip/diagnostics.py` | Diagnostics payload using `selected_signals`, `port_configs`, and protocol-aware CAN summaries. The per-frame descriptions come from `coordinator.describe_last_frames()` and are built at the download. They and `current_values` are of the latest payload, however old, so the report says whether the Senquip is online (`online`), when that payload arrived (`last_payload_received`) and, for each port of `can_bus`, whether it has current data (`available`). A port whose frames could not be described has an `error`. Everything returned passes through `_redact`, which replaces private content with `**REDACTED**`: the device ID, the MQTT topic, addresses, position, and the content of CAN messages that carry an identity or a position. A key is private by a word in its last dotted part (`_PRIVATE_WORDS`); a CAN message by its PGN (`_HIDDEN_PGNS`, which also holds all multi-packet data), and a decoded signal by its SPN or by the PGN its decoder reads it from. Hex content (`_HEX_KEYS`, raw signals) is copied as it is and never searched. Add new private values to those sets, with a test built from what the protocols and `undecoded_report` really return. |
| `custom_components/senquip/can_protocols/base.py` | CAN protocol interface, discovered-signal type and `PortDecode` (`values`, `dm1_reports`, `has_valid_data`), which `decode_runtime` returns. `decode_runtime` runs on every payload, so it builds nothing that only a diagnostics download shows. `describe_frames(frames, port_id, decoder)` builds the per-frame descriptions for a download and changes no state that the decoder carries between payloads. |
| `custom_components/senquip/can_protocols/registry.py` | Protocol registry/options. |
| `custom_components/senquip/can_protocols/j1939/*` | J1939 database, decoder, overlay parsing, protocol adapter. A signal is called by `J1939Decoder.spn_display_name(spn)`, in the signal lists (`discover_signals`) and as an entity (`resolve_signal_meta`): the SPN's name alone. Only when another SPN that the decoder reads has the same name (ignoring case, spacing and punctuation) is the acronym of its message added (`Engine Speed (EEC1)`), or `(SPN <n>)` when the message has no acronym or the names are still the same. The bundled tables have no such pair, and a test keeps it so. |
| `custom_components/senquip/can_protocols/j1939/undecoded.py` | Pure `undecoded_report(frames, last_seen, decoder)` over recorded frames: unknown standard vs proprietary (A/B) PGNs, and uncovered bits of defined PGNs that are 0 (J1939 sends unused bits as 1). Network PGNs (`NETWORK_PGNS`, J1939-21/-81, also used for raw frame names), DM1 and DM53 are skipped. Data page 1 PGNs and 11-bit IDs (`<= 0x7FF`) go to `not_j1939`. Each (PGN, source) is represented by its newest frame and every field is derived from those frames. Exposed as the optional protocol method `describe_undecoded` (raw protocols return None) and `SenquipDataCoordinator.describe_undecoded_can(port)`; shown in diagnostics under `can_frame_history.<port>.undecoded`. |
| `custom_components/senquip/can_protocols/raw.py` | Raw protocol adapter used by NMEA2000/ISO11783/CANopen. |
| `custom_components/senquip/can_profiles/loader.py` | Generic CAN profile loading and schema validation. |
| `custom_components/senquip/can_profiles/*.json` | Profile files (for example `man_d2862.json`). |

## Config Entry Schema

- `selected_signals`: list of canonical signal keys
- `port_configs`: per-port config object

`port_configs` includes known families:

- `internal`, `can1`, `can2`, `serial1`, `input1`, `input2`, `output1`, `current1`, `current2`, `ble`, `gps`

CAN entries include:

- `family: "can"`
- `active: bool`
- `protocol: str`
- `profiles: list[str]`
- `name: str`, only when the port has a name (`PortConfig.name`, `clean_port_name`). The port's device is called this. A port without one has the Senquip's name, which is also how an entry saved before 0.14.0 reads, so no migration sets names and an update renames nothing

## Canonical Signal Key Patterns

- `internal.main.<json_key>`
- `can.<port>.<protocol>.spn<num>` (J1939 decoded)
- `can.<port>.<protocol>.dm1.<field>` (J1939 DM1)
- `can.<port>.<protocol>.raw.<pgn>` (raw/unknown frames)
- `event.main.last`

## Profile System

Profiles live under:

- `custom_components/senquip/can_profiles/`

Schema:

```json
{
  "name": "Profile Name",
  "base_protocol": "j1939",
  "description": "Optional description",
  "protocol_data": {
    "j1939": {
      "pgns": {},
      "spns": {},
      "dm1": {}
    }
  }
}
```

J1939 overlay validation rules:

- PGN references must point to defined SPNs in that profile section.
- SPN `pgn` references must point to defined PGNs in that profile section.
- Validation is per profile section, not across merged output.
- A number must be a JSON number. `true` and `false` are refused (Python takes them as 1 and 0), and so are `NaN` and `Infinity` for a resolution, an offset or a limit. A profile that fails a check is not merged, and its error is reported.

## DM1/DTC

DM1 (PGN 65226) is decoded separately from normal SPNs.

- Standard little-endian DM1 supported
- Big-endian DM1 SPN packing is supported via profile `dm1.spn_encoding`, optionally limited by `dm1.ports` and `dm1.source_addresses`. The MAN PDF example implies big-endian, but live MAN D2862 DM1 is standard little-endian (a captured Red Stop fault `D0FF0AF0EE01FFFF` is SPN 520202 / FMI 14 "Engine Start Prevented" read LE, and a meaningless SPN 22407 read BE), so the MAN profile uses `little_endian` and keeps `dm1` only to scope `custom_fault_spns`. The MAN engines on the vessel transmit from SA 0x00, not the 0x27 in the MAN doc, so the MAN profile lists 0x00, 0x01 and 0x27 (engine #1, engine #2, MCS). `ports` / `source_addresses` omitted or null = all; a given list = only those (empty or invalid = none). `custom_fault_spns` use the same port/source filter
- Lamp byte is four 2-bit fields, LSB first: Protect, Amber, Red Stop, MIL. `00`=Off, `01`=Active, `10`/`11`=Not Available
- A Senquip payload holds one frame per CAN ID, so multi-packet (BAM/TP) DM1 cannot be reassembled. A TP.CM BAM announcing PGN 65226 is detected and reported as a DTC count (`J1939Decoder.decode_dm1_bam`); that source's lamps are `Unknown`
- `decode_runtime` takes one DM1 report per source per payload (multi-packet beats a single frame, since payload order is CAN-ID slot order, not time), merges it into the per-port `decoder.dm1_tracker` (`DM1SourceTracker`, which keeps absent sources for up to 5 port payloads and is reset via `CANProtocol.reset_runtime_state` when the device goes offline or the port becomes unavailable), then `_combine_dm1_reports` produces the port-level `dm1.*` values (worst lamp state, all faults listed, `active_fault_count`; `No DM1 Received` when every source has aged out). J1939 `decode_runtime` and `describe_frames` share one pass over the frames, `_read_frames(..., described)`: with `described=None` no description is built and no SPN name or unit is looked up; `describe_frames` passes a list and no selected signals, and does not update the DM1 and DM53 trackers, so a download ages no source
- `fault_history.py` (`DM1FaultLog`) keeps a per-port fault log keyed by (source address, SPN, FMI); a multi-packet DM1 is one entry per source with `spn`/`fmi` None. The coordinator exposes each payload's DM1 reports via `get_dm1_reports(port)` (`PortDecode.dm1_reports`: one for each DM1 message, single frame or multi-packet, in frame order, with its `source_address`), and `SenquipDM1FaultHistorySensor` feeds them into the log and saves it with HA `Store` (`fault_history_store_key`). It is created automatically for J1939 ports with any `dm1.` signal selected. `async_remove_entry` deletes the stores
- `DM1FaultLog.observe` records each activation/clear as a transition; `SenquipDM1FaultHistorySensor` pops them (`pop_transitions`) and fires `EVENT_DM1_FAULT` (`senquip_dm1_fault`) with the entry snapshot plus `status`, `device_id`/`device_name` (port sub-device, user rename preferred), `senquip_id`, `port` and `entity_id`. Lamp/description changes on an active fault are not transitions
- 0.8.0 saves fault logs under `fault_history_store_key` (`senquip.dm1_fault_log.*`). When that store is missing, `_migrate_legacy_log` loads the 0.7.0 store (`legacy_fault_history_store_key`, `senquip.dm1_fault_history.*`), corrects it, and saves it to the new key at once, so the correction can never run twice (crash, downgrade/upgrade). A log that only 0.6.0 saved, in restore-state data, is no longer read. Correction uses the fixed 0.7.0 rules (`LEGACY_BIG_ENDIAN_PROFILE` on `LEGACY_BIG_ENDIAN_PORTS`, sources `LEGACY_BIG_ENDIAN_SOURCES`), not the current decoder: those SPNs are re-read little-endian (`big_endian_spn_to_little_endian`) and re-described, without firing events. The legacy store is left for a downgrade and deleted by `async_remove_entry`
- MAN gearbox status (PGN 65308 byte 1) is three 2-bit flags; with no flag set it decodes as `Not Reported` (seen on the port engine at all times and on starboard after an ECU power cycle until the first shift)
- DM53 (PGN 64721, active service-only DTCs, DM1 layout) is decoded by `_dm53_report` (single frame via `decode_dm1`, or a BAM via `decode_dm1_bam(data, DM53_PGN)`) into `can.<port>.j1939.dm53.active_fault` / `active_fault_count` (`_DM53_META`). Sources age out via `decoder.dm53_tracker` (a `DM1SourceTracker`, reset with DM1), then `No DM53 Received`; no fault history. Raw keys for DM1/DM53 PGNs are never decodable. Discovery offers the keys only when a DM53 frame is in the sample. `_describe_faults` builds the description for DM1 and DM53. `FAULT_SPN_NAMES` names standard fault SPNs without a decodable definition (3597)
- `decode_spn` treats 16/24/32-bit continuous values above `0xFA..` (`_MULTI_BYTE_VALID_MAX`) as not available (reserved/error/N/A). 8-bit values keep their full range (source addresses 251-253 are valid)
- Base database also has EOI (64914, SPN 3543 state enum), SHUTDN (65252, SPNs 1110/1109) and OI (65279, SPN 97), found on the Cummins gensets
- Config flow `select_signals` (both flows) uses `_signal_choices` / `_signal_schema`: J1939 raw keys (`_is_unrecognised_key`) go in a collapsed `unrecognised` section (`raw_signals` field, HA `data_entry_flow.section`), all-FF raw samples are hidden unless selected, and `_selected_from_input` merges both lists. HA core's select option schema only allows value/label, so options cannot be disabled. J1939 discovery offers one raw key per PGN and names network PGNs (`_NETWORK_PGN_NAMES`). At runtime a raw key shared by several sources prefers a frame with data over an all-FF one within a payload only; across payloads it can still alternate (an all-FF frame from a single sender is a real 'not available')
- VEP1 (PGN 65271) in the base database follows J1939-71: byte 1 SPN 114 (1 A/bit, -125 A), byte 2 SPN 115 (1 A/bit), bytes 3-4 SPN 167, bytes 5-6 SPN 168, bytes 7-8 SPN 158 (the MAN PDF documents the same layout). Up to 0.11.0 it sat two bytes late, so the Cummins gensets' battery voltage (bytes 5-6 only) was named `Charging System Potential` (SPN 167). A sensor's unique ID is `<device_id>_<signal_key>`, so renumbering a signal needs a config entry migration (bump `CONFIG_ENTRY_MINOR_VERSION` in `const.py`) to keep the entity and its history. The MAN profile still overrides the PGN (bytes 7-8 as SPN 168 `Battery Potential`, which the live engines send instead of bytes 5-6). LFC (bytes 1-4 SPN 182 trip, bytes 5-8 SPN 250 total) and TD (byte 4 SPN 963 month, byte 5 SPN 962 day) were also the wrong way round in the base database up to 0.11.1. 0.11.2 corrected them in place, without a migration: these signals are selected by name and both of each pair carry data, so each sensor should show what its name says rather than keep reading the same bytes (unlike VEP1, where only one voltage carried data and the selection followed the value)
- EEC1 also carries `Engine Starter Mode` (SPN 1675, enum) and `Source Address of Controlling Device` (SPN 1483, no state class). The MAN engines report starter mode 1 (starter active, gear not engaged) at standstill with the key on

## Tests

There are two sets, and they cannot share a run.

`tests/` are unit tests that run without Home Assistant, against stubs, in a few seconds on any system:

```bash
pytest tests/
```

`tests_ha/` run in a real Home Assistant core (Linux, macOS or WSL), with Home Assistant installed beside `requirements_test_ha.txt`:

```bash
pytest tests_ha
```

Everything in them is Home Assistant's own (core, registries, config entry state machine, flow managers, entity platforms) except the MQTT transport: the `mqtt` fixture (`FakeMqtt` in `tests_ha/conftest.py`) replaces the two functions the integration calls, `mqtt.async_wait_for_mqtt_client` and `mqtt.async_subscribe`, and its `publish` delivers a payload to every subscription the topic matches, wildcards included. The `hass` fixture sets `skip_pip`, so the core installs nothing while a test runs. `support.add_entry` puts an entry in Home Assistant and `support.set_up` sets it up through `hass.config_entries.async_setup`. `@pytest.mark.storage({key: data})` writes `.storage` files before the core starts. The payloads in `support.py` are dated now, because the integration takes a payload's own time only while it is recent. The `pytest-homeassistant-custom-component` plugin is not used: its newest release (October 2026) is built for Home Assistant 2026.10 and does not load on 2026.12. The workflow runs these tests on Home Assistant 2026.11 and on the newest version. Its `latest` job fails when pip did not install the newest release, which happens once a release needs a newer Python than the job has: raise `python` of that matrix entry then.

A change to setup, unload, the config or options flow, entity registration or device info needs a test in `tests_ha/`: the stubs accept what Home Assistant refuses. Two defects got past the stub tests that way, the entity that was not added (fixed in 0.11.4) and the setup flow that froze Home Assistant without MQTT (fixed in 0.12.0); `tests_ha/` now has a test for each. Logic that does not touch Home Assistant (decoders, payload parsing, the flow's helper functions) is tested in `tests/`.

Current notable tests:

- `tests/test_j1939_decoder.py`
- `tests/test_j1939_profile_loader.py`
- `tests/test_parse_payload.py`
- `tests/test_classify_payload.py`
- `tests/test_resolve_sensor_meta.py`
- `tests/test_can_protocol_registry.py`
- `tests/test_config_flow_ports.py`
- `tests/test_config_flow_steps.py`
- `tests/test_options_flow_absent_ports.py`
- `tests/test_cummins_signals.py`
- `tests/test_config_flow_unrecognised.py`
- `tests/test_raw_protocol.py`
- `tests/test_fault_history.py`
- `tests/test_dm1_followups.py`
- `tests/test_engine_diagnostics.py`
- `tests/test_vep1_layout.py`
- `tests/test_lfc_td_layout.py`
- `tests/test_setup_entry.py`
- `tests/test_device_info.py`
- `tests/test_engine_running.py`
- `tests/test_offline_timeout.py`
- `tests/test_message_selection.py`
- `tests/test_config_flow_discovery.py`
- `tests/test_pressure_scaling.py`

Tests run without Home Assistant installed by using stubs in:

- `tests/ha_stubs.py`
- `tests/conftest.py`

If new HA imports are added, update both stubs and module registration.

## Critical Rules

1. Dataclasses used for config/definitions are immutable unless there is a strong reason to change that.
2. `start_byte` in SPN definitions is 1-indexed; decoder logic converts to 0-indexed.
3. Do not reintroduce legacy config keys (`selected_sensors`, `j1939_profiles`) or legacy signal key patterns.
4. For raw protocols, signals stay raw (`can.<port>.<protocol>.raw.<pgn>`) until a real decoder is implemented.
5. Keep profile filtering by `base_protocol` in config flow.
6. UI text lives only in `custom_components/senquip/translations/en.json`. There is no `strings.json`: a custom integration does not use one. Entity names of keyed sensors are there too (`entity.sensor.<key>.name`), and icons are in `custom_components/senquip/icons.json`.
7. Tests, scenarios and documents use made-up device IDs (`DEMOPORT1`, `DEMOSTBD1`) and addresses. Do not add real device IDs, addresses, positions or diagnostics downloads to the repository.
8. The README describes what the integration does now. What changed in a version, and what to check when updating to it, goes in that version's GitHub release notes, not in the README.

## Releases

A release is a GitHub release whose tag equals the manifest `version`, without a `v` (`0.12.1`). HACS offers the releases for install, newest first. A pull request that changes what a user sees or needs (behaviour, entities, setup, the minimum Home Assistant version) raises `version` in `custom_components/senquip/manifest.json` and is released as soon as it is merged, so that `main` never carries a version number for long that has no release. A pull request that only moves code or changes tests or documents leaves the version alone. To release: merge the pull request, then create the release on `main` with notes written for the people who run the integration: what to check after updating first, then what was fixed and what changed. `.github/workflows/checks.yml` runs hassfest, the tests and the HACS validation on every push to `main`, on pull requests and weekly.

## Reference Files

- `README.md`
- `dev-tools/README.md`
- `docs/MAN_D2862_J1939_Interface.md`
- `dev-tools/mqtt-publisher/scenarios/`
- `diag/`

