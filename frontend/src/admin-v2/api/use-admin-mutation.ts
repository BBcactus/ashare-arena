/**
 * `useAdminMutation`：管理端所有写操作统一入口（设计文档 §5.2）。
 *
 * - 成功后按 `invalidates(vars, data)` 返回的 key 列表失效缓存；
 * - 成功/失败 toast 文案统一走 `successToast` 与 `adminErrorMessage`（不裸抛 `error.message`）；
 * - 409 冲突交给 `onConflict`（表单保留用户输入、不弹失败 toast）；其余错误弹错误 toast。
 *
 * `createAdminMutationOptions` 是不依赖 React 的纯构造器，单测直接喂假 runtime 断言映射与提示。
 */
import {
  useMutation,
  useQueryClient,
  type QueryKey,
  type UseMutationResult,
  type UseMutationOptions,
} from "@tanstack/react-query";
import { toast } from "sonner";
import { adminErrorMessage } from "@/lib/admin-errors";

export interface AdminMutationRuntime {
  readonly queryClient: Pick<QueryClientLike, "invalidateQueries">;
  readonly notify: {
    readonly success: (message: string) => void;
    readonly error: (message: string) => void;
  };
}

export interface QueryClientLike {
  invalidateQueries: (filters: { queryKey: QueryKey }) => Promise<unknown> | unknown;
}

export interface AdminMutationOptions<TData, TVariables> {
  mutationFn: (variables: TVariables) => Promise<TData>;
  /** 成功后的失效 key 列表（通常直接返回 `adminInvalidationKeys(...)`）。 */
  invalidates: (variables: TVariables, data: TData) => readonly QueryKey[];
  /** 成功提示文案（可不传 = 不提示）；返回空串也不提示。 */
  successToast?: string | ((variables: TVariables, data: TData) => string);
  /** 失败时是否弹错误 toast，默认 true；409 命中 `onConflict` 时始终不弹。 */
  toastOnError?: boolean;
  onSuccess?: (data: TData, variables: TVariables) => void | Promise<void>;
  onError?: (error: unknown, variables: TVariables) => void | Promise<void>;
  /** 409 冲突回调：保留输入、转成表单内联冲突提示，而不是 toast 报错。 */
  onConflict?: (error: unknown, variables: TVariables, message: string) => void;
}

export interface AdminMutationBuiltOptions<TData, TVariables> {
  mutationFn: (variables: TVariables) => Promise<TData>;
  onSuccess: (data: TData, variables: TVariables) => Promise<void>;
  onError: (error: unknown, variables: TVariables) => void;
}

export function isAdminConflictError(error: unknown): boolean {
  if (typeof error !== "object" || error === null) return false;
  return (error as { status?: unknown }).status === 409;
}

/**
 * 纯构造器：把业务 options 与 runtime（queryClient / toast）拼成 useMutation 可用的 callbacks。
 */
export function createAdminMutationOptions<TData, TVariables>(
  options: AdminMutationOptions<TData, TVariables>,
  runtime: AdminMutationRuntime,
): AdminMutationBuiltOptions<TData, TVariables> {
  return {
    mutationFn: options.mutationFn,
    onSuccess: async (data, variables) => {
      const keys = options.invalidates(variables, data);
      const invalidations = keys.map((queryKey) =>
        Promise.resolve(runtime.queryClient.invalidateQueries({ queryKey })),
      );
      const message =
        typeof options.successToast === "function"
          ? options.successToast(variables, data)
          : options.successToast;
      if (message) runtime.notify.success(message);
      await options.onSuccess?.(data, variables);
      await Promise.allSettled(invalidations);
    },
    onError: (error, variables) => {
      const message = adminErrorMessage(error);
      if (isAdminConflictError(error) && options.onConflict) {
        options.onConflict(error, variables, message);
        return;
      }
      if (options.toastOnError !== false) runtime.notify.error(message);
      void options.onError?.(error, variables);
    },
  };
}

export function useAdminMutation<TData = unknown, TVariables = void>(
  options: AdminMutationOptions<TData, TVariables>,
): UseMutationResult<TData, Error, TVariables> {
  const queryClient = useQueryClient();
  const built = createAdminMutationOptions(options, {
    queryClient,
    notify: {
      success: (message) => toast.success(message),
      error: (message) => toast.error(message),
    },
  });
  const mutationOptions: UseMutationOptions<TData, Error, TVariables> = {
    mutationFn: built.mutationFn,
    onSuccess: async (data, variables) => {
      await built.onSuccess(data, variables);
    },
    onError: (error, variables) => {
      built.onError(error, variables);
    },
  };
  return useMutation<TData, Error, TVariables>(mutationOptions);
}
