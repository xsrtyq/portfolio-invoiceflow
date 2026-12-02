import { expect, test, type APIResponse, type Page } from "@playwright/test";
import type { EditRevisionRequest, ExternalEffect, InvoiceDetail, ReconcileRequest, SheetsConfiguration, SheetsVerification } from "../src/api/generated";
import { openSafeInvoice, signIn } from "./fixtures";

async function readSyntheticDemoInvoice(page: Page) {
  await openSafeInvoice(page);
  const path = `/api/v1${new URL(page.url()).pathname}`;
  const response = await page.request.get(path);
  expect(response.status()).toBe(200);
  const detail: InvoiceDetail = await response.json();
  return { detail, path };
}

test("the first invoice list read is loading before it can claim an empty workspace", async ({ page }) => {
  await signIn(page);
  let releaseRead!: () => void;
  const permitRead = new Promise<void>(resolve => { releaseRead = resolve; });
  await page.route(url => url.pathname === "/api/v1/invoices", async route => {
    await permitRead;
    await route.continue();
  });

  await page.getByRole("link", { name: "Invoices", exact: true }).click();
  const invoices = page.getByRole("region", { name: "Invoices", exact: true });
  try {
    await expect(invoices.getByRole("status")).toHaveText("Loading invoices…");
    await expect(invoices.locator(".loading-state-skeleton")).toBeVisible();
    await expect(invoices.getByRole("heading", { name: "No invoices found" })).toBeHidden();
  } finally {
    releaseRead();
  }
  await expect(invoices.getByRole("article").first()).toBeVisible();
});

test("invoice filters reserve a loading placeholder before the empty result", async ({ page }) => {
  await page.emulateMedia({ reducedMotion: "reduce" });
  await signIn(page);
  await page.getByRole("link", { name: "Invoices", exact: true }).click();
  const invoices = page.getByRole("region", { name: "Invoices", exact: true });
  const rows = invoices.getByRole("article");
  await expect(rows.first()).toBeVisible();

  const query = "invoiceflow-e2e-no-matching-invoice";
  let releaseRead!: () => void;
  const allowResponse = new Promise<void>(resolve => { releaseRead = resolve; });
  await page.route(url => url.pathname === "/api/v1/invoices" && url.searchParams.get("q") === query, async route => {
    await allowResponse;
    await route.continue();
  });

  const loading = invoices.getByRole("status");
  const skeleton = loading.locator(".loading-state-skeleton");
  const empty = page.getByRole("heading", { name: "No invoices found" });
  try {
    await page.getByRole("searchbox", { name: "Search invoices" }).fill(query);
    await page.getByRole("button", { name: "Apply filters" }).click();
    await expect(loading).toHaveCount(1);
    await expect(loading).toHaveText("Loading invoices…");
    await expect(skeleton).toBeVisible();
    expect((await skeleton.boundingBox())?.height).toBeGreaterThan(32);
    await expect(empty).toBeHidden();
    await expect(rows).toHaveCount(0);
  } finally {
    releaseRead();
  }
  await expect(empty).toBeVisible();
  await expect(page.getByText("No invoices match these filters on this page.")).toBeVisible();
  await expect(loading).toBeHidden();
  await expect(page.getByRole("link", { name: "Upload an invoice" })).toBeVisible();
});

