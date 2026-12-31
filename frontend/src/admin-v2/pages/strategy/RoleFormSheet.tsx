/**
 * 角色新建/编辑抽屉（T2.9，parity #15）。
 *
 * - `FormSheet`：字段级错误留在字段下（`Field` 自动 aria-invalid/aria-describedby），
 *   提交失败汇总到 footer 上方 `role="alert"`；失焦+提交触发校验，失败保留输入；
 * - 服务端错误统一 `adminErrorMessage`，不渲染裸 `error.message`；
 * - 表单语义与旧页一致：mandate 四字段 → 名称 → payload（更新仅改名才带 name，不传 source）。
 */
import * as React from "react";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { Textarea } from "@/components/ui/textarea";
import {
  createAdminRole,
  updateAdminRole,
  type StrategyPlaybookSummary,
  type StrategyRole,
  type StrategyRoleCreateInput,
  type StrategyRoleUpdateInput,
  type StrategySource,
  type StrategyStatus,
} from "@/lib/admin-api";
import { adminErrorMessage } from "@/lib/admin-errors";
import { STRATEGY_SOURCE_LABEL, STRATEGY_STATUS_LABEL } from "@/lib/labels";
import { adminInvalidationKeys } from "../../api/invalidate";
import { useAdminMutation } from "../../api/use-admin-mutation";
import { Field, FormFields, FormSheet } from "../../ui/form-sheet";
import { EmptyState } from "../../ui/states";
import {
  FormChoiceGroup,
  type FormChoiceOption,
} from "./form-choice-group";
import {
  BRIEF_FIELDS,
  EMPTY_ROLE_FORM,
  ROLE_FORM_COPY,
  buildRoleCreateInput,
  buildRoleUpdateInput,
  joinWarnings,
  roleFormFromRole,
  roleFormIsDirty,
  roleSavedToast,
  validateRoleForm,
  type RoleForm,
  type RoleFormFieldErrors,
} from "./strategy-model";

export type RoleFormFieldKey =
  | "name"
  | "max_position_pct"
  | "max_gross_pct"
  | "max_daily_loss_pct"
  | "max_trades_per_day";

const STATUS_OPTIONS: readonly FormChoiceOption<StrategyStatus>[] = [
  { value: "active", label: STRATEGY_STATUS_LABEL.active },
  { value: "draft", label: STRATEGY_STATUS_LABEL.draft },
];

const SOURCE_OPTIONS: readonly FormChoiceOption<StrategySource>[] = [
  { value: "user", label: STRATEGY_SOURCE_LABEL.user },
  { value: "preset", label: STRATEGY_SOURCE_LABEL.preset },
];

export interface RoleFormFieldsProps {
  readonly form: RoleForm;
  readonly errors: RoleFormFieldErrors;
  readonly playbooks: readonly StrategyPlaybookSummary[];
  readonly isEdit: boolean;
  readonly onChange: (patch: Partial<RoleForm>) => void;
  readonly onBlurField?: (field: RoleFormFieldKey) => void;
  /** 编辑已有角色时用于只读展示角色卡状态与 seed 摘要。 */
  readonly existingRole?: StrategyRole | null;
}

