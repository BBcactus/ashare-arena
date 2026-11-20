import { useState } from "react";
import { Loader2, Plus } from "lucide-react";

import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { useAddWatch } from "@/lib/agent-queries";

/** 加自选：只填代码即可，名称由后端/行情补；重复与上限由后端报 Conflict。 */
export function AddWatchForm({ disabled = false }: { disabled?: boolean }) {
  const [code, setCode] = useState("");
  const [note, setNote] = useState("");
  const add = useAddWatch();

  const submit = () => {
    const value = code.trim();
    if (!value) return;
    add.mutate(
      { code: value, note: note.trim(), source: "user" },
      {
        onSuccess: () => {
          setCode("");
          setNote("");
        },
      }
    );
  };

  return (
    <div className="space-y-1.5">
      <div className="flex flex-col gap-2 sm:flex-row">
        <Input
          value={code}
          maxLength={16}
          placeholder="代码 / 拼音，如 600000、pfyh"
          className="sm:max-w-[220px]"
          disabled={disabled}
          onChange={(event) => setCode(event.target.value)}
          onKeyDown={(event) => {
            if (event.key === "Enter" && !event.nativeEvent.isComposing) {
              submit();
            }
          }}
        />
        <Input
          value={note}
          maxLength={200}
          placeholder="备注（为什么关注）"
          className="sm:max-w-[320px]"
          disabled={disabled}
          onChange={(event) => setNote(event.target.value)}
          onKeyDown={(event) => {
            if (event.key === "Enter" && !event.nativeEvent.isComposing) {
              submit();
            }
          }}
        />
        <Button
          type="button"
          disabled={disabled || add.isPending || code.trim() === ""}
          onClick={submit}
        >
          {add.isPending ? (
            <Loader2 className="size-4 animate-spin" />
          ) : (
            <Plus className="size-4" />
          )}
          加自选
        </Button>
      </div>
      {add.isError ? (
        <p className="text-xs text-destructive">{(add.error as Error).message}</p>
      ) : null}
    </div>
  );
}
