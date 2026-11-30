import type { ContestDuration } from "@/lib/competition-types";
import type { AdminContestInput } from "@/lib/admin-api";

// These are recommendations only: 30 days ≈ 1m; the longer 90/180/365-day
// choices use the quarter (1q) template. 1d and 1w remain available explicitly.
export const DURATION_PROMPT_PRESET: Record<ContestDuration, string> = {
  sprint_30: "1m",
  season_90: "1q",
  half_180: "1q",
  annual_365: "1q",
};

export function recommendedPromptPresetKey(duration: ContestDuration) {
  return DURATION_PROMPT_PRESET[duration];
}

export function withOptionalPromptText<T extends Omit<AdminContestInput, "prompt_text">>(
  input: T,
  promptText: string
): T & Pick<AdminContestInput, "prompt_text"> {
  return promptText.trim() ? { ...input, prompt_text: promptText } : input;
}
