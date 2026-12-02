# Audio Starter: LyraT-Mini V1.2 local bench firmware

This target lets an owner check the Audio Starter's **onboard microphone and
speaker path** before HomeServer audio integration. It records a short clip into
the board's RAM, plays that clip through the board, and emits a controlled test
tone. All audio actions require an explicit command from the local bench client.
Opening the serial port, discovery, status, initialization, and reboot do not
record or play audio.

This is an ESP32 / **Espressif ESP32-LyraT-Mini V1.2** target. It is separate from
the ESP32-S3 controller sketch, production `vp3-hw-v1` enrollment, Connected
Devices credentials, and the HomeServer microphone pipeline. Its board ID is the
**compiled target profile**, not a measurement of the physical PCB revision.
The operator must check the board marking before flashing.

## What this build does

| Capability | Behavior |
| --- | --- |
| Recording | 16,000 Hz, signed 16-bit PCM, mono; 100–5,000 ms requested; at most 80,000 samples / 160,000 bytes in PSRAM |
| Playback | The captured RAM clip through ES8311 and the onboard speaker amplifier; no computer microphone or speaker |
| Test tone | 440 Hz, 500 ms, short amplitude ramps, amplitude at most 2,048 / 32,768, fixed codec volume 40 / 100 |
| Stop | Stops the current operation; keeps a partially recorded clip |
| Cancel | Stops the current operation; clears the RAM clip after stream shutdown |
| Clear | Clears the clip when idle or faulted; does not reset a hardware fault |
| Discovery | Board profile, firmware version, opaque device ID, boot ID, initialization results, current state, sample count, and faults |
| Persistence | Only a randomly generated opaque device ID in NVS; audio is never written to flash, SD card, a host file, or a network |

The longest PCM clip is five seconds. A hard deadline allows an additional
150 ms for DMA startup/drain and controller overhead; an unfinished operation
then faults and clears the incomplete clip. Individual I2S calls wait at most
20 ms. Stop and Cancel are processed between those chunks. A serial request
flood or RX DMA overrun produces an error instead of silently claiming a clean
recording.

The board's ADC ladder buttons are not enabled by this first bench firmware.
Use the bench application's explicit Record, Stop, Play, Tone, Cancel, and Clear
controls. No wake word, background recording, Wi-Fi, Bluetooth, battery
management, microSD storage, remote command service, or automatic playback is
included.

## Hardware and observed readiness

Espressif's [LyraT-Mini guide](https://docs.espressif.com/projects/esp-adf/en/latest/multimedia-boards/dev-boards/get-started-esp32-lyrat-mini.html)
identifies the V1.2 module as ESP32-WROVER-E and the board's separate Micro-USB
power and UART connections. Use a data-capable cable on the UART port. For the
speaker test, use the kit's correctly connected speaker; the official guide
specifies a 4-ohm speaker rated at no more than 3 W and a two-pin PH2.0 connector.
A battery and microSD card are unnecessary for these tests.

The pinned ADF source still names this board layout `lyrat_mini_v1_1` and
`CONFIG_ESP_LYRAT_MINI_V1_1_BOARD`. V1.2 retains the layout and updates the module.
The firmware uses that official pin source rather than an unrelated generic
ESP32/S3 pin map:

| Path | Official board wiring |
| --- | --- |
| Codec I2C | SDA GPIO18, SCL GPIO23 |
| ES8311 DAC / I2S0 | BCLK GPIO5, WS GPIO25, data out GPIO26; internal MCLK derives from BCLK |
| ES7243 ADC / I2S1 | MCLK GPIO0, BCLK GPIO32, WS GPIO33, data in GPIO36 |
| Speaker amplifier | Enable GPIO21 |
| Microphone channel | Right I2S slot; left/reference data is discarded |

