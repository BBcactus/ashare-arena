import { formatBeijingDate } from "./time.ts";

/** 等距多日轴上的交易日分组。边界位于前日末点和次日首点之间。 */
export function minuteDaySegments(points: { index: number; time: string }[]) {
  const groups: { day: string; start: number; end: number; time: string }[] = [];
  for (const point of points) {
    const day = formatBeijingDate(point.time);
    const last = groups[groups.length - 1];
    if (last?.day === day) last.end = point.index;
    else groups.push({ day, start: point.index, end: point.index, time: point.time });
  }
  return groups.map((group, index) => ({
    ...group,
    center: (group.start + group.end) / 2,
    boundary: index === 0 ? null : (groups[index - 1].end + group.start) / 2,
  }));
}
