# Studio 01 · Protected restart and DDD checks

Revision 5, Phase 6 is a controlled fixture test. No service, backup policy, pairing logic or owner data changes are required. Only the known synthetic layout is eligible. The existing Phase 5 trial opens disposable protected storage and simulated independent disks. For each of the direct and relay paths it captures 15 masked views, fits the room, accepts two reviewed edits and reopens the room twice. A test hook reads only the synthetic layout and revision index and rechecks the protected head. No record, owner, grant, calibration, pose or secret is copied into the standalone display.

## Run

Use the Phase 5 Python environment, OpenCV, NumPy, Playwright, Chromium and Node 22 or newer. Set `VP3_INTEROP_CLOUD` to the absolute path of the matching Phase 6 software checkout. Choose a fresh output directory outside both repositories. Run these commands from the HomeServer checkout.

```sh
export VP3_STUDIO_GLB="$VP3_INTEROP_CLOUD/assets/ddd-room-v1/studio.glb"
python -B tests/studio06_fixture_test.py -v
python -B scripts/studio06_trial.py --cloud "$VP3_INTEROP_CLOUD" --output /absolute/output
python -B scripts/check_room_editor_r7.py --cloud "$VP3_INTEROP_CLOUD"
```

The trial stops on any mismatch between the four reads, the expected approved edits, the Cloud layout reconstructed from the pinned base, or the blocked and open paths. The independent camera projects the foot contacts with OpenCV. Only normalized image observations and headings are provided to the motion driver. The scorer retains the expected root positions and stop indices. A separate test projects 391 floor positions in each orientation.

The resulting `motion.html` replays all nine scenarios. It includes exact synthetic geometry and must never be used as a private room export facility. `motion.json` contains the scores, source hashes and simulated timestamps in aggregate. The stimulus runs at 20 Hz with an assigned 35 ms observation delay. The stop delay on this clock is programmed. The separate Cloud browser test measures wall intervals between UI updates. Neither measure establishes live camera latency. Cross-checking a real person requires separate surveyed positions, synchronized capture and display observations, and deliberate interrupt tests. Keep registration closed on missing evidence.

The trial exercises findings 01, 12, 21, 22, 24, 28 and 31 plus C4 and C5 within the synthetic boundary. The ordinary editor, actual cross-client camera arbitration, real lenses, actor identity and hardware restore have separate permissions and qualification requirements.
