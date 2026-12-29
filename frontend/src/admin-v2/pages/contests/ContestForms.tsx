/**
 * 比赛管理 v2 表单组件（T2.3）：新建/编辑从旧 Dialog 收敛为 `FormSheet`。
 *
 * - 字段 id 与旧页一致（`contest-*` / `edit-*` / `param-*`），赛制参数经
 *   `draftFromParams` / `payloadFromDraft` 往返，状态机与字段不改；
 * - 报名费只在「报名中」可改（`editFeeLocked`），锁定状态禁输入且提交不带该字段；
 * - 新建/编辑都带脏关闭确认（`FormSheet` 内建），错误经 `adminErrorMessage` 就地展示；
 * - 切换赛事时由页面以 `key={contestScopedKey(selected.id)}` 重建编辑表单，丢弃未保存草稿。
 */
import * as React from "react";
import { useQuery } from "@tanstack/react-query";
import { Plus } from "lucide-react";
import { toast } from "sonner";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { Label } from "@/components/ui/label";
import { Skeleton } from "@/components/ui/skeleton";
import { Textarea } from "@/components/ui/textarea";
import {
  createAdminContest,
  getAdminContestAccountRuleOptions,
  updateAdminContest,
} from "@/lib/admin-api";
import {
  listAdminContestPromptPresets,
  type AdminContestPromptPreset,
} from "@/lib/admin-contest-api";
import { recommendedPromptPresetKey } from "@/lib/admin-contest-prompts";
import { adminErrorMessage } from "@/lib/admin-errors";
import {
  boardSelectionIncludes,
  CONTEST_BOARD_OPTIONS,
  toggleAllContestBoards,
  toggleContestBoard,
} from "@/lib/contest-board-rules";
import type {
  Contest,
  ContestDuration,
  ContestEligibility,
} from "@/lib/competition-types";
import { beijingToday } from "@/lib/time";
import { adminInvalidationKeys } from "../../api/invalidate";
import { qk } from "../../api/query-keys";
import { useAdminMutation } from "../../api/use-admin-mutation";
import { Field, FormFields, FormSheet } from "../../ui/form-sheet";
import { EmptyState } from "../../ui/states";
import {
  buildCreateContestInput,
  buildUpdateContestInput,
  canSubmitCreateContest,
  createFormIsDirty,
  DURATION_OPTIONS,
  editFeeLocked,
  editFormIsDirty,
  editContestDisabled,
  ELIGIBILITY_OPTIONS,
  initialCreateFormValues,
  initialEditFormValues,
  type CreateContestFormValues,
  type EditContestFormValues,
  type ParamDraft,
} from "./contest-model";

/* ---------------- 赛制条件字段（新建/编辑共用） ---------------- */

export interface ParamFieldsProps {
  readonly value: ParamDraft;
  readonly onChange: (next: ParamDraft) => void;
}

/**
 * 赛制条件下的账号规则字段。板块可选项走 `qk.contests.accountRuleOptions()`，
 * 加载失败时回落到内置四板块并给出可见提示（不把选项失败拖垮整个表单）。
 */
