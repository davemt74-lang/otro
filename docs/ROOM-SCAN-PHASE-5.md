# Studio 01 · Private scan rehearsal

Revision 5, Phase 5 exercises a controlled phone capture, dedicated transport, local fit and protected room edit. The only admitted set is the reviewed synthetic Studio 01 sequence. No listener, installed service, real phone bridge, pairing change or physical camera support is enabled.

## Run in the isolated lab

Use the paired Cloud checkout with the Phase 4 Linux runtime described in [ROOM-RECONSTRUCTION-PHASE-4.md](ROOM-RECONSTRUCTION-PHASE-4.md), plus the R7 development dependencies, Python Playwright and Chromium. Use the same dedicated runtime and a private temporary directory. Set `PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH` if Chromium is outside the Playwright cache. No live user or vault credentials are needed.

```sh
export OPENBLAS_NUM_THREADS=1 OMP_NUM_THREADS=1
export VP3_INTEROP_CLOUD="$(cd ../software && pwd)"
export VP3_STUDIO_GLB="$VP3_INTEROP_CLOUD/assets/ddd-room-v1/studio.glb"
python -B tests/studio05_route_test.py -v
python -B tests/studio05_scan_test.py -v
python -B scripts/studio05_trial.py --cloud "$VP3_INTEROP_CLOUD" --output "$HOME/studio05-run-01"
```

Use a new output directory outside both checkouts. The command verifies the three pinned phone assets and the reviewed GLB. It renders the permitted 15 input views only. The desk moves 220 mm right, and the chair moves 155 mm on the positive Z axis in the test scene. This is a known regression fixture. Its results cannot be counted as a new blind Phase 4 qualification.

The two runs use separate disposable CAs, credentials, vaults and protected storage directories. The integration harness exercises the real phone module in Chromium with a simulated rear source. It collects only approved masked pixels in the test process and pipes the canonical frames through mutually authenticated TLS 1.3 over local socket pairs. The second connection uses a dedicated, opaque local relay. Both fitters receive the same sanitized images, known intrinsics and floor reference, with no camera poses. Both must generate the identical review.

**rehearsal.html** is a standalone exercise, with the fixed synthetic originals and recorded fit embedded. Its keep action retains a preview in the current window only. **evidence.json** records synthetic results from the two test runs. No real images or private credentials belong in either file. The generated page cannot connect back to this harness. See the matching Cloud guide for browser checks.

## Authorization and lifetime

- The trusted coordinator supplies a current, side-effect-free scope predicate. The predicate must report verified identity, site, room head, device, client release, calibration, permissions and writer. The lab simulates the operator and handoff. Existing sharing, pairing, pose, streaming or voice grants have no authority here.
- Capture and transfer share one original deadline of at most 300 seconds. No retry can renew it. The two clocks reject sleep across expiry or a backward step. The receiver retains confirmed frames in memory during transient transport loss. Losing that source or restarting requires a new scan. Cancel on source loss, sign-out, user change or revocation.
- The client must explicitly approve processing when sealing. A local job has a separate deadline of at most 300 seconds, and continuation after closing the viewer requires a separate opt-in. The integration runs keep continuation off. A lost viewer, cancellation or invalidation cannot authorize a new read. An independent expiry watcher clears idle handles.
- Reopening the candidate requires a current local R7 owner grant issued after the fit. Review is bounded by the earliest applicable owner, job and viewer deadline. A second decision binds the exact candidate digest to retention. The latest writer and room revision are checked again under the protected commit lease.
- Before the wire opens the controller checks every encoded PNG length and digest in order. After transfer it verifies decoded masked pixels and canonical re-encoding. The receiver and mutable source buffers are cleared on handoff or cancellation. The isolated worker uses short-lived private temporary files for masked inputs. The exercise checks managed buffers, file lifetime and retained records. It makes no guarantee about physical RAM erasure, system swap or crash dumps.

## What can be saved

The sample has one already-surveyed, axis-aligned floor marker. Use that reference to align the fit. A wall-center estimate can displace furniture even in an unchanged room. Ignore per-axis changes at or below 10 mm to avoid spurious edits. Reject changes outside the supported envelope. Save only verified placement suggestions for the desk, chair or coffee table through the existing editor journal. The table remained unchanged in this fixture. Screens follow their existing support. The complete reference mesh, support rules, locks, movement clearance and swept paths remain authoritative.

For a pending acknowledgment, the operation identifier is separate from the capture token. A fresh authorized local owner can inspect the R7 state and receipt. Before the witness commits, a matching interrupted editor intent can be explicitly abandoned. After the witness commits, require protected reconciliation before reporting success. Never submit a fresh edit solely because the receipt was lost. No frame, optical path, image thumbnail or candidate GLB enters the room history.

## Limits for the next qualification

The transport test covers 80 × 2 MiB in memory, including interruption after frame 79. The integrated fit accepts the 15 pinned images only. Neither limit expands R7 backup or ordinary message capacity. No image goes through the ordinary R7 relay, Tracky history, media queue, model endpoint or notification stream.

A physical pilot still needs an independently reviewed device client, real camera handoff across native apps and browser profiles, actual lens settings, general mask registration including reflections, and an approved network path across Wi-Fi and cellular. Test the phone and webcam separately. Use an independent scale reference and three withheld measured distances, with each error within the larger of 5 cm and 2% of its measured length. Test lighting, glare and texture. Keep those results separate from the digital fixture. Actual independent drives, Windows, hardware resets, physical network transition and live WebRTC remain separate qualifications.
