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
