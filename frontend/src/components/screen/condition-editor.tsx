/**
 * 指标条件区（design §7.2/§7.3）：把 `conditions[]` 渲染成「字段 算子 值」可改行。
 *
 * 字段、算子、枚举值一律来自 `/screen/fields` 目录（不硬编码字段清单）：
 * - 目录里没有 / P2 / `queryable=false` 的字段整行置灰、算子与值不可改，`conditionIssue` 会拦查询；
 * - `ratio` 用百分数编辑、`multiple` 保持倍数、金额按亿——换算只有 `screen-conditions` 一份实现。
 */
import { useEffect, useState } from "react";
import { ArrowDown, ArrowUp, ChevronDown, X } from "lucide-react";

import { Button } from "@/components/ui/button";
import {
  DropdownMenu,
  DropdownMenuContent,
  DropdownMenuItem,
  DropdownMenuLabel,
  DropdownMenuSeparator,
  DropdownMenuTrigger,
} from "@/components/ui/dropdown-menu";
import { Input } from "@/components/ui/input";
import { SegmentedControl } from "@/components/ui/segmented-control";
import {
  conditionIssue,
  editableNumber,
  enumValueFromLabel,
  EXPR_OPS,
  fieldUnavailableReason,
  formatConditionValue,
  numberFromEditable,
  OP_LABEL,
  trimNumber,
  unitSuffix,
} from "@/lib/screen-conditions";
import { fieldMetaLabel } from "@/lib/screen-catalog";
import type { ScreenCondition, ScreenFieldSpec } from "@/lib/screen-types";

const SECTOR_KIND_OPTIONS = [
  { value: "concept" as const, label: "概念板块" },
  { value: "industry" as const, label: "行业板块" },
];

/** 条件里是否用到了板块聚合字段（`sector_*`）——只有这时才需要选概念/行业作用域。 */
export function usesSectorFields(
  conditions: ScreenCondition[],
  fields: Map<string, ScreenFieldSpec>,
): boolean {
  return conditions.some((condition) => {
    const sector = fields.get(condition.field)?.params?.sector;
    return Boolean(sector && (sector.kind_enum?.length ?? 0) > 0);
  });
}

/** 板块字段的作用域（概念/行业）。没有板块条件时什么都不渲染。 */
export function SectorKindControl({
  conditions,
  fields,
  value,
  onChange,
}: {
  conditions: ScreenCondition[];
  fields: Map<string, ScreenFieldSpec>;
  value: "concept" | "industry";
  onChange: (kind: "concept" | "industry") => void;
}) {
  if (!usesSectorFields(conditions, fields)) return null;
  return (
    <SegmentedControl
      options={SECTOR_KIND_OPTIONS}
      value={value}
      onValueChange={onChange}
    />
  );
}

