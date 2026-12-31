# Private HomeServer playback

The local **Music** link opens a dedicated player in its own tab. The signed-in HomeServer owner selects a personal VP3 or Stoneward purchase, the matching listener backup and its separate 43-character unlock secret. The listener identity comes from the authenticated backup. A file with a valid factory seal still needs its first claim. The player cannot issue a claim, enroll a connected player or change pairing.

## Private integration builds

A normal checkout has no publisher authority and refuses to open an album.
To rehearse, use a clean staging copy outside the checkout. In the reviewed
source tree run the following command before building the staged application.

```sh
python tools/owned_music_release_r7.py STAGE --authority VP3_PUBLIC VP3_ROOT_SHA256 --authority STONEWARD_PUBLIC STONEWARD_ROOT_SHA256
```

Each approved authority directory supplies a 32-byte public `root` and a
signed `snapshot.vp3t`. Check each SHA-256 digest through an independent
channel. If both storefronts share one issuer, pin it once. The tool checks
signatures, required roles, uniqueness and the target API. It creates only
`STAGE/app/owned_music_pins_r7.py`. The generated module contains public
records for this QA build. No customer, signing key or sales configuration
belongs in this stage. Never promote a fixture authority to production.

The reader accepts no runtime root. On open it verifies the installed floor
and the newest local statement for the distributor. It rejects rollbacks,
conflicting generations and dropped or reassigned keys. An explicit valid
public update persists even when the selected copy still needs incident
proof. The newest trust state governs recording claims in every case.
A revoked core signer requires a root-signed incident statement referring
to the newest record and independent proof covering the full personal file,
including the grant, under its previous signed snapshot before the cutoff.
A new owner still needs their listener backup and secret. An older file
date, signed album timestamp or new envelope cannot replace this proof.

The local owner form accepts the original and newest signed records, incident
statement, independent receipt, and up to 64 sealed `.vp3u` correction files.
Each correction file is limited to 1 MiB and the set to 16 MiB. An optional
`X-VP3-Records` header gives the comma-separated byte lengths in that order,
using zero for absent fields among the first four. The binary request places
those bytes immediately after the backup and before the album. Existing
clients may omit the header. Record URLs and paths are never accepted.

The local SQLite history in `security/music-history-r7` stores signed trust
and, per exact encrypted copy, protected corrections and incident evidence.
Windows protects these entries with user-scoped DPAPI. Other platforms
use local file permissions. The reader checks signatures again after restart.
It stores no unlock secret, listener key, plaintext credit or playable album.
Keep backups and the newest signed records separately. A fresh profile
cannot discover changes by itself. Restoring or deleting the entire private
profile can also roll back local knowledge. Installer downgrade controls,
production trust approval and physical Windows acceptance remain release
requirements. This build neither issues ownership nor enables sales.

### Cross-store rehearsal

From the VP3 checkout, create an empty temporary directory `QA` and run
`node tests/vp3m-updates.mjs STONEWARD --export-owner-qa QA`. Then run
`python tests/owned_music_history_r7.py QA --browser` from this checkout,
using absolute paths. Use only synthetic test inputs. The harness stages
the test roots, starts real owner HTTP routes, checks both signed histories,
restarts with fresh processes, and plays through the mobile layout with a
simulated output. The test does not exercise a Windows installer or real
speakers. No test root remains in the application source.

## Owner boundaries

- Opening a copy is temporary. Only encrypted media is staged and all inputs remain with the owner. Keep the original, listener backup and separate secret. All three together could allow another reader to play as the listener.
- The player contacts the local owner endpoint only. It emits no stream URL, audio download, listening report, agent message or catalog play. Output goes to a dedicated local PortAudio stream. A tab refresh reads the same playhead. Close and lock explicitly before changing listeners.
- The session keeps progress by listener, unit and occurrence until lock or shutdown. A fresh launch requires a new owner unlock. No automatic device grant is installed. The private player is separate from public playlists and preview tickets.
- The decoder validates frame positions, authenticated blocks and hashes. It uses raw MP3 packets, applies signed trim once and decodes forward from a valid earlier seek point. A missing speaker or ambiguous write requires an explicit position before resuming.
- Play resolves the selected speaker before decoding. The player checks the endpoint again at open and before each frame. If the device disappears, becomes ambiguous or changes, the player stops queued audio and revokes the controller. Choose a position locally, check the output, then press Play. A fixed device stays selected when only the system default changes. Physical rerouting that the audio driver does not report still requires hardware qualification.
- Starting native turn or streaming microphone capture drains and pauses the owned output. Ending capture releases only that hold. Native WAV speech reduces music gain to one fifth while speech is active. A manual pause stays in effect. Browser and third-party audio routes still require physical device testing.
- The optional archive reader in `music_recovery_r7.OfflineKitReader` checks independently supplied reader and decoder pins, trust, listener and issued unit. It can replay authenticated correction history from an approved kit. Direct temporary opens suppress unsupported claims, including credits dependent on unresolved history. An isolated successful decode does not certify an independent backup or cold restart.

