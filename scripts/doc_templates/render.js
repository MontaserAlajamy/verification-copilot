// Renders HTML pages to PNG with headless Chromium. Usage: node render.js jobs.json
// jobs.json: [{"html": "/abs/in.html", "png": "/abs/out.png", "w": 794, "h": 1123}]
const { chromium } = require('playwright');
const fs = require('fs');
(async () => {
  const jobs = JSON.parse(fs.readFileSync(process.argv[2], 'utf8'));
  const browser = await chromium.launch();
  const ctx = await browser.newContext({ deviceScaleFactor: 1.4 });
  const page = await ctx.newPage();
  for (const j of jobs) {
    await page.setViewportSize({ width: j.w, height: j.h });
    await page.goto('file://' + j.html);
    await page.evaluate(() => document.fonts.ready);
    await page.waitForTimeout(60);
    await page.screenshot({ path: j.png, clip: { x: 0, y: 0, width: j.w, height: j.h } });
  }
  await browser.close();
})().catch(e => { console.error(e); process.exit(1); });
