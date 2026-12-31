# HomeServer R7 | Phase 2 development build

The Phase 1 snapshots are preserved at `codex/homeserver-r7-phase1-frozen` in both repositories. Phase 2 continues on `codex/homeserver-r7-phase1`. Use the matching VP3 Cloud implementation for workspace transfers. No account, device or pairing change is required.

## Storage and recovery

| Location | Meaning and limits |
| --- | --- |
| Main Feed private draft | Owner-selected tab memory only. Closing, refreshing or crashing can lose a pending draft. No model, remote delivery, dictation or tool execution. |
| Pose Studio | Per-owner and agent drafts with an optional profile. Unscoped legacy JSON stays in place. Exclusive lock and readback are required for new browser saves. |
| HomeServer data directory under `private-r7/authority` and `private-r7/records` | Independently encrypted local ledger and complete records. Outside the legacy database, app store and replaceable app-data directories. The owner API accepts text turns, original pose JSON and accepted fit references. Standard local durability only. |
| `security/private-storage-r7.key` | Owner-only data key protected by Windows DPAPI on Windows. Never regenerate on a failed unlock. Legacy restore carries no key or private ledger. |
| Independent history volume and separate owner kit | Authenticated full points for the private ledger. The stopped-installation adapter separately supports approved database fields, knowledge links, approved app files and governed recordings. Keep a dedicated history per projection. Never install a recovered projection over a live writer. |
| Governed recordings | Preserve closed, explicitly approved segments only. Enforce the original deadline, seven-day maximum, 25 clips and 256 MiB. Expired records remain ineligible even from old points. |
| `private-r7/purchases` | Opaque, separately encrypted archive with its own kit and current reader approval. Requires a filesystem that supports atomic hard links. Generic history and media jobs cannot open it. Real playback integration belongs to the player phase. |

The local-only owner endpoint is `POST /api/v1/control/private-storage`. Require loopback, same origin, the existing local owner session, JSON and `X-VP3-Local: storage-r7`. Initialization is explicit. Use the same operation ID, profile, content, prior revision and generation on retry. A conflict or pending response means keep the source. See `tests/private_owner_r7.py` for executable synthetic examples. There is no remote endpoint for granting trust, changing storage paths, transferring old history or activating a restore.

Protected and Maximum require independently qualified devices, complete durable receipts and exclusive authority. Multi-member and site-loss scenarios run exclusively in disposable rehearsals. No real setup is certified by the software drills. A receipt for one local commit is independent of the last recoverable backup time.

## Owner-operated private record history

From the source checkout with its pinned runtime, run `python scripts/private_checkpoints_r7.py ACTION HISTORY_DIRECTORY KIT_DIRECTORY` from the local owner's terminal. Use absolute paths to dedicated directories on separate volumes from each other and the live store. Keep the kit independently of the machine. Preserve a separate random 32-byte recovery key in a secure owner-held location. Enter its 64 hex characters only at the hidden prompt. A paired device cannot unlock this history.

1. After the local store exists, use `initialize` once with two empty directories. It estimates capacity for the full-point tiers, writes the first encrypted point and verifies an isolated read using the new kit.
2. Use `watch` to run a foreground checkpoint loop every four minutes, including quiet periods. It runs only while the process stays open. Use `once` for a single checkpoint. Failure stops the loop and preserves the sources. No automatic service, scheduled task, remote upload or new credential is installed.
3. Use `status` to verify recoverability and see the actual age, missed intervals, unavailable points and last verified read. The clock must be trustworthy. A late copy cannot hide a missed window. The local save API has no access to the independently held kit and reports backup age as unknown.
4. On a clean machine, `verify` reopens the selected point in isolation and reports the readable member count. Keep both kit files if interrupted. The verified catalog selects the appropriate kit. Preserve every copy on a conflict or missing key. No command installs records, promotes a writer or restores a grant.

Limits include 48 MiB of linked bytes per private operation, 10,000 ledger records, 20,000 operation receipts including cancellations, 512 MiB per full history projection, and 256 MiB per opaque purchase plus approved companions. Capacity exhaustion stops the affected operation. The newest full point must verify before older points can be consolidated. Retain five-minute buckets for 24 hours, hourly for seven days, daily for 30 days, weekly for 12 weeks and monthly for 12 months. Eligibility on recovery follows current deletions and original expiry. No secure erasure of every historic ciphertext is implied.

## Regression and rollout

Run `python scripts/check_r7_recovery.py` against a fixed build. The Phase 1 supervisor stops after a crash if the build identity changes. Also run `tests/packaged_restore_r7.py` with the disposable executable. Coordinate both peers for the explicit 16-dataset catalog and protected multipart protocol. Older single-packet uploads can initialize an empty replica or retry an exact duplicate. Unknown revisions, older unapproved caches and unsafe replacements stop for review. Do not wipe previous copies.

The cutover drill transfers synthetic records only. Browser-to-home delivery needs the later trusted transport. The suite does not emulate an actual power interruption, physical disk controller, independent site or licensed audio decoder. Do not advertise single-drive zero loss before qualification.

For the later opt-in two-drive writer and its qualification limits, see [Protected private writes](PROTECTED-WRITES-R7.md).