/** 一行条件。`spec` 缺失 = 目录里没有（老字段/P2/拼错），整行置灰。 */
export function ConditionEditor({
  conditions,
  fields,
  onChange,
  onRemove,
  onMove,
  readOnly = false,
}: {
  conditions: ScreenCondition[];
  fields: Map<string, ScreenFieldSpec>;
  onChange: (index: number, condition: ScreenCondition) => void;
  onRemove: (index: number) => void;
  /** 上/下移（-1/+1）；不传则不渲染排序按钮（只读展示、结果摘要）。 */
  onMove?: (index: number, delta: -1 | 1) => void;
  readOnly?: boolean;
}) {
  return (
    <div className="flex flex-wrap gap-2">
      {conditions.map((condition, index) => {
        const spec = fields.get(condition.field);
        const unavailable = spec ? fieldUnavailableReason(spec) : null;
        const disabled = readOnly || !spec || unavailable !== null;
        const issue = conditionIssue(spec, condition);
        const label = spec?.label ?? condition.label ?? condition.field;
        return (
          <div
            key={`${condition.field}-${index}`}
            className={
              "flex min-w-0 flex-wrap items-center gap-1.5 rounded-md border bg-background px-2 py-1 text-sm " +
              (disabled ? "opacity-50" : "")
            }
            title={spec?.description || condition.field}
          >
            <span className="max-w-28 truncate font-medium">{label}</span>
            <OpPicker
              spec={spec}
              value={condition.op}
              ops={condition.expr ? EXPR_OPS : undefined}
              disabled={disabled}
              onChange={(op) => onChange(index, { ...condition, op })}
            />
            <ValueEditor
              spec={spec}
              condition={condition}
              fields={fields}
              disabled={disabled}
              onChange={(value) => onChange(index, { ...condition, value })}
            />
            {condition.amp_cap !== null && condition.amp_cap !== undefined ? (
              <span className="text-xs text-muted-foreground">
                振幅上限 {trimNumber(condition.amp_cap * 100)}%
              </span>
            ) : null}
            {!readOnly && onMove && conditions.length > 1 ? (
              <span className="flex items-center">
                <Button
                  variant="ghost"
                  size="icon"
                  className="size-6"
                  disabled={index === 0}
                  aria-label={`上移条件 ${label}`}
                  onClick={() => onMove(index, -1)}
                >
                  <ArrowUp className="size-3" />
                </Button>
                <Button
                  variant="ghost"
                  size="icon"
                  className="size-6"
                  disabled={index === conditions.length - 1}
                  aria-label={`下移条件 ${label}`}
                  onClick={() => onMove(index, 1)}
                >
                  <ArrowDown className="size-3" />
                </Button>
              </span>
            ) : null}
            {!readOnly ? (
              <Button
                variant="ghost"
                size="icon"
                className="size-6"
                aria-label={`删除条件 ${label}`}
                onClick={() => onRemove(index)}
              >
                <X className="size-3.5" />
              </Button>
            ) : null}
            {issue && !disabled ? (
              <span className="basis-full text-[11px] text-destructive">{issue}</span>
            ) : null}
          </div>
        );
      })}
    </div>
  );
}

function OpPicker({
  spec,
  value,
  ops: opsOverride,
  disabled,
  onChange,
}: {
  spec: ScreenFieldSpec | undefined;
  value: string;
  /** 字段对字段比较只允许有序比较；不传时用目录里该字段的算子。 */
  ops?: readonly string[];
  disabled: boolean;
  onChange: (op: string) => void;
}) {
  const ops = opsOverride ?? spec?.ops ?? [];
  return (
    <DropdownMenu>
      <DropdownMenuTrigger asChild>
        <Button variant="ghost" size="sm" disabled={disabled || ops.length === 0} className="h-6 px-1.5">
          {OP_LABEL[value] ?? value}
          <ChevronDown className="size-3 opacity-60" />
        </Button>
      </DropdownMenuTrigger>
      <DropdownMenuContent align="start" className="max-h-64 overflow-y-auto">
        {ops.map((op) => (
          <DropdownMenuItem key={op} onSelect={() => onChange(op)}>
            {OP_LABEL[op] ?? op}
          </DropdownMenuItem>
        ))}
      </DropdownMenuContent>
    </DropdownMenu>
  );
}

