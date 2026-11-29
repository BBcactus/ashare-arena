import fs from "node:fs";
import path from "node:path";
import { spawnSync } from "node:child_process";
import { fileURLToPath } from "node:url";
const dir = path.dirname(fileURLToPath(import.meta.url));
const root = path.resolve(dir, "../..");
for (const gate of ["typecheck", "lint", "build", "test", "lint:card-spacing"]) {
  const result = spawnSync(process.platform === "win32" ? "npm.cmd" : "npm", ["run", gate], {
    cwd: root, shell: process.platform === "win32", encoding: "utf8",
    env: { ...process.env, NO_COLOR: "1" },
  });
  const log = "> npm run " + gate + "\n" + result.stdout + result.stderr + "\nexit " + result.status + "\n";
  fs.writeFileSync(path.join(dir, gate.replaceAll(":", "-") + ".log"), log);
  console.log(gate + ": exit " + result.status);
  if (result.status !== 0) process.exit(result.status ?? 1);
}
// A regression probe proves line numbers, aliases, responsive padding and dynamic props fail.
const probe = path.join(root, "src", "__card_spacing_probe.tsx");
if (fs.existsSync(probe)) throw new Error("Probe path already exists.");
try {
  fs.writeFileSync(probe, [
    'import { CardHeader as Header, CardContent } from "@/components/ui/card";',
    'const probe = <><Header className="pb-3" /><CardContent className="sm:px-2" />',
    '<CardContent className={classes} /><CardContent style={{ padding: 0 }} /></>;',
  ].join("\n"));
  const result = spawnSync(process.execPath, ["scripts/lint-card-spacing.mjs"], { cwd: root, encoding: "utf8" });
  const output = result.stdout + result.stderr;
  fs.writeFileSync(path.join(dir, "scanner-negative.log"), output + "\nexit " + result.status + " (expected 1)\n");
  if (result.status !== 1 || !output.includes("__card_spacing_probe.tsx:2") || !output.includes("4 violations")) throw new Error("Negative scanner probe failed.");
  console.log("scanner negative probe: exit 1 as expected; 4 violations");
} finally {
  fs.unlinkSync(probe);
}
