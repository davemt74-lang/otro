# Revision 7 desktop qualification

H1 inspects files outside the launcher. It never installs, runs or fetches a model. The controlled core updater independently verifies the installed Windows architecture, managed browser and media files before extracting an approved update. An unsupported platform stops the update. A changed runtime requires the approved full installer. The package fingerprints remain necessary even when version labels match.

Run from the HomeServer source directory with bytecode writes disabled.

```sh
python -B scripts/check_vision_dependencies.py
python -B scripts/check_vision_dependencies.py --option pose --root ../software/assets/mediapipe
```

The first command reports every option and missing pin. With a staging root the command exits nonzero for incomplete or changed files. Treat the root as a local, offline copy. Each file path is relative to that directory. Staged verification says nothing about installed size, CPU execution, camera permission, identity quality or eligibility to ship.

| Option | Evidence and limits |
| --- | --- |
| MediaPipe Pose | Tasks Vision 0.10.14, both WASM implementations, float16 model v1, license and notice match the [Cloud asset set](https://github.com/davemt74-lang/software/tree/789f8521b02fcb1fcca13acf19d0fd134755f291/assets/mediapipe). |
| Face and hands | Exact pinned Google generations and SHA-256 match the [face](https://huggingface.co/litert-community/MediaPipe-FaceLandmarker) and [hand](https://huggingface.co/litert-community/MediaPipe-HandLandmarker-Full) model cards. Require NOTICE-MOTION-R7.txt and the same runtime as pose. File preflight alone does not qualify inference. |
| GNM core | [google-gnm 3.0.0](https://github.com/google/GNM/blob/69a73d4e70c0daacdb2af9e71cc8e52260868781/pyproject.toml) and its license are pinned separately from v4.0 weights. The local wheel is a build target with no certified bytes yet. |
| Models | Each Google repository revision, path, length and hash comes from its revision-specific file inventory and checksums. Model hashes were compared to LFS metadata. JSON sidecars were checked against the published hashes. Weight bytes have not been exercised locally. |
| Expression and fitting | Both Head bases and the learned mapper with metadata are required for bidirectional conversion. Large landmarks and the head regressor are required together for likeness. The small landmark model is a separate check. Multi-frame CPU JAX qualification remains independent. |

## Reproducing the candidate wheel inventory

Use the frozen Google project dependencies with uv 0.13.15, PyPI and the following resolver options. Run once with the base dependencies, once adding ai-edge-litert and once with the full predict extra.

```sh
uv pip compile --only-binary :all: --no-header --format pylock.toml --python-platform x86_64-pc-windows-msvc --python-version 3.12.16 --no-python-downloads --exclude-newer 2026-12-28 dependencies.in
```

The shared set has 128 wheels. The LiteRT difference adds two and the prediction difference adds another 19. The lock records the first compatible wheel for each project, its origin, size, published SHA-256 and declared license from distribution metadata or the bundled license. Inspect each license bundle and native dependency before approval. No dependency is added to the HomeServer environment or to hosted app ZIPs. CPython 3.12.16 is a separate prospective worker runtime.

Change manifest hashes in the checker only after reviewing the source revisions, all option memberships, exact file identities and licenses. H5 still requires a bounded worker interface, measured extraction and rollback space, and an offline synthetic CPU run with empty user caches per option. GPU availability is never a prerequisite.

## Phase 5 local owner installation

The H1 audit command above continues to describe the original full research environment. The owner installer uses a separate CPU-only subset. It never installs the unbuilt wheel. It pins the original source ZIP at revision 69a73d4e70c0daacdb2af9e71cc8e52260868781, retains the project's license and extracts only production Python modules. The Windows Python archive and individual wheels are read from the reviewed locks. Native notices are retained. Notebook servers, arbitrary setup hooks, system Python, GPU rendering and video conversion are outside this worker.

In HomeServer open Local Apps and select a package under Google GNM. The displayed free space includes downloads, expansion, temporary storage and a recovery reserve. The previous installation already occupies its own space. All files are verified before the isolated CPU sample. A fresh installation rechecks the tree after that sample. The worker runs offline, has no camera or microphone action and accepts one bounded command over stdin. The Python audit hook reduces incidental network and filesystem I/O. It cannot contain a malicious native library.

Only the owner can approve a proposed local wireframe. The source photo is used in memory. Review expires after ten minutes or loss of the owner session. An accepted result stays separate from replaceable model files. This is a local save and has no independent backup claim. The saved HTTPS owner panel reports installation state only. It never includes fit contents, identity vectors or images.

The local panel shows bytes received separately from bytes in verified archives. It then shows the file and CPU checks. Personal likeness uses a synthetic head to exercise both large models. Ten ordered checkpoints track completion of the synthetic image, detector, five face checks, landmark verification, regressor and identity prediction. Each completed step allows up to 180 seconds for the next step. The whole CPU run stops at ten minutes, even if steps keep completing. Other operations, including private photo fits, keep the 180-second worker limit. The two-hour installation deadline includes downloads. Cancel and recovery can stop a worker at any stage. A stalled network read has a 30-second socket timeout.

The previous selection and saved fits survive a failed check. An interrupted action does not retry itself. Use **Check status** to reconnect after a missed response. Select **Retry download** to start a fresh request in a new directory. Replaying an old request only returns the receipt. Unrecognized files and changed previous versions are preserved for review. Remove unpublishes the selected package and only cleans a matching managed tree.

Run `python -B tests/gnm_r7.py` for simulated delays, ordered checkpoint checks, actual child process interruption and rollback. Run `node tests/gnm_install_ui_r7.mjs` with Playwright Chromium to check local progress and manual recovery at phone and desktop widths.

The Windows workflow exercises avatar installation, corruption, repair and expression preview on disposable profiles. The optional [verify-likeness] commit marker adds the large synthetic CPU run. Advanced refinement remains unavailable pending a qualified JAX environment. Keep the stock DDD rig and manual controls available.
