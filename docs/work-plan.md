# Work plan

This plan follows a full review of version 0.11.4 on 2026-12-11, checked against Home Assistant 2026.12. It lists what to change, why, and in what order. Tick an item when its change is merged.

## Decisions

Made on 2026-12-11:

- **Minimum Home Assistant version:** 2026.11, from phase 3 onward (0.13.0). Versions up to 0.12.1 run on 2024.8.
- **"Device Active" sensor:** becomes "Running" and is on while engine speed is above zero.
- **Distribution:** stay a custom repository. No catalogue listing.
- **Repository visibility:** stays public, with the private data removed from the files. Earlier commits are left as they are.

Made on 2026-12-12:

- **Third-party documents:** they stay. The repository holds a manufacturer's interface document (the PDF and its transcription in `docs/`), copies of two Senquip manual pages and a short extract of the SAE J1939 tables. None is private data.
- **Defects found on the way:** fixed when found, in the branch being worked on. They are not put on a list for later.

## How to work through it

- One pull request per item or per small group of related items.
- Review every pull request and fix the findings before merging.
- A change to setup, the config flow or entity registration is also run in a real Home Assistant core, not only against the test stubs. The stubs did not catch the entity registration failure fixed in 0.11.4.

## Phase 1: reliable data (0.12.0)

Fixes to what the sensors report. No change to setup data or entity identity.

- [x] **Checks on every push.** A GitHub Actions workflow that runs hassfest and the test suite.
- [x] **Running totals survive engine-off.** A total such as fuel used or engine hours can come back slightly lower after the ECU restarts. The guard against small drops compares with the previous value, but a port's values are deleted when the port goes quiet, so the guard has nothing to compare. Hold the last accepted total for the life of the coordinator.
- [x] **Offline timeout follows the publish interval.** The timeout is a fixed 30 seconds, so a Senquip that publishes less often than that shows offline between messages. Measure the interval and wait for about three missed messages, never less than 30 seconds.
- [x] **Batched payloads use the newest item.** An array payload currently yields its first matching item, which is the oldest. A single payload that names another device ID should be ignored.
- [x] **Setup errors say what went wrong.** Adding a Senquip that is already set up reports "discovery failed" because the abort is raised inside the discovery task and caught. Give separate messages for no data, MQTT not ready and an unusable payload. Refuse a payload without a device ID instead of registering it as "unknown".
- [x] **Setup without MQTT froze Home Assistant.** Found while running the setup flow in a real core. With no MQTT integration the discovery task fails as it is created, the flow answered "progress done" to the call that submitted the form, and Home Assistant passed that form's input on to the failure step, which took it as a retry, without end. A discovery that ends before any progress is shown now goes to the next step directly.
- [x] **Unload order.** Stop the coordinator only after the platforms have unloaded.
- [x] **"Running" sensor.** Replace the "Device Active" logic, which today equals the port connectivity sensor, with engine speed above zero. A port that reports no engine speed keeps the present meaning: on while it has data. The unique ID stays the same.

Added in 0.12.1:

- [x] **Transmission oil pressure scale.** The gearbox read 4.6 bar where the engine display shows about 16. The base table decoded SPN 127 at 4 kPa per bit, the engine oil pressure scale, where J1939 and the engine maker give 16. The same frames now read about 18 bar; the difference from the display is not explained yet. Two more errors turned up when the rest of the table was compared with the maker's document: particulate trap inlet pressure (SPN 81) had the wrong scale, and exhaust gas temperature (SPN 173) was read one byte early. Neither is sent on the installation the table was checked against.
- [x] **A text value broke its sensor.** A payload value that is text got a sensor with a numeric state class, unless it was one of the known ones (IP address, device state). Home Assistant refused the state, so the sensor stayed unavailable and an error was logged on every payload. On 2024.8.3 the error also left the message handler and ended that payload's update early; 2026.12.2 logged it per sensor and carried on. Found while running the diagnostics download in a real core with a text parameter selected. A value with no description now shows text until a number arrives; from then on it is a number sensor, and text is a gap in its readings. A sensor with a unit reports unknown for text. Text longer than a state may be is cut.
- [x] **Found by the review of that fix,** which read the whole branch:
  - Setup read the first item of a batched message, the oldest, where the sensors and `Configure` use the newest. It now takes the newest item that names its device.
  - A Senquip clock set back by less than a day stopped the publish interval from being measured until the clock caught up. The third payload in a row behind the reference now moves it.
  - An item of a CAN frame list that is no frame made the decoders raise, which ended the handling of that payload. The list is filtered once, in `payloads.can_frames`.
  - The diagnostics download replaced the word "unknown" everywhere when that was the entry's device ID, as it is for entries set up before 0.12.0 without one.
  - Not changed: a Senquip that publishes less often than every five minutes still shows offline between its first messages after a restart. Keeping the measured interval over a restart would fix it.

