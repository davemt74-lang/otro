"""Validate a stopped Windows upgrade before any migration or writer.

A controlled in-place update has to keep the previous reader compatible.
Incompatible runtimes or schemas require isolated migration. No automatic
database restore from a potentially stale approval-time snapshot.
"""
from __future__ import annotations

from contextlib import closing
import hashlib
import sys
import tempfile
import uuid
from pathlib import Path

from ..config import settings
from ..database import db
from . import backups, component_packages as packages, restore_content, restore_io as io, schema_readiness


def _require(ok):
    if not ok:
        raise backups.BackupError("The update cannot prove compatibility. Keep the recovery files.", 409)


def _schema(connection):
    result = schema_readiness.verify_schema(connection)
    _require(result['ready'] and connection.execute('PRAGMA quick_check').fetchone()[0] == 'ok')
    return dict(version=result['version'], bundle=result['bundle_sha256'])


def _models():
    from . import local_apps
    with db() as connection:
        rows = connection.execute("SELECT app_key,status,manifest_sha256 FROM local_apps ORDER BY app_key").fetchall()
    verified = {}
    for row in rows:
        _require(row['status'] not in ('installing', 'updating'))
        if row['status'] == 'installed':
            item = local_apps.CATALOG.get(row['app_key'])
            _require(item and local_apps._active_health(item)[0])
            verified[row['app_key']] = row['manifest_sha256']
    return hashlib.sha256(packages.canonical(verified)).hexdigest()


def _checked_archive(path, sha):
    _require(packages.digest(path) == sha)
    with tempfile.TemporaryDirectory(dir=settings.data_dir) as temp:
        root = Path(temp) / 'copy'
        checked = backups._extract_and_validate_archive(path, root)
        _require(checked['app_data']['included'] or not (settings.data_dir / 'app-data').exists())
        with closing(restore_content._read_only(root / 'database/homeserver.db')) as source:
            return _schema(source)


def _live_schema():
    backups._checkpoint_live_database()
    with closing(restore_content._read_only(settings.db_path)) as source:
        return _schema(source)


def apply_point():
    """Only while exclusively holding the runtime writer lease."""
    from .restore_runtime import guard_normal_start
    guard_normal_start()
    schema = _live_schema()
    models = _models()
    old = {n: io.digest(settings.data_dir / n) for n in ('homeserver.db','knowledge/files','app-data')}
    archive = backups.create_backup('pre-update-apply')
    file = Path(archive['path'])
    io.sync_file(file)
    _require(_checked_archive(file, archive['sha256']) == schema)
    _require(_live_schema() == schema and _models() == models)
    _require(all(io.digest(settings.data_dir / n) == value for n, value in old.items()))
    return dict(name=archive['name'], sha256=archive['sha256'], models=models, schema=schema, original=old)


def prepare(payload, folder):
    """Reopen the approved package, archive and active tree after shutdown."""
    from . import device_rollout as rollout
    from .restore_runtime import guard_normal_start
    with backups.RESTORE_LOCK, io.writer_lease():
        guard_normal_start()
        item = rollout.get_package(payload['package_id'])
        _require(item['status'] == 'applying' and item['version'] == payload['version']
                 and item['installer_sha256'] == payload['installer_sha256'])
        archive = rollout._package_archive_path(item)
        _require(packages.digest(archive) == item['package_sha256'])
        release = rollout._validate_package(archive)
        target = Path(sys.executable).resolve()
        rollback = folder / 'HomeServer.rollback.exe'
        _require(folder == rollout._updates_root().resolve() / f"apply-{item['id']}"
                 and str(rollback) == payload['rollback_exe'])
        catalog = packages.validate(release['components'])
        packages.verify_core_base(target.parent, catalog)
        current = packages.digest(target)
        _require(current == packages.digest(rollback))
        io.sync_file(rollback)
        app = catalog['components']['core']
        point = apply_point()
        _require(release['current_schema_version'] == point['schema']['version'])
        payload = dict(payload, operation=uuid.uuid4().hex, previous_sha256=current,
                       previous_version=settings.version, target_sha256=app['files']['HomeServer.exe']['sha256'],
                       rollback_backup_name=point['name'], checkpoint=point, catalog=catalog)
        io.write_json(rollout._pending_update_path(), payload)
        return payload


