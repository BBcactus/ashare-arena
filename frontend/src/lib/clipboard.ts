/**
 * 复制文本到剪贴板，带非安全上下文兜底。
 *
 * `navigator.clipboard` 只在 https / localhost 存在；内网 `http://172.16.84.137`
 * 下它是 `undefined`，「复制密码」按钮会静默失效或抛未处理异常。兜底走
 * 隐藏 textarea + `document.execCommand("copy")`（老 API，但在 http 下可用）。
 */
export async function copyText(value: string): Promise<boolean> {
  if (typeof navigator !== "undefined" && navigator.clipboard?.writeText) {
    try {
      await navigator.clipboard.writeText(value);
      return true;
    } catch {
      // 落到兜底路径
    }
  }
  if (typeof document === "undefined") {
    return false;
  }
  const area = document.createElement("textarea");
  area.value = value;
  area.setAttribute("readonly", "");
  area.style.position = "fixed";
  area.style.top = "-1000px";
  area.style.opacity = "0";
  document.body.appendChild(area);
  try {
    area.select();
    return document.execCommand("copy");
  } catch {
    return false;
  } finally {
    document.body.removeChild(area);
  }
}
