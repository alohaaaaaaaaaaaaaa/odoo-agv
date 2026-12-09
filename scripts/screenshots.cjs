const { chromium } = require("@playwright/test");

const BASE = process.env.ODOO_URL || "http://localhost:8069";
const DB = process.env.ODOO_DB || "";
const OUT = process.env.OUT_DIR || "assets";
const SUFFIX = process.env.SUFFIX || "";
const action = (xmlid) => `${BASE}/odoo/action-odoo_agv.${xmlid}`;

async function login(page) {
  const db = DB ? `?db=${DB}` : "";
  await page.goto(`${BASE}/web/login${db}`, { waitUntil: "domcontentloaded" });
  await page.fill("input[name='login']", process.env.ODOO_USER || "admin");
  await page.fill("input[name='password']", process.env.ODOO_PASSWORD || "admin");
  await page.click("button[type='submit']");
  await page.waitForURL(/\/odoo/, { timeout: 20000 });
}

async function settle(page) {
  await page.waitForSelector(".o_action_manager > *", { timeout: 15000 }).catch(() => {});
  await page.waitForTimeout(1800);
}

async function shot(page, name) {
  await settle(page);
  await page.screenshot({ path: `${OUT}/odoo-${name}${SUFFIX}.png` });
  console.log("shot", name);
}

async function openCard(page, ref) {
  await page.locator(".agv-kanban .o_kanban_record", { hasText: ref }).first().click();
}

async function main() {
  const browser = await chromium.launch();
  const page = await browser.newPage({ viewport: { width: 1440, height: 1000 } });
  await login(page);

  await page.goto(action("action_agv_dashboard"));
  await shot(page, "dashboard");

  await page.goto(action("action_agv_task_all"));
  await shot(page, "tasks");

  await page.goto(action("action_agv_task_all"));
  await settle(page);
  await openCard(page, process.env.DONE_REF || "WH/INT/00004");
  await shot(page, "task-detail");

  await page.goto(action("action_agv_task_attention"));
  await shot(page, "exceptions");

  await page.goto(action("action_agv_task_attention"));
  await settle(page);
  await openCard(page, process.env.STUCK_REF || "WH/INT/00003");
  await shot(page, "exception-detail");

  await page.goto(action("action_agv_location_map_page"));
  await shot(page, "mapping");

  await page.goto(action("action_agv_settings_page"));
  await shot(page, "settings");

  await browser.close();
}

main().catch((error) => {
  console.error(error);
  process.exit(1);
});