def guard_upgrade():
    """Called inside the launcher and ASGI writer lease, before initializing SQLite."""
    path = settings.runtime_dir / 'updates/pending-update.json'
    if not io.present(path):
        return
    payload = backups._decode_metadata(path.read_bytes())
    if 'operation' not in payload:
        return  # helper launch failure or a legacy update
    folder = path.parent / f"apply-{int(payload['package_id'])}"
    result = folder / 'update-result.json'
    target = Path(sys.executable).resolve()
    _require(str(target) == payload['target_exe'])
    packages.verify_core_base(target.parent, payload['catalog'])
    current = packages.digest(target)
    point = payload['checkpoint']
    _require(_live_schema() == point['schema'] and _models() == point['models'])
    _require(packages.digest(backups.backup_path(point['name'])) == point['sha256'])
    previous = current == payload['previous_sha256'] and settings.version == payload['previous_version']
    installed = current == payload['target_sha256'] and settings.version == payload['version']
    _require(previous or installed)
    marker = folder / 'commit.json'
    if io.present(marker):
        _require(installed and backups._decode_metadata(marker.read_bytes()) == receipt(payload))
    elif previous and (not installed or io.present(result)):
        if io.present(result):
            outcome = backups._decode_metadata(result.read_bytes())
            _require(outcome.get('operation') == payload['operation'] and
                     outcome.get('status') in ('rolled_back', 'failed'))
        else:
            _require(False)
    else:
        # No migration or user-facing action has started. The startup service
        # still has to initialize and read the confirmed data before commit.
        io.write_json(folder / 'verified.json', receipt(payload))


def confirm_start():
    """Publish only after initialization and successful local service startup."""
    path = settings.runtime_dir / 'updates/pending-update.json'
    if not io.present(path):
        return
    payload = backups._decode_metadata(path.read_bytes())
    if 'operation' not in payload:
        return
    folder = path.parent / f"apply-{int(payload['package_id'])}"
    if not io.present(folder / 'verified.json'):
        return
    build = packages.digest(Path(sys.executable))
    if build == payload['previous_sha256'] and io.present(folder / 'update-result.json'):
        prior = backups._decode_metadata((folder / 'update-result.json').read_bytes())
        if prior.get('operation') == payload['operation'] and prior.get('status') in ('failed','rolled_back'):
            return
    _require(settings.version == payload['version'] and build == payload['target_sha256'])
    _require(backups._decode_metadata((folder / 'verified.json').read_bytes()) == receipt(payload))
    with db() as connection:
        _require(_schema(connection) == payload['checkpoint']['schema'])
        _require(connection.execute("SELECT id FROM agents WHERE is_primary=1").fetchone())
    io.write_json(folder / 'commit.json', receipt(payload))


def receipt(payload):
    return {'operation': payload['operation'], 'version': payload['version'],
            'build': payload['target_sha256'], 'checkpoint': payload['checkpoint']['sha256']}


def verify_result(payload, folder, status):
    if not payload or 'operation' not in payload:
        return False
    if status == 'applied':
        return (settings.version == payload['version']
                and packages.digest(Path(sys.executable)) == payload['target_sha256']
                and backups._decode_metadata((folder / 'commit.json').read_bytes()) == receipt(payload))
    if status == 'rolled_back':
        return (settings.version == payload['previous_version']
                and packages.digest(Path(sys.executable)) == payload['previous_sha256']
                and not io.present(folder / 'commit.json'))
    return status == 'failed' and not io.present(folder / 'commit.json')
