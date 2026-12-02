import { ApiFailure } from "./client";
import { OpenAPI } from "./generated";
import type {
  ApproveInvoiceRequest, AutomationRun, DuplicateResolutionRequest, EditRevisionRequest,
  Error as ErrorEnvelope, InvoiceDetail, ReasonRequest, ReprocessRequest,
} from "./generated";

export type ReviewSnapshot = { detail: InvoiceDetail; etag: string };
export type ReviewCommand =
  | { kind: "edit"; body: EditRevisionRequest }
  | { kind: "approve"; body: ApproveInvoiceRequest }
  | { kind: "resolve_duplicate"; body: DuplicateResolutionRequest }
  | { kind: "reject" | "reopen"; body: ReasonRequest }
  | { kind: "reprocess"; body: ReprocessRequest };

type ReviewResult = { kind: "invoice"; snapshot: ReviewSnapshot } | { kind: "run"; run: AutomationRun };

const commandPath = {
  edit: "revision",
  approve: "approve",
  resolve_duplicate: "duplicate-resolution",
  reject: "reject",
  reopen: "reopen",
  reprocess: "reprocess",
} as const;

const invoicePath = (invoiceId: string) => OpenAPI.BASE + "/invoices/" + encodeURIComponent(invoiceId);

async function readResponse(response: Response): Promise<unknown> {
  if (response.ok) return response.json();
  const body: unknown = await response.json().catch(() => null);
  const error = body as ErrorEnvelope | null;
  const envelope = typeof error?.code === "string" && typeof error.message === "string" && Array.isArray(error.field_errors)
    ? error : null;
  throw new ApiFailure(response.status, envelope);
}

function invoiceSnapshot(invoiceId: string, response: Response, body: unknown): ReviewSnapshot {
  const detail = body as InvoiceDetail | null;
  const etag = response.headers.get("ETag");
  if (detail?.invoice_id !== invoiceId || !detail?.state_axes || !detail?.action_eligibility || !Array.isArray(detail.findings)
      || !Array.isArray(detail.evidence) || !etag || !/^"[^"]+"$/.test(etag)) {
    throw new Error("The server did not return a usable invoice and validator.");
  }
  return { detail, etag };
}

// The generated client returns a body or a response header. Review binds
// both to the same response so the form cannot pair old fields with a new validator.
export async function readReviewInvoice(invoiceId: string, signal: AbortSignal): Promise<ReviewSnapshot> {
  const response = await fetch(invoicePath(invoiceId), {
    credentials: "same-origin", headers: { Accept: "application/json" }, cache: "no-store", signal,
  });
  return invoiceSnapshot(invoiceId, response, await readResponse(response));
}

export function createReviewAttempt(invoiceId: string, etag: string, command: ReviewCommand) {
  const key = crypto.randomUUID();
  const payload = JSON.stringify(command.body);
  let inFlight: Promise<ReviewResult> | null = null;

  async function send(csrfToken: string): Promise<ReviewResult> {
    const response = await fetch(invoicePath(invoiceId) + "/" + commandPath[command.kind], {
      method: command.kind === "edit" ? "PATCH" : "POST",
      credentials: "same-origin",
      headers: {
        Accept: "application/json",
        "Content-Type": "application/json",
        "X-CSRF-Token": csrfToken,
        "X-Idempotency-Key": key,
        "If-Match": etag,
      },
      body: payload,
    });
    const body = await readResponse(response);
    if (command.kind === "reprocess") {
      const run = body as AutomationRun | null;
      if (response.status !== 202 || run?.invoice_id !== invoiceId || typeof run.run_id !== "string") {
        throw new Error("The server did not return a usable processing receipt.");
      }
      return { kind: "run", run };
    }
    return { kind: "invoice", snapshot: invoiceSnapshot(invoiceId, response, body) };
  }

  return {
    kind: command.kind,
    execute(csrfToken: string) {
      if (inFlight) return inFlight;
      inFlight = send(csrfToken).finally(() => { inFlight = null; });
      return inFlight;
    },
  };
}

export type ReviewAttempt = ReturnType<typeof createReviewAttempt>;

export function isReviewConflict(error: unknown): boolean {
  return error instanceof ApiFailure && (error.status === 412 ||
    ["REVISION_CONFLICT", "STATE_CONFLICT", "DUPLICATE_FINDING_NOT_CURRENT", "APPROVAL_BLOCKED", "DUPLICATE_UNRESOLVED", "REOPEN_NOT_ALLOWED", "REPROCESS_NOT_ALLOWED"].includes(error.code ?? ""));
}

export function reviewError(error: unknown) {
  const failure = error instanceof ApiFailure ? error.envelope : null;
  return { code: failure?.code, requestId: failure?.request_id, retryDisposition: failure?.retry?.disposition };
}
