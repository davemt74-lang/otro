from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys
from pathlib import Path

from app.config import settings


_PENDING_FORMAT = "vp3-os-pending-update-v1"


def _updates_root() -> Path:
    return (settings.runtime_dir / "updates").resolve()


def _is_within(path: Path, root: Path) -> bool:
    try:
        path.resolve().relative_to(root.resolve())
        return True
    except (OSError, ValueError):
        return False


def _read_pending() -> dict | None:
    path = _updates_root() / "pending-update.json"
    if not path.is_file():
        return None
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    return payload if isinstance(payload, dict) else None


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        while True:
            chunk = handle.read(1024 * 1024)
            if not chunk:
                break
            digest.update(chunk)
    return digest.hexdigest()


def _record_launch_failure(payload: dict | None, reason: str) -> None:
    if not isinstance(payload, dict):
        return
    try:
        package_id = int(payload.get("package_id"))
    except (TypeError, ValueError):
        return
    if package_id < 1:
        return
    apply_dir = _updates_root() / f"apply-{package_id}"
    try:
        apply_dir.mkdir(parents=True, exist_ok=True)
        result_path = apply_dir / "update-result.json"
        temporary = result_path.with_suffix(".tmp")
        temporary.write_text(
            json.dumps(
                {
                    "status": "failed",
                    "operation": payload.get("operation"),
                    "reason": str(reason or "update_helper_launch_failed")[:500],
                },
                sort_keys=True,
            ),
            encoding="utf-8",
        )
        os.replace(temporary, result_path)
    except OSError:
        pass


