"""Exercise the pinned offline editor and R7 writer with a second, independent room."""
import asyncio
from dataclasses import replace
import os
from pathlib import Path
import shutil
import tempfile
import unittest
from unittest.mock import patch

from playwright.async_api import async_playwright, expect

from private_store_r7 import fixture
from room_recovery_r7 import SCOPE, ACTIONS, reopen
from app.services import private_store as storage
from app.services.room_store_r7 import RoomStore
from app.services.room_layout_r7 import studio_layout
from app.services.room_editor_r7 import RoomEditor
from app.services.room_display_r7 import RoomDisplay, reviewed_assets


CLOUD = Path(os.environ["VP3_INTEROP_CLOUD"]).resolve()
ASSET = CLOUD / "assets/ddd-room-v1/studio.glb"


class Browser(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        root = tempfile.TemporaryDirectory()
        self.addCleanup(root.cleanup)
        self.root = Path(root.name).resolve()
        self.store, self.nodes = fixture(self.root / "vault", "local")
        self.valid = True
        self.rooms = RoomStore(self.store, current=lambda *_: self.valid)
        self.base = ASSET.read_bytes()
        self.driver = await async_playwright().start()
        self.browser = await self.driver.chromium.launch(
            executable_path=os.environ.get("PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH"),
            args=["--disable-webgl", "--disable-gpu-compositing", "--disable-accelerated-2d-canvas"])

    async def asyncTearDown(self):
        await self.browser.close()
        await self.driver.stop()

    def grant(self, **changes):
        return self.rooms.open(replace(SCOPE, **changes), site="office", actions=ACTIONS, owner_confirmed=True)

    async def editor(self, mobile=False):
        access = self.grant()
        port = RoomEditor(self.rooms, access, base=self.base)
        host = RoomDisplay(port)
        view = {"width":390, "height":844} if mobile else None
        page = await host.open(self.browser, CLOUD, viewport=view)
        page.set_default_timeout(6500)
        self.assertEqual(await page.evaluate("localStorage.length + sessionStorage.length"), 0)
        self.assertFalse(await page.context.cookies())
        self.assertEqual(len(await page.evaluate("performance.getEntriesByType('resource').filter(e=>!e.name.startsWith(location.origin+'/'))")), 0)
        self.access, self.host, self.page = access, host, page
        self.status = page.locator(".report")

    async def click(self, key):
        await self.page.locator(f'[data-do="{key}"]').click()

    async def wait(self, text):
        await expect(self.status).to_contain_text(text, timeout=8500)

    async def shot(self, name):
        if directory := os.environ.get("STUDIO_EDITOR_SHOTS"):
            await self.page.screenshot(path=str(Path(directory)/(name+".png")))

    async def stop(self):
        await self.page.locator("#backBtn").click()
        await asyncio.wait_for(self.host.closed.wait(), 4)
        self.assertFalse(self.rooms._allowed(self.access, "room.read"))

    async def test_independent_copy_undo_reopen_conflict_and_lost_reply(self):
        original, moved = studio_layout(self.base), studio_layout(self.base, shift_um=200000)
        other = self.grant(record="direct", device="authority")
        r0 = self.rooms.save(other, operation="ref0", parent=None, base=self.base, layout=original)
        r1 = self.rooms.save(other, operation="ref1", parent=r0["head"], layout=moved)
        await self.editor()
        await self.wait("separate private copy")
        await self.click("commit")
        await self.wait("R0")
        self.assertEqual(self.rooms.read(self.access)["layout"], original)
        await self.click("east")
        await self.click("undo")
        await self.click("redo")
        await self.click("aisle")
        await self.shot("owner-edit")

        def no_reply(name, index):
            if name == "after_witness":
                raise OSError("lost acknowledgement")

        with patch.object(storage, "_boundary", side_effect=no_reply):
            await self.click("commit")
            await self.wait("unconfirmed")
        await self.click("commit")
        await self.wait("R1")
        room = self.rooms.read(self.access)
        self.assertNotEqual(room["head"], r1["head"])
        self.assertEqual(storage._json(room["layout"]), storage._json(self.rooms.read(other)["layout"]))
        self.assertEqual(self.store.status()["sequence"], 4)
        self.assertEqual(len(room["history"]), 2)
        await self.stop()
        self.store = reopen(self.nodes[0])
        self.rooms = RoomStore(self.store, current=lambda *_: self.valid)
        await self.editor(mobile=True)
        await self.wait("R1")
        await self.page.locator(".selection select").select_option("monitorRight")
        await expect(self.page.locator(".readout")).to_contain_text("0.822 m")
        await self.shot("mobile-monitor")
        await self.click("files")
        await self.click("export")
        await self.wait("separate approval")
        await self.click("revert")
        await self.click("confirm")
        await self.wait("R2")
        self.assertEqual(self.rooms.read(self.access)["layout"], original)
        await self.click("details")
        await self.page.locator("#objectLabel").fill("First name")
        await self.click("set")
        await self.page.locator("#objectLabel").fill("Private screen")
        await self.click("set")
        tablet = self.grant(device="tablet")
        head = self.rooms.read(tablet)["head"]
        self.rooms.edit(tablet, operation="other", parent=head, journal=dict(
            origin=head, choices=[], steps=[dict(id="monitorRight", field="label", value="Other screen",
                                                 source="owner", at=1000)]))
        await self.click("commit")
        await expect(self.page.locator(".choice")).to_contain_text("Other screen")
        await expect(self.page.locator("[data-do=resolve]")).to_be_disabled()
        await self.page.locator(".choice select").select_option("mine")
        with patch.object(storage, "_boundary", side_effect=no_reply):
            await self.click("resolve")
            await self.wait("unconfirmed")
        await self.click("commit")
        await self.wait("R4")
        latest = self.rooms.read(tablet)
        self.assertEqual(latest["document"]["marks"]["monitorRight.label"]["value"], "Private screen")
        self.assertEqual(latest["history"][-1]["editor"]["choices"], ["mine", "mine"])
        self.assertEqual(latest["history"][-1]["editor"]["origin"], head)
        await self.click("files")
        await self.click("reload")
        await self.click("confirm")
        await self.wait("R4")
        await self.click("details")
        await self.page.locator("#objectLabel").fill("Discard this draft")
        await self.click("set")
        for target in ["Earlier choice", "Latest choice"]:
            head = self.rooms.read(tablet)["head"]
            self.rooms.edit(tablet, operation=target.split()[0], parent=head, journal=dict(
                origin=head, choices=[], steps=[dict(id="monitorRight", field="label", value=target,
                                                     source="owner", at=1001)]))
            if target == "Earlier choice":
                await self.click("commit")
                await self.page.locator(".choice select").select_option("latest")
        await self.click("resolve")
        await self.wait("R6")
        await expect(self.page.locator("#objectLabel")).to_have_value("Latest choice")
        self.valid = False
        await asyncio.wait_for(self.host.closed.wait(), 5)
        self.assertTrue(self.page.is_closed())
        self.assertFalse(self.host.editor.current())

    async def test_edit_before_creation_is_retained_and_no_unapproved_storage(self):
        await self.editor()
        await self.click("east")
        self.assertEqual(self.store.status()["sequence"], 0)
        await self.click("commit")
        await self.wait("Unsaved changes")
        await self.click("commit")
        await self.wait("R1")
        self.assertEqual(self.rooms.read(self.access)["layout"], studio_layout(self.base, shift_um=200000))
        await self.stop()
        overlay = self.root / "tampered"
        shutil.copytree(CLOUD / "modules", overlay / "modules", ignore=shutil.ignore_patterns("*.map"))
        (overlay / "assets/ddd-room-v1").mkdir(parents=True)
        shutil.copyfile(ASSET, overlay / "assets/ddd-room-v1/studio.glb")
        (overlay / "modules/ddd-studio-editor-v1.js").write_text("throw Error('changed')")
        self.assertRaises(storage.Refused, reviewed_assets, overlay)

    async def test_expiry_warns_and_discards_only_the_draft(self):
        now = [1000]
        self.rooms = RoomStore(self.store, current=lambda *_: self.valid, clock=lambda: now[0])
        await self.editor()
        await self.click("commit")
        await self.wait("R0")
        await self.click("east")
        now[0] += 245
        await expect(self.page.locator(".expiry")).to_contain_text("55s")
        now[0] += 55
        await asyncio.wait_for(self.host.closed.wait(), 4)
        self.assertTrue(self.page.is_closed())
        version = self.rooms.read(self.grant())
        self.assertEqual(version["index"], 0)
        self.assertEqual(version["layout"], studio_layout(self.base))


if __name__ == "__main__":
    unittest.main()