function ValueEditor({
  spec,
  condition,
  fields,
  disabled,
  onChange,
}: {
  spec: ScreenFieldSpec | undefined;
  condition: ScreenCondition;
  fields: Map<string, ScreenFieldSpec>;
  disabled: boolean;
  onChange: (value: unknown) => void;
}) {
  if (condition.expr) {
    const rhsLabel = fields.get(condition.expr)?.label ?? condition.expr;
    const multiplier = Number(condition.value ?? 1);
    return (
      <span className="tabular-nums text-muted-foreground">
        {rhsLabel}
        {Number.isFinite(multiplier) && multiplier !== 1 ? ` × ${trimNumber(multiplier)}` : ""}
      </span>
    );
  }
  if (!spec || disabled) {
    return <span className="tabular-nums text-muted-foreground">{formatConditionValue(spec, condition.value)}</span>;
  }
  if (condition.op === "between" || condition.op === "in" || condition.op === "not_in") {
    return <ListValueInput spec={spec} condition={condition} onChange={onChange} />;
  }
  if (spec.type === "bool") {
    return (
      <DropdownMenu>
        <DropdownMenuTrigger asChild>
          <Button variant="outline" size="sm" className="h-6 px-1.5">
            {condition.value ? "是" : "否"}
            <ChevronDown className="size-3 opacity-60" />
          </Button>
        </DropdownMenuTrigger>
        <DropdownMenuContent align="start">
          <DropdownMenuItem onSelect={() => onChange(true)}>是</DropdownMenuItem>
          <DropdownMenuItem onSelect={() => onChange(false)}>否</DropdownMenuItem>
        </DropdownMenuContent>
      </DropdownMenu>
    );
  }
  const enumValues = spec.params?.enum ?? [];
  if (spec.type === "enum" && enumValues.length > 0) {
    return (
      <DropdownMenu>
        <DropdownMenuTrigger asChild>
          <Button variant="outline" size="sm" className="h-6 px-1.5">
            {formatConditionValue(spec, condition.value)}
            <ChevronDown className="size-3 opacity-60" />
          </Button>
        </DropdownMenuTrigger>
        <DropdownMenuContent align="start" className="max-h-64 overflow-y-auto">
          {enumValues.map((option) => (
            <DropdownMenuItem key={option} onSelect={() => onChange(option)}>
              {formatConditionValue(spec, option)}
            </DropdownMenuItem>
          ))}
        </DropdownMenuContent>
      </DropdownMenu>
    );
  }
  if (spec.type === "string" || spec.type === "enum" || spec.type === "time") {
    return <TextValueInput spec={spec} condition={condition} onChange={onChange} />;
  }
  return <NumberValueInput spec={spec} condition={condition} onChange={onChange} />;
}

function NumberValueInput({
  spec,
  condition,
  onChange,
}: {
  spec: ScreenFieldSpec;
  condition: ScreenCondition;
  onChange: (value: unknown) => void;
}) {
  const [text, setText] = useState(() => editableNumber(spec.unit, condition.value));
  useEffect(() => {
    // 外部（轮询/重试）改了值才回写；用户正在输入的等价文本（如 "5.0"）不重置光标。
    if (numberFromEditable(spec.unit, text) !== condition.value) {
      setText(editableNumber(spec.unit, condition.value));
    }
  }, [condition.value, spec.unit, text]);
  return (
    <div className="flex items-center gap-1">
      <Input
        aria-label={`${spec.label} 参数`}
        inputMode="decimal"
        className="h-6 w-20 px-1.5 text-right tabular-nums"
        value={text}
        onChange={(event) => {
          const next = event.target.value;
          setText(next);
          const parsed = numberFromEditable(spec.unit, next);
          if (parsed !== null) onChange(parsed);
        }}
        onBlur={() => {
          if (numberFromEditable(spec.unit, text) === null) onChange(null);
        }}
      />
      <span className="text-xs text-muted-foreground">{unitSuffix(spec)}</span>
    </div>
  );
}

function TextValueInput({
  spec,
  condition,
  onChange,
}: {
  spec: ScreenFieldSpec;
  condition: ScreenCondition;
  onChange: (value: unknown) => void;
}) {
  const [text, setText] = useState(() =>
    condition.value === null || condition.value === undefined ? "" : String(condition.value),
  );
  useEffect(() => {
    if (String(condition.value ?? "") !== text) setText(String(condition.value ?? ""));
  }, [condition.value, text]);
  return (
    <Input
      aria-label={`${spec.label} 参数`}
      className="h-6 w-28 px-1.5"
      value={text}
      onChange={(event) => {
        setText(event.target.value);
        onChange(event.target.value);
      }}
    />
  );
}