test("a stale revision keeps the draft separate from the refreshed invoice until explicit selection", async ({ page }) => {
  await signIn(page);
  const { detail, path: invoicePath } = await readSyntheticDemoInvoice(page);
  const revision = detail.current_revision;
  if (!revision) throw new Error("The existing synthetic invoice must have a current revision");

  // Use the existing synthetic invoice identity with an intercepted, editable review projection.
  const before: InvoiceDetail = {
    ...detail, approved_revision_id: null, completed: false, findings: [], external_effects: [],
    state_axes: { ...detail.state_axes, review_state: "review_required", external_effect_state: "not_required" },
    action_eligibility: { ...detail.action_eligibility, edit: { allowed: true, reason_code: null } },
  };
  const beforeETag = '"synthetic-review-before"';
  const currentETag = '"synthetic-review-current"';
  const currentRevision = "4fb646b5-0379-4b40-91d5-54878a37177c";
  const currentVendor = "Synthetic vendor from the current revision";
  const after: InvoiceDetail = {
    ...before, current_revision_id: currentRevision, state_version: before.state_version + 1, vendor_name: currentVendor,
    current_revision: {
      ...revision, revision_id: currentRevision, origin: "human", run_id: null,
      supersedes_revision_id: revision.revision_id, fields: { ...revision.fields, vendor_name: currentVendor },
    },
  };
  const edits: Array<{ validator: string | undefined; body: EditRevisionRequest }> = [];
  await page.route(url => url.pathname === invoicePath, async route => {
    if (route.request().method() !== "GET") return route.abort();
    return route.fulfill({ headers: { etag: edits.length ? currentETag : beforeETag }, json: edits.length ? after : before });
  });
  await page.route(url => url.pathname === `${invoicePath}/revision`, async route => {
    const request = route.request();
    expect(request.method()).toBe("PATCH");
    edits.push({ validator: request.headers()["if-match"], body: request.postDataJSON() });
    return route.fulfill({ status: 412, json: {
      code: "REVISION_CONFLICT", message: "The revision changed.", field_errors: [], current_etag: currentETag,
    } });
  });

  await page.goto(`/review/${detail.invoice_id}`);
  const vendor = page.getByLabel("Vendor name", { exact: true });
  const number = page.getByLabel("Invoice number", { exact: true });
  await expect(vendor).toHaveValue(revision.fields.vendor_name ?? "");
  await vendor.fill("My pending vendor edit");
  await number.fill("MY-UNSAVED-NUMBER");
  const save = page.getByRole("button", { name: "Save revision", exact: true });
  await save.click();

  const conflict = page.getByRole("region", { name: "The invoice changed" });
  await expect(conflict.getByRole("heading")).toBeFocused();
  await expect(conflict.getByText(currentVendor, { exact: true })).toBeVisible();
  await expect(conflict.getByText("My pending vendor edit", { exact: true })).toBeVisible();
  await expect(conflict.getByText("MY-UNSAVED-NUMBER", { exact: true })).toBeVisible();
  await expect(vendor).toHaveValue(currentVendor);
  await expect(save).toBeDisabled();
  const reapply = conflict.getByRole("button", { name: "Reapply my edits" });
  await expect(reapply).toBeDisabled();
  await conflict.getByRole("checkbox", { name: "Reapply Vendor name" }).check();
  await reapply.click();

  await expect(vendor).toHaveValue("My pending vendor edit");
  await expect(number).toHaveValue(revision.fields.invoice_number ?? "");
  await expect(save).toBeEnabled();
  expect(edits).toEqual([{ validator: beforeETag, body: expect.objectContaining({
    base_revision_id: revision.revision_id,
    fields: expect.objectContaining({ vendor_name: "My pending vendor edit", invoice_number: "MY-UNSAVED-NUMBER" }),
  }) }]);
});

test("a stale decision closes its dialog and requires review before a new command", async ({ page }) => {
  await signIn(page);
  const { detail, path: invoicePath } = await readSyntheticDemoInvoice(page);
  const eligible: InvoiceDetail = {
    ...detail, approved_revision_id: null, completed: false, external_effects: [], findings: [],
    state_axes: { ...detail.state_axes, review_state: "review_required", external_effect_state: "not_required" },
    action_eligibility: { ...detail.action_eligibility, approve: { allowed: true, reason_code: null } },
  };
  const before = '"synthetic-decision-before"';
  const after = '"synthetic-decision-after"';
  const sent: Array<string | undefined> = [];
  let refreshed = false;
  await page.route(url => url.pathname === invoicePath, route => {
    if (route.request().method() !== "GET") return route.abort();
    refreshed ||= sent.length > 0;
    return route.fulfill({
      headers: { etag: refreshed ? after : before },
      json: { ...eligible, state_version: eligible.state_version + Number(refreshed) },
    });
  });
  await page.route(url => url.pathname === `${invoicePath}/approve`, route => {
    sent.push(route.request().headers()["if-match"]);
    return route.fulfill({ status: 409, json: {
      code: "STATE_CONFLICT", message: "The invoice state changed.", field_errors: [], current_etag: after,
    } });
  });

  await page.goto(`/review/${detail.invoice_id}`);
  const approve = page.getByRole("region", { name: "Review actions" }).getByRole("button", { name: "Approve", exact: true });
  await approve.press("Enter");
  const dialog = page.getByRole("dialog", { name: "Approve", exact: true });
  await dialog.getByRole("button", { name: "Approve", exact: true }).press("Enter");
  await expect(dialog).toBeHidden();
  const conflict = page.getByRole("region", { name: "The invoice changed" });
  await expect(conflict.getByRole("heading")).toBeFocused();
  await expect(conflict.getByText("Review the current findings before making a new decision.")).toBeVisible();
  await expect(approve).toBeDisabled();
  await conflict.getByRole("button", { name: "I reviewed the current findings" }).press("Enter");
  await expect(approve).toBeEnabled();
  await expect(conflict).toBeHidden();
  expect(refreshed).toBe(true);
  expect(sent).toEqual([before]);
});

