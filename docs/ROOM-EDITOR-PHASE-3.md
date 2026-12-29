# Studio 01 · R5 Phase 3 local editor

Use the matching `codex/ddd-studio01-phase3-r5` branches of VP3 Cloud and HomeServer. DDD in Cloud opens a memory-only preview. This development launcher opens the same editor inside a separate offline Chromium context, with permission to read and save a single Studio 01 copy for five minutes. It creates no HTTP endpoint, production account, pairing or background worker.

## Launch a private test copy

Use the HomeServer Python environment with the dependencies in `requirements.txt` and Playwright Chromium installed. In an interactive terminal in the HomeServer checkout, run the following PowerShell commands. The VP3 source directory is shown as a sibling named `software`. The vault must be a new, local, private path outside the source trees, web roots and synced folders.

```powershell
$cloud = (Resolve-Path ..\software).Path
$vault = Join-Path $env:LOCALAPPDATA 'VP3-Studio01-Dev'
python -B scripts/studio01_editor.py --cloud $cloud --vault $vault --create
```

Confirm the location, type `OPEN`, and enter a unique passphrase of at least 12 characters twice. Keep it privately. The passphrase derives the key for the separate R7 local store. There is no password reset or automatic backup. Keep the vault at its original path. The R7 witness tracks storage identity, so copying or renaming a folder is not a recovery procedure.

1. Click **Create copy** to save the original R0. An edit made before this step stays in the draft.
2. In **Arrange**, select **Work desk** and press the right arrow once at **20 cm**. The right monitor’s X should read **0.822 m**. Try **Undo** and **Redo**.
3. Click **Save changes**. Wait for **R1 · Saved locally**. Check the backup status separately under **Files**. A local receipt alone gives no assurance of recovery after drive loss.
4. Close the window and run the command again without `--create`. Check the monitor position and **Files**. **Revert last save** requires confirmation and writes R2. **Reload saved** discards the current draft after confirmation.
5. Use **Details** to apply a name or note, confirm desk support or lock a position. Use **Zones** to name a floor region. Apply or discard input before switching panels. Save the draft to persist those fields. A conflicting save requires one decision per field. All movements remain subject to clearance checks.

```powershell
python -B scripts/studio01_editor.py --cloud $cloud --vault $vault
```

The window warns in the final minute and closes when authorization expires or is revoked. Unsaved changes are lost. There is no autosave. Owner actions do not start monitoring, change a physical location, approve skills or publish to World.

## Receipts and recovery

- **Save unconfirmed** means leave the window open and choose **Check receipt**. The editor checks for the original receipt before retrying the identical request. Repeating a confirmed operation cannot create a second revision.
- If that window was lost before confirmation, reopen the vault. When the terminal detects the exact interrupted operation, press Enter to leave it untouched. Use `DISCARD` only when the original window and its retry are lost. This retires the unpublished request. Reapply the unsaved edits to the last confirmed version. Another room, a staged import, a deletion, an older untagged request or a changed authority cannot be cleared this way.
- If the vault, key or member is unavailable, keep the original and stop. Never recreate a store at that location. See [Phase 2 recovery requirements](ROOM-STORAGE-PHASE-2.md). Recovery tests use an independently prepared owner kit and verified checkpoint on disposable storage. This local launcher does not create either.
- Retain the matching source pair. A Phase 2-only reader cannot validate the new edit journal. Keep that vault on the matching editor while reviewing a rollback. Do not roll back both R7 services while models have outstanding selected requests.

## Files and privacy

Export is off by default. To allow geometry files for one session, add `--export-dir` with an existing, private, absolute directory separate from the vault and both repositories. Type `EXPORT` as well as `OPEN`. Choose **Files → Export room GLB** and wait for confirmation in the terminal before closing. Exports are unencrypted. An export contains room geometry and materials and omits private labels, notes, zones, actor, images and approvals. It cannot restore the revision history.

Only the reviewed Studio 01 assets are served, after exact SHA-256 checks. Use a fresh matching checkout if an asset has changed. Keep LF endings on pinned files. Arbitrary GLBs, real camera surveys, remote private access and the ordinary sync path are outside this test. The room is bounded to 21 known objects, 16 zones, 64 steps per save, 64 revisions including R0 and a 1 MiB manifest. Limits can be reached earlier by larger documents. Refused writes retain the previous revision.

## Reproduce the checks

Use Node 22 or later, the DDD Playwright setup and a Chromium build with software WebGL support. To include the standalone Tracky2 probe, set `VP3_TRACKY2` to a clean checkout at `b95981036f2e09c917ea702273632aae6d81bc83`. The suite uses disposable storage, synthetic approvals and no physical device.

```powershell
python -B scripts/check_room_editor_r7.py --cloud $cloud
```
