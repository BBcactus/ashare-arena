/**
 * 记忆图谱纯函数回归（记忆页多 tab）。
 *
 * 口径：图谱节点与边由服务端解析，前端只做「找节点 / 按标签筛 / 排序 / 计数」；
 * 这些函数错一个，页面上的筛选和列表就会跟图谱对不上。
 */
import assert from "node:assert/strict";
import { test } from "node:test";

import {
  graphSummary,
  memoryTooltipHtml,
  nodeBySlug,
  nodesForTag,
  sortNodesForList,
  statusLabel,
  uniqueGraphNodes,
  type AgentMemoryGraph,
  type MemoryGraphNode,
} from "./memory-graph.ts";

function node(overrides: Partial<MemoryGraphNode> & { slug: string }): MemoryGraphNode {
  return {
    path: `memory/${overrides.slug}.md`,
    title: overrides.slug,
    description: "",
    tags: [],
    status: "active",
    updated: null,
    related: [],
    links: [],
    backlinks: [],
    degree: 0,
    ...overrides,
  };
}

function graph(nodes: MemoryGraphNode[]): AgentMemoryGraph {
  return {
    status: null,
    scanned: nodes.length,
    count: nodes.length,
    statuses: ["active", "archived", "outdated"],
    nodes,
    edges: [],
    tags: [],
    scope: "memory/**/*.md（本 agent 自己的记忆）",
    index_path: "MEMORY.md",
  };
}

test("statusLabel 三档中文；未知值兜底成现行", () => {
  assert.equal(statusLabel("active"), "现行");
  assert.equal(statusLabel("archived"), "归档");
  assert.equal(statusLabel("outdated"), "过时");
});

test("nodeBySlug：空态与未命中都返回 null，不抛", () => {
  const data = graph([node({ slug: "a" })]);
  assert.equal(nodeBySlug(data, "a")?.slug, "a");
  assert.equal(nodeBySlug(data, "missing"), null);
  assert.equal(nodeBySlug(data, null), null);
  assert.equal(nodeBySlug(undefined, "a"), null);
});

test("nodesForTag：大小写与空白不敏感，多标签节点命中一次", () => {
  const data = graph([
    node({ slug: "a", tags: ["Macro", "risk"] }),
    node({ slug: "b", tags: ["risk"] }),
    node({ slug: "c", tags: [] }),
  ]);
  assert.deepEqual(
    nodesForTag(data, " risk ").map((item) => item.slug),
    ["a", "b"],
  );
  assert.deepEqual(
    nodesForTag(data, "macro").map((item) => item.slug),
    ["a"],
  );
  assert.deepEqual(nodesForTag(data, null), []);
  assert.deepEqual(nodesForTag(undefined, "risk"), []);
});

test("sortNodesForList：最近更新在前，没有 updated 的垫底", () => {
  const sorted = sortNodesForList([
    node({ slug: "old", title: "旧", updated: "2026-01-02" }),
    node({ slug: "none", title: "空" }),
    node({ slug: "new", title: "新", updated: "2026-03-04" }),
  ]);
  assert.deepEqual(
    sorted.map((item) => item.slug),
    ["new", "old", "none"],
  );
});

test("sortNodesForList 同日期按标题排，且不改原数组", () => {
  const input = [
    node({ slug: "b", title: "B", updated: "2026-01-01" }),
    node({ slug: "a", title: "A", updated: "2026-01-01" }),
  ];
  assert.deepEqual(
    sortNodesForList(input).map((item) => item.slug),
    ["a", "b"],
  );
  assert.deepEqual(
    input.map((item) => item.slug),
    ["b", "a"],
  );
});

test("graphSummary：统计孤立主题（degree 0），空图全 0", () => {
  assert.deepEqual(graphSummary(undefined), { nodes: 0, edges: 0, tags: 0, orphans: 0 });
  const data: AgentMemoryGraph = {
    ...graph([node({ slug: "a", degree: 2 }), node({ slug: "b" })]),
    edges: [
      { source: "a", target: "b" },
      { source: "b", target: "a" },
    ],
    tags: [{ tag: "risk", slugs: ["a", "b"] }],
  };
  assert.deepEqual(graphSummary(data), { nodes: 2, edges: 2, tags: 1, orphans: 1 });
});

test("uniqueGraphNodes：同 slug 只留第一个，并丢掉悬空边", () => {
  const data = graph([
    node({ slug: "risk-rules", degree: 1 }),
    node({ slug: "risk-rules", path: "memory/archive/risk-rules.md" }),
    node({ slug: "position" }),
  ]);
  data.edges = [
    { source: "risk-rules", target: "position" },
    { source: "ghost", target: "position" },
  ];
  const result = uniqueGraphNodes(data);
  assert.deepEqual(
    result.nodes.map((item) => item.slug),
    ["risk-rules", "position"],
  );
  assert.equal(result.nodes[0].path, "memory/risk-rules.md");
  assert.deepEqual(result.edges, [{ source: "risk-rules", target: "position" }]);
});

test("memoryTooltipHtml：title/description/tags 里的 HTML 全部转义，结构标签保留", () => {
  const data = graph([
    node({
      slug: "xss",
      title: `<img src=x onerror=alert('t')>`,
      description: `</strong><script>alert("d")</script>&`,
      tags: [`<b>tag</b>`, `a&b`, `"'`],
      degree: 3,
    }),
  ]);
  const html = memoryTooltipHtml({ dataType: "node", name: "xss" }, data);

  // 结构标签只允许由 tooltip 自己拼出来
  assert.ok(html.startsWith("<strong>&lt;img src=x onerror=alert(&#39;t&#39;)&gt;</strong><br/>"), html);
  assert.ok(html.endsWith("<br/>&lt;b&gt;tag&lt;/b&gt; · a&amp;b · &quot;&#39; · 互引 3"), html);
  assert.ok(!html.includes("<img"), html);
  assert.ok(!html.includes("<script"), html);
  assert.ok(!html.includes("</strong><script"), html);
  // 动态文本里的引号与 & 必须只剩实体
  const dynamic = html.replace(/<\/?strong>|<br\/>/g, "");
  assert.ok(!/[<>]/.test(dynamic), dynamic);
  assert.ok(!/&(?!(amp|lt|gt|quot|#39);)/.test(dynamic), dynamic);
});

test("memoryTooltipHtml：无 description 时不输出空行，无标签显示「无标签」", () => {
  const data = graph([node({ slug: "plain", title: "标题", degree: 0 })]);
  assert.equal(
    memoryTooltipHtml({ dataType: "node", name: "plain" }, data),
    "<strong>标题</strong><br/>无标签 · 互引 0",
  );
});

test("memoryTooltipHtml：边/未知节点/空参数返回空串", () => {
  const data = graph([node({ slug: "a" })]);
  assert.equal(memoryTooltipHtml({ dataType: "edge", name: "a" }, data), "");
  assert.equal(memoryTooltipHtml({ dataType: "node", name: "ghost" }, data), "");
  assert.equal(memoryTooltipHtml(null, data), "");
});
