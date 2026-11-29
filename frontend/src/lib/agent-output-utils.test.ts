import assert from "node:assert/strict";
import test from "node:test";
import { ApiError } from "./api-error.ts";
import { outputErrorMessage, outputSharingError, outputSlugError, outputVisibilityBody, requiresOutputShareConfirmation } from "./agent-output-utils.ts";
import type { AgentOutputDetail } from "./agent-types.ts";

test("slug rejects numeric/path/traversal and accepts Chinese/date slugs", () => {
  for (const value of ["", "123", "１２３", "../note", "a..b", "a/b", "two words", "a\\b", "x".repeat(121)]) {
    assert.ok(outputSlugError(value), value);
  }
  for (const value of ["2026-11-27-复盘", "研究_1.0", "note-1"]) assert.equal(outputSlugError(value), null);
});

test("all research shares require fresh explicit confirmation; private does not", () => {
  assert.equal(requiresOutputShareConfirmation("research", "private"), false);
  for (const visibility of ["owner", "room"] as const) {
    assert.equal(outputSharingError("research", visibility, "42", false), "research 分享需确认");
    assert.equal(outputSharingError("research", visibility, "42", true), null);
  }
  assert.equal(outputSharingError("note", "owner", "", false), null);
});

test("room shares require a positive safe integer; private ignores stale room", () => {
  for (const room of ["", "0", "-1", "1.1", "no", "9007199254740992"]) assert.ok(outputSharingError("note", "room", room, false));
  assert.equal(outputSharingError("note", "private", "bad", false), null);
});

test("visibility upsert preserves complete large markdown, source path and as_of", () => {
  const output = { kind: "research", slug: "研究", title: "研究全文", content_md: "正文".repeat(150000), source_path: "outputs/research/研究.md", as_of: "2026-11-27T15:00:00+08:00" } as AgentOutputDetail;
  assert.throws(() => outputVisibilityBody(output, "owner", "", false), /research 分享需确认/);
  assert.deepEqual(outputVisibilityBody(output, "room", "42", true), { kind: output.kind, title: output.title, slug: output.slug, content: output.content_md, path: output.source_path, as_of: output.as_of, visibility: "room", room_id: 42, confirm_share: true });
  assert.equal(outputVisibilityBody(output, "private", "42", true).room_id, null);
  assert.equal(outputVisibilityBody(output, "private", "42", true).confirm_share, false);
});

test("domain codes survive the envelope and map to actionable Chinese errors", () => {
  const forbidden = new ApiError("server message", 403, { code: "output.visibility_forbidden" });
  assert.equal(forbidden.status, 403);
  assert.match(outputErrorMessage(forbidden), /agent 不能设 room/);
  assert.match(outputErrorMessage(new ApiError("server message", 403, { code: "output.share_confirmation_required" })), /research 分享需确认/);
  assert.equal(outputErrorMessage(new ApiError("network error", 500)), "network error");
});
