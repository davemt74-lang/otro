# Section 11: native evidence for private Cloud/HomeServer release plans

Cloud software PR #1061 supplies the prerequisite private full-Cloud release
receipt. This companion builds no alternative updater, hosting engine or ZIP
producer. The user's Cloud plan remains private; only the existing official
public native product release gains bounded optional protocol/source evidence.
No live VP3 deployment or user account reconfiguration is performed here.

The existing HomeServer.spec bundles committed VP3_LINKED_RELEASE.json and an
optional generated VP3_RELEASE_IDENTITY.json. The established Windows workflow
prepares exact clean checkout commit/tree and canonical policy identity before
building its existing portable executable. Manual/legacy builds without the
identity remain operational and report unverified release identity.

After all existing binary, installer and browser acceptance, the workflow adds
source/tree, compiled identity, protocol contract and actual portable binary
SHA-256 evidence to the same RELEASE.json. The existing merged-main exact-tree
certification can reuse the successful PR binary: compiled commit and release
commit remain distinct and source-tree equality is mandatory. Artifact files
also retain both JSON sidecars. This is source/binary evidence, not an invented
Authenticode/signature certificate. Existing signature acceptance remains native.

The existing pairing and each authenticated HTTPS poll report the bounded actual
runtime identity. Frozen execution differs from source/development; native schema
is read from the existing database in SQLite read-only mode without creation or
migration. Missing/busy/invalid schema or identity cannot break ordinary pairing.
No user tokens, private paths, credentials, Git reads, provider calls or model
requests enter this report. A paired report is not remote attestation or runtime
health proof. Cloud matches it to published native binary/contract evidence before
using it to review an intermediate upgrade order.

Optional RELEASE.json upload in the existing Cloud native publisher must match
its actual portable EXE hash. Only closed public product evidence is retained;
legacy uploads do not acquire coordination authority. The coordinator approves
ordered handoffs to existing Hosting and native updater controls; it never
executes updates, backups, migrations or rollbacks. Native database rollback and
installation target authority remain separate.

| Software-verifiable item | Current score | Evidence / remaining gate |
| --- | --- | --- |
| Strict protocols and bounded source identity | 10/10 service | 24 native identity/read-only schema cases |
| Committed source, binary digest and exact-tree reuse | 10/10 service | 14 real Git/distribution cases, canonical Windows line endings, dirty source and tamper rejection |
| Existing authenticated transport continuity | 10/10 isolated boundary | 6 actual exchange cases and retained pairing/session/reconnect regressions |
| Compiled executable across restart | 7/10 pending | Existing Windows restart journey now requires actual embedded source/protocol/binary/schema equality before and after restart; hosted run is blocking |
| Final Windows installer/browser and Linux/Windows release acceptance | 7/10 pending | All original acceptance remains mandatory; exact final-head CI still required |

These scoped local scores do not claim full 10/10 or merge readiness. Existing
CI-G1 release governance is preserved, including non-draft broad acceptance and
uncancelled merged-main certification. No skip, forced green or acceptance
weakening qualifies this change. The Cloud companion's desktop and 320px browser
screenshots and actual HTTP/SQLite/MySQL suites remain separately required.

Local commands: python tests/linked_release_v1.py,
python tests/linked_release_producer_v1.py,
python tests/linked_release_bridge_v1.py,
python tests/ci_g1_release_policy.py, plus existing pairing and reconnect tests.
Only official verified merged-main HomeServer-Windows artifacts are distributable;
a source fixture executable or feature-branch artifact is not a production release.
