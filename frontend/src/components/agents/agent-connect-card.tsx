import type { AgentId } from "@/lib/identity-ids";
import { EmptyState } from "@/components/market/data-state";
import { useState } from "react";
import { Info, KeyRound, Link2, ShieldAlert, Terminal } from "lucide-react";
import { toast } from "sonner";

import { Alert, AlertDescription, AlertTitle } from "@/components/ui/alert";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import {
  Card,
  CardContent,
  CardHeader,
  CardTitle,
} from "@/components/ui/card";
import { CopyButton } from "@/components/ui/copy-button";
import { Skeleton } from "@/components/ui/skeleton";
import { Tabs, TabsContent, TabsList, TabsTrigger } from "@/components/ui/tabs";
import {
  Tooltip,
  TooltipContent,
  TooltipProvider,
  TooltipTrigger,
} from "@/components/ui/tooltip";
import { Picker } from "@/components/strategy/picker";
import {
  useAgentConnect,
  useIssueMyKey,
  useIssuePairingCode,
  useListenerStatus,
  useMyKeys,
  useRevokeMyKey,
} from "@/lib/user-queries";
import { formatBeijingDate, formatBeijingTime } from "@/lib/time";
import type {
  ClientInfo,
  IssuedKey,
  PairingCodeResult,
} from "@/lib/user-auth";

/** 后端 `clients` 拿不到时的兜底：至少覆盖 owner 点名的四类客户端。 */
const FALLBACK_CLIENTS: ClientInfo[] = [
  {
    slug: "claude-code",
    label: "Claude Code",
    kind: "listener",
    engine: "claude",
    config_path: "~/.claude.json 或项目下 .mcp.json",
    note: "",
    listener_supported: true,
    mcp_config: {},
  },
  {
    slug: "cursor",
    label: "Cursor",
    kind: "mcp",
    engine: null,
    config_path: "~/.cursor/mcp.json",
    note: "",
    listener_supported: false,
    mcp_config: {},
  },
  {
    slug: "cline",
    label: "Cline",
    kind: "mcp",
    engine: null,
    config_path: "Cline 的 MCP 设置（cline_mcp_settings.json）",
    note: "",
    listener_supported: false,
    mcp_config: {},
  },
  {
    slug: "mcp-json",
    label: "通用 MCP JSON",
    kind: "mcp",
    engine: null,
    config_path: "任意支持 Streamable HTTP 的 MCP 客户端",
    note: "",
    listener_supported: false,
    mcp_config: {},
  },
];

/** 缺失能力的人话（能力名见 `app/agent/listener/__init__.py`）。 */
const CAPABILITY_HINTS: Record<string, string> = {
  event_receipts: "升级后可将行情和资讯合并成一轮，并逐条确认结果",
  run_liveness: "心跳不上报在跑的 run，超时判活会退化成 6 小时硬上限",
  turn_stream: "对话不走 turn 事件流，回复只能整段出现",
  blocks: "不支持结构化消息块（thinking / trade / quote）",
  cancel: "不能中断正在跑的这一轮",
  room_chat: "群聊里被 @ 后不会把产出回灌到房间",
  attachments: "群聊 / 单聊附件不可用",
  installer: "不自带安装与更新入口",
};

/** 一枚小图标 + 一句话说明，替代常驻的辅助文案。 */
function Hint({ children }: { children: string }) {
  return (
    <TooltipProvider delayDuration={200}>
      <Tooltip>
        <TooltipTrigger asChild>
          <span className="inline-flex text-muted-foreground" tabIndex={0}>
            <Info className="size-3.5" />
          </span>
        </TooltipTrigger>
        <TooltipContent>{children}</TooltipContent>
      </Tooltip>
    </TooltipProvider>
  );
}

