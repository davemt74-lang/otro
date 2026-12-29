# Studio 01 private storage · Revision 5, Phase 2

This branch qualifies the controlled room against the R7 development writer. The entry point is a local Python service. There is no API route, production startup hook, continuous worker, device grant or default enrollment. Keep its development vault separate from the running HomeServer and earlier builds.

## Trust and retention

A trusted local owner controller holds a `RoomStore`. Supply a side-effect-free, current permission check on account, person, profile, site, room, device and the requested action. The host must independently verify consent. Open a short-lived local session with only the required subset of `room.read`, `room.save` and `room.delete`. An owner confirmation flag alone is insufficient. Pairing, connected phones, mirror, pose and scene grants confer no room access. Test device names model separate owner clients, without remote grants.

- Replacing a session for a device invalidates its predecessor. Call `close` or `reset` before identity changes. Use the R7 authority fence for durable withdrawal. Session expiry is at most 300 seconds. Recovery cannot reissue a session.
- The private record identifies owner, profile, person, site and room. A revision records its device. The one-based writer revision equals the zero-based layout index plus one. The manifest contains a bounded chain of complete layouts and optional plain text notes keyed to stable object IDs. Treat all text as inert when rendering. The asset is the checksum-pinned Studio 01 GLB. Neither an installed update nor a surviving thumbnail may replace that asset.
- Use a globally fresh operation ID for each decision. `save` accepts the base only at creation, and requires the unedited R0. Subsequent writes require the last confirmed head. A missing response requires `receipt` under current authority, followed only when needed by the exact original operation. A witness without readable current content cannot establish a successful read. No time window or reconnect wins a conflict.
- `review_state` supplies the approved layout digest, references and known authoring devices to the controlled review. `resolve` requires current read and save permission. It checks the selected values and persists the owner choices and displayed source metadata in one revision. Synthetic observations are claims for comparison, never authenticated room measurements.
- `delete` commits a tombstone. Offline saves cannot revive the same room. Only current, authorized content enters a fresh private checkpoint. Previous encrypted revisions and retained older kits may still exist. They cannot be activated against current deletion state. This is logical withdrawal. It does not promise secure erasure of storage media or old offline copies.

## Upload lifecycle

Use `RoomIngress` for the paired import. Provide a dedicated empty private root outside app data, deployment files and member storage. Pass all additional sync, workspace, media and backup roots in `excluded`. Stage only the canonical layout and, at creation, the pinned base. `begin` binds the original request and expiry. `put` validates length and SHA-256. `finish` rechecks the complete set, current parent and authority before committing. No network route or frame importer is involved.

The encrypted spool has its own SQLite ledger and logical free-space budget. File transfer and verification do not take the R7 write slot. The final guarded commit follows the ordinary R7 witness protocol. `cancel` retires only an exact enrollment. Run `sweep` after restart with current authority established, on expiry and on revocation. Retry cleanup after storage faults. Quarantined recovery work stays held until reconciled using an authorized original. Do not start work merely because an old stage exists.

A pending result requires preserving the original. A confirmed local result says `saved_locally`. Rehearsals say `rehearsal_verified`. Call `coverage` using trusted UTC seconds for the last verified checkpoint and whether it includes the latest room. Age over five minutes is overdue. A backward clock or missing proof gives unknown age. No claim of independent protection or zero data loss is made.

## Bounds and recovery

The supported draft uses one exact base and up to 64 layout revisions within a 1 MiB room manifest. A full chain refuses another edit and preserves the confirmed copy. The ingress layout limit is 32 KiB. R7 permits 64 files and 48 MiB of file data per operation. The spool's larger test envelope permits 256 parts and 256 MiB. Verifying an 80 × 2 MiB input batch cannot turn it into a supported save. Do not split it into unrelated private saves. The separate private checkpoint and general ZIP limits remain unchanged.

Recovery rehearsals require the surviving independent authority and key, matching authenticated owner kit and checkpoint, current local permission and a clean approved replacement. Old, incomplete or contradictory points stay restricted. The private checkpoint includes the exact asset and complete bounded edit history in the current record. Ordinary ZIP backups, scene histories and sync are outside this recovery chain. Actual physical independence, complete authority loss, off-site durability, Windows power loss and live update migration remain unqualified.

## Reproduce

With the R7 test dependencies, Python 3.12 and Node 22.13 or newer, run from the HomeServer checkout.

```sh
python -B scripts/check_room_r7.py --cloud /path/to/software
python -B scripts/check_r7_recovery.py
```

The paired checkout is `davemt74-lang/software` on `codex/ddd-studio01-phase2-r5`. The paired gate requires the pinned Cloud asset and modules. It runs the real preparation and conflict logic in Node and the private writer in Python. Samples and owner approvals are synthetic. The capacity tests use real small ZIPs, simulated large byte streams and reused buffers for boundary checks. They do not benchmark a multi-gigabyte restore.

The optional standalone Tracky2 probe uses a clean checkout at `b95981036f2e09c917ea702273632aae6d81bc83`. Set `VP3_TRACKY2` to its root and `VP3_INTEROP_CLOUD` to the Cloud checkout, then run `python -B tests/room_tracky2_r7.py`. Its offline controls use synthetic values in memory. Never project private data into a recognized history, resource, report or diagnostic field.
