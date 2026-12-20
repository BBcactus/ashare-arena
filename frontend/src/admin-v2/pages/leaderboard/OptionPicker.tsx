/**
 * 赛事单选（v2 自建，T2.4）。
 *
 * 旧 `components/admin/option-picker.tsx` 用同一套 Popover + cmdk；admin-v2
 * 不能 import 旧 admin，这里按同一交互重写，并补 `disabled` / `aria-label` /
 * 图标 `aria-hidden`（旧页图标没有可及性标注）。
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
import {
  Popover,
  PopoverContent,
  PopoverTrigger,
} from "@/components/ui/popover";
import { cn } from "@/lib/utils";
import { groupPickerOptions, type PickerOption } from "./leaderboard-model";

export interface OptionPickerProps {
  readonly value: string;
  readonly placeholder: string;
  readonly searchPlaceholder?: string;
  readonly options: readonly PickerOption[];
  readonly onSelect: (value: string) => void;
  readonly disabled?: boolean;
  readonly ariaLabel?: string;
  readonly className?: string;
}

export function OptionPicker({
  value,
  placeholder,
  searchPlaceholder = "搜索",
  options,
  onSelect,
  disabled = false,
  ariaLabel,
  className,
}: OptionPickerProps) {
  const [open, setOpen] = useState(false);
  const selected = options.find((option) => option.value === value);
  const groups = groupPickerOptions(options);

  return (
    <Popover
      open={open && !disabled}
      onOpenChange={(next) => {
        if (disabled) return;
        setOpen(next);
      }}
    >
      <PopoverTrigger asChild>
        <Button
          type="button"
          variant="outline"
          role="combobox"
          aria-expanded={open && !disabled}
          aria-label={ariaLabel ?? placeholder}
          disabled={disabled}
          className={cn("w-full justify-between font-normal", className)}
        >
          <span className="truncate">{selected?.label ?? placeholder}</span>
          <ChevronsUpDown
            className="ml-2 size-4 shrink-0 opacity-50"
            aria-hidden="true"
          />
        </Button>
      </PopoverTrigger>
      <PopoverContent
        align="start"
        className="w-[--radix-popover-trigger-width] p-0"
      >
        <Command>
          <CommandInput
            placeholder={searchPlaceholder}
            aria-label={searchPlaceholder}
          />
          <CommandList>
            <CommandEmpty>没有匹配项</CommandEmpty>
            {groups.map(({ group, options: groupOptions }) => (
              <CommandGroup key={group} heading={group}>
                {groupOptions.map((option) => (
                  <CommandItem
                    key={option.value}
                    value={`${option.label} ${option.value}`}
                    onSelect={() => {
                      onSelect(option.value);
                      setOpen(false);
                    }}
                  >
                    <Check
                      className={cn(
                        "mr-2 size-4",
                        option.value === value ? "opacity-100" : "opacity-0",
                      )}
                      aria-hidden="true"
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
