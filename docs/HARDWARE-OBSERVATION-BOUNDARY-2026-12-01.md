# Native hardware observation boundary audit

The independent starter-SDK audit also examined the existing HomeServer
`vp3-hw-v1` controller, which is separate from both local bench protocols.

Reproduction: a privacy-switch state with `physical_disconnect: "false"`,
`engaged: true` and `microphone_powered: false` was normalized as a positive
physical-disconnect observation. The same truthiness defect existed in the
driver-facing `report_hardware_state` hook. Missing declared privacy state
could also leave a microphone marked ready. Duplicate JSON keys and non-JSON
NaN/Infinity constants were accepted by the actual serial reader.

Both entry points now require real booleans. Unknown microphone power remains
`None`; a ready privacy switch requires its current position. A declared switch
with missing/unavailable state blocks microphone readiness. Invalid frames are
validated before applying any component observation. The reader rejects
duplicate keys, non-JSON constants and malformed/over-deep JSON; its existing
disconnect path clears reported hardware. The separate local bench protocols
and command authority are preserved.

Evidence: 56 negative subcases failed before the typed/wire fix; two further
regressions reproduced missing privacy-state readiness. The repaired suite is
`python tests/hardware_observation_boundary.py`. Retained native v0.10/v0.20,
hardware experience v1.3, Ambient Agent v0.50, Section 15 command-authority and
device-audio suites pass locally. The test is included in the existing PR Core
gate. Final-revision hosted checks are required before merge.

These are defensive local observations, not authenticated purchased-kit identity
or independent physical attestation. No physical switch, microphone, kit, media
capture, production enrollment or live database was exercised. Full production
readiness remains governed by the canonical Cloud connected-devices audit.
