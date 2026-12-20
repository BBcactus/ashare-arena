/**
 * 打法新建/编辑抽屉（T2.9，parity #15）。
 *
 * - template 用等宽 Textarea 编辑（不引入 JSON 编辑器依赖）；语法错误在字段下
 *   `role="alert"` 给出行/列 + 原错误，并附等宽错误片段（出错行 + `^` 指向列）；
 * - 编辑时详情（含 template / agent_id）未到达前显示加载态并禁提交，失败给可重试错误；
 * - 表单语义与旧页一致：创建先解析 template 再校验 key/名称；更新先校验名称再解析，
 *   body 不含 key/source。
 */
import * as React from "react";
import { Input } from "@/components/ui/input";
import { Textarea } from "@/components/ui/textarea";
import {
  createAdminPlaybook,
  updateAdminPlaybook,
  type StrategyPlaybook,
  type StrategyPlaybookCreateInput,
  type StrategyPlaybookUpdateInput,
  type StrategySource,
  type StrategyStatus,
} from "@/lib/admin-api";
import { adminErrorMessage } from "@/lib/admin-errors";
import { STRATEGY_SOURCE_LABEL, STRATEGY_STATUS_LABEL } from "@/lib/labels";
import { adminInvalidationKeys } from "../../api/invalidate";
import { useAdminMutation } from "../../api/use-admin-mutation";
import { asyncErrorRequestId } from "../../ui/async-content";
import { Field, FormFields, FormSheet } from "../../ui/form-sheet";
import { ErrorState, TableSkeleton } from "../../ui/states";
import {
  FormChoiceGroup,
  type FormChoiceOption,
} from "./form-choice-group";
import {
  EMPTY_PLAYBOOK_FORM,
  PLAYBOOK_FORM_COPY,
  buildPlaybookCreateInput,
  buildPlaybookUpdateInput,
  playbookFormFromPlaybook,
  playbookFormIsDirty,
  playbookSavedToast,
  validatePlaybookForm,
  type PlaybookForm,
  type PlaybookFormErrors,
} from "./strategy-model";

export type PlaybookFormFieldKey = "key" | "name" | "template";

const STATUS_OPTIONS: readonly FormChoiceOption<StrategyStatus>[] = [
  { value: "active", label: STRATEGY_STATUS_LABEL.active },
  { value: "draft", label: STRATEGY_STATUS_LABEL.draft },
];

const SOURCE_OPTIONS: readonly FormChoiceOption<StrategySource>[] = [
  { value: "user", label: STRATEGY_SOURCE_LABEL.user },
  { value: "preset", label: STRATEGY_SOURCE_LABEL.preset },
];

export interface PlaybookFormFieldsProps {
  readonly form: PlaybookForm;
  readonly errors: PlaybookFormErrors;
  readonly isEdit: boolean;
  readonly onChange: (patch: Partial<PlaybookForm>) => void;
  readonly onBlurField?: (field: PlaybookFormFieldKey) => void;
}

