import { readFile } from "node:fs/promises";
import ts from "typescript";

/**
 * 测试专用：把 .tsx 现场转译成 data: 模块再 import。
 * node --test 只剥离 TS、不处理 JSX，浏览器组件测试需要这一步；
 * `rewrites` 把别名与裸模块名换成绝对 URL，data: 模块没有 node_modules 解析基准。
 */
export async function importTsx<T>(
  file: URL,
  rewrites: Record<string, string> = {},
): Promise<T> {
  const source = await readFile(file, "utf8");
  let output = ts.transpileModule(source, {
    compilerOptions: {
      jsx: ts.JsxEmit.ReactJSX,
      module: ts.ModuleKind.ESNext,
      target: ts.ScriptTarget.ES2022,
    },
  }).outputText;
  for (const [specifier, target] of Object.entries(rewrites)) {
    output = output.split(JSON.stringify(specifier)).join(JSON.stringify(target));
  }
  return (await import(
    `data:text/javascript;base64,${Buffer.from(output).toString("base64")}`
  )) as T;
}

/** 常用重写：react 运行时与 `@/lib/utils`。 */
export function commonRewrites(utilsUrl: URL): Record<string, string> {
  return {
    "react/jsx-runtime": import.meta.resolve("react/jsx-runtime"),
    react: import.meta.resolve("react"),
    "@/lib/utils": utilsUrl.href,
  };
}

/** 把一段 ESM 源码变成可 import 的 data: 模块地址。 */
export function moduleUrl(source: string): string {
  return `data:text/javascript;base64,${Buffer.from(source).toString("base64")}`;
}
