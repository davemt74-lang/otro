# VP3 Screen + Camera Starter SDK — S31 Korvo v0.3.1

**Target:** Espressif ESP32-S31-Korvo-1 **V1.1** only, ESP32-S31-WROOM-3. The board uses a dual microphone ES8389 codec, 4.3-inch 800 × 480 RGB touchscreen (GT1151), and a DVP camera (OV3660 or SC101IOT by hardware lot). This **local USB bench** is not a production installer, firmware attestation, or a cloud-connected SDK.

## Software bench functions

- Screen initialization and operator-visible test prompt; display backlight enabled explicitly.
- A touch test arms a single on-device touch event before reporting that a touch was observed.
- Camera initializes without capturing a frame. `CAMERA_SHOT` explicitly captures **one still frame**, copies it to local RAM and previews it on the LCD. `CAMERA_OFF` clears the preview. No frames are sent to the host.
- Audio initializes ES8389. `AUDIO_RECORD` records up to **3 seconds** of **16 kHz / 16-bit mono** PCM to RAM, `AUDIO_PLAY` plays the latest clip, `AUDIO_TONE` plays a low-volume test tone, and `AUDIO_CLEAR` discards the clip. There is no external audio file or network transfer.
- `CANCEL` requests stop of active capture/record/play. Acknowledgment is not the same as quiescence; the test tool awaits terminal results.
- USB/UART wire protocol `vp3.s31-bench.v3` has request correlation IDs, 128-bit per-boot nonce, monotonic mutation sequence and strict message parsing. These **are not authentication credentials**. No HomeServer/Tracky telemetry is reported as proven.

## Building and flashing

1. Confirm the **printed PCB revision V1.1** and cable connections. Verify speaker connector and power requirements using official Espressif guide. Use a rated **5 V / 3 A wall adapter** for initial testing; the Voltaic V25 2 A output is not a substitute for high-load bench power.
2. Install ESP-IDF **6.1.1** with ESP32-S31 toolchain support; activate its environment and ensure `idf.py` is on PATH. ESP32-S31 has preview-level support in the 6.1 release family. Use the **UART USB-C** port for serial/flash.
3. In `hardware/s31-screen-camera`, run `idf.py set-target esp32s31 && idf.py build`. Registered BSP: `espressif/esp32_s31_korvo_1==1.1.0`.
4. Run `python tools/s31-screen-camera/build_and_flash.py verify`, review the printed snapshot SHA256, then run `python tools/s31-screen-camera/build_and_flash.py flash --port COMx --confirm-board S31-KORVO-1-V1.1 --expected-manifest-sha256 REVIEWED_SHA256` (replace both placeholders). **Do not flash if revision or installed firmware layout is unknown**. Flashing can overwrite an existing application. For published binaries verify source/build provenance and image manifests before flashing.
5. Run `python tools/s31-screen-camera/s31_gui.py` (installs pinned `pyserial==3.5` and starts the Python GUI), select the USB/UART port manually, and test HELLO, STATUS, SCREEN_TEST, TOUCH_TEST, CAMERA_SHOT, CAMERA_OFF, AUDIO_RECORD, AUDIO_PLAY and AUDIO_TONE. Export a separate report before disconnecting.

## Evidence and limits

**Compiled firmware is not a hardware acceptance pass.** Each device test requires actual operator observation of LCD, touch, audio and camera. The local report retains a strict software response verdict and always marks physical acceptance **unverified** unless independently recorded later. The test tool has no cloud endpoint and never sends media off the kit. Board identity returned by UART is untrusted self-report.

Pending product SDK work: authenticated device enrollment tied to the purchased installation, source-bound HomeServer media and voice gateway, signed firmware distribution, video streaming with privacy policy, over-the-air updates/recovery and Tracky device logs. These items are not silently assigned a 10/10 score by bench CI.

Official source references: https://docs.espressif.com/projects/esp-dev-kits/en/latest/esp32s31/esp32-s31-korvo-1/user_guide.html ; https://components.espressif.com/components/espressif/esp32_s31_korvo_1/versions/1.1.0 ; https://developer.espressif.com/hardware/esp32s31/

