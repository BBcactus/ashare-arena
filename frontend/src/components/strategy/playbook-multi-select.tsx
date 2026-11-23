/**
 * 打法多选：勾选 = 绑定（附加），星标 = 主用。
 *
 * 语义（item 122）：主用只有一个，且只有主打法参与 prompt 拼装与风控；其余勾选只是
 * 参考清单。取消勾选主用会让主变成空——允许「只留参考、不指定主用」，不替用户硬选。
 */
import { Check, Star } from "lucide-react";

import { Button } from "@/components/ui/button";
import { togglePlaybookSelection } from "@/lib/playbook-selection";
import { cn } from "@/lib/utils";

export interface PlaybookChoice {
  id: number;
  name: string;
  hint?: string;
}

export function PlaybookMultiSelect({
  choices,
  mainId,
  selectedIds,
  onMainChange,
  onSelectedChange,
  disabled = false,
}: {
  choices: PlaybookChoice[];
  mainId: number | null;
  selectedIds: number[];
  onMainChange: (id: number | null) => void;
  onSelectedChange: (ids: number[]) => void;
  disabled?: boolean;
}) {
  const toggle = (id: number) => {
    const next = togglePlaybookSelection(selectedIds, id);
    onSelectedChange(next);
    if (mainId === id && !next.includes(id)) onMainChange(null);
  };

  const pickMain = (id: number) => {
    if (mainId === id) {
      onMainChange(null);
      return;
    }
    onMainChange(id);
    if (!selectedIds.includes(id)) onSelectedChange([...selectedIds, id]);
  };

  if (choices.length === 0) {
    return (
      <div className="rounded-md border border-dashed px-3 py-2 text-sm text-muted-foreground">
        还没有可用的打法
      </div>
    );
  }

  return (
    <div className="max-h-56 space-y-0.5 overflow-y-auto rounded-md border p-1">
      {choices.map((choice) => {
        const selected = selectedIds.includes(choice.id);
        const main = mainId === choice.id;
        return (
          <div
            key={choice.id}
            className={cn(
              "flex items-center gap-1 rounded-sm pr-1",
              selected && "bg-accent/60"
            )}
          >
            <Button
              type="button"
              variant="ghost"
              size="sm"
              disabled={disabled}
              onClick={() => toggle(choice.id)}
              className="h-8 flex-1 justify-start gap-2 px-2 font-normal"
            >
              <Check
                className={cn("size-4", selected ? "opacity-100" : "opacity-0")}
              />
              <span className="truncate">{choice.name}</span>
              {choice.hint ? (
                <span className="truncate text-xs text-muted-foreground">
                  {choice.hint}
                </span>
              ) : null}
            </Button>
            <Button
              type="button"
              variant="ghost"
              size="icon"
              disabled={disabled}
              aria-label={main ? "取消主用" : `设 ${choice.name} 为主用`}
              aria-pressed={main}
              onClick={() => pickMain(choice.id)}
              className={cn("size-7 shrink-0", main && "text-primary")}
            >
              <Star className={cn("size-4", main && "fill-current")} />
            </Button>
          </div>
        );
      })}
    </div>
  );
}
