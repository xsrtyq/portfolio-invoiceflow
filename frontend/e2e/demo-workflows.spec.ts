import { resolve } from "node:path";
import { readFile } from "node:fs/promises";
import { randomUUID } from "node:crypto";
import { expect, test, type Page } from "@playwright/test";
import type { InvoiceDetail, UploadReceipt } from "../src/api/generated";
import { signIn } from "./fixtures";

const columns = [
  ["Invoice ID", "invoice_id"], ["Vendor name", "vendor_name"], ["Invoice number", "invoice_number"],
  ["Invoice date", "invoice_date"], ["Due date", "due_date"], ["Currency", "currency"],
  ["Subtotal", "subtotal"], ["Tax", "tax"], ["Total", "total"], ["Approved at", "approved_at"],
];

async function upload(page: Page, fixture: "safe" | "uncertain" | "duplicate") {
  await page.getByRole("link", { name: "Invoices", exact: true }).click();
  const uploadArea = page.getByRole("region", { name: "Upload invoice", exact: true });
  const previous = uploadArea.getByRole("button", { name: "Choose another file" });
  if (await previous.isVisible()) await previous.click();
  await uploadArea.getByRole("button", { name: "Invoice document", exact: true })
    .setInputFiles(resolve("../backend/tests/fixtures/invoices", fixture + ".pdf"));
  const received = page.waitForResponse(response => response.request().method() === "POST"
    && new URL(response.url()).pathname === "/api/v1/invoices");
  await uploadArea.getByRole("button", { name: "Upload invoice", exact: true }).click();
  const response = await received;
  expect(response.status()).toBe(202);
  const receipt: UploadReceipt = await response.json();
  await expect(uploadArea.getByText(receipt.invoice_id, { exact: true })).toBeVisible();
  return receipt.invoice_id;
}

async function readInvoice(page: Page, invoiceId: string): Promise<InvoiceDetail> {
  const response = await page.request.get("/api/v1/invoices/" + invoiceId);
  expect(response.status()).toBe(200);
  return response.json();
}

