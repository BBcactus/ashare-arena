import { useState } from "react";
import { Info, KeyRound, Link2, ShieldAlert, Terminal } from "lucide-react";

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
import {
  useAgentConnect,
  useIssueMyKey,
  useIssuePairingCode,
  useListenerStatus,
  useMyKeys,
  useRevokeMyKey,
  useSelectedAgent,
} from "@/lib/user-queries";
import { formatBeijingDate, formatBeijingTime } from "@/lib/time";

/** 文档支持的五种客户端（与 `app/identity/application/engines.py` 的 slug 一致）。 */
const INSTALL_ENGINES = [
  { value: "claude", label: "Claude Code" },
  { value: "codex", label: "Codex" },
  { value: "qwen", label: "Qwen" },
  { value: "dsh", label: "DSH" },
  { value: "opencode", label: "OpenCode" },
] as const;

type InstallEngine = (typeof INSTALL_ENGINES)[number]["value"];

/** 缺失能力的人话（能力名见 `app/agent/listener/__init__.py`）。 */
const CAPABILITY_HINTS: Record<string, string> = {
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

/** 代码块 + 一键复制（配对码 / apikey / MCP 配置都用它）。 */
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
        <CopyButton value={text} />
      </div>
      <pre className="max-h-64 overflow-auto px-3 py-2 text-xs leading-relaxed whitespace-pre-wrap break-all">
        {text}
      </pre>
    </div>
  );
}

function PairingTab({ agentId }: { agentId: number }) {
  const issue = useIssuePairingCode(agentId);

  return (
    <div className="space-y-3">
      <div className="flex items-center gap-2">
        <Button
          size="sm"
          onClick={() => issue.mutate(undefined)}
          disabled={issue.isPending}
        >
          <Link2 />
          {issue.isPending ? "生成中…" : "生成配对码"}
        </Button>
        <Hint>24h 内有效</Hint>
      </div>
      {issue.isError && (
        <Alert variant="destructive">
          <ShieldAlert />
          <AlertTitle>生成失败</AlertTitle>
          <AlertDescription>{(issue.error as Error).message}</AlertDescription>
        </Alert>
      )}
      {issue.data && (
        <div className="space-y-3">
          <CodeBlock
            label="配对码"
            hint="只显示一次"
            text={issue.data.code}
          />
          <CodeBlock label="提示语" text={issue.data.onboarding_prompt} />
        </div>
      )}
    </div>
  );
}

function ApiKeyTab({ agentId }: { agentId: number }) {
  const keys = useMyKeys(agentId);
  const issue = useIssueMyKey(agentId);
  const revoke = useRevokeMyKey(agentId);

  return (
    <div className="space-y-3">
      <div className="flex items-center gap-2">
        <Button size="sm" onClick={() => issue.mutate(undefined)} disabled={issue.isPending}>
          <KeyRound />
          {issue.isPending ? "签发中…" : "签发 apikey"}
        </Button>
      </div>
      {issue.data && (
        <CodeBlock
          label="新 apikey"
          hint="明文只显示一次"
          text={issue.data.apikey}
        />
      )}
      {issue.isError && (
        <Alert variant="destructive">
          <ShieldAlert />
          <AlertTitle>签发失败</AlertTitle>
          <AlertDescription>{(issue.error as Error).message}</AlertDescription>
        </Alert>
      )}

      {keys.isPending ? (
        <Skeleton className="h-16 w-full" />
      ) : (keys.data?.items.length ?? 0) === 0 ? (
        <p className="text-sm text-muted-foreground">还没有 apikey。</p>
      ) : (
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
      )}
    </div>
  );
}

/** 「我的」页里的接入卡：配对码 / apikey / MCP 配置三页。

传 `agentId` 就用它（agent 详情页在用它）；不传则跟随全局选中的 agent。
*/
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
      {data.outdated ? <CodeBlock label="更新 listener" text={updateCommand} /> : null}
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

