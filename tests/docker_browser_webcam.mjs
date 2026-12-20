// Optional browser integration test. Run with a Playwright installation on
// NODE_PATH and an isolated, running Docker test project and account.
import { createRequire } from "node:module";
import assert from "node:assert/strict";

const require = createRequire(import.meta.url);
const { chromium } = require("playwright");
const base = process.env.SMOKE_URL;
const username = process.env.SMOKE_USERNAME;
const password = process.env.SMOKE_PASSWORD;
assert.match(base || "", /^http:\/\/127\.0\.0\.1:\d+\/?$/);
assert.ok(username && password, "Use a disposable test account");

const browser = await chromium.launch({
  executablePath: process.env.SMOKE_CHROME,
  headless: true,
  args: ["--use-fake-device-for-media-stream", "--use-fake-ui-for-media-stream"],
});

try {
  const page = await browser.newPage();
  const supabaseRequests = [];
  page.on("request", request => {
    if (request.url().includes("supabase")) supabaseRequests.push(new URL(request.url()).hostname);
  });
  await page.goto(base, { waitUntil: "domcontentloaded" });
  await page.locator("#authEmail").fill(username);
  await page.locator("#authPassword").fill(password);
  await page.locator("#authSubmitBtn").click();
  await page.locator("#showNewSessionBtn").waitFor();

  async function start(name, chooseDevice = false) {
    await page.locator("#showNewSessionBtn").click();
    await page.locator("#sessionNameInput").fill(name);
    await page.locator("#courseNameInput").fill("Smoke course");
    await page.locator("#roomNameInput").fill("Smoke room");
    await page.locator("#startSessionBtn").click();
    await page.locator("#sourceModeWebcamBtn").click();
    assert.equal(await page.locator("#browserCameraSelect").isVisible(), true);
    if (chooseDevice) {
      await page.locator("#browserCameraDevicesBtn").click();
      await page.locator('#browserCameraSelect option[value^="device:"]').first().waitFor({ state: "attached" });
      const device = await page.locator('#browserCameraSelect option[value^="device:"]').first().getAttribute("value");
      await page.locator("#browserCameraSelect").selectOption(device);
      await page.setViewportSize({ width: 390, height: 844 });
      const controlsFit = await page.locator("#webcamSourcePanel").evaluate(panel => {
        const bounds = panel.getBoundingClientRect();
        return [...panel.querySelectorAll("button, select")].filter(element => element.getClientRects().length).every(element => {
          const rect = element.getBoundingClientRect();
          return rect.left >= bounds.left - 1 && rect.right <= bounds.right + 1;
        });
      });
      assert.ok(controlsFit, "Browser camera controls overflow on mobile");
      await page.setViewportSize({ width: 1280, height: 800 });
      if (process.env.SMOKE_SCREENSHOT) await page.screenshot({ path: process.env.SMOKE_SCREENSHOT });
    }
    const started = page.waitForResponse(response => response.url().endsWith("/frames") && response.status() === 202);
    await page.locator("#startWebcamBtn").click();
    const frame = await started;
    const match = new URL(frame.url()).pathname.match(/\/api\/sources\/([^/]+)\/\d+\/frames$/);
    assert.ok(match, "Expected browser JPEG API route");
    await page.locator("#stopWebcamBtn").waitFor();
    return decodeURIComponent(match[1]);
  }

  await start("Browser camera explicit stop", true);
  await page.locator("#stopWebcamBtn").click();
  await page.locator("#analysisStopStay").click();
  await page.waitForResponse(response => response.url().endsWith("/frames") && response.status() === 202);
  await page.locator("#stopWebcamBtn").click();
  await page.locator("#analysisStopConfirm").click();
  await page.locator("#reportPage").waitFor({ timeout: 30000 });
  console.log("PASS fake webcam, frame submission, Stay and verified stop/report");
  await page.locator("#reportBackButton").click();
  const analysisBack = page.locator('[onclick="backToMenu()"]');
  await Promise.race([analysisBack.waitFor(), page.locator("#showNewSessionBtn").waitFor()]);
  if (await analysisBack.isVisible()) {
    await analysisBack.click();
  }

  const interrupted = await start("Browser camera reload");
  await page.reload({ waitUntil: "domcontentloaded" });
  await page.waitForFunction(async id => {
    const response = await fetch("/api/sessions");
    if (!response.ok) return false;
    const result = await response.json();
    return result.sessions.some(item => item.id === id && item.status === "cancelled");
  }, interrupted, { timeout: 35000, polling: 750 });
  console.log("PASS browser reload saves a partial camera round without reconnecting");
  await page.close();
  // Use a fresh tab so automatic report navigation cannot race the denial case.
  const deniedPage = await browser.newPage();
  deniedPage.on("request", request => {
    if (request.url().includes("supabase")) supabaseRequests.push(new URL(request.url()).hostname);
  });
  await deniedPage.addInitScript(() => {
    navigator.mediaDevices.getUserMedia = async () => {
      throw new DOMException("Denied by test fixture", "NotAllowedError");
    };
  });
  await deniedPage.goto(`${base}/#history`, { waitUntil: "domcontentloaded" });
  await deniedPage.locator("#authEmail").fill(username);
  await deniedPage.locator("#authPassword").fill(password);
  await deniedPage.locator("#authSubmitBtn").click();
  await deniedPage.locator("#showNewSessionBtn").waitFor();
  const countSessions = () => deniedPage.evaluate(async () => (await (await fetch("/api/sessions")).json()).sessions.length);
  const previousCount = await countSessions();
  await deniedPage.locator("#showNewSessionBtn").click();
  await deniedPage.locator("#sessionNameInput").fill("Camera permission denied");
  await deniedPage.locator("#courseNameInput").fill("Smoke course");
  await deniedPage.locator("#roomNameInput").fill("Smoke room");
  await deniedPage.locator("#startSessionBtn").click();
  await deniedPage.locator("#sourceModeWebcamBtn").click();
  await deniedPage.locator("#startWebcamBtn").click();
  await deniedPage.locator("#toastContainer").getByText(/Denied by test fixture/).waitFor();
  assert.equal(await countSessions(), previousCount, "Permission denial must not create an analysis round");
  console.log("PASS browser permission denial without a phantom round");
  assert.equal(supabaseRequests.length, 0, "Unexpected Supabase request in local mode");
} finally {
  await browser.close();
}
