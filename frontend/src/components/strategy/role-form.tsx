import { EmptyState } from "@/components/market/data-state";
/**
 * 角色表单（新建/编辑/agent 弹窗内新建共用）。
 *
 * 归属口径：角色是**用户私有**资源——同一用户名下所有 agent 都能选用，
 * 换用户登录看不到私有角色；`visibility=public` 后其他登录用户只读可选。
 * 表单不传 source / agent_id，后端按当前凭证落归属。
 */
import { Input } from "@/components/ui/input";
import { Label } from "@/components/ui/label";
import { Button } from "@/components/ui/button";
import { Textarea } from "@/components/ui/textarea";
import { STRATEGY_STATUS_LABEL } from "@/lib/labels";
import type {
  StrategyBrief,
  StrategyMandate,
  StrategyRole,
  StrategyRoleCreateBody,
  StrategyStatus,
} from "@/lib/strategy-types";

export type BriefForm = Required<StrategyBrief>;

const EMPTY_BRIEF: BriefForm = {
  persona: "",
  buy_logic: "",
  sell_logic: "",
  risk_discipline: "",
  notes: "",
};

export const BRIEF_FIELDS: {
  key: keyof BriefForm;
  label: string;
  placeholder: string;
}[] = [
  { key: "persona", label: "人设", placeholder: "角色设定、说话与决策风格" },
  { key: "buy_logic", label: "买入逻辑", placeholder: "什么条件下买" },
  { key: "sell_logic", label: "卖出逻辑", placeholder: "止盈 / 止损 / 离场" },
  { key: "risk_discipline", label: "风控纪律", placeholder: "不可逾越的红线" },
  { key: "notes", label: "注意事项", placeholder: "其他补充" },
];

export interface RoleForm {
  name: string;
  /** 百分数输入（20 表示 20%），提交时除以 100。 */
  max_position_pct: string;
  max_gross_pct: string;
  max_daily_loss_pct: string;
  max_trades_per_day: string;
  allowed_playbooks: string[];
  forbidden: string;
  tags: string;
  /** 角色预设订阅（逗号分隔的事件类型），选修这个角色时带出。 */
  preset_subscriptions: string;
  style: string;
  horizon: string;
  brief: BriefForm;
  visibility: "private" | "public";
  status: StrategyStatus;
}

export const EMPTY_ROLE_FORM: RoleForm = {
  name: "",
  max_position_pct: "20",
  max_gross_pct: "80",
  max_daily_loss_pct: "3",
  max_trades_per_day: "5",
  allowed_playbooks: [],
  forbidden: "",
  tags: "",
  preset_subscriptions: "",
  style: "",
  horizon: "",
  brief: { ...EMPTY_BRIEF },
  visibility: "private",
  status: "active",
};

function toNumberOrNull(value: string): number | null {
  const trimmed = value.trim();
  if (!trimmed) return null;
  const num = Number(trimmed);
  return Number.isFinite(num) ? num : null;
}

export function splitList(value: string): string[] {
  return value
    .split(/[,，\s]+/)
    .map((item) => item.trim())
    .filter(Boolean);
}

function buildBrief(brief: BriefForm): StrategyBrief | null {
  const entries = Object.entries(brief)
    .map(([key, value]) => [key, value.trim()] as const)
    .filter(([, value]) => value.length > 0);
  return entries.length ? Object.fromEntries(entries) : null;
}

function buildMandate(form: RoleForm): StrategyMandate | string {
  const position = toNumberOrNull(form.max_position_pct);
  const gross = toNumberOrNull(form.max_gross_pct);
  const daily = toNumberOrNull(form.max_daily_loss_pct);
  const trades = toNumberOrNull(form.max_trades_per_day);
  if (position === null || gross === null || daily === null || trades === null) {
    return "四个风控数字都要填";
  }
  if ([position, gross, daily].some((value) => value < 0 || value > 100)) {
    return "比例只能填 0–100（百分数）";
  }
  if (trades < 0) return "日交易上限不能为负";
  return {
    max_position_pct: position / 100,
    max_gross_pct: gross / 100,
    max_daily_loss_pct: daily / 100,
    max_trades_per_day: Math.trunc(trades),
  };
}

