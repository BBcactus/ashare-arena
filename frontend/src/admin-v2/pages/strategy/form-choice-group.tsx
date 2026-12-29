/**
 * 表单内的互斥选择按钮组（状态 / 来源）：`role="group"` + `aria-pressed`，
 * 键盘 Tab 可达、读屏能读出当前选项；选中态用 `secondary`，未选 `ghost`。
 */
import { Button } from "@/components/ui/button";

export interface FormChoiceOption<T extends string> {
  readonly value: T;
  readonly label: string;
}

export interface FormChoiceGroupProps<T extends string> {
  /** group 的 `aria-labelledby` 指向的标题 id（组件内自动生成）。 */
  readonly idPrefix: string;
  readonly label: string;
  readonly value: T;
  readonly options: readonly FormChoiceOption<T>[];
  readonly onChange: (value: T) => void;
}

export function FormChoiceGroup<T extends string>({
  idPrefix,
  label,
  value,
  options,
  onChange,
}: FormChoiceGroupProps<T>) {
  const labelId = `${idPrefix}-label`;
  return (
    <div
      className="space-y-1.5"
      role="group"
      aria-labelledby={labelId}
      data-slot="form-choice-group"
    >
      <span id={labelId} className="text-sm font-medium">
        {label}
      </span>
      <div className="flex flex-wrap gap-1.5">
        {options.map((option) => (
          <Button
            key={option.value}
            type="button"
            size="sm"
            variant={value === option.value ? "secondary" : "ghost"}
            aria-pressed={value === option.value}
            onClick={() => onChange(option.value)}
          >
            {option.label}
          </Button>
        ))}
      </div>
    </div>
  );
}