/** `between` 两个数、`in`/`not_in` 多值（顿号/逗号/空格分隔）。 */
function ListValueInput({
  spec,
  condition,
  onChange,
}: {
  spec: ScreenFieldSpec;
  condition: ScreenCondition;
  onChange: (value: unknown) => void;
}) {
  const raw = Array.isArray(condition.value) ? condition.value : [];
  const isBetween = condition.op === "between";
  const [first, setFirst] = useState(() =>
    isBetween ? editableNumber(spec.unit, raw[0]) : raw.map((entry) => formatConditionValue(spec, entry)).join("、"),
  );
  const [second, setSecond] = useState(() => (isBetween ? editableNumber(spec.unit, raw[1]) : ""));

  const commitBetween = (left: string, right: string) => {
    const low = numberFromEditable(spec.unit, left);
    const high = numberFromEditable(spec.unit, right);
    onChange(low === null && high === null ? [] : [low ?? 0, high ?? 0]);
  };

  if (isBetween) {
    return (
      <div className="flex items-center gap-1">
        <Input
          aria-label={`${spec.label} 区间下限`}
          inputMode="decimal"
          className="h-6 w-16 px-1.5 text-right tabular-nums"
          value={first}
          onChange={(event) => {
            setFirst(event.target.value);
            commitBetween(event.target.value, second);
          }}
        />
        <span className="text-xs text-muted-foreground">–</span>
        <Input
          aria-label={`${spec.label} 区间上限`}
          inputMode="decimal"
          className="h-6 w-16 px-1.5 text-right tabular-nums"
          value={second}
          onChange={(event) => {
            setSecond(event.target.value);
            commitBetween(first, event.target.value);
          }}
        />
        <span className="text-xs text-muted-foreground">{unitSuffix(spec)}</span>
      </div>
    );
  }

  return (
    <Input
      aria-label={`${spec.label} 取值`}
      placeholder="多个用、分隔"
      className="h-6 w-32 px-1.5"
      value={first}
      onChange={(event) => {
        setFirst(event.target.value);
        const values = event.target.value
          .split(/[,，、\s]+/)
          .map((entry) => entry.trim())
          .filter(Boolean)
          .map((entry) => {
            if (spec.type === "string") return entry;
            if (spec.type === "enum") return enumValueFromLabel(spec, entry);
            const parsed = numberFromEditable(spec.unit, entry);
            return parsed ?? entry;
          });
        onChange(values);
      }}
    />
  );
}

/**
 * 手工模式加条件：按 category 分组列目录，P2 / 不可筛选字段置灰不可选。
 * 目录本身来自 `/screen/fields`，所以新增字段不用改前端。
 */
export function AddConditionPicker({
  fields,
  disabled,
  onAdd,
}: {
  fields: ScreenFieldSpec[];
  disabled?: boolean;
  onAdd: (spec: ScreenFieldSpec) => void;
}) {
  const categories = new Map<string, ScreenFieldSpec[]>();
  for (const field of fields) {
    const bucket = categories.get(field.category_label) ?? [];
    bucket.push(field);
    categories.set(field.category_label, bucket);
  }
  return (
    <DropdownMenu>
      <DropdownMenuTrigger asChild>
        <Button variant="outline" size="sm" disabled={disabled}>
          添加条件
          <ChevronDown className="size-3 opacity-60" />
        </Button>
      </DropdownMenuTrigger>
      <DropdownMenuContent align="start" className="max-h-80 w-64 overflow-y-auto">
        {[...categories.entries()].map(([label, specs], index) => (
          <div key={label}>
            {index > 0 ? <DropdownMenuSeparator /> : null}
            <DropdownMenuLabel className="text-[11px] text-muted-foreground">{label}</DropdownMenuLabel>
            {specs.map((spec) => {
              const unavailable = fieldUnavailableReason(spec);
              return (
                <DropdownMenuItem
                  key={spec.name}
                  disabled={unavailable !== null}
                  onSelect={() => onAdd(spec)}
                  className="justify-between gap-2"
                >
                  <span className="truncate">{spec.label}</span>
                  <span className="shrink-0 text-[11px] text-muted-foreground">
                    {unavailable ?? fieldMetaLabel(spec)}
                  </span>
                </DropdownMenuItem>
              );
            })}
          </div>
        ))}
      </DropdownMenuContent>
    </DropdownMenu>
  );
}

/** 新条件的默认算子与值：布尔/枚举直接可用，数字留空等用户填（`conditionIssue` 会拦查询）。 */
export function defaultCondition(spec: ScreenFieldSpec): ScreenCondition {
  const op = spec.ops.includes(">=") ? ">=" : (spec.ops[0] ?? "=");
  const enumOptions = spec.params?.enum ?? [];
  let value: unknown = null;
  if (spec.type === "bool") value = false;
  else if (spec.type === "enum" && enumOptions.length > 0) {
    value = op === "in" || op === "not_in" ? [enumOptions[0]] : enumOptions[0];
  }
  return { field: spec.name, op, value, label: spec.label, category: spec.category };
}