test("reauthenticating after a rejected approval requires an explicit new decision", async ({ page, context }) => {
  await signIn(page);
  const { detail, path: invoicePath } = await readSyntheticDemoInvoice(page);
  const reviewDetail: InvoiceDetail = {
    ...detail, approved_revision_id: null, completed: false, findings: [], external_effects: [],
    state_axes: { ...detail.state_axes, review_state: "review_required", external_effect_state: "not_required" },
    action_eligibility: { ...detail.action_eligibility, approve: { allowed: true, reason_code: null } },
  };
  let rejected: APIResponse;
  let approvalRequests = 0;
  await page.route(url => url.pathname === invoicePath, route => route.fulfill({
    headers: { etag: '"synthetic-approval-context"' }, json: reviewDetail,
  }));
  await page.route(url => url.pathname === `${invoicePath}/approve`, route => {
    approvalRequests += 1;
    return route.fulfill({ response: rejected });
  });

  await page.goto(`/review/${detail.invoice_id}`);
  const approve = page.getByRole("region", { name: "Review actions" }).getByRole("button", { name: "Approve", exact: true });
  await approve.press("Enter");
  const dialog = page.getByRole("dialog", { name: "Approve", exact: true });
  await context.clearCookies({ name: /^(?:invoiceflow_dev_session|__Host-invoiceflow_session)$/ });
  rejected = await page.request.get(invoicePath);
  expect(rejected.status()).toBe(401);
  expect(await rejected.json()).toMatchObject({ code: "SESSION_REQUIRED" });
  await dialog.getByRole("button", { name: "Approve", exact: true }).press("Enter");
  await expect(page.getByRole("heading", { name: "Sign in", exact: true })).toBeVisible();
  await expect(page.getByLabel("Password", { exact: true })).toHaveValue("");

  await page.getByLabel("Operator identifier").fill(process.env.INVOICEFLOW_DEMO_OPERATOR ?? "demo");
  await page.getByLabel("Password", { exact: true }).fill(process.env.INVOICEFLOW_DEMO_OPERATOR_PASSWORD!);
  await page.getByRole("button", { name: "Sign in", exact: true }).press("Enter");
  await expect(page).toHaveURL(new RegExp(`/review/${detail.invoice_id}$`));
  await expect(approve).toBeEnabled();
  await expect(dialog).toBeHidden();
  await expect(page.getByRole("button", { name: "Retry same request" })).toBeHidden();
  expect(approvalRequests).toBe(1);
});

test("Sheets verification shows accepted work as pending and polls for a safe worker failure", async ({ page }) => {
  await signIn(page);
  const verification: SheetsVerification = {
    state: "live_verification_pending", verification_id: null,
    evidence_scopes_completed: [], credentialed_checks: [], deterministic_fault_checks: [],
  };
  const configuration: SheetsConfiguration = {
    configuration_id: "a51f1d0c-1724-4eba-8595-c165ed18055e", version: 4, mode: "live", enabled: true,
    target: { spreadsheet_id: "synthetic-book", worksheet_id: "synthetic-tab" },
    column_mapping: {
      invoice_id: "A", vendor_name: "B", invoice_number: "C", invoice_date: "D", due_date: "E",
      currency: "F", subtotal: "G", tax: "H", total: "I", approved_at: "J",
    },
    verification,
  };
  const receipt = { ...verification, verification_id: "0f462d8a-8671-4254-9564-b92e252b50b5" };
  const requestId = "9d75ff0e-cd63-4a55-9d23-483c3308c4a3";
  const requests: unknown[] = [];
  let reportFailure = false;
  await page.route("**/api/v1/integrations/sheets", async route => {
    if (route.request().method() !== "GET") return route.abort();
    return route.fulfill({ json: reportFailure ? {
      ...configuration, verification: { ...receipt, state: "failed", failure_category: "PERMISSION", request_id: requestId },
    } : configuration });
  });
  await page.route("**/api/v1/integrations/sheets/verify", async route => {
    const request = route.request();
    expect(request.method()).toBe("POST");
    requests.push(request.postDataJSON());
    return route.fulfill({ status: 202, json: receipt });
  });

  await page.getByRole("link", { name: "Integrations", exact: true }).click();
  const sheets = page.getByRole("region", { name: "Google Sheets", exact: true });
  const verify = sheets.getByRole("button", { name: "Verify live configuration" });
  const verified = sheets.getByText("Verified", { exact: true });
  await verify.click();
  await expect(sheets.getByRole("status")).toHaveText("Live verification requested.");
  await expect(sheets.getByText("Live verification pending", { exact: true })).toBeVisible();
  await expect(sheets.getByText(receipt.verification_id, { exact: true })).toBeVisible();
  await expect(verified).toBeHidden();
  await expect(verify).toBeHidden();
  await expect(sheets.getByRole("alert")).toHaveCount(0);

  reportFailure = true;
  const failure = sheets.getByRole("alert");
  await expect(failure.getByRole("heading", { name: "Live verification failed" })).toBeVisible({ timeout: 8_000 });
  await expect(failure.getByText("PERMISSION", { exact: true })).toBeVisible();
  await expect(failure.getByText(requestId, { exact: true })).toBeVisible();
  await expect(verified).toBeHidden();
  expect(requests).toEqual([{ configuration_version: configuration.version }]);
});

