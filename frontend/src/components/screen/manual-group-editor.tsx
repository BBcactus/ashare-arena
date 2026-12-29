/**
 * 已存手工分组的就地编辑（S11）：改条件 / 增删 / 排序 / and-or，改完把组定义写回 localStorage，
 * `ScreenResultView` 的 queryKey 变了就自动重查——不需要再开一次弹窗。
 */
import { useState } from "react";

import { Button } from "@/components/ui/button";
import { SegmentedControl } from "@/components/ui/segmented-control";
import {
  AddConditionPicker,
  ConditionEditor,
  SectorKindControl,
  defaultCondition,
} from "@/components/screen/condition-editor";
import { conditionIssue, moveCondition } from "@/lib/screen-conditions";
import type { ScreenCondition, ScreenFieldSpec } from "@/lib/screen-types";

const LOGIC_OPTIONS = [
  { value: "and" as const, label: "全部满足" },
  { value: "or" as const, label: "任一满足" },
];

export function ManualGroupEditor({
  conditions: initial,
  logic: initialLogic,
  sectorKind: initialSectorKind,
  fields,
  onSave,
  onCancel,
}: {
  conditions: ScreenCondition[];
  logic: "and" | "or";
  sectorKind?: "concept" | "industry";
  fields: Map<string, ScreenFieldSpec>;
  onSave: (
    conditions: ScreenCondition[],
    logic: "and" | "or",
    sectorKind: "concept" | "industry",
  ) => void;
  onCancel: () => void;
}) {
  const [conditions, setConditions] = useState(initial);
  const [logic, setLogic] = useState<"and" | "or">(initialLogic);
  const [sectorKind, setSectorKind] = useState<"concept" | "industry">(initialSectorKind ?? "concept");
  const issues = conditions
    .map((condition) => conditionIssue(fields.get(condition.field), condition))
    .filter((issue): issue is string => Boolean(issue));

  return (
    <div className="flex flex-col gap-2 rounded-md border bg-muted/30 p-2">
      <div className="flex flex-wrap items-center gap-2">
        <SegmentedControl
          options={LOGIC_OPTIONS}
          value={logic}
          onValueChange={(next) => setLogic(next)}
        />
        <SectorKindControl
          conditions={conditions}
          fields={fields}
          value={sectorKind}
          onChange={setSectorKind}
        />
        <AddConditionPicker
          fields={[...fields.values()]}
          onAdd={(spec) => setConditions((prev) => [...prev, defaultCondition(spec)])}
        />
      </div>
      {conditions.length === 0 ? (
        <span className="px-1 text-xs text-muted-foreground">还没有条件</span>
      ) : (
        <ConditionEditor
          conditions={conditions}
          fields={fields}
          onChange={(index, next) =>
            setConditions((prev) => prev.map((item, i) => (i === index ? next : item)))
          }
          onRemove={(index) => setConditions((prev) => prev.filter((_, i) => i !== index))}
          onMove={(index, delta) => setConditions((prev) => moveCondition(prev, index, delta))}
        />
      )}
      {issues.length > 0 ? (
        <span className="text-xs text-destructive">{issues[0]}</span>
      ) : null}
      <div className="flex justify-end gap-2">
        <Button variant="ghost" size="sm" onClick={onCancel}>
          取消
        </Button>
        <Button
          size="sm"
          disabled={conditions.length === 0 || issues.length > 0}
          onClick={() => onSave(conditions, logic, sectorKind)}
        >
          保存
        </Button>
      </div>
    </div>
  );
}
