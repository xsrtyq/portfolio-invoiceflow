import {
  ApiError as GeneratedApiError,
  OpenAPI,
  SessionService,
} from "./generated";
import type { Error as ErrorEnvelope, Session } from "./generated";

const API_BASE = "/api/v1";
OpenAPI.WITH_CREDENTIALS = true;
OpenAPI.CREDENTIALS = "same-origin";
type AuthenticationFailureListener = (requestGeneration: number) => void;
type AuthenticationFailureCallback = () => void;

const authenticationFailureListeners = new Set<AuthenticationFailureListener>();
let authenticationGeneration = 0;

/** Allocates a process-local session generation; generations never repeat after a provider remount. */
export function beginAuthenticationGeneration(): number {
  authenticationGeneration += 1;
  return authenticationGeneration;
}

export function subscribeAuthenticationFailure(listener: AuthenticationFailureListener): () => void {
  authenticationFailureListeners.add(listener);
  return () => authenticationFailureListeners.delete(listener);
}

function notifyAuthenticationFailure(code: string | undefined, requestGeneration: number): void {
  if (code !== "SESSION_REQUIRED" && code !== "SESSION_EXPIRED") return;
  for (const listener of authenticationFailureListeners) listener(requestGeneration);
}

function handleAuthenticationFailure(
  code: string | undefined,
  requestGeneration: number,
  onAuthenticationFailure?: AuthenticationFailureCallback,
): void {
  if (code !== "SESSION_REQUIRED" && code !== "SESSION_EXPIRED") return;
  if (requestGeneration !== authenticationGeneration) return;
  onAuthenticationFailure?.();
  notifyAuthenticationFailure(code, requestGeneration);
}

export class ApiFailure extends Error {
  constructor(
    public readonly status: number,
    public readonly envelope: ErrorEnvelope | null,
  ) {
    super(envelope?.message ?? `Request failed with status ${status}`);
  }

  get code(): string | undefined {
    return this.envelope?.code;
  }
}

async function responseBody<T>(response: Response): Promise<T> {
  if (response.status === 204) return undefined as T;
  return (await response.json()) as T;
}

export async function apiRequest<T>(
  path: string,
  init: RequestInit = {},
  onAuthenticationFailure?: AuthenticationFailureCallback,
): Promise<T> {
  const requestGeneration = authenticationGeneration;
  const headers = new Headers(init.headers);
  if (!headers.has("Accept")) headers.set("Accept", "application/json");
  const response = await fetch(`${API_BASE}${path}`, {
    ...init,
    credentials: "same-origin",
    headers,
  });
  if (!response.ok) {
    let envelope: ErrorEnvelope | null = null;
    try {
      envelope = (await response.json()) as ErrorEnvelope;
    } catch {
      // A malformed or non-JSON failure is still represented without exposing its body.
    }
    const failure = new ApiFailure(response.status, envelope);
    handleAuthenticationFailure(failure.code, requestGeneration, onAuthenticationFailure);
    throw failure;
  }
  return responseBody<T>(response);
}

export type LoginInput = {
  operator_identifier: string;
  password: string;
};

async function generatedRequest<T>(requestFactory: () => PromiseLike<T>): Promise<T> {
  const requestGeneration = authenticationGeneration;
  try {
    return await requestFactory();
  } catch (error) {
    if (error instanceof GeneratedApiError) {
      const envelope =
        error.body && typeof error.body === "object" && typeof error.body.code === "string"
          ? (error.body as ErrorEnvelope)
          : null;
      const failure = new ApiFailure(error.status, envelope);
      handleAuthenticationFailure(failure.code, requestGeneration);
      throw failure;
    }
    throw error;
  }
}

export const sessionApi = {
  current: () => generatedRequest<Session>(() => SessionService.getSession()),
  login: (input: LoginInput) =>
    generatedRequest<Session>(() =>
      SessionService.login({
        origin: window.location.origin,
        requestBody: input,
      }),
    ),
  logout: (csrfToken?: string) =>
    generatedRequest<void>(() => SessionService.logout({ xCsrfToken: csrfToken })),
};

export type BusinessMutationAttempt<T> = {
  readonly idempotencyKey: string;
  readonly settled: boolean;
  execute(): Promise<T>;
};

export function businessMutation<T>(
  path: string,
  csrfToken: string,
  init: Omit<RequestInit, "method"> & { method: "POST" | "PUT" | "PATCH" | "DELETE" },
  onAuthenticationFailure: () => void,
): BusinessMutationAttempt<T> {
  const idempotencyKey = crypto.randomUUID();
  let settled = false;
  return {
    idempotencyKey,
    get settled() {
      return settled;
    },
    async execute() {
      if (settled) throw new Error("This mutation attempt already received a definitive response");
      try {
        const headers = new Headers(init.headers);
        headers.set("X-Idempotency-Key", idempotencyKey);
        headers.set("X-CSRF-Token", csrfToken);
        const result = await apiRequest<T>(path, {
          ...init,
          headers,
        }, onAuthenticationFailure);
        settled = true;
        return result;
      } catch (error) {
        if (error instanceof ApiFailure) {
          settled = true;
        }
        // A transport-unknown error deliberately leaves the attempt unsettled so an
        // explicit retry can reuse the same key. Reauthentication never calls execute.
        throw error;
      }
    },
  };
}
