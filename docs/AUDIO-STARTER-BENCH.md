# VP3 Audio Starter bench

Version 0.1.0 · ESP32-LyraT-Mini V1.2 · Windows 10/11, 64-bit

This package is the first physical test for the VP3 Audio Starter kit. It puts
purpose-built firmware on the LyraT-Mini, then lets you test its onboard
microphone and connected speaker from a local Windows tool.

The firmware records up to five seconds into board RAM and plays that clip back
on the board. A separate half-second tone checks the speaker path. No audio is
sent to the computer or Cloud by this bench protocol.

Physical acceptance starts as **unverified**. A successful build or flash cannot
prove that your microphone and speaker work. Run the listening checks below on
the actual kit and export the report.

## 1. Prepare your kit

You need:

- An **ESP32-LyraT-Mini V1.2**, with that revision confirmed on the received PCB.
- A compatible **4-ohm, maximum 3-watt speaker** with the correct two-pin lead.
- Two Micro-B USB cables: one for the board's power connector and one connecting
  its USB-UART connector to your Windows computer.
- A suitable USB power source.

With the board powered off, attach the speaker to its speaker connector. For
this first test, leave the optional battery disconnected. A microSD card and
separate microphone are not needed.

Connect the power and USB-UART cables to their respective labeled connectors,
then power the board on. In Windows Device Manager, identify the COM port
belonging to this board. If it does not appear, check the data cable and use the
USB-UART driver identified by the board manufacturer.

Manufacturer references:

- https://docs.espressif.com/projects/esp-adf/en/latest/multimedia-boards/dev-boards/get-started-esp32-lyrat-mini.html
- https://docs.espressif.com/projects/esp-adf/en/latest/multimedia-boards/dev-boards/board-esp32-lyrat-mini-v1.2.html

The device's reported board profile describes the firmware build target; it
does not electronically identify the PCB revision. Check the physical board.

## 2. Extract and flash

1. Use **Extract All** on the release ZIP. Keep the complete folder together.
2. Open **FlashAudioBench.cmd**.
3. Select the board's exact COM port and confirm the physical **V1.2** revision
   when the tool asks. Review the images and source revision before continuing.
4. Keep the board powered and the USB-UART cable connected until flashing ends.

The Windows executables include their runtime; installing Python is not needed
for the release package. The flash tool checks the complete file inventory,
SHA256 hashes, ESP32 image headers and checksums, the application descriptor,
partition layout and fixed write locations before invoking the vendor flasher.
Changed, missing, extra or incompatible package files are rejected.

Only the bootloader at 0x1000, partition table at 0x8000 and factory application
at 0x10000 are written. This installs the bench firmware in place of the
previous application; it does not create a backup of an earlier application.
There is no erase-all operation. The factory layout preserves the NVS region
at 0x9000–0xEFFF, including the bench identity on subsequent compatible flashes.
Do not use this package as an upgrade for a board with an unknown custom
partition layout or data you need to preserve.

If automatic bootloader entry fails, follow Espressif's Boot/Reset procedure for
this board and retry the same explicit flash. Do not substitute ESP32-S3 images.

For a hardware-free package check, run:

    VP3AudioFlash.exe --verify-only

The binaries are not code-signed. Check the package's source commit and
workflow provenance against the repository release you intended to download;
hashes establish byte integrity, not publisher authentication.

## 3. Connect the bench tool

1. Open **StartAudioBench.cmd**.
2. Select the board's COM port, then connect.
3. Check the firmware version, opaque device identity and current boot/session.
4. Check the actual initialization diagnostics before enabling any audio action.

Launching the tool, listing ports and connecting do not start recording or
playback. The bench uses USB serial at 115200 baud. It never selects a Windows
microphone, creates a listening server or pairs itself with Cloud.

Only this firmware/protocol combination is accepted. After a reset, reconnect
and inspect the new session. The identity persists in NVS; the boot identifier
changes on each boot. Neither is an authenticated production enrollment key.

## 4. Run the listening checks

Use a short, non-sensitive phrase such as “VP3 Audio Starter test, one two three.”

1. **Cancellation check:** start a trial recording, cancel it, and wait for a
   confirmed terminal state with an empty clip. Also try cancelling playback.
   A sent cancellation request is not proof of stopping. Then begin the fresh
   listening run below.
2. **Tone:** start the test tone. Wait for the finished state, listen, and confirm
   that you actually heard it. A codec initialization result alone cannot pass
   this listening check.
3. **Record:** start a short recording and speak toward the onboard microphone.
   The firmware stops at the requested duration, with an absolute five-second
   limit. You can stop it earlier.
