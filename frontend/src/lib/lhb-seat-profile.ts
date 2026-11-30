import type { LhbSeatRow, LhbTopSeat } from "./types";

export type LhbSeatProfileLike = Pick<LhbSeatRow | LhbTopSeat, "name" | "alias" | "grade" | "tags">;

export interface LhbSeatProfileParts {
  name: string;
  alias: string | null;
  grade: string | null;
  tags: string[];
  hasProfile: boolean;
}

/** Normalize the optional profile fields shared by the LHB detail and top-seat payloads. */
export function getLhbSeatProfileParts(seat: LhbSeatProfileLike): LhbSeatProfileParts {
  const name = seat.name?.trim() || "—";
  const aliasValue = seat.alias?.trim() || "";
  const alias = aliasValue && aliasValue !== name ? aliasValue : null;
  const grade = seat.grade?.trim() || null;
  const tags = (seat.tags ?? []).filter((tag): tag is string => Boolean(tag?.trim())).slice(0, 2);
  return {
    name,
    alias,
    grade,
    tags,
    hasProfile: Boolean(alias || grade || tags.length > 0),
  };
}

/** The profile placeholder is deliberately neutral: an unclassified seat is not "非游资". */
export function lhbSeatProfileFallback(parts: LhbSeatProfileParts): string {
  return parts.hasProfile ? "" : "—";
}
