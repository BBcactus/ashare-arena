/** UUIDs returned by the Arena API. Order, trade, event and room IDs are integers. */
export type AgentId = string;
export type UserId = string;
export type AccountId = string;
export type PrincipalId = string;

export function isIdentityId(value: unknown): value is string {
  return typeof value === "string" && /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/.test(value);
}