4. **Play:** play the latest completed clip. Confirm you heard the phrase clearly.
   A new recording invalidates the previous clip's listening confirmation.
5. **Export:** save the diagnostic report outside the extracted package folder,
   before clearing the clip or disconnecting.
   The report includes observed identity, firmware, timestamps, outcomes and
   operator listening confirmations. It contains no PCM or transcript and is
   not uploaded automatically.
6. **Clear and disconnect:** clear the clip and confirm that no recorded clip
   remains, then disconnect. Clearing/cancelling starts a new clip generation,
   so a report exported afterward cannot reuse the previous listening pass.

Reports distinguish software observations from what you personally heard.
Operator confirmations apply to the current successful operation and clip.
They do not certify manufacturing quality, battery safety, acoustic performance
under all conditions or production readiness.

## 5. Disconnect and failure behavior

Use the tool's Disconnect action while the connection is healthy; it requests
cancellation and waits for confirmation before closing the port.

Closing the window immediately prevents queued or newly prepared recording,
playback and tone commands from starting. Serial cleanup stays on the worker:
an already dispatched operation still requires a cancellation response and its
terminal state. If communication fails, the tool cannot confirm physical stop
or RAM erasure. Closing never retries an uncertain media command.

Unplugging USB-UART can leave the board powered through its separate USB power
connector. The board cannot detect that cable removal. An in-flight operation
is limited to five seconds of audio plus a short setup/drain allowance, but the computer must show its state as
unconfirmed until it reconnects. A captured clip can remain in RAM until an
explicit clear, cancel, new recording or reset. Removing all power clears RAM.

After a timeout the tool does not automatically replay a physical command.
Reconnect or reconcile status before starting another operation. Old responses,
old boot sessions and duplicate sequence numbers cannot create a fresh success.

The bench controls the microphone capture path and speaker amplifier in
software. It does not add a physical microphone power-disconnect switch and
does not claim hardware-enforced privacy.

## What this release establishes

The software acceptance gate covers an actual ESP32 firmware compilation,
bounded strict USB protocol, explicit local controls, failure/cancellation tests,
validated flashing, standalone Windows executable smoke tests and a verified
ZIP round trip. The CI workflow retains the existing HomeServer release gates.
See the exact head/merge revision's **Audio Starter Bench** and normal PR checks.

The target software score is 10/10 across five equally weighted areas:

| Area | Required evidence |
| --- | --- |
| Firmware build | Exact ADF/IDF pins, real ESP32 images, correct target/layout, size gate |
| Operation lifecycle | Strict parser, session/sequence fencing, bounded operations, truthful stop/cancel |
| Host behavior | Explicit port/source, stale-state handling, latest-result listening confirmations |
| Flash and distribution | Fail-closed package validation, separate vendor tool, exact source provenance, archive round trip |
| Delivery and regression | Windows executables, clear first-use guide, Linux/Windows tests, retained HomeServer gates |

A software score does not raise the physical acceptance status. The release
manifest always begins with physical_acceptance: unverified. Local reports
record your later observations separately.

## Relationship to HomeServer, Hardware Builder and Tracky

This tool is maintained in the HomeServer repository as a local hardware
diagnostic. It uses the separate protocol vp3.audio-bench.v1. It does not
impersonate the existing vp3-hw-v1 controller adapter or register production
microphone readiness.

The Cloud store, purchased-kit register and installation/Tracky source links
are separate existing work. This bench does not change purchases, installation
records, paired applications, owner permissions or Tracky observations.

After the physical bench passes, the next implementation is the source-bound
audio transport into HomeServer's existing voice runtime, followed by
authenticated device enrollment and actual kit telemetry. Do not interpret a
local diagnostic report as live Cloud telemetry or an installed kit binding.

The canonical architecture and development status remain in:
https://github.com/davemt74-lang/software/tree/main/docs/connected-devices

## Source and reproducibility

The package includes the bench source, build recipe, notices, vendor esptool
corresponding source, exact Git commit/tree and SHA256 inventory. Its manifest
is audio-starter-package.json; detailed evidence is BUILD-PROVENANCE.json.

For source launch, use Python 3.12 and the pinned requirements in
tools/audio-starter/requirements.txt, then run the scripts with python -B.
The release ZIP also includes a tools directory for that optional path. Store
reports outside the package because unexpected files invalidate its inventory.

Firmware sources are hardware/audio-starter. Follow that project's README and
toolchain.lock.json for the pinned Espressif build. Do not use moving ADF master.
The source-only ADF adapter compiles the manufacturer's relevant board/codec
drivers; it does not bundle an unrelated board firmware or a speech model.
