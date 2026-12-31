"""Content identities and dependency checks shared by packaging and the updater."""
from __future__ import annotations
import hashlib
import json
import os
from pathlib import Path
import re
import stat

CONTRACT = 'vp3.homeserver.components.v1'
ROOTS = {'core': 'HomeServer.exe', 'browser': 'tools/browser/', 'media': 'tools/ffmpeg/'}
SHA = re.compile(r'^[a-f0-9]{64}$')


def canonical(value) -> bytes:
    return json.dumps(value, sort_keys=True, separators=(',', ':'), ensure_ascii=True).encode('ascii')


def digest(path: Path) -> str:
    with path.open('rb') as stream:
        return hashlib.file_digest(stream, 'sha256').hexdigest()


def safe_path(value: str) -> str:
    if not isinstance(value, str) or not value or '\\' in value:
        raise ValueError('Invalid component path')
    for part in value.split('/'):
        if (not part or part in ('.', '..') or part[-1] in '. ' or
            any(ord(c) < 32 or c in ':<>"|?*' for c in part) or
            re.fullmatch(r'(?i:CON|PRN|AUX|NUL|COM[1-9]|LPT[1-9])', part.split('.')[0])):
            raise ValueError('Unsafe component path')
    return value


def validate(catalog: dict) -> dict:
    if not isinstance(catalog, dict) or catalog.get('contract') != CONTRACT or catalog.get('platform') != 'windows-x64':
        raise ValueError('Unsupported component catalog')
    components = catalog.get('components')
    if not isinstance(components, dict) or set(components) != set(ROOTS):
        raise ValueError('Incomplete component catalog')
    seen = set()
    for key, prefix in ROOTS.items():
        item = components[key]
        if not isinstance(item, dict) or not isinstance(item.get('version'), str) or not 0 < len(item['version']) <= 80:
            raise ValueError('Invalid component version')
        files = item.get('files')
        if not isinstance(files, dict) or not 1 <= len(files) <= 5000:
            raise ValueError('Invalid component inventory')
        for name, record in files.items():
            safe_path(name)
            if not (name == prefix if key == 'core' else name.startswith(prefix)) or name.casefold() in seen:
                raise ValueError('Invalid or duplicate component file')
            seen.add(name.casefold())
            if (not isinstance(record, dict) or set(record) != {'bytes', 'sha256'} or
                type(record['bytes']) is not int or not 0 <= record['bytes'] <= 2**32 or
                not isinstance(record['sha256'], str) or not SHA.fullmatch(record['sha256'])):
                raise ValueError('Invalid component file identity')
        if item.get('content_sha256') != hashlib.sha256(canonical(files)).hexdigest():
            raise ValueError('Component fingerprint mismatch')
    for key, required in {'browser': ['manifest.json'], 'media': ['manifest.json', 'ffmpeg.exe', 'ffprobe.exe']}.items():
        if any(ROOTS[key] + name not in components[key]['files'] for name in required):
            raise ValueError('Missing required runtime file')
    if components['core'].get('requires') != {key: components[key]['content_sha256'] for key in ('browser', 'media')}:
        raise ValueError('Core runtime dependency mismatch')
    return catalog


def inventory(root: Path, version: str) -> dict:
    root = root.resolve()
    components = {}
    for key, prefix in ROOTS.items():
        location = root / prefix
        if not location.exists() or location.is_symlink():
            raise ValueError('Missing or symbolic staged component')
        paths = [location] if key == 'core' else sorted(location.rglob('*'))
        files = {}
        for path in paths:
            if path.is_symlink() or not path.resolve().is_relative_to(root):
                raise ValueError('Symbolic or external component file')
            if path.is_file():
                files[path.relative_to(root).as_posix()] = {'bytes': path.stat().st_size, 'sha256': digest(path)}
        item_version = version
        if key != 'core':
            manifest = json.loads((location / 'manifest.json').read_text(encoding='utf-8-sig'))
            item_version = manifest.get('playwright' if key == 'browser' else 'version')
        components[key] = {'version': item_version, 'files': files, 'content_sha256': hashlib.sha256(canonical(files)).hexdigest()}
    components['core']['requires'] = {key: components[key]['content_sha256'] for key in ('browser', 'media')}
    return validate({'contract': CONTRACT, 'platform': 'windows-x64', 'components': components})


