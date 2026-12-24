# Contributing Drivers

Guide for contributing device drivers to the OpenAVC community library.

## Quick Checklist

1. **Create your driver** using one of these methods:
   - **Driver Builder UI** in the Programmer IDE (visual wizard, exports `.avcdriver`)
   - **Write a `.avcdriver` file** by hand (YAML, no code — for text-based protocols)
   - **Write a Python driver** (subclass `BaseDriver` — for binary/complex protocols)

2. **Add device settings** if the device has configurable values (hostname, NDI name, video format, etc.) — see Device Settings below

3. **Add simulation support** so your driver works without real hardware (YAML drivers get this automatically, Python drivers need a `_sim.py` companion file) — see [Writing Simulators](writing-simulators.md)

4. **Run it** on real hardware. With no unit yet, run it against the [OpenAVC Simulator](https://github.com/open-avc/openavc) (included in the main repo at `openavc/simulator/`): that checks it loads, connects and parses the replies it expects, but the simulator is built from the same reading of the protocol as your driver, so it proves nothing about the device. Mark the models of such a driver `untested` (see [Reporting Test Results](#reporting-test-results)). You do not need to write tests: CI checks every driver the same way (see [What CI checks](#what-ci-checks))

5. **Fork this repo** and add your driver directly to the folder for its `category`:
   - `projectors/` — Projectors
   - `displays/` — Commercial displays
   - `switchers/` — Matrix switchers, presentation switchers, scalers
   - `audio/` — DSPs, mixers, amplifiers, microphones
   - `video/` — Video production software (vMix, OBS, etc.)
   - `streaming/` — Encoders, decoders, media players, wireless presentation
   - `cameras/` — PTZ cameras
   - `lighting/` — DMX, Art-Net, sACN
   - `power/` — PDUs, power sequencers
   - `utility/` — Wake-on-LAN, relays, bridges

   A driver in a sub-folder, or in any other folder, is left out of the catalog, and CI fails naming the folder to move it to.

6. **Add metadata fields to your driver file** (NOT `index.json` — see below)

7. **Make anything that erases ask first.** A command that factory-resets the device, deletes something stored on it (a preset, a user, a file), puts a group of tuned settings back to factory values, or stops or reroutes the whole system declares `confirm` with the sentence to ask, saying what is lost ("Erases every preset and returns the unit to DHCP."). CI fails a command whose id or label says factory, erase, wipe, delete or remove, reset or clear all, or reset or restore defaults when it has no `confirm`.

8. **Rebuild the catalog and validate.** The catalog is generated from the driver files, and it belongs in the same commit as the driver:
   ```bash
   pip install -r requirements-dev.txt
   python scripts/build_index.py          # regenerate index.json, devices.json, shards
   python scripts/build_index.py --check  # what CI runs
   ```
   `--check` speaks for the whole repo, so it needs this repo's layout, its
   `manufacturers.json`, and a rebuilt catalog. To check **one file** before any
   of that exists, run the platform's checker from an OpenAVC checkout — it
   takes any path and runs the same contract rules:
   ```bash
   python -m openavc.drivers.check path/to/my_driver.py
   ```
   See [Checking one driver file](#checking-one-driver-file) below.
   Both print the platform's warnings for a YAML driver as well. A warning never fails the
   build, except one: CI fails a YAML driver whose poll would take longer than
   its poll interval, at its default config or at the largest roster it
   accepts.

9. **Submit a pull request** with your driver file, the regenerated catalog files, and a `manufacturers.json` entry if your manufacturer is new.

## Driver Metadata

`index.json` and `devices.json` are **generated artifacts** — never hand-edit them. The driver file is the single source of truth: add metadata there, then regenerate with `python scripts/build_index.py` and commit the result with your driver.

For YAML drivers, metadata sits at the top level alongside `transport` and `commands`. For Python drivers, it goes inside the `DRIVER_INFO` class attribute.

### Required fields

| Field | Type | Description |
|-------|------|-------------|
| `id` | string | Unique identifier, lowercase + underscores (e.g., `extron_sis`). |
| `name` | string | Human-readable display name. |
| `manufacturer` | string | Must appear in `manufacturers.json`. Add it there first if it's new. |
| `category` | enum | One of: `projector`, `display`, `switcher`, `audio`, `camera`, `video`, `streaming`, `lighting`, `power`, `utility`. |
| `version` | string | Semver. Bump on every change. |
| `author` | string | Your name or GitHub handle. |
| `transport` | enum | One of: `tcp`, `udp`, `http`, `osc`, `serial`. |
| `description` | string | One paragraph for AV integrators. Plain language. |
| `source_url` | URL | The protocol document or canonical implementation you built from. No driver ships without this. |

### Optional fields

| Field | Description |
|-------|-------------|
| `ports` | TCP/UDP ports the device listens on (e.g., `[23]`, `[4352]`). |
| `protocols` | Protocol IDs that auto-discovery probes can identify (e.g., `["pjlink"]`). |
| `simulated` | Set by the catalog build from the files (every YAML driver, and a Python driver whose `<driver>_sim.py` simulates it); a value written here is not used. |
| `verified` | `true` only after testing on real hardware. New contributions: leave `false`. |
| `min_platform_version` | Minimum OpenAVC version (semver). Computed for you — see below. Omit only when the driver uses no field that needs a particular release. |
| `tags` | Lowercase, hyphen-separated keywords for Browse Drivers search (e.g., `["ndi", "ptz"]`). |
| `help` | `{ overview, setup }` block — both non-empty strings. Shown in Browse Drivers. |
| `deprecated` | Mark this driver as superseded. |
| `replacement_id` | Required when `deprecated: true`. Points at the replacement driver's `id`. |
| `compatible_models` | List of `{ manufacturer, models, confidence, notes? }` — see below. |

### `compatible_models` — what makes your driver discoverable

The build script reverse-indexes every `compatible_models` entry into `devices.json`, so AV integrators searching "Sony XBR-65X950H" in Browse Drivers find the right driver. Populate this list from the manufacturer's protocol manual or compatibility chart.

```yaml
compatible_models:
  - manufacturer: Biamp                      # Must match manufacturers.json
    models: [TesiraFORTE AVB, TesiraFORTE CI]
    confidence: full                          # full | partial | untested
    notes: AVB models lack analog I/O         # optional
```

**Model notes are public.** The equipment catalog, manufacturer pages and Programmer display `compatible_models[].notes`. Write for the installer. Name the exact model and firmware where relevant, the functions confirmed on it, setup requirements and any limitations. For example, “Tested on firmware 2.04 for routing and input status. RS-232 remains unverified.” Keep test logs, personal or customer details, capture paths and future checks out of the driver and repository. Check the wording when reviewing a change. The catalog build rejects common work notes but cannot judge every sentence.

Confidence values say how much of the driver has been confirmed on each model:

- `full`: every command and status value the driver has works on these models, confirmed on the hardware. A command that asks before it is sent (one that erases or resets, restarts the device, or takes or hands back a file) can be left untried.
- `partial`: confirmed on the hardware, but a command or status value did not work, or was not tried.
- `untested`: expected to work on these models, from the protocol manual or a related model, but not yet confirmed on the hardware.

A `partial` entry says in `notes` what did not work or was not tried. A [Device Audit](https://docs.openavc.com/device-audit/) suggests `full` or `partial` by these definitions, from what it tried.

Generic protocol drivers (PJLink, SNMP, ONVIF, Modbus, etc.) leave their own `compatible_models` mostly empty — their device coverage comes from `devices-extra.json` entries that point at them.

## Discovery

Every driver should declare a `discovery:` block. Two kinds of declarations:

- **Fingerprints** identify the driver alone — one match is enough. Examples: an mDNS service type, a TCP probe whose response includes a known string, a sibling Python companion file.
- **Hints** narrow candidates — several together produce a *possible* match with a candidate driver list. Examples: a MAC OUI prefix, a hostname regex, an open port, a manufacturer alias.

A driver with no `discovery:` block at all declares no signals. The build script logs a warning so you notice. The driver is still installable manually.

**Always declare hints alongside any fingerprint.** A fingerprint-only driver is fragile: a single device shows up on the network through several scanner paths — SSDP NOTIFY, mDNS announcements, banner-grab on the control port, or just an ARP-table sweep that captures the OUI. A driver declaring only one path matches that one and silently misses the rest, even when the scan already has the device's manufacturer string and hostname in evidence. Hints (`oui`, `hostname`, `port_open`, `manufacturer_alias`) cost nothing to declare and let the driver claim the device regardless of how it was found.

Recommended minimum for a driver that has a fingerprint:

```yaml
discovery:
  # Fingerprint — any one alone identifies this driver
  ssdp: "urn:schemas-upnp-org:device:ZonePlayer:1"

  # Hints — combine alongside any fingerprint
  oui: ["54:2a:1b", "b8:e9:37"]      # vendor's IEEE MAC blocks
  hostname: ["^Sonos-"]               # default factory hostname pattern
  port_open: [1400]                   # control port (TCP only)
  manufacturer_alias: ["sonos"]       # narrows when the scan captures
                                      # a manufacturer string from any source
```

Or for a device with no fingerprint we can match safely (hints only — surfaces as *possible*):

```yaml
discovery:
  oui:
    - "00:0a:45"
  manufacturer_alias:
    - "audio-technica"
```

The matcher is deterministic — there is no scoring. A signal either fires or it does not. Hints never produce *identified* on their own; they produce *possible (candidate: X)*, which is strictly better than *unknown* because the user gets a one-click choice. See the [Creating Drivers](https://github.com/open-avc/openavc/blob/main/docs/creating-drivers.md) guide for the full schema reference and validation rules.

### Adding a custom probe

If your device announces itself with a wire format that isn't already covered by the platform's passive listeners (mDNS / SSDP / AMX-DDP), declare a custom probe directly in the driver YAML:

1. **`tcp_probe:`** — connect to a port, optionally send a query, match the response. Sub-fields: `port`, exactly one of `send_ascii` / `send_hex` (or omit for connect-only banner reads), exactly one of `expect` (substring) / `expect_regex` / `expect_hex`, optional `tls: true` (TLS-wrap the connection without cert verification before send/read, so an HTTPS-only device can be fingerprinted from its landing page — e.g. `GET /` and `expect` a string from the HTML), optional `timeout_ms` (≤ 10000), optional `cross_vendor` flag, optional `extract_manufacturer:` (lifts a string into the manufacturer-alias enrichment path so peer drivers can claim the device via `manufacturer_alias`), optional free-form `extract:` rules for other metadata (model, version).

2. **`udp_probe:`** — broadcast on a port, listen for replies. Same sub-fields as `tcp_probe`. Useful for devices that respond to a directed broadcast on a vendor-specific port.

3. **`python:`** — sibling Python file. Use this when the wire format genuinely can't be expressed declaratively: multi-step handshakes, encrypted payloads, binary fixed-offset parsing, broadcast-then-per-host TCP follow-ups, or multicast with per-send UUIDs. Ship a sibling `<driver_id>_discovery.py` next to the `.avcdriver` and declare `python: {file: ./<driver_id>_discovery.py, cross_vendor: false}` in the YAML. The companion exposes `async def probe(ctx)`; the platform binds sockets via `ctx.source_ip`, exposes the engine's port-scan results via `ctx.hosts_by_open_port`, runs the probe on its own worker thread, and enforces a hard timeout (default 10 s, capped at 30 s). Use async I/O throughout — a probe that blocks in synchronous calls stalls only itself, but gets cut off at the timeout instead of cancelled cleanly.

The schema parser auto-registers two synthetic probe IDs (`custom_<driver_id>_companion_(udp|tcp)`) for `python:` declarations so the matcher binds the emitted evidence back to your driver — without the `python:` declaration the evidence won't drive identification. See `projectors/pjlink_class1_discovery.py` and `utility/crestron_cip_discovery.py` for canonical examples.

### Cross-vendor anchors

Some discovery signals identify a *protocol class* shared by many vendors (a multi-vendor projector control protocol, a multi-vendor camera discovery beacon, a control-system family beacon). Drivers hosting those signals declare `cross_vendor: true` on the relevant fingerprint. When only cross-vendor fingerprints match, the matcher consults peer drivers' hints: a vendor-specific peer matching via `oui`, `hostname`, `manufacturer_alias`, or `port_open` becomes the primary driver, and the cross-vendor anchor follows it in the dropdown on the Discovery card. When your driver's own fingerprint also matches, your driver leads without the hints, whatever kind of signal found the cross-vendor match.

When fingerprints from two drivers both match one device, the Discovery card offers both, so a probe should expect something only your device says. CI replays each captured probe reply in `tests/fixtures/discovery/` through every other driver whose probe sends the same bytes to the same port, and fails if one of them matches it too.

When you bump a driver to use a field your platform target may lack, set `min_platform_version` so older OpenAVC instances grey out the driver instead of trying to parse fields they don't understand.

You don't have to work that version out by hand. Fields added in a particular release say so in their schema description ("Requires platform 0.23.0"), and `build_index.py` reads the same annotation: it computes the highest floor your driver reaches and fails the build when `min_platform_version` is lower, or missing, naming the field responsible. Two floors are not a field: a Python driver declaring below 0.25.0 is refused, because no earlier release loads one, and so is a serial setting in `default_config` written as a word or decimal text (`parity: Even`, `baudrate: "9600.0"`) on a driver declaring below 0.41.0; write `E` and `9600` instead. It reads only what a driver declares, so set the floor yourself for what it does not read: a Python driver that calls `self.local_address()`, or a simulator notice that uses `{state.<key>}` (both 0.37.0). Don't pad the number to be safe, either. That version sets who can install the driver, so an inflated floor shuts out people whose platform would have run it fine.

Discovery keys are the exception: they name the release that first reads them ("Discovery reads it from platform 0.32.0") and do not raise the floor. When your `discovery:` block uses one newer than `min_platform_version`, write `requires:` in the block, set to that release, and an older OpenAVC installs the driver and skips only its discovery hints. The build names the key and the release when it is missing, and refuses a YAML driver that writes `requires:` with a `min_platform_version` below 0.23.0, since an older release refuses the key. One key comes before any release read `requires:`: a probe's `tls`, read from 0.15.0. OpenAVC 0.11.0 to 0.14 refuses a YAML driver that uses it, so a YAML driver that sets `tls` declares `min_platform_version: "0.15.0"` or later. CI also reads every `discovery:` block with the discovery reader of each OpenAVC release the catalog offers the driver to, and fails a driver one of them refuses.

When the device's protocol fits none of these patterns, leave the `discovery:` block empty (or off) and open an issue describing the wire format — or contribute the listener / probe upstream as a generic core capability.

## Help Text

Drivers should include help text to assist users and the AI assistant:

- **Driver-level help** (`help.overview` and `help.setup`): What the driver controls and step-by-step connection instructions. Shown in the Add Device dialog.
- **Command help** (`help` field on each command): What the command does. Shown when selecting commands in the Programmer IDE.
- **Parameter help** (`help` field on each parameter): What values are expected. Shown below parameter input fields.
- **Parameter labels** (`label` on each command parameter): the field's name on every form that sends the command. A parameter with no label shows its key made readable (`input_id` reads "Input ID"), and in a YAML driver it gets a validation warning.

Example for a `.avcdriver` file:

```yaml
help:
  overview: Controls Extron SIS-compatible switchers over TCP or RS-232.
  # Use `|` (literal), not `>` (folded), for numbered steps — folded style
  # joins the lines and the Add Device dialog shows one run-on paragraph.
  setup: |
    1. Connect the device to the network.
    2. Default port is 23 (Extron telnet).

commands:
  set_input:
    label: Set Input
    send: "{input}!"
    help: Route a specific input to all outputs.
    params:
      input:
        type: integer
        required: true
        help: Input number (1-based)
```

For Python drivers, add help to `DRIVER_INFO`:

```python
DRIVER_INFO = {
    # ...
    "help": {
        "overview": "Controls Samsung displays via MDC protocol.",
        "setup": "1. Enable MDC in display settings.\n2. Default port is 1515.",
    },
    "commands": {
        "power_on": {
            "label": "Power On",
            "params": {},
            "help": "Turn on the display.",
        },
    },
}
```

## Device Settings

If the device has configurable values that live **on the hardware** (not just connection config), add a `device_settings` section to your driver. Good candidates: device hostname, NDI source name, video format, tally mode, operation mode.

Each device setting must include:
- **`type`**: `string`, `integer`, `number`, `boolean`, or `enum`
- **`label`**: Human-readable name
- **`help`**: Inline help text explaining what the setting does in context
- **`default`**: A default value
- **`state_key`**: Which state variable provides the current value (defaults to the setting key)

Optional flags:
- **`setup: true`**: Prompt the user to configure this setting when adding the device to a project
- **`unique: true`**: Auto-generate a non-clashing default (e.g., for NDI source names)

For YAML drivers, add a `write` section describing how to push the value to the device. For Python drivers, override `set_device_setting(key, value)`.

See the [Creating Drivers](https://github.com/open-avc/openavc/blob/main/docs/creating-drivers.md) guide for the full device_settings schema and examples.

## Device Log

All transport traffic (TX/RX) is automatically logged in the Programmer IDE's device log — you do not need to add any logging code for protocol communication. If your Python driver overrides `connect()` and creates its own transport, pass `name=self.device_id` so the log entries are tagged with the device name.

Add your own `log.info(f"[{self.device_id}] ...")` calls only for semantic events that interpret protocol data into meaningful state (e.g., "Power: warming" after parsing a status code).

## Testing Requirements

- Test all commands on real hardware (a simulator run checks the driver and OpenAVC, not the device; see step 4 above)
- Verify response parsing returns correct state values from the device's own replies, or from the manual's examples when you have no unit
- Test connection and disconnection behavior
- For polled drivers, verify polling works at the configured interval

## What CI checks

You do not need to write tests to contribute a driver. Run it on real hardware
(or against the simulator while you have no unit, which proves nothing about the
device), and CI runs the same checks over your driver that it runs over every
other driver in the library:

- **The catalog and the contract.** `scripts/build_index.py --check` (see
  [Validation](#validation)). A Python driver's `DRIVER_INFO` is held to the
  same rules as a YAML driver for the sections both declare: state variables,
  child types, a command's parameter aids, `sets:` and `query_for:`, and the
  `push:` and `routing:` blocks.
- **Connect, command, disconnect.** A Python driver that ships a `_sim.py` is
  loaded on the real OpenAVC platform, connected to its simulator, sent its
  first command that takes no parameters, and disconnected. If your simulator
  needs a setting before it accepts the connection (a password, a model), add
  it to `CONFIG` in `tests/_simulated_device.py`.
- **Choices read back in the same words.** Every command choice is sent to the
  driver's simulator and read back: the reading the command sets must show the
  choice, or the label its dropdown shows for it (`HDMI 1`, never the code
  `90` or `30`), and a label sent instead of the value must work too. A
  reading pairs with a command when its name is made of the command's and the
  parameter's words (Set Input Source and Source). It runs in CI's own job;
  run it yourself with
  `OPENAVC_CHECK_COMMAND_WORDS=1 python -m pytest tests/test_command_words_match_readings.py -k my_driver`.
- **Commands that erase ask first.** See step 7 of the checklist.
- **The two default blocks agree.** A field's `default_config` value and its
  `config_schema` default must be the same, or the Add Device form shows one
  value and an install writes the other.
- **Offline sentences.** The sentence a device card shows under **Offline**
  says what the device stopped doing, never "Connected, but".
- **Poll timing.** A YAML driver's poll fits inside its poll interval.
- **No empty sections.** A top-level section with nothing under it
  (`polling:` alone) is left out instead. OpenAVC reads one as absent, but
  older releases refuse the driver or fail its every poll.
- **Discovery captures.** A probe reply captured from a real unit, under
  `tests/fixtures/discovery/`, matches your driver's probe on every OpenAVC
  release the catalog offers it to that reads the probe, and no other
  driver's (see [Cross-vendor anchors](#cross-vendor-anchors)).

To run the checks yourself:

```bash
pip install -r requirements-dev.txt
python -m pytest tests/ -v
```

The checks that load a Python driver need an OpenAVC checkout beside this one:

```bash
OPENAVC_PLATFORM_ROOT=../openavc OPENAVC_REQUIRE_PLATFORM=1 \
    python -m pytest tests/test_connect_lifecycle.py -k my_driver -v
```

When you fix something you found on the hardware, leave a comment at the line
the fix is on: what went wrong, and on which model and firmware. That keeps
the next person from undoing it. The bytes the device sent are worth keeping
too, under `tests/fixtures/<driver_id>/`.

### Checksums and binary framing

If your Python driver computes a checksum, builds a binary frame or encodes a
level into bytes, you may add a test that checks that arithmetic against the
manufacturer's own worked example. It goes in
`tests/protocol_math/test_<driver_id>.py` and names the document and the
example each expected value comes from; `tests/protocol_math/README.md` shows
the shape. That is the only kind of test this library keeps for a single
driver.

## Reporting Test Results

Many drivers ship at `verified: false`, or with `compatible_models` entries marked `untested`: they are built from the manufacturer's protocol manual and have not been confirmed against the specific hardware. A pass against the simulator does not count: the simulator is built from the same reading of the manual. If you run a driver against real equipment, please report what you find. There are two ways, depending on what you saw.

**Run a device audit first, if you can.** OpenAVC's [Device Audit](https://docs.openavc.com/device-audit/) (Devices > Drivers > **Audit a Device**) tests a driver against your unit and writes a report zip: what the device sent on the network, every command you tried and what it did, the traffic both ways, and the exact driver files that ran. Its Report step opens the test report below with the results filled in. Download the zip first and attach it to the issue.

**File a test report.** Use the [Driver test report](https://github.com/open-avc/openavc-drivers/issues/new?template=driver-test-report.yml) issue template (it carries the `test-report` label). Fill in the driver, the model(s) and firmware, what worked, and for anything that misbehaved, the command you sent, the response you expected, and the response you actually got. This is the right path when something did not work as documented, and the low-effort path if you would rather not edit YAML. The raw command/response detail lets the result be folded in correctly.

**Open a pull request.** If you are comfortable editing the driver, a test report usually becomes one or two edits in the `.avcdriver` file:

- Update `compatible_models`. It is an array of groups, so different models can carry different confidence. Set each model's confidence by the definitions under `compatible_models` above: a model where everything worked goes to `confidence: full`; one with quirks or gaps gets its own entry at `confidence: partial` with a `notes:` line saying what did not work or was not tried.
- Fix any commands or response patterns that did not match, and bump the driver `version`.
- Rebuild the catalog (`python scripts/build_index.py`) and validate (`--check`), committing the regenerated files with the driver.

Link the test-report issue from the pull request so the evidence and the change stay connected.

The `verified` flag stays maintainer-controlled: always submit `false`. A maintainer flips it to `true` once at least one model in `compatible_models` has been confirmed end to end on real hardware. Your report or pull request is what earns that.

## Naming Conventions

- Driver IDs: lowercase, underscores (e.g., `extron_sis`, `biamp_tesira`)
- File name: the driver ID (e.g., `extron_sis.avcdriver`). A Python driver's file name cannot start with an underscore or end in `_sim` or `_discovery`: OpenAVC does not load a driver from a file with such a name, and the catalog build refuses it.
- One file per driver. Installing a Python driver downloads the driver and its own `<driver_id>_sim.py` and `<driver_id>_discovery.py`, and nothing else, so put any helper code the driver needs in the driver file. The catalog build leaves out a `.py` file with no `DRIVER_INFO` and names it in a note.
- One driver per device family, not per model
- Name should include manufacturer and protocol (e.g., "Extron SIS Protocol")

## License

All contributed drivers must be released under the **MIT License**. By submitting a pull request, you agree to license your driver under MIT.

## Validation

Validate your driver before submitting:

```bash
python scripts/build_index.py            # Rebuild the catalog from the driver files
python scripts/build_index.py --check    # Validate — this is what CI runs
```

`index.json`, `devices.json`, and the per-category shards under `index/` and `devices/` are generated from the driver files, and they belong in the same commit as the driver that changed them. `--check` fails when they don't match, naming the files and the command that fixes it, so a pull request cannot land a driver whose catalog entry is out of date.

That matters more than tidiness. The catalog records a SHA-256 for your driver file and for any companion that installs alongside it, and OpenAVC refuses a driver whose downloaded bytes don't match the checksum it was given. A stale catalog entry therefore doesn't merely look out of date — it makes that driver impossible to install. Rebuild whenever the files change, including when you only touched a companion.

To catch mistakes as you type, point your editor at the JSON Schema for the `.avcdriver` format. Add this line to the top of your driver file and any editor with YAML Language Server support (VS Code, Neovim, JetBrains, and others) will validate it live:

```yaml
# yaml-language-server: $schema=https://raw.githubusercontent.com/open-avc/openavc-drivers/main/avcdriver.schema.json
```

The schema is checked into the repository root as [`avcdriver.schema.json`](../avcdriver.schema.json), generated from the OpenAVC platform's driver contract so it always matches what the platform actually loads. It covers the same rules CI enforces, so a file that validates cleanly against it is well on its way to passing `--check`.

### Checking one driver file

`build_index.py --check` validates the **catalog**: it needs this repo's folder
layout, its `manufacturers.json`, and a rebuilt index. That is the right gate
for a contribution and the wrong one while you are still writing the driver —
and it is no use at all for a driver you are building for one job and will
never publish.

For that, run the platform's checker on the file itself, from an OpenAVC
checkout:

```bash
python -m openavc.drivers.check path/to/my_driver.py
python -m openavc.drivers.check path/to/my_driver.avcdriver
python -m openavc.drivers.check path/to/a/folder/
```

It works on any path, needs no repo layout and no catalog, and defines no rules
of its own — the verdicts come from the same functions `--check` calls, so the
two cannot disagree. It prints nothing when a single file is clean and exits
non-zero when anything is wrong:

```
my_driver.py: error: commands.power_on: unknown key 'labl' (did you mean 'label'?)
```

This matters most for a **Python** driver. A `.avcdriver` gets live editor
feedback from the `# yaml-language-server:` line above; there is no equivalent
for a `DRIVER_INFO` dict, so the command line is the only place a misspelled
key gets caught before runtime. `python -m openavc.simulator.validate` runs the same
check before its own parity checks, so either command will tell you.

It also checks that your driver's declarations agree with each other. A
`child_type` on a command parameter has to name a type you declared; an
`actions` or `quick_actions` entry has to name a command that exists; a
`child_id` parameter's `min`/`max` have to sit inside that child type's
`id_format` range:

```
my_driver.py: error: commands.set_zone_level.params.zone: child_type 'zne' is not a declared child_entity_type (declared: zone)
my_driver.py: error: actions[3]: command 'query_evrything' is not a declared command
```

Neither shows up on its own. A misspelled `child_type` makes the runtime treat
the id as a plain number, so the error a user eventually sees blames the value
they typed rather than your driver; an action naming no command still draws a
working-looking button that fails when pressed.

The checker also says what it could **not** read: a `DRIVER_INFO` value built
by code rather than written as a literal cannot be evaluated from the source,
and the keys under it go unchecked. Those spots are printed by name rather than
passed over. The same holds for a reference whose *target* is computed — if
your driver builds `commands` at runtime, the checker cannot tell whether an
action's command exists, so it names the skip instead of guessing. A skip is
not a pass; it tells you which of your declarations went unverified.

### Python drivers: the validators above only see what you declare

Everything in this section checks a driver's **declarations**. A Python driver
is also code, and nothing here reads it. CI covers that half by running it: it
loads every Python driver on the real platform and connects each one that
ships a simulator (see [What CI checks](#what-ci-checks)). The rest is proven
on the equipment.

## Using an AI Assistant

If you use an AI coding assistant, point it to [`AGENTS.md`](../AGENTS.md) in the root of this repository. It covers naming conventions, driver metadata, validation, worked examples and the runtime gotchas, and it points at the two things that define the driver contract itself: the generated [`avcdriver.schema.json`](../avcdriver.schema.json) and [`pythondriver.schema.json`](../pythondriver.schema.json) in the repository root, and the [Creating Drivers](https://docs.openavc.com/creating-drivers/) guide. Have your assistant run `python scripts/build_index.py --check` on its output to catch errors before you submit.

## Driver Creation Reference

For complete documentation on driver formats, the `.avcdriver` YAML schema, Python driver API, and the Driver Builder UI, see the [Creating Drivers](https://github.com/open-avc/openavc/blob/main/docs/creating-drivers.md) guide in the main OpenAVC repo.