def spawn_pending_update() -> bool:
    if os.name != "nt" or not getattr(sys, "frozen", False):
        return False

    payload = _read_pending()
    if not payload or payload.get("format") != _PENDING_FORMAT:
        _record_launch_failure(payload, "pending_update_manifest_invalid")
        return False

    root = _updates_root()
    installer = Path(str(payload.get("installer_path") or "")).resolve()
    rollback = Path(str(payload.get("rollback_exe") or "")).resolve()
    target = Path(str(payload.get("target_exe") or "")).resolve()
    install_dir = Path(str(payload.get("install_dir") or "")).resolve()
    expected_sha = str(payload.get("installer_sha256") or "").lower()

    if not _is_within(installer, root) or not _is_within(rollback, root):
        _record_launch_failure(payload, "update_helper_path_validation_failed")
        return False
    if target != Path(sys.executable).resolve() or install_dir != target.parent:
        _record_launch_failure(payload, "update_target_validation_failed")
        return False
    if not installer.is_file() or not rollback.is_file():
        _record_launch_failure(payload, "update_helper_file_missing")
        return False
    if len(expected_sha) != 64 or _sha256(installer) != expected_sha:
        _record_launch_failure(payload, "installer_revalidation_failed")
        return False

    apply_dir = installer.parent
    try:
        from app.services.upgrade_recovery_r7 import prepare
        payload = prepare(payload, apply_dir)
    except Exception:
        _record_launch_failure(_read_pending() or payload, "apply_checkpoint_unverified")
        return False
    result_path = apply_dir / "update-result.json"
    script_path = apply_dir / "apply-update.ps1"
    script = r'''
param(
    [Parameter(Mandatory=$true)][string]$Installer,
    [Parameter(Mandatory=$true)][string]$InstallDir,
    [Parameter(Mandatory=$true)][string]$TargetExe,
    [Parameter(Mandatory=$true)][string]$RollbackExe,
    [Parameter(Mandatory=$true)][string]$Operation,
    [Parameter(Mandatory=$true)][string]$PreviousHash,
    [Parameter(Mandatory=$true)][string]$BuildHash,
    [Parameter(Mandatory=$true)][string]$ExpectedVersion,
    [Parameter(Mandatory=$true)][string]$ResultPath
)

$ErrorActionPreference = 'Stop'

function Write-UpdateResult([string]$status, [string]$reason) {
    $payload = @{
        operation = $Operation
        status = $status
        reason = $reason
        completed_at = [DateTime]::UtcNow.ToString('o')
    } | ConvertTo-Json -Compress
    $temp = "$ResultPath.$Operation.tmp"
    [System.IO.File]::WriteAllText($temp, $payload, [System.Text.UTF8Encoding]::new($false))
    [System.IO.File]::Move($temp, $ResultPath)
}

$decision = Join-Path (Split-Path -Parent $ResultPath) 'commit.json'
function Restore-PreviousBuild {
    if (Test-Path -LiteralPath $decision) { throw 'committed_build_preserved' }
    if ((Get-FileHash -LiteralPath $RollbackExe -Algorithm SHA256).Hash -ne $PreviousHash) {
        throw 'previous_build_changed'
    }
    Copy-Item -LiteralPath $RollbackExe -Destination $TargetExe -Force
    if ((Get-FileHash -LiteralPath $TargetExe -Algorithm SHA256).Hash -ne $PreviousHash) {
        throw 'previous_build_copy_incomplete'
    }
}

Start-Sleep -Milliseconds 900

$installerArgs = @(
    '/VERYSILENT',
    '/SUPPRESSMSGBOXES',
    '/NORESTART',
    "/DIR=`"$InstallDir`"",
    '/TASKS=""'
)

try {
    $install = Start-Process -FilePath $Installer -ArgumentList $installerArgs -Wait -PassThru
    if ($install.ExitCode -ne 0) {
        throw "installer_exit_$($install.ExitCode)"
    }
} catch {
    try {
        Restore-PreviousBuild
        Write-UpdateResult 'rolled_back' "installer_failed:$($_.Exception.Message)"
        Start-Process -FilePath $TargetExe | Out-Null
    } catch {
        Write-UpdateResult 'failed' "installer_and_binary_rollback_failed:$($_.Exception.Message)"
    }
    exit 1
}

try {
    if ((Get-FileHash -LiteralPath $TargetExe -Algorithm SHA256).Hash -ne $BuildHash) {
        throw 'installed_build_changed'
    }
    $candidate = Start-Process -FilePath $TargetExe -PassThru
} catch {
    try {
        Restore-PreviousBuild
        Write-UpdateResult 'rolled_back' 'new_binary_launch_failed'
        Start-Process -FilePath $TargetExe | Out-Null
    } catch {
        Write-UpdateResult 'failed' 'new_binary_and_binary_rollback_launch_failed'
    }
    exit 2
}

$healthy = $false
for ($i = 0; $i -lt 60; $i++) {
    Start-Sleep -Milliseconds 500
    try {
        $response = Invoke-RestMethod -Uri 'http://127.0.0.1:4377/api/v1/health' -TimeoutSec 1
        $commit = Get-Content -LiteralPath $decision -Raw | ConvertFrom-Json
        if ($response.ok -eq $true -and $response.recovery -ne $true -and
            $response.version -eq $ExpectedVersion -and $response.build_id -eq $BuildHash -and
            $commit.operation -eq $Operation -and $commit.build -eq $BuildHash) {
            $healthy = $true
            break
        }
    } catch {}
}

if ($healthy) {
    Write-UpdateResult 'applied' 'health_check_passed'
    exit 0
}

# Missing health is ambiguous. A committed candidate can only retry reporting.
if (Test-Path -LiteralPath $decision) { exit 5 }
if (!$candidate.HasExited) {
    Stop-Process -InputObject $candidate -ErrorAction Stop
    if (!$candidate.WaitForExit(10000)) { exit 6 }
}
if (Test-Path -LiteralPath $decision) { exit 5 }
try {
    Restore-PreviousBuild
    Write-UpdateResult 'rolled_back' 'new_binary_health_check_failed'
    Start-Process -FilePath $TargetExe | Out-Null
    exit 3
} catch {
    Write-UpdateResult 'failed' "health_check_and_binary_rollback_failed:$($_.Exception.Message)"
    exit 4
}
'''.strip()
    try:
        script_path.write_text(script, encoding="utf-8")
    except OSError:
        _record_launch_failure(payload, "update_helper_write_failed")
        return False

    creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    try:
        subprocess.Popen(
            [
                "powershell.exe",
                "-NoProfile",
                "-NonInteractive",
                "-WindowStyle",
                "Hidden",
                "-ExecutionPolicy",
                "Bypass",
                "-File",
                str(script_path),
                "-Installer",
                str(installer),
                "-InstallDir",
                str(install_dir),
                "-TargetExe",
                str(target),
                "-RollbackExe",
                str(rollback),
                "-Operation", payload["operation"],
                "-PreviousHash", payload["previous_sha256"],
                "-BuildHash", payload["target_sha256"],
                "-ExpectedVersion", payload["version"],
                "-ResultPath",
                str(result_path),
            ],
            close_fds=True,
            creationflags=creationflags,
        )
    except OSError:
        _record_launch_failure(payload, "update_helper_process_launch_failed")
        return False
    return True