/** 打法表单主体（受控展示组件，便于 SSR 断言 JSON 错误定位与 aria）。 */
export function PlaybookFormFields({
  form,
  errors,
  isEdit,
  onChange,
  onBlurField,
}: PlaybookFormFieldsProps) {
  return (
    <FormFields>
      <div className="grid grid-cols-1 gap-4 sm:grid-cols-2">
        <Field label="key" htmlFor="playbook-key" required error={errors.key}>
          <Input
            id="playbook-key"
            value={form.key}
            maxLength={64}
            autoComplete="off"
            disabled={isEdit}
            placeholder="daban / custom_x"
            onBlur={() => onBlurField?.("key")}
            onChange={(event) => onChange({ key: event.target.value })}
          />
        </Field>
        <Field label="名称" htmlFor="playbook-name" required error={errors.name}>
          <Input
            id="playbook-name"
            value={form.name}
            maxLength={64}
            onBlur={() => onBlurField?.("name")}
            onChange={(event) => onChange({ name: event.target.value })}
          />
        </Field>
      </div>

      <Field label="说明" htmlFor="playbook-description">
        <Input
          id="playbook-description"
          value={form.description}
          maxLength={2000}
          onChange={(event) => onChange({ description: event.target.value })}
        />
      </Field>

      <div className="space-y-1.5">
        <Field
          label="template（JSON）"
          htmlFor="playbook-template"
          required
          error={errors.template}
        >
          <Textarea
            id="playbook-template"
            className="min-h-40 font-mono text-xs"
            value={form.template}
            spellCheck={false}
            onBlur={() => onBlurField?.("template")}
            onChange={(event) => onChange({ template: event.target.value })}
          />
        </Field>
        {errors.templateExcerpt ? (
          <pre
            data-slot="template-error-excerpt"
            aria-label="JSON 语法错误位置"
            className="overflow-x-auto rounded-md border border-destructive/40 bg-destructive/5 p-2 font-mono text-xs leading-5 text-destructive"
          >
            {errors.templateExcerpt}
          </pre>
        ) : null}
      </div>

      <FormChoiceGroup
        idPrefix="playbook-status"
        label="状态"
        value={form.status}
        options={STATUS_OPTIONS}
        onChange={(status) => onChange({ status })}
      />

      {isEdit ? null : (
        <FormChoiceGroup
          idPrefix="playbook-source"
          label="来源"
          value={form.source}
          options={SOURCE_OPTIONS}
          onChange={(source) => onChange({ source })}
        />
      )}
    </FormFields>
  );
}

export interface PlaybookFormSheetProps {
  readonly open: boolean;
  /** null = 新建；非 null = 编辑该 key。 */
  readonly editKey: string | null;
  /** 编辑时从详情查询拿到的完整打法（加载前 / 新建为 null）。 */
  readonly playbook: StrategyPlaybook | null;
  readonly detailError?: unknown;
  readonly onRetryDetail?: () => void;
  readonly onOpenChange: (open: boolean) => void;
}

interface CreatePlaybookVars {
  readonly input: StrategyPlaybookCreateInput;
  readonly key: string;
}

interface UpdatePlaybookVars {
  readonly key: string;
  readonly input: StrategyPlaybookUpdateInput;
}

function seedForm(
  editKey: string | null,
  playbook: StrategyPlaybook | null,
): PlaybookForm {
  if (editKey !== null && playbook) return playbookFormFromPlaybook(playbook);
  return EMPTY_PLAYBOOK_FORM;
}

