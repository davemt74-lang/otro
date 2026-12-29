"""Run the R7 first-build gate. Each check runs in a separate disposable profile."""
from __future__ import annotations

import os
import sqlite3
import subprocess
import sys
import tempfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
CHECKS = (
    "bootstrap", "startup_inventory", "launcher_recovery", "schema_readiness_r7",
    "restore_preflight_r7", "restore_content", "restore_authority_r7", "restore_wal_r7",
    "restore_restarts_r7", "restore_integrity_r7", "backup_security", "backups", "recovery",
    "homeserver_backup_protection_v410", "migrations", "single_instance",
    "shared_context_pairing_permissions", "vp3_account_pairing_v062", "connection_lifecycle",
    "remote_bridge_sqlite_recovery", "reconnect_reconciliation_v246", "installer_contract",
    "installer_space_budget", "component_packages", "storage_eligibility_r7", "supervision_r7",
    "component_preflight_r7", "local_executor_r7", "role_workload_r7", "gnm_r7", "owned_music_r7",
    "private_store_r7", "protected_commits_r7", "private_hot_journal_r7", "private_owner_r7", "private_history_r7", "private_history_snapshot_r7",
    "private_incidents_r7", "private_relay_r7", "private_channel_r7", "protection_r7", "protection_worker_r7",
    "system_health_r7", "system_resources_r7", "phone_diagnostics_r7",
    "private_purchases_r7", "private_checkpoints_r7", "workspace_sync_r7",
    "private_recovery_r7", "music_recovery_r7", "verified_transfer_r7",
    "upgrade_recovery_r7", "scheduling_receipts_r7", "workspace_sync_v1",
)


def check(name: str) -> tuple[str, bool]:
    with tempfile.TemporaryDirectory(prefix="hs7-") as root:
        env = dict(os.environ, HOME=root, USERPROFILE=root, LOCALAPPDATA=root, PYTHONIOENCODING="utf-8",
                   HOMESERVER_DATA_DIR=str(Path(root) / "isolated"))
        result = subprocess.run([sys.executable, "-B", str(ROOT / "tests" / (name + ".py"))],
                                cwd=ROOT, env=env, stdout=subprocess.PIPE,
                                stderr=subprocess.STDOUT, timeout=840 if name=="role_workload_r7" else 360)
        return result.stdout.decode("utf-8", errors="replace"), result.returncode == 0


def main() -> int:
    # The Windows runner redirects both ends of this pipe. Keep test output
    # in UTF-8 through the parent process as well as each child.
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    failed = []
    print(f"Python {sys.version.split()[0]}, SQLite {sqlite3.sqlite_version}, {sys.platform}", flush=True)
    # Each probe owns an independent temporary installation. Keep each log
    # with its own exit status and never substitute a final grouped exit code.
    def record(name, result):
        output, success = result
        print(output, end="")
        if not success:
            failed.append(name)
        print("PASS" if success else "FAIL", name, flush=True)

    # Windows Storage and Plug and Play discovery share a cold provider.
    # Probe it before the other inventory/boot drills start. Retain the
    # production timeout and the requirement for real provider evidence.
    probe = "storage_eligibility_r7"
    record(probe, check(probe))
    # The full 348-case role matrix is independent of the protected
    # startup port. Run it beside the three existing isolated test lanes.
    roles = "role_workload_r7"
    remaining = [name for name in CHECKS if name not in (probe, roles)]
    with ThreadPoolExecutor(max_workers=3) as pool, ThreadPoolExecutor(max_workers=1) as matrix:
        role_checks = matrix.submit(check, roles)
        for name, result in zip(remaining, pool.map(check, remaining), strict=True):
            record(name, result)
        record(roles, role_checks.result())
    print("R7 restore checks", len(CHECKS) - len(failed), "/", len(CHECKS), "failures", failed)
    return int(bool(failed))


if __name__ == "__main__":
    sys.exit(main())
