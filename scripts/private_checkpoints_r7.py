"""Explicitly start, monitor or check private-record checkpoints in the local owner session."""
from __future__ import annotations

import argparse
import getpass
import json
from pathlib import Path
import sys
import threading
import time

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))


def report(result):
    print(json.dumps(result, sort_keys=True), flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("initialize", "once", "watch", "status", "verify",
                                           "monitor-members", "preview-member"))
    parser.add_argument("history", type=Path, help="Dedicated independent local history directory")
    parser.add_argument("kits", type=Path, help="Separate owner-held directory for encrypted kits")
    args = parser.parse_args()
    if not sys.stdin.isatty():
        parser.error("Use the local owner's interactive terminal.")
    from app.services.private_checkpoints import CheckpointJob
    try:
        key = getpass.getpass("Separate random 32-byte owner recovery key in hex (hidden) > ")
        if args.action == "initialize" and key != getpass.getpass("Confirm your independently retained key > "):
            raise ValueError
        job = CheckpointJob(args.history, args.kits, "local_owner", bytes.fromhex(key))
        if args.action == "status":
            report(job.status(now=int(time.time())))
        elif args.action == "verify":
            files = job.review(now=int(time.time()))
            report({"readable_members":len(files), "activated":False})
        else:
            from app.private_storage_api import _local
            from app.config import settings
            store = _local()
            if not store:
                raise RuntimeError
            if args.action in ("monitor-members","preview-member"):
                from app.services.private_recovery_r7 import MemberRecovery
                # This operator surface has no device qualification authority.
                # It can fence a missing member but can never approve a disk.
                service=MemberRecovery(store)
                if args.action=="preview-member":
                    report(service.preview(job))
                else:
                    service.watch(stop=threading.Event(),report=report,job=job)
            elif args.action == "watch":
                from app.services.protection_r7 import OwnerWatch
                OwnerWatch(job, store, source=settings.data_dir).watch(stop=threading.Event(), report=report)
            else:
                report(job.checkpoint(store, source=settings.data_dir, initialize=args.action=="initialize"))
        return 0
    except KeyboardInterrupt:
        return 130
    except Exception:
        print("Checkpoint unverified. Keep all copies. Check storage, key, clock and pending work.",file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
