# HomeServer R7 | Phase 1 restore safety

Revision 7 is frozen. The initial change covers the isolated restore rehearsal on pages 3–6, findings 01–04 and the checkpoint safeguard from 07. No live migration, release, pairing change or protected-storage claim is included.

| Baseline | Identifier |
| --- | --- |
| Windows main | `e8f6d3d2bb9512bd6566ff8a5d866ba884d681c9` |
| VP3-HomeServer-Upgrade-Roadmap-R7.html SHA-256 | `10211b1640b3cf25db77586fdedf215663d2aa383fb9b13b36ff817c66fef138` |
| VP3-HomeServer-Upgrade-Roadmap-R7.pdf SHA-256 | `a6defb8e3b90e63e04581e649452b6e29bea29894171f604d9d217a939eb6787` |

## Rehearsal

Run `python scripts/check_r7_recovery.py` from this checkout after installing the pinned requirements. All fixtures are disposable. Use `python -B -m desktop.inventory` for a read-only local report. The report may contain private local paths and physical disk identifiers. Keep it local.

The owner stages an archive. The desktop launcher exclusively selects the installation before initializing SQLite or workers. Conflicting locations stop startup. Legacy data stays in place. A busy checkpoint keeps the original database and log together. An unsafe restore remains restricted. A damaged original goes through the same transaction as a healthy original. A replacement receives only allowlisted content. Current device access comes from the current installation. An earlier full database can never supply access rights.

The candidate imports supported contacts, memory, knowledge, verified documents and approved app files. Existing member browser sessions expire under the v2 restore policy. Remote access, registry, queues and credentials do not come from the archive. Unsupported data stays in the retained source. Archives staged before R7 must be staged again. Review unresolved grants, deletions, unsupported schemas and missing app registrations before trying again.

## Evidence and limits

Keep the source archive and an independently verified protected copy on separate storage. This first rehearsal uses disposable local copies only. A healthy restore also verifies a pre-restore ZIP locally. A local copy is never counted as independent. Do not deploy or use real history until independent storage, clean Windows recovery and physical failure qualification pass.

The local restore folder holds the active decision, per-operation old and staged generations, rollback evidence, the last commit and any outstanding report. Never clear these directories to unblock startup. Before commit, replay only reverses known moves. After commit, the new generation wins and only reporting may be retried. When checks disagree, preserve all files and use restricted recovery. Automatic removal of prior generations is deferred until a verified retention policy exists.

The remaining H1 gates include the installed Windows package, shutdown and boot supervision, real device mapping, Cloud schema and connector compatibility, client status and the optional model package manifest. Check the exact Cloud and music revisions before integration. No Cloud, Stoneward, model, installer deployment or live device action is part of this rehearsal.
