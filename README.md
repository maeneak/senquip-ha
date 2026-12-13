# Senquip Telemetry - Home Assistant Integration

[![hacs_badge](https://img.shields.io/badge/HACS-Custom-41BDF5.svg)](https://hacs.xyz/)

A custom [Home Assistant](https://www.home-assistant.io/) integration for [Senquip](https://senquip.com/) QUAD-C2 telemetry devices.

The integration subscribes to MQTT telemetry, supports protocol-based CAN decoding, and exposes selected signals as Home Assistant sensor entities.

What changed in each version, and what to check when updating, is in the [release notes](https://github.com/maeneak/senquip-ha/releases).

## Features

- MQTT push model (no polling)
- Protocol-first CAN architecture (per-port protocol selection)
- Active-port config flow:
  - `user -> discover -> configure_ports -> select_signals`
- Canonical signal keys:
  - `internal.main.<json_key>`
  - `can.<port>.<protocol>.spn<num>`
  - `can.<port>.<protocol>.dm1.<field>`
  - `can.<port>.<protocol>.raw.<pgn>`
  - `event.main.last`
- J1939 DM1 fault reporting:
  - Active fault, active fault count, lamp status (Protect / Amber Warning / Red Stop / MIL) and SPN/FMI sensors
  - DM1 from several ECUs on one port is combined: each lamp shows the most severe state (Active > Unknown > Off > Not Available) and the fault text lists every decoded fault
  - Multi-packet DM1 (2+ faults, sent as a BAM transfer) is detected and reported as "N Active Faults (details not decoded)". A Senquip payload holds one frame per CAN ID, so the individual DTCs cannot be reassembled; that ECU's lamps show `Unknown`, Active SPN/FMI show `Unknown`, and Occurrence Count keeps its last value. In the fault history, that ECU's previously known faults stay active until it sends a single-frame DM1 again
  - An ECU missing from a payload keeps its last DM1 state for up to 5 payloads, so the port values do not flicker when a frame is not captured. After that it is dropped; if no ECU is left the Active Fault shows `No DM1 Received` with lamps `Unknown`. This memory is cleared when the device goes offline or the port becomes unavailable
  - `DM1 Fault History` sensor on every J1939 port, whatever signals are selected: persistent log of past faults (SPN, FMI, description, lamps, first seen, last activated, cleared, activation count). Saved to `.storage` about a second after each change, so it survives restarts and power loss. Keeps up to 25 entries: the least recently active cleared faults are dropped first and active faults are never dropped
  - A `Fault` binary sensor on every J1939 port, on while an ECU reports a fault, and a `Fault Event` entity with an event for each fault that becomes active or clears (see [Acting on a fault](#acting-on-a-fault)). Neither needs a DM1 signal selected
- J1939 engine diagnostics from EEC1 (PGN 61444):
  - `Engine Starter Mode` (SPN 1675): start not requested, starter active, start finished, or why a start is inhibited (engine running, not ready, driveline engaged, immobilizer, starter over-temperature, unknown)
  - `Source Address of Controlling Device` (SPN 1483): which controller is commanding the engine (e.g. `39` = 0x27, the MAN control system)
- MAN D2862 gearbox status (PGN 65308) shows `Not Reported` when the engine sets none of the neutral / forward / reverse flags
- More standard J1939 signals, found on the Cummins QSB4.5 gensets:
  - `Engine Operating State` (EOI, PGN 64914, SPN 3543): Engine Stopped, Pre-Start, Starting, Warm-Up, Running, Cool-Down, Engine Stopping, Post-Run
  - `Engine Protection System has Shutdown Engine` and `Engine Protection System Approaching Shutdown` (SHUTDN, PGN 65252, SPNs 1110 / 1109): No / Yes
  - `Water In Fuel Indicator` (PGN 65279, SPN 97): No / Yes. The Cummins only sends this frame now and then, so it may be missing from a discovery sample; once selected it is kept
  - `Service-Only Fault` and `Service-Only Fault Count` (DM53, PGN 64721): active faults that light no lamp and so never appear in DM1 (for example SPN 3597 FMI 2, Cummins fault 1117 "Power Supply Lost With Ignition On"). Offered only when the ECU sends DM53; a multi-packet DM53 is counted but not described, like DM1. A source missing from more than 5 payloads is dropped; with none left the fault shows `No DM53 Received` and the count keeps its last value, as for DM1
- 2- and 4-byte values that J1939 marks as reserved, error or not available (above `0xFAFF` / `0xFAFFFFFF`) are shown as unknown. 1-byte values are only checked for error (`0xFE`) and not available (`0xFF`), since some (e.g. source addresses 251-253) use the whole range
- A `Running` binary sensor on each CAN port. It is on while the engine speed is above zero, so it is off with the ignition on and the engine stopped. A port that has never reported an engine speed is on while it has data
- Running totals such as `Engine Total Fuel Used` do not step back when an ECU returns from a power-down reporting slightly less than before. The last total is held until the reading passes it. A drop of more than 10% counts as a new count. A lower reading that goes on counting for ten counts without catching up is taken as the real figure, with a warning in the log: that is a replaced or corrected ECU. The held totals are saved to `.storage` (`senquip.held_totals.<device_id>`), at most every 15 minutes and when Home Assistant stops or the entry is reloaded, so they are kept across a restart of Home Assistant. After a power cut, or a save that failed, they are as old as the last save. The count of ten starts again after a restart or a reload
- A Senquip is shown offline after three of its own publish intervals without a message, and never sooner than 30 seconds. After a restart of Home Assistant the interval has to be measured again: a Senquip that publishes less often than every 30 seconds shows offline once, until its second message. Until three intervals are measured it is given at most five minutes, so one that publishes less often than that shows offline between its first four messages
- A batched message uses its newest payload, and a payload from another Senquip on the same topic is ignored with one warning in the log
- The publish interval is measured on the Senquip's own clock. A clock that is set back is followed at once when it goes back by more than a day, and after three messages in a row when by less
- A CAN frame list that holds something other than frames is still read: the well-formed frames and the other values are used
- Each sensor with a unit suggests how many decimals to show: as many as its values have, and no more than a gauge for it would show. Engine speed is shown in whole rpm, a battery voltage with two decimals, engine hours with one. The state keeps the full value, and you can choose another precision in the settings of an entity
- `Fuel Rate` has the volume flow rate device class, so its unit can be changed in the settings of the entity. A fuel rate sensor that is new follows the unit system of Home Assistant, like a pressure or a temperature: `gal/h` with US customary units
- A Senquip value that is text is shown as text. A value that has been a number since Home Assistant started stays a number sensor and shows `Unknown` while it is text; so does a sensor with a unit, such as a voltage. Text longer than 255 characters, the most a state can hold, is cut to fit
- If the MQTT integration is not available when Home Assistant starts, setup is tried again until it is
- Profile overlays for CAN protocols via `custom_components/senquip/can_profiles/`
- Options flow to rediscover and reconfigure protocols/signals without removing the integration (see [Changing signals later](#changing-signals-later))
- CAN frame history: the integration records the CAN frames it receives, so `Configure` can offer CAN signals while the engines are off (see [Recorded CAN frames](#recorded-can-frames))
- Diagnostics output includes `selected_signals`, `port_configs`, protocol-specific CAN summaries, and how many CAN frames are recorded per port

## Acting on a fault

Every J1939 port has three entities for the faults that its ECUs report in DM1. They are there whatever signals are selected on the port.

- **`Fault`**, a binary sensor of the problem class, is on while an ECU on the port reports an active fault. Its attributes say how many (`active_faults`) and which (`description`, worded as the `DM1 Active Fault` sensor). It shows what is reported now: it is off when no ECU reports a fault and when none sends DM1 at all, and unavailable while the port has no data. A fault that was active when the engine was switched off is not shown again until an ECU reports it. Service-only faults (DM53) do not turn it on
- **`Fault Event`**, an event entity, has an event each time a fault becomes active or clears. The event type is `active` or `cleared` and the attributes describe the fault (table below). A fault that stays active is no further event, and a change of lamps or description on an active fault is none either. When an event is made, the sensors already show the values of the message it came in, so an automation can read them
- **`DM1 Fault History`**, a sensor, is the log that the events come from. Its state is the number of logged faults, and its `faults` attribute lists them

The log keeps a fault active until its ECU reports it gone. After an engine was switched off with a fault active, `DM1 Fault History` therefore still counts it under `active_faults` while `Fault` is unavailable. The fault is logged as cleared, with an event, when that ECU next sends a DM1 message without it.

| Attribute of an event | Description |
| --- | --- |
| `event_type` | `active` or `cleared` |
| `spn`, `fmi` | Fault SPN and FMI (`null` for a multi-packet DM1 whose faults cannot be decoded) |
| `description` | Fault text, e.g. `SPN 520202: Engine Start Prevented (FMI 14: Special Instructions)` |
| `lamps` | Lamps reported Active with the fault, e.g. `["Red Stop"]` |
| `source_address` | J1939 source address of the ECU reporting the fault |
| `occurrence_count`, `count` | ECU occurrence count; number of times the log has seen the fault activate |
| `first_seen`, `last_activated`, `cleared` | ISO timestamps (UTC) |

Example automation sending a phone notification when a fault becomes active on a port named `Main engine`:

```yaml
triggers:
  - trigger: event.received
    target:
      entity_id: event.main_engine_fault_event
    options:
      event_type:
        - active
actions:
  - action: notify.mobile_app_my_phone
    data:
      title: "Main engine fault"
      message: "{{ trigger.to_state.attributes.description }} {{ trigger.to_state.attributes.lamps | join(', ') }}"
```

To act for as long as a fault lasts, trigger on the `Fault` sensor turning on or off instead.

A message that arrives while the integration is being set up or reloaded is logged as soon as the entities are in place, and a fault in it is an event then. While Home Assistant itself is starting, faults are logged once it has started, when automations are ready for the event. So a fault that became active while Home Assistant was restarting is an event after the restart.

### The `senquip_dm1_fault` event

The `DM1 Fault History` sensor also fires `senquip_dm1_fault` on the event bus each time a fault becomes active or clears, and not while that sensor is disabled. The event is deprecated in favour of the `Fault Event` entity and will be removed in a later version.

Its data is that of the table above, with `status` in place of `event_type`, and:

| Field | Description |
| --- | --- |
| `active` | Whether the fault is active after this change |
| `device_id`, `device_name` | Home Assistant device of the CAN port (`device_name` is the port's name, or your rename of the device if you set one) |
| `senquip_id`, `port`, `entity_id` | Senquip device ID, CAN port and the fault history sensor |

## Supported CAN Protocols

| Protocol | Mode | Notes |
| --- | --- | --- |
| `j1939` | Decoded | Full SPN/PGN decode with DM1 support |
| `nmea2000` | Raw | Raw PGN capture (no semantic decode yet) |
| `iso11783` | Raw | Raw PGN capture (no semantic decode yet) |
| `canopen` | Raw | Raw frame/PGN capture (no semantic decode yet) |

## Installation

Needs Home Assistant 2026.11 or newer.

### HACS (recommended)

1. Open HACS in Home Assistant.
2. Go to `Custom repositories`.
3. Add this repository as an `Integration`.
4. Install `Senquip Telemetry`.
5. Restart Home Assistant.

### Manual

1. Copy `custom_components/senquip/` into your HA config directory at `config/custom_components/senquip/`.
2. Restart Home Assistant.

## Configuration

**Prerequisite**: Ensure the [Home Assistant MQTT integration](https://www.home-assistant.io/integrations/mqtt/) is installed and configured.

1. Go to `Settings -> Devices & Services -> Add Integration`.
2. Add `Senquip Telemetry`.
3. Enter:
   - Device name
   - MQTT topic (example: `senquip/DEMOSTBD1/data`). A topic that Home Assistant cannot subscribe to is refused
4. Wait for discovery message.
5. In `Configure Ports`:
   - Name each active CAN port after what is connected to it, for example `Main engine` or `Generator`. The port's device is called this, and its entities are named after it. Setup suggests the device name followed by `CAN 1` or `CAN 2`. A port whose name is left empty gets the Senquip's device name. Two ports cannot have the same name.
   - Select protocol per active CAN port.
   - Optionally select matching profile overlays for the selected protocol.
6. In `Select Signals`, choose which signals/entities to create. The signals are sorted into sections, and the recommended ones are already ticked.
   - **Senquip** has the device's own values (input voltage, temperature, movement hours, ...) and its last event
   - Each CAN port has a section, headed by the port's name. A J1939 port has a list of **Measurements** (values with a unit), one of **States and switches** and one of **Faults**. A port whose protocol is not decoded has a list of **Frames**. Each list is in the order of the names
   - Recommended is every signal that has a value at that moment, except a few that are rarely watched: the engine's clock, the cruise control and the driver's switches, detail of how the engine is controlled and its total revolutions, and of the Senquip its internal supply voltage, accelerometer and tilt, light, motion count, state and IP address. These are listed like the others: tick them to have them
   - A J1939 signal is listed, and its entity is called, by its name: `Engine Speed`. Only when two signals of a port have the same name, which a profile can cause, is the acronym of the message added to tell them apart: `Engine Speed (EEC1)`
   - A J1939 signal the engine reports as not available is labelled `(not available)` and is not ticked
   - Frames the J1939 decoder does not recognise are offered as raw data in a closed section below the port's, **unrecognised frames**, and are not ticked. Network frames (TP.CM, TP.DT, Request, ...) are named as such
   - Unrecognised frames that are all `FF` (every field not available) are hidden, unless already selected

When setup cannot read the Senquip, it says why: the Senquip is already set up, no message arrived on the topic within 60 seconds, the MQTT integration is not set up, the message is not Senquip data, or the message has no device ID. `Configure` waits for this Senquip's own message, and says so when the topic only carries another Senquip's.

A CAN port only appears in the payload while something on that bus is transmitting. Set the device up with the engine ECUs powered (key on), or a powered-off port is not offered. If they are off, finish the setup without CAN: once an engine has run, `Configure` offers its port and signals from the recorded frames, even with the engine off again (see [Recorded CAN frames](#recorded-can-frames)).

### Changing the name or the topic

Use `Reconfigure` in the menu of the integration entry to change what the Senquip is called, or the MQTT topic it publishes to. Ports and signals are changed with `Configure` (see [Changing signals later](#changing-signals-later)).

- The entities keep their IDs, their history and their statistics: they go by the Senquip's device ID, which does not change
- A new name renames the Senquip's device, and the entry unless you gave the entry a title of your own. A CAN port without a name follows, and so does a port that is still called what setup suggested (`<old name> CAN 1`). A port that you named keeps its name, and a device that you renamed in Home Assistant keeps that name
- A new topic is subscribed to at once. It is checked as Home Assistant checks any topic it subscribes to: it is not empty, a `+` stands for one whole level, and a `#` for the rest, at the end. It is not checked that the Senquip publishes there: until it does, its sensors are unavailable

### Changing signals later

Use `Configure` on the integration entry to rediscover the device, name or rename a CAN port, change CAN protocols or profiles, and add or remove signals. Discovery samples one payload, so a port or signal can be missing from it, for example when an engine ECU is powered off or a fault frame is not being sent at that moment. What is already set up is therefore kept unless you change it:

- A new name for a CAN port renames its device. Entity IDs do not change, so history and dashboards are kept; the names shown for the entities follow the device. A device that you renamed in Home Assistant keeps that name. A port without a name has the Senquip's name, and `Configure` leaves its field empty: saving the form renames nothing you did not type
- A CAN port that is already set up stays enabled with its name, protocol, profiles and signals even when it sends no data during discovery. `Configure Ports` names the silent ports and shows a `Keep CAN n enabled` switch for each
- To retire a silent port (for example a bus that has been disconnected), turn its `Keep` switch off. The port and its signals are switched off; their entities become unavailable and can be deleted from the entity settings. The protocol and profiles are remembered, and the port is picked up again if it reports in a later `Configure`
- `Select Signals` opens with the signals you have ticked, and nothing else on a port that was already set up. A CAN port that is switched on in that `Configure`, or given another protocol, opens like at setup, with its recommended signals ticked
- Signals you selected before that are not in the sample stay ticked in `Select Signals` and are marked `(not reporting now)`; untick any you no longer want
- A `Configure` form saves nothing, and says so, when the ports or signals of the Senquip were changed somewhere else while it was open: by `Reconfigure` renaming a port, or by a second `Configure`. Open `Configure` again
- A CAN signal is dropped when a protocol or profile change means the port can no longer produce it: a different protocol, removing the profile that defines an SPN, or a profile that takes over the PGN carrying it. Adding a profile that decodes a PGN you had selected as raw also drops the raw signal; on a silent port its new signals can be selected from recorded frames, or in a later `Configure` with the ECU on

### Recorded CAN frames

The integration keeps the latest frame of each CAN ID it receives on CAN 1 and CAN 2, whether or not the port is set up. `Configure` decodes these recorded frames together with the live sample, so CAN signals can be chosen outside engine running hours:

- Signals that are not in the live sample but are in a recorded frame are listed with the value from that frame and when it was last seen, for example `Engine Speed (1486.0 rpm, last seen 3 days ago)`. Where the live sample has the same signal, the live value is shown
- Frames are recorded raw, so changing a port's protocol or profiles in `Configure Ports` decodes them again with the new settings
- A port that is not set up but has recorded frames is offered in `Configure Ports` with an `Enable CAN n` switch. It is off by default: recorded frames never switch a port on by themselves
- On a port that is already set up, signals found in recorded frames are not ticked unless you had selected them, so saving `Configure` without changes keeps the same signals and ports. A port that you switch on with `Enable CAN n` opens with the recommended signals of its recorded frames ticked
- A frame that only reports *not available* (all `FF`) never replaces one with data, so an idle ECU does not overwrite useful samples
- Frames are timed by the payload's `ts` when it is plausible, so a retained or delayed MQTT message does not make old frames look recent
- Up to 256 CAN IDs are kept per port; a frame not seen for 90 days is dropped. `Forget recorded CAN frames` in `Configure Ports` clears them (for example after replacing an ECU) when you save; a port known only from recorded frames then stays off
- The history is saved to `.storage` (`senquip.can_catalogue.<device_id>`) when a new CAN ID appears, a frame first carries data, or a frame has not been marked seen for an hour, at most every 10 minutes, and when Home Assistant stops or the entry reloads. It is deleted with the integration entry
- The first setup cannot use recorded frames, since nothing is recorded until the integration is running

### Finding undecoded data

For a J1939 port, the diagnostics download (`can_frame_history.<port>.undecoded`) lists recorded data the decoder does not interpret, to show what is worth adding to the J1939 database or a profile. It uses the port's protocol and profiles. A port that is not set up is analysed as J1939 with its remembered profiles (`port_set_up: false`); that is an assumption, so check `not_j1939` before trusting the lists.

- `unknown_standard_pgns`: standard PGNs the engine sends that have no definition. Look them up in the SAE J1939 Digital Annex and add them to `can_protocols/j1939/database.py`. Each lists its sources, a sample per source, and `data_bytes`: the bytes that are not `FF` (not available) in any sample
- `unknown_proprietary_pgns`: Proprietary A (`0xEF00`) and Proprietary B (`0xFF00`-`0xFFFF`) PGNs. Their layout is only in the engine maker's interface document; add them with a profile
- `undecoded_bits_in_known_pgns`: bits of a defined PGN that no SPN definition covers but that carry data. J1939 sends unused bits as 1, so a 0 there is a parameter the database is missing. Each field gives its position (for example `byte 1 bits 5-8`) and raw value per source
- `not_j1939`: traffic that is not J1939: data page 1 PGNs (NMEA 2000 / ISO 11783) and 11-bit identifiers (for example CANopen). Many entries here mean the port is not a J1939 bus

Where one source sends a PGN under several CAN IDs (another priority, or to several destinations), its most recently seen frame is used.

Network frames (TP.CM, TP.DT, ETP.CM, ETP.DT, Request, Request2, Transfer, Address Claim, Commanded Address, ACK), DM1 and DM53 are left out. Only one sample per CAN ID is recorded, so a field that happens to be all 1s at that moment is not found, and the report cannot say what a field means; that still needs the Digital Annex or the maker's document.

## CAN Profiles

Profiles live in:

- `custom_components/senquip/can_profiles/`

Each profile uses the generic schema:

```json
{
  "name": "MAN D2862-LE466",
  "base_protocol": "j1939",
  "description": "Profile description",
  "protocol_data": {
    "j1939": {
      "pgns": {},
      "spns": {},
      "dm1": {}
    }
  }
}
```

A number in a profile must be a JSON number: `true`, `false`, `NaN` and `Infinity` are refused. A profile that fails a check is left out, with an error in the log and in the diagnostics download.

### DM1 options

The optional `dm1` section configures manufacturer-specific DM1 decoding:

```json
"dm1": {
  "spn_encoding": "little_endian",
  "ports": ["can2"],
  "source_addresses": [0, 39],
  "custom_fault_spns": { "520198": "Emergency Stop" }
}
```

- `spn_encoding`: `little_endian` (J1939-73 standard, default) or `big_endian` (SPN packed most significant byte first). The MAN D2862 PDF's worked example implies `big_endian`, but the engines in service send the standard layout, so the bundled MAN profile uses `little_endian`
- `ports`: limit the DM1 options to these ports. Leave it out (or `null`) for all ports using the profile
- `source_addresses`: limit the DM1 options to DM1 from these J1939 source addresses, so other ECUs on the same bus keep standard decoding. Leave it out (or `null`) for all sources. The bundled MAN profile uses `[0, 1, 39]` (engine #1, engine #2, MAN MCS); add any other MAN ECU address on a shared bus. An empty list, or a value that is not a list of valid entries (port names; integers 0-255), matches nothing rather than everything, so a typo cannot widen the options
- `custom_fault_spns`: names for proprietary fault SPNs. Only applied to DM1 from the ports and sources above, since proprietary SPNs overlap between manufacturers

### Current bundled profile

- `custom_components/senquip/can_profiles/man_d2862.json`

## Extending J1939 Built-ins

To add built-in J1939 PGN/SPN definitions, edit:

- `custom_components/senquip/can_protocols/j1939/database.py`

After updates, restart Home Assistant and rerun the integration options flow to rediscover signals.

## Diagnostics

Diagnostics payload includes:

- Config values: device name, selected signals, port configs (with the port names)
- Whether the Senquip is online and when its latest payload arrived (`online`, `last_payload_received`). The current values and the CAN frames are those of that payload, however long ago it came
- Current values
- Per-port CAN frame summaries including protocol and known/unknown frame counts, and whether the port has current data (`available`)

A Senquip that could not be set up, for example while the MQTT integration is not running, gives a download with its configuration only, marked `"loaded": false`.

The download can be posted in a public issue. These are replaced with `**REDACTED**`:

- The device ID, wherever it is written, and the MQTT topic. A Senquip that was set up without a device ID, which older versions allowed, is called `unknown`; that word is left in the text
- IP and MAC addresses, wherever they are written, and every value whose key names an address, a network, a modem or a SIM (`wifi_ip`, `eth_mac`, `wifi_ssid`, `gsm_imei`, `gsm_ccid` and similar). A version number of four parts looks like an IP address and is replaced too
- Position: every value whose key names it (`gps_lat`, `gps_speed`, `latitude`, `location` and similar)
- The content of CAN messages that identify an engine, an ECU or a vessel, or give a position. J1939: address claimed, commanded address, ECU identification, driver's identification, component identification, the VIN and vehicle position. NMEA 2000: product and configuration information, the engine's static parameters (they hold its VIN), position, navigation, routes and waypoints, man overboard, station reports (tide, weather, buoy), AIS and DSC. A signal that a profile decodes from one of these messages is hidden with it. A message that a profile reads a VIN, a serial number or a position from is hidden as well
- All multi-packet J1939 data. The integration receives one packet of a message at a time, so it cannot tell part of a fault list from part of a VIN. What each sender announced is kept

The device name and the port names are kept. So is every CAN message not listed above, among them proprietary messages and messages with an 11-bit ID. CAN data is shown exactly as received. Read the file before posting it if a name, an event message, a custom parameter or such a message holds something private.

## Debugging

To enable debug logging, add the following to your `configuration.yaml`:

```yaml
logger:
  default: info
  logs:
    custom_components.senquip: debug
```

## Development and Tests

There are two sets of tests.

The unit tests in `tests/` run without Home Assistant, against stubs, on any system:

```bash
pip install -r requirements_test.txt
pytest tests/
```

The tests in `tests_ha/` run setup, both flows and the entities in a real Home Assistant core. Home Assistant runs on Linux and macOS, so on Windows use WSL. Install the Home Assistant version to test with, then run them on their own:

```bash
pip install -r requirements_test_ha.txt homeassistant
pytest tests_ha
```

Both sets, hassfest and the HACS validation run on every pull request. The real-core tests run there on Home Assistant 2026.11 and on the newest version.

Dev tools are documented in:

- `dev-tools/README.md`

## License

MIT. See [LICENSE](LICENSE).
