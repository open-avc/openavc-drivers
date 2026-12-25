# Writing Device Simulators

This guide explains how to add simulation support to your OpenAVC driver. With a simulator, your driver runs without real hardware: it is answered by a fake protocol server, in the form the driver's own rules describe.

Simulation support is optional but strongly recommended. It enables:

- Driver development and testing without hardware
- Demo environments for integrators evaluating OpenAVC
- Automated testing in CI pipelines
- Training for new AV programmers

**What a simulator proves, and what it cannot.** A simulator is written from the same understanding of the protocol as its driver (a YAML driver's is generated from the driver's own rules), so the two agree by construction. A driver that works against its simulator is shown to load, connect, send its commands and parse the replies it expects, and OpenAVC is shown to run it correctly. A simulator cannot catch a misreading of the protocol: if the manual was read wrong, the driver and the simulator are wrong together. Only the real device proves a driver, so a driver tested only against its simulator has its models marked `untested`.

## How Simulation Works

The [OpenAVC Simulator](https://github.com/open-avc/openavc) (included in the main OpenAVC repo at `openavc/simulator/`) is a standalone application that runs alongside OpenAVC. It discovers your driver files, starts fake protocol servers (TCP, HTTP, or OSC), and responds to commands using the rules you define. OpenAVC drivers connect to these servers instead of real hardware. From the driver's perspective, it's talking to a real device.

```
OpenAVC                          Simulator
┌──────────┐   TCP/HTTP/OSC   ┌──────────────┐
│  Driver   │ ──────────────► │  Fake Device  │
│ (PJLink)  │ ◄────────────── │  (PJLink Sim) │
└──────────┘                  └──────────────┘
  Thinks it's                   Answers the way
  real hardware                 the driver expects
```

## Effort Levels

| Level | Driver Type | Your Work | What You Get |
|-------|-------------|-----------|-------------|
| **0** | YAML (`.avcdriver`) | Nothing | Auto-generated simulator from your command/response definitions |
| **1** | YAML (`.avcdriver`) | Add a `simulator:` section | Enhanced realism: delays, state machines, error modes |
| **2** | Python (`.py`) | Run scaffold tool, fill in protocol logic | Full simulator with all framework features |
| **3** | Python (`.py`) | Custom connection handling | Advanced: auth handshakes, subscriptions, push messages |

---

## Level 0: YAML Auto-Generation (No Work Required)

If your driver is a YAML `.avcdriver` file, it already has everything the simulator needs. The simulator reads your `commands`, `responses`, and `state_variables` sections and automatically generates a working protocol responder.

**How it works:**

1. Your `commands` section tells the simulator what data to expect (incoming commands)
2. Your `responses` section tells the simulator what format to reply in
3. Your `state_variables` section tells the simulator what state to track and what controls to show in the UI

The simulator reverses these definitions: when it receives data matching a command's `send` template, it updates state and responds using the matching response format.

The Simulator UI auto-generates controls from your `state_variables`: booleans become toggles, integers, numbers and floats with min/max become sliders, enums become dropdowns, and strings become read-only indicators. Labels come from each variable's `label` field, and a slider picks up the variable's declared `step` and `unit` when present. No UI configuration needed.

**Example:** Given this driver definition:

```yaml
commands:
  set_volume:
    send: "{level}V"
    params:
      level: { type: integer }

responses:
  - match: 'Vol(\d+)'
    set: { volume: "$1" }
```

The auto-generated simulator will:
1. Receive `60V` from the driver
2. Recognize it as `set_volume` with level=60
3. Update its internal `volume` state to 60
4. Respond with `Vol60` (matching the response format)

**What auto-gen handles:** Commands with parameters, queries, boolean toggles (`mute_on`/`mute_off`), state tracking.

**Replies come back in the form your response rules read.** A reply carries a value in as many digits as your response rule reads: a rule reading `(\d{3})` is answered `030`, never `30`, which that same rule would reject. A state variable that declares `scale`, `offset` or `unknown` (platform 0.37.0) is held in real units and answered in the raw number the rule reads, with an empty value sent as the first `unknown` code. A raw passthrough command (`send: "{command}\r"`, one parameter and nothing else) gets no handler: it describes no protocol, and as a handler it would match every line meant for the commands and settings after it. A response rule that reads several values off one line (a channel's gain, level and mute in one notice) is answered with every one of them from the simulated device's current state, whichever is being reported, and the line is not sent until each holds a value its field can carry; a number variable holding a whole number is sent as `5` to a rule that reads digits (from OpenAVC 0.42.0; before, the other fields went out empty or as `0`, which the driver read as real values, and a whole number went out as `5.0`).

**Replies come back in the driver's framing.** A driver that reads its replies through a `frame_parser` (`length_prefix` or `fixed_length`) gets each reply, and each value the device sends unprompted, in that frame, built from the same fields the driver reads it with. Constant header bytes go out as zero bytes, which the driver skips unread (platform 0.41.0). A `send_frame` header, when the driver declares one, wraps them instead, with its real header bytes. A reply that does not fit the frame (a `fixed_length` reply of another length) goes out as it is, and the simulator's log says why.

**The device's settings fill the templates** (platform 0.41.0). A command's `send`, a `udp:` payload, a response rule's `match:` and an OSC `address:` that name a config field are filled with the simulated device's settings the way the driver fills them: your `default_config`, the device's own settings over it, then your `config_derived` values. A display addressed by its ID (`send: "{set_id:02d}PWR1\r"`, `match: '{set_id:02d}PWR(\d)'`) is recognized as `01PWR1` and answered as `01PWR1`, and an OSC device under an optional workspace prefix (`config_derived: { ws: "/workspace/{workspace_id}" }`) is answered at the address the driver sends to. A placeholder named for one of the command's own parameters takes the parameter's value, as it does when the driver sends.

The command-to-state link normally comes from naming conventions (`power_on` sets `power`; a param named like a state variable feeds it). When the names don't line up, declare the link on the command instead of writing a simulator handler (requires platform 0.24.0): `sets: { master_volume: "{level}" }` says the command sets that variable to the parameter's value (a literal like `sets: { power: true }` works too), and `query_for: power` marks a command as a status query the simulator answers with that variable's current value. A polling entry can carry the same pairing in mapping form — `{ send: "V\r", query_for: volume }` — for terse queries whose text says nothing about what comes back. Declared semantics always beat name inference. If the driver declares an `auth: telnet_login` block, the simulator also mirrors the login handshake — it presents the prompts, honors the declared `line_ending`, and skips authentication when the driver would (`skip_if_empty` with a blank username). It accepts any credentials except the designated bad credential: a username or password of `invalid` makes it reject the login (emitting `failure_pattern` when declared, otherwise re-prompting for the username) so you can test the driver's auth-failure path. When the driver skips its sign-in for a blank credential, the device also offers the **Device asks for a sign-in (even with none set)** error mode: switched on, it prompts whatever the device's settings say, the way a unit with a password set does, and a device with the setting left blank shows as refusing the login (OpenAVC 0.38.0 and later).

A parameter is read from its own place in the `send` template, whatever order the `params` are declared in, and a parameter with a `map:` is matched on the device's word and stored as the value it stands for, so `sets: { audio_source: "{source}" }` with `map: { none: "2" }` stores `none` and answers the way your response rule reads it back (from OpenAVC 0.42.0; before, an undeclared command read its parameters in declaration order, and a mapped parameter stored the device's word and went unanswered).

**Child entities** are modeled too (requires platform 0.24.0). A driver that declares `child_entity_types` gets an independent state map per child, kept under dotted keys like `output.2.input` and shown per child in the Simulator UI:

- The simulated roster comes from the type's `instances:` rule resolved against the device config, from any dotted keys you seed in `simulator: initial_state`, and from the project's configured children.
- A per-child poll entry that declares its pairing — `{ each_child: output, send: "{child_id}%", query_for: input }` — is answered from each child's own state, with the reply text derived from your `child_set:` response rules.
- A response rule's `then_query:` entries (platform 0.38.0) are answered the same way as poll entries. One sent once whose `{child_id}` names the child the rule writes is answered for every child of that type.
- A list read is answered with every child it covers, in the shape of your `child_list:` rule: a query sent once with `query_for: output.input`, or a per-child entry with `page_size:`, answered from the child it names onward. One item that carries two of a child's values (a single digit for both mutes) cannot be written from one variable, so give that query a `command_handlers` entry.
- A command with exactly one `child_id` parameter applies its `sets:` / `query_for` (naming the child type's state variables, or a property every child has: `online`, `label`, `offline_reason`, `offline_detail`) to the addressed child, and answers from that child's state. A command addressing a child outside the roster goes unanswered, like real hardware ignoring a port it doesn't have. A child type with text ids (`id_format: { type: string }`) is addressed by the id as the driver sends it (`3A`, `dante_1`), and a `child_id` parameter with a `map:` by the device's word for the id (from OpenAVC 0.42.0; before, only an id written in digits matched).

**A command that sends a datagram beside the transport** (a `udp:` block: a Wake-on-LAN magic packet, a message to a presentation's UDP receiver; requires platform 0.34.0) is received too. A TCP or HTTP device that declares one also listens for UDP datagrams on its own port number, so the datagram appears in the Simulator UI's protocol log instead of vanishing. A `payload` runs through the same command pipeline as a line on the transport (its `sets:` apply, its name is inferred the same way); a `magic_packet` applies the command's declared `sets:`, so a wake written as `power_on` with `sets: { power: true }` turns the simulated display on the way the real one comes on. Nothing is answered on the side channel: the driver's socket closed with the send, and a real device replies on its control link.

**Device settings are answered too** (requires platform 0.34.0). A `device_settings` entry's `write` carries the same templates a command's `send` does and its `state_key` says where the value lands, so the simulator builds a handler from the pair: writing a setting from the IDE updates the simulated device and is reported back the way the real one reports it, which is what the platform waits for before the setting stops showing as pending. Two details it handles for you, because real drivers need them: a write that carries `{config_field}` placeholders is substituted the way the driver substitutes it before sending, and a write that is a set followed by a read-back query (two commands joined by the terminator) is matched on the segment carrying the value — the query is answered by whatever answers queries. A setting that declares a `map` (platform 0.37.0) is matched on the device's own word and stored as the value the word stands for, so `< SET HIGH_DENSITY ON >` sets a boolean to true. A setting written over HTTP is matched on its whole request, and its value is read wherever its `write` carries it: the path, `query_params` or the body (from OpenAVC 0.42.0; before, a JSON body written with spaces, a `query_params` value or an escape such as `%23` in the path kept the write from matching). A setting written over OSC (`address:`) is not covered; OSC is answered from your `responses` address mappings instead. No `simulator:` section is needed for any of this. A driver that already has one keeps winning: an explicit handler matching the same text is used ahead of the generated one.

**What auto-gen does NOT handle:** Realistic delays, power warmup/cooldown, error modes, non-Telnet authentication schemes, custom push message formats, and commands whose state effect is neither declared (`sets` / `query_for`) nor inferable from naming conventions. For these, add a `simulator:` section (Level 1). Note that basic state change push (TCP, UDP, OSC) works automatically without any configuration.

---

## Level 1: YAML Enhancement (15 Minutes)

Add a `simulator:` section to the end of your `.avcdriver` file to enhance the auto-generated behavior. Everything in this section is optional and merged on top of what the auto-gen produces. A setting left empty (`initial_state:` with nothing under it) reads as if it were not there; leave it out of a driver you publish, because older OpenAVC releases do not read it that way, and the catalog build asks you to remove it.

### Initial State

Override the default state values. Without this, the auto-gen uses type defaults (0 for integers, false for booleans, empty string for strings).

```yaml
simulator:
  initial_state:
    input: 1
    volume: 50
    mute: false
    firmware: "2.1.0"
    model: "DXP 168"
```

Each key is a state key, written as text. Quote a key made of digits (`"5": 1`): YAML reads `5: 1` as a number, which Validate refuses (OpenAVC 0.41.0 and later; the simulator reads it as `"5"`).

### Delays

Add realistic response timing:

```yaml
simulator:
  delays:
    command_response: 0.02   # 20ms delay before responding (seconds)
```

`command_response` is how many seconds the device waits before each reply; 0 answers at once. A simulator that leaves it out waits 0.005 seconds, a Python simulator's `SIMULATOR_INFO` included. Set it to how fast the device answers: the device answers one message at a time, so a slow reply holds up the messages behind it. The driver's `inter_command_delay` spaces what the driver sends and does not change it. An MQTT or SNMP simulator answers at once and reads no delay.

### Command Handlers

Define handlers for commands the auto-gen can't infer. These are merged with auto-generated handlers. If a pattern matches both an explicit handler and an auto-generated one, the explicit handler wins.

```yaml
simulator:
  command_handlers:
    # Handle a query that auto-gen can't link to a state variable
    - receive: "N"
      respond: "DXP 168\r\n"

    # Handle a query using current state
    - receive: '\*Q'
      respond: "Ver{state.firmware}\r\n"

    # Handle a command with a capture group
    - receive: '(\d+)\.'
      set_state: { preset: "{1}" }
      respond: "Rpr{1}\r\n"
```

**Template handler fields:**

| Field | Description |
|-------|-------------|
| `receive` | Regex pattern to match incoming data (anchored to full line) |
| `respond` | Response template. `{1}`, `{2}` are regex capture groups. `{state.key}` inserts current state, as the device's own number when the variable declares `scale` or `offset` (openavc 0.37.1). A child's value is `{state.<type>.<id>.<variable>}`, for example `{state.zone.1.level}`. From OpenAVC 0.42.0, `{state.key}` takes a format spec here as it does in a notification: `{state.level:03d}` zero-pads, and `{state.mute:d}` sends a boolean as `1`/`0`. An earlier release's simulator sends a placeholder with a spec as written. An escape typed in it is a byte: see **Escapes** below. |
| `set_state` | Dict of state changes to apply when matched, in the order written, before `respond` is filled. A value made from a capture (`{1}`) or `{state.key}` is read as the device's own number and stored in real units when the variable declares `scale` or `offset` (openavc 0.37.1); a value with neither is stored as written. |

**Escapes.** From OpenAVC 0.43.0, `respond` and `notifications` take the escapes a command's `send` does (`\r`, `\n`, `\t`, `\\`, `\xHH`), so `respond: '\x02PWR 1\x03\r'` and `respond: 'PWR 1\xFE'` go out as the bytes they name. A value filled into the template goes out as it is. An HTTP reply, and a message sent as an event stream or an HTTP callback, goes out as written. A command written with escapes is recognized by the bytes the driver sends. An earlier release's simulator sends an escape typed in single quotes as the characters you typed: write `respond:` in double quotes if the driver has to simulate on one, and note that double quotes send a byte above 7F as two bytes.

**Regex escaping in YAML:** Use single quotes for patterns. Within single quotes, backslashes are literal, so `'\d+'` is the regex `\d+`. If you need a literal backslash in the regex, use `'\\'`. Do NOT double-escape: `'\\d+'` would be the regex `\\d+` (literal backslash followed by d), which is wrong.

**Never end a pattern with a literal space.** Incoming data is stripped of surrounding whitespace before it is matched, so a pattern ending in a space can never fire. This matters for the protocols that put a space before their terminator: if the device expects `g_mute O 0000 00 NC \r` on the wire, the handler still has to be written `'g_mute O 0000 00 NC ?'` with the space optional, because by match time the trailing space is gone. Nothing warns you about this. The driver keeps working against real hardware while the simulated device answers an error to every one of those commands, so it looks like the device is rejecting them rather than like a typo in the pattern.

### Script Handlers

For protocols that need conditional logic, math, or config variable access, use a `match:` + `handler:` pair with inline Python:

```yaml
simulator:
  command_handlers:
    - match: '#ROUTE (\d+),(\d+),(\d+)'
      handler: |
        mn = config.get("machine_number", "01")
        layer = match.group(1)
        output = match.group(2)
        inp = int(match.group(3))
        state["input"] = inp
        respond(f"~{mn}@ROUTE {layer},{output},{inp}\r\n")
```

**Script handler fields:**

| Field | Description |
|-------|-------------|
| `match` | Regex pattern to match incoming data (anchored to full line) |
| `handler` | Inline Python code executed when the pattern matches |

The handler code has access to:

| Variable | Description |
|----------|-------------|
| `match` | The regex match object (use `match.group(1)`, etc.) |
| `state` | Mutable state dict, in real values (after `scale` / `offset`). Writes trigger UI updates. |
| `config` | Device config from the project file |
| `respond(text)` | Send a response to the driver. Include the protocol delimiter. For a reply holding a byte above 7F, pass bytes (OpenAVC 0.43.0 and later): `respond(b"PWR 1\xfe")`. |
| `reply(key)` | The text the device sends to report a state key's current value: the same reply a query of that key gets, in the device's own numbers (converted, padded to the width its rule reads), without the delimiter. `None` when no response rule describes the key, or when none of the rules that do would read its current value back. For a handler answering a "report everything" request, so it never repeats a conversion: `respond("".join(text + ">" for text in map(reply, keys) if text))`. TCP, serial and UDP handlers; needs platform 0.37.0. |
| `notify(text)` | Send an unsolicited message on the device's push channel: the change notice or subscription update a real device emits *after* acknowledging a write. Delivered where this device's notifications go (its multicast group, SSE stream, dial-back subscribers, webhook callbacks or UDP listener port; with no push block, every connected TCP client, or the last UDP peer). The delimiter is appended for you. |
| `re`, `int`, `float`, `str`, `bool`, `max`, `min`, `round`, `abs`, `len`, `format`, `range`, `list`, `dict`, `set`, `tuple`, `sorted`, `enumerate`, `isinstance` | Built-in functions |
| `json` | The standard `json` module, for a device whose protocol is JSON: `json.loads(match.group(0))` to read the request, `json.dumps(...)` to build the reply. Needs platform 0.34.0 — on an older simulator the name is missing, the handler raises, and the device answers nothing. |
| `True`, `False`, `None` | Built-in constants |
| `Exception`, `ValueError`, `TypeError`, `KeyError`, `IndexError`, `AttributeError`, `ZeroDivisionError`, `RuntimeError`, `StopIteration` | Exception types — so `try/except` blocks work |

The same set is available to both TCP/serial and OSC handlers. (For OSC handlers the match-related variable is `address` plus an `args` list, and `respond(address, args)` sends an OSC message.)

**What a handler on an HTTP device matches.** Each request reaches the handlers as one line: the method, a space, then the path with its query (`GET /api/status?zone=1`), then `|` and the body when there is one (`PUT /api/gain|{"gain":7}`). The path and query are decoded once: `%23` in a path arrives as `#`, a `+` in a query arrives as a space, and a name of `Rock & Roll` arrives as `?name=Rock & Roll`, which a capture such as `name=(.+)` reads whole. A JSON body arrives the way the driver sends it, written with no spaces (`{"gain":7}`), however the driver file spaces it. From OpenAVC 0.42.0, a `%25` arrives as `%`; before, it was decoded a second time.

**On an HTTP device, the handler decides the answer's status.** A reply is sent as the body of a 200. A template handler with no `respond:`, and a command or setting write the simulator carries out on its own with nothing to report, answer an empty 200. A script handler that calls no `respond()` answers 404, which is how a script plays a device refusing a request; call `respond("")` for an empty 200 instead. A request no handler matches is a 404 too, and so is a command a state machine refuses or one that names a child the device does not have. The driver reports a command answered 400 or above as not done (OpenAVC 0.41.0 and later), so a handler that forgets to answer shows up as a failed command.

**An HTTP driver with no `command_handlers` of its own** (a Generic HTTP device, a new driver from the Driver Builder) gets one per command from OpenAVC 0.41.0: matched on its method, path and query, whatever its body, it applies what the command `sets:` (or its parameter names imply) and answers its `query_for:` reply, or an empty 200. A value carried only in the body is not read, so write a handler for a command whose effect is in its body. Once you write handlers, the simulator answers HTTP only the way they say, so a request none of them matches is the device's 404, as it is on a device that has no such route.

State changes made via `state["key"] = value` are reflected in the Simulator UI in real time. Child-entity state uses the dotted key form — `state["output.2.input"] = 5` moves output 2's routed input, and the auto-generated per-child query for that child answers with the new value.

**When to use script vs template handlers:** Use template handlers (`receive:` + `respond:`) for simple command/response patterns. Use script handlers (`match:` + `handler:`) when you need conditionals, math, config access, or complex state logic.

### State Machines

For devices with stateful transitions (projectors warming up, displays going through boot sequences):

```yaml
simulator:
  state_machines:
    power:
      # Quote "off" and "on". YAML reads them bare as booleans, so an
      # unquoted list becomes [false, "warming", true, "cooling"] and the
      # machine publishes True/False where your driver's response patterns
      # expect the words — see the warning below this block.
      states: ["off", warming, "on", cooling]
      initial: "off"
      transitions:
        # trigger matches command names from your commands: section
        - { from: "off", trigger: power_on, to: warming }
        - { from: warming, after_seconds: 3.0, to: "on" }      # auto-transition after delay
        - { from: "on", trigger: power_off, to: cooling }
        - { from: cooling, after_seconds: 2.0, to: "off" }
        - { from: warming, trigger: power_off, to: cooling }   # can interrupt warmup
        - { from: cooling, trigger: "*", reject: true }        # reject commands during cooldown
```

**Transition fields:**

| Field | Description |
|-------|-------------|
| `from` | State this transition applies in |
| `trigger` | Command name that triggers this transition, or `"*"` for any command |
| `to` | State to transition to |
| `after_seconds` | Auto-transition after this delay, a number of seconds from 0 up (no trigger needed) |
| `reject` | If true, commands matching this trigger are rejected (no response) |

**Quote every state named `off`, `on`, `yes`, `no`, `true` or `false`.** YAML
reads those bare words as booleans, not strings. Written unquoted, a machine
declared as `states: [off, warming, on, cooling]` with `initial: off` loads as
`states: [false, "warming", true, "cooling"]` with `initial: false` — which is
internally consistent, so nothing rejects it. What breaks is downstream: the
simulator then publishes `True` where your driver's response pattern expects
`on`, the reply it builds reads `PWR=True` instead of `PWR=1`, the pattern
never matches, and that one state variable stops updating for good while every
other value stays correct and the device still shows connected. Quote them and
none of this happens.

**How transitions are resolved:** a transition that names the command exactly always beats a `"*"` wildcard, no matter which is listed first — so `reject: true` with `trigger: "*"` means "reject everything this state doesn't explicitly handle" and can safely sit above or below the specific transitions for that state. If two transitions name the same `from` and `trigger`, the first listed wins (the validator warns that the second is unreachable). Rejects follow the same rules: a specific transition is never vetoed by a `"*"` reject in the same state.

Every `after_seconds` transition declared for a state is armed when the state is entered — you can pair a fast path with a longer fallback timeout. The first timer to fire wins and cancels the rest.

The state machine's current state is stored as a state variable with the machine's name (e.g., `power`). When a command triggers a transition, the state updates automatically. Timed transitions (like warmup delays) happen in the background.

### Error Modes

Every simulator offers `communication_timeout` ("Device stops responding", behavior `no_response`) without declaring it. Define the error conditions particular to your device, to toggle on and off from the Simulator UI:

```yaml
simulator:
  error_modes:
    garbled_response:
      description: "Corrupted data on the wire"
      behavior: corrupt_response

    lamp_warning:
      description: "Lamp approaching end of life"
      set_state: { lamp_hours: 19500 }

    overtemp:
      description: "Device overheating"
      set_state: { error_status: "002000" }
```

**Built-in behaviors:**

| Behavior | Effect |
|----------|--------|
| `no_response` | Simulator sends nothing: no replies, no greeting or login prompt, no unsolicited updates (tests timeout and offline handling) |
| `corrupt_response` | Random byte corruption in responses |

Declaring a mode with `no_response` (to give it the device's own wording, say) replaces the built-in `communication_timeout`, so the device never lists the same failure twice. Only the two values above are wired into the simulator transports. Error modes without a `behavior` field — or with an unrecognized value — only apply `set_state` changes. That's useful for simulating device-reported conditions (lamp warnings, temperature alerts) that change the device's status responses without affecting the wire-level transport.

If you want to test TCP connection drops, use the **Network Conditions** controls in the Simulator UI (instability presets) rather than an error mode — connection-drop behavior lives in the network-conditions layer, not in `error_modes`.

### Capacity

A device reads what it receives into a buffer of fixed size and works through it one message at a time; what arrives while the buffer is full is lost. Declare the device's numbers so the Simulator UI's **Capacity** setting uses them:

```yaml
simulator:
  capacity:
    rx_buffer: 64        # bytes the device holds before it reads them
    process_ms: 20       # milliseconds per message before it takes the next
    on_overflow: discard # or silence
```

In a Python simulator, the same mapping goes in `SIMULATOR_INFO["capacity"]`.

| Field | Meaning |
|-------|---------|
| `rx_buffer` | Bytes the device holds before it reads them. What arrives while they are all in use is lost. Required. |
| `process_ms` | Milliseconds the device spends on each message before it takes the next. Required. Not `delays.command_response`, which is how long a reply takes: the simulator answers one message at a time, so a message takes the longer of the two. |
| `on_overflow` | `discard` (the default): the device carries on with what it kept. `silence`: it stops answering until the connection closes; over UDP or OSC, until Capacity is switched off. |

Capacity is off until **Limit what this device can take in** is ticked under Capacity on the device's card in the Simulator UI, so declaring it changes nothing in an ordinary simulator run. Switched on, a driver that sends a burst faster than the device can take it loses part of it, the way it does on the device. A driver that declares nothing gets the simulator's own numbers, which are not any device's. A message is what the simulator reads as one: a line, a frame ending in its `delimiter`, or one `send_frame` packet. HTTP, MQTT and WebSocket devices have no Capacity setting; every other device does. In a YAML driver it raises the driver's `min_platform_version` to 0.37.0 when the catalog is built.

### One Connection at a Time

Many displays and projectors serve one TCP control connection and no more. What such a device does when a second connection arrives decides whether anything else that connects to it (a scan, a connection test, a second controller) takes it from the controller. Declare what the device was seen to do:

```yaml
simulator:
  single_client: newest   # or oldest, or reject
```

In a Python simulator, the same value goes in `SIMULATOR_INFO["single_client"]`.

| Value | When another connection arrives |
|-------|---------------------------------|
| `newest` | The new connection takes over. The one already open gets no more answers and is not closed, so its controller hears nothing until it notices the silence and reconnects. |
| `oldest` | The connection already open keeps the device. The new one stays open and gets no answers, not even a greeting. |
| `reject` | The new connection is closed as soon as it opens. |

The simulated device behaves this way from the start, and **Connections** on its card in the Simulator UI changes it per device. A connection that stops getting answers gets none until it reconnects. Leave it out for a device that answers every connection. It applies to TCP devices only, and it does not raise the driver's `min_platform_version`: OpenAVC 0.38.0 and later act on it, and an older release ignores it.

### Complete Example

Here's a full `simulator:` section for an Extron SIS switcher:

```yaml
simulator:
  initial_state:
    input: 1
    volume: 50
    mute: false
    firmware: "1.04"
    signal_active: true

  delays:
    command_response: 0.02

  # Enable push: state changes are pushed to connected drivers
  push_state: true

  # Optional: override push format for mute (value-specific messages)
  notifications:
    mute:
      'true': 'Amt1'
      'false': 'Amt0'

  command_handlers:
    - receive: "N"
      respond: "SIS 1616\r\n"
    - receive: '\*Q'
      respond: "Ver{state.firmware}\r\n"
    - receive: '(\d+)\.'
      respond: "Rpr{1}\r\n"
    - receive: '(\d+),\.'
      respond: "Spr{1}\r\n"

  error_modes:
    garbled_response:
      description: "Corrupted serial data on the wire"
      behavior: corrupt_response
```

### Controls Schema

By default, the Simulator UI renders category-based panels (projector gets power/input controls, audio gets level/mute, etc.). For devices that need custom controls (matrix switchers with multiple outputs, multi-channel DSPs, devices with non-standard state), add a `controls` array to your `simulator:` section.

When a `controls` array is present, the UI renders those controls instead of the default category panel.

**Control types:**

| Type | What it renders | Required fields |
|------|----------------|-----------------|
| `power` | Power button with LED indicator | `key` |
| `select` | Button group | `key`, `options` (each a value the state key holds: text, a number or true/false); optional `labels` (button text keyed by the option) |
| `slider` | Range slider with value display | `key`, `min`, `max`; optional `step`, `unit` |
| `toggle` | On/off toggle button | `key`; give it a `label`, which it shows with ON or OFF. `on_value` and `off_value` are what the state key holds when it is on and off, as your simulator keeps it (`1` and `0`, `"on"` and `"off"`); true and false when left out |
| `matrix` | Input x output routing grid | `inputs`, `outputs`, `state_pattern`; optional `input_labels`, `output_labels` |
| `meters` | Vertical level meter bars | `channels`, `key_pattern`; optional `mute_pattern` |
| `presets` | Numbered/named preset buttons | `key`; `count` or `names` |
| `group` | Groups other controls with a label | `controls` (nested array); give it a `label` |
| `indicator` | Read-only status display | `key`; give it a `label`; optional `color_map` |

All control types also accept an optional `label` field. A toggle, group or indicator without one shows "undefined" where its label goes.

`python -m openavc.drivers.check`, Validate, the Driver Builder's save and the catalog build refuse a control of any other type, naming the nine, one missing a required field, and a value of the wrong kind, such as an option written as a mapping. The Simulator UI shows "Unknown control type" in the place of a type it does not draw.

**Matrix switcher example:**

```yaml
simulator:
  initial_state:
    route_1: 1
    route_2: 1
    route_3: 1
    route_4: 1
    volume: 50
    mute: false

  controls:
    - type: matrix
      label: Video Routing
      inputs: 8
      outputs: 4
      state_pattern: "route_{output}"
    - type: slider
      key: volume
      label: Master Volume
      min: 0
      max: 100
    - type: toggle
      key: mute
      label: Audio Mute
```

The `state_pattern` field uses `{output}` as a placeholder. For output 1, the state key is `route_1`; for output 2, `route_2`, and so on. Each state key holds the currently routed input number.

**Multi-channel DSP example:**

```yaml
simulator:
  controls:
    - type: group
      label: Channel 1
      controls:
        - type: slider
          key: ch1_level
          label: Level
          min: -80
          max: 12
          unit: dB
        - type: toggle
          key: ch1_mute
          label: Mute
    - type: group
      label: Channel 2
      controls:
        - type: slider
          key: ch2_level
          label: Level
          min: -80
          max: 12
          unit: dB
        - type: toggle
          key: ch2_mute
          label: Mute
    - type: presets
      label: Presets
      names: [Meeting, Presentation, Video Call, All Mute]
      key: active_preset
```

**Indicator with color mapping:**

```yaml
- type: indicator
  key: signal_active
  label: Signal
  color_map:
    "true": "#22c55e"
    "false": "#6b7089"
```

**Meters for multi-channel level display:**

```yaml
- type: meters
  label: Channel Levels
  channels: 4
  key_pattern: "level_{ch}"
  mute_pattern: "mute_{ch}"
```

The `key_pattern` and `mute_pattern` use `{ch}` as a placeholder, numbered starting from 1. The meter bars show the level value normalized to 0-100.

Controls are optional. Drivers without a `controls` array continue to use the default category-based panel. Most YAML auto-gen drivers work well with the defaults.

### State Change Push (TCP, UDP, OSC)

Many AV devices push unsolicited messages to connected clients when state changes, without being polled. For example, Extron devices in verbose mode send `Vol50` when volume changes, Audio-Technica mixers send `MD output_mute_notice ...` when someone mutes an output, and Shure microphones send `< REP DEVICE_AUDIO_MUTE ON >` when the physical mute button is pressed.

**Simulators with `push_state: true` push state changes to connected drivers.** When state changes (from a simulator UI control, a command handler, or the API), the simulator formats the update using the driver's existing `responses:` patterns (the `StateResponse` format) and broadcasts it to all connected clients. The driver's response matchers handle these messages the same way they handle polled responses, so state updates in OpenAVC are instant.

Without `push_state: true` or a `notifications` section (below), the simulator is poll-only, matching real devices that don't send unsolicited updates. A `notifications` template is sent whether `push_state` is set or not, and the device's card in the Simulator UI reads **Pushes state changes** when either can reach the driver. Only set this flag for devices that actually push state changes in their protocol (e.g., Extron verbose mode, Shure subscription updates).

HTTP simulators are always poll-based regardless of the flag. State changes from the simulator UI are visible to the driver on its next poll cycle.

A UDP device has no connections to push to, so it pushes to the last peer it heard from, which is the driver once it has sent anything. `push_state: true` and `notifications:` templates both deliver there, and so does a handler's `notify(text)`.

From OpenAVC 0.42.0, an OSC device answers a query of one of your `responses` addresses (the address sent with no arguments), and pushes a change, with that address's whole message: every variable the rule's mappings name, each at the argument its `arg` names and in that mapping's own `map:` words. A value the map does not name goes out as the device's own number, which the driver reads as it came. A variable that more than one address reports is pushed on the last of them. A value no argument can carry, such as text where the mapping's `type` is a number, is neither answered nor pushed.

**A Python simulator pushes in its own code** (`push()`, `push_to()`, `send_to_listener()`, `push_sse_event()`, `send_trap()`), so the platform cannot tell that it does. Put `"push_state": True` in its `SIMULATOR_INFO` and its card reads **Pushes state changes** (OpenAVC 0.41.0 and later; an older Simulator ignores it). It changes nothing else: the simulator still decides what it sends and when.

### Notifications (Custom Push Format Override)

When `push_state: true` is set, the default push format uses the driver's existing `responses:` patterns. When more than one response rule sets the same value (a rule for the device's special codes ahead of the general one), a push takes the form of the first rule that reads the value back, so 400 goes out as `00400` when the general rule reads five digits. If your device's unsolicited message format differs from the standard response format (for example, different prefixes for pushed vs. polled responses, or value-specific messages like `Amt1` vs. `Amt0`), add a `notifications` section to override the push format:

```yaml
simulator:
  notifications:
    # Wildcard: any value change sends a message with {value} replaced
    volume:
      '*': 'Vol{value}'
    input:
      '*': 'In{value} All'

    # Value-specific: different messages for different values
    mute:
      'true': 'Amt1'
      'false': 'Amt0'
```

When a `notifications` entry covers the new value (a template for that value, or `'*'`), it replaces the auto-generated push for that change: the driver gets the notification once, not the automatic push followed by it. A value with no template, and a variable without a `notifications` entry, still use the automatic format.

**Template variables:**
- `{value}` is replaced with the new state value, as the device's own number when the variable declares `scale` or `offset`
- `{key}` is replaced with the state variable name
- An optional format spec renders the value like Python's `format()`: `{value:d}` turns a boolean into `0`/`1` (handy for protocols whose frames carry numeric flags), `{value:04X}` hex-pads, and so on. Values that can't take the spec fall back to plain text.
- `{state.<key>}` is replaced with another simulator state key's current value, also as the device's own number, and takes the same format specs. The catalog build does not raise `min_platform_version` for it, so set `min_platform_version: "0.37.0"` yourself. Use it when one notice reports several fields and only one of them changed: `'In {state.in1_gain},{value},{state.in1_mute:d}'` for a level change (openavc 0.37.0).

**Multicast push drivers.** When the driver declares a multicast `push:` block (a device whose notifications go to a multicast group instead of the control connection), the simulator emits every `notifications` template to that group and port — and does **not** send them to connected control clients, matching the real device. `push_state` is not required for this path; just author the `notifications` map so its output matches the driver's response rules. The group and port resolve from the driver's config fields the same way the live driver resolves them. One note for multi-device testing: simulated devices all emit from the same host, so two simulated units of the same driver will see each other's frames — real devices are told apart by their source address, which simulation can't reproduce.

**SSE push drivers.** When an HTTP driver declares `push: {type: sse}`, the simulated device serves the declared event-stream path(s): a GET with `Accept: text/event-stream` on one of them is held open, and every `notifications` template is delivered to all subscribers as a `data: <message>` event when state changes. Author the templates as the JSON bodies the driver's `json: true` rules parse — remember that `{value}` renders a Python boolean as `True`/`False`, so boolean variables need per-value templates carrying the JSON literals (`"true": '{"sharing":true}'`), and a rule scoped with `require:` needs its required key present in the template. Requests without the `Accept: text/event-stream` header route through `command_handlers` normally. See `barco_clickshare_cx` for a full example. Python HTTP simulators (`HTTPSimulator` subclasses) get the same capability by listing `sse_paths` and calling `self.push_sse_event(json_string)`.

With a `session` block on the push shape (the stream is a session the device names, which the driver then subscribes with register commands), the simulated device names each subscription the way the real one does: a fresh id per stream, carried in the declared header as `<path>/<id>` and in the declared opening event's data under the declared key. The driver's register commands then arrive as ordinary requests (`PUT /api/ssc/state/subscriptions/<id>|["/api/device/state"]`), so a `command_handlers` entry matching the path with the id as a capture answers them — and answers like the device by calling `notify(...)` once per subscribed resource with its current value, which is how a real subscription reports everything it was just given. `notifications` templates keyed by child state (`channel.1.mute`) cover later changes. `sennheiser_ewdx` is the full example. Python HTTP simulators set `sse_session` to the same block; `close_sse_sessions()` sends the closing event and drops every subscriber, the way a device does before a reboot.

**Dial-back (tcp_listener) push drivers.** When the driver declares `push: {type: tcp_listener}`, the simulator plays the device's side of the dial-back loop. It recognizes the driver's `register`/`unregister` commands automatically — their `{listener_port}` token becomes a port capture, so the exact command the driver sends is what registers a subscriber — and answers them with an empty ack when no explicit handler matches (like a real device's `204 No Content`). On a state change, every `notifications` template is rendered, wrapped in the frame the push block's `frame_parser` declares, whatever its type (reserved and constant regions as zero bytes, around a correctly computed length field), and delivered by dialing each registered subscriber with one connection per notification. Author templates to match the device's payload exactly — if the payload embeds CR/LF (Panasonic wraps each response in `[CR][LF]...[CR][LF]`), put real escapes in a double-quoted YAML string (`"\r\np{value}\r\n"`). A subscriber that can't be reached three times in a row is dropped, mirroring real devices. See `panasonic_awhe` for a full example.

**HTTP-listener push drivers (webhooks).** When a driver declares `push: {type: http_listener}`, the real device POSTs its notifications to a callback URL OpenAVC assigns. The simulated device does the same: a script handler matching the driver's registration command captures the URL with **`register_callback(url)`**, and from then on every `notifications` template is POSTed to it when state changes (`unregister_callback(url)` drops it again). With no registration captured, nothing is delivered — matching a real device that was never told where to post. Author the templates as the bodies the driver's `responses:` rules parse (they dispatch whole, like an HTTP response body):

```yaml
simulator:
  notifications:
    audio_volume:
      "*": '<Status><Audio item="1"><Volume item="1">{value}</Volume></Audio></Status>'
  command_handlers:
    - match: '^POST /register\|<Register><Url>(.+)</Url></Register>'
      handler: |
        register_callback(match.group(1))
        respond('<OK/>')
```

See `cisco_roomos_xapi` for a full example (HttpFeedback registration + XML feedback bodies). Python HTTP simulators (`HTTPSimulator` subclasses) get the same capability from **`await self.post_http_callback(url, body, headers=..., method=...)`** — `sonos_sim.py` uses it to deliver UPnP GENA `NOTIFY` requests, and its `handle_request` returns a 3-tuple `(status, body, headers)` to answer the `SUBSCRIBE` handshake with its `SID` / `TIMEOUT` headers.

**UDP-listener push drivers.** When a driver declares `push: {type: udp_listener}`, the real device is set to send each change as a UDP packet to OpenAVC's address and a port. The simulated device sends every `notifications` template as one packet to the port the push block names, resolved from the driver's config fields the same way the live driver resolves them, and to the computer OpenAVC runs on. It does **not** send them on the control connection, and nothing has to register, so `push_state` is not required. The device's own `delimiter` is appended, as for every notification. Author the templates as the packets the driver's `responses:` rules parse:

```yaml
push:
  type: udp_listener
  port: "{status_port}"
simulator:
  notifications:
    door: "DOOR {value}"
```

Every simulated device sends from the same computer, so the packets leave from the device's own simulator port, and OpenAVC delivers each one only to the device whose simulator sent it. Two simulated units of the same driver sharing one listener port each update their own device, as two real units at two addresses do. The listener opens the port the device's settings name, so a port below 1024 (SNMP traps use 162) needs the same permission on the computer running the simulation as it would on site. Where it cannot open, the driver logs it and works at poll speed.

---

## Level 2: Python Simulator (30-60 Minutes)

For Python drivers with binary or complex protocols, write a companion simulator file. The scaffold tool generates a ready-to-edit skeleton.

> **Related: Python `_discovery.py` companions.** The same sibling-Python pattern is also used for discovery: when a driver's discovery wire format can't be expressed declaratively (multi-step handshakes, encrypted payloads), ship a `<driver_id>_discovery.py` next to the `.avcdriver` and reference it from the YAML's `discovery.python` field. It exposes `async def probe(ctx)` and emits evidence via `ctx.emit_broadcast` / `emit_active` / `emit_oui`. See the Discovery section of [Creating Drivers](https://docs.openavc.com/creating-drivers/) for the full spec, and the `discovery:` block in [`avcdriver.schema.json`](../avcdriver.schema.json) for the fields.

### Step 1: Generate the Skeleton

```bash
cd openavc
python -m openavc.simulator.scaffold ../openavc-drivers/displays/samsung_mdc.py
# Creates: ../openavc-drivers/displays/samsung_mdc_sim.py
```

The skeleton includes:
- Class structure with `SIMULATOR_INFO` populated from your driver's `DRIVER_INFO`
- All state variables, seeded with plausible starting values
- Your driver's `delimiter`, when `DRIVER_INFO` declares one
- All command names listed as reference comments
- A starting point for child entities, when your driver declares `child_entity_types`
- Example code showing the pattern
- The base class the simulator serves your driver's transport on: `TCPSimulator` (a serial or SSH driver too, served over TCP while simulated), `UDPSimulator`, `HTTPSimulator`, `OSCSimulator`, `MQTTSimulator`, `SNMPSimulator` or `GPIOSimulator`. A driver whose transport is `bridge` has no simulator file of its own: its commands go out through its bridge, which is simulated instead

**It is a skeleton, not a first draft — check these three before you go
further.** It saves the typing, and it cannot know what the device actually
does:

1. **The framing** (a TCP, serial, SSH or UDP driver). The scaffold copies
   the `delimiter` your `DRIVER_INFO` declares. If your driver instead sets it in code — `kwargs["delimiter"]`
   inside `_transport_kwargs`, which most drivers do — nothing declares it, so
   the scaffold leaves a commented line telling you to fill it in. Without a
   delimiter the simulator reads raw byte chunks instead of lines (see [Custom
   Delimiter](#custom-delimiter)), and a command split across two TCP segments
   will not match anything.
2. **The initial state.** The values are plausible, not real: an enum starts at
   its first declared value, a bounded number in the middle of its range, and a
   few well-known names (lamp hours, model, firmware) at something a unit might
   report. They are there so you are editing a device instead of a wall of
   zeros — replace them with what your unit actually reports.
3. **Child entities.** If your driver declares `child_entity_types`, the
   scaffold stubs a roster and a note about what to answer. Filling in the
   enumeration reply is yours — see [Children in a Python
   simulator](#children-in-a-python-simulator).

A driver that self-manages a **WebSocket** connection (e.g. LG webOS SSAP) uses
`WebSocketSimulator` instead. It serves plain `ws://` on localhost — the
simulation redirect turns the device's `ssl` flag off, just as it does for
HTTPS device simulators — and you implement `async handle_message(client,
message)`, replying with `await self.send(client, text)` and pushing unsolicited
updates with `await self.broadcast(text)`. See `lg_webos_sim.py` for a
subscription/push example.

### Step 2: Fill In the Protocol Logic

#### What `handle_command` is handed, and what you have to do yourself

Answer this before you write a byte of protocol logic, because it decides
whether you need a buffer:

- **The constructor is `__init__(self, device_id: str, config: dict | None = None)`,
  and you usually don't write one.** If you do — to set up a lookup table, or
  the `self._transition_task = None` the timer pattern below needs — call
  `super().__init__(device_id, config)` first. `SIMULATOR_INFO` is a class
  attribute, so it is already in place; `self.config` holds whatever the launch
  passed.
- **Framing comes from `SIMULATOR_INFO["delimiter"]`, and only from there.**
  The simulator does not read your driver's framing — it cannot; a Python
  driver's delimiter is often decided in code. Whatever you declare here is
  what you get.
- **With a line-ending delimiter (`\r\n`, `\r`, `\n`) you get one complete
  command per call**, already terminated, with partial reads buffered for you
  across TCP segment boundaries. A driver that sends `\r` while your responses
  use `\r\n` still works — line mode accepts any of the three terminators.
  An empty line, a terminator with nothing before it, is not passed on at all,
  which matters for a login prompt: see [Sign-In](#sign-in-login-prompts).
- **With any other delimiter** the read is a strict "read until this sequence",
  so again one complete message per call.
- **With no delimiter at all you get raw chunks and nothing is buffered.**
  `handle_command` is called once per socket read with whatever arrived, which
  is *usually* one frame on a quiet loopback link and is not guaranteed to be.
  This is the binary-protocol case, and it is the one that bites: accumulate
  into a `bytearray` of your own, pull off complete frames by their length
  header or sentinel, and leave the remainder for the next call. A simulator
  that assumes one chunk equals one frame works on your bench and fails the
  moment two commands arrive together.

**For TCP drivers**, implement `handle_command(data: bytes) -> bytes | None`:

```python
from openavc.simulator.tcp_simulator import TCPSimulator


class SamsungMdcSimulator(TCPSimulator):

    SIMULATOR_INFO = {
        "driver_id": "samsung_mdc",
        "name": "Samsung MDC Display Simulator",
        "category": "display",
        "transport": "tcp",
        "default_port": 1515,
        "initial_state": {
            "power": "off",
            "volume": 0,
            "mute": False,
            "input": "hdmi1",
        },
        "delays": {
            "command_response": 0.05,
        },
        "error_modes": {
            "no_signal": {
                "description": "No input signal detected",
            },
        },
    }

    def handle_command(self, data: bytes) -> bytes | None:
        # Samsung MDC uses binary frames: [0xAA][CMD][ID][LEN][DATA...][CHECKSUM]
        if len(data) < 4 or data[0] != 0xAA:
            return None

        cmd = data[1]
        payload_len = data[3]
        payload = data[4:4 + payload_len] if payload_len > 0 else b""

        if cmd == 0x11:  # Power
            if payload_len == 0:  # Query
                val = 0x01 if self.state["power"] == "on" else 0x00
                return self._ack(cmd, bytes([val]))
            else:  # Set
                self.set_state("power", "on" if payload[0] == 0x01 else "off")
                return self._ack(cmd, payload)

        if cmd == 0x12:  # Volume
            if payload_len == 0:
                return self._ack(cmd, bytes([self.state["volume"]]))
            else:
                self.set_state("volume", payload[0])
                return self._ack(cmd, payload)

        return None

    def _ack(self, cmd: int, data: bytes) -> bytes:
        """Build a Samsung MDC ACK response frame."""
        frame = bytearray([0xAA, 0xFF, cmd, len(data)]) + data
        checksum = sum(frame[1:]) & 0xFF
        frame.append(checksum)
        return bytes(frame)
```

**For HTTP drivers**, implement `handle_request(method, path, headers, body) -> (status, body)`:

```python
import json
from openavc.simulator.http_simulator import HTTPSimulator


class SonyBraviaSimulator(HTTPSimulator):

    SIMULATOR_INFO = {
        "driver_id": "sony_bravia",
        "name": "Sony Bravia Display Simulator",
        "category": "display",
        "transport": "http",
        "default_port": 80,
        "initial_state": {
            "power": "off",
            "volume": 20,
            "mute": False,
            "input": "hdmi1",
        },
    }

    def handle_request(self, method, path, headers, body):
        if path == "/sony/system" and method == "POST":
            req = json.loads(body)
            rpc_method = req.get("method", "")

            if rpc_method == "setPowerStatus":
                status = req["params"][0].get("status", False)
                self.set_state("power", "active" if status else "off")
                return 200, {"id": req["id"], "result": []}

            if rpc_method == "getPowerStatus":
                return 200, {"id": req["id"], "result": [{"status": self.state["power"]}]}

        if path == "/sony/audio" and method == "POST":
            req = json.loads(body)
            if req.get("method") == "setAudioVolume":
                self.set_state("volume", req["params"][0].get("volume", 0))
                return 200, {"id": req["id"], "result": []}

        return 404, {"error": [{"code": 404}]}
```

### Available Helpers

Inside `handle_command` or `handle_request`, you have access to:

| Helper | Description |
|--------|-------------|
| `self.state` | Dict of current state values (read-only copy) |
| `self.set_state(key, value)` | Update a state value (triggers UI refresh). From OpenAVC 0.42.0, a number is held to the `min` and `max` your driver declares for that state variable (a child's `<type>.<id>.<variable>` to its type's), as a YAML driver's simulator holds it: `set_state("volume", 500)` on a 0 to 100 volume stores 100. Write state through `set_state`, not into `self._state`, or the value is neither held nor shown in the Simulator; a seed written in `__init__` is the device as it starts and is not held. An override of `set_state` that hands the value on to a model of its own reads it back with `self.get_state(key)` after `super().set_state(key, value)`, so the model holds what the Simulator shows |
| `self.get_state(key, default)` | Get a state value with default |
| `self.active_errors` | Set of currently active error mode names |
| `self.has_error_behavior(name)` | Check if any active error uses the given behavior |
| `self.config` | Device-specific config passed at startup |
| `self.child_entities` | The **project's** child entities, `{child_type: {padded_id: {label, config}}}` — see below. Empty for most simulators, including every controller's. |

**Play what the integrator picked.** `self.config` is the device's own settings
(everything but its address and port), so a simulator for a driver whose
settings describe the equipment (a model, a channel count) can read them and
answer as that equipment: a project built for an 8-channel unit simulates as one.
When such a setting declares `learned_from`, the platform fills it in from what
the real device reports, and never from a simulator, so whatever the simulator
answers there changes nothing in the project. `audio/algo_ip_endpoint_sim.py`
reads `model` this way.

### Children in a Python simulator

If your driver declares `child_entity_types`, start here — the obvious move is
the wrong one for the commonest case.

**`self.child_entities` is the project's roster, not the device's.** It is
handed to the simulator at launch from the device's entry in the project file,
so it holds the children the *project* persists — their user-set labels and
per-child config. That is useful when you want the simulator to report the same
names the user sees.

**A controller's is empty, and that is correct.** A controller discovers its
sub-units from the hardware and registers them at runtime with
`register_child`, which never touches the project file. So there is nothing in
`self.child_entities` to read, and waiting for something to appear there is a
simulator that never works.

**What a controller's simulator actually owes the driver is the enumeration
reply.** The driver's job on connect is to ask "list everything" and register
what comes back; the simulator's job is to have something to answer with. Model
the roster in your own state and answer the roster query from it:

```python
class AcmeMatrixSimulator(TCPSimulator):

    SIMULATOR_INFO = {
        "driver_id": "acme_matrix",
        "transport": "tcp",
        "delimiter": "\r\n",
        "initial_state": {"encoder_count": 3},
    }

    def __init__(self, device_id: str, config: dict | None = None):
        super().__init__(device_id, config)
        # The roster the device would report. Realistic values, per Best
        # Practice #4 — these become the child rows the user sees.
        self._encoders = {
            1: {"name": "Stage Left",  "ip": "10.0.0.11", "signal": True},
            2: {"name": "Stage Right", "ip": "10.0.0.12", "signal": True},
            3: {"name": "Lectern",     "ip": "10.0.0.13", "signal": False},
        }

    def handle_command(self, data: bytes) -> bytes | None:
        text = data.decode().strip()

        if text == "GET STATUS":                     # the driver's roster query
            rows = "".join(
                f"ENC {n} {e['name']} {e['ip']} {int(e['signal'])}\r\n"
                for n, e in sorted(self._encoders.items())
            )
            return rows.encode()

        if text.startswith("SET ENC "):              # a child-addressed command
            _, _, num, field, value = text.split(" ", 4)
            enc = self._encoders.get(int(num))
            if enc is None:
                return b"ERR no such encoder\r\n"    # exercise the driver's error path
            enc[field] = value
            return b"OK\r\n"

        return None
```

Two things this buys that a flat simulator does not: the driver's `register_child`
/ `deregister_child` reconcile loop is genuinely exercised (drop an encoder from
`self._encoders` at runtime and the child should disappear from the device
page), and a command addressed to a child that does not exist gets a real
refusal instead of a cheerful `OK`, which is the case driver bugs hide in.

### Custom Controls in Python

Python simulators can also declare custom controls via the `controls` key in `SIMULATOR_INFO`:

```python
SIMULATOR_INFO = {
    ...
    "controls": [
        {"type": "power", "key": "power"},
        {"type": "select", "key": "input", "options": ["hdmi1", "hdmi2", "vga"],
         "labels": {"hdmi1": "HDMI 1", "hdmi2": "HDMI 2", "vga": "VGA"}},
        {"type": "slider", "key": "volume", "min": 0, "max": 100, "label": "Volume"},
        {"type": "toggle", "key": "mute", "label": "Mute"},
    ],
}
```

The control types and fields are the same as for YAML drivers. See the Controls Schema section under Level 1 for the full reference. The validator checks them the same way, apart from two things it cannot see in a Python file: a control built from a constant in your code (`"options": INPUTS`) is named as not checked, and a control's `key` is not compared with `initial_state`, because a Python simulator can set any state in code.

`SIMULATOR_INFO` takes the keys a `simulator:` section takes, plus seven of its own: `driver_id`, `name`, `transport`, `default_port`, `category`, `delimiter` and `tls`. `python -m openavc.drivers.check` and the catalog build check your simulator with its driver. A value of the wrong kind is an error, and a key the simulator never reads is a warning naming the key you probably meant (`errors` for `error_modes`). A setting set to `None` reads as if it were not there; leave it out of a driver you publish.

### SNMP Simulators (a MIB, Not a Handler)

An SNMP device is a set of numbered values rather than a command protocol, so its simulator declares those values instead of implementing `handle_command`. Subclass `SNMPSimulator` and give it a MIB:

```python
from openavc.simulator.snmp_simulator import SNMPSimulator

OUTLET_NAME = "1.3.6.1.4.1.99999.2.1.2"
OUTLET_STATE = "1.3.6.1.4.1.99999.2.1.3"


class MyPduSimulator(SNMPSimulator):
    SIMULATOR_INFO = {
        "driver_id": "my_pdu",
        "name": "My Rack PDU Simulator",
        "category": "power",
        "transport": "snmp",
    }

    READ_COMMUNITY = "public"
    WRITE_COMMUNITY = "private"

    OIDS = {
        "1.3.6.1.2.1.1.1.0": ("string", "My Rack PDU"),
        "1.3.6.1.4.1.99999.3.1.0": ("gauge32", 42),
        **{f"{OUTLET_NAME}.{i}": ("string", f"outlet {i}") for i in range(1, 9)},
        **{f"{OUTLET_STATE}.{i}": ("integer", 1, True) for i in range(1, 9)},
    }
```

Each entry is `(type_name, value)` or `(type_name, value, writable)`; leave the third item off and the value is read-only. Type names are the ones in the MIB: `integer`, `string`, `oid`, `gauge32`, `counter32`, `counter64`, `timeticks`, `ip_address`.

The base serves reads, walks and writes against that table, and it says no the way a real agent does — a write to a read-only value answers `readOnly`, a write to an OID that isn't there answers `noAccess`, a value of the wrong type answers `wrongType`, a read of a missing OID answers `noSuchObject`, and a request under the wrong community string gets no answer at all. That matters more than it sounds: a driver tested only against a simulator that says yes to everything has never run its error handling, and the first read-only OID on real hardware is where you find out.

Two override points, for a device that does more than store values:

- `read_oid(oid)` — return `(type_name, value)` computed at read time, for a load reading that drifts or an uptime that counts up.
- `write_oid(oid, type_name, value)` — apply a write and return an RFC 3416 error-status (`0` means applied). Use it for a device that validates values, or one where writing an outlet takes a few seconds to take effect.

A write carrying several values is applied all-or-nothing, as SNMP requires: if one binding in the request is bad, none of them takes effect.

A device that sends traps (its driver declares `push: {type: udp_listener}` on the trap port) sends one with `send_trap(trap_oid, varbinds, port)`. The base builds an SNMP v2c trap: sysUpTime and the trap OID first, as the standard requires, then your `(oid, type_name, value)` varbinds. It sends it under `TRAP_COMMUNITY` (`public` unless you set it) to the listener port, the way `send_to_listener` sends any packet. Call it where the simulated event happens; here, an outlet switched by a write:

```python
class MyPduSimulator(SNMPSimulator):
    # SIMULATOR_INFO, the communities and OIDS as above

    def write_oid(self, oid, type_name, value):
        status = super().write_oid(oid, type_name, value)
        if status == 0 and oid.startswith(OUTLET_STATE + "."):
            self.send_trap(
                "1.3.6.1.4.1.99999.0.1",
                [(oid, "integer", value)],
                port=int(self.config.get("trap_port", 162)),
            )
        return status
```

The driver reads it with `parse_snmp_trap(data)` from `openavc.transport.snmp_codec` (platform 0.40.0), which returns the community, the uptime, the trap OID and the varbinds, or `None` for anything that is not a v2c trap.

A value changed in the Simulator UI does not go through `write_oid`: the UI calls `set_state(key, value)`. So when the UI can change a value the device traps, send the trap from `set_state` as well, or the driver sees a UI change only at its next poll. The tidy form is one place for both: `write_oid` writes the MIB and mirrors the value into state with `set_state`, and `set_state` writes the MIB when the value came from the UI, then sends the trap, so each change is trapped once and a write of the value the device already holds is not trapped at all. A `select` or `slider` control can hand `set_state` text, so turn it into the OID's type first. `utility/snmp_v2c_sim.py` is the worked example. A simulator that must also run on a release before 0.40.0 looks the method up with `getattr(self, "send_trap", None)` and sends nothing when it is missing; `send_to_listener` is the same.

### GPIO Simulators

A GPIO driver's simulator is a simulated GPIO chip, and the base does all of it: there is no state to seed and no command to answer. Subclass `GPIOSimulator` (platform 0.42.1) and name the driver. `python -m openavc.simulator.scaffold my_io.py` writes this file for you:

```python
from openavc.simulator.gpio_simulator import GPIOSimulator


class MyIOSimulator(GPIOSimulator):
    SIMULATOR_INFO = {
        "driver_id": "my_io",
        "name": "My IO Simulator",
        "category": "utility",
        "transport": "gpio",
    }

    LINE_LABELS = {17: "Door contact", 27: "Relay"}
```

Each line appears on the device's card as the driver claims it: an input as a switch, an output as a light that follows what the driver sets. Turning a switch on or off reaches the driver at once, as a contact closing would. A line's value is the state key `line_<number>`, on for active, so an active-low line needs nothing extra. `LINE_LABELS` names lines on the card; a line it leaves out is shown as "Line 17". The simulated chip has lines 0 to 1023 (0 to 63 before OpenAVC 0.43.0) and refuses a line claimed twice, as a real chip does.

### File Naming and Placement

- Simulator files use the `_sim.py` suffix
- Place them alongside the driver file in the same directory
- The file name should match: `my_driver.py` becomes `my_driver_sim.py`
- The simulator's `SIMULATOR_INFO["driver_id"]` must match the driver's `DRIVER_INFO["id"]`
- One class per driver id: the simulator uses the class your file defines whose `SIMULATOR_INFO` names the driver's id. Listing it under a second name (`SIMULATOR_CLASS = MySimulator`) is fine. Two different classes naming one id (two written out, a subclass that inherits the id from a class in the same file, or classes in two `_sim.py` files) means neither is used. The catalog build refuses it, and `python -m openavc.drivers.check` refuses two in one file. A class another builds on can leave `driver_id` out.

```
openavc-drivers/
├── displays/
│   ├── samsung_mdc.py           # Driver
│   └── samsung_mdc_sim.py       # Simulator
├── projectors/
│   ├── pjlink_class1.py         # Driver
│   └── pjlink_class1_sim.py     # Simulator
```

---

## Level 3: Advanced Python Simulator

For protocols that need custom connection handling, override additional methods.

### Connection Greeting

Some protocols send a banner when a client connects (PJLink, Telnet-based devices):

```python
async def on_client_connected(self, client_id: str) -> bytes | None:
    """Called when a driver connects. Return greeting bytes or None."""
    return b"PJLINK 0\r"
```

### Sign-In (Login Prompts)

A device that asks for a username and password when a driver connects signs it
in through `authenticate_client`, not through stages in `handle_command`. The
framework sends the greeting, then calls `authenticate_client` with that
connection's own reader and writer before any line reaches `handle_command`.
Return `True` to let the connection through to the command loop, `False` to
drop it.

Two things go wrong with a sign-in written in `handle_command`. A driver whose
password is blank, which is most simulations, answers `Password:` with an empty
line, and line mode never passes an empty line on, so the prompt goes
unanswered and the driver times out with the device offline. And state kept in
`handle_command` belongs to the simulator rather than the connection, so a
driver that reconnects is answered as if it were already signed in.

```python
import asyncio

async def on_client_connected(self, client_id: str) -> bytes | None:
    return b"\r\nlogin: "

async def authenticate_client(self, reader, writer, client_id) -> bool:
    async def emit(data: bytes) -> None:
        writer.write(data)
        await writer.drain()
        self.log_protocol("out", data, client_id)

    async def credential() -> str | None:
        try:
            raw = await asyncio.wait_for(reader.readline(), timeout=30.0)
        except (asyncio.TimeoutError, ConnectionError, OSError):
            return None
        return raw.decode("latin-1", errors="replace").strip() if raw else None

    while True:
        user = await credential()
        if user is None:
            return False
        await emit(b"\r\nPassword: ")
        password = await credential()
        if password is None:
            return False
        if "invalid" in (user, password):
            await emit(b"\r\nLogin incorrect\r\nlogin: ")
            continue
        await emit(b"\r\nWelcome\r\n> ")
        return True
```

- **Accept any credentials except `invalid`**, blank ones included. That is what
  the YAML auto-simulator does with an `auth:` block, so a simulation works
  with nothing typed in and the driver's handling of a refused password can
  still be tested.
- **Refuse the way the device does**, with its message or a fresh prompt, then
  wait for the next attempt. Closing the connection without a word reads to the
  driver as a dropped network rather than a wrong password.
- **Log the prompts with `self.log_protocol("out", ...)`** so they show in the
  Simulator's Protocol Log. Leave the credentials out of it.

`tests/test_simulator_sign_in.py` checks every simulator that asks for a
password: a blank one gets an answer, and a second connection signs in like the
first.

### Custom Delimiter

If your protocol uses a non-standard line delimiter, set it in `SIMULATOR_INFO`:

```python
SIMULATOR_INFO = {
    ...
    "delimiter": "\r",      # PJLink uses \r, not \r\n
}
```

For a delimiter above 7F, use bytes: `"delimiter": b"\xfe"`.

Without a delimiter, the simulator reads raw byte chunks (binary mode).

### TLS (HTTPS-Only and Secure-Broker Devices)

Some devices only speak TLS: a Crestron DM NVX's REST API, a Dante Director, a Hisense TV's MQTT broker. Their drivers are written to match, with an `https://` base URL or `use_tls=True`, and because the device ships a self-signed certificate the driver does not verify it. Don't add a plain-HTTP mode to the driver just so it can reach your simulator: that makes it exercise a path it never takes against real hardware. Have the simulator serve TLS instead:

```python
SIMULATOR_INFO = {
    ...
    "tls": True,      # serve https / TLS with an ephemeral self-signed cert
}
```

The simulator mints a throwaway certificate at startup, serves the same scheme the real device serves, and deletes the certificate when it stops. It accepts but never requires a client certificate, so a driver that presents one connects cleanly. Supported by `HTTPSimulator` and `MQTTSimulator`. Set the driver's verification option off (`verify_ssl: false`) exactly as an installer would for the real device.

**YAML HTTP drivers get this without asking.** A `.avcdriver` whose resolved config says `ssl: true` is served over https by its auto-generated simulator — there is no `tls:` key to write, because the driver already said which scheme it speaks. The device also keeps that scheme while it is simulated: certificate verification is what gets turned off for the duration, not TLS. So an HTTPS-only device (a ClickShare, a Hue bridge) connects to its simulator through exactly the code path it uses against the real hardware, and `verify_ssl: false` in the driver's own defaults is all it takes.

### Custom Push Messages

TCP, UDP, and OSC simulators with `push_state: true` in their `SIMULATOR_INFO` push state changes to connected drivers when `set_state()` is called. For protocols that need additional unsolicited messages beyond state changes (subscription-based updates, tally notifications, etc.), use `push()`:

```python
# Send data to all connected clients
await self.push(b"TALLY 12001\r\n")

# Send to a specific client
await self.push_to(client_id, b"UPDATE power=on\r\n")
```

A device whose driver declares `push: {type: udp_listener}` does not push on the connection: it sends each change as a packet to a port set on the device. Any simulator base sends one with `send_to_listener(data, port)`, where `port` is the driver's listener-port setting, read from `self.config` (with the driver's default when the device leaves it unset):

```python
self.send_to_listener(b"DOOR OPEN\r", int(self.config.get("status_port", 5001)))
```

It sends to the computer OpenAVC runs on, from this device's own port number: send through it rather than a socket of your own, because a packet from any other port does not reach the simulated device's driver. Nothing is sent while an error mode has the device not responding. It returns whether the packet went.

### Timed Transitions in Python

A device that takes three seconds to warm up needs the simulator to change
state *later*, and `handle_command` is synchronous — it returns the reply bytes
immediately. So you cannot `await` a delay inside it. There are two ways to get
the delayed change, and the declarative one is almost always the right first
answer.

**First choice: declare the transition.** If the delay is a plain "this state
becomes that state after N seconds", put it in `SIMULATOR_INFO`'s
`state_machines` block with `after_seconds` and just trigger it. The framework
owns the timer, cancels it when the state changes again, and cancels every
pending one when the simulator stops — none of which you have to write:

```python
SIMULATOR_INFO = {
    "state_machines": {
        "power": {
            "states": ["off", "warming", "on", "cooling"],
            "initial": "off",
            "transitions": [
                {"from": "off", "trigger": "power_on", "to": "warming"},
                {"from": "warming", "after_seconds": 3.0, "to": "on"},
            ],
        },
    },
}

def handle_command(self, data: bytes) -> bytes | None:
    if data.decode().strip() == "POWER ON":
        self.transition("power", "power_on")     # warming now, on in 3s
        return b"OK\r"
    return None
```

**Second choice: schedule it yourself**, when the timing depends on something a
declaration cannot express (a configured lamp time, a value the client just
sent). Schedule from a **synchronous** helper — `handle_command` cannot await,
so a helper it calls must not need awaiting either:

```python
def handle_command(self, data: bytes) -> bytes | None:
    if data.decode().strip() == "POWER ON":
        self.set_state("power", "warming")
        self._schedule_transition("on", self._warmup_time)   # sync: starts the timer
        return b"OK\r"
    return None

def _schedule_transition(self, target: str, delay: float) -> None:
    # Hold the task: without a reference it can be garbage-collected
    # mid-sleep. Cancel any pending one so POWER OFF during warm-up
    # doesn't leave an old timer to fire afterwards.
    if self._transition_task and not self._transition_task.done():
        self._transition_task.cancel()
    self._transition_task = asyncio.ensure_future(self._do_transition(target, delay))

async def _do_transition(self, target: str, delay: float) -> None:
    await asyncio.sleep(delay)
    self.set_state("power", target)
```

Two mistakes to avoid, in order of how often they happen:

1. **Calling the `async def` directly** — `self._do_transition("on", 3.0)` with
   no `await` and no `ensure_future`. It is not a syntax error and nothing is
   logged; the coroutine is created, dropped, and the transition simply never
   happens. The split above exists to make this hard: the method
   `handle_command` calls is synchronous, so there is nothing to forget.
2. **Not holding the task.** A bare `asyncio.ensure_future(...)` whose result
   nobody stores can be collected before it fires. Store it, as above.

> **AGENTS.md §11 lists `asyncio.create_task()` under mistakes — does that apply
> here?** No. That row is about **drivers**, where the platform runs the
> lifecycle and owns the polling loop, so a driver spawning its own tasks is
> usually reaching around `start_polling`. A simulator has no equivalent
> framework loop to reach around: `pjlink_class1_sim.py`, the Level 3 reference
> implementation named below, schedules exactly as shown here, and the
> platform's own `state_machines` timers do the same thing internally.

### Reference Implementation

The PJLink simulator (`projectors/pjlink_class1_sim.py`) is the reference implementation for Level 3. It demonstrates:

- MD5 authentication handshake on connect
- Power state machine (off/warming/on/cooling with timed transitions)
- Input switching that rejects when power is off
- AV mute with combined video/audio modes
- Lamp hours and error status reporting
- Device info queries (name, manufacturer, class, available inputs)

---

## Testing Your Simulator

### Quick Test

Start the simulator with your driver and connect with a raw TCP client:

```bash
# Start the simulator
cd openavc
python -m openavc.simulator --driver-paths ../openavc-drivers

# In another terminal, connect to the simulated device
# (port is logged when the simulator starts)
telnet 127.0.0.1 19000
```

### Test with OpenAVC

1. Start OpenAVC with a project that uses your driver
2. Click **Simulate Devices** in the Programmer's sidebar, then **Start Simulation**
3. The simulator starts and your driver reconnects to the simulated device
4. The Simulator UI opens in a new tab to show state and protocol traffic; **Open Simulator UI**, above the simulation button, opens it again
5. Use the Simulator UI controls to change device state and verify the driver reacts correctly
6. Click **Stop Simulation** to restore real connections

### What to Verify

These checks cover the driver and OpenAVC together. Whether the device itself answers this way is checked on the real unit.

- All commands produce the responses the driver expects
- State updates are reflected in the Simulator UI
- Polling queries return current state
- Error injection (timeout, corrupt data) works as expected
- With **Device stops responding** on, a driver that polls (or declares `liveness`) takes the device offline in OpenAVC, and the device comes back once the setting is off
- If you have state machines, verify the timing and transitions

---

## Rebuilding the catalog

The catalog's `simulated` flag, which puts the simulation badge in the Browse
Drivers view, is worked out from the files: every YAML driver has it, and a
Python driver has it when the `<driver>_sim.py` beside it has a class naming
the driver's id. There is nothing to declare; a `simulated` value written in
the driver file is not used. When your simulator is working, regenerate the
catalog from the repo root:

```bash
python scripts/build_index.py
```

Then commit the regenerated `index.json`, `devices.json` and the `index/` +
`devices/` shards along with your simulator, in the same commit. The build
refuses a simulator whose `driver_id` is built in code (write it as text, so
the catalog can tell which driver it simulates) and two classes naming one
driver id.

This is not tidiness. Every catalog entry also carries a `files` map of
SHA-256 hashes covering the driver and its companions, and OpenAVC hashes what
it downloads and refuses a mismatch **before writing anything**. So a driver
whose entry is stale cannot be installed at all — not "installs without the
badge", but fails outright, silently, for everyone. Four drivers shipped that
way for a day in July 2026 for exactly this reason.

CI gates it: `python scripts/build_index.py --check` fails when the catalog has
drifted from the files and names the command that fixes it. Run it before you
open the pull request.

---

## Validating Your Simulator

Before testing manually, run the validator to catch common mistakes automatically. The validator checks that your simulator and driver are compatible: every command has a matching handler, responses parse correctly through the driver's response patterns, polling queries are covered, and state variables have consistent types.

### Running the Validator

```bash
# Validate a single driver
cd openavc
python -m openavc.simulator.validate ../openavc-drivers/audio/biamp_tesira_ttp.avcdriver

# Validate a Python driver (checks the _sim.py companion file)
python -m openavc.simulator.validate ../openavc-drivers/displays/samsung_mdc.py

# Validate all drivers in a directory
python -m openavc.simulator.validate ../openavc-drivers/

# Quick summary (pass/fail only)
python -m openavc.simulator.validate ../openavc-drivers/ --summary
```

### What It Checks

**For YAML drivers (`.avcdriver`):**

| Check | What it catches |
|-------|----------------|
| **Simulator build** | A driver the simulator cannot be built from, on any transport: an error naming what stopped the build. Correct that part of the file; if the driver passes `python -m openavc.drivers.check`, report the message as an OpenAVC problem |
| **State coverage** | State variables missing from `simulator.initial_state` |
| **Command coverage** | Commands with no matching simulator handler. For OSC drivers this checks command addresses against handler `address:` patterns, response addresses, and the simulator's built-in system addresses (`/xremote`, `/info`, `/status`, `/-action/`, `/-show/`) |
| **Response parsing** | A query the driver asks (its poll, a rule's `then_query`, a command's `read_back`, an `on_connect` entry with `query_for`) whose answer no driver response rule reads, so the state behind that query never updates. A rule reads a reply as the running driver does: a `json: true` rule needs every key its `require:` names, and a rule with `only_when:` reads only while its condition holds in the simulator's starting state (its `initial_state`, and every other variable at its type's starting value). A reply to a *write* is an acknowledgement (`<cmd> ACK`, `<cmd> NAK 04`) and carries no state, so those are counted and listed, not warned about |
| **Reply framing** | A reply written by hand (a `respond:` template, a `respond()` call) that never contains the driver's `delimiter` (CR when the driver names none, as the driver itself splits on CR then): the driver completes no frame and reads nothing in it, so it is an error. A driver whose `frame_parser` reads its replies is not checked, since it splits none of them on a line ending. A reply that ends with text after its last delimiter is a warning, because that text is read only when the next reply arrives, joined to its first line. The exception is a prompt the device prints after each reply (`volume=55` CR LF `>`): when every reply opens with the delimiter and a response rule reads the prompt on its own line, it is noted instead |
| **Poll coverage** | Polling queries, `then_query` entries and `read_back` queries with no matching handler. `each_child` queries are checked with a sample child id; OSC queries that name a command are checked as that command |
| **Type consistency** | Boolean state used in `respond:` templates with no format spec (produces `True` not `true`), wrong initial value types, enum values not in the allowed list |
| **State machines** | Malformed `state_machines` entries (missing states/initial/transitions, off-list states, transitions that can never fire, duplicate `from`/`trigger` pairs, where no command reaches the later one, an `after_seconds` transition with no `to`, even one that rejects, and an `after_seconds` that is not a number from 0 up) |
| **Handler syntax** | `handler:` bodies that aren't valid Python, exactly as written (an indented body is not) — the simulator silently skips those at runtime |
| **Explicit handlers** | `set_state:` targets that aren't state keys, `{N}` capture references beyond what the `receive:` pattern captures, `{state.X}` references to keys the simulated device does not hold (a child's value counts when its type and variable are declared), handlers with no pattern, and invalid `receive:` regexes. A pattern is matched against the whole line, so a flag such as `(?i)` at its start is invalid: write `(?i:...)` around the part it covers |
| **Notifications** | A section the simulator has nowhere to send: an HTTP or OSC driver with no `push:` block, or one whose group, path or port comes to nothing with the driver's default settings. `notifications:` keys that aren't state keys, boolean value keys that never match (must be quoted lowercase `'true'`/`'false'`), `{value}` templates on boolean variables (emit `True` not `true`), `{state.X}` references to keys the simulated device does not hold, and templates whose output no driver response rule reads (judged as **Response parsing** judges a reply) |
| **Controls** | `controls:` entries with unknown types, missing per-type required fields (`min`/`max`, `options`, `state_pattern`, …), or keys that don't exist in state |
| **Child entities** | A heads-up for drivers with `child_entity_types`: per-child state IS modelled for a YAML driver (platform 0.24.0+), but only where the pairing is declared — check that each `child_id` command carries `sets:` / `query_for:` and each `each_child` poll carries `query_for:`, or write handlers for the ones that don't |

**For Python drivers (`.py` + `_sim.py`):**

| Check | What it catches |
|-------|----------------|
| **SIMULATOR_INFO structure** | Missing required fields (`driver_id`, `name`, `initial_state`) |
| **SIMULATOR_INFO keys** | A value of the wrong kind (an error), or a key the simulator never reads (a warning naming the nearest key it does read). This is the driver contract's check, run first; `python -m openavc.drivers.check` and the catalog build run it too |
| **Controls** | As for a YAML driver: unknown types and missing per-type fields. A control holding a value built in code is named, not checked, and keys are not compared with `initial_state` |
| **State coverage** | A simulator that seeds no `initial_state` at all while the driver declares state variables. Otherwise an INFO stating how many keys the simulator seeds against how many state variables the driver has -- the names are not expected to match (see below) |
| **driver_id match** | Mismatched IDs between driver and simulator |
| **Type consistency** | Wrong types in initial_state values. A value built in code is named, not checked |
| **State machines** | As for a YAML driver, from OpenAVC 0.43.0 |
| **State writes** | A write straight into `self._state` outside `__init__` of a key the driver declares a `min` or `max` for, and a `set_state` override that never calls `super().set_state`: either skips the range `set_state` holds a number to. A write whose key is built in code, or a driver whose `state_variables` are, is named as not checked |
| **Transport match** | A simulator on a transport the driver does not offer. From OpenAVC 0.43.0, any transport the driver offers will do, not only its default |

### Reading the Output

```
PASS: kramer_p3000 [yaml]

FAIL: biamp_tesira_ttp [yaml] (../openavc-drivers/audio/biamp_tesira_ttp.avcdriver)
  ERROR [command_coverage] No simulator handler matches command 'recall_preset' (sample: 'Preset1 recall 1')
  ERROR [type_consistency] Handler uses {state.mute} in respond: template, but 'mute' is boolean...
  WARN  [response_parsing] Simulator answers a query this driver asks with a reply no response rule reads...
  INFO  [response_parsing] No driver response rule reads 12 simulator reply/replies, none of them the only answer to a polled query...
```

- **ERROR** = something that will break at runtime. Fix before testing.
- **WARN** = might be intentional. Review, but may not need fixing.
- **INFO** = a heads-up, or a statement of what was not checked. Nothing to fix.
- Exit code 0 = all passed. Exit code 1 = at least one error.

### Common Issues and Fixes

**"No simulator handler matches command"** -- Your simulator section is missing a handler for this command. Either add a `command_handler` entry or let the auto-gen handle it (remove the conflicting explicit handler).

**"Handler uses {state.X} in respond: template, but X is boolean"** -- Python's `str(True)` produces `"True"` (capitalized), but your driver's response pattern probably expects `"true"` (lowercase). When the device sends `1`/`0` instead, write `{state.X:d}` (OpenAVC 0.42.0 and later). For `true`/`false`, convert the handler to a script handler:

```yaml
# Before (broken):
- receive: '.+ get mute 1'
  respond: '+OK "value":"{state.mute}"\r\n'

# After (fixed):
- match: '.+ get mute 1'
  handler: |
    val = str(state["mute"]).lower()
    respond(f'+OK "value":"{val}"\r\n')
```

**"No simulator handler matches polling query"** -- Your polling section sends a query that no handler recognizes. Add a handler for it, or check that the query text matches what the handler expects (including config variable substitution).

**"Simulator answers a query this driver asks with a reply no response rule reads"** -- The driver asks for a value and the simulator answers with something the driver's `responses:` block cannot read, so that state variable stays at its startup value. Either the driver is missing a response rule, or the simulator is answering in the wrong format -- compare the reply against the device's manual. When a rule does match the reply, look at its `require:` (a key the reply does not carry) and its `only_when:` (a condition the simulator's `initial_state` does not meet). This only fires when *none* of that handler's replies parses; an error branch beside a real answer (a `NAK` reply next to the data reply) is not a finding.

**"No driver response rule reads N simulator reply/replies..."** -- An info, not a problem. These are replies to writes -- the `<cmd> ACK` / `<cmd> NAK <code>` acknowledgements most protocols send -- which carry no state, so no response rule should match them. The line is there so "not checked" doesn't look like "checked and clean". If one of the listed replies actually carries a value you want, add a response rule for it.

**"State variable X not in initial_state"** -- Add the variable to your `simulator.initial_state` with a realistic default value.

**"SIMULATOR_INFO seeds N state key(s); M of the driver's K state variables are not among them by name"** -- An info, and usually nothing to do. Your simulator seeds what the device puts *on the wire*; your driver's state variables are what it publishes after reading that, so the names legitimately differ -- `power_code` on the simulator against `power` on the driver, or one `lamp_hours` key the driver fans out into `lamp1_hours` through `lamp8_hours`. Read the two counts rather than the list: a simulator seeding 3 keys against a driver with 33 state variables is modelling almost none of the device, and that is worth fixing. One seeding 38 against 35 is fine no matter how few names line up.

---

## Best Practices

1. **Run the validator first.** Before starting the simulator, run `python -m openavc.simulator.validate` on your driver. It catches the most common mistakes in seconds.

2. **Match real device behavior.** Study the device's protocol manual. If the device takes 3 seconds to warm up, your simulator should too. If the device rejects input changes when powered off, your simulator should too.

3. **Include error modes.** Every real device can fail. `communication_timeout` is already there; add the failures particular to the device (a lamp warning, an overtemperature, a corrupted reply).

4. **Use realistic initial state.** Don't start with everything at zero. A real projector has lamp hours, a real display has a default volume, a real switcher has input 1 selected.

5. **Keep it simple.** You don't need to simulate every feature of the device. Focus on the commands your driver actually uses. A simulator that handles power, input, and volume is more useful than no simulator at all.

6. **Test with the actual driver.** Connect your driver to your simulator and run every command. A clean run shows the driver and the simulator agree and OpenAVC handles both; it does not show the device behaves the same way. The real unit is the test of that.

## Setup actions and the simulator

A setup action (a Quick Action of `kind:"setup"` — an offline provisioning wizard implemented by a Python driver's `run_setup_action`) targets a *real* device that must be provisioned before it will connect. The simulator has no such provisioning state — a simulated device is reachable from the start — so there's nothing for a setup action to do against it. The simulator does not model setup actions; test `run_setup_action` against the real device (or a throwaway harness that speaks the provisioning side of the protocol), and let the simulator cover the device's normal connected behavior (`commands`, `state_variables`, polling). Quick Actions of `kind:"command"` are just promoted commands, so they exercise against the simulator exactly like any other command.