export function roleToForm(role: StrategyRole): RoleForm {
  return {
    name: role.name,
    max_position_pct: String(role.mandate.max_position_pct * 100),
    max_gross_pct: String(role.mandate.max_gross_pct * 100),
    max_daily_loss_pct: String(role.mandate.max_daily_loss_pct * 100),
    max_trades_per_day: String(role.mandate.max_trades_per_day),
    allowed_playbooks: [...role.allowed_playbooks],
    forbidden: role.forbidden.join(", "),
    tags: role.tags.join(", "),
    preset_subscriptions: (role.preset_subscriptions ?? []).join(", "),
    style: role.style ?? "",
    horizon: role.horizon ?? "",
    brief: { ...EMPTY_BRIEF, ...(role.brief ?? {}) },
    visibility: role.visibility,
    status: role.status,
  };
}

/** 表单 → 请求体；返回 string 表示校验错误（不静默兜底）。 */
export function buildRoleBody(
  form: RoleForm,
  status: StrategyStatus = form.status,
): StrategyRoleCreateBody | string {
  const mandate = buildMandate(form);
  if (typeof mandate === "string") return mandate;
  const name = form.name.trim();
  if (!name) return "角色名不能为空";
  return {
    name,
    mandate,
    allowed_playbooks: form.allowed_playbooks,
    forbidden: splitList(form.forbidden),
    tags: splitList(form.tags),
    preset_subscriptions: splitList(form.preset_subscriptions),
    style: form.style.trim() || null,
    horizon: form.horizon.trim() || null,
    brief: buildBrief(form.brief),
    visibility: form.visibility,
    status,
  };
}

export function StatusToggle({
  value,
  onChange,
}: {
  value: StrategyStatus;
  onChange: (status: StrategyStatus) => void;
}) {
  return (
    <div className="flex gap-1">
      {(["active", "draft"] as const).map((status) => (
        <Button
          key={status}
          type="button"
          size="sm"
          variant={value === status ? "default" : "outline"}
          className="h-7 px-2 text-xs"
          onClick={() => onChange(status)}
        >
          {STRATEGY_STATUS_LABEL[status]}
        </Button>
      ))}
    </div>
  );
}

export function VisibilityToggle({
  value,
  onChange,
}: {
  value: "private" | "public";
  onChange: (value: "private" | "public") => void;
}) {
  return (
    <div className="flex gap-1">
      {(
        [
          ["private", "私有"],
          ["public", "公开"],
        ] as const
      ).map(([key, label]) => (
        <Button
          key={key}
          type="button"
          size="sm"
          variant={value === key ? "default" : "outline"}
          className="h-7 px-2 text-xs"
          onClick={() => onChange(key)}
        >
          {label}
        </Button>
      ))}
    </div>
  );
}

/** 打法来源标记：预设「内置」、自己「我的」、他人的公开打法「公开」；草稿单独标出来。 */
function playbookTag(playbook: {
  source?: string;
  can_edit?: boolean;
  status?: string;
}): string {
  if (playbook.source === "preset") return " · 内置";
  if (playbook.status && playbook.status !== "active") return " · 草稿";
  return playbook.can_edit ? " · 我的" : " · 公开";
}

