import { act, cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import { afterEach, describe, expect, it, vi } from "vitest";

import type { AutomationRun, CsvSnapshot, Error as ErrorEnvelope, ExternalEffect, InvoiceDetail, SheetsConfiguration, SheetsVerification } from "../api/generated";
import { ProtectedShell } from "../app/router";
import { SessionProvider } from "../auth/SessionProvider";
import { AutomationRunsPage } from "../pages/AutomationRunsPage";
import { IntegrationsPage } from "../pages/IntegrationsPage";
import { LoginPage } from "../pages/LoginPage";

const invoiceId = "3f228900-79cf-43aa-9b56-ddb557531231";
const runId = "01742b64-0d2a-42b6-b9aa-8c0284dc2fee";
const approvedId = "3f228900-79cf-43aa-9b56-ddb557531232";
const configurationId = "3f228900-79cf-43aa-9b56-ddb557531233";
const verificationId = "3f228900-79cf-43aa-9b56-ddb557531234";
const effectId = "a1".repeat(32);
const snapshotId = "3f228900-79cf-43aa-9b56-ddb557531235";
const time = "2026-01-11T00:00:00Z";
const notAllowed = { allowed: false, reason_code: null };
const allowed = { allowed: true, reason_code: null };

function reply(value: unknown, status = 200, headers?: Record<string, string>) {
  return new Response(JSON.stringify(value), { status, headers: { "Content-Type": "application/json", ...headers } });
}

function operationError(status: number, code: ErrorEnvelope["code"]) {
  const error: ErrorEnvelope = {
    code, message: "Synthetic operation error", request_id: runId, field_errors: [],
    retry: { disposition: "none", retry_after_seconds: null }, current_etag: null,
  };
  return reply(error, status);
}

function mockApi(
  handler: (path: string, init?: RequestInit) => Response | Promise<Response>,
  operatorId = () => "synthetic-operator",
  csrfToken: string | (() => string) = "test-csrf",
) {
  return vi.spyOn(globalThis, "fetch").mockImplementation(async (input, init) => {
    const path = String(input);
    if (path === "/api/v1/session") return reply({
      operator: { operator_id: operatorId(), display_name: "Synthetic operator" },
      csrf_token: typeof csrfToken === "function" ? csrfToken() : csrfToken,
      expires_at: "2035-01-01T00:00:00Z",
    });
    if (path === "/health") return reply({ database: "ready", worker: "ready", dispatcher: "ready" });
    return handler(path, init);
  });
}

function open(page: "runs" | "integrations") {
  return render(<MemoryRouter initialEntries={[`/${page}`]}><SessionProvider>
    <Routes>
      <Route path="login" element={<LoginPage />} />
      <Route element={<ProtectedShell />}>
        <Route path="runs" element={<AutomationRunsPage />} />
        <Route path="integrations" element={<IntegrationsPage />} />
      </Route>
    </Routes>
  </SessionProvider></MemoryRouter>);
}

afterEach(() => { cleanup(); vi.useRealTimers(); });

function invoice(axis: InvoiceDetail["state_axes"]["external_effect_state"], synchronize = false): InvoiceDetail {
  return {
    invoice_id: invoiceId, current_revision_id: approvedId, approved_revision_id: approvedId,
    display_identity: "Synthetic invoice", state_axes: {
      lifecycle: "active", processing_state: "succeeded", review_state: "approved_manual", external_effect_state: axis,
    },
    completed: false, created_at: time, updated_at: time, state_version: 6, current_revision: null,
    findings: [], evidence: [], runs: [], external_effects: [],
    action_eligibility: {
      edit: notAllowed, approve: notAllowed, reject: notAllowed, resolve_duplicate: notAllowed, reopen: notAllowed,
      reprocess: notAllowed, synchronize: synchronize ? allowed : notAllowed, retry_processing: allowed, delete: notAllowed,
    },
  };
}

function effect(state: ExternalEffect["state"]): ExternalEffect {
  return {
    effect_id: effectId, effect_kind: "google_sheets", invoice_id: invoiceId, revision_id: approvedId,
    configuration_id: configurationId, configuration_version: 2, configuration_status: "superseded",
    state, payload_hash: "b2".repeat(32), mapping_version: 2, attempts: [], retry_eligible: notAllowed,
    reconcile_eligible: state === "ambiguous" ? allowed : notAllowed,
    conflict_recheck_eligible: state === "conflict" ? allowed : notAllowed,
    active_reconciliation_intent: null, last_failure_category: state === "conflict" ? "REMOTE_CONFLICT" : "AMBIGUOUS",
  };
}

const run: AutomationRun = {
  run_id: runId, invoice_id: invoiceId, processing_intent_id: approvedId, state: "stale",
  created_at: time, ended_at: time, retry_eligible: notAllowed,
  attempts: [{
    attempt_id: verificationId, attempt_no: 1, state: "stale", started_at: time, ended_at: time,
    failure_category: "TRANSIENT", retry_disposition: "retry_after", recovery_event: "fence_lost",
  }],
};

const emptyVerification: SheetsVerification = {
  state: "not_configured", verification_id: null, evidence_scopes_completed: [],
  credentialed_checks: [], deterministic_fault_checks: [],
};
const notConfigured: SheetsConfiguration = {
  configuration_id: null, version: 0, mode: "not_configured", enabled: false,
  target: null, column_mapping: null, verification: emptyVerification,
};
const live: SheetsConfiguration = {
  configuration_id: configurationId, version: 4, mode: "live", enabled: true,
  target: { spreadsheet_id: "sandbox-document", worksheet_id: "safe-sheet" },
  column_mapping: {
    invoice_id: "A", vendor_name: "B", invoice_number: "C", invoice_date: "D", due_date: "E",
    currency: "F", subtotal: "G", tax: "H", total: "I", approved_at: "J",
  },
  verification: { ...emptyVerification, state: "live_verification_pending", deterministic_fault_checks: ["timeout"] },
};

async function chooseRun() {
  fireEvent.click(await screen.findByRole("button", { name: "Inspect processing run" }));
}
async function chooseEffect() {
  fireEvent.click(await screen.findByRole("button", { name: "Inspect Sheets effect" }));
}

describe("Automation Runs", () => {
  it.each([["ambiguous", "Reconcile read-only", "ambiguous_reconcile"], ["conflict", "Recheck / Resolve Conflict", "conflict_recheck"]] as const)(
    "preserves an older %s effect, opens only the eligible recovery, and sends its typed read-only intent",
    async (state, label, intent) => {
      let current = effect(state);
      const requests: RequestInit[] = [];
      mockApi((path, init) => {
        if (path.startsWith("/api/v1/automation-runs?")) return reply({
          items: [{ item_id: effectId, invoice_id: invoiceId, kind: "external_effect", state, occurred_at: time, retry_disposition: "reconcile_only" }],
          page: { page_size: 25, next_cursor: null },
        });
        if (path === `/api/v1/invoices/${invoiceId}`) return reply(invoice(state, true), 200, { ETag: '"bound-context"' });
        if (path === `/api/v1/invoices/${invoiceId}/effects/${effectId}`) return reply(current);
        if (path === `/api/v1/invoices/${invoiceId}/effects/${effectId}/reconcile`) {
          requests.push(init!);
          current = { ...current, state: "reconciling", reconcile_eligible: notAllowed, conflict_recheck_eligible: notAllowed, active_reconciliation_intent: intent };
          return reply(current, 202);
        }
        throw new Error(path);
      });
      open("runs");
      await chooseEffect();
      const trigger = await screen.findByRole("button", { name: label });
      expect(screen.getByText(/older configuration.*remote write/i)).toBeVisible();
      expect(screen.getByText(/queued behind.*remote risk/i)).toBeVisible();
      expect(screen.queryByRole("button", { name: "Retry Sheets effect" })).not.toBeInTheDocument();
      expect(screen.queryByRole("button", { name: state === "conflict" ? "Reconcile read-only" : "Recheck / Resolve Conflict" })).not.toBeInTheDocument();
      fireEvent.click(trigger);
      const dialog = screen.getByRole("dialog");
      if (state === "conflict") expect(dialog).toHaveTextContent(/exactly one read-only lookup.*no sheet write/i);
      fireEvent.change(within(dialog).getByRole("textbox", { name: "Reason" }), { target: { value: "Operator checked the row" } });
      fireEvent.click(within(dialog).getByRole("button", { name: "Confirm recovery" }));
      await waitFor(() => expect(requests).toHaveLength(1));
      expect(JSON.parse(String(requests[0].body))).toEqual({ intent, reason: "Operator checked the row" });
      expect(new Headers(requests[0].headers).get("If-Match")).toBe('"bound-context"');
      expect(new Headers(requests[0].headers).get("X-CSRF-Token")).toBe("test-csrf");
      expect(new Headers(requests[0].headers).get("X-Idempotency-Key")).toMatch(/^[\da-f-]{36}$/);
      expect(await screen.findByText(/read-only recovery is in progress/i)).toBeVisible();
    },
  );

  it("keeps original effect identity, request key and validator when the invoice's selection remounts", async () => {
    const requests: RequestInit[] = [];
    let etag = '"original-context"';
    let current = effect("conflict");
    mockApi((path, init) => {
      if (path.startsWith("/api/v1/automation-runs?")) return reply({
        items: [
          { item_id: effectId, invoice_id: invoiceId, kind: "external_effect", state: "conflict", occurred_at: time, retry_disposition: "reconcile_only" },
          { item_id: runId, invoice_id: invoiceId, kind: "processing", state: "stale", occurred_at: time, retry_disposition: "none" },
        ],
        page: { page_size: 25, next_cursor: null },
      });
      if (path === `/api/v1/invoices/${invoiceId}`) return reply(invoice("conflict"), 200, { ETag: etag });
      if (path === `/api/v1/automation-runs/${runId}`) return reply(run);
      if (path === `/api/v1/invoices/${invoiceId}/effects/${effectId}`) return reply(current);
      if (path === `/api/v1/invoices/${invoiceId}/effects/${effectId}/reconcile`) {
        requests.push(init!);
        if (requests.length === 1) {
          etag = '"newer-context"';
          throw new TypeError("Lost effect response");
        }
        current = { ...current, state: "reconciling", active_reconciliation_intent: "conflict_recheck", conflict_recheck_eligible: notAllowed };
        return reply(current, 202);
      }
      throw new Error(path);
    });
    open("runs");
    await chooseEffect();
    fireEvent.click(await screen.findByRole("button", { name: "Recheck / Resolve Conflict" }));
    fireEvent.change(screen.getByRole("textbox", { name: "Reason" }), { target: { value: "Original recovery" } });
    fireEvent.click(screen.getByRole("button", { name: "Confirm recovery" }));
    expect(await screen.findByText(/Pending request:.*Recheck/)).toBeVisible();
    await chooseRun();
    expect(await screen.findByText("Attempt 1 · History")).toBeVisible();
    expect(requests).toHaveLength(1);
    const retry = screen.getByRole("button", { name: "Retry original request" });
    await waitFor(() => expect(retry).toBeEnabled());
    fireEvent.click(retry);
    await waitFor(() => expect(requests).toHaveLength(2));
    expect(requests[1].body).toBe(requests[0].body);
    expect(new Headers(requests[1].headers).get("If-Match")).toBe('"original-context"');
    expect(new Headers(requests[1].headers).get("X-Idempotency-Key")).toBe(new Headers(requests[0].headers).get("X-Idempotency-Key"));
    await waitFor(() => expect(screen.queryByRole("button", { name: "Retry original request" })).not.toBeInTheDocument());
  });

  it("keeps stale attempts historical and synchronizes only the server-eligible approved revision", async () => {
    const requests: RequestInit[] = [];
    mockApi((path, init) => {
      if (path.startsWith("/api/v1/automation-runs?")) return reply({
        items: [{ item_id: runId, invoice_id: invoiceId, kind: "processing", state: "stale", occurred_at: time, retry_disposition: "none" }],
        page: { page_size: 25, next_cursor: null },
      });
      if (path === `/api/v1/automation-runs/${runId}`) return reply(run);
      if (path === `/api/v1/invoices/${invoiceId}`) return reply(invoice("required_not_created", requests.length === 0), 200, { ETag: '"same-context"' });
      if (path === `/api/v1/invoices/${invoiceId}/synchronize`) { requests.push(init!); return reply({ ...effect("intended"), configuration_status: "current_enabled" }, 202); }
      throw new Error(path);
    });
    open("runs");
    await chooseRun();
    expect(await screen.findByText("Attempt 1 · History")).toBeVisible();
    expect(screen.getByText("fence_lost")).toBeVisible();
    expect(screen.queryByRole("button", { name: "Retry processing" })).not.toBeInTheDocument();
    expect(await screen.findByText("Ready to synchronize")).toBeVisible();
    fireEvent.click(await screen.findByRole("button", { name: "Synchronize" }));
    await waitFor(() => expect(requests).toHaveLength(1));
    expect(JSON.parse(String(requests[0].body))).toEqual({ approved_revision_id: approvedId });
    expect(new Headers(requests[0].headers).get("If-Match")).toBe('"same-context"');
  });
});

describe("Integrations", () => {
  it("renders first-start nulls, confirms disabling the saved version, and keeps evidence separate", async () => {
    let current = notConfigured;
    let save: RequestInit | undefined;
    mockApi((path, init) => {
      if (path === "/api/v1/integrations/sheets" && init?.method === "PUT") {
        save = init;
        current = { ...live, version: 5, enabled: false, mode: "disabled", target: null, column_mapping: null,
          verification: { ...emptyVerification, state: "not_applicable" } };
        return reply(current);
      }
      if (path === "/api/v1/integrations/sheets") return reply(current);
      throw new Error(path);
    });
    open("integrations");
    expect(await screen.findByText("Not configured")).toBeVisible();
    expect(screen.queryByText("Spreadsheet ID")).not.toBeInTheDocument();
    current = live;
    fireEvent.click(screen.getByRole("button", { name: "Refresh Sheets status" }));
    expect(await screen.findByText("Live verification pending")).toBeVisible();
    expect(screen.getByText("timeout")).toBeVisible();
    fireEvent.click(screen.getByRole("button", { name: "Edit Sheets configuration" }));
    fireEvent.change(screen.getByLabelText("Mode"), { target: { value: "disabled" } });
    fireEvent.click(screen.getByRole("button", { name: "Save configuration" }));
    const dialog = screen.getByRole("dialog");
    expect(dialog).toHaveTextContent(/claimed call may still finish/i);
    expect(save).toBeUndefined();
    fireEvent.click(within(dialog).getByRole("button", { name: "Confirm configuration change" }));
    expect(await screen.findByText("Not applicable (disabled)")).toBeVisible();
    expect(JSON.parse(String(save?.body))).toEqual({ base_version: 4, mode: "disabled", enabled: false, target: null, column_mapping: null });
    expect(screen.queryByRole("button", { name: "Verify live configuration" })).not.toBeInTheDocument();
    expect(screen.queryByText("Verified", { exact: true })).not.toBeInTheDocument();
  });

  it("shows a historical live verification failure without offering a new request", async () => {
    const fetch = mockApi((path) => {
      if (path === "/api/v1/integrations/sheets") return reply({
        ...live, verification: { ...live.verification, verification_id: verificationId,
          state: "failed", failure_category: "PERMISSION", request_id: approvedId },
      });
      throw new Error(path);
    });
    open("integrations");
    const failure = await screen.findByRole("alert");
    expect(failure).toHaveTextContent("historical verification result");
    expect(failure).toHaveTextContent("PERMISSION");
    expect(failure).toHaveTextContent(approvedId);
    expect(screen.queryByRole("button", { name: "Verify live configuration" })).not.toBeInTheDocument();
    expect(fetch.mock.calls.filter(([path]) => String(path).endsWith("/verify"))).toHaveLength(0);
  });

  it("keeps an uncertain CSV request through a replay 401 for the original operator only", async () => {
    const keys: (string | null)[] = [];
    let operatorId = "first-operator";
    mockApi((path, init) => {
      if (path === "/api/v1/integrations/sheets") return reply(notConfigured);
      if (path === "/api/v1/csv-snapshots") {
        expect(JSON.parse(String(init?.body))).toEqual({ scope: "all_current_approved" });
        keys.push(new Headers(init?.headers).get("X-Idempotency-Key"));
        if (keys.length === 1) throw new TypeError("Lost response");
        if (keys.length === 2) return operationError(401, "SESSION_EXPIRED");
        return reply({ csv_snapshot_id: snapshotId, selection_at: time, expires_at: time, row_count: 0, state: "generating" }, 202);
      }
      if (path === `/api/v1/csv-snapshots/${snapshotId}`) return reply({
        csv_snapshot_id: snapshotId, selection_at: time, expires_at: time, row_count: 0, state: "generating",
      });
      throw new Error(path);
    }, () => operatorId);
    const first = open("integrations");
    fireEvent.click(await screen.findByRole("button", { name: "Create CSV snapshot" }));
    const expiredReplay = await screen.findByRole("button", { name: "Retry original CSV request" });
    expect(expiredReplay).toBeEnabled();
    expect(keys).toHaveLength(1);
    fireEvent.click(expiredReplay);
    expect(await screen.findByRole("heading", { name: "Sign in" })).toBeVisible();
    expect(keys).toEqual([keys[0], keys[0]]);
    first.unmount();

    operatorId = "another-operator";
    const other = open("integrations");
    expect(await screen.findByRole("button", { name: "Create CSV snapshot" })).toBeEnabled();
    expect(screen.queryByRole("button", { name: "Retry original CSV request" })).not.toBeInTheDocument();
    other.unmount();

    operatorId = "first-operator";
    open("integrations");
    const retry = await screen.findByRole("button", { name: "Retry original CSV request" });
    expect(keys).toHaveLength(2);
    expect(screen.getByRole("button", { name: "Create CSV snapshot" })).toBeDisabled();
    await waitFor(() => expect(retry).toBeEnabled());
    fireEvent.click(retry);
    expect(await screen.findByText("Generating")).toBeVisible();
    expect(keys).toEqual([keys[0], keys[0], keys[0]]);
    expect(screen.queryByRole("button", { name: "Retry original CSV request" })).not.toBeInTheDocument();
  });

  it("keeps an unknown CSV request pending when its manual replay is rejected before receipt lookup", async () => {
    const snapshot: CsvSnapshot = { csv_snapshot_id: snapshotId, selection_at: time, expires_at: time, row_count: 1, state: "ready" };
    const createRequests: RequestInit[] = [];
    const readCsrf = vi.fn(() => "original-csrf");
    mockApi((path, init) => {
      if (path === "/api/v1/integrations/sheets") return reply(notConfigured);
      if (path === "/api/v1/csv-snapshots" && init?.method === "POST") {
        createRequests.push(init);
        const headers = new Headers(init.headers);
        if (createRequests.length === 1) {
          return operationError(500, "INTERNAL_ERROR");
        }
        if (headers.get("X-CSRF-Token") !== "refreshed-csrf") {
          readCsrf.mockReturnValue("refreshed-csrf");
          return operationError(403, "CSRF_INVALID");
        }
        return reply(snapshot, 202);
      }
      if (path === `/api/v1/csv-snapshots/${snapshotId}`) return reply(snapshot);
      throw new Error(path);
    }, () => "csv-csrf-operator", readCsrf);
    open("integrations");
    fireEvent.click(await screen.findByRole("button", { name: "Create CSV snapshot" }));
    const firstReplay = await screen.findByRole("button", { name: "Retry original CSV request" });
    expect(firstReplay).toBeEnabled();
    expect(createRequests).toHaveLength(1);
    expect(readCsrf).toHaveBeenCalledTimes(1);
    fireEvent.click(firstReplay);

    await waitFor(() => expect(readCsrf).toHaveBeenCalledTimes(2));
    const recoveredReplay = await screen.findByRole("button", { name: "Retry original CSV request" });
    expect(screen.getByRole("button", { name: "Create CSV snapshot" })).toBeDisabled();
    expect(createRequests).toHaveLength(2);
    await waitFor(() => expect(recoveredReplay).toBeEnabled());
    fireEvent.click(recoveredReplay);

    expect(await screen.findByText(snapshotId)).toBeVisible();
    expect(createRequests).toHaveLength(3);
    const headers = createRequests.map((request) => new Headers(request.headers));
    const originalKey = headers[0].get("X-Idempotency-Key");
    expect(originalKey).toMatch(/^[\da-f-]{36}$/);
    expect(headers.map((header) => header.get("X-Idempotency-Key"))).toEqual([originalKey, originalKey, originalKey]);
    expect(headers.map((header) => header.get("X-CSRF-Token"))).toEqual(["original-csrf", "original-csrf", "refreshed-csrf"]);
    expect(JSON.parse(String(createRequests[0].body))).toEqual({ scope: "all_current_approved" });
    expect(createRequests.slice(1).map((request) => request.body)).toEqual([createRequests[0].body, createRequests[0].body]);
    expect(screen.queryByRole("button", { name: "Retry original CSV request" })).not.toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Create CSV snapshot" })).toBeEnabled();
  });

  it("ends a first CSV request rejected with CSRF_INVALID so a new request gets a different key", async () => {
    const keys: (string | null)[] = [];
    const readCsrf = vi.fn(() => "first-request-csrf");
    const snapshot: CsvSnapshot = { csv_snapshot_id: snapshotId, selection_at: time, expires_at: time, row_count: 1, state: "ready" };
    mockApi((path, init) => {
      if (path === "/api/v1/integrations/sheets") return reply(notConfigured);
      if (path === "/api/v1/csv-snapshots" && init?.method === "POST") {
        keys.push(new Headers(init.headers).get("X-Idempotency-Key"));
        if (keys.length === 1) return operationError(403, "CSRF_INVALID");
        return reply(snapshot, 202);
      }
      if (path === `/api/v1/csv-snapshots/${snapshotId}`) return reply(snapshot);
      throw new Error(path);
    }, () => "csv-first-rejected-operator", readCsrf);
    open("integrations");
    const create = await screen.findByRole("button", { name: "Create CSV snapshot" });
    fireEvent.click(create);
    expect(await screen.findByRole("heading", { name: "CSV request failed" })).toBeVisible();
    expect(screen.queryByRole("button", { name: "Retry original CSV request" })).not.toBeInTheDocument();
    expect(create).toBeEnabled();
    expect(keys).toHaveLength(1);
    expect(readCsrf).toHaveBeenCalledTimes(1);
    fireEvent.click(create);
    expect(await screen.findByText(snapshotId)).toBeVisible();
    expect(keys).toHaveLength(2);
    expect(keys[1]).toMatch(/^[\da-f-]{36}$/);
    expect(keys[1]).not.toBe(keys[0]);
  });

  it("refreshes download authority after a ready CSV expires between reading and downloading", async () => {
    const snapshot: CsvSnapshot = { csv_snapshot_id: snapshotId, selection_at: time, expires_at: time, row_count: 2, state: "ready" };
    let expired = false;
    let downloads = 0;
    mockApi((path) => {
      if (path === "/api/v1/integrations/sheets") return reply(notConfigured);
      if (path === "/api/v1/csv-snapshots") return reply({ ...snapshot, state: "generating" }, 202);
      if (path === `/api/v1/csv-snapshots/${snapshotId}/download`) {
        downloads += 1;
        expired = true;
        return reply({ code: "ARTIFACT_EXPIRED", request_id: verificationId }, 410);
      }
      if (path === `/api/v1/csv-snapshots/${snapshotId}`) return reply({ ...snapshot, state: expired ? "expired" : "ready" });
      throw new Error(path);
    });
    open("integrations");
    fireEvent.click(await screen.findByRole("button", { name: "Create CSV snapshot" }));
    await screen.findByText("Ready", { exact: true });
    fireEvent.click(screen.getByRole("button", { name: "Download CSV" }));
    expect(await screen.findByText("Expired", { exact: true })).toBeVisible();
    expect(screen.queryByRole("button", { name: "Download CSV" })).not.toBeInTheDocument();
    expect(screen.getByText("ARTIFACT_EXPIRED")).toBeVisible();
    expect(downloads).toBe(1);
  });

  it.each(["expired", "invalidated", "failed"] as const)("handles a %s CSV snapshot independently from Sheets", async (state) => {
    const snapshot: CsvSnapshot = { csv_snapshot_id: snapshotId, selection_at: time, expires_at: time, row_count: 2, state };
    const operatorId = `csv-terminal-${state}`;
    const csrfToken = `${operatorId}-csrf`;
    const requests: RequestInit[] = [];
    let respondToPost!: (response: Response) => void;
    const postResponse = new Promise<Response>((resolve) => { respondToPost = resolve; });
    let allowStatusRead!: () => void;
    const statusReadAllowed = new Promise<void>((resolve) => { allowStatusRead = resolve; });
    const receipt = reply(snapshot, 202);
    const readReceipt = vi.spyOn(receipt, "json");
    const mock = mockApi((path, init) => {
      if (path === "/api/v1/integrations/sheets" && init?.method === "GET") return reply(notConfigured);
      if (path === "/api/v1/csv-snapshots" && init?.method === "POST") {
        // A POST delayed past another mount can reach the current fetch mock.
        if (new Headers(init.headers).get("X-CSRF-Token") !== csrfToken) {
          return reply({ code: "CSRF_INVALID", request_id: verificationId }, 403);
        }
        requests.push(init);
        return postResponse;
      }
      if (path === `/api/v1/csv-snapshots/${snapshotId}` && init?.method === "GET") {
        return statusReadAllowed.then(() => reply(snapshot));
      }
      throw new Error(path);
    }, () => operatorId, csrfToken);
    open("integrations");
    const sheets = within(await screen.findByRole("region", { name: "Google Sheets" }));
    expect(await sheets.findByText("Not configured")).toBeVisible();
    const csv = within(screen.getByRole("region", { name: "CSV snapshots" }));
    const createSnapshot = csv.getByRole("button", { name: "Create CSV snapshot" });
    expect(createSnapshot).toBeEnabled();
    fireEvent.click(createSnapshot);
    await waitFor(() => expect(requests).toHaveLength(1));
    expect(createSnapshot).toBeDisabled();
    expect(csv.queryByRole("status")).not.toBeInTheDocument();

    // Check the create receipt before the follow-up read can replace its state.
    try {
      await act(async () => {
        respondToPost(receipt);
        await vi.waitFor(() => expect(readReceipt).toHaveResolved());
      });
      expect(csv.getByText(state[0].toUpperCase() + state.slice(1), { exact: true })).toBeVisible();
    } finally {
      await act(async () => { allowStatusRead(); });
    }

    expect(requests).toHaveLength(1);
    expect(JSON.parse(String(requests[0].body))).toEqual({ scope: "all_current_approved" });
    expect(new Headers(requests[0].headers).get("X-Idempotency-Key")).toMatch(/^[\da-f-]{36}$/);
    expect(readReceipt).toHaveBeenCalledTimes(1);
    expect(csv.queryByRole("button", { name: "Download CSV" })).not.toBeInTheDocument();
    expect(csv.queryByRole("button", { name: "Retry original CSV request" })).not.toBeInTheDocument();
    expect(csv.getByText(/does not establish whether.*bytes/i)).toBeVisible();
    expect(csv.getByRole("button", { name: "Create CSV snapshot" })).toBeEnabled();
    expect(sheets.getByText("Not configured")).toBeVisible();
    expect(mock.mock.calls.filter(([path, init]) =>
      String(path).startsWith("/api/v1/integrations/sheets") && init?.method !== "GET")).toHaveLength(0);
    expect(mock.mock.calls.some(([path]) => String(path).includes("/download"))).toBe(false);
  });
});
