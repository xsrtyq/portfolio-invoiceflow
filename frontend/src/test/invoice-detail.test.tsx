import { render, screen } from "@testing-library/react";
import { describe, expect, it } from "vitest";

import type { InvoiceDetail } from "../api/generated";
import { InvoiceDetailPanel } from "../components/InvoiceDetailPanel";

const invoiceId = "11111111-1111-4111-8111-111111111111";
const currentRevisionId = "22222222-2222-4222-8222-222222222222";
const approvedRevisionId = "33333333-3333-4333-8333-333333333333";
const eligible = { allowed: false, reason_code: "not_available" };

function detail(overrides: Partial<InvoiceDetail> = {}): InvoiceDetail {
  return {
    invoice_id: invoiceId,
    current_revision_id: currentRevisionId,
    approved_revision_id: currentRevisionId,
    display_identity: "Invoice INV-42",
    vendor_name: "Northwind",
    invoice_number: "INV-42",
    state_axes: {
      lifecycle: "active",
      processing_state: "succeeded",
      review_state: "approved_manual",
      external_effect_state: "succeeded",
    },
    completed: true,
    created_at: "2026-10-01T10:00:00Z",
    updated_at: "2026-10-01T10:01:00Z",
    state_version: 4,
    current_revision: {
      revision_id: currentRevisionId,
      invoice_id: invoiceId,
      run_id: null,
      origin: "machine",
      fields: {
        vendor_name: "Northwind",
        invoice_number: "INV-42",
        invoice_date: "2026-09-30",
        currency: "USD",
        total: "1234.50",
      },
      created_at: "2026-10-01T10:00:00Z",
      is_current: true,
    },
    findings: [],
    evidence: [],
    runs: [],
    external_effects: [],
    action_eligibility: {
      edit: eligible,
      approve: eligible,
      reject: eligible,
      resolve_duplicate: eligible,
      reopen: eligible,
      reprocess: eligible,
      synchronize: eligible,
      retry_processing: eligible,
      delete: eligible,
    },
    ...overrides,
  };
}

