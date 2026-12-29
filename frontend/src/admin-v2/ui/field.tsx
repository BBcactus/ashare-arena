/**
 * `Field`：表单字段统一外壳（设计文档 §4.2）。
 *
 * 一份 label + 控件 + hint/error：
 * - 自动给直接子控件注入 `id`、`aria-invalid`、`aria-describedby`（与既有属性合并）；
 * - 错误在控件下方只出现一次（`role="alert"`），不重复写进 label；
 * - 弹窗/抽屉底部只放一份汇总错误，字段级错误留在字段下方。
 */
import * as React from "react";
import { Label } from "@/components/ui/label";
import { cn } from "@/lib/utils";

export interface FieldProps {
  readonly label: React.ReactNode;
  /** 控件已有 id 时显式传入；缺省用自动 id 或子控件已有 id。 */
  readonly htmlFor?: string;
  readonly required?: boolean;
  readonly hint?: React.ReactNode;
  /** 错误文本/节点；为空（undefined/null/""/false）视为无错误。 */
  readonly error?: React.ReactNode;
  readonly className?: string;
  readonly children: React.ReactNode;
}

export interface FieldControlAriaOptions {
  readonly controlId: string;
  readonly hintId?: string;
  readonly errorId?: string;
  readonly hasError?: boolean;
  readonly required?: boolean;
  readonly existingDescribedBy?: string;
}

/** 纯函数：拼出要注入控件的 aria 描述关系（测试可直接断言）。 */
export function fieldControlAria({
  hintId,
  errorId,
  hasError = false,
  existingDescribedBy,
}: FieldControlAriaOptions): {
  "aria-describedby"?: string;
  "aria-invalid"?: boolean;
} {
  const describedBy = [
    existingDescribedBy,
    hintId,
    hasError ? errorId : undefined,
  ]
    .flatMap((part) => (part ? part.split(/\s+/).filter(Boolean) : []))
    .filter((part, index, all) => all.indexOf(part) === index)
    .join(" ");
  const aria: {
    "aria-describedby"?: string;
    "aria-invalid"?: boolean;
  } = {};
  if (describedBy) aria["aria-describedby"] = describedBy;
  if (hasError) aria["aria-invalid"] = true;
  return aria;
}

function hasErrorNode(error: React.ReactNode): boolean {
  return error !== undefined && error !== null && error !== false && error !== "";
}

export function Field({
  label,
  htmlFor,
  required = false,
  hint,
  error,
  className,
  children,
}: FieldProps) {
  const autoId = React.useId();
  const childElement = React.isValidElement<{ id?: string; "aria-describedby"?: string }>(
    children,
  )
    ? children
    : null;
  const childId = typeof childElement?.props.id === "string" ? childElement.props.id : undefined;
  const controlId = htmlFor ?? childId ?? autoId;
  const hintId = hint ? `${controlId}-hint` : undefined;
  const errorId = hasErrorNode(error) ? `${controlId}-error` : undefined;
  const hasError = errorId !== undefined;

  const aria = fieldControlAria({
    controlId,
    hintId,
    errorId,
    hasError,
    required,
    existingDescribedBy: childElement?.props["aria-describedby"],
  });

  const control = childElement ? (
    React.cloneElement(childElement, {
      id: childElement.props.id ?? controlId,
      ...aria,
    } as Partial<{ id: string; "aria-describedby"?: string; "aria-invalid"?: boolean }>)
  ) : (
    children
  );

  return (
    <div data-slot="field" className={cn("space-y-1.5", className)}>
      <Label htmlFor={controlId} className="text-sm font-medium">
        {label}
        {required ? (
          <>
            <span className="ml-0.5 text-destructive" aria-hidden="true">
              *
            </span>
            <span className="sr-only">（必填）</span>
          </>
        ) : null}
      </Label>
      {control}
      {hint ? (
        <p id={hintId} data-slot="field-hint" className="text-xs text-muted-foreground">
          {hint}
        </p>
      ) : null}
      {hasError ? (
        <p
          id={errorId}
          data-slot="field-error"
          role="alert"
          className="text-xs text-destructive"
        >
          {error}
        </p>
      ) : null}
    </div>
  );
}