def _redirected(path: Path) -> bool:
    try:
        info = path.lstat()
    except FileNotFoundError:
        return True
    return bool(stat.S_ISLNK(info.st_mode) or
                getattr(info, 'st_file_attributes', 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT)


def verify_runtimes(root: Path, catalog: dict) -> None:
    validate(catalog)
    root = root.resolve()
    for key in ('browser', 'media'):
        for name, expected in catalog['components'][key]['files'].items():
            path = root / name
            if (any(_redirected(p) for p in [path, *path.parents] if p != root and p.is_relative_to(root)) or
                not path.is_file() or not path.resolve().is_relative_to(root) or
                path.stat().st_size != expected['bytes'] or digest(path) != expected['sha256']):
                raise ValueError('Installed browser or media runtime is missing or changed. Use the complete HomeServer installer.')


# These match stage_browser_runtime.py and stage_ffmpeg_windows.ps1. Changing
# either pin requires qualifying another complete installer before core reuse.
BROWSER_VERSION = '1.58.0'
MEDIA_VERSION = '9.0.2'


def _native_windows_x64() -> bool:
    if os.name != 'nt':
        return False
    import ctypes as c
    from ctypes import wintypes as w

    if c.sizeof(c.c_void_p) != 8:
        return False
    kernel = c.WinDLL('kernel32', use_last_error=True)
    check = getattr(kernel, 'IsWow64Process2', None)
    if check is None:
        return False
    check.argtypes = [w.HANDLE, c.POINTER(w.USHORT), c.POINTER(w.USHORT)]
    check.restype = w.BOOL
    kernel.GetCurrentProcess.restype = w.HANDLE
    process, native = w.USHORT(), w.USHORT()
    return bool(check(kernel.GetCurrentProcess(), c.byref(process), c.byref(native))
                and process.value == 0 and native.value == 0x8664)


def _runtime_files(root: Path, prefix: str, expected: dict) -> None:
    # Walk without following any junctions. An unlisted executable or DLL
    # beside the managed runtime invalidates the exact component identity.
    pending = [root / prefix]
    directories = {parent for name in expected for parent in (root / name).parents
                   if parent.is_relative_to(root / prefix)}
    while pending:
        folder = pending.pop()
        if _redirected(folder) or folder not in directories:
            raise ValueError('Unexpected component directory')
        for path in folder.iterdir():
            if _redirected(path):
                raise ValueError('Redirected component')
            if path.is_dir():
                pending.append(path)
            elif path.relative_to(root).as_posix() not in expected:
                raise ValueError('Unexpected component file')


def _manifest(root: Path, key: str, component: dict) -> dict:
    name = ROOTS[key] + 'manifest.json'
    if component['files'][name]['bytes'] > 64 * 1024:
        raise ValueError('Oversized runtime manifest')
    data = json.loads((root / name).read_text(encoding='utf-8-sig'))
    if not isinstance(data, dict):
        raise ValueError('Invalid runtime manifest')
    return data


def verify_core_base(root: Path, catalog: dict) -> None:
    """Apply the R7 Windows gate before extracting or replacing anything.

    The core release is approved separately. Match both the release inventory
    and the runtime manifests next to the running executable without invoking
    the installed tools. No mutable data, pairing state or downloads here.
    """
    if not _native_windows_x64():
        raise ValueError('Core updates require native Windows x64. No files were replaced.')
    try:
        root = root.absolute()
        if _redirected(root) or _redirected(root / 'tools') or not (root / ROOTS['core']).is_file():
            raise ValueError('Invalid install location')
        parts = validate(catalog)['components']
        browser, media = parts['browser'], parts['media']
        if browser['version'] != BROWSER_VERSION or media['version'] != MEDIA_VERSION:
            raise ValueError('Unsupported runtime version')
        for key in ('browser', 'media'):
            _runtime_files(root, ROOTS[key], parts[key]['files'])
        verify_runtimes(root, catalog)
        chrome = _manifest(root, 'browser', browser)
        executable = safe_path(chrome.get('executable'))
        chrome_file = browser['files'].get(ROOTS['browser'] + executable)
        if (chrome.get('format') != 'vp3.browser-runtime.v1'
                or chrome.get('playwright') != BROWSER_VERSION
                or executable.split('/')[-1] != 'chrome.exe'
                or not chrome_file or not chrome_file['bytes']
                or chrome.get('sha256') != chrome_file['sha256']):
            raise ValueError('Invalid Chromium manifest')
        ffmpeg = _manifest(root, 'media', media)
        if ffmpeg.get('contract') != 'vp3.homeserver.media-tools.v1' or ffmpeg.get('version') != MEDIA_VERSION:
            raise ValueError('Invalid media manifest')
        for tool in ('ffmpeg', 'ffprobe'):
            descriptor = media['files'][ROOTS['media'] + tool + '.exe']
            if not descriptor['bytes'] or descriptor['sha256'] != ffmpeg.get(tool + '_sha256'):
                raise ValueError('Invalid media executable identity')
    except (OSError, ValueError, RecursionError) as exc:
        raise ValueError('The installed browser or media components do not match this core update. '
                         'Use the approved complete HomeServer installer.') from exc
