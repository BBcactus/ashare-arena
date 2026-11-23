/**
 * 打法表单（新建/编辑/agent 弹窗内新建共用）。
 *
 * 后端 `playbook.template` 是 JSONB，规则都写在 template 里；表单只把常用键
 * 拆成可读字段，未知键原样保留（`extra`），避免编辑一次把别人自定义的规则洗掉。
 */
import { Input } from "@/components/ui/input";
import { Label } from "@/components/ui/label";
import { Textarea } from "@/components/ui/textarea";
import { StatusToggle, VisibilityToggle } from "@/components/strategy/role-form";
import { Picker } from "@/components/strategy/picker";
import type {
  StrategyPlaybook,
  StrategyPlaybookCreateBody,
  StrategyStatus,
  StrategyVisibility,
} from "@/lib/strategy-types";

/** 后端 `PLAYBOOK_KEY_RE`：小写字母开头的字母/数字/下划线，2–64 字符。 */
export const PLAYBOOK_KEY_RE = /^[a-z][a-z0-9_]{1,63}$/;

/** 内置打法的 mode 中文名；未知值原样显示（自定义模板可以写别的）。 */
export const PLAYBOOK_MODE_LABEL: Record<string, string> = {
  daban: "打板",
  jieli: "接力",
  erjin3: "二进三",
  shouyin: "首阴",
  shouban: "首板",
  ma5_pullback: "五日线回踩",
  trend_follow: "趋势跟随",
  low_absorb: "低吸",
  sector_rotate: "板块轮动",
};

const KNOWN_TEMPLATE_KEYS = new Set([
  "mode",
  "entry",
  "exit",
  "entry_window",
  "sizing_pct",
  "stop_loss_pct",
  "take_profit_pct",
  "scenario",
  "risk_controls",
  "notes",
]);

export interface PlaybookForm {
  key: string;
  name: string;
  description: string;
  /** 可见性：私有只有自己（同一用户名下 agent 共用）能看到，公开其他登录用户只读可选。 */
  visibility: StrategyVisibility;
  status: StrategyStatus;
  mode: string;
  entry: string;
  exit: string;
  entryWindow: string;
  sizingPct: string;
  stopLossPct: string;
  takeProfitPct: string;
  scenario: string;
  riskControls: string;
  notes: string;
  /** template 里不认识的键，提交时原样带回去。 */
  extra: Record<string, unknown>;
}

export const EMPTY_PLAYBOOK_FORM: PlaybookForm = {
  key: "",
  name: "",
  description: "",
  visibility: "private",
  status: "active",
  mode: "daban",
  entry: "",
  exit: "",
  entryWindow: "",
  sizingPct: "20",
  stopLossPct: "-5",
  takeProfitPct: "",
  scenario: "",
  riskControls: "",
  notes: "",
  extra: {},
};

function text(value: unknown): string {
  return typeof value === "string" ? value : "";
}

function numText(value: unknown): string {
  return typeof value === "number" && Number.isFinite(value) ? String(value) : "";
}

function splitRules(value: string): string[] {
  return value
    .split(/[\n,，、]+/)
    .map((item) => item.trim())
    .filter(Boolean);
}

export function playbookToForm(playbook: StrategyPlaybook): PlaybookForm {
  const template = playbook.template ?? {};
  const extra = Object.fromEntries(
    Object.entries(template).filter(([key]) => !KNOWN_TEMPLATE_KEYS.has(key)),
  );
  const controls = template.risk_controls;
  return {
    key: playbook.key,
    name: playbook.name,
    description: playbook.description ?? "",
    visibility: playbook.visibility,
    status: playbook.status,
    mode: text(template.mode) || "daban",
    entry: text(template.entry),
    exit: text(template.exit),
    entryWindow: text(template.entry_window),
    sizingPct: numText(template.sizing_pct) || "20",
    stopLossPct: numText(template.stop_loss_pct) || "-5",
    takeProfitPct: numText(template.take_profit_pct),
    scenario: text(template.scenario),
    riskControls: Array.isArray(controls) ? controls.join("\n") : text(controls),
    notes: text(template.notes),
    extra,
  };
}

