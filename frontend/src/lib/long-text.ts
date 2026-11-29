export interface LongTextSummary {
  label: string;
  raw: string;
}

const LONG_TOKEN_MIN_CHARS = 200;

export function summarizeLongToken(content: string): LongTextSummary | null {
  const text = content.trim();
  if (text.length < LONG_TOKEN_MIN_CHARS) return null;
  if (/\s/.test(text)) return null;
  return { label: `超长文本 · ${text.length} 字`, raw: text };
}
