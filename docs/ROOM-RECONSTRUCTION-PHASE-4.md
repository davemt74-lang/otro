# Studio 01 · Reconstruction trial

Revision 5, Phase 4 compares fits of synthetic views of the DDD sample room. Run it offline with both matching development checkouts. The runner only takes the reviewed Cloud checkout and a new output directory. Keep the Phase 3 editor as the authoritative room. No user captures, camera calls, application credentials, profile registry, Tracky history, uploads, background service or saved-room edits are involved.

## Reproduce a comparison

Use the pinned Linux x86-64 lab runtime. This is separate from the Windows HomeServer installation. The worker assumes CPython 3.12 with a dedicated base installation and a virtual environment containing NumPy 1.26.4 and opencv-python-headless 4.10.0.84. The tested host used Python 3.12.16, Blender 4.3.2, bubblewrap 0.12.0, libseccomp, prlimit and unprivileged user namespaces. See `tools/unsplat/pins.json` for the exact binary and source hashes. The mounts assume the Linux layout in `studio04_worker.py`. Use a clean dedicated runtime with no private data under its installation paths. A different runtime requires separate review and qualification. Do not bypass a failed isolation or hash check.

From the HomeServer checkout, point Cloud at the corresponding `software` checkout. Keep the parent directory private and outside either checkout. The final trial directory must be new.

```sh
export OPENBLAS_NUM_THREADS=1 OMP_NUM_THREADS=1
export VP3_INTEROP_CLOUD="$(cd ../software && pwd)"
export VP3_STUDIO_GLB="$VP3_INTEROP_CLOUD/assets/ddd-room-v1/studio.glb"
python -B scripts/studio04_trial.py --cloud "$VP3_INTEROP_CLOUD" --output "$HOME/studio04-run-01"
```

Open **review.html** offline. Inspect **summary.json** for all six method verdicts. Exit 0 means measurements were produced and includes failed accuracy results. Exit 2 means preflight rejected the set or arguments. Unavailable measurements return 3. An integrity or execution failure can abort the run. Discard incomplete evidence. Never reuse a disclosed seed as new qualification evidence.

Run the dedicated suites using the same environment and the development dependencies for the room store. The matching Cloud guide describes the offline viewer checks.

```sh
for test in fit grade render jobs protected
do
    python -B "tests/studio04_${test}_test.py" -v || exit 1
done
python -B scripts/check_room_editor_r7.py --cloud "$VP3_INTEROP_CLOUD"
```

## What is compared

- The Phase 3 direct copy provides a file and editing control. It earns no image-fitting credit.
- In B2 the worker sees 15 matte RGB images, intrinsics and one oriented metre square. It estimates the cameras from that marker. B1 adds exact poses in metres, which also expose scale. B2 runs first. Each fit uses a new process. The three methods must report identical camera matrices for each pose condition and case.
- Simple uses a geometric fit. Detailed fitting uses VP3 image analysis and an observe, block, refine procedure adapted from [Unsplat](https://github.com/bhqanhuit/unsplat/tree/dbffbe4878eed90f3f2655362b10a21e1abb923e). A separate headless Blender process builds boxes and runs the unmodified MIT exporter in `tools/unsplat`. The included license accompanies it. The gray GLB is checked against the submitted named geometry. The exporter alone supplies no estimate of camera or object positions. The difference from simple reflects the entire fitting procedure.
- The third run adds Tracky-style landmark and zone proposals derived from the same images. No Tracky process, graph or Tracky2 labels are mounted. Tied results retain the simpler approach. The review decision never replaces installed software or a baseline.
- This profile assumes a rectilinear room, shared matte material colors, a visible calibrated board and five named targets. It cannot certify arbitrary furniture, unseen areas, photorealistic textures, physical dimensions, collision, gravity, portals or human tracking. Physical layouts, hands-on correction time, phone and webcam qualification remain separate.

## Evidence and limits

The generator changes the camera positions, desk displacement, chair turn and raised monitor. It also masks one display in the hidden case. The grader checks depth, visibility, input support, unique directions and calibration before dispatch. The five extra directions per layout remain private. A scored silhouette must be in frame and meet the visibility and area checks. Partial views are reported separately.

The generator and grader retain truth on the host. A worker runs under guest UID 65534 in private mount, process and IPC namespaces. The solver receives a sanitized input mount. Blender receives only validated numeric geometry. Both use a socket-denying filter. No provider or connector is configured. A worker is bounded to 60 active seconds, 30 paused seconds, 3 GiB address space and 8 MiB per file. The queue accepts a priority signal from its caller. The trial runs locally without a live traffic source. The pause test uses a real disposable R7 save and snapshot with simulated activity signals. Cancellation and observed context changes retire the ticket.

The raw receipts, fits and any GLBs are hashed in **sealed.json** before scoring. The grader verifies the evidence again. No per-view alignment, scale adjustment, mirrored fit or manual correction is allowed. Per dimension error must stay within 5 cm, floor centers within 10 cm, and every scored silhouette at or above 0.80 IoU. The signed desk motion exceeds 20 cm in the reference. Both its vector error and fixed table drift must stay within 5 cm. The turn tolerance is 5 degrees, lift tolerance 5 cm, camera limits 10 cm and 2 degrees. A hidden monitor must remain unknown. Check individual rows for missing and extra areas. Keep outputs local and remove the disposable run folder once review is complete.

## R7 compatibility

Room writes bind their original operation, digest, room and revision checks to R7 confirmation. The protected store indexes confirmation by operation and digest, with the full room binding checked separately. While confirmation is owed, recovery gates reads and successful receipts. Local-only confirmation has no redundancy guarantee. The existing pairing protocol is unchanged.

For a rollback involving both services, preserve the R7 queue guard on the legacy Cloud side before reverting. Reconcile exact model selections first. The lab matrix exercises a guarded reversal and synthetic phone clients only. It does not certify an unguarded rollback, physical drive failures or a Windows installation.