/** AI 草稿回填：不要求 id/source 等元数据。 */
export function draftToPlaybookForm(draft: {
  key: string;
  name: string;
  description?: string | null;
  template: Record<string, unknown>;
  status?: StrategyStatus;
}): PlaybookForm {
  return playbookToForm({
    id: null,
    key: draft.key,
    name: draft.name,
    version: 0,
    description: draft.description ?? null,
    source: "user",
    agent_id: null,
    user_id: null,
    shared: false,
    visibility: "private",
    can_edit: true,
    status: draft.status ?? "active",
    template: draft.template,
    created_at: null,
    updated_at: null,
  } as StrategyPlaybook);
}

function optionalNumber(value: string, label: string): number | string | null {
  if (!value.trim()) return null;
  const parsed = Number(value);
  if (!Number.isFinite(parsed)) return `${label}必须是数字`;
  return parsed;
}

/** 表单 → template；返回 string 表示校验错误。 */
export function buildPlaybookTemplate(
  form: PlaybookForm,
): Record<string, unknown> | string {
  const sizing = optionalNumber(form.sizingPct, "仓位比例");
  if (typeof sizing === "string") return sizing;
  if (sizing === null) return "仓位比例不能为空";
  const stop = optionalNumber(form.stopLossPct, "止损比例");
  if (typeof stop === "string") return stop;
  if (stop === null) return "止损比例不能为空";
  const take = optionalNumber(form.takeProfitPct, "止盈比例");
  if (typeof take === "string") return take;

  const template: Record<string, unknown> = { ...form.extra };
  template.mode = form.mode.trim() || "daban";
  template.sizing_pct = sizing;
  template.stop_loss_pct = stop;
  for (const [key, value] of [
    ["entry", form.entry.trim()],
    ["exit", form.exit.trim()],
    ["entry_window", form.entryWindow.trim()],
    ["scenario", form.scenario.trim()],
    ["notes", form.notes.trim()],
  ] as const) {
    if (value) template[key] = value;
  }
  if (take !== null) template.take_profit_pct = take;
  const controls = splitRules(form.riskControls);
  if (controls.length) template.risk_controls = controls;
  return template;
}

/** 表单 → 新建请求体（归属由后端按凭证落 user_id，前端不传）。 */
export function buildPlaybookBody(
  form: PlaybookForm,
): StrategyPlaybookCreateBody | string {
  const key = form.key.trim();
  if (!PLAYBOOK_KEY_RE.test(key)) {
    return "key 只能是小写字母开头的字母/数字/下划线，2–64 字符";
  }
  const name = form.name.trim();
  if (!name) return "中文名不能为空";
  const template = buildPlaybookTemplate(form);
  if (typeof template === "string") return template;
  return {
    key,
    name,
    template,
    description: form.description.trim() || null,
    visibility: form.visibility,
    status: form.status,
  };
}

