# Private HomeServer playback

The local **Music** link opens a dedicated player in its own tab. The signed-in HomeServer owner selects a personal VP3 or Stoneward purchase, the matching listener backup and its separate 43-character unlock secret. The listener identity comes from the authenticated backup. A file with a valid factory seal still needs its first claim. The player cannot issue a claim, enroll a connected player or change pairing.

## Release prerequisites

This development branch has no production signing material. Its Open button is disabled until an independently authorized release supplies both the 32-byte public root and the corresponding signed, historical Format 1.0 trust snapshot. The installed reader must pin these as `PINNED_ROOT` and `TRUST_SNAPSHOT` at build time in `app/owned_music_api_r7.py`. The owner interface accepts neither. Never ship the temporary fixture identity. No private signing key belongs in the reader.

For the first approved build, check the root fingerprint through an independent channel and validate the exact signed `.vp3t` bytes with `Trust(pinned_root, snapshot)`. For subsequent releases, run `Trust.release_upgrade(pinned_root, retained_snapshot, candidate)` against the highest previously accepted, independently protected snapshot. It verifies both signatures, generation, continuity of authority and retention of compromised keys. On failure keep the previous release and trust set. A root change needs its own independently approved installation.

The release process must retain the accepted snapshot, generation and fingerprint outside the reader and block installer downgrades. The comparison helper does not persist state or provide installer downgrade protection. This branch has no live trust update route.

Before shipping, validate a second reader against the same files, verify the Windows installer and native device output, and review the codecs and distribution notices. Unknown or compromised core authority stops opening. This build cannot resolve a compromised signer from independent pre-incident proof.

## Owner boundaries

- Opening a copy is temporary. Only encrypted media is staged and all inputs remain with the owner. Keep the original, listener backup and separate secret. All three together could allow another reader to play as the listener.
- The player contacts the local owner endpoint only. It emits no stream URL, audio download, listening report, agent message or catalog play. Output goes to a dedicated local PortAudio stream. A tab refresh reads the same playhead. Close and lock explicitly before changing listeners.
- The session keeps progress by listener, unit and occurrence until lock or shutdown. A fresh launch requires a new owner unlock. No automatic device grant is installed. The private player is separate from public playlists and preview tickets.
- The decoder validates frame positions, authenticated blocks and hashes. It uses raw MP3 packets, applies signed trim once and decodes forward from a valid earlier seek point. A missing speaker or ambiguous write requires an explicit position before resuming.
- Starting native turn or streaming microphone capture drains and pauses the owned output. Ending capture releases only that hold. Native WAV speech reduces music gain to one fifth while speech is active. A manual pause stays in effect. Browser and third-party audio routes still require physical device testing.
- The optional archive reader in `music_recovery_r7.OfflineKitReader` checks independently supplied reader and decoder pins, trust, listener and issued unit. It can replay authenticated correction history from an approved kit. Direct temporary opens suppress unsupported claims, including credits dependent on unresolved history. An isolated successful decode does not certify an independent backup or cold restart.

## Rehearsals

Run `python tests/owned_music_r7.py` with the repository dependencies. It creates fresh keys and local signal markers in memory. It tests signed personal copies, role and recipient failure, encrypted backup, corrections, corrupted assets, repeated occurrences, seeking, native interruptions, stale controls, restored media indexes and the authenticated API.

Run `python tests/owned_music_browser_r7.py` with Chromium installed for Playwright. This uses an isolated loopback port and a disposable identity. The test checks missing trust, explicit unlock, tab refresh, closing and zero external requests. Both rehearsals use simulated audio devices. The measured bytes are the input to the output adapter.

## Reader qualification

The reader now checks every MPEG packet through the decoder before enabling
a track. The pass is streaming and covers the first and last trimmed frames.
A bad recording disables every occurrence referencing it. Independently
verified extras can still open. The player checks image dimensions, PNG
chunk checksums, JPEG baseline markers, private comments and language tag
syntax. It distinguishes a rejected signed grant from a listener unlock
failure. None of those statuses activates a production trust root.

Run `python tests/owned_music_limits_r7.py` for the separate staging
rehearsal, also included in `scripts/check_r7_qualification.py`. Allow at
least 600 MiB free in the temporary directory. Each 64 MiB and 256 MiB
personal copy carries genuine signed, encrypted MPEG silence. The suite
interrupts a transfer one byte before completion, retries the original,
seeks into the second occurrence, checks the last sample, then confirms
that another open cannot replace the active session. It also refuses a
declared 256 MiB plus one byte before receiving media.

The paired VP3 source contains `tests/homeserver-vp3-cross-read-r7.py`.
Run that comparison separately against this exact source. It needs Linux
libmpg123 and both repositories. Its fixtures use temporary authorities and
cannot certify a deployed store, sale or physical playback device.
