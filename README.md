# Senquip Telemetry - Home Assistant Integration

[![hacs_badge](https://img.shields.io/badge/HACS-Custom-41BDF5.svg)](https://hacs.xyz/)

A custom [Home Assistant](https://www.home-assistant.io/) integration for [Senquip](https://senquip.com/) QUAD-C2 telemetry devices.

The integration subscribes to MQTT telemetry, supports protocol-based CAN decoding, and exposes selected signals as Home Assistant sensor entities.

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
  - `DM1 Fault History` sensor per J1939 port with DM1 signals selected: persistent log of past faults (SPN, FMI, description, lamps, first seen, last activated, cleared, activation count). Saved to `.storage` about a second after each change, so it survives restarts and power loss. Keeps up to 25 entries: the least recently active cleared faults are dropped first and active faults are never dropped
  - A `senquip_dm1_fault` event is fired whenever a logged fault becomes active or clears (see [Fault events](#fault-events))
- J1939 engine diagnostics from EEC1 (PGN 61444):
  - `Engine Starter Mode` (SPN 1675): start not requested, starter active, start finished, or why a start is inhibited (engine running, not ready, driveline engaged, immobilizer, starter over-temperature, unknown)
  - `Source Address of Controlling Device` (SPN 1483): which controller is commanding the engine (e.g. `39` = 0x27, the MAN control system)
  - Existing entries pick these up via the options flow (`Configure` -> rediscover -> select the new signals)
  - SPN 1483 was previously named `Source Address of Engine Controller` and recorded as a measurement. If you had it selected, Home Assistant reports that its state class was removed: fix it once from the repair prompt or `Developer Tools -> Statistics`
- MAN D2862 gearbox status (PGN 65308) shows `Not Reported` when the engine sets none of the neutral / forward / reverse flags
- More standard J1939 signals, found on the Cummins QSB4.5 gensets (0.9.0):
  - `Engine Operating State` (EOI, PGN 64914, SPN 3543): Engine Stopped, Pre-Start, Starting, Warm-Up, Running, Cool-Down, Engine Stopping, Post-Run
  - `Engine Protection System has Shutdown Engine` and `Engine Protection System Approaching Shutdown` (SHUTDN, PGN 65252, SPNs 1110 / 1109): No / Yes
  - `Water In Fuel Indicator` (PGN 65279, SPN 97): No / Yes. The Cummins only sends this frame now and then, so it may be missing from a discovery sample; once selected it is kept
  - `Service-Only Fault` and `Service-Only Fault Count` (DM53, PGN 64721): active faults that light no lamp and so never appear in DM1 (for example SPN 3597 FMI 2, Cummins fault 1117 "Power Supply Lost With Ignition On"). Offered only when the ECU sends DM53; a multi-packet DM53 is counted but not described, like DM1. A source missing from more than 5 payloads is dropped; with none left the fault shows `No DM53 Received` and the count keeps its last value, as for DM1
- 2- and 4-byte values that J1939 marks as reserved, error or not available (above `0xFAFF` / `0xFAFFFFFF`) are shown as unknown. Before 0.9.0 only the top two raw values were caught, so e.g. a not-available exhaust temperature (raw `0xFF00`) showed as 1767 °C. 1-byte values are only checked for error (`0xFE`) and not available (`0xFF`), since some (e.g. source addresses 251-253) use the whole range
- Upgrading to 0.9.0: if you had selected PGN 64914, 65252, 65279 or 64721 as a raw `Unknown PGN` signal, it stops updating because those frames are now decoded (64721 as the Service-Only Fault signals). Run `Configure` to drop it and select the decoded signals instead
- Vehicle Electrical Power (VEP1, PGN 65271) follows the J1939-71 layout from 0.11.1: `Net Battery Current` (SPN 114, byte 1), `Alternator Current` (SPN 115, byte 2), `Charging System Potential` (SPN 167, bytes 3-4), `Battery Potential` (SPN 168, bytes 5-6) and `Keyswitch Battery Potential` (SPN 158, bytes 7-8). Earlier versions read the voltages two bytes late, so an ECU's battery voltage (for example on the Cummins gensets) was named `Charging System Potential`, and read the currents as 2-byte values
- Upgrading to 0.11.1: on ports that use the built-in table, a selected `Charging System Potential` becomes `Battery Potential` and a selected `Battery Potential` becomes `Keyswitch Battery Potential`, each still reading the same bytes. This is done once, when Home Assistant starts with the new version. The entities keep their entity ID, history and any name you gave them; the entity ID still says `charging_system_potential` unless you rename it. Ports with the MAN D2862 profile are not changed. A port that uses a profile whose file cannot be read at that moment is also left as it is, with a warning in the log, because the profile may define these signals itself; if its `Vehicle Electrical Power` signals then read wrong, select them again in `Configure`. After a downgrade to 0.11.0 these signals read the wrong bytes until you upgrade again; do not select them again in `Configure` while on 0.11.0, since they are not renumbered a second time
- Fuel Consumption (LFC, PGN 65257) and Time/Date (TD, PGN 65254) follow the J1939-71 layout from 0.11.2: `Engine Trip Fuel` (SPN 182) in bytes 1-4 and `Engine Total Fuel Used` (SPN 250) in bytes 5-8, `Month` (SPN 963) in byte 4 and `Day` (SPN 962) in byte 5. Earlier versions had each pair the wrong way round on ports that use the built-in table; the MAN D2862 profile was already right
- Upgrading to 0.11.2: on ports that use the built-in table, `Engine Total Fuel Used` and `Engine Trip Fuel` exchange values. `Day` and `Month` each read the other's byte before, so both showed wrong figures (on 7 December: `Day` 3, `Month` 28) and are now right. Each sensor now shows what its name says; nothing is renamed, and a fuel sensor's history from before the upgrade belongs to the other signal. Where trip and total fuel differ, both sensors' long-term statistics show a one-time step at the upgrade (an ECU that sends the same figure for both, like the Cummins gensets, shows no change)
- If the MQTT integration is not available when Home Assistant starts, setup is tried again until it is (0.11.3). Earlier versions loaded the device without a subscription, and its sensors stayed unavailable until the integration was reloaded by hand
- On Home Assistant 2026.9 and newer, every selected sensor is added (0.11.4). With DM1 selected on both CAN ports, earlier versions lost the second port's `DM1 Fault History` sensor: it stayed unavailable and the log showed `Error adding entity None for domain sensor with platform senquip`
- A `Running` binary sensor on each CAN port (0.12.0), called `Device Active` before. It is on while the engine speed is above zero, so it is off with the ignition on and the engine stopped. A port that has never reported an engine speed is on while it has data. The entity keeps its ID and history, and a name you gave it yourself is kept
- Running totals such as `Engine Total Fuel Used` no longer step back when an ECU returns from a power-down reporting slightly less than before (0.12.0). The last total is held until the reading passes it. A drop of more than 10% still counts as a new count. A lower reading that goes on counting for ten counts without catching up is taken as the real figure, with a warning in the log: that is a replaced or corrected ECU. The held total does not survive a restart of Home Assistant
- A Senquip that publishes less often than every 30 seconds is no longer shown offline between messages (0.12.0). It is given three of its own publish intervals, and never less than 30 seconds. After a restart of Home Assistant the interval has to be measured again: such a Senquip shows offline once, until its second message. Until three intervals are measured it is given at most five minutes, so one that publishes less often than that shows offline between its first four messages
- Setup says why it could not read a Senquip (0.12.0): already set up, no message on the topic, MQTT not set up, or a message that is not Senquip data. A message without a device ID is refused. `Configure` waits for this Senquip's own message, and says so when the topic only carries another Senquip's. Earlier versions reported these as `No data was received within 60 seconds`
- Adding a Senquip before the MQTT integration is set up no longer freezes Home Assistant (0.12.0). Earlier versions retried discovery without end, and Home Assistant stopped responding until it was restarted
- A batched message uses its newest payload, and a payload from another Senquip on the same topic is ignored with one warning in the log (0.12.0)
- The diagnostics download hides the device ID, MQTT topic, addresses, position and the CAN messages that carry an identity or a position (0.12.1). See [Diagnostics](#diagnostics)
- `Transmission Oil Pressure` reads four times higher, which is correct (0.12.1). It was decoded on the engine oil pressure scale, so a gearbox at about 18 bar showed 4.6 bar. History recorded before the update keeps the old figures. `Particulate Trap Inlet Pressure` had the wrong scale too, and `Exhaust Gas Temperature` was read one byte early
- A Senquip value that is text gets a working sensor (0.12.1). Apart from the IP address and the device state, every value was set up as a number, so the sensor of a text value, such as a custom parameter set by a script, stayed unavailable and Home Assistant logged an error on every message. It now shows the text. A value that has been a number since Home Assistant started stays a number sensor and shows `Unknown` while it is text; so does a sensor with a unit, such as a voltage. Text longer than 255 characters, the most a state can hold, is cut to fit
- Setup reads the newest payload of a batched message, as the sensors do (0.12.1). It read the oldest, which may name no device or date from before the engines were started
- A Senquip whose clock is set back by less than a day is followed after three messages (0.12.1). Before, no publish interval was measured until the clock caught up. If Home Assistant was restarted in that time, a Senquip that publishes less often than every 30 seconds was shown offline between messages
- A CAN frame list that holds something other than frames no longer stops the message from being read (0.12.1). The well-formed frames and the other values are used
- Profile overlays for CAN protocols via `custom_components/senquip/can_profiles/`
- Options flow to rediscover and reconfigure protocols/signals without removing the integration (see [Changing signals later](#changing-signals-later))
- CAN frame history (0.10.0): the integration records the CAN frames it receives, so `Configure` can offer CAN signals while the engines are off (see [Recorded CAN frames](#recorded-can-frames))
- Diagnostics output includes `selected_signals`, `port_configs`, protocol-specific CAN summaries, and how many CAN frames are recorded per port

## Fault events

The `DM1 Fault History` sensor fires `senquip_dm1_fault` on the event bus each time a fault becomes active or clears. A fault that stays active fires no further events, and a change of lamps or description on an active fault is not an event. Events need the `DM1 Fault History` entity: it exists when any DM1 signal is selected on the port, and disabling it stops the events.

| Field | Description |
| --- | --- |
| `status` | `active` or `cleared` |
| `spn`, `fmi` | Fault SPN and FMI (`null` for a multi-packet DM1 whose faults cannot be decoded) |
| `description` | Fault text, e.g. `SPN 520202: Engine Start Prevented (FMI 14: Special Instructions)` |
| `lamps` | Lamps reported Active with the fault, e.g. `["Red Stop"]` |
| `source_address` | J1939 source address of the ECU reporting the fault |
| `occurrence_count`, `count` | ECU occurrence count; number of times the log has seen the fault activate |
| `first_seen`, `last_activated`, `cleared` | ISO timestamps (UTC) |
| `device_id`, `device_name` | Home Assistant device of the CAN port (`device_name` uses your rename if you set one) |
| `senquip_id`, `port`, `entity_id` | Senquip device ID, CAN port and the fault history sensor |

Example automation sending a phone notification:

```yaml
triggers:
  - trigger: event
    event_type: senquip_dm1_fault
    event_data:
      status: active
actions:
  - action: notify.mobile_app_my_phone
    data:
      title: "{{ trigger.event.data.device_name }} fault"
      message: "{{ trigger.event.data.description }} {{ trigger.event.data.lamps | join(', ') }}"
```

## Supported CAN Protocols

| Protocol | Mode | Notes |
| --- | --- | --- |
| `j1939` | Decoded | Full SPN/PGN decode with DM1 support |
| `nmea2000` | Raw | Raw PGN capture (no semantic decode yet) |
| `iso11783` | Raw | Raw PGN capture (no semantic decode yet) |
| `canopen` | Raw | Raw frame/PGN capture (no semantic decode yet) |

## Installation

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
   - MQTT topic (example: `senquip/DEMOSTBD1/data`)
4. Wait for discovery message.
5. In `Configure Ports`:
   - Select protocol per active CAN port.
   - Optionally select matching profile overlays for the selected protocol.
6. In `Select Signals`, choose which signals/entities to create.
   - Recognised signals are in the main list. A J1939 signal the engine reports as not available is labelled `(not available)`
   - Frames the J1939 decoder does not recognise are offered as raw data in a collapsed **Unrecognised CAN frames** section, not selected by default. Network frames (TP.CM, TP.DT, Request, ...) are named as such
   - Unrecognised frames that are all `FF` (every field not available) are hidden, unless already selected
   - Home Assistant cannot grey out individual options, hence the separate section

A CAN port only appears in the payload while something on that bus is transmitting. Set the device up with the engine ECUs powered (key on), or a powered-off port is not offered. If they are off, finish the setup without CAN: once an engine has run, `Configure` offers its port and signals from the recorded frames, even with the engine off again (see [Recorded CAN frames](#recorded-can-frames)).

### Changing signals later

Use `Configure` on the integration entry to rediscover the device, change CAN protocols or profiles, and add or remove signals. Discovery samples one payload, so a port or signal can be missing from it, for example when an engine ECU is powered off or a fault frame is not being sent at that moment. From 0.8.1:

- A CAN port that is already set up stays enabled with its protocol, profiles and signals even when it sends no data during discovery. `Configure Ports` names the silent ports and shows a `Keep CAN n enabled` switch for each
- To retire a silent port (for example a bus that has been disconnected), turn its `Keep` switch off. The port and its signals are switched off; their entities become unavailable and can be deleted from the entity settings. The protocol and profiles are remembered, and the port is picked up again if it reports in a later `Configure`
- Signals you selected before that are not in the sample stay ticked in `Select Signals` and are marked `(not reporting now)`; untick any you no longer want
- A CAN signal is dropped when a protocol or profile change means the port can no longer produce it: a different protocol, removing the profile that defines an SPN, or a profile that takes over the PGN carrying it. Adding a profile that decodes a PGN you had selected as raw also drops the raw signal; on a silent port its new signals can be selected from recorded frames (0.10.0), or in a later `Configure` with the ECU on

Before 0.8.1, running `Configure` while an engine ECU was powered off switched that CAN port off and deselected its signals, leaving all of its entities unavailable. If that happened, run `Configure` again with the ECU powered, select the port's profile in `Configure Ports`, and tick its signals again: the entities come back with their old entity IDs and history.

### Recorded CAN frames

From 0.10.0 the integration keeps the latest frame of each CAN ID it receives on CAN 1 and CAN 2, whether or not the port is set up. `Configure` decodes these recorded frames together with the live sample, so CAN signals can be chosen outside engine running hours:

- Signals that are not in the live sample but are in a recorded frame are listed with the value from that frame and when it was last seen, for example `CAN2: Engine Speed (EEC1) (1486.0 rpm, last seen 3 days ago)`. Where the live sample has the same signal, the live value is shown
- Frames are recorded raw, so changing a port's protocol or profiles in `Configure Ports` decodes them again with the new settings
- A port that is not set up but has recorded frames is offered in `Configure Ports` with an `Enable CAN n` switch. It is off by default: recorded frames never switch a port on by themselves
- Signals found in recorded frames are not ticked unless you had selected them, so saving `Configure` without changes keeps the same signals and ports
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

## Important Breaking Change

This refactor intentionally changed config schema and signal keys:

- `selected_sensors` -> `selected_signals`
- `j1939_profiles` -> `port_configs`
- Legacy signal keys (for example `can1.spn190`) -> canonical keys (for example `can.can1.j1939.spn190`)

No migration/backward compatibility is provided for old entries.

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

- `spn_encoding`: `little_endian` (J1939-73 standard, default) or `big_endian` (SPN packed most significant byte first). The MAN D2862 PDF's worked example implies `big_endian`, but the engines in service send the standard layout, so the bundled MAN profile uses `little_endian`. Fault history entries logged before 0.8.0 from the MAN profile's sources are corrected to the little-endian SPN (and description) once, when the history is loaded after upgrading. 0.8.0 keeps the history in a new storage file; faults logged after a downgrade to 0.7.0 are not carried back on a later upgrade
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

- Config values: device name, selected signals, port configs
- Current values
- Per-port CAN frame summaries including protocol and known/unknown frame counts

From 0.12.1 the download can be posted in a public issue. These are replaced with `**REDACTED**`:

- The device ID, wherever it is written, and the MQTT topic. A Senquip set up before 0.12.0 without a device ID is called `unknown`; that word is left in the text
- IP and MAC addresses, wherever they are written, and every value whose key names an address, a network, a modem or a SIM (`wifi_ip`, `eth_mac`, `wifi_ssid`, `gsm_imei`, `gsm_ccid` and similar). A version number of four parts looks like an IP address and is replaced too
- Position: every value whose key names it (`gps_lat`, `gps_speed`, `latitude`, `location` and similar)
- The content of CAN messages that identify an engine, an ECU or a vessel, or give a position. J1939: address claimed, commanded address, ECU identification, driver's identification, component identification, the VIN and vehicle position. NMEA 2000: product and configuration information, the engine's static parameters (they hold its VIN), position, navigation, routes and waypoints, man overboard, station reports (tide, weather, buoy), AIS and DSC. A signal that a profile decodes from one of these messages is hidden with it. A message that a profile reads a VIN, a serial number or a position from is hidden as well
- All multi-packet J1939 data. The integration receives one packet of a message at a time, so it cannot tell part of a fault list from part of a VIN. What each sender announced is kept

The device name is kept. So is every CAN message not listed above, among them proprietary messages and messages with an 11-bit ID. CAN data is shown exactly as received. Read the file before posting it if the name, an event message, a custom parameter or such a message holds something private.

## Debugging

To enable debug logging, add the following to your `configuration.yaml`:

```yaml
logger:
  default: info
  logs:
    custom_components.senquip: debug
```

## Development and Tests

Run tests:

```bash
pytest tests/
```

Dev tools are documented in:

- `dev-tools/README.md`

## License

MIT. See [LICENSE](LICENSE).
