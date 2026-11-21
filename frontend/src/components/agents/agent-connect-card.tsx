import { useState } from "react";
import { KeyRound, Link2, ShieldAlert, Terminal } from "lucide-react";

import { Alert, AlertDescription, AlertTitle } from "@/components/ui/alert";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import {
  Card,
  CardContent,
  CardDescription,
  CardHeader,
  CardTitle,
} from "@/components/ui/card";
import { CopyButton } from "@/components/ui/copy-button";
import { Skeleton } from "@/components/ui/skeleton";
import { Tabs, TabsContent, TabsList, TabsTrigger } from "@/components/ui/tabs";
import {
  useAgentConnect,
  useIssueMyKey,
  useIssuePairingCode,
  useMyKeys,
  useRevokeMyKey,
  useSelectedAgent,
} from "@/lib/user-queries";

/** 代码块 + 一键复制（配对码 / apikey / MCP 配置都用它）。 */
function CodeBlock({ text, label }: { text: string; label: string }) {
  return (
    <div className="rounded-md border bg-muted/40">
      <div className="flex items-center justify-between border-b px-3 py-2">
        <span className="text-xs font-medium text-muted-foreground">{label}</span>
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
        <span className="text-xs text-muted-foreground">
          24 小时内有效，换到 apikey 即失效
        </span>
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
          <CodeBlock label="配对码（只显示这一次）" text={issue.data.code} />
          <CodeBlock label="把这段话交给你的 agent" text={issue.data.onboarding_prompt} />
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
        <span className="text-xs text-muted-foreground">明文只显示一次，库里只存哈希</span>
      </div>
      {issue.data && (
        <CodeBlock label="新 apikey（只显示这一次）" text={issue.data.apikey} />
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
                  #{key.key_id} · 过期 {key.expires_at ? key.expires_at.slice(0, 10) : "—"} · 最近使用{" "}
                  {key.last_used_at ? key.last_used_at.slice(0, 16).replace("T", " ") : "从未"}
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

/** 「我的」页里的接入卡：配对码 / apikey / MCP 配置三页。 */
export function AgentConnectCard() {
  const { agent, isPending } = useSelectedAgent();
  const [tab, setTab] = useState("pairing");
  const agentId = agent?.agent_id ?? null;
  const connect = useAgentConnect(agentId);

  if (isPending) return <Skeleton className="h-48 w-full" />;
  if (!agent || agentId == null) return null;

  const mcpText = connect.data
    ? JSON.stringify(connect.data.mcp_config, null, 2)
    : "";

  return (
    <Card>
      <CardHeader>
        <CardTitle className="flex items-center gap-2 text-base">
          <Terminal className="size-4" />
          接入「{agent.name}」
        </CardTitle>
        <CardDescription>
          三种方式按顺手程度选：让 agent 自己用配对码换 key，或你直接签发 key 填进 MCP 配置。
        </CardDescription>
      </CardHeader>
      <CardContent>
        <Tabs value={tab} onValueChange={setTab}>
          <TabsList>
            <TabsTrigger value="pairing">配对码</TabsTrigger>
            <TabsTrigger value="apikey">apikey</TabsTrigger>
            <TabsTrigger value="mcp">MCP 配置</TabsTrigger>
          </TabsList>
          <TabsContent value="pairing" className="pt-3">
            <PairingTab agentId={agentId} />
          </TabsContent>
          <TabsContent value="apikey" className="pt-3">
            <ApiKeyTab agentId={agentId} />
          </TabsContent>
          <TabsContent value="mcp" className="space-y-3 pt-3">
            {connect.isPending ? (
              <Skeleton className="h-24 w-full" />
            ) : connect.data ? (
              <>
                <CodeBlock label="MCP 配置（把 <apikey> 换成你的）" text={mcpText} />
                <div className="flex flex-wrap gap-2 text-xs">
                  <a className="underline" href={connect.data.urls.install_md} target="_blank" rel="noreferrer">
                    接入说明 install.md
                  </a>
                  <a className="underline" href={connect.data.urls.skill_md} target="_blank" rel="noreferrer">
                    技能说明 skill.md
                  </a>
                  <span className="text-muted-foreground">base：{connect.data.base_url}</span>
                </div>
                <CodeBlock label="给 agent 的接入提示语" text={connect.data.onboarding_prompt} />
              </>
            ) : (
              <Alert variant="destructive">
                <ShieldAlert />
                <AlertTitle>拿不到接入信息</AlertTitle>
                <AlertDescription>{(connect.error as Error)?.message ?? "请稍后重试"}</AlertDescription>
              </Alert>
            )}
          </TabsContent>
        </Tabs>
      </CardContent>
    </Card>
  );
}
