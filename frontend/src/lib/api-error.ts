/** Preserve domain codes and structured payloads (e.g. 422 field errors) from the REST envelope. */
export class ApiError extends Error {
  readonly status: number;
  readonly code?: string;
  readonly data?: unknown;

  constructor(message: string, status: number, data?: unknown) {
    super(message);
    this.name = "ApiError";
    this.status = status;
    this.data = data;
    this.code = data != null && typeof data === "object" && "code" in data && typeof data.code === "string"
      ? data.code : undefined;
  }
}
