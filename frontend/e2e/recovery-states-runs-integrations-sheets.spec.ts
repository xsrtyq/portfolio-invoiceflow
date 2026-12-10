import { expect, test, type Page } from "@playwright/test";
import type { ExternalEffect, ReconcileRequest, SheetsConfiguration, UpdateSheetsConfigurationRequest } from "../src/api/generated";
import { readSyntheticDemoInvoice, signIn } from "./fixtures";

test("Legacy live Sheets displays historical evidence and only offers mock or disabled", async ({ page }) => {
  await signIn(page);
  const requestId = "9d75ff0e-cd63-4a55-9d23-483c3308c4a3";
  const configuration: SheetsConfiguration = {
    configuration_id: "a51f1d0c-1724-4eba-8595-c165ed18055e", version: 4, mode: "live", enabled: true,
    target: { spreadsheet_id: "synthetic-book", worksheet_id: "synthetic-tab" },
    column_mapping: {
      invoice_id: "A", vendor_name: "B", invoice_number: "C", invoice_date: "D", due_date: "E",
      currency: "F", subtotal: "G", tax: "H", total: "I", approved_at: "J",
    },
    verification: {
      state: "failed", verification_id: "0f462d8a-8671-4254-9564-b92e252b50b5",
      evidence_scopes_completed: [], credentialed_checks: [], deterministic_fault_checks: [],
      failure_category: "PERMISSION", request_id: requestId,
    },
  };
  await page.route("**/api/v1/integrations/sheets", async route => route.fulfill({ json: configuration }));
  await page.getByRole("link", { name: "Integrations", exact: true }).click();
  const sheets = page.getByRole("region", { name: "Google Sheets", exact: true });
  await expect(sheets.getByText("Legacy live configuration", { exact: true })).toBeVisible();
  await expect(sheets.getByRole("alert").getByText(requestId, { exact: true })).toBeVisible();
  await expect(sheets.getByRole("button", { name: "Verify live configuration" })).toHaveCount(0);
  await sheets.getByRole("button", { name: "Edit Sheets configuration" }).click();
  const mode = sheets.getByRole("combobox", { name: "Mode" });
  await expect(mode).toHaveValue("disabled");
  await expect(mode.locator("option")).toHaveText(["Disabled", "Mock"]);
  await expect(mode.getByRole("option").filter({ hasText: "Live" })).toHaveCount(0);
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
  effect = { ...effect, retry_eligible: eligible };
  await selected.getByRole("button", { name: "Refresh detail" }).click();
  await expect(retry).toBeEnabled();
  await expect(reconcile).toBeHidden();
  await expect(recheck).toBeHidden();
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

// The old claimed write and configuration change are controlled projections.
// Keep the shared demo configuration and completed mock effect untouched.
test("disabling Sheets leaves an older claimed write visible with its original version and risk", async ({ page }) => {
  await signIn(page);
  const { detail, path: invoicePath } = await readSyntheticDemoInvoice(page);
  const [recorded] = detail.external_effects;
  if (!recorded) throw new Error("The demo must have a recorded mock Sheets effect");
  const configurationPath = "/api/v1/integrations/sheets";
  const response = await page.request.get(configurationPath);
  expect(response.status()).toBe(200);
  let configuration: SheetsConfiguration = await response.json();
  expect(configuration.version).toBe(recorded.configuration_version);
  const configurationChanges: UpdateSheetsConfigurationRequest[] = [];
  const unexpectedWrites: string[] = [];
  await page.route(url => url.pathname === configurationPath, async route => {
    const request = route.request();
    if (request.method() === "PUT") {
      configurationChanges.push(request.postDataJSON());
      configuration = { ...configuration, version: configuration.version + 1, mode: "disabled", enabled: false,
        target: null, column_mapping: null, verification: { ...configuration.verification, state: "not_applicable" } };
    } else if (request.method() !== "GET") {
      unexpectedWrites.push(`${request.method()} ${configurationPath}`);
      return route.abort();
    }
    return route.fulfill({ json: configuration });
  });
  const noAction = { allowed: false, reason_code: "state_not_eligible" };
  const effectPath = `${invoicePath}/effects/${recorded.effect_id}`;
  const selectedEffect = (): ExternalEffect => ({
    ...recorded, configuration_status: configuration.enabled ? "current_enabled" : "superseded",
    state: "claimed", last_failure_category: null, attempts: [],
    retry_eligible: noAction, reconcile_eligible: noAction, conflict_recheck_eligible: noAction,
  });
  await page.route(url => url.pathname === invoicePath || url.pathname.startsWith(`${invoicePath}/`), async route => {
    const request = route.request();
    const path = new URL(request.url()).pathname;
    if (request.method() !== "GET") {
      unexpectedWrites.push(`${request.method()} ${path}`);
      return route.abort();
    }
    if (path === effectPath) return route.fulfill({ json: selectedEffect() });
    if (path === invoicePath) return route.fulfill({ headers: { etag: '"synthetic-claimed-context"' }, json: {
      ...detail, completed: false, external_effects: [selectedEffect()],
      state_axes: { ...detail.state_axes, external_effect_state: "claimed" },
    } });
    return route.fallback();
  });

  await page.getByRole("link", { name: "Integrations", exact: true }).click();
  const sheets = page.getByRole("region", { name: "Google Sheets", exact: true });
  await sheets.getByRole("button", { name: "Edit Sheets configuration" }).click();
  await sheets.getByRole("combobox", { name: "Mode", exact: true }).selectOption("disabled");
  await sheets.getByRole("button", { name: "Save configuration" }).click();
  const confirm = page.getByRole("dialog", { name: "Disable Google Sheets?" });
  await expect(confirm.getByText(/an already claimed call may still finish/i)).toBeVisible();
  expect(configurationChanges).toEqual([]);
  await confirm.getByRole("button", { name: "Confirm configuration change" }).click();
  await expect(sheets.getByText("Not applicable (disabled)", { exact: true })).toBeVisible();
  await expect(sheets.getByText("Spreadsheet ID", { exact: true })).toHaveCount(0);
  await expect(sheets.getByRole("button", { name: "Verify live configuration" })).toBeHidden();

  await page.goto(`/runs?invoice=${detail.invoice_id}&effect=${recorded.effect_id}`);
  const selected = page.getByRole("region", { name: "Selected operation" });
  const effectDetails = selected.getByRole("region", { name: "Sheets effect details" });
  await expect(effectDetails.getByText(recorded.effect_id, { exact: true })).toBeVisible();
  await expect(effectDetails.getByText(`${recorded.configuration_version} (superseded)`, { exact: true })).toBeVisible();
  await expect(effectDetails.getByText("claimed", { exact: true })).toBeVisible();
  await expect(effectDetails.getByText(/older configuration can still have a remote write in progress/i)).toBeVisible();
  await expect(selected.getByRole("button", { name: /Retry Sheets effect|Reconcile read-only|Recheck \/ Resolve Conflict/ })).toHaveCount(0);
  expect(configurationChanges).toEqual([{ base_version: recorded.configuration_version, mode: "disabled", enabled: false, target: null, column_mapping: null }]);
  expect(unexpectedWrites).toEqual([]);
});
