import { render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { createMemoryRouter, RouterProvider } from "react-router-dom";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { ActionEligibility, Finding, InvoiceDetail } from "../api/generated";
import { appRoutes } from "../app/router";
import { SessionProvider } from "../auth/SessionProvider";

const invoiceId = "10000000-0000-4000-8000-000000000001";
const revisionId = "10000000-0000-4000-8000-000000000002";
const newerRevision = "10000000-0000-4000-8000-000000000003";
const operatorId = "10000000-0000-4000-8000-000000000004";
const path = "/api/v1/invoices/" + invoiceId;
const blocked = { allowed: false, reason_code: "APPROVAL_BLOCKED" };
const allowed = { allowed: true, reason_code: null };
const finding: Finding = {
  finding_id: "10000000-0000-4000-8000-000000000005", revision_id: revisionId,
  finding_type: "possible_duplicate", severity: "error", blocking: true, disposition: "unresolved",
  evidence_hash: "f".repeat(64), message: "Possible duplicate requires review", evidence_ids: [],
};

function detail(options: { revision?: string; vendor?: string; total?: string | null; approve?: boolean; duplicate?: boolean; review?: InvoiceDetail["state_axes"]["review_state"]; lifecycle?: InvoiceDetail["state_axes"]["lifecycle"] } = {}): InvoiceDetail {
  const { revision = revisionId, vendor = "Example Supplies", total = null, approve = false, duplicate = false, review = "review_required", lifecycle = "active" } = options;
  const eligibility: ActionEligibility = { edit: allowed, approve: approve ? allowed : blocked, reject: allowed, resolve_duplicate: allowed, reopen: blocked, reprocess: allowed, synchronize: blocked, retry_processing: blocked, delete: blocked };
  if (lifecycle === "rejected") Object.assign(eligibility, { edit: blocked, approve: blocked, reject: blocked, reopen: allowed });
  return {
    invoice_id: invoiceId, display_identity: "Invoice A-17", vendor_name: vendor, invoice_number: "A-17",
    created_at: "2026-01-01T00:00:00Z", updated_at: "2026-01-01T00:00:00Z",
    current_revision_id: revision, approved_revision_id: review === "approved_manual" ? revision : null,
    state_version: revision === revisionId ? 1 : 2, completed: false,
    state_axes: { lifecycle, processing_state: "succeeded", review_state: review, external_effect_state: "not_required" },
    current_revision: { invoice_id: invoiceId, revision_id: revision, fields: { vendor_name: vendor, invoice_number: "A-17", invoice_date: "2026-01-01", currency: "USD", subtotal: "13.20", total }, created_at: "2026-01-01T00:00:00Z", run_id: null, origin: "machine", is_current: true },
    findings: duplicate ? [{ ...finding, revision_id: revision }] : [], evidence: [], runs: [], external_effects: [], action_eligibility: eligibility,
  };
}

const etag = '"opaque-first"';
const nextETag = '"opaque-second"';
const response = (value: unknown, opts: ResponseInit = {}) => Response.json(value, opts);
const snapshot = (value: InvoiceDetail, tag = etag) => response(value, { headers: { ETag: tag } });
const stale = () => response({ code: "REVISION_CONFLICT", message: "The revision changed.", request_id: operatorId, field_errors: [], retry: { disposition: "reload_current", retry_after_seconds: null }, current_etag: nextETag }, { status: 412 });

type Sent = { method: string; url: string; headers: Headers; body: Record<string, unknown> };
let sent: Sent[];
let current: InvoiceDetail;
let currentTag: string;
let nextMutation: (request: Sent) => Response | Promise<Response>;
let documentRequests: number;

function open(at = "/review/" + invoiceId) {
  const router = createMemoryRouter(appRoutes, { initialEntries: [at] });
  const user = userEvent.setup();
  render(<SessionProvider><RouterProvider router={router} /></SessionProvider>);
  return user;
}

beforeEach(() => {
  sent = [];
  documentRequests = 0;
  current = detail();
  currentTag = etag;
  nextMutation = () => snapshot(current, currentTag);
  vi.stubGlobal("fetch", vi.fn(async (input: string | URL | Request, init?: RequestInit) => {
    const url = String(input);
    const method = init?.method ?? "GET";
    if (url === "/api/v1/session" && method === "GET") return response({
      operator: { operator_id: operatorId, display_name: "Reviewer" }, csrf_token: "review-csrf",
      idle_expires_at: "2026-12-01T00:00:00Z", absolute_expires_at: "2026-12-01T00:00:00Z",
    });
    if (url === path && method === "GET") return snapshot(current, currentTag);
    if (url === path + "/document") { documentRequests += 1; return new Response(null, { status: 404 }); }
    if (url.startsWith("/api/v1/review-queue")) return response({
      items: [{ ...current, blocking_findings: [finding], duplicate_state: "unresolved", review_age_seconds: 120 }],
      page: { next_cursor: null, has_more: false },
    });
    if (url.startsWith(path + "/") && method !== "GET") {
      const request = { url, method, headers: new Headers(init?.headers), body: JSON.parse(String(init?.body)) };
      sent.push(request);
      return nextMutation(request);
    }
    throw new Error("Unexpected mocked request " + method + " " + url);
  }));
});
afterEach(() => { vi.unstubAllGlobals(); });

const button = (name: string) => screen.getByRole("button", { name });
const label = (name: string) => screen.getByLabelText(name, { exact: true });
async function confirm(user: ReturnType<typeof userEvent.setup>, name: string) {
  await user.click(within(screen.getByRole("dialog")).getByRole("button", { name }));
}

describe("review routes and requests (simulated responses)", () => {
  it("navigates from the live queue adapter, validates incomplete fields, and approves only the returned revision and ETag", async () => {
    const user = open("/review");
    await user.click(await screen.findByRole("link", { name: "Invoice A-17" }));
    expect(await screen.findByLabelText("Total", { exact: true })).toHaveValue("");
    expect(button("Approve")).toBeDisabled();
    await user.click(button("Save revision"));
    expect(screen.getByRole("link", { name: /total/i })).toBeInTheDocument();
    expect(sent).toHaveLength(0);
    await user.type(label("Total"), "42.70");
    nextMutation = ({ url }) => {
      current = url.endsWith("/approve") ? detail({ revision: newerRevision, total: "42.70", review: "approved_manual" }) : detail({ revision: newerRevision, total: "42.70", approve: true });
      currentTag = nextETag;
      return snapshot(current, currentTag);
    };
    await user.click(button("Save revision"));
    await waitFor(() => expect(button("Approve")).toBeEnabled());
    expect(sent[0]).toMatchObject({ method: "PATCH", url: path + "/revision", body: { base_revision_id: revisionId, fields: { total: "42.70", subtotal: "13.20", due_date: null, tax: null } } });
    expect(sent[0].headers.get("If-Match")).toBe(etag);
    expect(sent[0].headers.get("X-CSRF-Token")).toBe("review-csrf");
    await user.click(button("Approve"));
    await confirm(user, "Approve");
    await waitFor(() => expect(sent).toHaveLength(2));
    expect(sent[1].body).toEqual({ revision_id: newerRevision });
    expect(sent[1].headers.get("If-Match")).toBe(nextETag);
    expect(sent[1].headers.get("X-Idempotency-Key")).not.toBe(sent[0].headers.get("X-Idempotency-Key"));
  });

  it("explains why approval is disabled on the already approved revision", async () => {
    current = detail({ review: "approved_manual" });
    current.findings = [{
      ...finding, finding_type: "missing_required_evidence:invoice_number",
      severity: "warning", blocking: false, message: "invoice_number has no source evidence",
    }];
    const user = open();
    expect(await screen.findByRole("heading", { name: "Approval recorded" })).toBeVisible();
    expect(screen.getByRole("link", { name: "View invoice history" })).toHaveAttribute("href", "/invoices/" + invoiceId);
    expect(screen.getByText("This revision has already been approved.")).toBeVisible();
    expect(screen.queryByText("Approval unavailable: approval blocked.")).not.toBeInTheDocument();
    expect(button("Approve")).toBeDisabled();
    expect(button("Save revision")).toBeEnabled();
    expect(screen.getByText("Invoice number has no source evidence")).not.toBeVisible();
    await user.click(screen.getByText("Non-blocking findings (1)"));
    expect(screen.getByText("Invoice number has no source evidence")).toBeVisible();
  });

  it.each([["Confirm duplicate", "confirm_duplicate"], ["Mark as different invoice", "mark_distinct"]])("guards %s and binds the current evidence", async (name, resolution) => {
    current = detail({ duplicate: true, total: "20.00" });
    const user = open();
    await user.click(await screen.findByRole("button", { name }));
    const dialog = within(screen.getByRole("dialog"));
    expect(dialog.getByText(/Invoice A-17/)).toBeInTheDocument();
    if (resolution === "mark_distinct") {
      expect(dialog.getByRole("button", { name })).toBeDisabled();
      await user.type(dialog.getByLabelText("Reason"), "Different purchase");
    }
    expect(sent).toHaveLength(0);
    const distinct = resolution === "mark_distinct";
    nextMutation = () => {
      current = detail({ duplicate: true, approve: distinct, review: distinct ? "review_required" : "duplicate_confirmed", total: "20.00" });
      current.findings = [{ ...finding, disposition: distinct ? "marked_distinct" : "duplicate_confirmed", blocking: !distinct }];
      current.action_eligibility.resolve_duplicate = blocked;
      currentTag = nextETag;
      return snapshot(current, currentTag);
    };
    await confirm(user, name);
    await waitFor(() => expect(sent).toHaveLength(1));
    expect(sent[0].body).toMatchObject({ revision_id: revisionId, finding_id: finding.finding_id, duplicate_evidence_hash: finding.evidence_hash, resolution });
    if (distinct) expect(sent[0].body.reason).toBe("Different purchase");
    const findings = within(screen.getByRole("region", { name: "Findings" }));
    expect(await findings.findByText(distinct ? "marked distinct" : "duplicate confirmed")).toBeVisible();
    expect(findings.queryByText("Blocks approval")).not.toBeInTheDocument();
    expect(findings.queryByText("Possible duplicate requires review")).not.toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Confirm duplicate" })).not.toBeInTheDocument();
    if (distinct) expect(button("Approve")).toBeEnabled();
    else expect(button("Approve")).toBeDisabled();

    current = detail({ revision: newerRevision, duplicate: true, total: "20.00" });
    current.findings = [{ ...current.findings[0], evidence_hash: "e".repeat(64) }];
    currentTag = '"opaque-third"';
    await user.click(button("Refresh review"));
    expect(await findings.findByText("Blocks approval")).toBeVisible();
    expect(button("Approve")).toBeDisabled();
    expect(button("Confirm duplicate")).toBeEnabled();
  });

  it("keeps both sessions' field changes distinct and never reapplies a stale decision", async () => {
    current = detail({ total: "20.00", approve: true });
    const user = open();
    await screen.findByLabelText("Total", { exact: true });
    await user.clear(label("Total"));
    await user.type(label("Total"), "21.00");
    nextMutation = () => {
      current = detail({ revision: newerRevision, vendor: "Server vendor", total: "22.00", approve: true });
      currentTag = nextETag;
      return stale();
    };
    await user.click(button("Save revision"));
    expect(await screen.findByLabelText("Reapply Total")).toBeInTheDocument();
    expect(screen.getByText("22.00")).toBeInTheDocument();
    expect(screen.getByText("21.00")).toBeInTheDocument();
    expect(button("Approve")).toBeDisabled();
    await user.click(screen.getByLabelText("Reapply Total"));
    await user.click(button("Reapply my edits"));
    expect(label("Vendor name")).toHaveValue("Server vendor");
    expect(label("Total")).toHaveValue("21.00");
    expect(sent).toHaveLength(1);
    nextMutation = ({ url }) => url.endsWith("/revision") ? snapshot(current, currentTag) : stale();
    await user.click(button("Save revision"));
    await waitFor(() => expect(button("Approve")).toBeEnabled());
    expect(sent[1].headers.get("If-Match")).toBe(nextETag);
    await user.click(button("Approve"));
    await confirm(user, "Approve");
    await screen.findByText(/review the current findings/i);
    expect(screen.queryByRole("dialog")).not.toBeInTheDocument();
    expect(button("Approve")).toBeDisabled();
    expect(sent).toHaveLength(3);
  });

  it("reconciles a transport-unknown edit before a manual replay of the original request", async () => {
    current = detail({ total: "20.00" });
    const user = open();
    await screen.findByLabelText("Total", { exact: true });
    await user.clear(label("Total"));
    await user.type(label("Total"), "21.00");
    nextMutation = () => {
      current = detail({ revision: newerRevision, total: "21.00", approve: true });
      currentTag = nextETag;
      throw new TypeError("response disconnected");
    };
    await user.click(button("Save revision"));
    await screen.findByText(/outcome has not been confirmed/i);
    expect(button("Save revision")).toBeDisabled();
    expect(button("Retry same request")).toBeDisabled();
    await user.click(button("Reload current"));
    await waitFor(() => expect(button("Retry same request")).toBeEnabled());
    nextMutation = () => snapshot(current, currentTag);
    await user.click(button("Retry same request"));
    await waitFor(() => expect(button("Approve")).toBeEnabled());
    expect(sent).toHaveLength(2);
    expect(sent[0].headers.get("X-Idempotency-Key")).toBe(sent[1].headers.get("X-Idempotency-Key"));
    expect(sent[1].headers.get("If-Match")).toBe(etag);
    expect(sent[1].body).toEqual(sent[0].body);
  });

  it("uses server lifecycle projections for reject, reopen and accepted reprocess", async () => {
    current = detail({ total: "20.00", approve: true });
    const user = open();
    await screen.findByLabelText("Total", { exact: true });
    nextMutation = ({ url }) => {
      if (url.endsWith("/reject")) current = detail({ lifecycle: "rejected", review: "rejected" });
      if (url.endsWith("/reopen")) current = detail({ approve: true, total: "20.00" });
      if (url.endsWith("/reprocess")) {
        current = { ...current, state_axes: { ...current.state_axes, processing_state: "pending" } };
        return response({ run_id: revisionId, invoice_id: invoiceId, processing_intent_id: newerRevision, state: "pending", attempts: [], created_at: current.created_at, retry_eligible: blocked }, { status: 202, headers: { ETag: nextETag } });
      }
      currentTag = nextETag;
      return snapshot(current, currentTag);
    };
    for (const [name, command] of [["Reject", "reject"], ["Reopen", "reopen"], ["Reprocess", "reprocess"]]) {
      await user.click(button(name));
      expect(within(screen.getByRole("dialog")).getByRole("button", { name })).toBeDisabled();
      await user.type(within(screen.getByRole("dialog")).getByLabelText("Reason"), "Operator reason");
      await confirm(user, name);
      await waitFor(() => expect(sent.at(-1)).toMatchObject({ url: path + "/" + command, body: { reason: "Operator reason" } }));
    }
    expect(await screen.findByText(/processing request accepted/i)).toBeInTheDocument();
    expect(await screen.findByText("pending")).toBeInTheDocument();
  });

  it("withholds source and business details from the deletion projection", async () => {
    current = detail({ lifecycle: "deletion_pending" });
    open();
    expect(await screen.findByRole("heading", { name: "Deletion pending" })).toBeInTheDocument();
    expect(screen.queryByText("Invoice A-17")).not.toBeInTheDocument();
    expect(documentRequests).toBe(0);
  });
});

it("puts unresolved blocking findings before the editable fields", async () => {
  current = detail({ duplicate: true });
  open("/review/" + invoiceId);
  const warning = await screen.findByText("Approval is blocked.");
  const vendor = screen.getByLabelText("Vendor", { exact: false, selector: "input" });
  const reason = screen.getByText("Possible duplicate requires review");
  expect(warning.compareDocumentPosition(vendor) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();
  expect(reason.compareDocumentPosition(vendor) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();
  expect(button("Approve")).toBeDisabled();
});


it("explains persisted parser warnings without rendering arbitrary provider values", async () => {
  current = {
    ...detail(),
    findings: [{
      ...finding, finding_type: "parser_warning:LOW_TEXT_COVERAGE",
      message: "parser warning requires review", evidence_ids: [],
    }, {
      ...finding, finding_id: newerRevision, finding_type: "parser_warning:REGION_ROTATED",
      message: "The amount table is rotated.", evidence_ids: [],
    }],
    evidence: [{
      evidence_id: finding.finding_id, revision_id: revisionId, field_name: "invoice_date",
      evidence_kind: "provider_signal", payload: { name: "ocr_used", value: false },
      // Runtime evidence already contains both legacy strings and structured warnings.
      parser_warnings: [
        { code: "LOW_TEXT_COVERAGE", message: "Only the first page yielded text.", blocking: true },
        "LOW_TEXT_COVERAGE",
        "First legacy warning",
        "Second legacy warning",
        { code: "OCR_LANGUAGE_MISMATCH", message: "Read the <target> language in the original." },
        { code: "OCR_LANGUAGE_MISMATCH", message: "Check the handwritten total." },
        { unexpected: "Unrelated provider property" },
      ] as unknown as string[],
    }],
  };
  const user = open();
  expect(await within(await screen.findByRole("region", { name: "Findings" })).findByText("Limited source text")).toBeVisible();
  expect(screen.getAllByText(/compare the invoice fields with the original document/i)).toHaveLength(2);
  expect(screen.getByText("REGION_ROTATED")).toBeVisible();
  expect(screen.getByText("The amount table is rotated.")).toBeVisible();
  expect(screen.queryByText(/without a field-specific explanation/i)).not.toBeInTheDocument();
  expect(button("Approve")).toBeDisabled();

  const evidence = screen.getByRole("region", { name: "Source evidence" });
  await user.click(within(evidence).getByText("Source evidence"));
  expect(within(evidence).getByText("OCR used: No")).toBeVisible();
  expect(within(evidence).getAllByText("Limited source text")).toHaveLength(1);
  expect(within(evidence).getByText("Unspecified parser warning")).toBeVisible();
  expect(evidence).not.toHaveTextContent("[object Object]");
  expect(within(evidence).getByText("Only the first page yielded text.")).toBeVisible();
  expect(within(evidence).getByText("First legacy warning")).toBeVisible();
  expect(within(evidence).getByText("Second legacy warning")).toBeVisible();
  expect(within(evidence).getAllByText("OCR_LANGUAGE_MISMATCH")).toHaveLength(1);
  expect(within(evidence).getByText("Read the <target> language in the original.")).toBeVisible();
  expect(within(evidence).getByText("Check the handwritten total.")).toBeVisible();
  expect(evidence).not.toHaveTextContent("Unrelated provider property");
});