export function ParamFields({ value, onChange }: ParamFieldsProps) {
  const optionsQuery = useQuery({
    queryKey: qk.contests.accountRuleOptions(),
    queryFn: getAdminContestAccountRuleOptions,
    staleTime: 5 * 60_000,
  });
  const boardOptions = optionsQuery.data?.boards?.length
    ? optionsQuery.data.boards
    : CONTEST_BOARD_OPTIONS;
  const set =
    (key: "position" | "gross" | "loss" | "trades" | "bust" | "forbidden") =>
    (event: React.ChangeEvent<HTMLInputElement>) =>
      onChange({ ...value, [key]: event.target.value });

  return (
    <div data-slot="contest-param-fields" className="space-y-3 rounded-md border p-3">
      <div className="grid grid-cols-2 gap-3">
        <Field label="单票上限 %" htmlFor="param-position">
          <Input
            id="param-position"
            inputMode="decimal"
            value={value.position}
            onChange={set("position")}
          />
        </Field>
        <Field label="总仓位 %" htmlFor="param-gross">
          <Input
            id="param-gross"
            inputMode="decimal"
            value={value.gross}
            onChange={set("gross")}
          />
        </Field>
        <Field label="日亏上限 %" htmlFor="param-loss">
          <Input
            id="param-loss"
            inputMode="decimal"
            value={value.loss}
            onChange={set("loss")}
          />
        </Field>
        <Field label="日交易次数" htmlFor="param-trades">
          <Input
            id="param-trades"
            inputMode="numeric"
            value={value.trades}
            onChange={set("trades")}
          />
        </Field>
        <Field label="爆仓线 %" htmlFor="param-bust">
          <Input
            id="param-bust"
            inputMode="decimal"
            value={value.bust}
            onChange={set("bust")}
          />
        </Field>
        <Field label="禁买" htmlFor="param-forbidden">
          <Input
            id="param-forbidden"
            value={value.forbidden}
            onChange={set("forbidden")}
          />
        </Field>
      </div>

      <section
        className="space-y-2"
        aria-labelledby="param-allowed-boards-label"
      >
        <Label id="param-allowed-boards-label">可交易板块</Label>
        {optionsQuery.isLoading ? (
          <Skeleton className="h-8 w-full" />
        ) : optionsQuery.isError ? (
          <p role="alert" className="text-xs text-destructive">
            板块选项加载失败，可先使用默认全部板块
          </p>
        ) : boardOptions.length === 0 ? (
          <EmptyState message="暂无可交易板块选项" inline />
        ) : (
          <div
            className="flex flex-wrap gap-1.5"
            role="group"
            aria-label="可交易板块"
          >
            <Button
              type="button"
              size="sm"
              variant={value.allowedBoards === "all" ? "default" : "outline"}
              aria-pressed={value.allowedBoards === "all"}
              onClick={() =>
                onChange({
                  ...value,
                  allowedBoards: toggleAllContestBoards(value.allowedBoards),
                })
              }
            >
              {value.allowedBoards === "all" ? "✓ " : ""}全部
            </Button>
            {boardOptions.map(({ value: board, label }) => {
              const active = boardSelectionIncludes(value.allowedBoards, board);
              return (
                <Button
                  key={board}
                  type="button"
                  size="sm"
                  variant={active ? "default" : "outline"}
                  aria-pressed={active}
                  aria-label={`可交易板块：${label}`}
                  onClick={() =>
                    onChange({
                      ...value,
                      allowedBoards: toggleContestBoard(
                        value.allowedBoards,
                        board,
                        boardOptions,
                      ),
                    })
                  }
                >
                  {active ? "✓ " : ""}
                  {label}
                </Button>
              );
            })}
          </div>
        )}
        <p className="text-xs text-muted-foreground">
          全部表示不限制；取消全部后可单独选择允许买入的板块。
        </p>
      </section>
    </div>
  );
}

/* ---------------- 选择按钮与提示词模板按钮 ---------------- */

export function Choice<T extends string>({
  value,
  options,
  onChange,
}: {
  readonly value: T;
  readonly options: readonly { value: T; label: string }[];
  readonly onChange: (value: T) => void;
}) {
  return (
    <div className="flex flex-wrap gap-1.5">
      {options.map((option) => {
        const active = option.value === value;
        return (
          <Button
            key={option.value}
            type="button"
            size="sm"
            variant={active ? "secondary" : "outline"}
            className="h-8"
            aria-pressed={active}
            onClick={() => onChange(option.value)}
          >
            {option.label}
          </Button>
        );
      })}
    </div>
  );
}

export function PromptPresetButtons({
  presets,
  loading,
  activeKey,
  onApply,
}: {
  readonly presets: readonly AdminContestPromptPreset[];
  readonly loading: boolean;
  readonly activeKey?: string;
  readonly onApply: (preset: AdminContestPromptPreset) => void;
}) {
  if (loading) return <Skeleton className="h-8 w-full" />;
  return (
    <div
      className="flex flex-wrap gap-1.5"
      role="group"
      aria-label="提示词模板"
    >
      {presets.map((preset) => {
        const active = preset.key === activeKey;
        return (
          <Button
            key={preset.key}
            type="button"
            size="sm"
            variant={active ? "secondary" : "outline"}
            className="h-8"
            aria-pressed={active}
            onClick={() => onApply(preset)}
          >
            {preset.name}
          </Button>
        );
      })}
    </div>
  );
}

/* ---------------- 新建赛事（FormSheet） ---------------- */

export interface CreateContestFormProps {
  readonly open: boolean;
  readonly onOpenChange: (open: boolean) => void;
  readonly onCreated: (created: Contest) => void;
}

