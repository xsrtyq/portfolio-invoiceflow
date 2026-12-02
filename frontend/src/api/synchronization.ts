import { RunsService } from "./generated";
import type { ExternalEffect, InvoiceDetail } from "./generated";

export const effectIdPattern = /^[0-9a-f]{64}$/;

export function synchronizationRevision(detail?: InvoiceDetail): string | null {
  if (!detail?.action_eligibility.synchronize.allowed || detail.state_axes.lifecycle !== "active") return null;
  return detail.approved_revision_id ?? null;
}

export const synchronizationScope = (invoiceId: string) => `synchronize:${invoiceId}`;

export async function synchronizeInvoice(
  invoiceId: string, approvedId: string, etag: string, key: string, csrfToken: string,
): Promise<ExternalEffect> {
  const result = await RunsService.synchronizeInvoice({
    invoiceId, ifMatch: etag, xCsrfToken: csrfToken, xIdempotencyKey: key,
    requestBody: { approved_revision_id: approvedId },
  });
  if (!result || !effectIdPattern.test(result.effect_id) || result.invoice_id !== invoiceId || result.revision_id !== approvedId) {
    throw new Error("No matching synchronization receipt.");
  }
  return result;
}

export const synchronizationFence = "A new Sheets intent is queued behind unresolved same-row remote risk. It cannot start a second write while that risk remains.";