/** 角色表单主体（受控展示组件，便于 SSR 断言字段错误与 aria）。 */
export function RoleFormFields({
  form,
  errors,
  playbooks,
  isEdit,
  onChange,
  onBlurField,
  existingRole,
}: RoleFormFieldsProps) {
  const togglePlaybook = (key: string) => {
    const selected = form.allowed_playbooks.includes(key);
    onChange({
      allowed_playbooks: selected
        ? form.allowed_playbooks.filter((item) => item !== key)
        : [...form.allowed_playbooks, key],
    });
  };

  return (
    <FormFields>
      <Field label="角色名" htmlFor="role-name" required error={errors.name}>
        <Input
          id="role-name"
          value={form.name}
          maxLength={64}
          autoComplete="off"
          onBlur={() => onBlurField?.("name")}
          onChange={(event) => onChange({ name: event.target.value })}
        />
      </Field>

      <div className="grid grid-cols-1 gap-4 sm:grid-cols-2">
        <Field
          label="日交易上限（笔）"
          htmlFor="role-trades"
          required
          error={errors.max_trades_per_day}
        >
          <Input
            id="role-trades"
            type="number"
            inputMode="numeric"
            value={form.max_trades_per_day}
            onBlur={() => onBlurField?.("max_trades_per_day")}
            onChange={(event) =>
              onChange({ max_trades_per_day: event.target.value })
            }
          />
        </Field>
        <Field
          label="单票上限（%）"
          htmlFor="role-position"
          required
          error={errors.max_position_pct}
        >
          <Input
            id="role-position"
            type="number"
            inputMode="decimal"
            value={form.max_position_pct}
            onBlur={() => onBlurField?.("max_position_pct")}
            onChange={(event) =>
              onChange({ max_position_pct: event.target.value })
            }
          />
        </Field>
        <Field
          label="总仓位上限（%）"
          htmlFor="role-gross"
          required
          error={errors.max_gross_pct}
        >
          <Input
            id="role-gross"
            type="number"
            inputMode="decimal"
            value={form.max_gross_pct}
            onBlur={() => onBlurField?.("max_gross_pct")}
            onChange={(event) => onChange({ max_gross_pct: event.target.value })}
          />
        </Field>
        <Field
          label="日内止损（%）"
          htmlFor="role-daily"
          required
          error={errors.max_daily_loss_pct}
        >
          <Input
            id="role-daily"
            type="number"
            inputMode="decimal"
            value={form.max_daily_loss_pct}
            onBlur={() => onBlurField?.("max_daily_loss_pct")}
            onChange={(event) =>
              onChange({ max_daily_loss_pct: event.target.value })
            }
          />
        </Field>
        <Field label="持有周期" htmlFor="role-horizon">
          <Input
            id="role-horizon"
            value={form.horizon}
            maxLength={32}
            placeholder="3d / 5d / 20d"
            onChange={(event) => onChange({ horizon: event.target.value })}
          />
        </Field>
      </div>

      <div
        className="space-y-1.5"
        role="group"
        aria-labelledby="role-playbooks-label"
      >
        <span id="role-playbooks-label" className="text-sm font-medium">
          允许打法
        </span>
        {playbooks.length === 0 ? (
          <EmptyState inline message="还没有打法" />
        ) : (
          <div className="flex flex-wrap gap-1.5">
            {playbooks.map((playbook) => {
              const active = form.allowed_playbooks.includes(playbook.key);
              return (
                <Button
                  key={playbook.key}
                  type="button"
                  size="sm"
                  variant={active ? "secondary" : "ghost"}
                  className="h-7 px-2 text-xs"
                  aria-pressed={active}
                  onClick={() => togglePlaybook(playbook.key)}
                >
                  {playbook.name}
                </Button>
              );
            })}
          </div>
        )}
      </div>

      <Field label="禁用项（逗号分隔）" htmlFor="role-forbidden">
        <Input
          id="role-forbidden"
          value={form.forbidden}
          autoComplete="off"
          onChange={(event) => onChange({ forbidden: event.target.value })}
        />
      </Field>
      <Field label="风格" htmlFor="role-style">
        <Input
          id="role-style"
          value={form.style}
          maxLength={200}
          onChange={(event) => onChange({ style: event.target.value })}
        />
      </Field>
      <Field label="标签（逗号分隔）" htmlFor="role-tags">
        <Input
          id="role-tags"
          value={form.tags}
          autoComplete="off"
          placeholder="游资, 打板, 短线"
          onChange={(event) => onChange({ tags: event.target.value })}
        />
      </Field>

      <Field
        label="启动模板 key"
        htmlFor="role-template-key"
        error={errors.template_key}
      >
        <Input
          id="role-template-key"
          value={form.template_key}
          maxLength={64}
          autoComplete="off"
          placeholder="apprentice / self_created / hybrid"
          onChange={(event) => onChange({ template_key: event.target.value })}
        />
      </Field>

      <Field
        label="评估契约（JSON）"
        htmlFor="role-evaluation-contract"
        error={errors.evaluation_contract}
      >
        <Textarea
          id="role-evaluation-contract"
          className="min-h-24 font-mono text-xs"
          value={form.evaluation_contract}
          placeholder='{"mode":"self_created","min_sample":20,"window":20,"primary_metric":"risk_adjusted_return","style_similarity_enabled":false}'
          onChange={(event) =>
            onChange({ evaluation_contract: event.target.value })
          }
        />
      </Field>

      {existingRole ? (
        <div
          className="space-y-1 rounded-md border p-3 text-xs text-muted-foreground"
          data-testid="role-seed-summary"
        >
          <p>
            角色卡状态：
            {existingRole.evaluation_status === "evaluable"
              ? "可评估（evaluable）"
              : "孵化中（incubating）"}
            {existingRole.template_key
              ? ` · 模板 ${existingRole.template_key}`
              : ""}
          </p>
          <p>
            seed 文件：
            {Object.keys(existingRole.seed_files ?? {}).length
              ? Object.entries(existingRole.seed_files ?? {})
                  .map(([path, content]) => `${path}（${content.length} 字符）`)
                  .join("、")
              : "无"}
          </p>
        </div>
      ) : null}

      <div className="space-y-3 border-t pt-3">
        <p className="text-sm font-medium">启动素材（旧角色设定，仅作 seed）</p>
        <p className="text-xs text-muted-foreground">
          这些内容只用于角色首次绑定 agent 时生成工作区 ROLE.md / SOUL.md 等种子文件，
          不再注入运行时 prompt；角色卡由 agent 在 ROLE.md 中自行维护。
        </p>
        {BRIEF_FIELDS.map(({ key, label, placeholder }) => (
          <Field key={key} label={label} htmlFor={`role-brief-${key}`}>
            <Textarea
              id={`role-brief-${key}`}
              className="min-h-20"
              value={form.brief[key]}
              placeholder={placeholder}
              onChange={(event) =>
                onChange({ brief: { ...form.brief, [key]: event.target.value } })
              }
            />
          </Field>
        ))}
      </div>

      <FormChoiceGroup
        idPrefix="role-status"
        label="状态"
        value={form.status}
        options={STATUS_OPTIONS}
        onChange={(status) => onChange({ status })}
      />

      {isEdit ? null : (
        <FormChoiceGroup
          idPrefix="role-source"
          label="来源"
          value={form.source}
          options={SOURCE_OPTIONS}
          onChange={(source) => onChange({ source })}
        />
      )}
    </FormFields>
  );
}

