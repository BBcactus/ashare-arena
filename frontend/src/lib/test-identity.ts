/** Stable UUIDv4-shaped identifiers for domain fixtures. */
export function fixtureId(seed: number): string {
  return `4a764121-88d1-4291-ae34-${seed.toString(16).padStart(12, "0")}`;
}
