// Minimal DOM probe for the known cosmetic-only script lock (webclient trunk tip
// ccedcf1, sessions-form.component.html:210 uses [attr.disabled] on a
// formControlName select). Run against a session that already holds takes:
//   podman run ... -v tests/e2e:/e2e ... node script-lock-probe.mjs
import { chromium } from "playwright";

const baseUrl = process.env.VISP_URL || "https://visp.local";
const project = process.env.VISP_PROJECT || "doomed2";
const sessionName = process.env.VISP_SESSION || "Smoke 202610161134";
const domClick = (l) => l.evaluate((el) => el.click());

const browser = await chromium.launch();
const page = await browser.newPage({ ignoreHTTPSErrors: true });
await page.goto(baseUrl + "/", { waitUntil: "networkidle" });
await page.getByText("Sign in").first().click();
await page.fill("input[name=username]", process.env.VISP_USER || "test1");
await page.fill("input[name=password]", process.env.VISP_PASSWORD || "test1pass");
await page.locator("button[type=submit], input[type=submit]").first().click();
await page.getByText("Your Projects").waitFor({ timeout: 30000 });

await page.goto(baseUrl + "/", { waitUntil: "networkidle" });
const tile = page.getByText(project, { exact: true }).first();
await tile.waitFor({ timeout: 30000 });
await domClick(tile.locator('xpath=ancestor::*[.//text()[contains(., "Recording sessions")]][1]')
    .getByText("Recording sessions", { exact: true }));
const dialog = page.locator(".project-dialog-container");
await dialog.waitFor({ timeout: 30000 });

const card = dialog.locator(".session-card").filter({
    has: page.locator(".session-title").getByText(sessionName, { exact: true }),
});
await card.first().waitFor({ timeout: 30000 });
await domClick(card.locator(".session-card-header"));
await page.waitForTimeout(1500);

const select = card.locator("select.sessionScriptControl").first();
await select.waitFor({ timeout: 15000 });
const text = await card.innerText();
const facts = await select.evaluate((el) => ({
    storedValue: el.value,
    domDisabledProperty: el.disabled,
    domDisabledAttribute: el.getAttribute("disabled"),
    hintRendered: [...el.closest(".session-card").querySelectorAll(".field-hint")]
        .some((h) => h.textContent.includes("already has recordings")),
}));
facts.panelSaysImported = text.includes("Imported");
facts.panelSaysImporting = text.includes("Importing new recordings");
facts.playwrightIsDisabled = await select.isDisabled();
console.log(JSON.stringify({ sessionName, ...facts }, null, 2));
await page.screenshot({ path: (process.env.VISP_ARTIFACTS_DIR || "artifacts") + "/script-lock-probe.png" });
await browser.close();
