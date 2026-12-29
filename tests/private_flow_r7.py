"""End-to-end desktop/phone-size rehearsal. Real Chromium, mTLS and isolated storage.

Use only a disposable home. No live pairing, live reader or external endpoint.
"""
from __future__ import annotations

import asyncio
import os
from unittest import main

from playwright.async_api import async_playwright,expect

from private_channel_r7 import Fixtures, SCOPE
from app.services import private_incidents
from app.services.private_display_r7 import open_display


class Flow(Fixtures):
    def test_direct_and_relayed_client(self):
        asyncio.run(self.scenario())

    async def scenario(self):
        private_incidents.observe("storage","degraded",revision=1)
        async with async_playwright() as p:
            browser=await p.chromium.launch(executable_path=os.environ.get("PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH"),
                                            headless=True)
            try:
                for relay,width in ((False,1280),(True,375)):
                    if relay:
                        # New owner approval, new display and a different route.
                        # The record reference is supplied by the user.
                        self.assertNotEqual(self.issue().session,self.grant.session)
                    with self.connect(relay=relay) as (c,report):
                        page=await open_display(browser,c.assets,c)
                        await page.set_viewport_size({"width":width,"height":720})
                        page.set_default_timeout(7000)
                        if relay:
                            self.assertEqual(await page.locator("#reference").input_value(),"")
                            self.assertEqual(await page.locator("#savedId").text_content(),"")
                            await page.locator("#reference").fill(previous_reference)
                            await page.locator("#open").click()
                            await expect(page.locator("#content")).to_have_text(previous_text)
                            self.assertEqual(self.store.status()["sequence"],1)
                            print("PASS fresh grant reopens earlier turn with its reference and no duplicate")
                        text="Private synthetic text "+str(width)
                        await page.locator("#text").fill(text)
                        reference=await page.locator("#draftId").text_content()
                        self.assertRegex(reference,r"^[0-9a-f]{32}$")
                        await page.locator("#save").click()
                        await expect(page.locator("#status")).to_have_text("Saved locally on HomeServer.")
                        await expect(page.locator("#savedId")).to_have_text(reference)
                        previous_reference,previous_text=reference,text
                        await page.locator("#read").click()
                        await expect(page.locator("#content")).to_have_text(text)
                        await page.locator('[data-screen="protection"]').click()
                        await page.locator("#check").click()
                        await expect(page.locator("#health")).to_have_text("Unprotected")
                        await page.locator('[data-screen="alerts"]').click()
                        await page.locator("#refresh").click()
                        if not relay:
                            await page.locator("#incidents button").click()
                            await expect(page.locator("#status")).to_have_text("Acknowledged on this device.")
                        else:
                            await expect(page.locator("#status")).to_have_text("No current alerts.")
                        await page.locator('[data-screen="player"]').click()
                        await page.locator('[data-command="play"]').click()
                        for _ in range(50):
                            if len(self.played)==1+int(relay):
                                break
                            await asyncio.sleep(.04)
                        self.assertEqual(len(self.played),1+int(relay))
                        self.assertEqual(self.played[-1][1],"play")
                        self.assertEqual(self.store.status()["sequence"],1+int(relay))
                        self.assertFalse(await page.context.cookies())
                        self.assertFalse(await page.evaluate("document.documentElement.scrollWidth>innerWidth"))
                        if not relay:
                            await page.locator("#lock").click()
                        else:
                            self.policy.revoke(SCOPE.device)
                        for _ in range(160):
                            if page.is_closed():
                                break
                            await asyncio.sleep(.05)
                        self.assertTrue(page.is_closed())
                        print("PASS verified isolated screen, text save/read, status, alerts, playback, lock",width)
                    if relay:
                        self.assertGreater(report["client_bytes"],0)
            finally:
                await browser.close()


if __name__=="__main__":
    main(verbosity=2)
