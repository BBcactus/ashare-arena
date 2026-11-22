// npm run dev 前置检查：确保前端依赖是「完整安装」状态。
//
// 坑：npm run dev 不会自己装依赖——npm 只是把 frontend/node_modules/.bin 临时加进 PATH，
// 再执行 vite。依赖没装、或 node_modules 残缺（从别处拷来只带了包目录、缺 .bin 链接），
// 报错是「'vite' 不是内部或外部命令」，看起来像 Vite 没装，实际是依赖树不完整。
//
// 判定用 .bin/vite 命令垫片是否存在（Windows 是 vite.cmd）；缺了就地在 frontend 下
// 执行 npm install 补齐。不做全局安装——npm install -g vite 只会掩盖本机依赖不完整。

import { existsSync } from "node:fs";
import { spawnSync } from "node:child_process";
import { dirname, join } from "node:path";
import { fileURLToPath } from "node:url";

const frontendDir = dirname(dirname(fileURLToPath(import.meta.url)));
const shimName = process.platform === "win32" ? "vite.cmd" : "vite";
const shim = join(frontendDir, "node_modules", ".bin", shimName);

if (existsSync(shim)) {
  process.exit(0);
}

console.log(`[deps] 缺少 ${shim}，正在 frontend 下执行 npm install ...`);
// Windows 下 npm 是 npm.cmd，Node 不允许直接 spawn .cmd（需经 shell 解析）。
// 用单条固定命令串而不是「程序 + 参数数组 + shell」：参数不经过拼接，
// 也不会触发 Node 的 DEP0190（shell + args 不安全）警告。
const result =
  process.platform === "win32"
    ? spawnSync("npm install --no-audit --no-fund", { cwd: frontendDir, stdio: "inherit", shell: true })
    : spawnSync("npm", ["install", "--no-audit", "--no-fund"], { cwd: frontendDir, stdio: "inherit" });

if (result.error) {
  console.error(`[deps] 无法执行 npm install：${result.error.message}`);
  console.error("[deps] 请先安装 Node.js LTS（https://nodejs.org/）后重试");
  process.exit(1);
}
if (result.status !== 0) {
  console.error(`[deps] npm install 失败（退出码 ${result.status ?? result.signal}），请修好前端依赖后重试`);
  process.exit(1);
}
if (!existsSync(shim)) {
  console.error(`[deps] npm install 完成但 ${shim} 仍不存在——node_modules 状态异常，删除 frontend/node_modules 后重试`);
  process.exit(1);
}
