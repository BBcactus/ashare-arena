/**
 * `OptionPicker`：弹窗里的可搜索单选列表（归属人 / Agent）。
 *
 * 为什么不用 shadcn `Command`：Command 的选中项渲染 `role="option"`，键盘语义依赖
 * cmdk 的高亮项，SSR / 读屏下「当前选中」没有稳定表达；这里每个候选项就是一颗
 * `Button` 带 `aria-pressed`，禁用项旁边直接写出禁用原因（plan §3 parity #2
 * 「禁用原因可见」）。搜索框用 `SearchInput`，label 关联到搜索输入框。
 */
import * as React from "react";
import { Check } from "lucide-react";

import { Button } from "@/components/ui/button";
import { Label } from "@/components/ui/label";
import { SearchInput } from "@/components/ui/search-input";
import { EmptyState } from "../../ui/states";
import { cn } from "@/lib/utils";

export interface OptionPickerItem {
  readonly id: string;
  readonly label: string;
  readonly meta?: string;
  readonly disabled?: boolean;
  /** 禁用原因（渲染在候选项右侧，不只 title）。 */
  readonly disabledLabel?: string;
}

export interface OptionPickerProps {
  readonly id: string;
  readonly label: React.ReactNode;
  readonly required?: boolean;
  readonly error?: string | null;
  readonly hint?: React.ReactNode;
  readonly searchValue: string;
  readonly onSearchChange: (value: string) => void;
  readonly searchPlaceholder: string;
  readonly searchLabel: string;
  readonly items: readonly OptionPickerItem[];
  readonly selectedId: string | null;
  readonly onSelect: (id: string) => void;
  readonly emptyText: string;
  readonly isLoading?: boolean;
  readonly className?: string;
}

export function OptionPicker({
  id,
  label,
  required = false,
  error,
  hint,
  searchValue,
  onSearchChange,
  searchPlaceholder,
  searchLabel,
  items,
  selectedId,
  onSelect,
  emptyText,
  isLoading = false,
  className,
}: OptionPickerProps) {
  const searchId = `${id}-search`;
  const errorId = `${id}-error`;

  return (
    <div className={cn("space-y-1.5", className)}>
      <Label htmlFor={searchId} className="text-sm font-medium">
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
      <SearchInput
        id={searchId}
        value={searchValue}
        onChange={(event) => onSearchChange(event.target.value)}
        onClear={() => onSearchChange("")}
        placeholder={searchPlaceholder}
        aria-label={searchLabel}
        aria-invalid={error ? true : undefined}
        aria-describedby={error ? errorId : undefined}
        className="w-full"
      />
      {hint ? <div className="text-xs text-muted-foreground">{hint}</div> : null}
      <div
        role="group"
        aria-label={searchLabel}
        data-slot="option-picker"
        className="max-h-56 space-y-1 overflow-y-auto rounded-md border p-1"
      >
        {isLoading ? (
          <p className="px-2 py-3 text-xs text-muted-foreground">加载中…</p>
        ) : items.length === 0 ? (
          <div data-slot="option-picker-empty">
            <EmptyState
              inline
              message={emptyText}
              className="px-2 py-2 text-xs"
            />
          </div>
        ) : (
          items.map((item) => {
            const selected = item.id === selectedId;
            const disabled = item.disabled === true;
            return (
              <div
                key={item.id}
                data-slot="option-picker-row"
                className="flex items-center gap-1.5"
              >
                <Button
                  type="button"
                  size="sm"
                  variant={selected ? "default" : "ghost"}
                  data-slot="option-picker-item"
                  data-selected={selected ? "true" : "false"}
                  aria-pressed={selected}
                  disabled={disabled}
                  className="h-auto min-w-0 flex-1 justify-between gap-2 whitespace-normal px-2 py-1.5 text-left"
                  onClick={() => onSelect(item.id)}
                >
                  <span className="min-w-0 space-y-0.5">
                    <span className="block truncate text-sm">{item.label}</span>
                    {item.meta ? (
                      <span
                        className={cn(
                          "block truncate font-mono text-[11px]",
                          selected
                            ? "text-primary-foreground/80"
                            : "text-muted-foreground",
                        )}
                      >
                        {item.meta}
                      </span>
                    ) : null}
                  </span>
                  {selected ? (
                    <Check className="size-3.5 shrink-0" aria-hidden="true" />
                  ) : null}
                </Button>
                {disabled && item.disabledLabel ? (
                  <span
                    data-slot="option-picker-disabled-reason"
                    className="shrink-0 text-[11px] text-muted-foreground"
                  >
                    {item.disabledLabel}
                  </span>
                ) : null}
              </div>
            );
          })
        )}
      </div>
      {error ? (
        <p
          id={errorId}
          role="alert"
          data-slot="field-error"
          className="text-xs text-destructive"
        >
          {error}
        </p>
      ) : null}
    </div>
  );
}