async function checkSheetsRecovery(page: Page) {
  await signIn(page);
  const { detail, path: invoicePath } = await readSyntheticDemoInvoice(page);
  const [demoEffect] = detail.external_effects;
  if (!demoEffect) throw new Error("The existing synthetic invoice must have a recorded mock Sheets effect");

  const eligible = { allowed: true, reason_code: null };
  const blocked = { allowed: false, reason_code: "state_not_eligible" };
  let effect: ExternalEffect = {
    ...demoEffect, state: "retry_wait", last_failure_category: "RATE_LIMIT", active_reconciliation_intent: null,
    retry_eligible: { allowed: false, reason_code: "same_row_remote_risk" },
    reconcile_eligible: blocked, conflict_recheck_eligible: blocked,
  };
  const effectPath = `${invoicePath}/effects/${effect.effect_id}`;
  const requests: Array<{ path: string; body: ReconcileRequest }> = [];
  await page.route(url => url.pathname === invoicePath || url.pathname.startsWith(`${invoicePath}/`), async route => {
    const request = route.request();
    const { pathname } = new URL(request.url());
    if (request.method() === "GET") {
      if (pathname === effectPath) return route.fulfill({ json: effect });
      if (pathname === invoicePath) return route.fulfill({ headers: { etag: '"synthetic-effect-context"' }, json: {
        ...detail, completed: false, external_effects: [effect],
        state_axes: { ...detail.state_axes, external_effect_state: effect.state },
      } });
      return route.fallback();
    }
    requests.push({ path: pathname, body: request.postDataJSON() });
    if (request.method() !== "POST" || pathname !== `${effectPath}/reconcile`) return route.abort();
    effect = { ...effect, state: "reconciling", active_reconciliation_intent: request.postDataJSON().intent,
      reconcile_eligible: blocked, conflict_recheck_eligible: blocked };
    return route.fulfill({ status: 202, json: effect });
  });

  await page.goto(`/runs?invoice=${detail.invoice_id}&effect=${effect.effect_id}`);
  const selected = page.getByRole("region", { name: "Selected operation" });
  const reconcile = selected.getByRole("button", { name: "Reconcile read-only" });
  const recheck = selected.getByRole("button", { name: "Recheck / Resolve Conflict" });
  const retry = selected.getByRole("button", { name: "Retry Sheets effect" });
  const inProgress = selected.getByText(/read-only recovery is in progress/i);
  const showConflict = () => {
    effect = { ...effect, state: "conflict", last_failure_category: "REMOTE_CONFLICT",
      active_reconciliation_intent: null, conflict_recheck_eligible: eligible };
  };

  await expect(selected.getByText(/retry is blocked while another effect for this Sheets row has unresolved remote risk/i)).toBeVisible();
  await expect(retry).toBeHidden();
  expect(requests).toEqual([]);
  effect = { ...effect, state: "ambiguous", last_failure_category: "AMBIGUOUS", retry_eligible: blocked, reconcile_eligible: eligible };
  await selected.getByRole("button", { name: "Refresh detail" }).click();
  await expect(reconcile).toBeEnabled();
  await expect(recheck).toBeHidden();
  await expect(retry).toBeHidden();
  await expect(selected.getByText("approved auto", { exact: true })).toBeVisible();
  await reconcile.press("Enter");
  const reconciliation = page.getByRole("dialog", { name: "Reconcile read-only" });
  await expect(reconciliation.getByText(/read-only lookup/i)).toBeVisible();
  const confirmReconciliation = reconciliation.getByRole("button", { name: "Confirm recovery" });
  await expect(confirmReconciliation).toBeDisabled();
  const reconciliationReason = reconciliation.getByRole("textbox", { name: "Reason" });
  await expect(reconciliationReason).toBeFocused();
  await reconciliationReason.press("Escape");
  await expect(reconciliation).toBeHidden();
  await expect(reconcile).toBeFocused();
  await reconcile.press("Enter");
  await reconciliationReason.fill("Inspect the unknown synthetic result");
  await confirmReconciliation.press("Enter");
  await expect(inProgress).toBeVisible();
  await expect(selected.getByRole("heading", { name: "Selected operation" })).toBeFocused();

  showConflict();
  await expect(recheck).toBeEnabled({ timeout: 8_000 });
  await expect(reconcile).toBeHidden();
  await expect(retry).toBeHidden();
  expect(requests).toHaveLength(1);
  await recheck.press("Enter");
  const conflict = page.getByRole("dialog", { name: "Recheck / Resolve Conflict" });
  await expect(conflict.getByText(/exactly one read-only lookup.*no sheet write/i)).toBeVisible();
  const recheckReason = conflict.getByRole("textbox", { name: "Reason" });
  await expect(recheckReason).toBeFocused();
  await recheckReason.fill("Recheck the corrected synthetic row");
  await conflict.getByRole("button", { name: "Confirm recovery" }).press("Enter");
  await expect(inProgress).toBeVisible();
  await expect(selected.getByRole("heading", { name: "Selected operation" })).toBeFocused();

  showConflict();
  await expect(recheck).toBeEnabled({ timeout: 8_000 });
  await expect(reconcile).toBeHidden();
  await expect(retry).toBeHidden();
  await expect(selected.getByText("approved auto", { exact: true })).toBeVisible();
  expect(requests).toEqual([
    { path: `${effectPath}/reconcile`, body: { intent: "ambiguous_reconcile", reason: "Inspect the unknown synthetic result" } },
    { path: `${effectPath}/reconcile`, body: { intent: "conflict_recheck", reason: "Recheck the corrected synthetic row" } },
  ]);
}

