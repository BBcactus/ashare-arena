import { spawnSync } from "node:child_process";
import fs from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";
const dir = path.dirname(fileURLToPath(import.meta.url));
const cli = process.env.ORCA_CLI_COMMAND;
if (!cli) throw new Error("Run inside Orca with ORCA_CLI_COMMAND.");
function orca(...args) {
  const result = spawnSync(cli, [...args, "--json"], { encoding: "utf8" });
  const data = JSON.parse(result.stdout);
  if (!data.ok) throw new Error(JSON.stringify(data));
  return data.result;
}
const page = process.argv[2];
if (!page) throw new Error("Pass an Orca browserPageId.");
const expression = `Array.from(document.querySelectorAll('[data-slot=card]')).map(c=>{
  const h=c.querySelector(':scope > [data-slot=card-header]');
  const b=c.querySelector(':scope > [data-slot=card-content]');
  return { title:h?.innerText.slice(0,50), header:h&&{left:getComputedStyle(h).paddingLeft,top:getComputedStyle(h).paddingTop,bottom:getComputedStyle(h).paddingBottom}, body:b&&{left:getComputedStyle(b).paddingLeft,right:getComputedStyle(b).paddingRight,top:getComputedStyle(b).paddingTop},gap:h&&b?b.getBoundingClientRect().top-h.getBoundingClientRect().bottom:null };
})`;
const results = [];
for (const [name, route] of [["market", "/market"], ["sectors", "/market/sectors"], ["admin", "/reports/frontend-s3/visual-admin.html"]]) {
  orca("goto", "--page", page, "--url", "http://127.0.0.1:5183" + route);
  orca("wait", "--page", page, "--selector", "[data-slot=card-header]");
  if (name === "sectors") {
    orca("wait", "--page", page, "--text", "元件");
    orca("wait", "--page", page, "--text", "成分股");
  }
  for (const width of [375, 1440]) {
    orca("viewport", "--page", page, "--width", String(width), "--height", "1000");
    const metrics = orca("eval", "--page", page, "--expression", expression);
    const shot = orca("screenshot", "--page", page);
    fs.copyFileSync(shot.path, path.join(dir, name + "-" + width + ".png"));
    results.push({ page: name, width, origin: metrics.origin, cards: JSON.parse(metrics.result) });
    fs.writeFileSync(path.join(dir, "visual-metrics.json"), JSON.stringify(results, null, 2) + "\n");
    console.log(name + " " + width + ": captured");
  }
}
fs.writeFileSync(path.join(dir, "visual-metrics.json"), JSON.stringify(results, null, 2) + "\n");
for (const [name, route, title] of [["market", "/market", "连板梯队"], ["sectors", "/market/sectors", "板块榜"]]) {
  orca("goto", "--page", page, "--url", "http://127.0.0.1:5183" + route);
  orca("viewport", "--page", page, "--width", "375", "--height", "1000");
  orca("wait", "--page", page, "--selector", "[data-slot=card-header]");
  if (name === "sectors") orca("wait", "--page", page, "--text", "成分股");
  orca("eval", "--page", page, "--expression", name === "sectors"
    ? "Array.from(document.querySelectorAll('[data-slot=card-header]')).at(-1).scrollIntoView({block:'center'})"
    : "Array.from(document.querySelectorAll('[data-slot=card-header]')).find(h=>h.innerText.includes(" + JSON.stringify(title) + ")).scrollIntoView({block:'center'})");
  const shot = orca("screenshot", "--page", page);
  fs.copyFileSync(shot.path, path.join(dir, name + "-375-scrolled.png"));
}
