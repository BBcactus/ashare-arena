/**
 * 孤儿账户归档的确认影响面（数据健康页 · 归档弹窗正文）。
 *
 * 口径对齐旧页：只写 `archived_at`，不删除任何行；预览阶段把现金/冻结/持仓/账户数
 * 与 `deletes_rows` 摊开给二次确认看，`allowed=false` 时把后端拒绝原因显式展示为
 * 可见文案（不靠 title），确认按钮由 `ConfirmDialog.confirmDisabled` 锁住。
 */
import type { AdminArchiveResult } from "@/lib/admin-api";
import { KeyValueList } from "../../ui/key-value-list";

export function ArchiveImpact({
  result,
}: {
  readonly result: AdminArchiveResult;
}) {
  const preview = result.preview;
  return (
    <div className="space-y-3">
      <p>只写 archived_at，不删除任何一行；资金与流水都留着，可恢复。</p>
      <KeyValueList
        items={[
          {
            label: "归属",
            value: `${preview.name || "未命名"} · principal ${preview.principal_id ?? "缺失"}`,
          },
          { label: "现金", value: `¥${preview.cash}`, mono: true },
          { label: "冻结", value: `¥${preview.frozen_cash}`, mono: true },
          {
            label: "未平仓持仓",
            value: preview.open_positions.length,
            mono: true,
          },
          {
            label: "有效账户",
            value: `${preview.active_accounts_before} → ${preview.active_accounts_after}`,
          },
          {
            label: "删除行数",
            value: preview.deletes_rows ? "有" : "0",
          },
        ]}
      />
      {!result.allowed ? (
        <p
          data-slot="archive-refusal"
          role="alert"
          className="text-sm text-destructive"
        >
          {result.refusal ?? "当前不能归档该账户"}
        </p>
      ) : null}
    </div>
  );
}

export default ArchiveImpact;
