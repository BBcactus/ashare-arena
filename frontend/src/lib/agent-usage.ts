/** 服务端已归一化：input 不含缓存，缓存读取和缓存写入单列。 */
export function cacheHitRate(usage: {
  token_input?: number;
  token_cache_read?: number;
  token_cache_write?: number;
}): number | null {
  const { token_input: input, token_cache_read: read, token_cache_write: write } = usage;
  if (input == null || read == null || write == null) return null;
  const totalInput = input + read + write;
  return totalInput > 0 ? read / totalInput : null;
}