## Local SDK controls

Start the album on the selected PC output. Expand **Local SDK controller** and choose **Allow controls**. The separate panel can play, pause, skip and restart the current track. Use **Disconnect controls**, collapse the panel or hide the page to withdraw approval. Local playback and purchases survive disconnect and expiry. **Close & lock** releases the temporary album, playhead and controls. This operation leaves the original files with the owner. It supplies no evidence of physical erasure for resale.

The R7 implementation leaves existing pairing and `vp3.device.v1` unchanged. The trusted local shell makes authenticated, same-origin requests to the loopback endpoint `/api/v1/control/owned-music-r7`. The owner can inspect `capabilities` before opening. The protected `/open` route accepts encrypted copies up to 256 MiB with the matching separate recovery inputs. It stages encrypted media temporarily and keeps unlock material in memory. A verified VP3M 1.1 album can play its supported MP3 occurrences. For optional video the reader authenticates the blocks and displays the signed description and transcript. Use a compatible standalone reader for video playback.

Only the owner shell can approve a single session for a playing source with a working output. The sandboxed panel offers a dedicated MessagePort. The shell checks its exact frame, opaque origin and one-time handshake. The panel receives only the session ID, supported actions, command acknowledgments and whether playback is active. It has no access to the owner page, cookie, listener ticket, file, evidence or network API. The same shell bridges the port to `/transport`. Session IDs alone grant no access to that route.

The `vp3.music.control.v1` wire format uses UTF-8 JSON text up to 16 KiB. Request a supported format and declare required features before approval. Unknown dependencies block approval. Optional declarations can be ignored. Each command contains exactly `v`, `session`, `seq` and `action` plus the required argument below. The session is 32 lowercase hex digits. The sequence starts at 1 and advances by one per accepted command.

| Action | Argument |
| --- | --- |
| `play`, `pause`, `status` | None |
| `previous`, `next` | None. Stops at album boundaries. |
| `seek` | `ms` as an integer offset within the selected occurrence |
| `select` | `index` as a zero-based occurrence number |

The reply contains `v`, `seq` and `playing`. Use one in-flight command. Reapprove after a disconnect or ambiguous failure. A session expires after 60 seconds without an accepted message and always ends within one hour on the monotonic clock. Closing the album, a microphone hold or output failure also withdraws authority. A changed or uncertain output requires a fresh local position choice. These checks apply only to the temporary control channel. Offline playback has no renewal interval.

## Rehearsals

Run `python tests/owned_music_r7.py` with the repository dependencies. It creates fresh keys and local signal markers in memory. It tests signed personal copies, role and recipient failure, encrypted backup, corrections, corrupted assets, repeated occurrences, seeking, native interruptions, stale controls, restored media indexes and the authenticated API.

Run `python tests/owned_music_browser_r7.py` with Chromium installed for Playwright. This uses an isolated loopback port and a disposable identity. The test checks missing trust, explicit unlock, tab refresh, closing and zero external requests. Both rehearsals use simulated audio devices. The measured bytes are the input to the output adapter.

To check the same SDK client as the storefront, render `php assets/vp3-player/controller.php > controller.html` in either trusted web checkout. Pass the generated path to `python tests/owned_music_browser_r7.py --panel /path/to/controller.html`. This uses the client HTML inside the R7 sandbox and a disposable local server. It exercises the wire contract independently of the web server deployment.

For the independent storefront test, generate the synthetic QA editions in a VP3 checkout with `node tests/vp3-player-fixture.mjs QA marker.mp3 --recovery --edition` using the audio suite's 312-second marker. Run `python tests/owned_music_pair_r7.py /path/to/QA` here. It uses one test listener across the VP3 and Stoneward editions, blocks network connections, checks the unclaimed and later-key cases, decodes all A–B–A occurrences after control expiry and opens the original files on a fresh player. Temporary QA trust is confined to this test.

Run `python tests/owned_music_sustained_r7.py 20` for a short timing screen. The full run takes `900` seconds. A failed timing run blocks qualification even when every sample matches. Both use a simulated sink. Physical output, firmware rollback, power loss, a second OS user, real device reset and independent erasure checks still need separate hardware evidence.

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
