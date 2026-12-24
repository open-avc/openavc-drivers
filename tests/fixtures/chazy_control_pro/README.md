# Chazy Control Pro captures

Replies from the bench TurtleAV Chazy Control Pro (TAV-CHAZY-CLTPRO, controller
firmware 1.10.11) over its telnet API on TCP 23. More captures from the same
unit are in `../chazy_control_pro_banners.py` and
`../chazy_control_pro_child_banners.py`.

Except where a file says otherwise, each `.response.txt` is the reply as the
driver's parser receives it, the same form as the `BANNER_*` values in
`../chazy_control_pro_banners.py`: the echoed command and the trailing
`CONTROLLER> ` prompt removed, CRLF folded to LF, and leading and trailing line
feeds stripped (what `ChazyControlProDriver._strip_echo` returns). Nothing else
is trimmed.

## Live read-only probe, 2026-05-30

The controller had one encoder and one decoder enrolled and no groups, events,
video walls or Dante presets. The controller's clock was on Sydney time, so the
date it reports is 2026-05-31.

- `get_group_status_empty.response.txt`: the reply to `GET GROUP STATUS` with no
  groups. The firmware titles it "Dante Preset Info" and sends no closing
  `====` line.
- `get_event_status_empty.response.txt`: the reply to `GET EVENT STATUS` with no
  events. Also titled "Dante Preset Info", also no closing line.
- `get_wall_status_empty.response.txt`: the reply to `GET WALL STATUS` with no
  video walls. Titled "Video Wall Info", and it does end with a closing `====`
  line.
- `get_dante_preset_status_empty.response.txt`: the reply to
  `GET DANTE PRESET STATUS` with no Dante presets. Titled "Dante Preset Info",
  with no closing line.
- `get_date.response.txt`: the reply to `GET DATE`: a `[SUCCESS]` prefix, the
  time zone in parentheses, and a closing full stop. (`GET NTP SERVER` answered
  `[SUCCESS]time.nist.gov.`, kept as `LINE_GET_NTP` in
  `../chazy_control_pro_banners.py`.)

## Live re-test, 2026-05-31

A live HDMI source on the encoder (TAV-CHAZY4K-TX) and a display on the
decoder.

- `get_enc_1_ss_status.response.txt`: the reply to `GET ENC 1 SS STATUS`, the
  encoder's secondary stream: an MJPEG main stream and no substream (`NA`).
  Fetching the main-stream URL returned live JPEG frames.

## Device audit, 2026-09-30

OpenAVC 0.35.0's device audit of the same controller, reading what port 23
sends on its own when a client connects.

- `connect_greeting.response.bin`: the connect greeting exactly as it arrives on
  the wire, nothing removed. It opens with twelve bytes of Telnet option
  negotiation, `FF FB 03 FF FB 01 FF FE 01 FF FD 00` (WILL SUPPRESS-GO-AHEAD,
  WILL ECHO, DONT ECHO, DO BINARY), followed by the welcome banner and the
  first `CONTROLLER> ` prompt, byte for byte the `RAW_GREETING` in
  `../chazy_control_pro_banners.py`. The driver's discovery probe, which sends
  nothing and reads this greeting, matched these same bytes in that audit.

## Video walls, 2026-12-23

The same controller, one encoder and one decoder enrolled and both off the
Video LAN, no walls before or after.

- `get_wall_status_two_walls.response.txt`: the reply to `GET WALL STATUS` with
  wall 8 (3 columns, 1 row, untouched) and wall 9 (2 by 2, named, two presets,
  the second one applied and split into two classes and one matrix screen).
- `get_wall_status_9x9.response.txt`: the reply to `GET WALL 9 STATUS` for the
  largest wall. Long rows wrap: 15 decoders or 5 screens to a line.

What it answered on the way there:

| Sent | Answered |
|---|---|
| `CREATE WALL HANDLE 9` | `[SUCCESS]Create video wall 9: NULL.` and a 2 by 2 wall with one preset |
| `SET WALL 9 C 3 R 1`, on a named wall with two presets | `[SUCCESS]Create video wall 9: NULL.`; the name and the second preset are gone |
| `SET WALL 5 C 2 R 2`, no wall 5 | `[ERROR]Create video wall failed.` |
| `SET WALL 9 NAME X`, no wall 9 | `[ERROR]Video wall 9 does not exist.` |
| `CREATE WALL 9 PRESET 1`, already there | `[ERROR]Create preset failed.` |
| `APPLY WALL 9 PRESET 5`, no preset 5 | `[ERROR]Video wall 9 config 5 does not exist.` |
| `DELETE WALL 9 PRESET 5`, no preset 5 | `[ERROR]Video wall preset 5 does not exist.` |
| `SET WALL 9 DEC 7 H 1 V 1`, no decoder 7 | `[ERROR]Decoder 007 does not exist.` |
| `SET DEC 1 MODE VW`, decoder off the network | `[ERROR]Decoder 001 is offline.` |
| `GET WALL 9 STATUS`, no wall 9 | a wall report reading `No Video Wall` |