export interface RoleFormSheetProps {
  readonly open: boolean;
  /** null = 新建；非 null = 编辑该角色。 */
  readonly role: StrategyRole | null;
  readonly playbooks: readonly StrategyPlaybookSummary[];
  readonly onOpenChange: (open: boolean) => void;
  /** 保存成功（服务端 warnings 拼成一段，空串表示无警告）。 */
  readonly onSaved?: (notice: string) => void;
}

interface CreateRoleVars {
  readonly input: StrategyRoleCreateInput;
  readonly name: string;
}

interface UpdateRoleVars {
  readonly originalName: string;
  readonly input: StrategyRoleUpdateInput;
  readonly name: string;
}

function seedForm(role: StrategyRole | null): RoleForm {
  return role ? roleFormFromRole(role) : EMPTY_ROLE_FORM;
}

export function RoleFormSheet({
  open,
  role,
  playbooks,
  onOpenChange,
  onSaved,
}: RoleFormSheetProps) {
  const [form, setForm] = React.useState<RoleForm>(() => seedForm(role));
  const [base, setBase] = React.useState<RoleForm>(() => seedForm(role));
  const [touched, setTouched] = React.useState<
    Partial<Record<RoleFormFieldKey, boolean>>
  >({});
  const [submitted, setSubmitted] = React.useState(false);
  const [serverError, setServerError] = React.useState<string | null>(null);
  const identity = role ? `edit:${role.name}` : "create";
  const activeIdentityRef = React.useRef<string | null>(null);

  React.useEffect(() => {
    if (!open) {
      activeIdentityRef.current = null;
      return;
    }
    if (activeIdentityRef.current === identity) return;
    activeIdentityRef.current = identity;
    const next = seedForm(role);
    setForm(next);
    setBase(next);
    setTouched({});
    setSubmitted(false);
    setServerError(null);
  }, [open, identity, role]);

  const createRole = useAdminMutation<
    Awaited<ReturnType<typeof createAdminRole>>,
    CreateRoleVars
  >({
    mutationFn: ({ input }) => createAdminRole(input),
    invalidates: () => adminInvalidationKeys("roles.create"),
    successToast: (vars, data) =>
      roleSavedToast("create", vars.name, data.fact?.warnings ?? []),
    toastOnError: false,
    onSuccess: (data) => {
      onSaved?.(joinWarnings(data.fact?.warnings ?? []));
      onOpenChange(false);
    },
    onError: (error) => setServerError(adminErrorMessage(error)),
  });

  const updateRole = useAdminMutation<
    Awaited<ReturnType<typeof updateAdminRole>>,
    UpdateRoleVars
  >({
    mutationFn: ({ originalName, input }) =>
      updateAdminRole(originalName, input),
    invalidates: () => adminInvalidationKeys("roles.update"),
    successToast: (vars, data) =>
      roleSavedToast("update", vars.name, data.fact?.warnings ?? []),
    toastOnError: false,
    onSuccess: (data) => {
      onSaved?.(joinWarnings(data.fact?.warnings ?? []));
      onOpenChange(false);
    },
    onError: (error) => setServerError(adminErrorMessage(error)),
  });

  const isPending = createRole.isPending || updateRole.isPending;
  const dirty = roleFormIsDirty(form, base);
  const validation = validateRoleForm(form);

  const errors: RoleFormFieldErrors = {
    name: submitted || touched.name ? validation.name : undefined,
    max_position_pct:
      submitted || touched.max_position_pct
        ? validation.max_position_pct
        : undefined,
    max_gross_pct:
      submitted || touched.max_gross_pct ? validation.max_gross_pct : undefined,
    max_daily_loss_pct:
      submitted || touched.max_daily_loss_pct
        ? validation.max_daily_loss_pct
        : undefined,
    max_trades_per_day:
      submitted || touched.max_trades_per_day
        ? validation.max_trades_per_day
        : undefined,
    evaluation_contract: validation.evaluation_contract,
  };
  const formError =
    serverError ?? (submitted ? (validation.form ?? null) : null);

  const patchForm = (patch: Partial<RoleForm>) => {
    setForm((prev) => ({ ...prev, ...patch }));
    setServerError(null);
  };

  const markTouched = (field: RoleFormFieldKey) => {
    setTouched((prev) => (prev[field] ? prev : { ...prev, [field]: true }));
  };

  const handleSubmit = () => {
    if (isPending) return;
    setSubmitted(true);
    setServerError(null);
    if (role) {
      const built = buildRoleUpdateInput(form, role.name);
      if (!built.ok) return;
      updateRole.mutate({
        originalName: role.name,
        input: built.input,
        name: form.name.trim() || role.name,
      });
      return;
    }
    const built = buildRoleCreateInput(form);
    if (!built.ok) return;
    createRole.mutate({ input: built.input, name: built.input.name });
  };

  const isEdit = role !== null;

  return (
    <FormSheet
      open={open}
      onOpenChange={onOpenChange}
      title={role ? `编辑 ${role.name}` : ROLE_FORM_COPY.createTitle}
      description={
        role
          ? ROLE_FORM_COPY.editDescription
          : ROLE_FORM_COPY.createDescription
      }
      submitLabel={
        role ? ROLE_FORM_COPY.editSubmitLabel : ROLE_FORM_COPY.createSubmitLabel
      }
      pendingLabel={role ? "保存中…" : "创建中…"}
      isPending={isPending}
      error={formError}
      dirty={dirty}
      onSubmit={handleSubmit}
    >
      <RoleFormFields
        form={form}
        errors={errors}
        playbooks={playbooks}
        isEdit={isEdit}
        onChange={patchForm}
        onBlurField={markTouched}
        existingRole={role}
      />
    </FormSheet>
  );
}
