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