## Settings, restarts and refusals, 2026-12-24

The same controller, one encoder and one decoder enrolled and both off the
Video LAN. Test items were numbered 250 (media sources 700, configuration
preset 10) and deleted afterwards.

- `set_reboot.response.bin`: everything `SET REBOOT` draws, exactly as it
  arrives, the echo first. No prompt follows it, then or later: the session goes
  silent and the controller answers a new connection 21 s after the command.
- `get_event_status_untyped.response.txt`: the reply to `GET EVENT STATUS` with
  one event, as `CREATE EVENT HANDLE` leaves it. Its type is blank.
- `get_group_250_status_no_decoders.response.txt`: the reply to
  `GET GROUP 250 STATUS` for a group with no decoders.

What each command answered, where `n` is the item's number:

| Sent | Answered |
|---|---|
| `SET NETWORK HOSTNAME x` | `[SUCCESS]Set domain name to x.local.`, two lines saying it takes about 40 seconds, and no prompt; answers a new connection after 25 s |
| `SET NETWORK REBOOT` | `[SUCCESS]Set network reboot and apply new config.` and a prompt 1 s later; the session keeps working |
| `SET RESET ALL`, then `No` | `Sure to RESET system and network to default settings? Type "Yes" after next prompt to confirm...`, then `[SUCCESS]RESET process ignored.` |
| `APPLY CONFIG PRESET 10` | `[SUCCESS]Apply configuration preset 10.` after 10 s |
| `SET MEDIA ADDR 10.0.0.9 PING`, nothing at that address | `[ERROR]10.0.0.9 is unreachable.` after 13 s |
| `SET GROUP 250 SWITCH 7 ALL`, no encoder 7 (or no such media source, with `MEDIA`) | nothing: every session is dropped and new ones are answered a few seconds later |
| `SET GROUP 250 SWITCH 1 ALL` | `[SUCCESS}Set the source of group 250 to encoder 001.` (the brace is the controller's) |
| `SET MEDIA 700 NAME x`, no media source 700 | `[ERROR]Media 700 does not exist.`; schedules and configuration presets the same way |
| `SET MEDIA 700 ID 701` | `[SUCCESS]Set media 700 ID to 701.`; 700 no longer exists |
| `GET MEDIA STATUS`, `GET SCHEDULE STATUS`, `GET CONFIG PRESET STATUS` | `[ERROR]Unknown parameter. Type "HELP" for more reference.` |
| `DELETE SCHEDULE HANDLE 250`, `SET MEDIA 700 DELETE`, `DELETE CONFIG PRESET 10` | `[SUCCESS]Delete schedule 250.`, `[SUCCESS]Delete media 700.`, `[SUCCESS]Delete configuration preset 10 done.` |
| `DELETE SCHEDULE 250 ACTION` | `[SUCCESS]Delete schedule 250 actions.` |
| `SET EVENT 250 ADDR 10.0.0.9` | `[SUCCESS]Set event 250 destination address to 10.0.0.9.` on an event with no type, IR, RS-232 or CEC; `[ERROR]EVENT unknow param. ...` on TCP and HTTP GET |
| `SET EVENT 250 ADDR 10.0.0.9 PORT 5000 DEV CLAN` | `[SUCCESS]Set event 250 destination address to 10.0.0.9 and port to 5000.` on TCP; an event with no type drops the port |
| `SET GPIO 1 LEVEL LOW`, port 1 an output | `[SUCCESS]Set GPIO 01 output level 0.`; `GET GPIO 0 STATUS` then shows Set 0 and Get still 1, with nothing wired to it |
| `SET NETWORK LAN2 STATIC IP ...`, DHCP on | `[ERROR]lan2 DHCP is on, can't config static IP/Gate/Mask, set DHCP off first.` |
| `SET DEC 1 NAME x`, decoder off the network | `[ERROR]Decoder 001 is offline.` |