/** 代码块 + 一键复制（配对码 / apikey / MCP 配置都用它）。复制成功给 toast。 */
function CodeBlock({
  text,
  label,
  hint,
}: {
  text: string;
  label: string;
  hint?: string;
}) {
  return (
    <div className="rounded-md border bg-muted/40">
      <div className="flex items-center justify-between border-b px-3 py-2">
        <span className="flex items-center gap-1.5 text-xs font-medium text-muted-foreground">
          {label}
          {hint ? <Hint>{hint}</Hint> : null}
        </span>
        <CopyButton
          value={text}
          onCopied={() => toast.success(`已复制${label}`)}
        />
      </div>
      <pre className="max-h-64 overflow-auto px-3 py-2 text-xs leading-relaxed whitespace-pre-wrap break-all">
        {text}
      </pre>
    </div>
  );
}

function clientsOf(data: { clients?: ClientInfo[] } | undefined): ClientInfo[] {
  return data?.clients?.length ? data.clients : FALLBACK_CLIENTS;
}

function ClientSelect({
  clients,
  value,
  onChange,
}: {
  clients: ClientInfo[];
  value: string;
  onChange: (slug: string) => void;
}) {
  return (
    <div className="space-y-1.5">
      <Picker
        value={value}
        onChange={onChange}
        options={clients.map((client) => ({
          value: client.slug,
          label: client.label,
          hint: client.listener_supported ? "支持 listener" : "MCP 直连",
        }))}
        placeholder="选择客户端"
        className="w-full sm:w-56"
      />
      <ClientPath clients={clients} value={value} />
    </div>
  );
}

function ClientPath({ clients, value }: { clients: ClientInfo[]; value: string }) {
  const client = clients.find((item) => item.slug === value);
  if (!client?.config_path) return null;
  return (
    <p className="text-xs text-muted-foreground">
      配置文件：<span className="font-mono">{client.config_path}</span>
    </p>
  );
}

function PairingTab({ agentId }: { agentId: AgentId }) {
  const connect = useAgentConnect(agentId);
  const issue = useIssuePairingCode(agentId);
  const clients = clientsOf(connect.data);
  const [client, setClient] = useState(clients[0]?.slug ?? "claude-code");
  /** 每个客户端各自留一份最近生成的码，切换客户端不会互相覆盖。 */
  const [issued, setIssued] = useState<Record<string, PairingCodeResult>>({});
  const current = issued[client];

  return (
    <div className="space-y-3">
      <ClientSelect clients={clients} value={client} onChange={setClient} />
      <div className="flex items-center gap-2">
        <Button
          size="sm"
          onClick={() =>
            issue.mutate(
              { client },
              {
                onSuccess: (data) =>
                  setIssued((previous) => ({ ...previous, [client]: data })),
              },
            )
          }
          disabled={issue.isPending}
        >
          <Link2 />
          {issue.isPending ? "生成中…" : "生成配对码"}
        </Button>
        <Hint>24h 内有效，换客户端各生成一份</Hint>
      </div>
      {issue.isError && (
        <Alert variant="destructive">
          <ShieldAlert />
          <AlertTitle>生成失败</AlertTitle>
          <AlertDescription>{(issue.error as Error).message}</AlertDescription>
        </Alert>
      )}
      {current && (
        <div className="space-y-3">
          <CodeBlock label="配对码" hint="只显示一次" text={current.code} />
          <CodeBlock label="提示语" text={current.onboarding_prompt} />
        </div>
      )}
    </div>
  );
}

function KeyList({ agentId }: { agentId: AgentId }) {
  const keys = useMyKeys(agentId);
  const revoke = useRevokeMyKey(agentId);

  if (keys.isPending) return <Skeleton className="h-16 w-full" />;
  if ((keys.data?.items.length ?? 0) === 0) {
    return <EmptyState message="还没有 apikey" />;
  }
  return (
    <ul className="divide-y rounded-md border text-sm">
      {keys.data?.items.map((key) => (
        <li key={key.key_id} className="flex items-center justify-between gap-3 px-3 py-2">
          <div className="min-w-0">
            <div className="flex items-center gap-2">
              <span className="truncate font-medium">{key.name}</span>
              <Badge variant={key.status === "active" ? "secondary" : "outline"}>
                {key.status === "active" ? "可用" : key.status === "revoked" ? "已吊销" : "已过期"}
              </Badge>
            </div>
            <p className="truncate text-xs text-muted-foreground">
              #{key.key_id} · 过期 {key.expires_at ? formatBeijingDate(key.expires_at) : "—"} · 最近使用{" "}
              {key.last_used_at
                ? formatBeijingTime(key.last_used_at, { date: true })
                : "从未"}
            </p>
          </div>
          {key.status === "active" && (
            <Button
              size="sm"
              variant="ghost"
              onClick={() => revoke.mutate(key.key_id)}
              disabled={revoke.isPending}
            >
              吊销
            </Button>
          )}
        </li>
      ))}
    </ul>
  );
}

