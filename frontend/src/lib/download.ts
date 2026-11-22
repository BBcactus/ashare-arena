/**
 * 文件下载：Blob → 临时对象 URL → 隐藏 anchor。
 *
 * 不用 `window.open(url)`：带 Cookie 会话的接口在新区里还要再走一次鉴权，
 * 且后端 400（比如导出行数超上限）会变成一页 JSON。
 */
export function saveBlob(blob: Blob, filename: string) {
  const url = URL.createObjectURL(blob);
  const anchor = document.createElement("a");
  anchor.href = url;
  anchor.download = filename;
  anchor.rel = "noopener";
  document.body.append(anchor);
  anchor.click();
  anchor.remove();
  // 立刻 revoke 在部分浏览器会取消尚未开始的下载，留一拍再清
  window.setTimeout(() => URL.revokeObjectURL(url), 1000);
}
