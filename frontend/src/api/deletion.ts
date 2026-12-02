import { OpenAPI } from "./generated";
import type { DeleteInvoiceRequest, DeletionStatus, Error as ErrorEnvelope } from "./generated";
import { ApiFailure } from "./client";

export { readReviewInvoice as fetchInvoice } from "./review";

type Attempt = { key: string; etag: string; body: DeleteInvoiceRequest };
const attempts = new Map<string, Attempt>();
const attemptKey = (operator: string, invoice: string) => `${operator}:${invoice}`;
export function readAttempt(operator: string, invoice: string): Attempt | null {
  return attempts.get(attemptKey(operator, invoice)) ?? null;
}
export function saveAttempt(operator: string, invoice: string, etag: string, localOnly: boolean): Attempt {
  const attempt: Attempt = {
    key: crypto.randomUUID(), etag,
    body: {
      confirmation: "delete_local_invoice_content",
      reason_code: "operator_requested",
      accept_local_only_if_remote_unknown: localOnly,
    },
  };
  attempts.set(attemptKey(operator, invoice), attempt);
  return attempt;
}
export function clearAttempt(operator: string, invoice: string) {
  attempts.delete(attemptKey(operator, invoice));
}
async function checked(response: Response): Promise<Response> {
  if (!response.ok) {
    let envelope: ErrorEnvelope | null = null;
    try { envelope = await response.json() as ErrorEnvelope; } catch { /* safe generic failure */ }
    throw new ApiFailure(response.status, envelope);
  }
  return response;
}
export async function replayDeletion(invoice: string, csrf: string, attempt: Attempt): Promise<DeletionStatus> {
  const response = await checked(await fetch(`${OpenAPI.BASE}/invoices/${encodeURIComponent(invoice)}`, {
    method: "DELETE", credentials: "same-origin", cache: "no-store",
    headers: {
      "Content-Type": "application/json",
      "X-CSRF-Token": csrf,
      "X-Idempotency-Key": attempt.key,
      "If-Match": attempt.etag,
    },
    body: JSON.stringify(attempt.body),
  }));
  return await response.json() as DeletionStatus;
}
