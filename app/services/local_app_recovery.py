"""Recover an owner-approved Local App replacement using the SQLite commit.

Only the catalog key and a random operation ID can select a directory. Downloads
are disposable until verified. Keep both generations after starting a switch.
"""
from __future__ import annotations

import hashlib
import json
import re
import shutil
import subprocess
import tempfile
import wave
from pathlib import Path

from . import backups, restore_io as io


def boundary(name):
    """Offline test seam."""


def reserve(package, root):
    from .local_apps import LocalAppError
    # A replacement always coexists with the previous generation. A failed
    # transfer restarts in a fresh staging folder, never in the active tree.
    required = 32 * 1024 * 1024
    for item in package['artifacts']:
        required += item.get('max_bytes') or item['size_bytes']
        if item.get('kind') == 'zip':
            required += item.get('max_unpacked_bytes') or 512 * 1024 * 1024
    if shutil.disk_usage(root).free < required:
        raise LocalAppError("Insufficient space for a staged replacement and rollback.", 507)


def sample(package, payload):
    """No shell, microphone, account, network request or user-provided command."""
    from . import local_apps as apps
    from .component_packages import digest
    key = package['key']
    for item in package['artifacts']:
        if item.get('kind', 'file') == 'file':
            path = apps._under(payload, item['target'])
            if path.stat().st_size != item['size_bytes'] or digest(path) != item['sha256']:
                raise ValueError("The downloaded component changed.")
    for name in package['required_paths']:
        path = apps._under(payload, name)
        if not path.is_file() or not path.stat().st_size:
            raise ValueError("Missing required component content.")
        if name.endswith('.json') and not isinstance(json.loads(path.read_bytes()), dict):
            raise ValueError("Invalid model configuration.")
    if key == 'voice-speaker-wavlm':
        # The browser owns inference. Exercise its input configuration and
        # module loader offline. Never label this as a successful inference.
        config = json.loads((payload / 'preprocessor_config.json').read_bytes())
        with (payload / 'runtime/ort-wasm-simd-threaded.jsep.wasm').open('rb') as f:
            if f.read(8) != b'\x00asm\x01\0\0\0' or config.get('sampling_rate') != 16000:
                raise ValueError("Incompatible voice model runtime.")
        return 'browser_inputs_verified'
    if key not in ('piper-tts', 'whisper-stt') and not key.startswith('piper-voice-'):
        return 'payload_readback'
    with tempfile.TemporaryDirectory(dir=payload.parent) as temp:
        wav = Path(temp) / 'sample.wav'
        if key == 'whisper-stt':
            with wave.open(str(wav), 'wb') as silence:
                silence.setparams((1, 2, 16000, 0, 'NONE', ''))
                silence.writeframes(bytes(32000))
            exe = payload / 'runtime/Release/whisper-cli.exe'
            command = [str(exe), '-m', str(payload / 'models/ggml-tiny.en-q8_0.bin'), '-f', str(wav), '-nt']
            stdin = b''
        else:
            runtime = payload
            if key != 'piper-tts':
                if not apps._active_health(apps.CATALOG['piper-tts'])[0]:
                    # An optional pack may be installed before the engine.
                    return 'voice_assets_verified'
                runtime = apps._apps_root() / 'piper-tts'
            exe = runtime / 'runtime/piper/piper.exe'
            voice = next(p for p in package['required_paths'] if p.endswith('.onnx'))
            command = [str(exe), '--model', str(payload / voice), '--config',
                       str(payload / (voice + '.json')), '--output_file', str(wav)]
            stdin = b'Local check.\n'
        subprocess.run(command, cwd=exe.parent, input=stdin, timeout=45, check=True,
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        if stdin:
            with wave.open(str(wav), 'rb') as sound:
                if not sound.getnframes() or not sound.readframes(1):
                    raise ValueError("The synthesis sample failed.")
    return 'offline_sample_passed'


def identity(row):
    if row is None or row['status'] != 'installed':
        return None
    raw = row['artifact_manifest_json']
    if hashlib.sha256(raw.encode()).hexdigest() != row['manifest_sha256']:
        return None
    records = json.loads(raw)
    if not isinstance(records, list) or not records or not isinstance(records[-1], dict):
        return None
    return records[-1].get('tree_sha256')


def healthy(package, row, active):
    try:
        expected = identity(row)
        if not expected or expected != io.digest(active):
            return False
        saved = json.loads((active / 'homeserver-app.json').read_bytes())
        return (saved['app_key'] == package['key'] and saved['version'] == row['installed_version']
                and saved['capabilities'] == json.loads(row['capabilities_json'])
                and saved['artifacts'] == json.loads(row['artifact_manifest_json'])[:-1]
                and (saved['version'] != package['version'] or saved['artifacts'] == [
                    {k:item[k] for k in ('name', 'size_bytes', 'sha256')} for item in package['artifacts']]))
    except (OSError, ValueError, KeyError, TypeError, backups.BackupError):
        return False


def marker(root, key):
    return root / '.rollback' / (key + '.json')


def prepare(root, package, operation, previous, candidate):
    key = package['key']
    old = io.digest(root / key, flush=True)
    journal = marker(root, key)
    if io.present(journal):
        raise ValueError('A previous replacement requires review.')
    record = dict(key=key, operation=operation, old=old, new=candidate, previous=previous)
    io.write_json(journal, dict(record=record, digest=_seal(record)))
    boundary('intent')


def _seal(record):
    return hashlib.sha256(json.dumps(record, sort_keys=True).encode()).hexdigest()


def settle(root, package):
    """Re-read the commit after every error, even an unacknowledged SQL commit."""
    from . import local_apps as apps
    key = package['key']
    journal = marker(root, key)
    if not io.present(journal):
        return False
    if journal.stat().st_size > 2 * 1024 * 1024:
        raise ValueError("Invalid replacement record.")
    saved = backups._decode_metadata(journal.read_bytes())
    record = saved['record']
    op = record['operation']
    prior = record['previous']
    if (saved['digest'] != _seal(record) or record['key'] != key or not re.fullmatch('[0-9a-f]{32}', op)
            or (prior and prior['app_key'] != key)):
        raise ValueError('Replacement identity mismatch.')
    active = root / key
    backup = root / '.rollback' / (key + '-' + op)
    row = apps._installed_row(key)
    current = io.digest(active)
    committed = identity(row) == record['new']
    if committed:
        if current != record['new'] or not healthy(package, row, active):
            raise ValueError('Committed installation needs review.')
    else:
        # Never revert files over a different installation or a newer commit.
        prior_hash = prior and prior['manifest_sha256']
        if row and (row['manifest_sha256'] != prior_hash or row['status'] not in
                    ('installed', 'updating', 'installing', 'failed')):
            raise ValueError('Installation authority changed.')
        if io.present(backup) and io.digest(backup) != record['old']:
            raise ValueError('Rollback inventory changed.')
        if current == record['new']:
            if record['old'] and not io.present(backup):
                raise ValueError('Missing rollback inventory.')
            io.move(active, backup.with_name(backup.name + '-held'))
        elif current is not None and current != record['old']:
            raise ValueError('Unknown active installation.')
        if io.present(backup):
            io.move(backup, active)
        if io.digest(active) != record['old']:
            raise ValueError('Original inventory cannot be verified.')
        if prior:
            apps._restore_row(prior, 'Interrupted replacement. Check the earlier installation.')
        else:
            apps._record_failure(package, 'Interrupted installation.')
    boundary('before_retire')
    io.move(journal, backup.with_name(backup.name + '-decision.json'))
    return committed


def recover():
    from . import local_apps as apps
    if not (apps.settings.data_dir / 'local-apps' / '.rollback').exists():
        return
    root = apps._apps_root()
    for key, package in apps.CATALOG.items():
        with apps._lock_for(key):
            try:
                settle(root, package)
            except Exception as exc:
                # Limit the restriction to this package. Health and uninstall
                # refuse a pending journal. Do not touch other owner services.
                try:
                    apps._log('local_app.recovery_required', key, {'reason': type(exc).__name__})
                except Exception:
                    pass
