"""Local-owner only. Select empty destinations for a NEW protected private store."""
from __future__ import annotations

import argparse
import getpass
import json
from pathlib import Path
import sys
import threading

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))


def report(result):
    print(json.dumps(result, sort_keys=True), flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="action", required=True)
    for action in ("inspect", "enroll", "verify-pair"):
        command = commands.add_parser(action)
        command.add_argument("first", type=Path)
        command.add_argument("second", type=Path)
    spare = commands.add_parser("approve-spare")
    spare.add_argument("member", type=int, choices=(1, 2))
    spare.add_argument("destination", type=Path)
    commands.add_parser("monitor")
    commands.add_parser("reconcile")
    args = parser.parse_args()
    if not sys.stdin.isatty():
        parser.error("Use the local owner's interactive terminal.")
    from app.services import protected_disks_r7 as disks
    from app.services.private_recovery_r7 import MemberRecovery
    try:
        if args.action == "verify-pair":
            key = bytes.fromhex(getpass.getpass("Retained private store key in hex > "))
            report(disks.verify_pair(args.first, args.second, key))
            return 0
        from app.private_storage_api import _local
        from app.config import settings
        if args.action in ("inspect", "enroll"):
            paths = [args.first, args.second]
            disks.bind(settings.data_dir, paths)
            if any(any(p.iterdir()) for p in paths) or _local() is not None:
                raise ValueError
            if args.action == "inspect":
                report(dict(layout_eligible=True, enrolled=False, zero_loss_certified=False))
                return 0
            print("Use a NEW store only. Keep a separate random 32-byte private store key offline.")
            if input("Type ENROLL to initialize two empty directories > ") != "ENROLL":
                return 1
            key = bytes.fromhex(getpass.getpass("Private store key in hex > "))
            if key != bytes.fromhex(getpass.getpass("Confirm from your independent copy > ")):
                raise ValueError
            store = _local(True, protected_paths=paths, retained_key=key)
            report(store.status())
        else:
            store = _local()
            status = store.status()
            if status["level"] != "protected" or status["rehearsal"]:
                raise ValueError
            worker = MemberRecovery(store)
            if args.action == "reconcile":
                report(store.reconcile())
            elif args.action == "monitor":
                worker.watch(stop=threading.Event(), report=report)
            else:
                print("The replacement must be an independent, empty drive directory.")
                if input("Type APPROVE to reserve the spare for member %s > " % args.member) != "APPROVE":
                    return 1
                worker.approve(args.destination, generation=status["generation"], index=args.member-1,
                               owner_confirmed=True)
                report(dict(approved_member=args.member, activated=False))
        return 0
    except KeyboardInterrupt:
        return 130
    except Exception:
        print("Unverified. Preserve all copies and check the key, storage and current authority.",
              file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