export function PlaybookFormSheet({
  open,
  editKey,
  playbook,
  detailError,
  onRetryDetail,
  onOpenChange,
}: PlaybookFormSheetProps) {
  const [form, setForm] = React.useState<PlaybookForm>(() =>
    seedForm(editKey, playbook),
  );
  const [base, setBase] = React.useState<PlaybookForm>(() =>
    seedForm(editKey, playbook),
  );
  const [touched, setTouched] = React.useState<
    Partial<Record<PlaybookFormFieldKey, boolean>>
  >({});
  const [submitted, setSubmitted] = React.useState(false);
  const [serverError, setServerError] = React.useState<string | null>(null);
  const isEdit = editKey !== null;
  const identity = isEdit
    ? `edit:${editKey}:${playbook ? playbook.version : "loading"}`
    : "create";
  const activeIdentityRef = React.useRef<string | null>(null);

  React.useEffect(() => {
    if (!open) {
      activeIdentityRef.current = null;
      return;
    }
    if (activeIdentityRef.current === identity) return;
    activeIdentityRef.current = identity;
    const next = seedForm(editKey, playbook);
    setForm(next);
    setBase(next);
    setTouched({});
    setSubmitted(false);
    setServerError(null);
  }, [open, identity, editKey, playbook]);

  const createPlaybook = useAdminMutation<
    Awaited<ReturnType<typeof createAdminPlaybook>>,
    CreatePlaybookVars
  >({
    mutationFn: ({ input }) => createAdminPlaybook(input),
    invalidates: () => adminInvalidationKeys("playbooks.create"),
    successToast: (vars) => playbookSavedToast("create", vars.key),
    toastOnError: false,
    onSuccess: () => onOpenChange(false),
    onError: (error) => setServerError(adminErrorMessage(error)),
  });

  const updatePlaybook = useAdminMutation<
    Awaited<ReturnType<typeof updateAdminPlaybook>>,
    UpdatePlaybookVars
  >({
    mutationFn: ({ key, input }) => updateAdminPlaybook(key, input),
    invalidates: (vars) =>
      adminInvalidationKeys("playbooks.update", { playbookKey: vars.key }),
    successToast: (vars) => playbookSavedToast("update", vars.key),
    toastOnError: false,
    onSuccess: () => onOpenChange(false),
    onError: (error) => setServerError(adminErrorMessage(error)),
  });

  const isPending = createPlaybook.isPending || updatePlaybook.isPending;
  const waitingDetail = isEdit && playbook === null;
  const hasDetailError =
    waitingDetail && detailError !== undefined && detailError !== null;
  const dirty = playbookFormIsDirty(form, base);
  const validation = validatePlaybookForm(form, isEdit ? "edit" : "create");

  const errors: PlaybookFormErrors = {
    key: submitted || touched.key ? validation.errors.key : undefined,
    name: submitted || touched.name ? validation.errors.name : undefined,
    template:
      submitted || touched.template ? validation.errors.template : undefined,
    templateExcerpt:
      submitted || touched.template
        ? validation.errors.templateExcerpt
        : undefined,
  };
  const formError =
    serverError ??
    (submitted && !waitingDetail ? (validation.errors.form ?? null) : null);

  const patchForm = (patch: Partial<PlaybookForm>) => {
    setForm((prev) => ({ ...prev, ...patch }));
    setServerError(null);
  };

  const markTouched = (field: PlaybookFormFieldKey) => {
    setTouched((prev) => (prev[field] ? prev : { ...prev, [field]: true }));
  };

  const handleSubmit = () => {
    if (isPending || waitingDetail) return;
    setSubmitted(true);
    setServerError(null);
    if (editKey !== null) {
      const built = buildPlaybookUpdateInput(form);
      if (!built.ok) return;
      updatePlaybook.mutate({ key: editKey, input: built.input });
      return;
    }
    const built = buildPlaybookCreateInput(form);
    if (!built.ok) return;
    createPlaybook.mutate({ input: built.input, key: built.input.key });
  };

  return (
    <FormSheet
      open={open}
      onOpenChange={onOpenChange}
      title={editKey ? `编辑 ${editKey}` : PLAYBOOK_FORM_COPY.createTitle}
      description={
        isEdit
          ? PLAYBOOK_FORM_COPY.editDescription
          : PLAYBOOK_FORM_COPY.createDescription
      }
      submitLabel={
        isEdit
          ? PLAYBOOK_FORM_COPY.editSubmitLabel
          : PLAYBOOK_FORM_COPY.createSubmitLabel
      }
      pendingLabel={isEdit ? "保存中…" : "创建中…"}
      isPending={isPending}
      submitDisabled={waitingDetail}
      error={formError}
      dirty={dirty}
      onSubmit={handleSubmit}
    >
      {waitingDetail ? (
        hasDetailError ? (
          <ErrorState
            inline
            message={`加载打法详情失败：${adminErrorMessage(detailError)}`}
            requestId={asyncErrorRequestId(detailError)}
            onRetry={onRetryDetail}
          />
        ) : (
          <TableSkeleton rows={3} />
        )
      ) : (
        <PlaybookFormFields
          form={form}
          errors={errors}
          isEdit={isEdit}
          onChange={patchForm}
          onBlurField={markTouched}
        />
      )}
    </FormSheet>
  );
}
