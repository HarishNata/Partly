// Frontend smoke test: loads the page against stubbed API responses and checks the listing
// actions. Run: node frontend/tests/smoke.mjs <base-url>  (needs the `playwright` package).
// backend/tests/test_frontend.py runs it with a static server.
import { createRequire } from "node:module";
const require = createRequire(import.meta.url);
const { chromium } = require("playwright");

const base = process.argv[2];
const listing = (id, title, extra) => ({
  id, title, address: title, street: title, unit: null, city: "Columbus", state: "OH", zip: null,
  neighborhood: "Campus", lat: 40, lng: -83, beds: 2, baths: 1, sqft: null, property_type: null,
  rent: 1000, rent_per_person: null, effective_rent: 1000, rent_per_person_est: 500,
  available_date: null, is_available: true, lease_term: null, description: null, amenities: [],
  photos: [], url: `https://example.test/${id}`, source: "osu_offcampus", source_label: "OSU Off-Campus",
  sources: [{ source: "osu_offcampus", active: true }], commute: { walk: 5, bike: 2, drive: 2 },
  commute_method: "estimate", first_seen: "2026-12-01T00:00:00", days_listed: 0, active: true, ...extra,
});
const results = [
  listing(1, "Owned Place", { landlord: { name: "S&G Properties", phone: "614-395-1993", email: null } }),
  listing(2, "Sublet No Owner", { landlord: null }),
  listing(3, "Bad URL No Owner", { landlord: null, url: "javascript:alert(1)" }),
];
const meta = {
  market: { key: "columbus", name: "Ohio State / Columbus",
            destinations: [{ key: "osu_union", name: "Ohio Union, 1739 N High St", lat: 40, lng: -83 }] },
  active_units: 3, commute_provider: "estimate",
  sources: { osu_offcampus: { label: "OSU Off-Campus", finished_at: "2026-12-01T00:00:00" } },
};

const failures = [];
const check = (cond, msg) => { if (!cond) failures.push(msg); };
const browser = await chromium.launch();
try {
  const page = await browser.newPage();
  const errors = [];
  page.on("pageerror", (e) => errors.push(e.message));
  await page.route("**/api/meta", (r) => r.fulfill({ json: meta }));
  await page.route("**/api/listings?**", (r) => r.fulfill({ json: { total: 3, offset: 0, limit: 300, results } }));
  await page.goto(base, { waitUntil: "networkidle" });
  await page.waitForFunction(() => !/Finding/.test(document.getElementById("headline").textContent));

  const card = (t) => page.locator("article.card", { hasText: t }).first();
  check(await card("Owned Place").locator("[data-act=message]").count() === 1, "owned listing: Message landlord button");
  check(await card("Owned Place").locator("a.btn").count() === 0, "owned listing: no View listing link");

  const view = card("Sublet No Owner").locator("a.btn");
  check(await view.count() === 1, "owner-less listing: View listing link");
  check((await view.getAttribute("href")) === "https://example.test/2", "View listing points at the source URL");
  check((await view.getAttribute("target")) === "_blank" && /noopener/.test(await view.getAttribute("rel")),
        "View listing opens in a new tab with rel=noopener");
  check(await card("Sublet No Owner").locator("[data-act=message]").count() === 0, "owner-less listing: no Message button");

  const bad = card("Bad URL No Owner");
  check(await bad.locator("a[href^='javascript:']").count() === 0, "javascript: URL is never a link");
  check(/Owner not listed/.test(await bad.innerText()), "unsafe URL falls back to 'Owner not listed'");

  check(errors.length === 0, `no page errors (${errors.join("; ")})`);
} finally {
  await browser.close();
}
if (failures.length) {
  console.error("FAILED:\n- " + failures.join("\n- "));
  process.exit(1);
}
console.log("frontend smoke: ok");
