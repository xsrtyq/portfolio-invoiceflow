import { act, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { MemoryRouter, Route, Routes, useNavigate } from "react-router-dom";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { InvoicesService, RunsService } from "../api/generated";
import type { ExternalEffect, InvoiceDetail } from "../api/generated";
import * as deletionApi from "../api/deletion";
import { AutomationRunsPage } from "../pages/AutomationRunsPage";
import { InvoiceDetailPage } from "../pages/InvoiceDetailPage";

const pdfMock = vi.hoisted(() => ({ getDocument: vi.fn() }));
vi.mock("pdfjs-dist", () => ({ GlobalWorkerOptions: {}, getDocument: pdfMock.getDocument }));

const auth = vi.hoisted(() => ({ status: "authenticated", session: { operator: { operator_id: "operator-a" }, csrf_token: "a" }, epoch: 1, requireAuthentication: vi.fn() }));
vi.mock("../auth/SessionProvider", () => {
  const currentGeneration = () => auth.epoch;
  return { useSession: () => ({ ...auth, currentAuthenticationGeneration: currentGeneration }) };
});

const one = "11111111-1111-4111-8111-111111111111";
const two = "22222222-2222-4222-8222-222222222222";
const eligibility = { allowed: false, reason_code: "not_available" };
function detail(id = one, lifecycle: InvoiceDetail["state_axes"]["lifecycle"] = "active"): InvoiceDetail {
  return {
    invoice_id: id, current_revision_id: null, approved_revision_id: null,
    display_identity: `Invoice ${id}`, state_axes: { lifecycle, processing_state: "pending", review_state: "not_ready", external_effect_state: "not_required" },
    completed: false, created_at: "2026-01-01T00:00:00Z", updated_at: "2026-01-01T00:00:00Z",
    state_version: 1, current_revision: null, findings: [], evidence: [], runs: [], external_effects: [],
    action_eligibility: { edit: eligibility, approve: eligibility, reject: eligibility, resolve_duplicate: eligibility, reopen: eligibility, reprocess: eligibility, synchronize: eligibility, retry_processing: eligibility, delete: eligibility },
  };
}
function snapshot(value = detail()) { return { detail: value, etag: '"invoice-etag"' } as never; }
function cancellable<T>(promise: Promise<T>) { return Object.assign(promise, { cancel: vi.fn() }); }
function nav() {
  function Next() { const navigate = useNavigate(); return <button onClick={() => navigate(`/invoices/${two}`)}>Next invoice</button>; }
  return <MemoryRouter initialEntries={[`/invoices/${one}`]}><Next /><Routes><Route path="/invoices/:invoiceId" element={<InvoiceDetailPage />} /></Routes></MemoryRouter>;
}
beforeEach(() => {
  vi.spyOn(InvoicesService, "listInvoiceHistory").mockImplementation(() => cancellable(Promise.resolve({ items: [], page: { next_cursor: null, has_more: false } })) as never);
  pdfMock.getDocument.mockReset().mockImplementation(() => { throw new Error("pdf unavailable"); });
  auth.status = "authenticated"; auth.session = { operator: { operator_id: "operator-a" }, csrf_token: "a" }; auth.epoch = 1;
  vi.stubGlobal("URL", Object.assign(URL, { createObjectURL: vi.fn(() => "blob:preview"), revokeObjectURL: vi.fn() }));
});

describe("invoice detail route", () => {
  it("renders structured detail and safe image download, revoking its object URL", async () => {
    vi.spyOn(deletionApi, "fetchInvoice").mockResolvedValue(snapshot(detail()));
    vi.spyOn(InvoicesService, "getInvoiceDocument").mockReturnValue(cancellable(Promise.resolve(new Blob(["synthetic"], { type: "image/png" }))) as never);
    const view = render(nav());
    expect(await screen.findByText(`Invoice ${one}`)).toBeInTheDocument();
    expect(await screen.findByRole("img", { name: /invoice source/i })).toHaveAttribute("src", "blob:preview");
    expect(screen.getByRole("link", { name: /download source/i })).toHaveAttribute("href", "blob:preview");
    view.unmount();
    expect(URL.revokeObjectURL).toHaveBeenCalledWith("blob:preview");
  });
  it.each(["deleted", "deletion_pending"] as const)("never requests a source for %s", async lifecycle => {
    vi.spyOn(deletionApi, "fetchInvoice").mockResolvedValue(snapshot(detail(one, lifecycle)));
    const source = vi.spyOn(InvoicesService, "getInvoiceDocument");
    render(nav());
    expect(await screen.findByText(lifecycle === "deleted" ? "Invoice deleted" : "Deletion pending")).toBeInTheDocument();
    expect(source).not.toHaveBeenCalled();
    expect(screen.queryByText(`Invoice ${one}`)).not.toBeInTheDocument();
  });
  it("cancels the old source and ignores a late response after navigation", async () => {
    let resolveOld!: (blob: Blob) => void;
    const old = cancellable(new Promise<Blob>(resolve => { resolveOld = resolve; }));
    vi.spyOn(deletionApi, "fetchInvoice").mockImplementation(async invoiceId => snapshot(detail(invoiceId)));
    vi.spyOn(InvoicesService, "getInvoiceDocument").mockImplementation(({ invoiceId }) => invoiceId === one ? old as never : cancellable(Promise.reject(new Error("offline"))) as never);
    render(nav());
    await screen.findByText(`Invoice ${one}`);
    fireEvent.click(screen.getByRole("button", { name: "Next invoice" }));
    await screen.findByText(`Invoice ${two}`);
    await act(async () => resolveOld(new Blob(["old"], { type: "image/png" })));
    expect(old.cancel).toHaveBeenCalled();
    expect(URL.createObjectURL).not.toHaveBeenCalled();
    expect(await screen.findByText(/source preview unavailable/i)).toBeInTheDocument();
  });
  it("rejects unapproved content types without creating a browser URL", async () => {
    vi.spyOn(deletionApi, "fetchInvoice").mockResolvedValue(snapshot(detail()));
    vi.spyOn(InvoicesService, "getInvoiceDocument").mockReturnValue(cancellable(Promise.resolve(new Blob(["html"], { type: "text/html" }))) as never);
    render(nav());
    expect(await screen.findByText(/source preview unavailable/i)).toBeInTheDocument();
    expect(URL.createObjectURL).not.toHaveBeenCalled();
  });
});

describe("preview safety and accessibility", () => {
  it("keeps a PDF download available when rendering fails", async () => {
    vi.spyOn(deletionApi, "fetchInvoice").mockResolvedValue(snapshot(detail()));
    vi.spyOn(InvoicesService, "getInvoiceDocument").mockReturnValue(cancellable(Promise.resolve(new Blob(["not a pdf"], { type: "application/pdf" }))) as never);
    render(nav());
    expect(await screen.findByText(/PDF preview unavailable/i)).toBeInTheDocument();
    expect(screen.getByRole("link", { name: /download source/i })).toHaveAttribute("href", "blob:preview");
    expect(screen.getByText(`Invoice ${one}`)).toBeInTheDocument();
  });
  it("clears the prior invoice and revokes preview immediately when the session changes", async () => {
    let resolveNew!: (value: ReturnType<typeof detail>) => void;
    const newDetail = cancellable(new Promise<ReturnType<typeof detail>>(resolve => { resolveNew = resolve; }));
    const invoice = vi.spyOn(deletionApi, "fetchInvoice").mockResolvedValueOnce(snapshot()).mockReturnValueOnce(newDetail.then(value => snapshot(value)));
    vi.spyOn(InvoicesService, "getInvoiceDocument").mockReturnValue(cancellable(Promise.resolve(new Blob(["synthetic"], { type: "image/jpeg" }))) as never);
    const view = render(nav());
    await screen.findByRole("img", { name: /invoice source/i });
    auth.epoch = 2; auth.session = { operator: { operator_id: "operator-b" }, csrf_token: "b" };
    view.rerender(nav());
    expect(screen.queryByText(`Invoice ${one}`)).not.toBeInTheDocument();
    expect(screen.queryByRole("img", { name: /invoice source/i })).not.toBeInTheDocument();
    expect(URL.revokeObjectURL).toHaveBeenCalledWith("blob:preview");
    expect(invoice).toHaveBeenCalledTimes(2);
    await act(async () => resolveNew(detail()));
  });
  it("supports keyboard navigation between detail and source tabs", async () => {
    vi.spyOn(deletionApi, "fetchInvoice").mockResolvedValue(snapshot(detail()));
    vi.spyOn(InvoicesService, "getInvoiceDocument").mockReturnValue(cancellable(Promise.resolve(new Blob(["synthetic"], { type: "image/png" }))) as never);
    render(nav());
    const detailTab = await screen.findByRole("tab", { name: "Details" });
    const sourceTab = screen.getByRole("tab", { name: "Source" });
    detailTab.focus();
    fireEvent.keyDown(detailTab, { key: "ArrowRight" });
    expect(sourceTab).toHaveFocus();
    expect(sourceTab).toHaveAttribute("aria-selected", "true");
    fireEvent.keyDown(sourceTab, { key: "Home" });
    expect(detailTab).toHaveFocus();
  });
});


it("renders locally supplied PDF pages with keyboard-accessible paging", async () => {
  const renderPage = vi.fn(() => ({ promise: Promise.resolve(), cancel: vi.fn() }));
  const pdf = { numPages: 2, getPage: vi.fn(async () => ({ getViewport: () => ({ width: 320, height: 440 }), render: renderPage })) };
  const destroy = vi.fn(async () => {});
  pdfMock.getDocument.mockReturnValue({ promise: Promise.resolve(pdf), destroy });
  vi.spyOn(HTMLCanvasElement.prototype, "getContext").mockReturnValue({} as never);
  const blob = new Blob(["%PDF synthetic"], { type: "application/pdf" });
  Object.defineProperty(blob, "arrayBuffer", { value: async () => new ArrayBuffer(8) });
  vi.spyOn(deletionApi, "fetchInvoice").mockResolvedValue(snapshot(detail()));
  vi.spyOn(InvoicesService, "getInvoiceDocument").mockReturnValue(cancellable(Promise.resolve(blob)) as never);
  const view = render(nav());
  expect(await screen.findByText("Page 1 of 2")).toBeInTheDocument();
  await waitFor(() => expect(renderPage).toHaveBeenCalled());
  fireEvent.click(screen.getByRole("button", { name: "Next page" }));
  expect(await screen.findByText("Page 2 of 2")).toBeInTheDocument();
  await waitFor(() => expect(pdf.getPage).toHaveBeenCalledWith(2));
  view.unmount();
  expect(destroy).toHaveBeenCalled();
});

it("ignores a late detail response after switching invoice", async () => {
  let resolveOld!: (value: ReturnType<typeof detail>) => void;
  const old = cancellable(new Promise<ReturnType<typeof detail>>(resolve => { resolveOld = resolve; }));
  const invoice = vi.spyOn(deletionApi, "fetchInvoice").mockImplementation(async invoiceId => snapshot(invoiceId === one ? await old : detail(two)));
  vi.spyOn(InvoicesService, "getInvoiceDocument").mockImplementation(() => cancellable(Promise.reject(new Error("offline"))) as never);
  render(nav());
  fireEvent.click(screen.getByRole("button", { name: "Next invoice" }));
  expect(await screen.findByText(`Invoice ${two}`)).toBeInTheDocument();
  await act(async () => resolveOld(detail(one)));
  expect(invoice.mock.calls[0][1].aborted).toBe(true);
  expect(screen.queryByText(`Invoice ${one}`)).not.toBeInTheDocument();
});

it("retains the download when an image preview fails", async () => {
  vi.spyOn(deletionApi, "fetchInvoice").mockResolvedValue(snapshot(detail()));
  vi.spyOn(InvoicesService, "getInvoiceDocument").mockReturnValue(cancellable(Promise.resolve(new Blob(["synthetic"], { type: "image/jpeg" }))) as never);
  render(nav());
  fireEvent.error(await screen.findByRole("img", { name: /invoice source/i }));
  expect(screen.getByText(/image preview unavailable/i)).toBeInTheDocument();
  expect(screen.getByRole("link", { name: /download source/i })).toHaveAttribute("href", "blob:preview");
});


it("canonicalizes UUID route casing while matching the same invoice", async () => {
  const upper = "ABCDEFAB-CDEF-4ABC-8ABC-ABCDEFABCDEF";
  const lower = upper.toLowerCase();
  const invoice = vi.spyOn(deletionApi, "fetchInvoice").mockResolvedValue(snapshot(detail(lower)));
  const source = vi.spyOn(InvoicesService, "getInvoiceDocument").mockReturnValue(cancellable(Promise.resolve(new Blob(["synthetic"], { type: "image/png" }))) as never);
  render(<MemoryRouter initialEntries={[`/invoices/${upper}`]}><Routes><Route path="/invoices/:invoiceId" element={<InvoiceDetailPage />} /></Routes></MemoryRouter>);
  expect(await screen.findByText(`Invoice ${lower}`)).toBeInTheDocument();
  await screen.findByRole("img", { name: /invoice source/i });
  expect(invoice).toHaveBeenCalledWith(lower, expect.any(AbortSignal));
  expect(source).toHaveBeenCalledWith({ invoiceId: lower });
});

it("does not render a different invoice returned by the server", async () => {
  vi.spyOn(deletionApi, "fetchInvoice").mockResolvedValue(snapshot(detail(two)));
  const source = vi.spyOn(InvoicesService, "getInvoiceDocument");
  render(nav());
  expect(await screen.findByText(/unexpected invoice/i)).toBeInTheDocument();
  expect(screen.queryByText(`Invoice ${two}`)).not.toBeInTheDocument();
  expect(source).not.toHaveBeenCalled();
});

describe("invoice workflow actions and history", () => {
  it("recovers an unknown synchronization using the original approved revision, ETag and key", async () => {
    const approved = "33333333-3333-4333-8333-333333333333";
    const effectId = "b".repeat(64);
    const before: InvoiceDetail = {
      ...detail(), approved_revision_id: approved,
      state_axes: { ...detail().state_axes, review_state: "approved_manual", external_effect_state: "ambiguous" },
      action_eligibility: { ...detail().action_eligibility, synchronize: { allowed: true, reason_code: "" } },
    };
    const after = { ...before, action_eligibility: detail().action_eligibility };
    vi.spyOn(deletionApi, "fetchInvoice")
      .mockResolvedValueOnce(snapshot(before)).mockResolvedValue(snapshot(after));
    vi.spyOn(InvoicesService, "getInvoiceDocument").mockImplementation(() => cancellable(Promise.reject(new Error("offline"))) as never);
    const send = vi.spyOn(RunsService, "synchronizeInvoice")
      .mockImplementationOnce(() => cancellable(Promise.reject(new Error("connection lost"))) as never)
      .mockImplementationOnce(() => cancellable(Promise.resolve({
        invoice_id: one, revision_id: approved, effect_id: effectId, state: "intended",
      })) as never);
    expect(send).not.toHaveBeenCalled();

    render(nav());
    fireEvent.click(await screen.findByRole("button", { name: "Synchronize" }));
    expect(await screen.findByText("Synchronization outcome unknown")).toBeInTheDocument();
    await waitFor(() => expect(screen.getByRole("button", { name: "Retry original request" })).toBeEnabled());
    expect(send).toHaveBeenCalledTimes(1);
    expect(screen.queryByRole("button", { name: "Synchronize" })).not.toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "Retry original request" }));

    await screen.findByText(/queued behind unresolved same-row remote risk/i);
    expect(send).toHaveBeenCalledTimes(2);
    const original = send.mock.calls[0][0];
    expect(original).toMatchObject({
      invoiceId: one, ifMatch: '"invoice-etag"', xCsrfToken: "a",
      requestBody: { approved_revision_id: approved },
    });
    expect(original.xIdempotencyKey).toMatch(/^[0-9a-f-]{36}$/);
    expect(send.mock.calls[1][0]).toEqual(original);
    expect(screen.getByRole("link", { name: "Inspect Sheets effect" })).toHaveAttribute("href", `/runs?invoice=${one}&effect=${effectId}`);
  });

  it("shows invoice-bound runs and paginates history with independent retry", async () => {
    const runId = "33333333-3333-4333-8333-333333333333";
    const occurred_at = "2026-01-01T00:00:00Z";
    const run: InvoiceDetail["runs"][number] = { run_id: runId, invoice_id: one, processing_intent_id: runId, state: "failed_permanent", created_at: occurred_at, attempts: [], retry_eligible: eligibility };
    vi.spyOn(deletionApi, "fetchInvoice").mockResolvedValue(snapshot({ ...detail(), runs: [run] }));
    vi.spyOn(InvoicesService, "getInvoiceDocument").mockImplementation(() => cancellable(Promise.reject(new Error("offline"))) as never);
    const history = vi.mocked(InvoicesService.listInvoiceHistory);
    history.mockImplementationOnce(() => cancellable(Promise.reject(new Error("history offline"))) as never);
    history.mockImplementation(({ cursor }) => cancellable(Promise.resolve(cursor
      ? { items: [{ event_id: "failure", occurred_at, actor_origin: "system", action: "processing.failed", result: "failed_permanent", invoice_id: one, run_id: runId }], page: { next_cursor: null, has_more: false } }
      : { items: [
        { event_id: "approval", occurred_at, actor_origin: "operator", action: "invoice.approved", result: "accepted", invoice_id: one },
        { event_id: "edit", occurred_at, actor_origin: "operator", action: "invoice.revision_edited", result: "accepted", invoice_id: one },
      ], page: { next_cursor: "opaque", has_more: true } })) as never);
    render(nav());
    expect(await screen.findByText("Invoice history unavailable")).toBeInTheDocument();
    expect(screen.getByText(`Invoice ${one}`)).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Synchronize" })).not.toBeInTheDocument();
    expect(screen.getByRole("link", { name: "Inspect processing run" })).toHaveAttribute("href", `/runs?invoice=${one}&run=${runId}`);
    fireEvent.click(screen.getByRole("button", { name: "Retry history" }));
    expect(await screen.findByText("Invoice approved")).toBeInTheDocument();
    expect(screen.getByText("Invoice revision edited")).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "Next history page" }));
    expect(await screen.findByText("Processing failed")).toBeInTheDocument();
    expect(history).toHaveBeenLastCalledWith({ invoiceId: one, cursor: "opaque" });
    fireEvent.click(screen.getByRole("button", { name: "Previous history page" }));
    expect(await screen.findByText("Invoice approved")).toBeInTheDocument();
  });
});

