# VP3 Audio Bench serial protocol v1

This protocol is exclusively for the local LyraT-Mini V1.2 bench. Its identifier
is `vp3.audio-bench.v1`; it must never be treated as `vp3-hw-v1` or as production
Connected Devices enrollment.

## Transport and discovery

- USB-UART, 115200 baud, 8 data bits, no parity, 1 stop bit, no flow control.
- One printable-ASCII JSON object per LF-terminated line. CRLF is accepted.
  JSON values are flat strings/numbers; arrays, nested request objects, control
  characters, Unicode escapes, duplicate fields, and unsupported fields are
  rejected. Responses contain nested status/error objects as defined below.
- Requests contain at most 1,024 bytes before LF/optional CR. Responses/events
  fit within 4,096 bytes. Oversized or corrupt input is discarded through the
  next newline; the next complete valid line can be processed normally.
- ESP32 ROM/boot output may precede the first response. Only valid envelopes
  carrying this exact protocol are bench messages. There is no audio or JSON
  announcement on boot. The client explicitly sends `hello`.
- Opening a port, `hello`, and `status` do not start an audio stream. The client
  must not select a port automatically or assert a reset through DTR/RTS merely
  to discover the device.

Request `id` is 1–64 ASCII letters, digits, underscores, or hyphens. Clients use a
new unpredictable ID for each request. Accepted Record/Play/Tone use that
request's ID as the operation ID. Replies echo the request ID; events identify
the audio operation. A malformed request that has no usable ID or command can
receive a reply with `id: null` or `command: null`.

Discovery request:

```json
{"protocol":"vp3.audio-bench.v1","id":"discover-1","command":"hello"}
```

Every command except `hello` requires the current `boot_id`, exactly 32 lowercase
hexadecimal characters from discovery. `hello` permits no additional fields.

```json
{"protocol":"vp3.audio-bench.v1","id":"status-1","command":"status","boot_id":"00112233445566778899aabbccddeeff"}
```

## Mutation fence

Each mutating request includes integer `command_sequence`, exactly one greater
than `status.last_command_sequence`, in the range 1–2,147,483,647. It resets on
boot. A structurally valid mutation with the correct boot/sequence consumes that
sequence **even if** state validation rejects it as busy, faulted, or missing a
recording. Malformed requests, wrong boot IDs, and wrong sequences do not
consume it. At sequence exhaustion, reset and discover a new boot session.

The device does not replay cached mutation receipts and does not automatically
retry anything. A repeated sequence receives `SEQUENCE_MISMATCH`. If a command's
response is lost, query `status` and reconcile the observed operation and
sequence. Do not infer that the operation failed, and never resend the original
mutation with a newly allocated sequence automatically. An explicit user action
may issue a new command after reconciliation.

## Commands

| Command | Additional fields | Behavior |
| --- | --- | --- |
| `hello` | None | Read-only discovery; no boot ID or sequence allowed |
| `status` | `boot_id` | Read-only snapshot; no sequence allowed |
| `record` | `boot_id`, `command_sequence`, `duration_ms` | Integer duration 100–5,000; requires idle/ready; replaces prior clip; no autoplay |
| `play` | `boot_id`, `command_sequence` | Plays the existing clip; requires idle/ready and nonempty recording |
| `tone` | `boot_id`, `command_sequence` | Explicit 500 ms 440 Hz tone; requires idle/ready; preserves existing clip |
| `stop` | `boot_id`, `command_sequence` | Stops active record/play/tone; keeps the clip |
| `cancel` | `boot_id`, `command_sequence` | Stops active operation and then clears the entire clip; also clears while idle/error |
| `clear` | `boot_id`, `command_sequence` | Clears the entire clip in idle/error; rejects while active; never clears a fault latch |

```json
{"protocol":"vp3.audio-bench.v1","id":"record-1","command":"record","boot_id":"00112233445566778899aabbccddeeff","command_sequence":1,"duration_ms":5000}
```

There is no gain/volume command, arbitrary register command, raw PCM download,
remote URL, network configuration, credential upload, or storage path. Board
ADC buttons are not active in this first version.

## Response and status schema

Every response has exactly these top-level members:

