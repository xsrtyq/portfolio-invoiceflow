import { expect, test, type Page } from "@playwright/test";
import type { Attempt, AutomationRun, AutomationRunPage, Health, InvoiceDetail } from "../src/api/generated";
import { openSafeInvoice, signIn } from "./fixtures";

const retryBlocked = { allowed: false, reason_code: "RETRY_NOT_ALLOWED" };
const invoiceEtag = '"synthetic-processing-context"';
const runCreatedAt = "2026-09-01T12:00:00Z";
const firstAttemptStartedAt = "2026-09-01T12:00:10Z";
const firstAttemptEndedAt = "2026-09-01T12:00:15Z";
const firstFailure: Attempt = {
  attempt_id: "9e135044-f4ae-4be9-a1f1-25b7ae3d75f8",
  attempt_no: 1,
  state: "retry_wait",
  started_at: firstAttemptStartedAt,
  ended_at: firstAttemptEndedAt,
  failure_category: "TIMEOUT",
  retry_disposition: "retry_after",
};

async function projectProcessingRun(page: Page, state: AutomationRun["state"], attempts: Attempt[]) {
  await signIn(page);
  await openSafeInvoice(page);
  const invoicePath = `/api/v1${new URL(page.url()).pathname}`;
  const response = await page.request.get(invoicePath);
  expect(response.status()).toBe(200);
  const invoice: InvoiceDetail = await response.json();
  const baseRun = invoice.runs.find(run => run.state === "succeeded");
  if (!baseRun) throw new Error("The synthetic invoice must have a completed processing run to supply a run identity");

  const model: { run: AutomationRun } = {
    run: { ...baseRun, state, attempts, created_at: runCreatedAt,
      ended_at: state === "failed_permanent" ? attempts.at(-1)?.ended_at : null,
      retry_eligible: retryBlocked },
  };
  const runPath = `/api/v1/automation-runs/${baseRun.run_id}`;
  await page.route(url => url.pathname === runPath, route => route.fulfill({ json: model.run }));
  await page.route(url => url.pathname === "/api/v1/automation-runs", route => {
    const latest = model.run.attempts.at(-1);
    const history: AutomationRunPage = {
      items: [{
        item_id: model.run.run_id, invoice_id: model.run.invoice_id, kind: "processing", state: model.run.state,
        occurred_at: latest?.ended_at ?? latest?.started_at ?? model.run.created_at, phase: "processing",
        attempt_no: latest?.attempt_no ?? 0, failure_category: latest?.failure_category ?? null,
        retry_disposition: latest?.retry_disposition ?? "none",
      }],
      page: { next_cursor: null, page_size: 25 },
    };
    return route.fulfill({ json: history });
  });
  await page.route(url => url.pathname === invoicePath, route => {
    if (model.run.state === "succeeded") {
      return route.fulfill({ headers: { etag: invoiceEtag }, json: { ...invoice, runs: [model.run] } });
    }
    const detail: InvoiceDetail = {
      ...invoice, current_revision_id: null, current_revision: null, approved_revision_id: null,
      completed: false, runs: [model.run], external_effects: [], findings: [], evidence: [],
      created_at: runCreatedAt, updated_at: model.run.attempts.at(-1)?.ended_at ?? model.run.attempts.at(-1)?.started_at ?? runCreatedAt,
      state_axes: { ...invoice.state_axes, processing_state: model.run.state, review_state: "not_ready", external_effect_state: "not_required" },
      action_eligibility: { ...invoice.action_eligibility, synchronize: { allowed: false, reason_code: null },
        retry_processing: model.run.retry_eligible },
    };
    return route.fulfill({ headers: { etag: invoiceEtag }, json: detail });
  });

  return {
    model, invoicePath, retryPath: `${invoicePath}/runs/${baseRun.run_id}/retry`,
    runsUrl: `/runs?invoice=${invoice.invoice_id}&run=${baseRun.run_id}`,
  };
}

