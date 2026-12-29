"""Offline replacement, restart and compatibility rehearsals. No installer or network."""
import hashlib
import os
from pathlib import Path
import sqlite3
import sys
import tempfile
import unittest
from unittest.mock import patch
from types import SimpleNamespace
import zipfile

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
workspace = tempfile.TemporaryDirectory(prefix="r7-update-")
os.environ["HOMESERVER_DATA_DIR"] = workspace.name
from app.config import settings
from app.database import initialize_database, db
from app.services import (
    backups, component_packages, device_rollout, local_apps, local_app_recovery as repair,
    restore_io, restore_runtime, upgrade_recovery_r7 as upgrade,
)


class Crash(BaseException):
    pass


def fixture(version):
    data = b"synthetic offline artifact " + version.encode()
    return dict(key="test-repair", name="Sample", category="test", description="local", runtime="test",
                source_label="local", license="fixture", requirements={}, capabilities=["test.convert"],
                required_paths=["model.bin"], version=version, artifacts=[
                    dict(name="sample", kind="file", target="model.bin", data=data, size_bytes=len(data),
                         sha256=hashlib.sha256(data).hexdigest())])


def fetch(artifact, destination):
    destination.write_bytes(artifact["data"])
    return {k:artifact[k] for k in ("name","size_bytes","sha256")}