Investigated and not planned:

- **Grace period for a CAN port missing from one payload.** The review suggested one. About 3,000 captured payloads with engines running contain no single-payload gap; every gap was a real power-down or a Senquip outage. A grace period would only delay the moment sensors go unavailable. Revisit if a capture ever shows a single-payload gap.

## Phase 2: safe to publish

- [x] **Redact the diagnostics download.** Device ID, MQTT topic, addresses and position. Also the content of CAN messages that identify an engine, an ECU or a vessel or give a position, and all multi-packet data.
- [x] **Repository contents.** The diagnostics download and the raw payloads are removed. Real device IDs and addresses in the tests and the dev tools are replaced with made-up ones. The third-party documents stay, see the decisions.
- [x] **Licence file.** The README says MIT; there is no licence file.
- [x] **Manifest.** Add `issue_tracker` and `integration_type`, and point `documentation` at this repository.
- [x] **`hacs.json`.** Drop the keys the Marketplace no longer reads (`domains`, `iot_class`, `render_readme`).
- [x] **Remove `strings.json`.** A custom integration is read only from `translations/en.json`.
- [x] **Brand icon** in `custom_components/senquip/brand/`.
- [x] **Repository description and topics,** then add the HACS validation action to the checks.
- [x] **First tagged release.** The tag matches the manifest version and carries release notes. Move the change history out of the README into the releases. Versions before 0.12.1 were never tagged, so the notes of 0.12.1 carry theirs.

## Phase 3: foundation (0.13.x)

Internal changes that the phase 4 work builds on. 0.13.0 is the release that needs Home Assistant 2026.11. A later item that changes what a user sees gets its own version; one that only moves code or adds tests does not.

- [x] **Raise the minimum version to 2026.11** and delete the compatibility code for older cores, including the device link shim in `device.py`. The unit tests run on Python 3.14, which that version needs.
- [x] **Runtime data on the config entry** (`entry.runtime_data`, typed entry) in place of `hass.data`. Found by the review: a diagnostics download of an entry that is not loaded failed. It now gives the configuration and says that the entry is not loaded.
- [x] **Module layout.** Coordinator in `coordinator.py`, shared entity base in `entity.py`. The coordinator class is moved as it is, with no change to its text.
- [x] **Flow types.** `ConfigFlowResult`, an options flow that does not take the entry in its constructor, and `PARALLEL_UPDATES` on both platforms.
- [x] **Fault history sensor lifecycle.** It overrides the add and remove hooks, so it needs the opt-in that Home Assistant requires before 2027.11: it defines `async_entity_id_changed`, and its entity ID is now changed in place. The restore path kept for logs saved by 0.6.0 is dropped (0.13.1).
- [x] **Tests on a real core.** `tests_ha/` runs setup, unload, reload, removal, migration, both flows, the entities and the diagnostics download in a real Home Assistant core, and the checks run it on the minimum and on the latest Home Assistant. Two things differ from what was planned:
  - The `pytest-homeassistant-custom-component` plugin is not used. Its newest release, of October 2026, is built for Home Assistant 2026.10 and does not load on 2026.12. The tests use Home Assistant itself, with fixtures of their own; only the MQTT transport is replaced.
  - The stub tests of the config flow, setup and entities were not moved. They stay beside the new ones: they run without Home Assistant, in two seconds, on Windows, and cover the logic in more detail. What Home Assistant accepts or refuses is now tested in `tests_ha/`.
- [x] **Held totals across a restart.** The coordinator saves the held totals to `.storage` and loads them before it subscribes, so a restart or a reload while an engine is off does not lose them (0.13.2). They are not seeded from the restored sensor state, as first planned: a total's sensor is unavailable while its engine is off, so its restored state holds no number, and the sensors are added after the subscription, so a payload could be read before the seed.
- [x] **Diagnostics cost.** The per-frame descriptions are built when a diagnostics download asks for them, not on every payload, and the DM1 reports come straight from the decode. On 2,644 recorded payloads the values, the DM1 reports and the download are the same as before, and decoding a port takes about a quarter less time. Found by the review: a download made while the Senquip was offline showed the frames of its last payload with nothing to say how old they were. The download now says whether the Senquip is online, when its latest payload arrived and whether each port has current data (0.13.3).

