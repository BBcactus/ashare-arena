/**
 * 统一的下拉选择（角色 / 打法 / 风格都走这一个）。
 *
 * shadcn 的 select 需要额外依赖，项目里已有多处用 DropdownMenu + RadioGroup 做
 * 单选下拉，这里收敛成组件，避免每处再拼一遍 Trigger。
 */
import { ChevronDown } from "lucide-react";

import { Button } from "@/components/ui/button";
import {
  DropdownMenu,
  DropdownMenuContent,
  DropdownMenuRadioGroup,
  DropdownMenuRadioItem,
  DropdownMenuTrigger,
} from "@/components/ui/dropdown-menu";

export interface PickerOption {
  value: string;
  label: string;
  hint?: string;
}

export function Picker({
  value,
  options,
  onChange,
  placeholder = "请选择",
  disabled = false,
  className,
}: {
  value: string | null;
  options: PickerOption[];
  onChange: (value: string) => void;
  placeholder?: string;
  disabled?: boolean;
  className?: string;
}) {
  const current = options.find((option) => option.value === value);
  return (
    <DropdownMenu>
      <DropdownMenuTrigger asChild>
        <Button
          type="button"
          variant="outline"
          role="combobox"
          disabled={disabled}
          className={`w-full justify-between font-normal ${className ?? ""}`}
        >
          <span className={current ? "" : "text-muted-foreground"}>
            {current?.label ?? placeholder}
          </span>
          <ChevronDown className="size-4 shrink-0 opacity-50" />
        </Button>
      </DropdownMenuTrigger>
      <DropdownMenuContent
        align="start"
        className="max-h-72 w-[var(--radix-dropdown-menu-trigger-width)] overflow-auto"
      >
        <DropdownMenuRadioGroup value={value ?? ""} onValueChange={onChange}>
          {options.map((option) => (
            <DropdownMenuRadioItem
              key={option.value}
              value={option.value}
              title={option.hint}
            >
              {option.label}
            </DropdownMenuRadioItem>
          ))}
        </DropdownMenuRadioGroup>
      </DropdownMenuContent>
    </DropdownMenu>
  );
}