test("ambiguous Sheets recovery and Human conflict recheck use distinct read-only intents", ({ page }) => checkSheetsRecovery(page));

test("the same read-only Sheets recovery is keyboard accessible at a narrow width", async ({ page }) => {
  await page.setViewportSize({ width: 390, height: 844 });
  await checkSheetsRecovery(page);
  expect(await page.evaluate(() => document.documentElement.scrollWidth)).toBeLessThanOrEqual(390);
});

test("unknown deletion acknowledgement conceals source data and retries the identical request", async ({ page }) => {
  await signIn(page);
  await openSafeInvoice(page);
  const requests: Array<{ key: string | undefined; etag: string | undefined; body: string | null }> = [];
  await page.route("**/api/v1/invoices/*", async route => {
    const request = route.request();
    if (request.method() !== "DELETE") return route.fallback();
    const headers = request.headers();
    requests.push({ key: headers["x-idempotency-key"], etag: headers["if-match"], body: request.postData() });
    return route.fulfill({
      status: 503, contentType: "application/json",
      body: JSON.stringify({ code: "DATABASE_UNAVAILABLE", message: "Unavailable", field_errors: [] }),
    });
  });
  await page.getByRole("button", { name: "Delete invoice", exact: true }).click();
  await page.getByRole("checkbox", { name: /I confirm deletion/ }).check();
  await page.getByRole("button", { name: "Confirm deletion" }).click();
  await expect(page.getByText(/deletion acknowledgement is unknown/i)).toBeVisible();
  await expect(page.getByRole("tab", { name: "Source" })).toHaveCount(0);
  await page.getByRole("button", { name: "Check deletion status" }).click();
  await expect.poll(() => requests.length).toBe(2);
  expect(requests[0].key).toBeTruthy();
  expect(requests[0].etag).toBeTruthy();
  expect(requests[1]).toEqual(requests[0]);
});