/** 生成 apikey 后直接把 key 渲染进 MCP 配置：一个「生成」+ 一个「复制」。 */
function ApiKeyAndConfigTab({ agentId }: { agentId: AgentId }) {
  const connect = useAgentConnect(agentId);
  const issue = useIssueMyKey(agentId);
  const status = useListenerStatus(agentId);
  const clients = clientsOf(connect.data);
  const [client, setClient] = useState(clients[0]?.slug ?? "claude-code");
  /** 每个客户端各保存最近一次签发结果，换 client 时配置同步切换。 */
  const [issued, setIssued] = useState<Record<string, IssuedKey>>({});
  const current = issued[client];
  const selected = clients.find((item) => item.slug === client);

  const config = current?.mcp_config ?? selected?.mcp_config;
  const configText = config ? JSON.stringify(config, null, 2) : "";
  const baseUrl = connect.data?.base_url ?? "";
  const updateCommand = baseUrl
    ? [
        ".\\install-listener.ps1 -Action update",
        `curl -fsSL ${baseUrl}/api/v1/listener/install.sh | sh -s -- --action update --api-key <apikey>`,
      ].join("\n")
    : "";

  return (
    <div className="space-y-3">
      <ClientSelect clients={clients} value={client} onChange={setClient} />
      <div className="flex items-center gap-2">
        <Button
          size="sm"
          onClick={() =>
            issue.mutate(
              { client },
              {
                onSuccess: (data) =>
                  setIssued((previous) => ({ ...previous, [client]: data })),
              },
            )
          }
          disabled={issue.isPending}
        >
          <KeyRound />
          {issue.isPending ? "签发中…" : "生成 apikey"}
        </Button>
        <Hint>明文只显示一次；重新生成会同步更新下面的 MCP 配置</Hint>
      </div>

      {issue.isError && (
        <Alert variant="destructive">
          <ShieldAlert />
          <AlertTitle>签发失败</AlertTitle>
          <AlertDescription>{(issue.error as Error).message}</AlertDescription>
        </Alert>
      )}

      {current ? (
        <CodeBlock
          label="apikey"
          hint="明文只显示一次，已自动填进下面的配置"
          text={current.apikey}
        />
      ) : (
        <p className="text-sm text-muted-foreground">
          先点「生成 apikey」；生成后这里给出已经填好 key 的 MCP 配置。
        </p>
      )}

      {configText ? (
        <CodeBlock
          label={`${selected?.label ?? client} MCP 配置`}
          hint={current ? "key 已填好，可直接复制" : "占位 <apikey>，生成后替换"}
          text={configText}
        />
      ) : null}

      {selected?.listener_supported ? (
        <ConnectionStatus status={status} updateCommand={updateCommand} />
      ) : (
        <p className="text-xs text-muted-foreground">
          {selected?.label ?? client} 走 MCP 直连，不需要装 listener。
        </p>
      )}

      <div className="flex flex-wrap gap-2 text-xs">
        {baseUrl ? (
          <a
            className="underline"
            href={`${baseUrl}/api/v1/install.md`}
            target="_blank"
            rel="noreferrer"
          >
            接入说明
          </a>
        ) : null}
        {connect.data ? (
          <a className="underline" href={connect.data.urls.skill_zip}>
            技能包 skill.zip
          </a>
        ) : null}
        {baseUrl ? <span className="text-muted-foreground">base：{baseUrl}</span> : null}
      </div>

      <details className="rounded-md border px-3 py-2 text-sm">
        <summary className="cursor-pointer text-muted-foreground">已有 apikey</summary>
        <div className="pt-2">
          <KeyList agentId={agentId} />
        </div>
      </details>
    </div>
  );
}

