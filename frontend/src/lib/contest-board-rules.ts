export interface ContestBoardOption {
  value: string;
  label: string;
}

export const CONTEST_BOARD_OPTIONS: readonly ContestBoardOption[] = [
  { value: "main", label: "主板" },
  { value: "gem", label: "创业板" },
  { value: "star", label: "科创板" },
  { value: "bse", label: "北交所" },
];

export type ContestAllowedBoards = "all" | string[];

export function boardSelectionIncludes(allowedBoards: ContestAllowedBoards, board: string): boolean {
  return allowedBoards === "all" || allowedBoards.includes(board);
}

export function toggleContestBoard(
  allowedBoards: ContestAllowedBoards,
  board: string,
  options: readonly ContestBoardOption[] = CONTEST_BOARD_OPTIONS,
): ContestAllowedBoards {
  if (allowedBoards === "all") {
    return options.map(({ value }) => value).filter((value) => value !== board);
  }
  const next = allowedBoards.includes(board)
    ? allowedBoards.filter((value) => value !== board)
    : [...allowedBoards, board];
  return next.length === options.length && options.every(({ value }) => next.includes(value))
    ? "all"
    : next;
}

export function toggleAllContestBoards(allowedBoards: ContestAllowedBoards): ContestAllowedBoards {
  return allowedBoards === "all" ? [] : "all";
}

export function formatContestAllowedBoards(
  allowedBoards: ContestAllowedBoards | null | undefined,
  options: readonly ContestBoardOption[] = CONTEST_BOARD_OPTIONS,
): string {
  if (
    allowedBoards === "all" ||
    !Array.isArray(allowedBoards) ||
    allowedBoards.length === 0 ||
    options.every(({ value }) => allowedBoards.includes(value))
  ) {
    return "不限制";
  }
  const labels = options.filter(({ value }) => allowedBoards.includes(value)).map(({ label }) => label);
  return labels.length ? labels.join("、") : "不限制";
}