function McpTab({ agentId, agentName }: { agentId: number; agentName: string }) {
  const connect = useAgentConnect(agentId);
  const status = useListenerStatus(agentId);
  const [engine, setEngine] = useState<InstallEngine>("claude");

  if (connect.isPending) return <Skeleton className="h-24 w-full" />;
  if (!connect.data) {
    return (
      <Alert variant="destructive">
        <ShieldAlert />
        <AlertTitle>拿不到接入信息</AlertTitle>
        <AlertDescription>{(connect.error as Error)?.message ?? "请稍后重试"}</AlertDescription>
      </Alert>
    );
  }

  const label = INSTALL_ENGINES.find((item) => item.value === engine)?.label ?? engine;
  const docUrl = connect.data.urls.per_client?.[engine] ?? connect.data.urls.install_md;
  const config = connect.data.mcp_configs?.[engine] ?? connect.data.mcp_config;
  const claudeCommand = [
    `claude mcp add --transport http ashare-arena-${agentName} ${connect.data.base_url}/mcp \\`,
    `  --scope project \\`,
    `  --header "Authorization: Bearer <apikey>"`,
  ].join("\n");
  const updateCommand = [
    ".\\install-listener.ps1 -Action update",
    `curl -fsSL ${connect.data.base_url}/api/v1/listener/install.sh | sh -s -- --action update --api-key <apikey>`,
  ].join("\n");
  const handoff = `把这条链接发给你自己的 ${label}：「${docUrl}」——它读完会自己完成接入（换 apikey、写 MCP 配置、装 listener 之前会先问你）。`;

  return (
    <>
      <div className="flex flex-wrap gap-1.5">
        {INSTALL_ENGINES.map((item) => (
          <Button
            key={item.value}
            type="button"
            size="sm"
            variant={engine === item.value ? "default" : "outline"}
            onClick={() => setEngine(item.value)}
          >
            {item.label}
          </Button>
        ))}
      </div>

      <CodeBlock label="MCP 配置" text={JSON.stringify(config, null, 2)} />
      {engine === "claude" ? <CodeBlock label="claude mcp add" text={claudeCommand} /> : null}

      <ConnectionStatus status={status} updateCommand={updateCommand} />

      <div className="flex flex-wrap gap-2 text-xs">
        <a className="underline" href={docUrl} target="_blank" rel="noreferrer">
          接入说明 {engine}.md
        </a>
        <a className="underline" href={connect.data.urls.skill_zip}>
          技能包 skill.zip
        </a>
        <span className="text-muted-foreground">base：{connect.data.base_url}</span>
      </div>

      {engine === "claude" ? (
        <CodeBlock
          label="装技能包"
          hint="解压到技能目录，装完重启会话"
          text={`curl -L ${connect.data.urls.skill_zip} -o skill.zip\nunzip -o skill.zip -d ~/.claude/skills/`}
        />
      ) : (
        <a
          className="text-xs underline"
          href={connect.data.urls.skill_md}
          target="_blank"
          rel="noreferrer"
        >
          读 SKILL.md 进上下文
        </a>
      )}

      <CodeBlock label="把这段话发给你的 agent" text={handoff} />
    </>
  );
}

export function AgentConnectCard({
  agentId,
  agentName,
}: {
  agentId?: number;
  agentName?: string;
} = {}) {
  const { agent: selected, isPending } = useSelectedAgent();
  const [tab, setTab] = useState("pairing");
  const resolvedId = agentId ?? selected?.agent_id ?? null;
  const resolvedName = agentName ?? selected?.name ?? "agent";

  if (agentId == null && isPending) return <Skeleton className="h-48 w-full" />;
  if (resolvedId == null) return null;

  return (
    <Card>
      <CardHeader>
        <CardTitle className="flex items-center gap-2 text-base">
          <Terminal className="size-4" />
          接入「{resolvedName}」
        </CardTitle>
      </CardHeader>
      <CardContent>
        <Tabs value={tab} onValueChange={setTab}>
          <TabsList>
            <TabsTrigger value="pairing">配对码</TabsTrigger>
            <TabsTrigger value="apikey">apikey</TabsTrigger>
            <TabsTrigger value="mcp">MCP 配置</TabsTrigger>
          </TabsList>
          <TabsContent value="pairing" className="pt-3">
            <PairingTab agentId={resolvedId} />
          </TabsContent>
          <TabsContent value="apikey" className="pt-3">
            <ApiKeyTab agentId={resolvedId} />
          </TabsContent>
          <TabsContent value="mcp" className="space-y-3 pt-3">
            <McpTab agentId={resolvedId} agentName={resolvedName} />
          </TabsContent>
        </Tabs>
      </CardContent>
    </Card>
  );
}
