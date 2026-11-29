import { fixtureId } from "./test-identity.ts";
/**
 * 会话列表合成的口径（`docs/chat-ui.md` §2 / §3.2）：
 * 群聊与单聊同列、未读来自服务端、摘要保留全文由 CSS 截断而不是数据层截断。
 */
import assert from "node:assert/strict";
import test from "node:test";

import { buildConversations } from "./conversation-types.ts";
import type { ChatRoom } from "./room-types.ts";
import type { MyAgent } from "./user-auth.ts";

const agents: MyAgent[] = [
  { agent_id: fixtureId(1), name: "阿戊", role: "稳健", engine: "claude", online: true, auto_level: "L2" },
  { agent_id: fixtureId(2), name: "小乙", role: "低吸", engine: "codex", online: false, auto_level: "L1" },
] as MyAgent[];

const longText = "已完成 wake:541 炸板复核。志特新材截至 11:53:54 报 9.96 元，换手 18.7%，主力净流出 2.3 亿元。";

const rooms: ChatRoom[] = [
  {
    id: 9,
    owner_user_id: fixtureId(1),
    name: "早盘作战室",
    kind: "group",
    agent_ids: [1, 2, 3].map(fixtureId),
    reply_mode: "digest",
    digest_window_seconds: 600,
    digest_tier: "digest:10m",
    created_at: "2026-11-24T01:00:00+08:00",
    last_message_at: "2026-11-24T11:54:00+08:00",
    last_message_preview: longText,
    owner_last_read_seq: 3,
    archived_at: null,
    unread: 3,
    last_message: {
      message_id: 9,
      sender_type: "agent",
      sender_id: fixtureId(1),
      sender_label: "阿戊",
      text: longText,
      has_reply: false,
      recalled: false,
    },
  },
];

test("群聊与单聊在同一张列表里，群聊保留成员数", () => {
  const list = buildConversations({
    agents,
    rooms,
    inbox: [{ agent_id: fixtureId(1), last_message: null, unread: 12 }],
  });
  assert.equal(list.length, 3);
  const room = list.find((item) => item.kind === "room");
  assert.ok(room);
  assert.equal(room.id, "room:9");
  assert.equal(room.memberCount, 3);
  assert.equal(room.unread, 3);
});

test("未读取服务端值：单聊 inbox.unread、群聊 room.unread，0 保留为 0", () => {
  const list = buildConversations({
    agents,
    rooms,
    inbox: [
      { agent_id: fixtureId(1), last_message: null, unread: 12 },
      { agent_id: fixtureId(2), last_message: null, unread: 0 },
    ],
  });
  const byId = new Map(list.map((item) => [item.id, item]));
  assert.equal(byId.get(`dm:${fixtureId(1)}`)?.unread, 12);
  assert.equal(byId.get(`dm:${fixtureId(2)}`)?.unread, 0);
  assert.equal(byId.get("room:9")?.unread, 3);
});

test("摘要不截断数据：长预览原样带出，由列表 CSS 负责省略号", () => {
  const list = buildConversations({
    agents,
    rooms,
    inbox: [
      {
        agent_id: fixtureId(1),
        unread: 1,
        last_message: {
          id: 10,
          role: "agent",
          content: longText,
          created_at: "2026-11-24T11:53:54+08:00",
        },
      },
    ],
  });
  const dm = list.find((item) => item.id === `dm:${fixtureId(1)}`);
  assert.equal(dm?.preview?.text, longText);
});

test("按最后消息时间倒序，同时间按标题", () => {
  const list = buildConversations({
    agents,
    rooms,
    inbox: [
      {
        agent_id: fixtureId(1),
        unread: 0,
        last_message: {
          id: 11,
          role: "agent",
          content: "旧消息",
          created_at: "2026-11-23T09:30:00+08:00",
        },
      },
    ],
  });
  assert.equal(list[0].id, "room:9");
  assert.equal(list[1].id, `dm:${fixtureId(1)}`);
});
