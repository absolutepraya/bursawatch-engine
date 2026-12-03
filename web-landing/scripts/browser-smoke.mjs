import assert from "node:assert/strict";
import { mkdir } from "node:fs/promises";
import { chromium } from "playwright";

const base = process.env.BURSAWATCH_TEST_URL ?? "http://localhost:3200";
if (!["localhost", "127.0.0.1", "[::1]"].includes(new URL(base).hostname)) {
  throw new Error("Browser checks must target an isolated local landing server.");
}
const workspace = process.env.BURSAWATCH_CONFIG_URL ?? "http://localhost:3100";
const browser = await chromium.launch({
  headless: true,
  executablePath: process.env.PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH || undefined,
});
const page = await browser.newPage({ reducedMotion: "reduce" });
page.setDefaultTimeout(10000);
const errors = [];
const screenshotDirectory = new URL("../test-results/landing/", import.meta.url);
await mkdir(screenshotDirectory, { recursive: true });
page.on("pageerror", (error) => errors.push(error.message));
try {
  const response = await page.goto(base);
  assert.equal(response.status(), 200);
  assert.equal(response.headers()["x-content-type-options"], "nosniff");
  assert.equal(response.headers()["x-frame-options"], "DENY");
  const iconResponse = await page.request.get(new URL("/icon.svg", base).href);
  assert.equal(iconResponse.status(), 200);
  assert.equal(iconResponse.headers()["x-content-type-options"], "nosniff");
  assert.equal(await page.locator("html").getAttribute("lang"), "id");
  const canonical = "https://bursawatch.abhipraya.dev/";
  assert.equal(
    new URL(await page.locator('link[rel="canonical"]').getAttribute("href")).href,
    canonical,
  );
  assert.equal(
    new URL(await page.locator('meta[property="og:url"]').getAttribute("content")).href,
    canonical,
  );
  assert.equal(await page.locator('meta[property="og:locale"]').getAttribute("content"), "id_ID");
  assert.equal(
    await page.locator('meta[name="twitter:card"]').getAttribute("content"),
    "summary_large_image",
  );
  const socialImage = new URL(
    await page.locator('meta[property="og:image"]').getAttribute("content"),
  );
  assert.equal(socialImage.origin, new URL(canonical).origin);
  const imageResponse = await page.request.get(new URL(socialImage.pathname, base).href);
  assert.equal(imageResponse.status(), 200);
  assert.match(imageResponse.headers()["content-type"], /^image\/png/);

  const schema = JSON.parse(await page.locator('script[type="application/ld+json"]').textContent());
  const [website, application] = schema["@graph"];
  assert.equal(website.url, canonical);
  assert.equal(website.mainEntity["@id"], application["@id"]);
  assert.equal(application["@type"], "SoftwareApplication");
  assert.equal(application.description, await page.locator(".lp-lede").innerText());
  assert.equal(
    application.description,
    await page.locator('meta[name="description"]').getAttribute("content"),
  );
  assert.equal(await page.locator("h1").count(), 1);

  const sitemap = await page.request.get(new URL("/sitemap.xml", base).href);
  assert.equal(sitemap.status(), 200);
  assert.match(await sitemap.text(), /<loc>https:\/\/bursawatch\.abhipraya\.dev\/<\/loc>/);
  const llms = await page.request.get(new URL("/llms.txt", base).href);
  assert.equal(llms.status(), 200);
  assert.match(llms.headers()["content-type"], /^text\/plain/);
  const llmsBody = await llms.text();
  assert.ok(llmsBody.includes(application.description));
  for (const fragment of ["isinya", "swing-board", "bursawatch-pagi", "atur"]) {
    assert.ok(llmsBody.includes(`${canonical}#${fragment}`));
    assert.equal(await page.locator(`#${fragment}`).count(), 1);
  }
  await page.keyboard.press("Tab");
  const skip = page.getByRole("link", { name: "Langsung ke konten", exact: true });
  assert.equal(
    await skip.evaluate(
      (element) => element === document.activeElement && getComputedStyle(element).opacity === "1",
    ),
    true,
  );
  await page.keyboard.press("Tab");
  assert.equal(await skip.evaluate((element) => getComputedStyle(element).opacity), "0");

  for (const [name, path] of [
    ["Masuk workspace", "/workspace"],
    ["Udah punya akun? Masuk workspace", "/workspace"],
  ]) {
    for (const link of await page.getByRole("link", { name, exact: true }).all()) {
      assert.equal(await link.getAttribute("href"), new URL(path, workspace).href, name);
    }
  }
  const demoButtons = page.getByRole("button", { name: "Demo coming soon", exact: true });
  assert.equal(await demoButtons.count(), 2);
  for (const button of await demoButtons.all()) {
    assert.equal(await button.isDisabled(), true);
    assert.equal(await button.getAttribute("href"), null);
  }
  assert.equal(
    await page.getByRole("button", { name: /workspace demo/i, includeHidden: true }).count(),
    0,
  );
  assert.equal(await page.locator('a[href*="discord.gg"], a[href$="/app"]').count(), 0);

  for (const label of [
    "Contoh pesan Bursawatch di channel id-stocks-news, dengan data sektor dari Sectors",
    "Contoh forum swing board Bursawatch",
    "Contoh thread trading plan ENRG",
    "Contoh morning brief Bursawatch Pagi",
  ]) {
    await page.getByRole("figure", { name: label }).waitFor();
  }
  assert.equal(await page.getByRole("img", { name: /^Contoh pengaturan:/ }).count(), 4);
  const proof = page.getByRole("region", { name: "Bukti dari pesan nyata" });
  await proof.getByText("269 dari 269 pesan yang diukur").waitFor();
  await proof.getByText("Diukur dari pesan Bursawatch", { exact: false }).waitFor();
  await page.getByText("pratinjau dengan data pasar", { exact: false }).waitFor();
  await page.getByText("Konsensus analis", { exact: true }).first().waitFor();
  const brief = page.getByRole("figure", { name: "Contoh morning brief Bursawatch Pagi" });
  for (const part of ["outlook IHSG", "rotasi sektor", "rotasi konglo"]) {
    await brief.getByText(`· ${part}`).waitFor();
  }
  for (const image of await page.locator("img").all()) {
    await image.scrollIntoViewIfNeeded();
    assert.ok(
      await image.evaluate((element) => element.complete && element.naturalWidth > 0),
      `Image loads: ${await image.getAttribute("src")}`,
    );
  }

  for (const width of [375, 812, 1440]) {
    await page.setViewportSize({ width, height: width === 812 ? 375 : 1000 });
    await page.evaluate(() => document.fonts.ready);
    for (const size of ["100%", "200%"]) {
      await page.evaluate((value) => {
        document.documentElement.style.fontSize = value;
      }, size);
      assert.equal(
        await page.evaluate(() => document.documentElement.scrollWidth > innerWidth),
        false,
        `No horizontal scroll at ${width}px with ${size} text`,
      );
      for (const control of await page.locator("main a, header a, footer a").all()) {
        if (!(await control.isVisible())) continue;
        const target = await control.boundingBox();
        assert.ok(
          target && target.height >= 44,
          `Link meets the 44px target at ${width}px: ${await control.innerText()}`,
        );
      }
    }
    await page.evaluate(() => {
      document.documentElement.style.fontSize = "";
      window.scrollTo({ top: 0, behavior: "instant" });
    });
    await page.screenshot({
      path: new URL(`landing-${width}.png`, screenshotDirectory).pathname,
      animations: "disabled",
    });
  }
  // Reduced motion: no animation anywhere, nothing hidden, motion never armed.
  await page.goto(base);
  assert.equal(await page.locator("html").getAttribute("data-motion"), null);
  assert.equal(
    await page
      .locator(".hero-sources li")
      .first()
      .evaluate((el) => getComputedStyle(el).animationName),
    "none",
    "Reduced motion removes the hero sequence",
  );
  assert.notEqual(
    await page
      .locator(".cfg-seg")
      .first()
      .evaluate((el) => getComputedStyle(el, "::before").transform),
    "matrix(1, 0, 0, 1, 0, 0)",
    "Reduced motion shows the finished weekly switch",
  );

  // Motion allowed: the hero plays once and every scroll beat ends fully visible.
  const motion = await browser.newPage({
    viewport: { width: 1440, height: 900 },
    reducedMotion: "no-preference",
  });
  motion.setDefaultTimeout(10000);
  motion.on("pageerror", (error) => errors.push(error.message));
  await motion.goto(base);
  await motion.waitForFunction(() => document.documentElement.dataset.motion === "on");
  assert.notEqual(
    await motion
      .locator(".hero-sources li")
      .first()
      .evaluate((el) => getComputedStyle(el).animationName),
    "none",
    "The hero sequence runs when motion is allowed",
  );
  assert.equal(
    await motion.locator(".pain-grid").getAttribute("data-inview"),
    null,
    "Beats below the fold wait for the viewport",
  );
  for (const beat of await motion.locator("[data-reveal], [data-stagger], [data-seq]").all()) {
    await beat.evaluate((el) => el.scrollIntoView({ block: "center" }));
    const handle = await beat.elementHandle();
    await motion.waitForFunction((el) => el.hasAttribute("data-inview"), handle);
  }
  await motion.waitForTimeout(2500);
  for (const element of await motion
    .locator("[data-reveal], [data-stagger] > *, .swing-update, .lp-bisa")
    .all()) {
    assert.ok(
      (await element.evaluate((el) => Number(getComputedStyle(el).opacity))) > 0.99,
      "Every scroll beat finishes fully visible",
    );
  }
  await motion.close();
  assert.deepEqual(errors, []);
  console.log(
    "Landing smoke passed: skip link, Indonesian locale, disabled coming-soon demos and sign-in URLs, config illustrations, labelled Discord recreations, images, three viewports, 200% text, 44px targets, hero sequence, scroll beats and reduced motion.",
  );
} finally {
  await browser.close();
}