class Rehearsal(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(dir=workspace.name)
        self.addCleanup(self.tmp.cleanup)
        # Windows TEMP may use an 8.3 path. The installer records a resolved
        # absolute target. Use the same identity in the offline rehearsal.
        self.home = Path(self.tmp.name).resolve(strict=True)
        old = settings.data_dir
        object.__setattr__(settings, "data_dir", self.home)
        self.addCleanup(object.__setattr__, settings, "data_dir", old)
        initialize_database()
        self.key = 'test-repair'
        self.app = fixture('1')
        self.model = self.home / 'local-apps' / self.key / 'model.bin'
        self.enterContext(patch.dict(local_apps.CATALOG, {self.key:self.app}))
        self.enterContext(patch.object(local_apps,'_download',side_effect=fetch))
        self.assertTrue(local_apps.install(self.key)['changed'])

    def test_same_version_corruption_space_and_lost_report(self):
        expected = self.model.read_bytes()
        self.model.write_bytes(b'X' * len(expected))
        self.assertFalse(local_apps._active_health(self.app)[0])
        with patch('shutil.disk_usage',return_value=SimpleNamespace(free=0)):
            with self.assertRaises(local_apps.LocalAppError):
                local_apps.install(self.key)
        self.assertFalse(local_apps._active_health(self.app)[0])
        log = local_apps._log
        def broken(name,*args):
            if name == 'local_app.updated':
                raise OSError('lost reporting')
            log(name,*args)
        with patch.object(local_apps,'_log',side_effect=broken):
            result=local_apps.install(self.key)
        self.assertTrue(result['report_pending'])
        self.assertEqual(self.model.read_bytes(), expected)
        self.assertTrue(local_apps._active_health(self.app)[0])
        self.assertFalse(local_apps.install(self.key)['changed'])

    def test_interrupted_download_and_failed_offline_check(self):
        self.app.update(fixture('2'))
        original = self.model.read_bytes()
        def partial(item, path):
            path.write_bytes(item['data'][:8])
            raise OSError('lost network')
        for target in (patch.object(local_apps,'_download',side_effect=partial),
                       patch.object(repair,'sample',side_effect=ValueError('failed'))):
            with target, self.assertRaises(local_apps.LocalAppError):
                local_apps.install(self.key)
            self.assertEqual(self.model.read_bytes(),original)
            self.assertEqual(local_apps._installed_row(self.key)['installed_version'],'1')
        self.assertTrue(local_apps.install(self.key)['changed'])
        self.assertEqual(self.model.read_bytes(),self.app['artifacts'][0]['data'])

    def test_crash_boundaries(self):
        sentinels = [self.home / x for x in ('owned.vp3','profile','saved-session')]
        for path in sentinels:
            path.write_bytes(os.urandom(32))
        reference = [p.read_bytes() for p in sentinels]
        for i,step in enumerate(('intent','retained','activated','committed','before_retire'),2):
            prior = self.model.read_bytes()
            self.app.update(fixture(str(i)))
            def fault(label):
                if step == label:
                    raise Crash()
            with patch.object(repair,'boundary',side_effect=fault), self.assertRaises(Crash):
                local_apps.install(self.key)
            self.assertFalse(local_apps._active_health(self.app)[0])
            for _ in range(2):
                repair.recover()
                self.assertTrue(local_apps._active_health(self.app)[0],step)
                expected = self.app['artifacts'][0]['data'] if i >= 5 else prior
                self.assertEqual(self.model.read_bytes(),expected)
                self.assertEqual(reference,[p.read_bytes() for p in sentinels])

    def test_approval_edit_verified_prior_reader_and_interrupted_commit(self):
        approved = backups.create_backup('pre-update-approval')
        with db() as conn:
            conn.execute("UPDATE agents SET name='late synthetic edit' WHERE is_primary=1")
        folder = settings.runtime_dir / 'updates' / 'apply-1'
        folder.mkdir(parents=True)
        with restore_io.writer_lease():
            point = upgrade.apply_point()
        self.assertNotEqual(point['name'],approved['name'])
        fresh = self.home / 'fresh.db'
        with zipfile.ZipFile(backups.backup_path(point['name'])) as z:
            fresh.write_bytes(z.read('database/homeserver.db'))
        with sqlite3.connect(fresh) as conn:
            self.assertEqual(conn.execute("SELECT name FROM agents WHERE is_primary=1").fetchone()[0],
                             'late synthetic edit')
        conn.close()
        target = self.home / 'HomeServer.exe'
        target.write_bytes(b"new-version")
        current = component_packages.digest(target)
        payload = dict(target_exe=str(target.resolve(strict=True)),version=settings.version,previous_version=settings.version,
                       previous_sha256='0'*64,target_sha256=current,operation='test',checkpoint=point,
                       package_id=1,catalog={})
        payload['rollback_backup_name'] = point['name']
        pending = folder.parent / 'pending-update.json'
        restore_io.write_json(pending,payload)
        with patch.object(sys,'executable',str(target)),patch.object(component_packages,'verify_core_base'):
            with patch.object(upgrade,'_live_schema',return_value={'bundle':'incompatible'}):
                with self.assertRaises(backups.BackupError):
                    restore_runtime.guard_normal_start()
            self.assertFalse((folder/'commit.json').exists())
            with patch.object(restore_io,'write_json',side_effect=OSError('lost write')):
                with self.assertRaises(OSError):
                    upgrade.guard_upgrade()
            upgrade.guard_upgrade()
            self.assertFalse((folder / 'commit.json').exists())
            for _ in range(2):
                upgrade.guard_upgrade()
                upgrade.confirm_start()
                self.assertTrue(upgrade.verify_result(payload,folder,'applied'))
                self.assertFalse(upgrade.verify_result(payload,folder,'rolled_back'))
            original = self.model.read_bytes()
            self.model.write_bytes(b'corrupted')
            with self.assertRaises(backups.BackupError):
                upgrade.guard_upgrade()
            self.model.write_bytes(original)
            with db() as conn:
                conn.execute("""INSERT INTO vp3_rollout_packages
                    (id, version, channel, package_sha256, installer_sha256, package_name, status)
                    VALUES (1, ?, 'stable', ?, ?, 'install.zip', 'applying')""",
                             (settings.version, 'a'*64, 'b'*64))
                conn.execute("UPDATE agents SET name='newer than checkpoint' WHERE is_primary=1")
            (folder / 'update-result.json').write_text('{"status":')
            recovered = device_rollout.reconcile_update_results()
            self.assertEqual([item['status'] for item in recovered], ['applied'])
            self.assertEqual(recovered[0]['rollback_backup_name'],point['name'])
            self.assertEqual(device_rollout.reconcile_update_results(),[])
            with db() as conn:
                self.assertEqual(conn.execute("SELECT name FROM agents WHERE is_primary=1").fetchone()[0],
                                 'newer than checkpoint')

    def test_old_executable_without_matching_runtime_proof_stays_closed(self):
        # Physical Windows runs also syntax-check the embedded installer helper.
        helper = (ROOT / 'desktop/update_runtime.py').read_text()
        self.assertIn('if (Test-Path -LiteralPath $decision) { exit 5 }', helper)
        self.assertIn('$response.build_id -eq $BuildHash', helper)
        self.assertIn('$response.version -eq $ExpectedVersion', helper)
        if os.name == 'nt':
            import subprocess
            script = helper.split("script = r" + chr(39)*3,1)[1].split(chr(39)*3,1)[0]
            path = self.home / 'helper.ps1'
            path.write_text(script)
            subprocess.run(['powershell.exe','-NoProfile','-NonInteractive','-Command',
                            '$null = [ScriptBlock]::Create([IO.File]::ReadAllText($env:HELPER))'],
                           env={**os.environ,'HELPER':str(path)}, timeout=25, check=True)
        with restore_io.writer_lease():
            point = upgrade.apply_point()
        target = self.home / 'HomeServer.exe'
        target.write_bytes(b"previous")
        folder = settings.runtime_dir / 'updates' / 'apply-2'
        folder.mkdir(parents=True)
        payload = dict(target_exe=str(target.resolve(strict=True)), version='next', previous_version=settings.version,
                       previous_sha256=component_packages.digest(target), target_sha256='a'*64,
                       operation='u2',checkpoint=point,package_id=2,catalog={})
        restore_io.write_json(folder.parent / 'pending-update.json',payload)
        with patch.object(sys,'executable',str(target)),patch.object(component_packages,'verify_core_base'):
            with self.assertRaises(backups.BackupError):
                upgrade.guard_upgrade()
            restore_io.write_json(folder/'update-result.json',dict(operation='u2',status='rolled_back'))
            upgrade.guard_upgrade()
            self.assertTrue(upgrade.verify_result(payload,folder,'rolled_back'))
            self.assertFalse((folder/'commit.json').exists())


if __name__ == '__main__':
    try:
        unittest.main(verbosity=2)
    finally:
        workspace.cleanup()