test("synthetic invoices reach approval, duplicate review, synchronization and CSV export", async ({ page }) => {
  test.setTimeout(100_000);
  if (process.env.INVOICEFLOW_E2E_EMPTY_DEMO !== "1") {
    throw new Error("Set INVOICEFLOW_E2E_EMPTY_DEMO=1 only for a new disposable demo workspace");
  }
  await signIn(page);
  await page.getByRole("link", { name: "Invoices", exact: true }).click();
  await expect(page.getByText("No invoices found", { exact: true })).toBeVisible();
  for (const name of ["safe", "uncertain", "duplicate"] as const) {
    const sample = page.getByRole("link", { name: new RegExp(name + "\\.pdf") });
    await expect(sample).toHaveAttribute("download", name + ".pdf");
    const response = await page.request.get((await sample.getAttribute("href"))!);
    expect(response.ok()).toBe(true);
    expect(await response.body()).toEqual(await readFile(resolve("../backend/tests/fixtures/invoices", name + ".pdf")));
  }
  const safeId = await upload(page, "safe");
  await expect.poll(async () => (await readInvoice(page, safeId)).state_axes, { timeout: 30_000 })
    .toMatchObject({ processing_state: "succeeded", review_state: "approved_auto", external_effect_state: "not_required" });
  await page.getByRole("link", { name: "Integrations", exact: true }).click();
  await expect(page.getByText("Not configured", { exact: true })).toBeVisible();
  await page.getByRole("button", { name: "Edit Sheets configuration" }).click();
  await page.getByRole("combobox", { name: "Mode", exact: true }).selectOption("mock");
  const settingsPath = "/api/v1/integrations/sheets";
  const beforeSample = await (await page.request.get(settingsPath)).json();
  const fillSample = page.getByRole("button", { name: "Fill sample settings", exact: true });
  await fillSample.press("Enter");
  await expect(fillSample).toBeFocused();
  await expect(fillSample).toBeDisabled();
  await expect(page.getByLabel("Spreadsheet ID", { exact: true })).toHaveValue("synthetic-book");
  await expect(page.getByLabel("Worksheet ID", { exact: true })).toHaveValue("synthetic-tab");
  for (const [label, field] of columns) await expect(page.getByLabel(label + " column", { exact: true })).toHaveValue(field);
  expect(await (await page.request.get(settingsPath)).json()).toEqual(beforeSample);
  await page.getByRole("button", { name: "Save configuration", exact: true }).click();
  await expect(page.getByText("Mock/Demo", { exact: true })).toBeVisible();

  await page.goto("/invoices/" + safeId);
  await expect(page.getByText("Ready to synchronize", { exact: true })).toBeVisible();
  const synchronized = page.waitForResponse(response => response.request().method() === "POST"
    && new URL(response.url()).pathname === "/api/v1/invoices/" + safeId + "/synchronize");
  await page.getByRole("button", { name: "Synchronize", exact: true }).click();
  expect((await synchronized).status()).toBe(202);

  await expect.poll(async () => (await readInvoice(page, safeId)).state_axes, { timeout: 30_000 })
    .toMatchObject({ processing_state: "succeeded", review_state: "approved_auto", external_effect_state: "succeeded" });
  const safe = await readInvoice(page, safeId);
  const configPath = "/api/v1/integrations/sheets";
  const current = await (await page.request.get(configPath)).json();
  const session = await (await page.request.get("/api/v1/session")).json();
  const auth = () => ({
    origin: new URL(page.url()).origin, "x-csrf-token": session.csrf_token, "x-idempotency-key": randomUUID(),
  });
  const rejectedLive = await page.request.put(configPath, { headers: auth(), data: {
    base_version: current.version, mode: "live", enabled: true,
    target: current.target, column_mapping: current.column_mapping,
  } });
  const rejectedVerify = await page.request.post(configPath + "/verify", { headers: auth(), data: {
    configuration_version: current.version,
  } });
  for (const rejected of [rejectedLive, rejectedVerify]) {
    expect(rejected.status()).toBe(409);
    expect(await rejected.json()).toMatchObject({ code: "LIVE_SHEETS_UNAVAILABLE" });
  }
  expect(await (await page.request.get(configPath)).json()).toEqual(current);
  const afterRejections = await readInvoice(page, safeId);
  expect(afterRejections.approved_revision_id).toBe(safe.approved_revision_id);
  expect(afterRejections.external_effects).toEqual(safe.external_effects);
  expect(safe.external_effects).toHaveLength(1);
  expect(safe.external_effects[0]).toMatchObject({
    state: "succeeded",
    attempts: [expect.objectContaining({ attempt_no: 1, state: "ambiguous", failure_category: "AMBIGUOUS" })],
  });
  expect(safe.external_effects[0].attempts).toHaveLength(1);
  await page.goto("/invoices/" + safeId);
  await expect(page.getByText("approved auto", { exact: true })).toBeVisible();
  const autoApproval = page.getByRole("region", { name: "Invoice history", exact: true })
    .getByRole("listitem").filter({ hasText: "Invoice auto approved" });
  await expect(autoApproval.getByText("complete deterministic fake evidence with no blocking finding", { exact: true }))
    .toBeVisible();
  const processingRun = page.getByRole("region", { name: "Processing runs", exact: true });
  await expect(processingRun.getByRole("link", { name: "Inspect processing run" }))
    .toHaveAttribute("href", "/runs?invoice=" + safeId + "&run=" + safe.runs[0].run_id);
  await page.getByRole("link", { name: "Dashboard", exact: true }).click();
  const recentActivity = page.getByRole("region", { name: "Recent activity" });
  const effectUrl = "/runs?invoice=" + safeId + "&effect=" + safe.external_effects[0].effect_id;
  await recentActivity.locator(`a[href="${effectUrl}"]`).first().click();
  await expect(page.getByRole("region", { name: "Selected operation" }).getByText(safe.external_effects[0].effect_id, { exact: true })).toBeVisible();

  const uncertainId = await upload(page, "uncertain");
  await expect.poll(async () => (await readInvoice(page, uncertainId)).state_axes.review_state, { timeout: 20_000 })
    .toBe("review_required");
  const before = (await readInvoice(page, uncertainId)).current_revision_id;
  expect(before).toBeTruthy();
  await page.goto("/review/" + uncertainId);
  await expect(page.getByRole("heading", { name: "Review invoice" })).toBeVisible();
  await page.getByLabel("Subtotal", { exact: true }).fill("85.00");
  await page.getByLabel("Tax", { exact: true }).fill("0.00");
  const revisionPath = "/api/v1/invoices/" + uncertainId + "/revision";
  const firstEdit = page.waitForRequest(request => request.method() === "PATCH"
    && new URL(request.url()).pathname === revisionPath);
  await page.getByRole("button", { name: "Save revision", exact: true }).click();
  const originatingEdit = await firstEdit;
  await expect(page.getByText("Server confirmed the review request.")).toBeVisible();
  const revision = (await readInvoice(page, uncertainId)).current_revision_id;
  expect(revision).toBeTruthy();
  expect(revision).not.toBe(before);
  const original = await originatingEdit.allHeaders();
  expect(original["if-match"]).toBeTruthy();
  expect(original["x-csrf-token"]).toBeTruthy();
  const sendStale = {
    "origin": new URL(page.url()).origin,
    "if-match": original["if-match"],
    "x-csrf-token": original["x-csrf-token"],
  };
  const staleEdit = await page.request.patch(revisionPath, {
    headers: { ...sendStale, "x-idempotency-key": randomUUID() },
    data: originatingEdit.postDataJSON(),
  });
  expect(staleEdit.status()).toBe(412);
  expect((await staleEdit.json()).code).toBe("REVISION_CONFLICT");
  const staleApproval = await page.request.post("/api/v1/invoices/" + uncertainId + "/approve", {
    headers: { ...sendStale, "x-idempotency-key": randomUUID() },
    data: { revision_id: before },
  });
  expect(staleApproval.status()).toBe(412);
  const guarded = await readInvoice(page, uncertainId);
  expect(guarded.current_revision_id).toBe(revision);
  expect(guarded.approved_revision_id).toBeNull();
  const actions = page.getByRole("region", { name: "Review actions" });
  await actions.getByRole("button", { name: "Approve", exact: true }).click();
  await page.getByRole("dialog", { name: "Approve", exact: true })
    .getByRole("button", { name: "Approve", exact: true }).click();
  await expect.poll(async () => (await readInvoice(page, uncertainId)), { timeout: 20_000 })
    .toMatchObject({ approved_revision_id: revision, completed: true,
      state_axes: { review_state: "approved_manual", external_effect_state: "succeeded" } });

  await page.goto("/invoices/" + uncertainId);
  const history = page.getByRole("region", { name: "Invoice history", exact: true });
  await expect(history.getByText("Invoice revision edited", { exact: true })).toBeVisible();
  await expect(history.getByText("Invoice approved", { exact: true })).toBeVisible();

  const duplicateId = await upload(page, "duplicate");
  await expect.poll(async () => (await readInvoice(page, duplicateId)).findings, { timeout: 20_000 })
    .toEqual(expect.arrayContaining([expect.objectContaining({ finding_type: "possible_duplicate", disposition: "unresolved" })]));
  await page.goto("/review/" + duplicateId);
  await expect(actions.getByRole("button", { name: "Approve", exact: true })).toBeDisabled();
  const distinctLabel = "Mark as different invoice";
  await actions.getByRole("button", { name: distinctLabel, exact: true }).click();
  const distinct = page.getByRole("dialog", { name: distinctLabel, exact: true });
  await distinct.getByRole("textbox", { name: "Reason" }).fill("Different purchase in the synthetic workspace");
  await distinct.getByRole("button", { name: distinctLabel, exact: true }).click();
  await expect(actions.getByRole("button", { name: "Approve", exact: true })).toBeEnabled();
  await expect(actions.getByRole("button", { name: distinctLabel, exact: true })).toHaveCount(0);
  const distinctRevision = await readInvoice(page, duplicateId);
  expect(distinctRevision.findings).toEqual(expect.arrayContaining([
    expect.objectContaining({ finding_type: "possible_duplicate", disposition: "marked_distinct", blocking: false }),
  ]));
  const queueReply = await page.request.get("/api/v1/review-queue?finding_type=possible_duplicate");
  expect(queueReply.status()).toBe(200);
  expect((await queueReply.json()).items).not.toEqual(expect.arrayContaining([
    expect.objectContaining({ invoice_id: duplicateId }),
  ]));

  const dueDate = distinctRevision.current_revision?.fields.due_date;
  expect(dueDate).toBeTruthy();
  const revisedDate = new Date(dueDate + "T00:00:00Z");
  revisedDate.setUTCDate(revisedDate.getUTCDate() + 1);
  await page.getByLabel("Due date", { exact: true }).fill(revisedDate.toISOString().slice(0, 10));
  await page.getByRole("button", { name: "Save revision", exact: true }).click();
  await expect(actions.getByRole("button", { name: "Confirm duplicate", exact: true })).toBeEnabled();
  await expect(actions.getByRole("button", { name: "Approve", exact: true })).toBeDisabled();
  expect((await readInvoice(page, duplicateId)).current_revision_id).not.toBe(distinctRevision.current_revision_id);

  await actions.getByRole("button", { name: "Confirm duplicate", exact: true }).click();
  await page.getByRole("dialog", { name: "Confirm duplicate", exact: true })
    .getByRole("button", { name: "Confirm duplicate", exact: true }).click();
  await expect.poll(async () => (await readInvoice(page, duplicateId)).state_axes, { timeout: 10_000 })
    .toMatchObject({ review_state: "duplicate_confirmed", external_effect_state: "not_required" });
  expect((await readInvoice(page, duplicateId)).findings).toEqual(expect.arrayContaining([
    expect.objectContaining({ finding_type: "possible_duplicate", disposition: "duplicate_confirmed" }),
  ]));
  await expect(actions.getByRole("button", { name: "Approve", exact: true })).toBeDisabled();
  await page.getByRole("link", { name: "Dashboard", exact: true }).click();
  await expect(page.getByText("Invoice duplicate resolved", { exact: true }).first()).toBeVisible();

  await page.getByRole("link", { name: "Integrations", exact: true }).click();
  const csvPanel = page.getByRole("region", { name: "CSV snapshots" });
  await csvPanel.getByRole("button", { name: "Create CSV snapshot" }).click();
  const downloadButton = csvPanel.getByRole("button", { name: "Download CSV", exact: true });
  await expect(downloadButton).toBeEnabled();
  const pendingDownload = page.waitForEvent("download");
  await downloadButton.click();
  const download = await pendingDownload;
  expect(download.suggestedFilename()).toBe("invoiceflow-snapshot.csv");
  const [header, ...rows] = (await readFile(await download.path(), "utf8")).trimEnd().split(/\r?\n/);
  expect(header).toBe("\uFEFFinvoice_id,vendor_name,invoice_number,invoice_date,due_date,currency,subtotal,tax,total,approved_at");
  const exportedIds = rows.map(row => row.split(",", 1)[0]).sort();
  expect(exportedIds).toEqual([safeId, uncertainId].sort());
});

