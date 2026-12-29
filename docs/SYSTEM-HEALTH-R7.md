# System Health on the local HomeServer

Open **Setup & Diagnostics → System Health** from the local owner session.
Quick Check reads the current observation. It cannot start a backup, repair,
restore, enrollment, disk scan, camera, microphone or pairing operation.
Opening a Cloud connection panel never requests this report.

## Reading the results

- The Windows service starts one passive observer after the normal restore
  and startup gates pass. It checks roughly every five seconds while running,
  including with Chat closed. A read cannot renew an observation. The panel
  clears it on loss of authorization, missing evidence, clock disagreement,
  hidden pages or expiry (at most 15 seconds). A pending restore takes priority.
- Windows reports CPU, available RAM, remaining system commit and available
  space on the data volume. CPU needs two measurements. R2 media thresholds
  do not determine whether a restore fits. Temperature is not measured.
  The last drive check is a five-minute historical summary from the owner's
  existing Protect my data inspection. No inventory scan runs on a timer.
- Matching drive metadata counts members whose identity, cursor and latest
  receipt agree with the witness. It does not verify every attachment or
  prove power-loss durability. A missing member does not erase a previously
  confirmed receipt. Only the existing writer decides whether a new save can
  be confirmed. Pending counts cover recorded intents and held changes.
  Keep unsent edits and pending source files.
- The age of the recoverable source is separate from the time of verification.
  A current owner checkpoint worker must attest to the same authority and
  coverage. Warn at 240 seconds and flag overdue above 300. A missing worker,
  inconsistent evidence or uncertain clock leaves coverage unknown.
  An independent backup and an isolated read cannot establish a full restore.
- The zero-loss objective applies only to confirmed protected changes in the
  eligible private store under a single enrolled data-drive failure. Local
  saves, pending input, open recordings and unrelated databases are excluded.
  The panel never certifies zero loss. System drive, whole PC, and site loss
  require separate evidence. See [Protected writes](PROTECTED-WRITES-R7.md).

The owner-only report contains no storage paths, device or operation
identifiers, keys, records, speech, delivery tickets or incident history.
The worker keeps a single process-local observation. Invalidation uses
filesystem identity and change marks plus both clocks. A journal, an
unreadable store, oversized witness metadata (8 MiB observation budget) or
a busy writer can temporarily suppress a result. No diagnostic path repairs
or replaces these files. The next normal sample may restore visibility.

## Checks before rollout

Use disposable profiles. Run the following from this repository with the
Cloud development checkout selected in VP3_CLOUD_SOURCE, PHP with SQLite
on PATH, the Python requirements and Playwright Chromium available.

    python -B scripts/check_r7_recovery.py
    python -B scripts/check_r7_qualification.py
    node tests/protection_ui_r7.mjs

The synthetic crash tests leave real SQLite journals and compare every
database file before and after observation. Use the existing independent
receipt verifier on approved disposable hardware for the separate physical
qualification. Do not remove a drive on a user's operating system.

No schema change, backup activation or pairing migration is required.
Rollback uses the prior matched program and UI assets. Keep the existing
protected stores, owner keys and connection data intact.

## Connected phone check

Open **Setup & Diagnostics → System Health** in the HomeServer owner browser.
On your connected owner phone open **Phone settings → Connection health → Test
camera & microphone**. Keep both screens visible on the same local network.
An active VP3 HTTPS connection to vp3.me and a fresh owner phone are required.
A guest phone, active call, stale device, unsupported transport or unavailable
storage report can prevent this test. Do not reset pairing to troubleshoot it.

1. Choose **Find phones**, the phone, and rear camera, front camera, microphone or both.
   Select **Request test**. This PC never opens a camera or microphone.
2. Enter the displayed test key on the phone within three minutes. Review
   the six-character HomeServer suffix, requested inputs and deadline.
3. Preview the selected lens or test the mic. Sound also needs a separate
   **Include microphone** choice. **Share for test** starts a direct WebRTC
   check lasting at most 60 seconds. Speak briefly, then pause. No audio plays.
4. Check picture and sound independently. A received picture needs decoded
   frames and advancing presentation. Sound needs new decoded samples, fresh
   packets and a measurable signal. Silence and clipping are called out.
   The figures cover the most recent measurement interval. A lost connection,
   hidden page or changed authority ends the check. Stop either input on the
   phone or stop the session at either end. An unconfirmed release stays
   unconfirmed. Start a fresh request to retry.

The DDD and Chat links open a static guide on the local PC. A separate click
opens the same protected owner screen so the strict owner cookie stays scoped
to local navigation. No login token is placed in a link. Opening the guide
does not open a session or send a probe. Cloud has no access to this screen.
The local service reads the current protected storage observation and
existing device identity before and after each signal exchange. Pending
work, an active repair, missing copies or known low resources prevent a run.
No changes to copy membership, restore control, grants or pairing are made.

The test key is generated locally and authenticates the session descriptions
with AES-GCM before the browser negotiates DTLS-SRTP. The endpoints must
trust the software delivering the browser code. Cloud routes ciphertext and
can see session metadata. Only a direct route is supported. Do not infer
remote network coverage, A/V synchronization, room echo, audible output or
physical durability from this check. No phone checks run in the background.
The media indicators disappear when authorization expires.

For an isolated cross-project run, set VP3_CLOUD_SOURCE to the matching
reviewed Cloud checkout. Use Python with project dependencies, Playwright
Chromium, PHP with SQLite and Node. Run `python -B tests/phone_joint_r7.py`
on a disposable development host. The test uses a virtual microphone and
camera, fake lens settings, two browser contexts, local PHP workers and a
simulated bridge heartbeat. It checks the byte identity of both transport
scripts, both stop directions, pending recovery, protected files and Chat.
The loopback harness grants fake Chromium media permission for ICE discovery.
The receiver's document policy still denies both inputs. The harness rejects
any attempt to use getUserMedia there. Physical Windows and iPhone tests remain open.