## Phase 4: friendly setup and names

Unique IDs do not change in this phase, so entity IDs and history are kept.

- [x] **A name for each CAN port at setup.** Setup and `Configure` ask for a name for each CAN port, and the port's device is called that (0.14.0). Setup suggests the device name followed by the port. A Senquip that is already set up is not renamed by the update: its port devices keep the Senquip's name until a name is typed in `Configure`, and a device renamed in Home Assistant keeps that name.
- [x] **Plain entity names.** A J1939 signal is called by its name alone ("Engine Speed"); the acronym of its message is added only when two signals of a port have one name, which no bundled table causes (0.15.0). The sensors that the integration names itself have translation keys, their icons are in `icons.json`, and the binary sensors are named by their device class. Entity IDs that exist do not change.
- [x] **Sensible precision and device classes.** Each sensor with a unit suggests how many decimals to show: those of its resolution, and no more than is sensible for its unit (0.16.0). Before, Home Assistant went by the device class and showed a voltage without decimals and a pressure in kPa with two. Fuel rate has the `volume_flow_rate` device class. The rail pressures, in MPa, still have no device class: Home Assistant has no MPa pressure unit, and another unit would break their statistics.
- [x] **Signal picker.** `Select Signals` has a section for the Senquip and one for each CAN port, headed by the port's name, with lists of measurements, states and switches, and faults (0.17.0). Each list is in the order of the names. At setup the recommended signals are ticked: every one with a value except the engine's clock, cruise control and driver's switches, detail of the control, and the Senquip's internal supply, accelerometer, tilt, light, motion, state and IP address. `Configure` ticks what is selected, and the recommended signals of a port that is switched on or given another protocol in that run.
- [x] **Reconfigure step.** `Reconfigure` on the entry changes the Senquip's name or its MQTT topic (0.18.0); `Configure` stays for ports and signals. The topic is checked as Home Assistant checks a topic it subscribes to, at setup as well, and a name is required. Entities keep their IDs. A CAN port that is still called what setup suggested follows a new name. It is not checked that the Senquip publishes on a new topic: that would hold the form for up to a minute when the Senquip is off.
- [x] **Faults you can act on.** Every J1939 port has a `Fault` binary sensor (problem class), on while an ECU reports a fault, and a `Fault Event` entity with an event for each fault that becomes active or clears (0.19.0). The fault history sensor is there for every J1939 port as well, no longer only with a DM1 signal selected. The coordinator keeps the fault logs now, and the three entities show them. The `senquip_dm1_fault` bus event is still fired and is to be removed in a later version.
- [x] **README.** What it is, what it needs, installing, a setup walkthrough with screenshots, the devices and entities, changing things later, troubleshooting and removal. The screenshots are in `docs/images/` and show the made-up data of `dev-tools/`. Taking them showed that `Select Signals` listed a J1939 value with the unit and the decimals of the tables (`86 deg C`, `1500.375 rpm`), not those of its entity: it now lists a value with the unit and the decimals of its entity (0.19.1).

## Phase 5: backlog

- **Signals keyed by source address,** for a bus where two ECUs send the same parameter.
- **Custom profiles outside the integration folder,** which an update replaces.
- **Repair notices** for problems the user can fix, such as a profile that fails to load.
- **Discovery from the MQTT topic,** if a common topic pattern exists.
- **Check the base J1939 table against a reference.** Three errors were found by comparing it with one engine maker's document, so signals that document does not cover are unchecked. Known doubts: the labels and positions of SPN 29 and SPN 2970 in EEC2. Engine coolant pressure (SPN 109) is settled: the engines confirm the J1939 scale, 2 kPa/bit, where the maker's document gives one that does not fit its own range (see `MAN_D2862_J1939_Interface.md`).
- **Name each fault of a multi-fault DM1.** An ECU with two or more faults sends them as a BAM transfer: one TP.CM frame, then several TP.DT frames that all have the same CAN ID. A capture list such as `1CECFF??*,1CEBFF??*,#` asks the Senquip for every frame of the two IDs and one of every other ID, and the integration could then reassemble the transfer and name each fault. Senquip's manual does not say whether a wildcard and `*` work together. First set that list on one Senquip and capture its messages while an engine reports two faults. That shows whether the list works, whether repeated IDs arrive, and in what order. Where one ECU sends several BAMs, order is all that ties a TP.DT frame to its TP.CM.

## Known limits

- **Faults in a multi-fault DM1 message are counted but not named.** With a blank ID Capture List the Senquip sends one frame per CAN ID, so the packets that carry the individual codes cannot be put back together. See the backlog.
