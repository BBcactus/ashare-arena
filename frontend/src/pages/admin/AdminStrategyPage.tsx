import { useEffect, useState } from "react";
import {
  useMutation,
  useQueries,
  useQuery,
  useQueryClient,
} from "@tanstack/react-query";

import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Card, CardContent, CardHeader, CardTitle } from "@/components/ui/card";
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from "@/components/ui/dialog";
import { Input } from "@/components/ui/input";
import { Label } from "@/components/ui/label";
import { Skeleton } from "@/components/ui/skeleton";
import {
  Table,
  TableBody,
  TableCell,
  TableHead,
  TableHeader,
  TableRow,
} from "@/components/ui/table";
import { Tabs, TabsContent, TabsList, TabsTrigger } from "@/components/ui/tabs";
import { Textarea } from "@/components/ui/textarea";
import {
  createAdminPlaybook,
  createAdminRole,
  deleteAdminRole,
  getAdminPlaybook,
  listAdminPlaybooks,
  listAdminRoles,
  updateAdminPlaybook,
  updateAdminRole,
  type StrategyBrief,
  type StrategyMandate,
  type StrategyPlaybook,
  type StrategyPlaybookSummary,
  type StrategyRole,
  type StrategySource,
  type StrategyStatus,
} from "@/lib/admin-api";
import { cn } from "@/lib/utils";

const SOURCE_LABEL: Record<StrategySource, string> = {
  preset: "预设",
  user: "用户",
  agent: "智能体",
};

const STATUS_LABEL: Record<StrategyStatus, string> = {
  active: "启用",
  draft: "草稿",
};

/* ---------------- 长文本说明（5 固定区块） ---------------- */

type BriefForm = Required<StrategyBrief>;

const EMPTY_BRIEF: BriefForm = {
  persona: "",
  buy_logic: "",
  sell_logic: "",
  risk_discipline: "",
  notes: "",
};

const BRIEF_FIELDS: { key: keyof BriefForm; label: string; placeholder: string }[] = [
  { key: "persona", label: "人设", placeholder: "角色设定、说话与决策风格" },
  { key: "buy_logic", label: "买入逻辑", placeholder: "什么条件下买" },
  { key: "sell_logic", label: "卖出逻辑", placeholder: "止盈 / 止损 / 离场" },
  { key: "risk_discipline", label: "风控纪律", placeholder: "不可逾越的红线" },
  { key: "notes", label: "注意事项", placeholder: "其他补充" },
];

/** 表单 → brief：空串剔除；全空返回 null（后端存 NULL）。 */
function buildBrief(brief: BriefForm): StrategyBrief | null {
  const entries = Object.entries(brief)
    .map(([key, value]) => [key, value.trim()] as const)
    .filter(([, value]) => value.length > 0);
  return entries.length ? Object.fromEntries(entries) : null;
}

function briefToForm(brief: StrategyBrief | null | undefined): BriefForm {
  return { ...EMPTY_BRIEF, ...(brief ?? {}) };
}

function BriefFields({
  idPrefix,
  value,
  onChange,
}: {
  idPrefix: string;
  value: BriefForm;
  onChange: (brief: BriefForm) => void;
}) {
  return (
    <div className="space-y-3 border-t pt-3">
      <p className="text-sm font-medium">长文本说明</p>
      {BRIEF_FIELDS.map(({ key, label, placeholder }) => (
        <div key={key} className="space-y-1.5">
          <Label htmlFor={`${idPrefix}-brief-${key}`}>{label}</Label>
          <Textarea
            id={`${idPrefix}-brief-${key}`}
            className="min-h-20"
            value={value[key]}
            placeholder={placeholder}
            onChange={(event) => onChange({ ...value, [key]: event.target.value })}
          />
        </div>
      ))}
    </div>
  );
}

/* ---------------- 角色表单 ---------------- */

interface RoleForm {
  name: string;
  /** 以下三个是百分数输入（20 表示 20%），提交时除以 100。 */
  capital: string;
  max_position_pct: string;
  max_gross_pct: string;
  max_daily_loss_pct: string;
  max_trades_per_day: string;
  allowed_playbooks: string[];
  forbidden: string;
  /** 分类标签（游资 / 基金经理 / 短线…），逗号分隔，展示用，不参与风控。 */
  tags: string;
  style: string;
  horizon: string;
  brief: BriefForm;
  source: StrategySource;
  status: StrategyStatus;
}

const EMPTY_ROLE_FORM: RoleForm = {
  name: "",
  capital: "500000",
  max_position_pct: "20",
  max_gross_pct: "80",
  max_daily_loss_pct: "3",
  max_trades_per_day: "5",
  allowed_playbooks: [],
  forbidden: "",
  tags: "",
  style: "",
  horizon: "",
  brief: { ...EMPTY_BRIEF },
  source: "user",
  status: "active",
};