async function verifyProcessingRetry(page: Page) {
  const { model, retryPath, runsUrl } = await projectProcessingRun(page, "retry_wait", [firstFailure]);
  const requests: Array<{ method: string; headers: Record<string, string>; body: unknown }> = [];
  let acceptRetry!: () => void;
  const allowReceipt = new Promise<void>(resolve => { acceptRetry = resolve; });
  await page.route(url => url.pathname === retryPath, async route => {
    const request = route.request();
    requests.push({ method: request.method(), headers: request.headers(), body: request.postDataJSON() });
    await allowReceipt;
    model.run = { ...model.run, retry_eligible: retryBlocked };
    return route.fulfill({ status: 202, headers: { etag: invoiceEtag }, json: model.run });
  });

  await page.goto(runsUrl);
  const selected = page.getByRole("region", { name: "Selected operation" });
  const selectedHeading = selected.getByRole("heading", { name: "Selected operation", exact: true });
  const timeline = selected.getByRole("region", { name: "Processing run details" });
  const retry = selected.getByRole("button", { name: "Retry processing" });
  const accepted = selected.getByRole("status").filter({ hasText: "Processing retry request accepted." });
  await expect(timeline.getByText("TIMEOUT", { exact: true })).toBeVisible();
  await expect(timeline.getByText("retry after", { exact: true })).toBeVisible();
  const firstAttemptTimes = timeline.getByRole("listitem").locator("time");
  await expect(firstAttemptTimes.first()).toHaveAttribute("datetime", firstAttemptStartedAt);
  await expect(firstAttemptTimes.last()).toHaveAttribute("datetime", firstAttemptEndedAt);
  await expect(selected.getByText("Automatic retry is scheduled. The next processing attempt is waiting to start.")).toBeVisible();
  await expect(retry).toBeHidden();

  model.run = { ...model.run, retry_eligible: { allowed: true, reason_code: null } };
  await selected.getByRole("button", { name: "Refresh detail" }).click();
  await expect(selected.getByText("Automatic retry is scheduled. You can request the next processing attempt now.")).toBeVisible();
  await expect(retry).toBeEnabled();
  await retry.press("Enter");
  const dialog = page.getByRole("dialog", { name: "Retry processing" });
  await expect(dialog.getByRole("button", { name: "Confirm recovery" })).toBeDisabled();
  const input = dialog.getByRole("textbox", { name: "Reason" });
  await expect(input).toBeFocused();
  await input.press("Escape");
  await expect(dialog).toBeHidden();
  await expect(retry).toBeFocused();
  await retry.press("Enter");
  const reason = "Request the next synthetic processing attempt";
  await input.fill(reason);
  const confirm = dialog.getByRole("button", { name: "Confirm recovery" });
  try {
    await page.keyboard.press("Tab");
    await expect(dialog.getByRole("button", { name: "Cancel" })).toBeFocused();
    await page.keyboard.press("Tab");
    await expect(confirm).toBeFocused();
    await page.keyboard.press("Enter");
    await expect(dialog).toBeHidden();
    await expect(selectedHeading).toBeFocused();
    expect(await selectedHeading.evaluate(element => element.matches(":focus-visible"))).toBe(true);
    await expect(selectedHeading).toHaveCSS("outline-width", "2px");
    await expect(selected.getByRole("status").filter({ hasText: "Sending operation request…" })).toBeVisible();
    await expect(accepted).toBeHidden();
    await expect(timeline.getByText("succeeded", { exact: true })).toBeHidden();
  } finally {
    acceptRetry();
  }
  await expect(accepted).toBeVisible();
  await expect(selectedHeading).toBeFocused();
  await expect(selected.getByText("Automatic retry is scheduled. The next processing attempt is waiting to start.")).toBeVisible();
  await expect(timeline.getByText("succeeded", { exact: true })).toBeHidden();
  await expect(retry).toBeHidden();

  const secondAttempt: Attempt = {
    attempt_id: "24badbf2-5df5-44cb-83aa-f8e0ca5ef1bd", attempt_no: 2, state: "claimed",
    started_at: "2026-09-01T12:00:20Z", retry_disposition: "none",
  };
  const pastFailure: Attempt = { ...firstFailure, retry_disposition: "none" };
  model.run = { ...model.run, state: "claimed", attempts: [pastFailure, secondAttempt] };
  await expect(selected.getByText("Retrying processing. Attempt 2 is in progress.")).toBeVisible({ timeout: 8_000 });
  await expect(timeline.getByRole("heading", { name: "Attempt 1 · History" })).toBeVisible();
  await expect(timeline.getByRole("heading", { name: "Attempt 2 · Active" })).toBeVisible();
  await expect(timeline.getByText("succeeded", { exact: true })).toBeHidden();

  const ended = "2026-09-01T12:00:25Z";
  model.run = { ...model.run, state: "succeeded", ended_at: ended,
    attempts: [pastFailure, { ...secondAttempt, state: "succeeded", ended_at: ended }] };
  await expect(timeline.getByText("succeeded", { exact: true }).first()).toBeVisible({ timeout: 8_000 });
  await expect(selected.getByText("Retrying processing. Attempt 2 is in progress.")).toBeHidden();
  expect(requests).toHaveLength(1);
  expect(requests[0]).toMatchObject({ method: "POST", headers: { "if-match": invoiceEtag }, body: { reason } });
  expect(requests[0].headers["x-idempotency-key"]).toMatch(/^[0-9a-f-]{36}$/);
  expect(requests[0].headers["x-csrf-token"]).toBeTruthy();
}

const retryViewports = {
  desktop: { width: 1280, height: 900 },
  narrow: { width: 390, height: 844 },
};

for (const [name, viewport] of Object.entries(retryViewports)) {
  test(`keyboard processing retry stays queued until the next attempt is confirmed (${name})`, async ({ page }) => {
    await page.setViewportSize(viewport);
    await verifyProcessingRetry(page);
  });
}

