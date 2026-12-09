const { chromium } = require("@playwright/test");

const BASE = process.env.ODOO_URL || "http://localhost:8069";
const DB = process.env.ODOO_DB || "";
const LANG = process.env.ODOO_LANG || "";
const action = (xmlid) => `${BASE}/odoo/action-odoo_agv.${xmlid}`;

const EXPECT = {
  en_US: { menu: "Transport", untranslated: /[一-鿿]{2,}/ },
  zh_CN: { menu: "搬运", untranslated: /\b(Needs attention|Transport tasks|Location mapping|Issue history|Auto-dispatch|Waiting for vehicle|Not resolved)\b/ },
};

async function login(page) {
  const db = DB ? `?db=${DB}` : "";
  await page.goto(`${BASE}/web/login${db}`, { waitUntil: "domcontentloaded" });
  await page.fill("input[name='login']", process.env.ODOO_USER || "admin");
  await page.fill("input[name='password']", process.env.ODOO_PASSWORD || "admin");
  await page.click("button[type='submit']");
  await page.waitForURL(/\/odoo/, { timeout: 20000 });
  await page.waitForTimeout(1500);
}

const steps = [
  ["home", action("action_agv_dashboard")],
  ["home: banner", action("action_agv_dashboard"), ".agv-banner"],
  ["home: stat", action("action_agv_dashboard"), ".agv-stat"],
  ["home: recent row", action("action_agv_dashboard"), ".agv-panel .agv-row"],
  ["attention", action("action_agv_task_attention")],
  ["tasks", action("action_agv_task_all")],
  ["tasks: open card", action("action_agv_task_all"), ".agv-kanban .o_kanban_record"],
  ["tasks: list", `${action("action_agv_task_all")}?view_type=list`],
  ["mapping", action("action_agv_location_map_page")],
  ["mapping: open row", action("action_agv_location_map_page"), ".agv-set-row.is-link"],
  ["settings", action("action_agv_settings_page")],
  ["history", action("action_agv_exception_history_page")],
  ["history: open row", action("action_agv_exception_history_page"), ".agv-set-row.is-link"],
];

async function main() {
  const browser = await chromium.launch();
  const page = await browser.newPage({ viewport: { width: 1440, height: 900 } });
  const errors = [];
  page.on("pageerror", (e) => errors.push(e.message));
  page.on("console", (m) => m.type() === "error" && errors.push(m.text()));

  await login(page);
  const expect = EXPECT[LANG];
  let failed = 0;
  for (const [name, url, selector] of steps) {
    const before = errors.length;
    await page.goto(url, { waitUntil: "domcontentloaded" });
    await page.waitForTimeout(2000);
    if (selector) {
      const el = page.locator(selector).first();
      if (await el.count()) {
        await el.click();
        await page.waitForTimeout(1500);
      } else {
        console.log("SKIP", name, "(nothing to click)");
        continue;
      }
    }
    const problems = errors.slice(before).map((e) => e.slice(0, 140));
    if (expect) {
      const brand = (await page.locator(".o_menu_brand").first().innerText().catch(() => "")).trim();
      if (brand !== expect.menu) {
        problems.push(`menu shows "${brand}", expected "${expect.menu}"`);
      }
      const text = await page.locator(".o_action_manager").first().innerText().catch(() => "");
      const leak = text.match(expect.untranslated);
      if (leak) {
        problems.push(`untranslated text: "${leak[0]}"`);
      }
    }
    if (problems.length) failed += 1;
    console.log(problems.length ? "FAIL" : "PASS", LANG ? `[${LANG}]` : "", name, problems[0] || "");
  }
  await browser.close();
  process.exit(failed ? 1 : 0);
}

main().catch((e) => {
  console.error("FAILED", e.message);
  process.exit(1);
});