## v0.3 audit fixes and compatibility

Use the v0.3.1 firmware and v3 host together. The host rejects v2/unknown firmware
before issuing media commands. HELLO is read-only; every other request must carry
the current boot ID, and mutations consume the next sequence even when rejected
by busy/readiness checks. Every response includes the boot ID. Lost mutation
responses are never automatically replayed. These local anti-replay fences
provide **no authenticated production-device identity**.

Camera copying validates bytes actually used, mapped length, dimensions and row
stride; UYVY requires complete pixel pairs. Preview replacement holds one LVGL
lock. Failed cleanup is reported and blocks further media operations until reset.
Stop/CANCEL acknowledgement does not establish quiescence; a separate terminal
response follows verified shutdown. Audio clear/cancel zeroes the RAM buffer.
The shared I2S interface is disabled at idle, with the speaker amplifier off; this
is not a physical microphone power-disconnect guarantee. A four-second operation
deadline is checked between vendor codec calls; vendor I/O/control-call bounds
and physical cancellation latency must still be measured on the pinned hardware.

Host-based firmware tests exercise the actual main.c operation paths with hardware
doubles. They do not establish LCD, sensor, acoustic or electrical acceptance.

## Image integrity before flashing

The source and prebuilt flashers validate the actual S31 chip header (ID 32),
DIO/16MB/80MHz layout, every segment boundary, XOR checksum, appended SHA256,
application descriptor/project/version, and the complete NVS/PHY/factory partition
table plus MD5. Only the three fixed offsets are written; neither erase-all nor
package-supplied command arguments are executed. A flash requires an explicit
local port, printed-board confirmation and the exact reviewed manifest/snapshot
SHA256. Checked image bytes are staged privately and Python invokes the installed
S31-capable esptool in isolated mode. Never use an unrelated older esptool.

These checks establish file integrity and target compatibility, **not publisher
authentication, signed updates, anti-rollback fuses or physical acceptance**.
An interrupted/failed vendor process is not retried automatically and its result
remains unverified until the board is inspected and recovered. Prebuilt packages
must include `s31_image_validation.py` beside the flashing scripts.

## Verified release package

The S31 workflow compiles the actual board target, checks the generated images,
and builds a complete source-bound bench ZIP with `scripts/build_s31_bench_package.py`.
It retains the exact dependency lock, generated configuration and build metadata,
component notices, original source and matching v0.3.1 host tools. Every file has
a byte length and SHA256 in the package index. The ZIP is extracted and checked
before publication; source edits, dependency drift and missing notices block it.

Open `START-HERE.html` in the extracted package. Use the Python/esptool environment
from ESP-IDF 6.1.1 for S31 flashing, or install the pinned pyserial 3.5/esptool 5.6.0 requirements; the Audio Starter's esptool 4.8.1 is a different
board runtime. Run `python tools/flash_prebuilt.py verify --package-dir .`.
After reviewing its manifest SHA256 and the physical PCB/COM port, the explicit
flash command is `python tools/flash_prebuilt.py flash --package-dir . --port COMx
--confirm-board S31-KORVO-1-V1.1 --expected-manifest-sha256 REVIEWED_SHA256`.
Run `python tools/s31_gui.py` for local tests. Verification does not operate hardware.

Display initialization now rejects missing screens and failed label allocation
without calling LVGL with a null object or enabling an unusable touch test.
Actual startup allocation failures are tested in the compiled firmware harness.

A cancellation accepted before a queued worker starts prevents codec opening
and camera STREAMON. Cancellation during a vendor call remains bounded by that
call's hardware behavior and must be measured during physical acceptance.

Host Cancel intent is latched even before or during HELLO, including GUI Close
or Cancel before the worker opens its port. No media or new action is dispatched
after that intent; a compatible handshake is required before the one queued
CANCEL is sent. Direct writes share the same guard. An uncertain cancellation
write is never retried. Repeated receipt reads return the original cancellation
receipt; they are not a new physical-state observation. Open a fresh bench session
for another explicitly requested media test. STATUS/HELP and privacy clear/off
remain available, and no physical quiescence is asserted from a queued intent.