export function RoleFields({
  form,
  setForm,
  playbooks,
}: {
  form: RoleForm;
  setForm: (updater: (form: RoleForm) => RoleForm) => void;
  playbooks: {
    key: string;
    name: string;
    source?: string;
    can_edit?: boolean;
    status?: string;
  }[];
}) {
  function togglePlaybook(key: string) {
    setForm((current) => ({
      ...current,
      allowed_playbooks: current.allowed_playbooks.includes(key)
        ? current.allowed_playbooks.filter((item) => item !== key)
        : [...current.allowed_playbooks, key],
    }));
  }

  return (
    <>
      <div className="space-y-1.5">
        <Label htmlFor="role-name">角色名</Label>
        <Input
          id="role-name"
          value={form.name}
          maxLength={64}
          autoComplete="off"
          onChange={(event) =>
            setForm((current) => ({ ...current, name: event.target.value }))
          }
        />
      </div>
      <div className="grid grid-cols-2 gap-3">
        {(
          [
            ["max_position_pct", "单票上限（%）"],
            ["max_gross_pct", "总仓位上限（%）"],
            ["max_daily_loss_pct", "日内止损（%）"],
            ["max_trades_per_day", "日交易上限（笔）"],
          ] as const
        ).map(([field, label]) => (
          <div key={field} className="space-y-1.5">
            <Label htmlFor={`role-${field}`}>{label}</Label>
            <Input
              id={`role-${field}`}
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
        <Label>允许打法</Label>
        {playbooks.length === 0 ? (
          <EmptyState message="还没有可用打法" />
        ) : (
          <div className="flex flex-wrap gap-1">
            {playbooks.map((playbook) => (
              <Button
                key={playbook.key}
                type="button"
                size="sm"
                variant={
                  form.allowed_playbooks.includes(playbook.key)
                    ? "default"
                    : "outline"
                }
                className="h-7 px-2 text-xs"
                onClick={() => togglePlaybook(playbook.key)}
              >
                {playbook.name}
                {playbookTag(playbook)}
              </Button>
            ))}
          </div>
        )}
      </div>
      <div className="space-y-1.5">
        <Label htmlFor="role-forbidden">禁用项（逗号分隔）</Label>
        <Input
          id="role-forbidden"
          value={form.forbidden}
          autoComplete="off"
          onChange={(event) =>
            setForm((current) => ({ ...current, forbidden: event.target.value }))
          }
        />
      </div>
      <div className="grid grid-cols-2 gap-3">
        <div className="space-y-1.5">
          <Label htmlFor="role-style">风格</Label>
          <Input
            id="role-style"
            value={form.style}
            maxLength={200}
            onChange={(event) =>
              setForm((current) => ({ ...current, style: event.target.value }))
            }
          />
        </div>
        <div className="space-y-1.5">
          <Label htmlFor="role-horizon">持有周期</Label>
          <Input
            id="role-horizon"
            value={form.horizon}
            maxLength={32}
            placeholder="3d / 5d / 20d"
            onChange={(event) =>
              setForm((current) => ({ ...current, horizon: event.target.value }))
            }
          />
        </div>
      </div>
      <div className="space-y-1.5">
        <Label htmlFor="role-tags">标签（逗号分隔）</Label>
        <Input
          id="role-tags"
          value={form.tags}
          autoComplete="off"
          placeholder="游资, 打板, 短线"
          onChange={(event) =>
            setForm((current) => ({ ...current, tags: event.target.value }))
          }
        />
      </div>
      <div className="space-y-1.5">
        <Label htmlFor="role-preset-subs">预设订阅（逗号分隔）</Label>
        <Input
          id="role-preset-subs"
          value={form.preset_subscriptions}
          autoComplete="off"
          placeholder="market.limit_up, market.sector_surge"
          onChange={(event) =>
            setForm((current) => ({
              ...current,
              preset_subscriptions: event.target.value,
            }))
          }
        />
      </div>
      <div className="space-y-3 border-t pt-3">
        <p className="text-sm font-medium">长文本说明</p>
        {BRIEF_FIELDS.map(({ key, label, placeholder }) => (
          <div key={key} className="space-y-1.5">
            <Label htmlFor={`role-brief-${key}`}>{label}</Label>
            <Textarea
              id={`role-brief-${key}`}
              className="min-h-20"
              value={form.brief[key]}
              placeholder={placeholder}
              onChange={(event) =>
                setForm((current) => ({
                  ...current,
                  brief: { ...current.brief, [key]: event.target.value },
                }))
              }
            />
          </div>
        ))}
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
