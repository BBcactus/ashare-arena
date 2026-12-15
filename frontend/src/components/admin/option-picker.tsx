/**
 * admin 通用的下拉选择器（Popover + Command，带搜索与分组）。
 *
 * 选项多、需要搜索或分组时用它；少量固定选项的表单字段用 `ui/select`（原生底座），
 * 不要各页面各写一套 Popover+Command。
 */
import { useState } from "react";
import { Check, ChevronsUpDown } from "lucide-react";

import { Button } from "@/components/ui/button";
import {
  Command,
  CommandEmpty,
  CommandGroup,
  CommandInput,
  CommandItem,
  CommandList,
} from "@/components/ui/command";
import { Popover, PopoverContent, PopoverTrigger } from "@/components/ui/popover";

export interface PickerOption {
  value: string;
  label: string;
  /** 分组名（如按状态/标签分组）；空串归到「其他」。 */
  group: string;
}

export function OptionPicker({
  value,
  placeholder,
  searchPlaceholder,
  options,
  onSelect,
}: {
  value: string;
  placeholder: string;
  searchPlaceholder: string;
  options: PickerOption[];
  onSelect: (value: string) => void;
}) {
  const [open, setOpen] = useState(false);
  const groups = new Map<string, PickerOption[]>();
  for (const option of options) {
    const key = option.group || "其他";
    groups.set(key, [...(groups.get(key) ?? []), option]);
  }
  const selected = options.find((option) => option.value === value);
  return (
    <Popover open={open} onOpenChange={setOpen}>
      <PopoverTrigger asChild>
        <Button
          variant="outline"
          role="combobox"
          aria-expanded={open}
          className="w-full justify-between font-normal"
        >
          <span className="truncate">{selected?.label ?? placeholder}</span>
          <ChevronsUpDown className="ml-2 size-4 shrink-0 opacity-50" />
        </Button>
      </PopoverTrigger>
      <PopoverContent
        className="w-[--radix-popover-trigger-width] p-0"
        align="start"
      >
        <Command>
          <CommandInput placeholder={searchPlaceholder} />
          <CommandList>
            <CommandEmpty>没有匹配项</CommandEmpty>
            {Array.from(groups).map(([group, items]) => (
              <CommandGroup key={group} heading={group}>
                {items.map((option) => (
                  <CommandItem
                    key={option.value}
                    value={`${option.label} ${option.value}`}
                    onSelect={() => {
                      onSelect(option.value);
                      setOpen(false);
                    }}
                  >
                    <Check
                      className={`mr-2 size-4 ${
                        option.value === value ? "opacity-100" : "opacity-0"
                      }`}
                    />
                    <span className="truncate">{option.label}</span>
                  </CommandItem>
                ))}
              </CommandGroup>
            ))}
          </CommandList>
        </Command>
      </PopoverContent>
    </Popover>
  );
}