```json
{
  "protocol":"vp3.audio-bench.v1",
  "type":"response",
  "id":"record-1",
  "command":"record",
  "boot_id":"00112233445566778899aabbccddeeff",
  "ok":true,
  "error":null,
  "status":{
    "board_id":"espressif.lyrat-mini.1_2",
    "firmware_version":"0.1.0",
    "device_id":"audio-fedcba9876543210fedcba9876543210",
    "boot_id":"00112233445566778899aabbccddeeff",
    "state":"recording",
    "operation_id":"record-1",
    "last_command_sequence":1,
    "recorded_samples":0,
    "recorded_bytes":0,
    "sample_rate_hz":16000,
    "sample_bits":16,
    "channels":1,
    "max_record_ms":5000,
    "recording_available":false,
    "components":{
      "identity":"ready",
      "ram":"ready",
      "adc":"ready",
      "dac":"ready",
      "i2s_rx":"ready",
      "i2s_tx":"ready"
    },
    "last_error":null
  }
}
```

`ok: true` means accepted, not that an acoustic test passed. For an audio start
it acknowledges a scheduled operation; a later event reports stream startup or
failure. `ok: false` includes `error: {"code":"UPPERCASE_CODE","message":"..."}`.
Codes contain 1–64 uppercase letters, digits, or underscores; messages contain
at most 256 printable ASCII characters. A command rejection need not change
`status.last_error`; that field holds the latched initialization/runtime fault.

Status interpretation:

- `board_id` is the compiled target profile, not a detected PCB revision.
- `device_id` is a persisted random opaque ID, or null if NVS identity loading
  or persistence failed. It is never a MAC address or a credential.
- `state` is `idle`, `recording`, `playing`, `tone`, `stopping`, or `error`.
- `operation_id` is non-null only while an accepted operation is active,
  scheduled, or stopping.
- `recorded_samples` is in 0–80,000 and `recorded_bytes` is exactly twice it.
  During capture this count grows. It describes a RAM clip, not a physical
  microphone pass or a host recording file.
- `recording_available` is true only when idle with a nonempty retained clip.
- Components contain `ready`, `error`, or `unavailable`. These are observed
  initialization outcomes. Codec readback and I2S configuration do not prove
  audible capture, speaker output, a physical privacy switch, or continuing
  electrical health after boot.
- A latched error prevents new audio operations until reset. Status, Cancel,
  Stop, and Clear remain available. Clear only removes audio data.

## Events and terminal states

Events have exactly `protocol`, `type: "event"`, `event`, `boot_id`,
`operation_id`, and the same `status` object. Event values are `started`,
`completed`, `stopped`, `cancelled`, or `error`. No progress-event dependency is
required; clients can poll status. Every event is bound to the exact boot and
operation. Unknown, late, or mismatched events must not complete another action.

For example, after Cancel of `record-1`:

```json
{
  "protocol":"vp3.audio-bench.v1",
  "type":"event",
  "event":"cancelled",
  "boot_id":"00112233445566778899aabbccddeeff",
  "operation_id":"record-1",
  "status":{
    "board_id":"espressif.lyrat-mini.1_2",
    "firmware_version":"0.1.0",
    "device_id":"audio-fedcba9876543210fedcba9876543210",
    "boot_id":"00112233445566778899aabbccddeeff",
    "state":"idle",
    "operation_id":null,
    "last_command_sequence":2,
    "recorded_samples":0,
    "recorded_bytes":0,
    "sample_rate_hz":16000,
    "sample_bits":16,
    "channels":1,
    "max_record_ms":5000,
    "recording_available":false,
    "components":{"identity":"ready","ram":"ready","adc":"ready","dac":"ready","i2s_rx":"ready","i2s_tx":"ready"},
    "last_error":null
  }
}
```

A Stop/Cancel request while active first acknowledges state `stopping`; it does
not claim shutdown. The next audio step turns the amplifier off and disables
I2S, then retains or clears the clip and emits a terminal event carrying the
**original** operation ID. A Cancel received before stream startup prevents
that startup. Cancel supersedes a pending Stop. Requests are never queued as
future playback jobs. A failure to quiesce emits `error`, clears the clip, and
latches `error`; it must never be presented as confirmed safe shutdown.

I2S transfers are at most 20 ms. No I2C operation runs in the runtime audio
controller, including Stop/Cancel. Codec setup and checked control-register
readback occur only during boot. These are software timing bounds, not a
measured physical stop-latency certification.

## Connection-loss semantics

UART has no dependable disconnect signal while the board's separate power
connection remains present. A current operation may finish within its finite
deadline, and its clip remains in RAM until Cancel, Clear, a new recording, or
reset. The host may send best-effort Cancel before close, but a missing terminal
response remains uncertain. Reconnection uses Hello/Status and does not start
recording or playback. Never claim automatic data deletion or immediate
physical microphone shutdown on cable removal.