function toNumberOrNull(value: string): number | null {
  const trimmed = value.trim();
  if (!trimmed) return null;
  const num = Number(trimmed);
  return Number.isFinite(num) ? num : null;
}

function pctText(ratio: number | null | undefined): string {
  if (ratio === null || ratio === undefined) return "—";
  const pct = ratio * 100;
  return `${Number.isInteger(pct) ? pct.toFixed(0) : pct.toFixed(1)}%`;
}

/** 表单 → mandate；任一字段非法时返回错误文案（不静默兜 0）。 */
function buildMandate(form: RoleForm): StrategyMandate | string {
  const capital = toNumberOrNull(form.capital);
  const position = toNumberOrNull(form.max_position_pct);
  const gross = toNumberOrNull(form.max_gross_pct);
  const daily = toNumberOrNull(form.max_daily_loss_pct);
  const trades = toNumberOrNull(form.max_trades_per_day);
  if (
    capital === null ||
    position === null ||
    gross === null ||
    daily === null ||
    trades === null
  ) {
    return "mandate 五个字段都要填数字";
  }
  return {
    capital,
    max_position_pct: position / 100,
    max_gross_pct: gross / 100,
    max_daily_loss_pct: daily / 100,
    max_trades_per_day: Math.trunc(trades),
  };
}

function splitList(value: string): string[] {
  return value
    .split(/[,，\s]+/)
    .map((item) => item.trim())
    .filter(Boolean);
}

function mandateSummary(mandate: StrategyMandate | null | undefined) {
  if (!mandate) return "—";
  return [
    `资金 ${mandate.capital}`,
    `单票 ${pctText(mandate.max_position_pct)}`,
    `总仓 ${pctText(mandate.max_gross_pct)}`,
    `日止损 ${pctText(mandate.max_daily_loss_pct)}`,
    `日交易 ${mandate.max_trades_per_day} 笔`,
  ].join(" · ");
}

/* ---------------- 打法表单 ---------------- */

interface PlaybookForm {
  key: string;
  name: string;
  description: string;
  status: StrategyStatus;
  source: StrategySource;
  template: string;
}

const EMPTY_PLAYBOOK_FORM: PlaybookForm = {
  key: "",
  name: "",
  description: "",
  status: "active",
  source: "user",
  template:
    '{\n  "mode": "daban",\n  "sizing_pct": 20,\n  "stop_loss_pct": -5\n}',
};

/** 「谁创建」：source=agent 时 agent_id 高亮（私有条目归属人决定可见性）。 */
function Attribution({
  source,
  agentId,
}: {
  source: StrategySource;
  agentId: number | null | undefined;
}) {
  return (
    <div className="flex items-center gap-1.5">
      <Badge variant={source === "preset" ? "secondary" : "outline"}>
        {SOURCE_LABEL[source] ?? source}
      </Badge>
      <span
        className={cn(
          "num text-xs tabular-nums",
          source === "agent" ? "font-medium text-up" : "text-muted-foreground"
        )}
      >
        {agentId === null || agentId === undefined ? "—" : `#${agentId}`}
      </span>
    </div>
  );
}

