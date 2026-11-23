/**
 * 打法多选的纯函数（item 122）。
 *
 * 规则只有一条：**主用只有一个，附加清单里不能出现主用**。主用可以暂时为空
 * （只留参考、不指定主用），后端会回一条「附加不参与 prompt 与风控」的 warning。
 */

/** 勾选/取消一个附加打法；取消主用时不在这里动主，由调用方决定是否清主。 */
export function togglePlaybookSelection(
  selectedIds: number[],
  playbookId: number,
): number[] {
  if (selectedIds.includes(playbookId)) {
    return selectedIds.filter((id) => id !== playbookId);
  }
  return [...selectedIds, playbookId];
}

/** 界面上的「已选」= 附加 ∪ 主；主没选时也要显示星标，所以两处都要合。 */
export function mergeSelectedIds(
  additionalIds: number[],
  mainId: number | null,
): number[] {
  const merged = mainId == null ? additionalIds : [...additionalIds, mainId];
  return Array.from(new Set(merged));
}

/** 提交前剔除与主重复的附加 id（后端还会再归一一次，这里只是不制造无意义的 warning）。 */
export function withoutMain(
  additionalIds: number[],
  mainId: number | null,
): number[] {
  return mainId == null
    ? additionalIds
    : additionalIds.filter((id) => id !== mainId);
}
