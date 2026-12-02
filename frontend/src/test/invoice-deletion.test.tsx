import { render, screen, fireEvent } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";
import { InvoiceDeletion } from "../components/InvoiceDeletion";
import { clearAttempt, readAttempt } from "../api/deletion";

describe("invoice deletion confirmation", () => {
  it("requires explicit confirmation and restores focus on Escape", () => {
    render(<InvoiceDeletion displayIdentity="Invoice A-17" eligibility={{allowed: true, reason_code: null}} busy={false} onConfirm={vi.fn()} />);
    const trigger = screen.getByRole("button", {name: "Delete invoice"});
    trigger.focus(); fireEvent.click(trigger);
    expect(screen.getByRole("dialog")).toHaveAccessibleDescription(/Invoice A-17/);
    expect(screen.getByText(/external copies/i)).toBeInTheDocument();
    expect(screen.getByRole("button", {name: "Confirm deletion"})).toBeDisabled();
    fireEvent.keyDown(screen.getByRole("dialog"), {key: "Escape"});
    expect(trigger).toHaveFocus();
  });
  it("displays the server eligibility reason", () => {
    render(<InvoiceDeletion displayIdentity="Invoice A-17" eligibility={{allowed: false, reason_code: "ACTIVE_WORK"}} busy={false} onConfirm={vi.fn()} />);
    expect(screen.getByRole("button", {name: "Delete invoice"})).toBeDisabled();
    expect(screen.getByText("ACTIVE_WORK")).toBeInTheDocument();
  });
});

import { MemoryRouter, Route, Routes } from "react-router-dom";
import { beforeEach } from "vitest";
import { InvoiceDetailPage } from "../pages/InvoiceDetailPage";
const auth = vi.hoisted(() => ({ epoch: 1, requireAuthentication: vi.fn() }));
vi.mock("../auth/SessionProvider", () => ({ useSession: () => ({ status: "authenticated", session: { operator: { operator_id: "operator-1" }, csrf_token: "csrf" }, currentAuthenticationGeneration: () => auth.epoch, requireAuthentication: auth.requireAuthentication }) }));
vi.mock("../components/SourcePreview", () => ({ SourcePreview: () => <div>Private source content</div> }));
const invoice = "11111111-1111-4111-8111-111111111111";
const eligibility = { allowed: true, reason_code: null };
const detail = { invoice_id: invoice, current_revision_id: null, approved_revision_id: null, display_identity: "Private invoice", state_axes: { lifecycle: "active", processing_state: "pending", review_state: "unreviewed", external_effect_state: "not_required" }, completed: false, current_revision: null, findings: [], evidence: [], runs: [], external_effects: [], action_eligibility: { delete: eligibility, synchronize: eligibility } };
function page() { return <MemoryRouter initialEntries={[`/invoices/${invoice}`]}><Routes><Route path="/invoices/:invoiceId" element={<InvoiceDetailPage />} /></Routes></MemoryRouter>; }
beforeEach(() => { clearAttempt("operator-1", invoice); auth.epoch = 1; auth.requireAuthentication.mockReset(); });

function stubInvoiceReads(deleteRequest: (request: RequestInit) => Promise<Response>) {
  vi.stubGlobal("fetch", vi.fn(async (url: RequestInfo | URL, request?: RequestInit) => {
    if (request?.method === "DELETE") return deleteRequest(request);
    if (String(url).includes(`/invoices/${invoice}/history`)) {
      return Response.json({ items: [], page: { next_cursor: null } });
    }
    return Response.json(detail, { headers: { ETag: '"fresh"' } });
  }));
}

it("uses the read ETag and preserves the same request after an unknown acknowledgement", async () => {
  const deleteRequest = vi.fn<(request: RequestInit) => Promise<Response>>()
    .mockRejectedValueOnce(new Error("lost response"))
    .mockResolvedValueOnce(Response.json({ invoice_id: invoice, deletion_request_id: "request", state: "deleted", remote_state_unknown: true }, { status: 202 }));
  stubInvoiceReads(deleteRequest);
  render(page());
  fireEvent.click(await screen.findByRole("button", {name: "Delete invoice"}));
  fireEvent.click(screen.getByLabelText(/confirm deletion of local/i));
  fireEvent.click(screen.getByRole("button", {name: "Confirm deletion"}));
  expect(await screen.findByText(/acknowledgement is unknown/i)).toBeInTheDocument();
  expect(screen.queryByText("Private invoice")).not.toBeInTheDocument();
  expect(screen.queryByText("Private source content")).not.toBeInTheDocument();
  fireEvent.click(screen.getByRole("button", {name: "Check deletion status"}));
  expect(await screen.findByText(/Remote state remains unknown/i)).toBeInTheDocument();
  expect(deleteRequest).toHaveBeenCalledTimes(2);
  const [[first], [second]] = deleteRequest.mock.calls;
  expect(first.headers).toEqual(second.headers);
  expect(first.body).toEqual(second.body);
  expect(first.headers).toMatchObject({ "If-Match": '"fresh"', "X-CSRF-Token": "csrf" });
  expect(screen.queryByText("Private invoice")).not.toBeInTheDocument();
});
it("does not replay automatically after authentication expires", async () => {
  const deleteRequest = vi.fn<(request: RequestInit) => Promise<Response>>()
    .mockResolvedValueOnce(Response.json({ code: "SESSION_EXPIRED", message: "expired" }, { status: 401 }));
  stubInvoiceReads(deleteRequest);
  render(page());
  fireEvent.click(await screen.findByRole("button", {name: "Delete invoice"}));
  fireEvent.click(screen.getByLabelText(/confirm deletion of local/i));
  fireEvent.click(screen.getByRole("button", {name: "Confirm deletion"}));
  await vi.waitFor(() => expect(auth.requireAuthentication).toHaveBeenCalledWith(1));
  expect(deleteRequest).toHaveBeenCalledTimes(1);
  expect(readAttempt("operator-1", invoice)).toBeNull();
});
it("traps keyboard focus and restores it when cancelled", () => {
  render(<InvoiceDeletion displayIdentity="Invoice A-17" eligibility={eligibility} busy={false} onConfirm={vi.fn()} />);
  const trigger = screen.getByRole("button", { name: "Delete invoice" });
  fireEvent.click(trigger);
  const dialog = screen.getByRole("dialog");
  const cancel = screen.getByRole("button", { name: "Cancel" });
  fireEvent.click(screen.getByLabelText(/confirm deletion of local/i));
  screen.getByRole("button", { name: "Confirm deletion" }).focus();
  fireEvent.keyDown(dialog, { key: "Tab" });
  expect(screen.getByLabelText(/accept local-only/i)).toHaveFocus();
  fireEvent.click(cancel);
  expect(trigger).toHaveFocus();
});
