# SDK bench boundary review — 2026-12-01 (Phoenix)

Canonical cross-repository findings and scores are maintained in
[Cloud connected-devices documentation](https://github.com/davemt74-lang/software/tree/main/docs/connected-devices).
This change repairs verified S31 local-bench defects, not production enrollment.

Reproduced before repair: media sent without a compatible board handshake;
error-containing report still marked successful; arbitrary STATUS accepted;
non-frame-aligned/incomplete PCM counts accepted. Four regression tests failed.
The v2 firmware advertised a boot nonce but requests never checked it. Camera
copying used mapped capacity instead of bytesused and ignored row stride.
Preview cleanup lock failure could abandon an existing canvas/frame. Audio
close failures were ignored, and Cancel did not provide a quiescence receipt.

Repair: paired v0.3.0 firmware/v3 host, strict boot/monotonic-command fences,
no mutation retry, bounded host reads, exact diagnostic verdicts, validated
camera payload/stride/pixel pairs, one-lock preview replacement, RAM clearing,
explicit idle I2S shutdown and amplifier-off checks, checked codec close and
operation deadlines, terminal cancellation results, and GUI close cancellation.
Media and credentials are never uploaded by this bench.

Local evidence: 35 Python tests, including a real pyserial PTY conversation with
compiled actual parser/main.c operation paths and hardware-only doubles; native
C core bounds/fence tests and actual main.c lifecycle/failure tests pass under
AddressSanitizer/UBSan. The host requires detect_leaks=0 under this executor's
ptrace; hosted Linux retains LeakSanitizer. Existing Audio Starter host/package/
distribution suites pass 24/20/6 with pinned pyserial 3.5/esptool 4.8.1.
Hosted IDF compilation and Windows checks must pass on the final PR revision.
No physical board, camera, microphone or speaker acceptance is asserted.

PR #388 was independently reviewed and merged at
`df795898f6769e75b06c57800d59fbb0f3d11ab2`; its reviewed head was
`636eabb1cdbaa08fba6175aeb0f253bb318b0510`, with 10 successful hosted jobs.

Remaining production gaps: persistent authenticated kit enrollment bound to a
purchased unit, credentials/rotation/revocation, production transport for real
kit media, current device permission enforcement, signed update/rollback trust,
and per-kit authenticated Tracky lifecycle reporting. HomeServer's existing
vp3-hw-v1 controller and PortAudio desktop backend are separate from both bench
protocols. A HomeServer heartbeat never authenticates or proves an embedded kit.
Do not promote this repair to a full-system 10/10.

Additional artifact finding: the actual PR #388 build's app descriptor and
project_description.json reported version `1`, while the wire claimed 0.2.0.
CMake now derives PROJECT_VER from the canonical S31_VERSION, and the hosted
build asserts that identity. PR #388 artifact ZIP SHA256 was independently
checked: 57cda0c93c7ac0398f17b11e263db1b1549ec3207d553478e8e0fbb5fad6a37b.
The extracted actual binaries target chip ID 32 with DIO/16MB/80MHz and the
generated 0x2000/0x8000/0x10000 map. This does not authenticate a distribution
or establish physical acceptance.

Artifact follow-up: S31 source and prebuilt verification now parse actual image
segments/chip ID/flash mode/checksums/application descriptors and the complete
partition table/digest. Flashing requires a reviewed digest and privately stages
checked bytes; isolated Python ignores package-supplied esptool modules. The
source flasher also reconstructs argv rather than executing build-supplied args.
Negative fixtures cover resealed wrong-chip/project/version images, malformed
segments, corrupt/resealed partitions, duplicate metadata, unsafe symlinks,
post-check file replacement, missing digest and failed vendor process/no retry.
The initial actual S31 build artifact was independently downloaded and its ZIP
SHA256 checked before exercising the structural validator. Its old descriptor
version 1 is explicitly rejected as a v0.3 release. Serial host targets also
reject path traversal, arbitrary non-serial /dev targets and remote URLs.

Continuation verification: Otro #390 merged at
`626a8eb96fe10c74b0f2ddc0447dbe423a40d48c` after 11 successful jobs
in six workflows on `68bb4cf4779879f33f7ffdaf4506b1479688b2a4`. All 12
changed files match the independently tested source. Its actual firmware artifact
ZIP SHA256 is `5ad9ddc8ec22c92ffbd08e48e20d5e949b5a045558b1dd50c52df14dd87c0385`;
size 459138 bytes; CRC and extracted layout verified.

The continued audit reproduced a null-LVGL-object crash when either startup label
allocation failed. The actual firmware initialization now handles missing screens
and both allocation failures, releases partial display objects and keeps touch
unavailable. v0.3.1 updates firmware and host identity together. The precise
managed-component lock from the verified build is committed. A new release
builder packages matching source, images, tools, dependency/config evidence and
vendor notices, verifies every byte and rechecks an extracted deterministic ZIP.
59 Python tests pass, including real temporary Git/source binding, corrupted
firmware, altered tools, dirty source, missing notices, dependency drift and ZIP
round-trip checks. Native initialization/lifecycle tests pass with ASan/UBSan
(the previously documented local LeakSanitizer limitation applies). Actual S31
compilation and distribution of this new revision must still pass hosted CI.

Independent Audio Starter rerun: pinned upstream cJSON commit
`acc76239bee01d8e9c858ae2cab296704e52d916`; 125 real controller/parser
assertions pass under ASan/UBSan. Host, package and distribution suites pass
24/20/6. This does not imply physical sensor or production integration acceptance.

A further start/cancel race was independently reproduced: an accepted operation
cancelled before its worker ran still opened the microphone/speaker or started
video capture. The actual firmware now checks cancellation before media opens
and immediately before STREAMON. Compiled lifecycle regressions assert zero codec
opens, captures, reads and writes when cancellation wins before worker execution;
terminal cancellation and quiescence receipts remain required.