export function CreateContestForm({
  open,
  onOpenChange,
  onCreated,
}: CreateContestFormProps) {
  const [base] = React.useState<CreateContestFormValues>(() =>
    initialCreateFormValues(beijingToday()),
  );
  const [values, setValues] = React.useState<CreateContestFormValues>(base);
  const [selectedPresetKey, setSelectedPresetKey] = React.useState<string | null>(
    null,
  );
  const [error, setError] = React.useState<string | null>(null);

  const presets = useQuery({
    queryKey: qk.contests.promptPresets(),
    queryFn: listAdminContestPromptPresets,
    staleTime: 5 * 60_000,
    enabled: open,
  });

  const mutation = useAdminMutation<Contest, CreateContestFormValues>({
    mutationFn: (input) => createAdminContest(buildCreateContestInput(input)),
    invalidates: () => adminInvalidationKeys("contests.create"),
    toastOnError: false,
    onSuccess: (created) => {
      setValues(base);
      setSelectedPresetKey(null);
      setError(null);
      onOpenChange(false);
      onCreated(created);
    },
    onError: (cause) => setError(adminErrorMessage(cause)),
  });

  const submit = () => {
    if (!canSubmitCreateContest(values, mutation.isPending)) return;
    setError(null);
    mutation.mutate(values);
  };

  const applyPreset = (preset: AdminContestPromptPreset) => {
    setValues((prev) => ({ ...prev, promptText: preset.text }));
    setSelectedPresetKey(preset.key);
    toast.success(`已套用 ${preset.name} 模板，可继续修改`);
  };

  return (
    <FormSheet
      open={open}
      onOpenChange={(next) => {
        if (!next) setError(null);
        onOpenChange(next);
      }}
      title="新建赛事"
      submitLabel="创建"
      pendingLabel="创建中…"
      isPending={mutation.isPending}
      error={error}
      submitDisabled={!canSubmitCreateContest(values, false)}
      dirty={createFormIsDirty(base, values)}
      onSubmit={submit}
    >
      <FormFields>
        <Field label="赛事名称" htmlFor="contest-name" required>
          <Input
            id="contest-name"
            value={values.name}
            maxLength={64}
            onChange={(event) =>
              setValues((prev) => ({ ...prev, name: event.target.value }))
            }
          />
        </Field>

        <div className="grid grid-cols-2 gap-3">
          <Field label="开赛日期" htmlFor="contest-start" required>
            <Input
              id="contest-start"
              type="date"
              value={values.startDate}
              onChange={(event) =>
                setValues((prev) => ({ ...prev, startDate: event.target.value }))
              }
            />
          </Field>
          <Field label="初始资金" htmlFor="contest-capital" required>
            <Input
              id="contest-capital"
              inputMode="numeric"
              value={values.capital}
              onChange={(event) =>
                setValues((prev) => ({ ...prev, capital: event.target.value }))
              }
            />
          </Field>
        </div>

        <div
          className="space-y-1.5"
          role="group"
          aria-labelledby="contest-duration-label"
        >
          <Label id="contest-duration-label">赛期</Label>
          <Choice
            value={values.duration}
            options={DURATION_OPTIONS}
            onChange={(duration: ContestDuration) =>
              setValues((prev) => ({ ...prev, duration }))
            }
          />
        </div>

        <div
          className="space-y-1.5"
          role="group"
          aria-labelledby="contest-eligibility-label"
        >
          <Label id="contest-eligibility-label">报名资格</Label>
          <Choice
            value={values.eligibility}
            options={ELIGIBILITY_OPTIONS}
            onChange={(eligibility: ContestEligibility) =>
              setValues((prev) => ({ ...prev, eligibility }))
            }
          />
        </div>

        <div className="space-y-1.5">
          <Label>赛制条件</Label>
          <ParamFields
            value={values.params}
            onChange={(params) => setValues((prev) => ({ ...prev, params }))}
          />
        </div>

        <div className="space-y-2">
          <PromptPresetButtons
            presets={presets.data ?? []}
            loading={presets.isLoading}
            activeKey={
              selectedPresetKey ?? recommendedPromptPresetKey(values.duration)
            }
            onApply={applyPreset}
          />
          <Field
            label="比赛提示词"
            htmlFor="contest-prompt"
            hint="留空时由系统根据赛制条件生成提示词。"
          >
            <Textarea
              id="contest-prompt"
              rows={10}
              value={values.promptText}
              onChange={(event) =>
                setValues((prev) => ({ ...prev, promptText: event.target.value }))
              }
              placeholder="留空时由系统根据赛制条件生成提示词"
              className="max-h-64 resize-y overflow-y-auto font-mono text-xs"
            />
          </Field>
        </div>

        <Field label="报名费" htmlFor="contest-fee">
          <Input
            id="contest-fee"
            inputMode="numeric"
            value={values.fee}
            onChange={(event) =>
              setValues((prev) => ({ ...prev, fee: event.target.value }))
            }
          />
        </Field>
      </FormFields>
    </FormSheet>
  );
}

