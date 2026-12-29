"""Launch the Phase 3 sample editor against a dedicated, local development vault."""
import argparse
import asyncio
import getpass
import hashlib
import os
from pathlib import Path
import secrets
import sys
import warnings

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from app.services import private_store as storage
from app.services.private_access_r7 import Scope
from app.services.room_store_r7 import RoomStore
from app.services.room_editor_r7 import RoomEditor
from app.services.room_display_r7 import RoomDisplay, reviewed_assets


OWNER = Scope("studioowner", "studio", "studioowner", "desktop", "studioowner", "room1", "owner")
ACTIONS = frozenset({"room.read", "room.save"})
MARKER = ".studio01-dev-v1"
ASSET = "assets/ddd-room-v1/studio.glb"


def unlock(root: Path, password: str, *, create: bool):
    """Never enroll an existing or redirected directory, even if it looks empty."""
    if not root.is_absolute() or ".." in root.parts or not 12 <= len(password) <= 1024:
        raise storage.Refused("check_vault_path_and_passphrase")
    storage._safe(root.parent, directory=True)
    marker = root / MARKER
    control, member = root / "control", root / "member"
    if create:
        salt = secrets.token_bytes(32)
    else:
        storage._safe(root, directory=True)
        storage._safe(marker, directory=False)
        storage._safe(member, directory=True)
        if marker.stat().st_size != 32:
            raise storage.Refused("wrong_development_vault")
        salt = marker.read_bytes()
    key = hashlib.scrypt(password.encode("utf-8"), salt=salt, n=32768, r=8, p=1,
                         dklen=32, maxmem=128*1024**2)
    store = storage.PrivateStore(control, OWNER.account, key)
    if create:
        root.mkdir(mode=0o700)
        control.mkdir(mode=0o700)
        member.mkdir(mode=0o700)
        store.initialize([member], level="local")
        with marker.open("xb") as stream:
            stream.write(salt)
            stream.flush()
            os.fsync(stream.fileno())
    store.status()
    return store


def owner_editor(store, cloud, *, confirmed, export_dir=None):
    def current(scope, site, action):
        return confirmed is True and scope == OWNER and site == "desk" and action in ACTIONS

    reviewed_assets(cloud)
    rooms = RoomStore(store, current=current)
    access = rooms.open(OWNER, site="desk", actions=ACTIONS, owner_confirmed=confirmed)
    return RoomEditor(rooms, access, base=(cloud / ASSET).read_bytes(),
                      allow_export=lambda: export_dir is not None)


async def export_copy(download, editor, target, identity):
    """Only the explicitly approved directory can receive a new room-only GLB."""
    if target is None or download.suggested_filename != "Studio-01-room.glb":
        raise storage.Refused("unexpected_export")
    path = await download.path()
    if not path or not 12 <= path.stat().st_size <= 512 * 1024:
        raise storage.Refused("invalid_export")
    data = path.read_bytes()
    if (data[:4] != b"glTF" or int.from_bytes(data[8:12], "little") != len(data)
            or storage._safe(target, directory=True) != identity or not editor.current()):
        raise storage.Refused("export_unavailable")
    output = target / ("Studio-01-" + secrets.token_hex(6) + ".glb")
    with output.open("xb") as stream:
        output.chmod(0o600)
        stream.write(data)
        stream.flush()
        os.fsync(stream.fileno())
    return output


async def display(editor, cloud, target):
    from playwright.async_api import async_playwright
    identity = storage._safe(target, directory=True) if target else None
    host = RoomDisplay(editor)
    async with async_playwright() as driver:
        browser = await driver.chromium.launch(headless=False,
            executable_path=os.environ.get("PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH"))
        try:
            page = await host.open(browser, cloud, fit_window=True)

            async def copy(download):
                try:
                    output = await export_copy(download, editor, target, identity)
                    print("Geometry saved to", output.name, flush=True)
                except Exception:
                    print("Export failed. No complete file confirmed.", file=sys.stderr, flush=True)

            page.on("download", copy)
            await host.closed.wait()
        finally:
            host.invalidate()
            await host.closed.wait()
            await browser.close()


def resolve_pending(editor):
    """An earlier editor may still have the full request. Never discard it silently."""
    token = editor.rooms.pending_edit(editor.access)
    if token is None:
        return True
    print("An earlier Studio 01 save is unfinished. If that window is open, "
          "leave this prompt and use Check receipt there.")
    print("If the window was lost, discarding this attempt keeps the last confirmed "
          "revision. You will have to repeat any unsaved changes.")
    if input("Type DISCARD to retire only that unfinished attempt, or press Enter to exit. ") != "DISCARD":
        return False
    return editor.rooms.abandon_edit(editor.access, token)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--cloud", type=Path, required=True, help="Matching Phase 3 VP3 source directory")
    parser.add_argument("--vault", type=Path, required=True, help="Absolute path to a dedicated development vault")
    parser.add_argument("--create", action="store_true", help="First run only. Requires a new path")
    parser.add_argument("--export-dir", type=Path, help="Allow geometry downloads to this separate private directory")
    args = parser.parse_args()
    if not (sys.stdin.isatty() and sys.stdout.isatty()):
        parser.error("An interactive local terminal is required.")
    cloud = args.cloud.resolve(strict=True)
    reviewed_assets(cloud)
    vault, target = args.vault, args.export_dir
    if vault.is_relative_to(cloud) or vault.is_relative_to(Path(__file__).resolve().parents[1]):
        parser.error("Keep the private vault outside both source trees.")
    if target:
        storage._safe(target, directory=True)
        if (target.is_relative_to(vault) or target.is_relative_to(cloud)
                or target.is_relative_to(Path(__file__).resolve().parents[1])):
            parser.error("Choose a private export directory outside the vault and source trees.")
        print("Allow unencrypted geometry exports to", target)
        if input("Type EXPORT to allow this for this session only. ") != "EXPORT":
            return
    print("Studio 01 development only. Five-minute session. Save before it closes.")
    print("One local copy. Losing the passphrase or vault can lose the room.")
    print("Create new vault" if args.create else "Open existing vault", vault)
    if input("Type OPEN to authorize reading and saving this sample. ") != "OPEN":
        return
    with warnings.catch_warnings():
        warnings.simplefilter("error", getpass.GetPassWarning)
        password = getpass.getpass("Private passphrase (12 or more characters) ")
        if args.create and password != getpass.getpass("Repeat passphrase "):
            parser.error("Passphrases differ.")
    store = unlock(vault, password, create=args.create)
    del password
    editor = owner_editor(store, cloud, confirmed=True, export_dir=target)
    try:
        if resolve_pending(editor):
            asyncio.run(display(editor, cloud, target))
    finally:
        editor.close()


if __name__ == "__main__":
    try:
        main()
    except (KeyboardInterrupt, EOFError):
        sys.exit(1)
    except Exception as error:
        sys.exit(f"Studio 01 could not open or continue ({type(error).__name__}). "
                 "Check the paired sources, Chromium, vault path and passphrase. Keep the original vault.")