export function AdminStrategyPage() {
  const queryClient = useQueryClient();

  const [roleForm, setRoleForm] = useState<RoleForm>(EMPTY_ROLE_FORM);
  const [roleCreateOpen, setRoleCreateOpen] = useState(false);
  const [roleEditTarget, setRoleEditTarget] = useState<StrategyRole | null>(null);
  const [roleDeleteTarget, setRoleDeleteTarget] = useState<StrategyRole | null>(
    null
  );
  const [roleError, setRoleError] = useState("");

  const [playbookForm, setPlaybookForm] = useState<PlaybookForm>(
    EMPTY_PLAYBOOK_FORM
  );
  const [playbookCreateOpen, setPlaybookCreateOpen] = useState(false);
  const [playbookEditKey, setPlaybookEditKey] = useState<string | null>(null);
  const [playbookError, setPlaybookError] = useState("");
  const [notice, setNotice] = useState("");

  const roles = useQuery({
    queryKey: ["admin", "strategy", "roles"],
    queryFn: listAdminRoles,
  });
  const playbooks = useQuery({
    queryKey: ["admin", "strategy", "playbooks"],
    queryFn: listAdminPlaybooks,
  });

  const roleItems = roles.data?.fact?.items ?? [];
  const playbookItems = playbooks.data?.fact?.items ?? [];

  // 列表接口不带 agent_id / template，详情并发拉一次；编辑弹窗直接复用这份缓存。
  const playbookDetails = useQueries({
    queries: playbookItems.map((playbook) => ({
      queryKey: ["admin", "strategy", "playbook", playbook.key],
      queryFn: () => getAdminPlaybook(playbook.key),
      staleTime: 60_000,
    })),
  });
  const playbookByKey = new Map<string, StrategyPlaybook>();
  playbookDetails.forEach((query) => {
    const playbook = query.data?.fact?.playbook;
    if (playbook) playbookByKey.set(playbook.key, playbook);
  });

  const editPlaybook = playbookEditKey
    ? (playbookByKey.get(playbookEditKey) ?? null)
    : null;
  const editPlaybookLoaded = playbookEditKey
    ? playbookItems.some((item) => item.key === playbookEditKey) &&
      playbookByKey.has(playbookEditKey)
    : false;

  useEffect(() => {
    if (!editPlaybook) return;
    setPlaybookForm({
      key: editPlaybook.key,
      name: editPlaybook.name,
      description: editPlaybook.description ?? "",
      status: editPlaybook.status,
      source: editPlaybook.source,
      template: JSON.stringify(editPlaybook.template ?? {}, null, 2),
    });
  }, [editPlaybook]);

  const refresh = () =>
    queryClient.invalidateQueries({ queryKey: ["admin", "strategy"] });

  const createRole = useMutation({
    mutationFn: (input: {
      name: string;
      mandate: StrategyMandate;
      allowed_playbooks: string[];
      forbidden: string[];
      style: string | null;
      horizon: string | null;
      brief: StrategyBrief | null;
      source: StrategySource;
      status: StrategyStatus;
    }) => createAdminRole(input),
    onSuccess: (data) => {
      setRoleCreateOpen(false);
      setRoleForm(EMPTY_ROLE_FORM);
      setRoleError("");
      setNotice((data.fact?.warnings ?? []).join("；"));
      void refresh();
    },
  });

  const updateRole = useMutation({
    mutationFn: (input: {
      original: string;
      body: {
        name?: string;
        mandate: StrategyMandate;
        allowed_playbooks: string[];
        forbidden: string[];
        style: string | null;
        horizon: string | null;
        brief: StrategyBrief | null;
        status: StrategyStatus;
      };
    }) => updateAdminRole(input.original, input.body),
    onSuccess: (data) => {
      setRoleEditTarget(null);
      setRoleError("");
      setNotice((data.fact?.warnings ?? []).join("；"));
      void refresh();
    },
  });

  const removeRole = useMutation({
    mutationFn: (name: string) => deleteAdminRole(name),
    onSuccess: () => {
      setRoleDeleteTarget(null);
      void refresh();
    },
  });

  const createPlaybook = useMutation({
    mutationFn: (input: {
      key: string;
      name: string;
      template: Record<string, unknown>;
      description: string | null;
      source: StrategySource;
      status: StrategyStatus;
    }) => createAdminPlaybook(input),
    onSuccess: () => {
      setPlaybookCreateOpen(false);
      setPlaybookForm(EMPTY_PLAYBOOK_FORM);
      setPlaybookError("");
      void refresh();
    },
  });

  const updatePlaybook = useMutation({
    mutationFn: (input: {
      key: string;
      body: {
        template: Record<string, unknown>;
        name: string;
        description: string | null;
        status: StrategyStatus;
      };
    }) => updateAdminPlaybook(input.key, input.body),
    onSuccess: () => {
      setPlaybookEditKey(null);
      setPlaybookForm(EMPTY_PLAYBOOK_FORM);
      setPlaybookError("");
      void refresh();
    },
  });

  function openRoleCreate() {
    createRole.reset();
    setRoleForm(EMPTY_ROLE_FORM);
    setRoleError("");
    setRoleCreateOpen(true);
  }

  function openRoleEdit(role: StrategyRole) {
    updateRole.reset();
    setRoleError("");
    setRoleForm({
      name: role.name,
      capital: String(role.mandate.capital),
      max_position_pct: String(role.mandate.max_position_pct * 100),
      max_gross_pct: String(role.mandate.max_gross_pct * 100),
      max_daily_loss_pct: String(role.mandate.max_daily_loss_pct * 100),
      max_trades_per_day: String(role.mandate.max_trades_per_day),
      allowed_playbooks: [...role.allowed_playbooks],
      forbidden: role.forbidden.join(", "),
      tags: role.tags.join(", "),
      style: role.style ?? "",
      horizon: role.horizon ?? "",
      brief: briefToForm(role.brief),
      source: role.source,
      status: role.status,
    });
    setRoleEditTarget(role);
  }

  function rolePayload() {
    const mandate = buildMandate(roleForm);
    if (typeof mandate === "string") {
      setRoleError(mandate);
      return null;
    }
    const name = roleForm.name.trim();
    if (!name) {
      setRoleError("角色名不能为空");
      return null;
    }
    setRoleError("");
    return {
      name,
      mandate,
      allowed_playbooks: roleForm.allowed_playbooks,
      forbidden: splitList(roleForm.forbidden),
      tags: splitList(roleForm.tags),
      style: roleForm.style.trim() || null,
      horizon: roleForm.horizon.trim() || null,
      brief: buildBrief(roleForm.brief),
      status: roleForm.status,
    };
  }

  function submitRoleCreate() {
    const payload = rolePayload();
    if (!payload) return;
    createRole.mutate({ ...payload, source: roleForm.source });
  }

  function submitRoleUpdate() {
    const payload = rolePayload();
    if (!payload || !roleEditTarget) return;
    const body: {
      name?: string;
      mandate: StrategyMandate;
      allowed_playbooks: string[];
      forbidden: string[];
      tags: string[];
      style: string | null;
      horizon: string | null;
      brief: StrategyBrief | null;
      status: StrategyStatus;
    } = {
      mandate: payload.mandate,
      allowed_playbooks: payload.allowed_playbooks,
      forbidden: payload.forbidden,
      tags: payload.tags,
      style: payload.style,
      horizon: payload.horizon,
      brief: payload.brief,
      status: payload.status,
    };
    if (payload.name !== roleEditTarget.name) body.name = payload.name;
    updateRole.mutate({ original: roleEditTarget.name, body });
  }

  function openPlaybookCreate() {
    createPlaybook.reset();
    setPlaybookForm(EMPTY_PLAYBOOK_FORM);
    setPlaybookError("");
    setPlaybookCreateOpen(true);
  }

  function openPlaybookEdit(playbook: StrategyPlaybookSummary) {
    updatePlaybook.reset();
    setPlaybookError("");
    setPlaybookForm({ ...EMPTY_PLAYBOOK_FORM, key: playbook.key });
    setPlaybookEditKey(playbook.key);
  }

  function closePlaybookEdit() {
    setPlaybookEditKey(null);
    setPlaybookForm(EMPTY_PLAYBOOK_FORM);
  }

  /** template 是 JSON textarea：解析失败就不提交，把错误留在原地。 */
  function parseTemplate(): Record<string, unknown> | null {
    try {
      const parsed = JSON.parse(playbookForm.template) as unknown;
      if (parsed === null || typeof parsed !== "object" || Array.isArray(parsed)) {
        setPlaybookError("template 必须是 JSON 对象");
        return null;
      }
      setPlaybookError("");
      return parsed as Record<string, unknown>;
    } catch (error) {
      setPlaybookError(`template 不是合法 JSON：${(error as Error).message}`);
      return null;
    }
  }

  function submitPlaybookCreate() {
    const template = parseTemplate();
    if (!template) return;
    const key = playbookForm.key.trim();
    const name = playbookForm.name.trim();
    if (!key || !name) {
      setPlaybookError("key 与名称都要填");
      return;
    }
    createPlaybook.mutate({
      key,
      name,
      template,
      description: playbookForm.description.trim() || null,
      source: playbookForm.source,
      status: playbookForm.status,
    });
  }

  function submitPlaybookUpdate() {
    if (!playbookEditKey) return;
    const name = playbookForm.name.trim();
    if (!name) {
      setPlaybookError("名称不能为空");
      return;
    }
    const template = parseTemplate();
    if (!template) return;
    updatePlaybook.mutate({
      key: playbookEditKey,
      body: {
        template,
        name,
        description: playbookForm.description.trim() || null,
        status: playbookForm.status,
      },
    });
  }

  function togglePlaybookKey(key: string) {
    setRoleForm((form) => ({
      ...form,
      allowed_playbooks: form.allowed_playbooks.includes(key)
        ? form.allowed_playbooks.filter((item) => item !== key)
        : [...form.allowed_playbooks, key],
    }));
  }

  const roleDialogError =
    roleError ||
    (createRole.isError ? (createRole.error as Error).message : "") ||
    (updateRole.isError ? (updateRole.error as Error).message : "");
  const playbookDialogError =
    playbookError ||
    (createPlaybook.isError ? (createPlaybook.error as Error).message : "") ||
    (updatePlaybook.isError ? (updatePlaybook.error as Error).message : "");

  const statusToggle = (
    value: StrategyStatus,
    onChange: (status: StrategyStatus) => void
  ) => (
    <div className="flex gap-1">
      {(["active", "draft"] as StrategyStatus[]).map((status) => (
        <Button
          key={status}
          type="button"
          size="sm"
          variant={value === status ? "default" : "outline"}
          onClick={() => onChange(status)}
        >
          {STATUS_LABEL[status]}
        </Button>
      ))}
    </div>
  );

  const sourceToggle = (
    value: StrategySource,
    onChange: (source: StrategySource) => void
  ) => (
    <div className="flex gap-1">
      {(["user", "preset"] as StrategySource[]).map((source) => (
        <Button
          key={source}
          type="button"
          size="sm"
          variant={value === source ? "default" : "outline"}
          onClick={() => onChange(source)}
        >
          {SOURCE_LABEL[source]}
        </Button>
      ))}
    </div>
  );

  const roleFormBody = (
    <div className="space-y-3">
      <div className="space-y-1.5">
        <Label htmlFor="role-name">角色名</Label>
        <Input
          id="role-name"
          value={roleForm.name}
          maxLength={64}
          autoComplete="off"
          onChange={(event) =>
            setRoleForm((form) => ({ ...form, name: event.target.value }))
          }
        />
      </div>
      <div className="grid grid-cols-2 gap-3">
        <div className="space-y-1.5">
          <Label htmlFor="role-capital">资金（元）</Label>
          <Input
            id="role-capital"
            type="number"
            inputMode="decimal"
            value={roleForm.capital}
            onChange={(event) =>
              setRoleForm((form) => ({ ...form, capital: event.target.value }))
            }
          />
        </div>
        <div className="space-y-1.5">
          <Label htmlFor="role-trades">日交易上限（笔）</Label>
          <Input
            id="role-trades"
            type="number"
            inputMode="numeric"
            value={roleForm.max_trades_per_day}
            onChange={(event) =>
              setRoleForm((form) => ({
                ...form,
                max_trades_per_day: event.target.value,
              }))
            }
          />
        </div>
        <div className="space-y-1.5">
          <Label htmlFor="role-position">单票上限（%）</Label>
          <Input
            id="role-position"
            type="number"
            inputMode="decimal"
            value={roleForm.max_position_pct}
            onChange={(event) =>
              setRoleForm((form) => ({
                ...form,
                max_position_pct: event.target.value,
              }))
            }
          />
        </div>
        <div className="space-y-1.5">
          <Label htmlFor="role-gross">总仓位上限（%）</Label>
          <Input
            id="role-gross"
            type="number"
            inputMode="decimal"
            value={roleForm.max_gross_pct}
            onChange={(event) =>
              setRoleForm((form) => ({
                ...form,
                max_gross_pct: event.target.value,
              }))
            }
          />
        </div>
        <div className="space-y-1.5">
          <Label htmlFor="role-daily">日内止损（%）</Label>
          <Input
            id="role-daily"
            type="number"
            inputMode="decimal"
            value={roleForm.max_daily_loss_pct}
            onChange={(event) =>
              setRoleForm((form) => ({
                ...form,
                max_daily_loss_pct: event.target.value,
              }))
            }
          />
        </div>
        <div className="space-y-1.5">
          <Label htmlFor="role-horizon">持有周期</Label>
          <Input
            id="role-horizon"
            value={roleForm.horizon}
            maxLength={32}
            placeholder="3d / 5d / 20d"
            onChange={(event) =>
              setRoleForm((form) => ({ ...form, horizon: event.target.value }))
            }
          />
        </div>
      </div>
      <div className="space-y-1.5">
        <Label>允许打法</Label>
        {playbookItems.length === 0 ? (
          <p className="text-xs text-muted-foreground">还没有打法</p>
        ) : (
          <div className="flex flex-wrap gap-1">
            {playbookItems.map((playbook) => {
              const active = roleForm.allowed_playbooks.includes(playbook.key);
              return (
                <Button
                  key={playbook.key}
                  type="button"
                  size="sm"
                  variant={active ? "default" : "outline"}
                  className="h-7 px-2 text-xs"
                  onClick={() => togglePlaybookKey(playbook.key)}
                >
                  {playbook.name}
                </Button>
              );
            })}
          </div>
        )}
      </div>
      <div className="space-y-1.5">
        <Label htmlFor="role-forbidden">禁用项（逗号分隔）</Label>
        <Input
          id="role-forbidden"
          value={roleForm.forbidden}
          autoComplete="off"
          onChange={(event) =>
            setRoleForm((form) => ({ ...form, forbidden: event.target.value }))
          }
        />
      </div>
      <div className="space-y-1.5">
        <Label htmlFor="role-style">风格</Label>
        <Input
          id="role-style"
          value={roleForm.style}
          maxLength={200}
          onChange={(event) =>
            setRoleForm((form) => ({ ...form, style: event.target.value }))
          }
        />
      </div>
      <div className="space-y-1.5">
        <Label htmlFor="role-tags">标签（逗号分隔）</Label>
        <Input
          id="role-tags"
          value={roleForm.tags}
          autoComplete="off"
          placeholder="游资, 打板, 短线"
          onChange={(event) =>
            setRoleForm((form) => ({ ...form, tags: event.target.value }))
          }
        />
      </div>
      <BriefFields
        idPrefix="role"
        value={roleForm.brief}
        onChange={(brief) => setRoleForm((form) => ({ ...form, brief }))}
      />
      <div className="space-y-1.5">
        <Label>状态</Label>
        {statusToggle(roleForm.status, (status) =>
          setRoleForm((form) => ({ ...form, status }))
        )}
      </div>
      {roleEditTarget ? null : (
        <div className="space-y-1.5">
          <Label>来源</Label>
          {sourceToggle(roleForm.source, (source) =>
            setRoleForm((form) => ({ ...form, source }))
          )}
        </div>
      )}
    </div>
  );

  const playbookFormBody = (
    <div className="space-y-3">
      <div className="grid grid-cols-2 gap-3">
        <div className="space-y-1.5">
          <Label htmlFor="playbook-key">key</Label>
          <Input
            id="playbook-key"
            value={playbookForm.key}
            maxLength={64}
            autoComplete="off"
            disabled={playbookEditKey !== null}
            placeholder="daban / custom_x"
            onChange={(event) =>
              setPlaybookForm((form) => ({ ...form, key: event.target.value }))
            }
          />
        </div>
        <div className="space-y-1.5">
          <Label htmlFor="playbook-name">名称</Label>
          <Input
            id="playbook-name"
            value={playbookForm.name}
            maxLength={64}
            onChange={(event) =>
              setPlaybookForm((form) => ({ ...form, name: event.target.value }))
            }
          />
        </div>
      </div>
      <div className="space-y-1.5">
        <Label htmlFor="playbook-description">说明</Label>
        <Input
          id="playbook-description"
          value={playbookForm.description}
          maxLength={2000}
          onChange={(event) =>
            setPlaybookForm((form) => ({
              ...form,
              description: event.target.value,
            }))
          }
        />
      </div>
      <div className="space-y-1.5">
        <Label htmlFor="playbook-template">template（JSON）</Label>
        <Textarea
          id="playbook-template"
          className="min-h-40 font-mono text-xs"
          value={playbookForm.template}
          spellCheck={false}
          onChange={(event) =>
            setPlaybookForm((form) => ({
              ...form,
              template: event.target.value,
            }))
          }
        />
      </div>
      <div className="space-y-1.5">
        <Label>状态</Label>
        {statusToggle(playbookForm.status, (status) =>
          setPlaybookForm((form) => ({ ...form, status }))
        )}
      </div>
      {playbookEditKey ? null : (
        <div className="space-y-1.5">
          <Label>来源</Label>
          {sourceToggle(playbookForm.source, (source) =>
            setPlaybookForm((form) => ({ ...form, source }))
          )}
        </div>
      )}
    </div>
  );

  return (
    <div className="space-y-4">
      <Tabs defaultValue="roles" className="space-y-4">
        <TabsList>
          <TabsTrigger value="roles">角色</TabsTrigger>
          <TabsTrigger value="playbooks">打法</TabsTrigger>
        </TabsList>

        <TabsContent value="roles">
          <Card>
            <CardHeader className="flex-row items-center justify-between space-y-0">
              <CardTitle>角色</CardTitle>
              <Button size="sm" onClick={openRoleCreate}>
                新建角色
              </Button>
            </CardHeader>
            <CardContent>
              {roles.isPending ? (
                <div className="space-y-2">
                  {Array.from({ length: 4 }).map((_, index) => (
                    <Skeleton key={index} className="h-10 w-full" />
                  ))}
                </div>
              ) : roles.isError ? (
                <div className="flex flex-col items-center gap-3 py-8 text-sm text-destructive">
                  <span>{(roles.error as Error).message}</span>
                  <Button
                    variant="outline"
                    size="sm"
                    onClick={() => void roles.refetch()}
                  >
                    重试
                  </Button>
                </div>
              ) : roleItems.length === 0 ? (
                <p className="py-8 text-center text-sm text-muted-foreground">
                  还没有角色
                </p>
              ) : (
                <Table>
                  <TableHeader>
                    <TableRow>
                      <TableHead>名称</TableHead>
                      <TableHead>标签</TableHead>
                      <TableHead>mandate</TableHead>
                      <TableHead>允许打法</TableHead>
                      <TableHead>禁用项</TableHead>
                      <TableHead>风格 / 周期</TableHead>
                      <TableHead>来源</TableHead>
                      <TableHead>状态</TableHead>
                      <TableHead className="text-right">操作</TableHead>
                    </TableRow>
                  </TableHeader>
                  <TableBody>
                    {roleItems.map((role) => (
                      <TableRow key={role.name}>
                        <TableCell className="whitespace-nowrap text-sm font-medium">
                          {role.name}
                        </TableCell>
                        <TableCell className="max-w-[200px]">
                          {role.tags.length ? (
                            <div className="flex flex-wrap gap-1">
                              {role.tags.map((tag) => (
                                <Badge
                                  key={tag}
                                  variant="outline"
                                  className="whitespace-nowrap"
                                >
                                  {tag}
                                </Badge>
                              ))}
                            </div>
                          ) : (
                            <span className="text-muted-foreground">—</span>
                          )}
                        </TableCell>
                        <TableCell className="max-w-[280px] text-xs text-muted-foreground">
                          {mandateSummary(role.mandate)}
                        </TableCell>
                        <TableCell className="max-w-[160px] truncate text-xs">
                          {role.allowed_playbooks.length
                            ? role.allowed_playbooks.join(" / ")
                            : "—"}
                        </TableCell>
                        <TableCell className="max-w-[120px] truncate text-xs text-muted-foreground">
                          {role.forbidden.length ? role.forbidden.join(" / ") : "—"}
                        </TableCell>
                        <TableCell className="max-w-[140px] truncate text-xs text-muted-foreground">
                          {[role.style, role.horizon].filter(Boolean).join(" · ") ||
                            "—"}
                        </TableCell>
                        <TableCell>
                          <Attribution source={role.source} agentId={role.agent_id} />
                        </TableCell>
                        <TableCell>
                          <Badge
                            variant={
                              role.status === "active" ? "secondary" : "outline"
                            }
                          >
                            {STATUS_LABEL[role.status] ?? role.status}
                          </Badge>
                        </TableCell>
                        <TableCell className="text-right">
                          <div className="flex flex-wrap justify-end gap-1">
                            <Button
                              size="sm"
                              variant="ghost"
                              disabled={updateRole.isPending}
                              onClick={() => openRoleEdit(role)}
                            >
                              编辑
                            </Button>
                            <Button
                              size="sm"
                              variant="ghost"
                              className="text-destructive"
                              disabled={removeRole.isPending}
                              onClick={() => {
                                removeRole.reset();
                                setRoleDeleteTarget(role);
                              }}
                            >
                              删除
                            </Button>
                          </div>
                        </TableCell>
                      </TableRow>
                    ))}
                  </TableBody>
                </Table>
              )}
              {notice ? (
                <p className="pt-2 text-xs text-muted-foreground">{notice}</p>
              ) : null}
              {removeRole.isError ? (
                <p className="pt-2 text-sm text-destructive">
                  {(removeRole.error as Error).message}
                </p>
              ) : null}
            </CardContent>
          </Card>
        </TabsContent>

        <TabsContent value="playbooks">
          <Card>
            <CardHeader className="flex-row items-center justify-between space-y-0">
              <CardTitle>打法</CardTitle>
              <Button size="sm" onClick={openPlaybookCreate}>
                新建打法
              </Button>
            </CardHeader>
            <CardContent>
              {playbooks.isPending ? (
                <div className="space-y-2">
                  {Array.from({ length: 4 }).map((_, index) => (
                    <Skeleton key={index} className="h-10 w-full" />
                  ))}
                </div>
              ) : playbooks.isError ? (
                <div className="flex flex-col items-center gap-3 py-8 text-sm text-destructive">
                  <span>{(playbooks.error as Error).message}</span>
                  <Button
                    variant="outline"
                    size="sm"
                    onClick={() => void playbooks.refetch()}
                  >
                    重试
                  </Button>
                </div>
              ) : playbookItems.length === 0 ? (
                <p className="py-8 text-center text-sm text-muted-foreground">
                  还没有打法
                </p>
              ) : (
                <Table>
                  <TableHeader>
                    <TableRow>
                      <TableHead>key</TableHead>
                      <TableHead>名称</TableHead>
                      <TableHead className="text-right">版本</TableHead>
                      <TableHead>说明</TableHead>
                      <TableHead>来源</TableHead>
                      <TableHead>状态</TableHead>
                      <TableHead className="text-right">操作</TableHead>
                    </TableRow>
                  </TableHeader>
                  <TableBody>
                    {playbookItems.map((playbook) => (
                      <TableRow key={playbook.key}>
                        <TableCell className="num text-xs text-muted-foreground">
                          {playbook.key}
                        </TableCell>
                        <TableCell className="text-sm font-medium">
                          {playbook.name}
                        </TableCell>
                        <TableCell className="num text-right text-xs tabular-nums">
                          v{playbook.version}
                        </TableCell>
                        <TableCell className="max-w-[280px] truncate text-xs text-muted-foreground">
                          {playbook.description ?? "—"}
                        </TableCell>
                        <TableCell>
                          <Attribution
                            source={playbook.source}
                            agentId={playbookByKey.get(playbook.key)?.agent_id}
                          />
                        </TableCell>
                        <TableCell>
                          <Badge
                            variant={
                              playbook.status === "active" ? "secondary" : "outline"
                            }
                          >
                            {STATUS_LABEL[playbook.status] ?? playbook.status}
                          </Badge>
                        </TableCell>
                        <TableCell className="text-right">
                          <Button
                            size="sm"
                            variant="ghost"
                            disabled={updatePlaybook.isPending}
                            onClick={() => openPlaybookEdit(playbook)}
                          >
                            编辑
                          </Button>
                        </TableCell>
                      </TableRow>
                    ))}
                  </TableBody>
                </Table>
              )}
            </CardContent>
          </Card>
        </TabsContent>
      </Tabs>

      <Dialog open={roleCreateOpen} onOpenChange={setRoleCreateOpen}>
        <DialogContent className="max-h-[85vh] overflow-auto sm:max-w-lg">
          <DialogHeader>
            <DialogTitle>新建角色</DialogTitle>
            <DialogDescription>
              mandate 是交易风控的硬约束，越权直接拒单。
            </DialogDescription>
          </DialogHeader>
          {roleFormBody}
          {roleDialogError ? (
            <p className="text-sm text-destructive">{roleDialogError}</p>
          ) : null}
          <DialogFooter>
            <Button variant="outline" onClick={() => setRoleCreateOpen(false)}>
              取消
            </Button>
            <Button
              disabled={createRole.isPending}
              onClick={() => submitRoleCreate()}
            >
              创建
            </Button>
          </DialogFooter>
        </DialogContent>
      </Dialog>

      <Dialog
        open={roleEditTarget !== null}
        onOpenChange={(open) => {
          if (!open) setRoleEditTarget(null);
        }}
      >
        <DialogContent className="max-h-[85vh] overflow-auto sm:max-w-lg">
          <DialogHeader>
            <DialogTitle>编辑 {roleEditTarget?.name}</DialogTitle>
            <DialogDescription>
              改动下一次风控判定就生效，正在持仓的仓位不会被强平。
            </DialogDescription>
          </DialogHeader>
          {roleFormBody}
          {roleDialogError ? (
            <p className="text-sm text-destructive">{roleDialogError}</p>
          ) : null}
          <DialogFooter>
            <Button variant="outline" onClick={() => setRoleEditTarget(null)}>
              取消
            </Button>
            <Button
              disabled={updateRole.isPending}
              onClick={() => submitRoleUpdate()}
            >
              保存
            </Button>
          </DialogFooter>
        </DialogContent>
      </Dialog>

      <Dialog
        open={roleDeleteTarget !== null}
        onOpenChange={(open) => {
          if (!open) setRoleDeleteTarget(null);
        }}
      >
        <DialogContent>
          <DialogHeader>
            <DialogTitle>删除 {roleDeleteTarget?.name}</DialogTitle>
            <DialogDescription>
              角色模板删除后不可恢复；已绑定它的 agent 会退回无 mandate 状态。
            </DialogDescription>
          </DialogHeader>
          {removeRole.isError ? (
            <p className="text-sm text-destructive">
              {(removeRole.error as Error).message}
            </p>
          ) : null}
          <DialogFooter>
            <Button variant="outline" onClick={() => setRoleDeleteTarget(null)}>
              取消
            </Button>
            <Button
              variant="destructive"
              disabled={removeRole.isPending}
              onClick={() => {
                if (roleDeleteTarget) removeRole.mutate(roleDeleteTarget.name);
              }}
            >
              删除
            </Button>
          </DialogFooter>
        </DialogContent>
      </Dialog>

      <Dialog open={playbookCreateOpen} onOpenChange={setPlaybookCreateOpen}>
        <DialogContent className="max-h-[85vh] overflow-auto sm:max-w-lg">
          <DialogHeader>
            <DialogTitle>新建打法</DialogTitle>
            <DialogDescription>
              模板里的 mode / sizing_pct / stop_loss_pct 是必填键。
            </DialogDescription>
          </DialogHeader>
          {playbookFormBody}
          {playbookDialogError ? (
            <p className="text-sm text-destructive">{playbookDialogError}</p>
          ) : null}
          <DialogFooter>
            <Button
              variant="outline"
              onClick={() => setPlaybookCreateOpen(false)}
            >
              取消
            </Button>
            <Button
              disabled={createPlaybook.isPending}
              onClick={() => submitPlaybookCreate()}
            >
              创建
            </Button>
          </DialogFooter>
        </DialogContent>
      </Dialog>

      <Dialog
        open={playbookEditKey !== null}
        onOpenChange={(open) => {
          if (!open) closePlaybookEdit();
        }}
      >
        <DialogContent className="max-h-[85vh] overflow-auto sm:max-w-lg">
          <DialogHeader>
            <DialogTitle>编辑 {playbookEditKey}</DialogTitle>
            <DialogDescription>保存后 version 自增，模板演进可追溯。</DialogDescription>
          </DialogHeader>
          {editPlaybookLoaded ? (
            playbookFormBody
          ) : (
            <Skeleton className="h-64 w-full" />
          )}
          {playbookDialogError ? (
            <p className="text-sm text-destructive">{playbookDialogError}</p>
          ) : null}
          <DialogFooter>
            <Button variant="outline" onClick={closePlaybookEdit}>
              取消
            </Button>
            <Button
              disabled={updatePlaybook.isPending || !editPlaybookLoaded}
              onClick={() => submitPlaybookUpdate()}
            >
              保存
            </Button>
          </DialogFooter>
        </DialogContent>
      </Dialog>
    </div>
  );
}
