/**
 * 前端 UUID（request-id / 幂等键用）。
 *
 * `crypto.randomUUID()` 只在**安全上下文**（https 或 localhost）才有；内网用
 * `http://172.16.84.137` 打开后台时它是 `undefined`，渲染期直接调会在 React
 * 树里抛 `crypto.randomUUID is not a function`——2026-12-09 比赛管理页整页
 * 崩掉就是这个原因。
 *
 * 这里的值只做前端幂等键/请求号，不需要密码学强度：优先用浏览器实现，
 * 没有就退化成 getRandomValues，再没有就 Math.random。
 */
export function newUuid(): string {
  const webCrypto = typeof globalThis.crypto !== "undefined" ? globalThis.crypto : undefined;
  if (webCrypto && typeof webCrypto.randomUUID === "function") {
    return webCrypto.randomUUID();
  }
  const bytes = new Uint8Array(16);
  if (webCrypto && typeof webCrypto.getRandomValues === "function") {
    webCrypto.getRandomValues(bytes);
  } else {
    for (let index = 0; index < bytes.length; index += 1) {
      bytes[index] = Math.floor(Math.random() * 256);
    }
  }
  bytes[6] = (bytes[6] & 0x0f) | 0x40; // version 4
  bytes[8] = (bytes[8] & 0x3f) | 0x80; // variant 10xx
  const hex = Array.from(bytes, (byte) => byte.toString(16).padStart(2, "0")).join("");
  return `${hex.slice(0, 8)}-${hex.slice(8, 12)}-${hex.slice(12, 16)}-${hex.slice(16, 20)}-${hex.slice(20)}`;
}
