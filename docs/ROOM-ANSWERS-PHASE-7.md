# Studio 01 · Private answers in R5 Phase 7

The controlled room is the original DDD sample and its approved R1. The trial uses the protected R7 journal with disposable stores, synthetic owners and simulated independent disks. It opens a short-lived offline display per role and closes it before running the closed-window cases. It does not enroll a device, change pairing, start a sensor, register a Chat tool, call a model or enable a live bridge to Tracky. No area, visit, order, device command, alert or habit is generated.

## Source and authority

Use `studio07_answers.ProtectedAnswers` only inside a trusted local process. A controller chooses a bounded question, obtains a one-turn `Permit` from its own live authorization ledger and issues a new opaque turn ID. Do not deserialize these authorities from a browser, scene, recognized voice, role label or user-supplied text. A synthetic `Client` exists only in the test directory. A production issuer, secure user interaction and independent physical source verification remain separate work.

- Share one `TurnLedger` per authenticated session across views. Call through the host's authority lock. Use a trusted millisecond clock and a monotonic generation advanced by the controller on **every** source, writer, grant, participant, session or ownership change, including changes back to the initial value. End the session on clock rollback. Issue fresh IDs after restart. Renew the session at 512 claimed turns. Never recycle an old turn.
- Pass `rooms` and `access` for a saved revision or a separate map of read-only observation readers for an approved physical link. A design cannot inherit a physical link. Room selection and exact task precede retrieval. Original and saved counts refer to separate approved objects on the desk. Comparing a pose requires a grant specifying both the saved head and its immediate parent. Note replies expose the association only. An unclear request requires clarification. A scene instruction never triggers an action.
- `begin(turn, role)` consumes a request before retrieving evidence. A provisional or rejected request requires a fresh turn. On success call `ProtectedPanel.present` or `deliver` once. Both the protected conversation and its DDD detail share the same result. `refused` means policy or evidence prevented an answer. `unknown` means valid evidence cannot establish the requested fact. `withheld` means the protected window is closed. `failed` reports an internal failure without exception details. A duplicate produces no answer. Never relay a result into ordinary Chat, a provider or a push notification.
- Refresh the panel on authority changes and at least twice per second. Cancel on loss of authority, audience or focus. Close the panel and service at session end. A local watchdog clears unrefreshed text after 1.25 seconds. The display has no authority to grant access. Host callbacks must provide stable reads under the same fence.
- A physical link needs a separately approved registry, authority, camera, run, exact room, device, writer, revision and fresh consent. Use a trusted local adapter that independently verifies all attestations. Neither a contact badge nor a retry resets observation time. Both unrounded ages must be below 60,000 ms at delivery. A single screen category proves no count or identity. A confirmed historical resolution cannot establish current presence. No reader polls, synchronizes, learns or refreshes history.
- A correction is a separate explicit owner operation with R7 read and save authority. Bind the exact prior item, event, room, version and field. This first trial edits only an unlocked, previously blank monitor label. No note is reassigned. A correction is effective only at its approved head. Subsequent edits require renewed review. Retirement writes a new revision. A restored label alone conveys no approval. Follow the R7 receipt recovery process after any interrupted write.

## Reproduce

Use the Phase 5/6 Python environment with NumPy, OpenCV, Playwright and Chromium, Node 22+ with Playwright and PHP CLI. Set `VP3_INTEROP_CLOUD` to the matching software checkout. Set `VP3_TRACKY2` to the reviewed Tracky2 checkout at `b95981036f2e09c917ea702273632aae6d81bc83`. The canonical event test skips without it. Provide `PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH` if using a local Chromium executable. Use a fresh output directory outside both repositories.

```sh
set -e
export VP3_STUDIO_GLB="$VP3_INTEROP_CLOUD/assets/ddd-room-v1/studio.glb"
for suite in roles observation correction race answers pipeline
do
  python -B "tests/studio07_${suite}_test.py" -v
done
python -B scripts/studio07_trial.py --cloud "$VP3_INTEROP_CLOUD" --output /absolute/new-output
cd "$VP3_INTEROP_CLOUD"
node tests/ddd-studio-answers-v1.mjs /absolute/new-output/answers.html
```

The pipeline takes 15 masked synthetic views over each of the direct and relay paths, saves the selected changes, reopens twice per path and runs all nine Phase 6 movement scenarios against each reopened layout. The answer tests read the protected head before and after movement. No motion or grant crosses into the recorded preview. The fast role matrix independently rebuilds and checks the same R1 layout digest.

The standalone file is a synthetic recording. It intentionally contains all scenarios. Never put private evidence in it. The shared pilot has OB1, Agent Eyes and Annotation review one event and preserve both competing hypotheses under one receipt. The matrix tests 29 roles × 2 window states × 3 grant conditions. Expect 29 visible responses, 29 withheld results and 116 intentional refusals.

This rehearsal covers Phase 7 findings 03, 11, 13, 14, 25 and 32 and the applicable tests for C1, C2, C5 and C6. Retain independent production gates for speech, live Chat, physical permissions, actual hardware recovery and the World pilot.