describe("cross-route synchronization", () => {
  const invoiceId = "abcdefab-cdef-4abc-8abc-abcdefabcdef";
  const approvedId = "33333333-3333-4333-8333-333333333333";
  const invoicePath = `/api/v1/invoices/${invoiceId}`;
  const before: InvoiceDetail = {
    ...detail(invoiceId), approved_revision_id: approvedId,
    state_axes: { ...detail(invoiceId).state_axes, review_state: "approved_manual", external_effect_state: "required_not_created" },
    action_eligibility: { ...detail(invoiceId).action_eligibility, synchronize: { allowed: true, reason_code: null } },
  };
  const receipt: ExternalEffect = {
    effect_id: "ab".repeat(32), effect_kind: "google_sheets", invoice_id: invoiceId, revision_id: approvedId,
    configuration_id: two, configuration_version: 1, configuration_status: "current_enabled", state: "intended",
    payload_hash: "cd".repeat(32), mapping_version: 1, attempts: [], retry_eligible: eligibility,
    reconcile_eligible: eligibility, conflict_recheck_eligible: eligibility, active_reconciliation_intent: null,
  };
  const after: InvoiceDetail = {
    ...before, state_version: 2, external_effects: [receipt],
    state_axes: { ...before.state_axes, external_effect_state: "intended" },
    action_eligibility: { ...before.action_eligibility, synchronize: eligibility },
  };
  const runsPath = `/runs?invoice=${invoiceId}`;
  const detailPath = `/invoices/${invoiceId.toUpperCase()}`;
  let settleRequests: (() => void) | undefined;

  afterEach(async () => {
    await act(async () => { settleRequests?.(); });
    settleRequests = undefined;
  });

  function renderRoutes(initialPath: string, destination: string, beforeNavigation?: () => void) {
    function Navigation() {
      const navigate = useNavigate();
      return <button onClick={() => {
        beforeNavigation?.();
        navigate(destination);
      }}>Switch workspace</button>;
    }
    render(<MemoryRouter initialEntries={[initialPath]}><Navigation /><Routes>
      <Route path="/invoices/:invoiceId" element={<InvoiceDetailPage />} />
      <Route path="/runs" element={<AutomationRunsPage />} />
    </Routes></MemoryRouter>);
  }

  function deferredResponse() {
    let resolve!: (response: Response) => void;
    const promise = new Promise<Response>((complete) => { resolve = complete; });
    return { promise, resolve };
  }

  function mockSynchronization() {
    const post = deferredResponse();
    const freshInvoice = deferredResponse();
    const requests: RequestInit[] = [];
    const invoiceReads: string[] = [];
    let confirmed = false;
    let listReads = 0;
    function json(value: unknown, status = 200, etag?: string) {
      return new Response(JSON.stringify(value), {
        status, headers: { "Content-Type": "application/json", ...(etag && { ETag: etag }) },
      });
    }
    vi.spyOn(globalThis, "fetch").mockImplementation(async (input, init) => {
      const path = String(input);
      if (path === `${invoicePath}/synchronize` && init?.method === "POST") {
        requests.push(init);
        return post.promise;
      }
      if (path === invoicePath || path === `/api/v1/invoices/${two}`) {
        invoiceReads.push(path);
        if (path.endsWith(two)) return json(detail(two), 200, '"other-etag"');
        return confirmed ? freshInvoice.promise : json(before, 200, '"old-etag"');
      }
      if (path === "/health") return json({ database: "ready", worker: "ready", dispatcher: "ready" });
      if (path === "/api/v1/automation-runs" || path.startsWith("/api/v1/automation-runs?")) {
        listReads += 1;
        return json({ items: [], page: { page_size: 25, next_cursor: null } });
      }
      if (path === `${invoicePath}/effects/${receipt.effect_id}`) return json(receipt);
      throw new Error(`Unexpected request: ${path}`);
    });
    vi.spyOn(InvoicesService, "getInvoiceDocument")
      .mockImplementation(() => cancellable(Promise.reject(new Error("offline"))) as never);
    const api = {
      requests, invoiceReads, listReads: () => listReads,
      confirm: () => { confirmed = true; post.resolve(json(receipt, 202)); },
      refresh: () => freshInvoice.resolve(json(after, 200, '"new-etag"')),
    };
    settleRequests = () => { api.confirm(); api.refresh(); };
    return api;
  }

  async function start() {
    const button = await screen.findByRole("button", { name: "Synchronize" });
    await waitFor(() => expect(button).toBeEnabled());
    fireEvent.click(button);
  }

  it.each([
    ["Runs to detail", runsPath, detailPath],
    ["detail to Runs", detailPath, runsPath],
    ["detail to Runs via the uppercase invoice filter", detailPath, "/runs"],
  ])("refreshes an already-mounted destination after confirmation from %s", async (_, initialPath, destination) => {
    const api = mockSynchronization();
    renderRoutes(initialPath, destination);
    await start();
    await waitFor(() => expect(api.requests).toHaveLength(1));
    const request = api.requests[0];
    const headers = new Headers(request.headers);
    expect(headers.get("If-Match")).toBe('"old-etag"');
    expect(headers.get("X-CSRF-Token")).toBe("a");
    expect(headers.get("X-Idempotency-Key")).toMatch(/^[0-9a-f-]{36}$/);
    expect(JSON.parse(String(request.body))).toEqual({ approved_revision_id: approvedId });

    fireEvent.click(screen.getByRole("button", { name: "Switch workspace" }));
    await screen.findByRole("heading", { name: destination === detailPath ? "Invoice details" : "Automation Runs" });
    if (destination === "/runs") {
      fireEvent.change(screen.getByLabelText("Invoice ID"), { target: { value: invoiceId.toUpperCase() } });
      fireEvent.click(screen.getByRole("button", { name: "Filter by invoice" }));
    }
    expect(await screen.findByText("Ready to synchronize")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Synchronize" })).toBeDisabled();
    expect(api.invoiceReads).toEqual([invoicePath, invoicePath]);

    await act(async () => { api.confirm(); });
    expect(api.invoiceReads).toEqual([invoicePath, invoicePath, invoicePath]);
    const staleButton = screen.queryByRole("button", { name: "Synchronize" });
    if (staleButton) {
      expect(staleButton).toBeDisabled();
      fireEvent.click(staleButton);
    }
    expect(api.requests).toHaveLength(1);
    await act(async () => { api.refresh(); });
    expect(screen.queryByRole("button", { name: "Synchronize" })).not.toBeInTheDocument();
    if (destination === detailPath) {
      expect(screen.getByText("Sheets intent queued.")).toBeInTheDocument();
      expect(screen.getByRole("link", { name: "Inspect Sheets effect" }))
        .toHaveAttribute("href", `${runsPath}&effect=${receipt.effect_id}`);
      expect(InvoicesService.listInvoiceHistory).toHaveBeenCalledTimes(2);
    } else {
      expect(screen.getByRole("heading", { name: "Sheets effect details" })).toBeInTheDocument();
      expect(api.listReads()).toBe(destination === "/runs" ? 3 : 2);
    }
    expect(api.invoiceReads).toEqual([invoicePath, invoicePath, invoicePath]);
  });

  it.each(["another invoice", "another login for the operator", "another operator"])(
    "keeps the confirmation out of %s",
    async (boundary) => {
      const api = mockSynchronization();
      const differentInvoice = boundary === "another invoice";
      renderRoutes(runsPath, differentInvoice ? `/invoices/${two}` : detailPath, () => {
        if (!differentInvoice) auth.epoch += 1;
        if (boundary === "another operator") auth.session = { operator: { operator_id: "operator-b" }, csrf_token: "b" };
      });
      await start();
      await waitFor(() => expect(api.requests).toHaveLength(1));
      fireEvent.click(screen.getByRole("button", { name: "Switch workspace" }));
      expect(await screen.findByText(`Invoice ${differentInvoice ? two : invoiceId}`)).toBeInTheDocument();
      await act(async () => { api.confirm(); api.refresh(); });
      expect(api.invoiceReads).toEqual([invoicePath, differentInvoice ? `/api/v1/invoices/${two}` : invoicePath]);
      expect(screen.queryByText("Sheets intent queued.")).not.toBeInTheDocument();
      expect(api.requests).toHaveLength(1);
    },
  );
});
