import { ApiError, InvoicesService } from "./generated";
import type { Error as ErrorEnvelope, UploadAccepted } from "./generated";

export type UploadFailure = { message: string; code?: string; requestId?: string };
export type UploadResult =
  | { kind: "accepted"; receipt: UploadAccepted }
  | { kind: "unknown" | "rejected" | "reauthenticate" | "retryable"; failure: UploadFailure; retryAt?: number };

const UUID = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i;
const processingStates = new Set(["pending", "claimed", "retry_wait", "succeeded", "failed_permanent", "stale", "cancelled"]);
const UNKNOWN: UploadResult = { kind: "unknown", failure: { message: "The server has not confirmed the outcome. Keep this tab open and retry the same upload to recover its receipt." } };

function receiptIsValid(value: unknown): value is UploadAccepted {
  if (!value || typeof value !== "object") return false;
  const receipt = value as Partial<UploadAccepted>;
  return [receipt.invoice_id, receipt.processing_intent_id, receipt.run_id].every(
    (id) => typeof id === "string" && UUID.test(id),
  ) && typeof receipt.processing_state === "string" && processingStates.has(receipt.processing_state);
}

function errorEnvelope(value: unknown): ErrorEnvelope | null {
  if (!value || typeof value !== "object") return null;
  const body = value as ErrorEnvelope;
  return typeof body.code === "string" && typeof body.message === "string" &&
    typeof body.request_id === "string" && UUID.test(body.request_id) &&
    Array.isArray(body.field_errors) && body.retry && typeof body.retry.disposition === "string"
    ? body : null;
}

/** One immutable file and command identity, including after a lost response. */
export function createUploadAttempt(file: File, operatorId: string, timeoutMs = 30_000) {
  const key = crypto.randomUUID();
  let inFlight: Promise<UploadResult> | null = null;
  let terminal: UploadResult | null = null;
  let outcomeWasUnknown = false;

  async function send(csrfToken: string): Promise<UploadResult> {
    const request = InvoicesService.uploadInvoice({
      xCsrfToken: csrfToken,
      xIdempotencyKey: key,
      formData: { document: file },
    });
    const timer = setTimeout(() => request.cancel(), timeoutMs);
    try {
      const receipt = await request;
      if (!receiptIsValid(receipt)) return UNKNOWN;
      terminal = { kind: "accepted", receipt };
      return terminal;
    } catch (error) {
      if (!(error instanceof ApiError)) return UNKNOWN;
      const envelope = errorEnvelope(error.body);
      if (error.status === 401 || (error.status === 403 && envelope?.code === "CSRF_INVALID")) {
        return { kind: "reauthenticate", failure: { message: "Sign in again as the original operator, then manually retry this upload.", code: envelope?.code, requestId: envelope?.request_id } };
      }
      // A proxy/HTML/5xx response is not proof that the acceptance transaction failed.
      if (!envelope) return UNKNOWN;
      const failure = { message: envelope.message, code: envelope.code, requestId: envelope.request_id };
      if ((error.status === 429 || error.status === 503) && envelope.retry.disposition === "retry_after") {
        const seconds = envelope.retry.retry_after_seconds;
        if (typeof seconds !== "number" || !Number.isFinite(seconds) || seconds < 0) return UNKNOWN;
        // The database may have committed the upload before its receipt became unreadable.
        if (error.status === 503 && envelope.code === "DATABASE_UNAVAILABLE") outcomeWasUnknown = true;
        return { kind: "retryable", failure, retryAt: Date.now() + seconds * 1_000 };
      }
      const preflightRejected = [400, 413, 415].includes(error.status);
      // Form and document checks can reject a replay before it looks up the original receipt.
      if (preflightRejected && outcomeWasUnknown) return UNKNOWN;
      if (preflightRejected || error.status === 403 || error.status === 409) {
        terminal = { kind: "rejected", failure };
        return terminal;
      }
      return UNKNOWN;
    } finally {
      clearTimeout(timer);
    }
  }

  return {
    key, file, operatorId,
    execute(csrfToken: string): Promise<UploadResult> {
      if (terminal) return Promise.resolve(terminal);
      if (inFlight) return inFlight;
      inFlight = send(csrfToken).then((result) => {
        if (result.kind === "unknown") outcomeWasUnknown = true;
        return result;
      }).finally(() => { inFlight = null; });
      return inFlight;
    },
  };
}