export function PlaybookFields({
  form,
  setForm,
  keyEditable,
}: {
  form: PlaybookForm;
  setForm: (updater: (form: PlaybookForm) => PlaybookForm) => void;
  keyEditable: boolean;
}) {
  const modeOptions = Object.entries(PLAYBOOK_MODE_LABEL).map(([value, label]) => ({
    value,
    label,
  }));
  return (
    <>
      <div className="grid grid-cols-2 gap-3">
        <div className="space-y-1.5">
          <Label htmlFor="playbook-key">Key</Label>
          <Input
            id="playbook-key"
            className="font-mono"
            value={form.key}
            maxLength={64}
            autoComplete="off"
            disabled={!keyEditable}
            placeholder="my_daban"
            onChange={(event) =>
              setForm((current) => ({ ...current, key: event.target.value }))
            }
          />
        </div>
        <div className="space-y-1.5">
          <Label htmlFor="playbook-name">中文名</Label>
          <Input
            id="playbook-name"
            value={form.name}
            maxLength={64}
            onChange={(event) =>
              setForm((current) => ({ ...current, name: event.target.value }))
            }
          />
        </div>
      </div>
      <div className="space-y-1.5">
        <Label htmlFor="playbook-description">说明</Label>
        <Input
          id="playbook-description"
          value={form.description}
          maxLength={500}
          onChange={(event) =>
            setForm((current) => ({
              ...current,
              description: event.target.value,
            }))
          }
        />
      </div>
      <div className="grid grid-cols-2 gap-3">
        <div className="space-y-1.5">
          <Label>风格 / 类型</Label>
          <Picker
            value={form.mode}
            options={modeOptions}
            onChange={(mode) => setForm((current) => ({ ...current, mode }))}
          />
        </div>
        <div className="space-y-1.5">
          <Label htmlFor="playbook-entry-window">适用时段</Label>
          <Input
            id="playbook-entry-window"
            value={form.entryWindow}
            placeholder="09:35-14:30"
            onChange={(event) =>
              setForm((current) => ({
                ...current,
                entryWindow: event.target.value,
              }))
            }
          />
        </div>
      </div>
      <div className="grid gap-3 sm:grid-cols-2">
        <div className="space-y-1.5">
          <Label htmlFor="playbook-entry">买入规则</Label>
          <Textarea
            id="playbook-entry"
            className="min-h-20"
            value={form.entry}
            placeholder="什么条件下买、买多少"
            onChange={(event) =>
              setForm((current) => ({ ...current, entry: event.target.value }))
            }
          />
        </div>
        <div className="space-y-1.5">
          <Label htmlFor="playbook-exit">卖出规则</Label>
          <Textarea
            id="playbook-exit"
            className="min-h-20"
            value={form.exit}
            placeholder="止盈 / 止损 / 离场条件"
            onChange={(event) =>
              setForm((current) => ({ ...current, exit: event.target.value }))
            }
          />
        </div>
      </div>
      <div className="space-y-1.5">
        <Label htmlFor="playbook-scenario">适用场景</Label>
        <Input
          id="playbook-scenario"
          value={form.scenario}
          placeholder="情绪回暖 / 主线明确 / 缩量震荡"
          onChange={(event) =>
            setForm((current) => ({ ...current, scenario: event.target.value }))
          }
        />
      </div>
      <div className="grid grid-cols-3 gap-3">
        {(
          [
            ["sizingPct", "单票仓位（%）"],
            ["stopLossPct", "止损（%）"],
            ["takeProfitPct", "止盈（%）"],
          ] as const
        ).map(([field, label]) => (
          <div key={field} className="space-y-1.5">
            <Label htmlFor={`playbook-${field}`}>{label}</Label>
            <Input
              id={`playbook-${field}`}
              type="number"
              inputMode="decimal"
              value={form[field]}
              onChange={(event) =>
                setForm((current) => ({ ...current, [field]: event.target.value }))
              }
            />
          </div>
        ))}
      </div>
      <div className="space-y-1.5">
        <Label htmlFor="playbook-risk">风控 / 禁用项（一行一条）</Label>
        <Textarea
          id="playbook-risk"
          className="min-h-20"
          value={form.riskControls}
          placeholder={"不碰 ST\n单票不超过 15%"}
          onChange={(event) =>
            setForm((current) => ({
              ...current,
              riskControls: event.target.value,
            }))
          }
        />
      </div>
      <div className="space-y-1.5">
        <Label htmlFor="playbook-notes">长文本说明</Label>
        <Textarea
          id="playbook-notes"
          className="min-h-24"
          value={form.notes}
          placeholder="给 agent 的实现提示、复盘点、边界条件"
          onChange={(event) =>
            setForm((current) => ({ ...current, notes: event.target.value }))
          }
        />
      </div>
      <div className="flex flex-wrap items-center gap-6">
        <div className="space-y-1.5">
          <Label>可见性</Label>
          <VisibilityToggle
            value={form.visibility}
            onChange={(visibility) =>
              setForm((current) => ({ ...current, visibility }))
            }
          />
        </div>
        <div className="space-y-1.5">
          <Label>状态</Label>
          <StatusToggle
            value={form.status}
            onChange={(status) => setForm((current) => ({ ...current, status }))}
          />
        </div>
      </div>
    </>
  );
}
