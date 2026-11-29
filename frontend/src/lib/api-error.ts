/** Preserve domain codes from the REST envelope's data.code for caller decisions. */
export class ApiError extends Error {
  readonly status: number;
  readonly code?: string;

  constructor(message: string, status: number, data?: unknown) {
    super(message);
    this.name = "ApiError";
    this.status = status;
    this.code = data != null && typeof data === "object" && "code" in data && typeof data.code === "string"
      ? data.code : undefined;
  }
}