test("a preflight-valid non-sample reports the Portfolio Edition limit", async ({ page }) => {
  await signIn(page);
  const session = await (await page.request.get("/api/v1/session")).json();
  const png = await page.evaluate(() => {
    const canvas = document.createElement("canvas");
    canvas.width = canvas.height = 96;
    const ctx = canvas.getContext("2d")!;
    ctx.fillStyle = "#626a91";
    ctx.fillRect(0, 0, 96, 96);
    return canvas.toDataURL("image/png").split(",")[1];
  });
  const accepted = await page.request.post("/api/v1/invoices", {
    headers: { origin: new URL(page.url()).origin, "x-csrf-token": session.csrf_token, "x-idempotency-key": randomUUID() },
    multipart: { document: { name: "synthetic-non-sample.png", mimeType: "image/png", buffer: Buffer.from(png, "base64") } },
  });
  expect(accepted.status()).toBe(202);
  const receipt: UploadReceipt = await accepted.json();
  await expect.poll(async () => (await readInvoice(page, receipt.invoice_id)).state_axes.processing_state, {
    timeout: 25_000,
  }).toBe("failed_permanent");
  await page.goto("/runs?invoice=" + receipt.invoice_id + "&run=" + receipt.run_id);
  await expect(page.getByText(/This demo only processes the three sample PDFs/)).toBeVisible();
  await expect(page.getByText("DEMO_SAMPLE_REQUIRED", { exact: true }).first()).toBeVisible();
  await expect(page.getByRole("button", { name: "Retry processing", exact: true })).toHaveCount(0);
});