test("permanent provider failures direct the corresponding correction without retry", async ({ page }) => {
  const failure: Attempt = { ...firstFailure, state: "failed_permanent", failure_category: "AUTHENTICATION", retry_disposition: "none" };
  const { model, invoicePath, runsUrl } = await projectProcessingRun(page, "failed_permanent", [failure]);
  const unexpectedMutations: string[] = [];
  await page.route(url => url.pathname.startsWith(`${invoicePath}/runs/`), route => {
    unexpectedMutations.push(route.request().method());
    return route.abort();
  });

  await page.goto(runsUrl);
  const selected = page.getByRole("region", { name: "Selected operation" });
  const timeline = selected.getByRole("region", { name: "Processing run details" });
  const refresh = selected.getByRole("button", { name: "Refresh detail" });
  const retry = selected.getByRole("button", { name: "Retry processing" });
  const unknownGuidance = "The extraction outcome is unknown. Ask the deployment operator to investigate before deciding whether to start a new run.";
  await expect(timeline.getByText("failed permanent", { exact: true }).first()).toBeVisible();
  await expect(selected.getByRole("link", { name: "Open affected invoice" })).toHaveAttribute("href", invoicePath.replace("/api/v1", ""));
  for (const [category, correction] of [
    ["AUTHENTICATION", "Ask the deployment operator to check the extraction provider credentials and access."],
    ["INVALID_SCHEMA", "Ask the deployment operator to check the extraction provider response schema."],
    ["CONTENT_REJECTED", "Open the affected invoice to review the rejected document and determine whether a corrected source is needed."],
    ["UNKNOWN_PROVIDER_OUTCOME", unknownGuidance],
  ]) {
    model.run = { ...model.run, attempts: [{ ...failure, failure_category: category }] };
    await refresh.click();
    await expect(timeline.getByText(category, { exact: true })).toBeVisible();
    await expect(selected.getByText(correction, { exact: true })).toBeVisible();
    await expect(selected.getByRole("link", { name: "Review Sheets integration settings" })).toBeHidden();
    await expect(retry).toBeHidden();
  }

  const budgetFailure: Attempt = { ...failure,
    failure_category: "TIMEOUT", retry_disposition: "operator_action", recovery_event: "RETRY_BUDGET_EXHAUSTED",
  };
  model.run = { ...model.run,
    attempts: [budgetFailure],
    retry_eligible: { allowed: false, reason_code: "RETRY_BUDGET_EXHAUSTED" },
  };
  const budgetGuidance = selected.getByText("The processing retry budget is exhausted. Open the affected invoice to review available actions.", { exact: true });
  await refresh.click();
  await expect(timeline.getByText("TIMEOUT", { exact: true })).toBeVisible();
  await expect(timeline.getByText("operator action", { exact: true })).toBeVisible();
  await expect(timeline.getByText("RETRY_BUDGET_EXHAUSTED", { exact: true })).toBeVisible();
  await expect(budgetGuidance).toBeVisible();
  await expect(retry).toBeHidden();

  model.run = { ...model.run, attempts: [{ ...budgetFailure, failure_category: "UNKNOWN_PROVIDER_OUTCOME" }] };
  await refresh.click();
  await expect(timeline.getByText("UNKNOWN_PROVIDER_OUTCOME", { exact: true })).toBeVisible();
  await expect(selected.getByText(unknownGuidance, { exact: true })).toBeVisible();
  await expect(budgetGuidance).toBeVisible();
  await expect(retry).toBeHidden();
  expect(unexpectedMutations).toEqual([]);
});

test("worker degradation keeps accepted processing visible as queued", async ({ page }) => {
  const { model } = await projectProcessingRun(page, "pending", []);
  await page.route(url => url.pathname === "/health", async route => {
    const response = await route.fetch();
    expect(response.status()).toBe(200);
    const health: Health = { ...await response.json(), status: "degraded", worker: "stale" };
    return route.fulfill({ response, json: health });
  });

  await page.goto("/runs");
  await expect(page.getByRole("status").filter({ hasText: /workers are degraded.*remain queued/i })).toBeVisible();
  const history = page.getByRole("region", { name: "Run history" });
  const queued = history.getByRole("listitem").filter({ hasText: model.run.run_id });
  await expect(queued.getByText("pending", { exact: true })).toBeVisible();
  await queued.getByRole("button", { name: "Inspect processing run" }).click();

  const selected = page.getByRole("region", { name: "Selected operation" });
  await expect(selected.getByText("Processing is queued.", { exact: true })).toBeVisible();
  await expect(selected.getByText("No attempts have been recorded.")).toBeVisible();
  await expect(selected.getByRole("link", { name: "Open affected invoice" })).toBeVisible();
  await expect(selected.getByRole("button", { name: "Retry processing" })).toBeHidden();
});
