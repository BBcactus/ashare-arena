// 手检用：mock 管理端接口，渲染 /admin/accounts，点「删除」截确认弹窗。
import { createRequire } from "node:module";

const require = createRequire(
  "C:/Users/Administrator/AppData/Local/npm-cache/_npx/0b9ff77863cb6e9f/node_modules/index.js"
);
const { chromium } = require("playwright");

const BASE = "http://127.0.0.1:4181";
const OUT = "C:/Users/Administrator/AppData/Local/Temp/s6shots";

const ok = (data) => ({
  status: 200,
  contentType: "application/json",
  body: JSON.stringify({ code: 0, message: "ok", data }),
});

const accounts = [
  {
    account_id: 1,
    name: "张三的模拟盘",
    principal_id: 1,
    source: "manual",
    currency: "CNY",
    initial_capital: 1000000,
    cash: 812345.6,
    available_cash: 800000,
    archived: false,
    archived_at: null,
    bound_agent_ids: [],
    contest_id: null,
    owner_agent_id: null,
  },
  {
    account_id: 2,
    name: "李四的模拟盘",
    principal_id: 2,
    source: "manual",
    currency: "CNY",
    initial_capital: 500000,
    cash: 500000,
    available_cash: 500000,
    archived: false,
    archived_at: null,
    bound_agent_ids: [],
    contest_id: null,
    owner_agent_id: null,
  },
];

const me = {
  admin: {
    id: "1",
    username: "dev",
    display_name: "本地开发",
    role: "super_admin",
    status: "active",
    must_change_password: false,
    last_login_at: null,
    created_at: null,
  },
  role: { name: "super_admin", description: null },
  permissions: ["*"],
  session_id: "s6-check",
};

const browser = await chromium.launch({ channel: "msedge" });
const context = await browser.newContext({ viewport: { width: 1440, height: 900 } });
const page = await context.newPage();

await page.route("**/api/v1/admin/**", async (route) => {
  const url = new URL(route.request().url());
  const path = url.pathname.replace("/api/v1", "");
  if (path === "/admin/me") return route.fulfill(ok(me));
  if (path === "/admin/accounts") return route.fulfill(ok({ items: accounts, count: 2 }));
  if (path === "/admin/principals")
    return route.fulfill(ok({ items: [{ principal_id: 1, kind: "user", display_name: "张三" }] }));
  return route.fulfill(ok({ items: [], count: 0 }));
});

async function shot(name, width, height) {
  await page.setViewportSize({ width, height });
  await page.goto(`${BASE}/admin/accounts`, { waitUntil: "networkidle" });
  await page.waitForTimeout(600);
  await page.screenshot({ path: `${OUT}/${name}-page.png` });
  await page.getByRole("button", { name: "删除" }).first().click();
  await page.waitForTimeout(400);
  await page.screenshot({ path: `${OUT}/${name}-dialog.png` });
  await page.keyboard.press("Escape");
  await page.waitForTimeout(300);
  const stillOpen = await page.getByRole("dialog").count();
  console.log(`${name}: dialog closed after Esc = ${stillOpen === 0}`);
}

await shot("admin-1440", 1440, 900);
await shot("admin-375", 375, 812);

await browser.close();
console.log("done");
