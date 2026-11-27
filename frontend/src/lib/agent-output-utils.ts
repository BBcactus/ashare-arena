import type { AgentOutput, AgentOutputDetail, OutputKind, OutputVisibility, OutputWriteBody } from "./agent-types.ts";

/** Keep source and stored body paths distinct; inline outputs have no stored body path. */
export function sourceFields(output: Pick<AgentOutput, "source_path" | "content_path">) {
  return ([
    { key: "source_path", label: "来源路径", path: output.source_path },
    { key: "content_path", label: "正文落盘", path: output.content_path },
  ] as const).filter((field): field is typeof field & { path: string } => Boolean(field.path));
}

export const OUTPUT_KINDS: readonly OutputKind[] = ["diary", "plan_review", "daily_review", "research", "note"];
export const OUTPUT_VISIBILITIES: readonly OutputVisibility[] = ["private", "owner", "room"];

export function outputSlugError(slug: string): string | null {
  if (!slug || [...slug].length > 120) return "slug 必填，最多 120 个字符";
  if (/^\p{Nd}+$/u.test(slug)) return "slug 不能是纯数字";
  if (!/^[\p{L}\p{N}_.-]+$/u.test(slug) || slug.includes("..")) {
    return "slug 只能含字母、数字、中文、下划线、短横线、点，且不能含 ..";
  }
  return null;
}

export function requiresOutputShareConfirmation(kind: OutputKind, visibility: OutputVisibility): boolean {
  return kind === "research" && visibility !== "private";
}

export function outputSharingError(kind: OutputKind, visibility: OutputVisibility, roomId: string, confirmed: boolean): string | null {
  if (visibility === "room" && (!/^[1-9]\d*$/.test(roomId) || !Number.isSafeInteger(Number(roomId)))) {
    return "房间 ID 必须是正整数";
  }
  if (requiresOutputShareConfirmation(kind, visibility) && !confirmed) return "research 分享需确认";
  return null;
}

export function outputErrorMessage(error: unknown): string {
  const code = error != null && typeof error === "object" && "code" in error ? error.code : undefined;
  if (code === "output.visibility_forbidden") return "agent 不能设 room；请使用 owner 用户身份操作";
  if (code === "output.share_confirmation_required") return "research 分享需确认；请勾选确认后重试";
  return error instanceof Error ? error.message : "产出操作失败";
}

/** Visibility uses the same POST upsert. Preserve the latest full body and metadata. */
export function outputVisibilityBody(output: AgentOutputDetail, visibility: OutputVisibility, roomId: string, confirmed: boolean): OutputWriteBody {
  const error = outputSharingError(output.kind, visibility, roomId, confirmed);
  if (error) throw new Error(error);
  return {
    kind: output.kind, title: output.title, slug: output.slug, content: output.content_md,
    path: output.source_path, as_of: output.as_of, visibility,
    room_id: visibility === "room" ? Number(roomId) : null,
    confirm_share: requiresOutputShareConfirmation(output.kind, visibility) && confirmed,
  };
}
