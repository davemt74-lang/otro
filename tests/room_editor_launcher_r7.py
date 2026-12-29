"""Exercise the local launcher with disposable paths, including actual offline export."""
import asyncio
import os
from pathlib import Path
import secrets
import sys
import tempfile
import unittest
from unittest.mock import patch
from playwright.async_api import async_playwright

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from scripts.studio01_editor import MARKER, owner_editor, unlock, export_copy, resolve_pending
from app.services import private_store as storage
from app.services.room_display_r7 import RoomDisplay


CLOUD = Path(os.environ["VP3_INTEROP_CLOUD"]).resolve()


class Launcher(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        root = tempfile.TemporaryDirectory()
        self.addCleanup(root.cleanup)
        self.root = Path(root.name).resolve()
        self.vault = self.root / "studio"
        self.password = secrets.token_hex(18)

    def test_enrollment_password_authority_and_reopen(self):
        store = unlock(self.vault, self.password, create=True)
        self.assertRaises(storage.Refused, owner_editor, store, CLOUD, confirmed=False)
        port = owner_editor(store, CLOUD, confirmed=True)
        initial = port.request(dict(verb="create", operation="first"))
        self.assertEqual(initial["index"], 0)
        head = initial["head"]
        self.assertEqual(port.request(dict(verb="export", head=head))["status"], "refused")
        journal = dict(origin=head, choices=[], steps=[
            dict(id="monitorRight", field="label", value="Private display", source="owner", at=1200)])
        updated = port.request(dict(verb="save", operation="second", parent=head, journal=journal))
        self.assertEqual(updated["index"], 1)
        port.close()
        self.assertRaises(storage.Unavailable, unlock, self.vault, secrets.token_hex(15), create=False)
        fresh = owner_editor(unlock(self.vault, self.password, create=False), CLOUD, confirmed=True)
        self.assertEqual(fresh.request(dict(verb="read"))["head"], updated["head"])
        self.assertEqual(port.request(dict(verb="read"))["status"], "locked")
        fresh.close()
        for path in self.vault.rglob("*"):
            if path.is_file():
                self.assertNotIn(self.password.encode(), path.read_bytes())
                self.assertNotIn(b"Private display", path.read_bytes())

    def test_never_reinitializes_or_enrolls_an_existing_directory(self):
        self.vault.mkdir()
        self.assertRaises(FileExistsError, unlock, self.vault, self.password, create=True)
        self.assertRaises(FileNotFoundError, unlock, self.vault, self.password, create=False)
        self.assertRaises(storage.Refused, unlock, self.root / "other", "short", create=True)
        self.assertFalse(any(self.vault.iterdir()))
        (self.vault / MARKER).write_bytes(b"bad")
        (self.vault / "member").mkdir()
        self.assertRaises(storage.Refused, unlock, self.vault, self.password, create=False)
        self.assertFalse((self.vault / "control").exists())

    def test_lost_first_save_requires_explicit_decision(self):
        first = owner_editor(unlock(self.vault, self.password, create=True), CLOUD, confirmed=True)

        def interrupt(name, index):
            if name == "before_witness":
                raise OSError("interrupted")

        with patch.object(storage, "_boundary", side_effect=interrupt):
            self.assertEqual(first.request(dict(verb="create", operation="lost"))["status"], "pending")
        first.close()
        store = unlock(self.vault, self.password, create=False)
        port = owner_editor(store, CLOUD, confirmed=True)
        with patch("builtins.input", side_effect=["", "DISCARD"]), patch("builtins.print"):
            self.assertFalse(resolve_pending(port))
            self.assertTrue(store.status()["pending"])
            self.assertTrue(resolve_pending(port))
            self.assertTrue(resolve_pending(port))
        self.assertFalse(store.status()["pending"])
        self.assertEqual(port.request(dict(verb="create", operation="lost"))["status"], "refused")
        self.assertEqual(port.request(dict(verb="create", operation="new"))["index"], 0)
        port.close()

    async def test_approved_export_and_close(self):
        target = self.root / "exports"
        target.mkdir()
        identity = storage._safe(target, directory=True)
        port = owner_editor(unlock(self.vault, self.password, create=True), CLOUD,
                            confirmed=True, export_dir=target)
        display = RoomDisplay(port)
        async with async_playwright() as driver:
            browser = await driver.chromium.launch(
                executable_path=os.environ.get("PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH"),
                args=["--disable-webgl", "--disable-gpu-compositing"])
            try:
                page = await display.open(browser, CLOUD, fit_window=True)
                await page.locator('[data-do="files"]').click()
                async with page.expect_download(timeout=7000) as event:
                    await page.locator('[data-do="export"]').click()
                download = await event.value
                output = await export_copy(download, port, target, identity)
                self.assertIn(b"glTF", output.read_bytes()[:4])
                port.close()
                with self.assertRaises(storage.Refused):
                    await export_copy(download, port, target, identity)
                await asyncio.wait_for(display.closed.wait(), 4)
            finally:
                await browser.close()
        self.assertTrue(output.exists())
        self.assertEqual(list(target.iterdir()), [output])


if __name__ == "__main__":
    unittest.main()