/** 页头「新建赛事」按钮 + 新建 FormSheet（无写入权限时禁用并说明原因）。 */
export function CreateContestSheet({
  onCreated,
  canWrite = true,
}: {
  readonly onCreated: (created: Contest) => void;
  readonly canWrite?: boolean;
}) {
  const [open, setOpen] = React.useState(false);
  return (
    <>
      <Button
        type="button"
        size="sm"
        disabled={!canWrite}
        title={canWrite ? undefined : "当前管理员没有比赛写入权限"}
        onClick={() => setOpen(true)}
      >
        <Plus aria-hidden="true" />
        新建赛事
      </Button>
      <CreateContestForm
        open={open}
        onOpenChange={setOpen}
        onCreated={onCreated}
      />
    </>
  );
}

/* ---------------- 编辑赛事（FormSheet） ---------------- */

export interface EditContestFormProps {
  readonly open: boolean;
  readonly onOpenChange: (open: boolean) => void;
  readonly contest: Contest;
}

export function EditContestForm({
  open,
  onOpenChange,
  contest,
}: EditContestFormProps) {
  const [state, setState] = React.useState<{
    base: EditContestFormValues;
    values: EditContestFormValues;
  }>(() => {
    const initial = initialEditFormValues(contest);
    return { base: initial, values: initial };
  });
  const [error, setError] = React.useState<string | null>(null);
  const feeLocked = editFeeLocked(contest);

  const mutation = useAdminMutation<Contest, EditContestFormValues>({
    mutationFn: (input) =>
      updateAdminContest(contest.id, buildUpdateContestInput(contest, input)),
    invalidates: () =>
      adminInvalidationKeys("contests.update", { contestId: contest.id }),
    toastOnError: false,
    onSuccess: (updated) => {
      const fresh = initialEditFormValues(updated);
      setState({ base: fresh, values: fresh });
      setError(null);
      onOpenChange(false);
    },
    onError: (cause) => setError(adminErrorMessage(cause)),
  });

  const setValues = (patch: Partial<EditContestFormValues>) => {
    setState((prev) => ({ ...prev, values: { ...prev.values, ...patch } }));
  };

  const submit = () => {
    if (mutation.isPending) return;
    setError(null);
    mutation.mutate(state.values);
  };

  return (
    <FormSheet
      open={open}
      onOpenChange={(next) => {
        if (!next) setError(null);
        onOpenChange(next);
      }}
      title="编辑赛事"
      description={feeLocked ? "已过报名期：报名费已锁定，不可修改。" : undefined}
      submitLabel="保存"
      pendingLabel="保存中…"
      isPending={mutation.isPending}
      error={error}
      dirty={editFormIsDirty(state.base, state.values)}
      onSubmit={submit}
    >
      <FormFields>
        <Field label="赛事名称" htmlFor="edit-name" required>
          <Input
            id="edit-name"
            value={state.values.name}
            maxLength={64}
            onChange={(event) => setValues({ name: event.target.value })}
          />
        </Field>

        <Field label="结束日期" htmlFor="edit-end">
          <Input
            id="edit-end"
            type="date"
            value={state.values.endDate}
            onChange={(event) => setValues({ endDate: event.target.value })}
          />
        </Field>

        <div className="space-y-1.5">
          <Label>赛制条件</Label>
          <ParamFields
            value={state.values.params}
            onChange={(params) =>
              setState((prev) => ({
                ...prev,
                values: { ...prev.values, params },
              }))
            }
          />
        </div>

        <Field label="报名费" htmlFor="edit-fee">
          <Input
            id="edit-fee"
            inputMode="numeric"
            value={state.values.fee}
            disabled={feeLocked}
            onChange={(event) => setValues({ fee: event.target.value })}
          />
        </Field>
      </FormFields>
    </FormSheet>
  );
}

/** 详情操作区的「编辑」按钮 + 编辑 FormSheet（调用方须以赛事 id 作 key 重建）。 */
export function EditContestButton({
  contest,
  canWrite,
}: {
  readonly contest: Contest;
  readonly canWrite: boolean;
}) {
  const [open, setOpen] = React.useState(false);
  if (!canWrite) return null;
  return (
    <>
      <Button
        type="button"
        size="sm"
        variant="outline"
        disabled={editContestDisabled(contest)}
        onClick={() => setOpen(true)}
      >
        编辑
      </Button>
      <EditContestForm
        open={open}
        onOpenChange={setOpen}
        contest={contest}
      />
    </>
  );
}
