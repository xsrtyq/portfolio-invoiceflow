import { expect, test } from "@playwright/test";
import type { AutomationRun, HistoryPage, InvoiceDetail } from "../src/api/generated";
import { signIn, uploadSyntheticInvoice } from "./fixtures";

test("the review workspace rejects, reopens and reprocesses the same invoice through the real API", async ({ page }) => {
  test.setTimeout(75_000);
  await signIn(page);
  const invoiceId = await uploadSyntheticInvoice(page, "uncertain");
  const invoicePath = `/api/v1/invoices/${invoiceId}`;
  async function readInvoice(): Promise<InvoiceDetail> {
    const response = await page.request.get(invoicePath);
    expect(response.status()).toBe(200);
    return response.json();
  }
  await expect.poll(async () => (await readInvoice()).state_axes, { timeout: 25_000 }).toMatchObject({
    lifecycle: "active", processing_state: "succeeded", review_state: "review_required",
  });

  const initialRead = page.waitForResponse(response => response.request().method() === "GET"
    && new URL(response.url()).pathname === invoicePath);
  await page.goto(`/review/${invoiceId}`);
  const initial = await initialRead;
  expect(initial.status()).toBe(200);
  const initialDetail: InvoiceDetail = await initial.json();
  const originalRevision = initialDetail.current_revision_id;
  expect(originalRevision).toBeTruthy();
  expect(initialDetail.runs).toHaveLength(1);
  const originalRun = initialDetail.runs[0];
  expect(originalRun.state).toBe("succeeded");

  const actions = page.getByRole("region", { name: "Review actions" });
  const keys = new Set<string>();
  async function command(name: "Reject" | "Reopen" | "Reprocess", sourceETag: string | null) {
    expect(sourceETag).toMatch(/^"[^"\r\n]+"$/);
    const reason = `${name} the synthetic review invoice`;
    const path = `${invoicePath}/${name.toLowerCase()}`;
    const result = page.waitForResponse(response => response.request().method() === "POST"
      && new URL(response.url()).pathname === path);
    await actions.getByRole("button", { name, exact: true }).click();
    const dialog = page.getByRole("dialog", { name, exact: true });
    const confirm = dialog.getByRole("button", { name, exact: true });
    await expect(confirm).toBeDisabled();
    await dialog.getByRole("textbox", { name: "Reason" }).fill(reason);
    await confirm.click();
    const response = await result;
    const request = response.request();
    expect(request.postDataJSON()).toEqual({ reason });
    const headers = await request.allHeaders();
    expect(headers["if-match"]).toBe(sourceETag);
    expect(headers["x-csrf-token"]).toBeTruthy();
    expect(headers["x-idempotency-key"]).toMatch(/^[a-f0-9-]{36}$/);
    expect(keys.has(headers["x-idempotency-key"])).toBe(false);
    keys.add(headers["x-idempotency-key"]);
    await expect(dialog).toBeHidden();
    return response;
  }

  const initialETag = await initial.headerValue("etag");
  const rejected = await command("Reject", initialETag);
  expect(rejected.status()).toBe(200);
  expect(await rejected.json()).toMatchObject({
    invoice_id: invoiceId, current_revision_id: originalRevision, approved_revision_id: null,
    state_axes: { lifecycle: "rejected", review_state: "rejected" },
  });
  const rejectedETag = await rejected.headerValue("etag");
  expect(rejectedETag).not.toBe(initialETag);
  await expect(actions.getByRole("button", { name: "Approve", exact: true })).toBeDisabled();
  await expect(actions.getByRole("button", { name: "Reopen", exact: true })).toBeEnabled();

  const reopened = await command("Reopen", rejectedETag);
  expect(reopened.status()).toBe(200);
  expect(await reopened.json()).toMatchObject({
    invoice_id: invoiceId, current_revision_id: originalRevision, approved_revision_id: null,
    state_axes: { lifecycle: "active", review_state: "review_required" },
  });
  const reopenedETag = await reopened.headerValue("etag");
  expect(reopenedETag).not.toBe(rejectedETag);
  await expect(actions.getByRole("button", { name: "Reopen", exact: true })).toBeHidden();

  const accepted = await command("Reprocess", reopenedETag);
  expect(accepted.status()).toBe(202);
  const receipt: AutomationRun = await accepted.json();
  expect(receipt.invoice_id).toBe(invoiceId);
  expect(receipt.run_id).not.toBe(originalRun.run_id);
  expect(receipt.processing_intent_id).not.toBe(originalRun.processing_intent_id);
  await expect(page.getByText(`Processing request accepted. Run ${receipt.run_id}.`, { exact: true })).toBeVisible();
  await expect.poll(async () => {
    const read = await page.request.get(`/api/v1/automation-runs/${receipt.run_id}`);
    expect(read.status()).toBe(200);
    return read.json();
  }, { timeout: 25_000 }).toMatchObject({
    invoice_id: invoiceId, run_id: receipt.run_id, processing_intent_id: receipt.processing_intent_id, state: "succeeded",
  });

  const current = await readInvoice();
  expect(current).toMatchObject({ approved_revision_id: null, state_axes: { lifecycle: "active", review_state: "review_required" } });
  expect(current.current_revision_id).toBeTruthy();
  expect(current.current_revision_id).not.toBe(originalRevision);
  expect(current.runs).toHaveLength(2);
  expect(current.runs).toEqual(expect.arrayContaining([originalRun, expect.objectContaining({ run_id: receipt.run_id })]));
  const history = await page.request.get(`${invoicePath}/history`);
  expect(history.status()).toBe(200);
  const { items }: HistoryPage = await history.json();
  for (const action of ["invoice.rejected", "invoice.reopened", "invoice.reprocessed"]) {
    const matches = items.filter(item => item.action === action);
    expect(matches).toEqual([expect.objectContaining({ invoice_id: invoiceId, actor_origin: "operator" })]);
    if (action === "invoice.reprocessed") expect(matches[0].run_id).toBe(receipt.run_id);
  }
});