type ListenerStatusQuery = ReturnType<typeof useListenerStatus>;

/** 连接状态：在线 / 版本落差 / 缺失能力。拿不到 apikey 是常见状态，只给一行浅色提示。 */
function ConnectionStatus({
  status,
  updateCommand,
}: {
  status: ListenerStatusQuery;
  updateCommand: string;
}) {
  if (status.isPending) return <Skeleton className="h-16 w-full" />;

  const data = status.data;
  if (status.isError || !data) {
    return (
      <p className="text-xs text-muted-foreground">
        listener 还没上报过心跳——先在上面生成 apikey 并装好 listener。
      </p>
    );
  }

  const missing = data.missing_capabilities ?? [];

  return (
    <div className="space-y-2 rounded-md border px-3 py-2">
      <div className="flex flex-wrap items-center gap-x-3 gap-y-1">
        <Badge variant={data.online ? "secondary" : "outline"}>
          {data.online ? "在线" : "离线"}
        </Badge>
        <span className="text-xs text-muted-foreground">
          心跳 {formatBeijingTime(data.last_seen_at, { date: true, fallback: "从未" })}
        </span>
        <span className="text-xs tabular-nums">
          listener v{data.listener_version ?? "—"}
          {data.outdated ? ` → v${data.latest_version}` : ""}
        </span>
      </div>
      {data.outdated && updateCommand ? (
        <CodeBlock label="更新 listener" text={updateCommand} />
      ) : null}
      {missing.length > 0 ? (
        <ul className="space-y-1 text-xs text-muted-foreground">
          {missing.map((capability) => (
            <li key={capability}>
              {capability}：{CAPABILITY_HINTS[capability] ?? "这项能力不可用"}
            </li>
          ))}
        </ul>
      ) : null}
    </div>
  );
}

/**
 * 接入表单本体（两个 tab：配对码 / apikey 与配置），**不含外框**。
 *
 * 抽出来供「我的 agent 详情 · 设置抽屉」与「对话页 · 接入 agent 弹窗」共用：
 * 两处必须是同一套提示词与配置口径，不允许再抄一份（item 167）。
 * 记住：`issued` 是组件内状态，切 agent 时必须靠 `key={agentId}` 重挂载，
 * 否则会把上一个 agent 的配对码显示在这个 agent 名下。
 */
export function AgentConnectPanel({
  agentId,
  defaultTab = "pairing",
}: {
  agentId: AgentId;
  defaultTab?: string;
}) {
  const [tab, setTab] = useState(defaultTab);

  return (
    <Tabs value={tab} onValueChange={setTab}>
      <TabsList>
        <TabsTrigger value="pairing">配对码</TabsTrigger>
        <TabsTrigger value="apikey">apikey 与配置</TabsTrigger>
      </TabsList>
      <TabsContent value="pairing" className="pt-3">
        <PairingTab key={`pairing-${agentId}`} agentId={agentId} />
      </TabsContent>
      <TabsContent value="apikey" className="pt-3">
        <ApiKeyAndConfigTab key={`apikey-${agentId}`} agentId={agentId} />
      </TabsContent>
    </Tabs>
  );
}

export function AgentConnectCard({
  agentId,
  agentName,
}: {
  /** 必填：接入卡片属于哪个 agent。以前省略 = 用全局选中的 agent（item 157 拆掉了） */
  agentId: AgentId;
  agentName?: string;
}) {
  const resolvedName = agentName ?? "agent";

  return (
    <Card>
      <CardHeader>
        <CardTitle className="flex items-center gap-2 text-base">
          <Terminal className="size-4" />
          接入「{resolvedName}」
        </CardTitle>
      </CardHeader>
      <CardContent>
        <AgentConnectPanel agentId={agentId} />
      </CardContent>
    </Card>
  );
}