describe("InvoiceDetailPanel", () => {
  it("renders loading, error, not-found, deleted, and deletion-pending states", () => {
    const { rerender } = render(<InvoiceDetailPanel state={{ status: "loading" }} />);
    expect(screen.getByRole("status")).toHaveTextContent("Loading invoice details");

    rerender(<InvoiceDetailPanel state={{ status: "error", message: "Read failed", code: "UNAVAILABLE" }} />);
    expect(screen.getByRole("alert")).toHaveTextContent("Read failed");

    rerender(<InvoiceDetailPanel state={{ status: "not-found" }} />);
    expect(screen.getByRole("heading", { name: "Invoice not found" })).toBeInTheDocument();

    rerender(<InvoiceDetailPanel state={{ status: "deleted" }} />);
    expect(screen.getByRole("heading", { name: "Invoice deleted" })).toBeInTheDocument();

    rerender(<InvoiceDetailPanel state={{ status: "deletion-pending" }} />);
    expect(screen.getByRole("heading", { name: "Deletion pending" })).toBeInTheDocument();
    expect(screen.queryByText("Completed")).not.toBeInTheDocument();
  });

  it("shows core missing and optional not-provided labels without changing decimal strings", () => {
    const candidate = detail({
      completed: false,
      current_revision: {
        ...detail().current_revision!,
        fields: {
          vendor_name: null,
          invoice_number: "INV-42",
          invoice_date: "2026-09-30",
          due_date: null,
          currency: "USD",
          subtotal: "0001234.500",
          tax: null,
          total: "1234.50",
        },
      },
    });
    render(<InvoiceDetailPanel state={{ status: "ready", detail: candidate }} />);
    expect(screen.getByText("Missing — needs review")).toBeInTheDocument();
    expect(screen.getAllByText("Not provided")).toHaveLength(2);
    expect(screen.getByText("0001234.500")).toBeInTheDocument();
    expect(screen.getByText("1234.50")).toBeInTheDocument();
    expect(screen.queryByText("Completed")).not.toBeInTheDocument();
  });

  it("keeps current and approved revision markers distinct", () => {
    const candidate = detail({ approved_revision_id: approvedRevisionId });
    render(<InvoiceDetailPanel state={{ status: "ready", detail: candidate }} />);
    expect(screen.getByText("Current revision")).toBeInTheDocument();
    expect(screen.getByText("This revision is not the approved revision")).toBeInTheDocument();
  });

  it("shows server completed only when the server projection says true", () => {
    render(<InvoiceDetailPanel state={{ status: "ready", detail: detail({ completed: true }) }} />);
    expect(screen.getByRole("status")).toHaveTextContent("Completed");
  });

  it("treats a null current revision and a mismatched revision as unavailable", () => {
    const nullRevision = detail({ current_revision: null });
    const mismatch = detail({
      current_revision: { ...detail().current_revision!, revision_id: approvedRevisionId },
    });
    const { rerender } = render(<InvoiceDetailPanel state={{ status: "ready", detail: nullRevision }} />);
    expect(screen.getByText("Current revision values are unavailable.")).toBeInTheDocument();
    expect(screen.queryByText("Northwind")).not.toBeInTheDocument();
    expect(screen.getByText("Current revision unavailable")).toBeInTheDocument();

    rerender(<InvoiceDetailPanel state={{ status: "ready", detail: mismatch }} />);
    expect(screen.getByText("Current revision values are unavailable.")).toBeInTheDocument();
    expect(screen.queryByText("Northwind")).not.toBeInTheDocument();
  });

  it.each(["failed_permanent", "ambiguous"] as const)("keeps %s effects visible", (effectState) => {
    const candidate = detail({
      completed: false,
      state_axes: { ...detail().state_axes, external_effect_state: effectState },
      external_effects: [{
        effect_id: "a".repeat(64),
        effect_kind: "google_sheets",
        invoice_id: invoiceId,
        revision_id: currentRevisionId,
        configuration_id: "44444444-4444-4444-8444-444444444444",
        configuration_version: 2,
        configuration_status: "current_enabled",
        state: effectState,
        payload_hash: "b".repeat(64),
        mapping_version: 1,
        attempts: [],
        retry_eligible: eligible,
        reconcile_eligible: eligible,
        conflict_recheck_eligible: eligible,
        active_reconciliation_intent: null,
      }],
    });
    render(<InvoiceDetailPanel state={{ status: "ready", detail: candidate }} />);
    expect(screen.getByText(`Google Sheets · ${effectState.replaceAll("_", " ")}`)).toBeInTheDocument();
    expect(screen.getByText("Downstream effect").parentElement).toHaveTextContent(effectState.replaceAll("_", " "));
  });

  it("shows full effect identity, revision relation, and bound configuration details", () => {
    const currentEffectId = "d".repeat(64);
    const historicalEffectId = "e".repeat(64);
    const historicalRevisionId = "88888888-8888-4888-8888-888888888888";
    const candidate = detail({
      completed: false,
      external_effects: [
        {
          effect_id: historicalEffectId,
          effect_kind: "google_sheets",
          invoice_id: invoiceId,
          revision_id: historicalRevisionId,
          configuration_id: "66666666-6666-4666-8666-666666666666",
          configuration_version: 5,
          configuration_status: "superseded",
          state: "ambiguous",
          payload_hash: "f".repeat(64),
          mapping_version: 3,
          attempts: [],
          retry_eligible: eligible,
          reconcile_eligible: eligible,
          conflict_recheck_eligible: eligible,
          active_reconciliation_intent: "ambiguous_reconcile",
        },
        {
          effect_id: currentEffectId,
          effect_kind: "google_sheets",
          invoice_id: invoiceId,
          revision_id: currentRevisionId,
          configuration_id: "77777777-7777-4777-8777-777777777777",
          configuration_version: 6,
          configuration_status: "current_enabled",
          state: "succeeded",
          payload_hash: "8".repeat(64),
          mapping_version: 4,
          attempts: [],
          retry_eligible: eligible,
          reconcile_eligible: eligible,
          conflict_recheck_eligible: eligible,
          active_reconciliation_intent: null,
        },
      ],
    });
    render(<InvoiceDetailPanel state={{ status: "ready", detail: candidate }} />);
    expect(screen.getByText(historicalEffectId)).toBeInTheDocument();
    expect(screen.getByText(currentEffectId)).toBeInTheDocument();
    expect(screen.getByText(historicalRevisionId)).toBeInTheDocument();
    expect(screen.getByText(historicalRevisionId).parentElement).toHaveTextContent("Historical revision");
    expect(screen.getAllByText("Approved revision")).toHaveLength(1);
    expect(screen.getByText("66666666-6666-4666-8666-666666666666").parentElement).toHaveTextContent("version 5 · mapping version 3 · superseded");
    expect(screen.getByText("77777777-7777-4777-8777-777777777777").parentElement).toHaveTextContent("version 6 · mapping version 4 · current enabled");
    expect(screen.getByText(/Google Sheets.*ambiguous/)).toBeInTheDocument();
  });

  it("labels required synchronization according to server eligibility and keeps axes independent", () => {
    const unavailable = detail({
      completed: false,
      state_axes: { ...detail().state_axes, processing_state: "failed_permanent", external_effect_state: "required_not_created" },
      action_eligibility: { ...detail().action_eligibility, synchronize: { allowed: false, reason_code: "not_ready" } },
    });
    const allowed = detail({
      completed: false,
      state_axes: { ...detail().state_axes, external_effect_state: "required_not_created" },
      action_eligibility: { ...detail().action_eligibility, synchronize: { allowed: true, reason_code: null } },
    });
    const notRequired = detail({
      completed: false,
      state_axes: { ...detail().state_axes, external_effect_state: "not_required" },
      action_eligibility: { ...detail().action_eligibility, synchronize: { allowed: true, reason_code: null } },
    });
    const { rerender } = render(<InvoiceDetailPanel state={{ status: "ready", detail: unavailable }} />);
    expect(screen.getByText("Synchronization required")).toBeInTheDocument();
    expect(screen.getByText("failed permanent")).toBeInTheDocument();
    expect(screen.getByText("approved manual")).toBeInTheDocument();

    rerender(<InvoiceDetailPanel state={{ status: "ready", detail: allowed }} />);
    expect(screen.getByText("Ready to synchronize")).toBeInTheDocument();

    rerender(<InvoiceDetailPanel state={{ status: "ready", detail: notRequired }} />);
    expect(screen.getByText("Not required")).toBeInTheDocument();
  });

  it("uses unique heading ids when multiple panels render together", () => {
    const { container } = render(<>
      <InvoiceDetailPanel state={{ status: "ready", detail: detail() }} />
      <InvoiceDetailPanel state={{ status: "ready", detail: detail({ invoice_id: approvedRevisionId }) }} />
    </>);
    const titleIds = Array.from(container.querySelectorAll(".invoice-detail-panel > header h2"), (heading) => heading.id);
    expect(new Set(titleIds).size).toBe(2);
    expect(titleIds.every(Boolean)).toBe(true);
  });

  it("redacts stale cached business content when lifecycle is deleted", () => {
    const candidate = detail({ state_axes: { ...detail().state_axes, lifecycle: "deleted" } });
    render(<InvoiceDetailPanel state={{ status: "ready", detail: candidate }} />);
    expect(screen.getByRole("heading", { name: "Invoice deleted" })).toBeInTheDocument();
    expect(screen.queryByText("Invoice INV-42")).not.toBeInTheDocument();
    expect(screen.queryByText("Northwind")).not.toBeInTheDocument();
    expect(screen.queryByText("Completed")).not.toBeInTheDocument();
  });

  it("removes fields, findings, and effects when rerendering ready into deletion states", () => {
    const effectId = "9".repeat(64);
    const withPrivateContent = detail({
      findings: [{
        finding_id: "55555555-5555-4555-8555-555555555555",
        revision_id: currentRevisionId,
        finding_type: "suspicious_text",
        severity: "warning",
        blocking: false,
        disposition: "unresolved",
        evidence_hash: "c".repeat(64),
        message: "Private finding text",
      }],
      external_effects: [{
        effect_id: effectId,
        effect_kind: "google_sheets",
        invoice_id: invoiceId,
        revision_id: currentRevisionId,
        configuration_id: "44444444-4444-4444-8444-444444444444",
        configuration_version: 2,
        configuration_status: "current_enabled",
        state: "ambiguous",
        payload_hash: "b".repeat(64),
        mapping_version: 1,
        attempts: [],
        retry_eligible: eligible,
        reconcile_eligible: eligible,
        conflict_recheck_eligible: eligible,
        active_reconciliation_intent: null,
      }],
    });
    const { rerender } = render(<InvoiceDetailPanel state={{ status: "ready", detail: withPrivateContent }} />);
    expect(screen.getByText("Private finding text")).toBeInTheDocument();
    expect(screen.getByText(effectId)).toBeInTheDocument();

    rerender(<InvoiceDetailPanel state={{ status: "deleted" }} />);
    expect(screen.queryByText("Northwind")).not.toBeInTheDocument();
    expect(screen.queryByText("Private finding text")).not.toBeInTheDocument();
    expect(screen.queryByText(effectId)).not.toBeInTheDocument();

    rerender(<InvoiceDetailPanel state={{ status: "ready", detail: withPrivateContent }} />);
    rerender(<InvoiceDetailPanel state={{ status: "deletion-pending" }} />);
    expect(screen.queryByText("Northwind")).not.toBeInTheDocument();
    expect(screen.queryByText("Private finding text")).not.toBeInTheDocument();
    expect(screen.queryByText(effectId)).not.toBeInTheDocument();
  });

  it("blocks stale cached business content while lifecycle deletion is pending", () => {
    const candidate = detail({ state_axes: { ...detail().state_axes, lifecycle: "deletion_pending" } });
    render(<InvoiceDetailPanel state={{ status: "ready", detail: candidate }} />);
    expect(screen.getByRole("heading", { name: "Deletion pending" })).toBeInTheDocument();
    expect(screen.queryByText("Invoice INV-42")).not.toBeInTheDocument();
    expect(screen.queryByText("Northwind")).not.toBeInTheDocument();
    expect(screen.queryByText("Completed")).not.toBeInTheDocument();
  });

  it("renders finding content as text and labels severity, blocking, and disposition", () => {
    const candidate = detail({
      findings: [{
        finding_id: "55555555-5555-4555-8555-555555555555",
        revision_id: currentRevisionId,
        finding_type: "suspicious_text",
        severity: "error",
        blocking: true,
        disposition: "unresolved",
        evidence_hash: "c".repeat(64),
        message: "<img src=x onerror=alert(1)>",
      }],
    });
    const { container } = render(<InvoiceDetailPanel state={{ status: "ready", detail: candidate }} />);
    expect(screen.getByText("<img src=x onerror=alert(1)>")).toBeInTheDocument();
    expect(container.querySelector("img")).toBeNull();
    expect(screen.getByText("Severity").parentElement).toHaveTextContent("error");
    expect(screen.getByText("Blocking").parentElement).toHaveTextContent("Yes");
    expect(screen.getByText("Disposition").parentElement).toHaveTextContent("unresolved");
  });

  it("renders hostile identity and vendor values as text", () => {
    const candidate = detail({
      display_identity: "<script>alert(1)</script>",
      current_revision: {
        ...detail().current_revision!,
        fields: { ...detail().current_revision!.fields, vendor_name: "<img src=x onerror=alert(1)>" },
      },
    });
    const { container } = render(<InvoiceDetailPanel state={{ status: "ready", detail: candidate }} />);
    expect(screen.getByRole("heading", { name: "<script>alert(1)</script>" })).toBeInTheDocument();
    expect(screen.getByText("<img src=x onerror=alert(1)>")).toBeInTheDocument();
    expect(container.querySelector("script, img")).toBeNull();
  });
});