The right-channel selection follows Espressif's board-specific
[recording example](https://github.com/espressif/esp-adf/blob/9cf556de500019bb79f3bb84c821fda37668c052/examples/recorder/pipeline_recording_to_sdcard/main/recording_to_sdcard_example.c).
The [algorithm example](https://github.com/espressif/esp-adf/blob/9cf556de500019bb79f3bb84c821fda37668c052/examples/advanced_examples/algorithm/main/algorithm_examples.c)
also swaps this board's channels before AEC processing. Stereo DMA is used to
avoid ESP32's 16-bit mono ordering quirks; output duplicates the saved mono
sample into both slots.

`components.* = ready` reports **successful boot initialization**, allocation,
and checked codec control-register reads. `error` means the attempted step
failed; `unavailable` means a prerequisite prevented that step. Those values are
not ongoing component health, an acoustic measurement, a physical mute
attestation, or evidence that the owner heard the speaker. A successful actual
microphone/speaker test still requires the owner's record/listen result on a
physical board.

Codec setup and control-register readback happen at boot while I2S streams are
disabled and the speaker amplifier is off. The official ES8311 initializer
briefly enables its PA output internally; the application turns it off before
creating any I2S stream. Power-on pop behavior remains a physical bench check.
After initialization the codecs remain configured and unmuted. **Idle means
both I2S streams are disabled and the speaker amplifier is off. It does not mean
the microphone's supply has been physically disconnected.** There are no I2C
transactions in runtime Stop/Cancel, so a stuck codec control bus cannot delay
the application's stream shutdown.

## Identity, cancellation, and connection loss

The device ID is `audio-` followed by 32 lowercase hexadecimal characters,
generated from hardware randomness and committed to the `vp3_bench` NVS
namespace. It persists across reset and firmware updates that preserve NVS.
No MAC address, Wi-Fi identity, or radio credential is exported by the protocol.
The opaque ID is a correlation value, not an authentication credential.

Every boot gets a separate random `boot_id`. Mutating commands require that
current boot ID and the next monotonic command sequence. Replayed commands,
stale sessions, malformed JSON, duplicate fields, extra fields, and invalid
durations are rejected. The host reconciles uncertain outcomes with status and
never automatically resends a mutating command. See [PROTOCOL.md](PROTOCOL.md).

Stop/Cancel acknowledgments can report `stopping`. Only the subsequent terminal
event, or a fresh reconciled status after shutdown, establishes the final state.
The terminal event retains the original operation ID, even though the status
snapshot's active operation ID is null. A shutdown failure produces an error;
clearing RAM alone is not proof that the hardware stream stopped.

**Unplugging the UART cable cannot be detected reliably by the ESP32 when the
separate power connection remains attached.** An in-flight operation may finish
within its bounded deadline. Its clip remains in volatile RAM until Cancel,
Clear, a new recording, or reset/power loss. The client attempts Cancel before
disconnecting but must report uncertainty if the terminal response is lost. No
immediate deletion or shutdown on cable removal is claimed.

NVS initialization errors are reported without erasing storage. The release
flashes only the bootloader, partition table, and factory application, preserving
the NVS partition. Do not use `erase-flash` to perform a normal update. If the
board previously used a different partition layout, review that migration
separately; this layout cannot guarantee the meaning of unrelated prior data.

## Build from the pinned sources

The exact dependencies are recorded in [toolchain.lock.json](toolchain.lock.json):

- ESP-ADF v2.7: `9cf556de500019bb79f3bb84c821fda37668c052`.
- ESP-IDF v5.3.1: `c8fc5f643b7a7b0d3b182d3df610844e3dc9bd74`.
- Firmware image generation uses esptool 4.14.0, satisfying the official IDF
  Python constraints used for this build. The separately packaged Windows
  flasher uses esptool 4.8.1.

Use Espressif's supported IDF installation/export procedure for that commit.
Set `IDF_PATH` and `ADF_PATH` to those exact Git checkouts. CMake rejects another
commit or an ESP32-S3 target. No build step downloads ADF's moving `master`.
Initialize IDF's own submodules as required by the toolchain. **ADF submodules
are unnecessary**: the project compiles only the seven official source files
listed in the lock. No binary codec library or speech model is linked.

From the repository root after exporting the IDF environment:

```sh
idf.py -C hardware/audio-starter set-target esp32
idf.py -C hardware/audio-starter build
IDF_PATH="$IDF_PATH" bash hardware/audio-starter/tests/run_native.sh
```

The flash profile is ESP32, DIO, 40 MHz, 4 MB. The generated application is
`vp3_audio_bench.bin`, project name `vp3_audio_bench`, version `0.1.0`. The
partition layout has one factory app at `0x10000`, a partition table at `0x8000`,
and bootloader at `0x1000`; NVS is at `0x9000` and no NVS image is distributed.
Use the validated release manifest and explicit port selection in the host
flasher rather than copying addresses from another ESP32 project.

## Verification and remaining physical work

The native C suite compiles the **same controller and request parser** with
hardware/UART/NVS boundary doubles. AddressSanitizer and UndefinedBehaviorSanitizer
exercise strict parsing, serial resynchronization, boot/sequence fences, bounded
capture, playback drain, Stop retention, Cancel wiping after shutdown, no delayed
playback, timeouts, shutdown failures, and persistent opaque identity. These are
software tests; they do not model codec acoustics or certify a board.

Actual ESP32 compilation is a separate release gate. An image must be generated
by the pinned ESP32 toolchain and pass the package's image-header/hash checks.
Native tests or a mock serial device are not substitutes for that build.

On the owner's physical V1.2 board, the remaining acceptance evidence is:

1. Confirm the PCB marking and correct speaker connection, then flash the
   validated package using the selected UART port.
2. Discover the device; verify the firmware profile and initialization results.
3. Explicitly play the short tone and record whether it is audible without
   distortion or unexpected startup sound.
4. Explicitly record a short spoken phrase, stop, and play the saved clip.
   Confirm that the phrase came from the board's microphone.
5. Repeat Stop/Cancel during recording and playback; verify terminal states,
   retained versus cleared sample counts, and no subsequent automatic playback.
6. Reset and reconnect; verify the device ID stays the same, the boot ID changes,
   the clip is gone, and no audio starts on boot.

HomeServer enrollment, owned-kit registration, and audio turns are follow-on
integration work governed by the existing repository policies. This local
bench protocol does not register a production device or authorize a cloud audio
fallback.

## Source and license provenance

[THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md) identifies the compiled upstream
sources and their license notices. They are compiled from the pinned checkouts
without a copied or invented codec register program. The narrow `board.h`
adapter exposes the official board/codec declarations while leaving out ADF's
unneeded peripheral framework.
