/**
 * 复制文本到剪贴板：安全上下文走 Clipboard API，其余走「临时 textarea + execCommand」。
 *
 * 两个现网坑（2026-12-22 复现）：
 * 1. `navigator.clipboard` 只在 https / localhost 存在；内网 / 公网明文 `http://`
 *    下它是 `undefined`，直接用会静默失效。
 * 2. 兜底路径如果只挂到 `document.body`，**在弹层里会被焦点陷阱抢走焦点**：
 *    Radix Dialog/Sheet 监听 `focusin`，一发现焦点跑到容器外就同步抢回，
 *    `execCommand("copy")` 于是复制的还是「没选中任何东西」的状态——但它**仍返回 true**，
 *    于是按钮显示「已复制」而剪贴板没变。修法：把临时节点挂进当前打开的浮层，
 *    焦点留在陷阱内部；复制完再把焦点还给原元素。
 */

const TRAP_SELECTOR =
  '[role="dialog"],[role="alertdialog"],[role="menu"],[data-radix-popper-content-wrapper]';

/** 焦点所在浮层容器：焦点陷阱只拦「跑到容器外」的焦点，节点挂进去就不会被抢。 */
export function resolveCopyHost(active: {
  closest?: (selector: string) => unknown;
} | null): HTMLElement | null {
  if (!active || typeof active.closest !== "function") return null;
  return (active.closest(TRAP_SELECTOR) as HTMLElement | null) ?? null;
}

function copyBySelection(text: string): boolean {
  if (typeof document === "undefined" || !document.body || typeof document.execCommand !== "function") {
    return false;
  }
  const active = document.activeElement as (HTMLElement & { closest?: (s: string) => unknown }) | null;
  const host = resolveCopyHost(active) ?? document.body;
  const area = document.createElement("textarea");
  area.value = text;
  area.setAttribute("readonly", "");
  area.setAttribute("aria-hidden", "true");
  area.tabIndex = -1;
  Object.assign(area.style, {
    position: "fixed",
    top: "0",
    left: "-9999px",
    width: "1px",
    height: "1px",
    padding: "0",
    border: "0",
    opacity: "0",
  });
  host.appendChild(area);
  try {
    area.focus({ preventScroll: true });
    area.select();
    // iOS / Safari：只 select() 不够，显式设置范围才会真的选中。
    area.setSelectionRange(0, text.length);
    // 焦点仍被抢走说明节点没落在陷阱容器里，这次复制必然拿不到内容，直接判失败，
    // 让调用方提示「手动选择文本复制」，不要给出假的「已复制」。
    if (document.activeElement !== area) {
      return false;
    }
    return document.execCommand("copy");
  } catch {
    return false;
  } finally {
    if (area.parentNode === host) {
      host.removeChild(area);
    }
    if (active && typeof active.focus === "function") {
      try {
        active.focus({ preventScroll: true });
      } catch {
        // 原元素可能已经卸载：忽略
      }
    }
  }
}

/** 复制文本；返回 `false` 表示没复制成功（调用方要如实告诉用户，不要静默当成功）。 */
export async function copyText(value: string): Promise<boolean> {
  const text = typeof value === "string" ? value : String(value ?? "");
  if (!text) {
    return false;
  }
  if (typeof navigator !== "undefined" && navigator.clipboard?.writeText) {
    try {
      await navigator.clipboard.writeText(text);
      return true;
    } catch {
      // 权限被拒 / 非安全上下文：落到 selection 兜底
    }
  }
  return copyBySelection(text);
}
