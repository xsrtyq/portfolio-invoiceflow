import { act, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { createMemoryRouter, RouterProvider } from "react-router-dom";
import { afterEach, describe, expect, it, vi } from "vitest";

import { appRoutes } from "../app/router";
import { SessionProvider } from "../auth/SessionProvider";

const session = { operator: { operator_id: "11111111-1111-4111-8111-111111111111", display_name: "Operator" }, csrf_token: "c".repeat(32), idle_expires_at: "2026-08-30T01:00:00Z", absolute_expires_at: "2026-08-30T08:00:00Z" };
const summary = {
  generated_at: "2026-08-30T12:00:00Z",
  counts: { review_required: 2, processing_or_recoverable: 0, approved: 1, external_action_required: 3 },
  unavailable_sections: [], recent_activity: [],
  extraction_evidence_state: "deterministic_demo", sheets_evidence_state: "not_configured",
};
const json = (body: unknown, status = 200) => new Response(JSON.stringify(body), { status, headers: { "Content-Type": "application/json" } });
function mount(fetcher: ReturnType<typeof vi.fn>) {
  vi.stubGlobal("fetch", fetcher);
  const router = createMemoryRouter(appRoutes, { initialEntries: ["/"] });
  render(<SessionProvider><RouterProvider router={router} /></SessionProvider>);
  return router;
}
afterEach(() => vi.unstubAllGlobals());

describe("dashboard stored projection", () => {
  it("uses authenticated generated endpoint and shows actual counts and evidence", async () => {
    const fetcher = vi.fn().mockResolvedValueOnce(json(session)).mockResolvedValueOnce(json(summary));
    mount(fetcher);
    expect(await screen.findByText("Invoices needing review")).toBeInTheDocument();
    expect(screen.getByText("2")).toBeInTheDocument();
    expect(screen.getByText("Not configured")).toBeInTheDocument();
    expect(screen.getByText(/deterministic demo/i)).toBeInTheDocument();
    expect(fetcher.mock.calls[1][0]).toBe("/api/v1/dashboard/summary");
    expect(fetcher.mock.calls[1][1].credentials).toBe("same-origin");
  });

  it("shows zero honestly, without an empty claim when some counts are missing", async () => {
    const partial = { ...summary, counts: { ...summary.counts, review_required: null, approved: 0, external_action_required: 0 }, unavailable_sections: ["review_required"] };
    mount(vi.fn().mockResolvedValueOnce(json(session)).mockResolvedValueOnce(json(partial)));
    expect(await screen.findByText(/review_required/)).toBeInTheDocument();
    expect(screen.getByText("Unavailable")).toBeInTheDocument();
    expect(screen.queryByText(/no work in these categories/i)).not.toBeInTheDocument();
  });

  it("does not present unavailable integration evidence as verified or configured", async () => {
    const partial = { ...summary, extraction_evidence_state: "live_provider", sheets_evidence_state: "live_verified", unavailable_sections: ["extraction_evidence_state", "sheets_evidence_state"] };
    mount(vi.fn().mockResolvedValueOnce(json(session)).mockResolvedValueOnce(json(partial)));
    expect(await screen.findByText(/Some sections are unavailable/)).toBeInTheDocument();
    expect(screen.getAllByText("Unavailable")).toHaveLength(2);
    expect(screen.queryByText("Verified live")).not.toBeInTheDocument();
  });

  it("labels an all-zero state even when the operator's login is in recent activity", async () => {
    const login = { event_id: "login-1", occurred_at: "2026-08-30T11:00:00Z", actor_origin: "operator", action: "login", result: "success" };
    const empty = {
      ...summary,
      counts: { review_required: 0, processing_or_recoverable: 0, approved: 0, external_action_required: 0 },
      recent_activity: [login],
    };
    mount(vi.fn().mockResolvedValueOnce(json(session)).mockResolvedValueOnce(json(empty)));
    expect(await screen.findByText(/no work in these categories/i)).toBeInTheDocument();
    expect(screen.getByText("Login", { selector: "strong" })).toBeInTheDocument();
    expect(screen.getByRole("link", { name: /upload a synthetic invoice/i })).toHaveAttribute("href", "/invoices");
  });

  it("retains dated data on failed refresh and offers a safe retry with request ID", async () => {
    const failure = { code: "DATABASE_UNAVAILABLE", message: "private diagnostic text", request_id: "req-safe-42", retry: { disposition: "none", retry_after_seconds: null }, field_errors: [], current_etag: null };
    mount(vi.fn().mockResolvedValueOnce(json(session)).mockResolvedValueOnce(json(summary)).mockResolvedValueOnce(json(failure, 503)).mockResolvedValueOnce(json(summary)));
    await screen.findByText("Invoices needing review");
    fireEvent.click(screen.getByRole("button", { name: /refresh/i }));
    expect(await screen.findByText("req-safe-42")).toBeInTheDocument();
    expect(screen.getByText(/^Last successful summary/)).toBeInTheDocument();
    expect(screen.queryByText("private diagnostic text")).not.toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: /retry/i }));
    await waitFor(() => expect(screen.queryByText("req-safe-42")).not.toBeInTheDocument());
  });

  it("reauthenticates rather than retaining a dashboard after session expiry", async () => {
    const error = { code: "SESSION_EXPIRED", message: "expired", request_id: "req-1", field_errors: [], retry: { disposition: "reauthenticate", retry_after_seconds: null }, current_etag: null };
    const router = mount(vi.fn().mockResolvedValueOnce(json(session)).mockResolvedValueOnce(json(error, 401)));
    await waitFor(() => expect(router.state.location.pathname).toBe("/login"));
    expect(screen.queryByText("Invoices needing review")).not.toBeInTheDocument();
  });

  it("links stored invoice activity to the protected detail", async () => {
    const event = { event_id: "event-1", occurred_at: "2026-08-30T11:00:00Z", actor_origin: "system", action: "invoice.upload_accepted", result: "accepted", invoice_id: "11111111-1111-4111-8111-111111111111", run_id: null, effect_id: null };
    mount(vi.fn().mockResolvedValueOnce(json(session)).mockResolvedValueOnce(json({ ...summary, recent_activity: [event], sheets_evidence_state: "live_verification_pending" })));
    expect(await screen.findByText("Invoice upload accepted")).toBeInTheDocument();
    expect(screen.getByText("Live verification pending")).toBeInTheDocument();
    expect(screen.getByText(/Invoice ID:/)).toHaveTextContent(event.invoice_id);
    expect(screen.getByRole("link", { name: "Open invoice" })).toHaveAttribute("href", `/invoices/${event.invoice_id}`);
  });

  it("shows an initial loading status before the server responds", async () => {
    let resolve!: (value: Response) => void;
    const deferred = new Promise<Response>((done) => { resolve = done; });
    mount(vi.fn().mockResolvedValueOnce(json(session)).mockReturnValueOnce(deferred));
    expect(await screen.findByText(/Loading dashboard/)).toBeInTheDocument();
    resolve(json(summary));
    expect(await screen.findByText("Invoices needing review")).toBeInTheDocument();
  });

  it("does not render a late refresh after sign out", async () => {
    let resolve!: (value: Response) => void;
    const deferred = new Promise<Response>((done) => { resolve = done; });
    const fetcher = vi.fn().mockResolvedValueOnce(json(session)).mockResolvedValueOnce(json(summary))
      .mockReturnValueOnce(deferred).mockResolvedValueOnce(new Response(null, { status: 204 }));
    const router = mount(fetcher);
    await screen.findByText("Invoices needing review");
    fireEvent.click(screen.getByRole("button", { name: /refresh/i }));
    fireEvent.click(screen.getByRole("button", { name: /sign out/i }));
    await waitFor(() => expect(router.state.location.pathname).toBe("/login"));
    await act(async () => resolve(json(summary)));
    expect(screen.queryByText("Invoices needing review")).not.toBeInTheDocument();
  });

  it.each([
    ["not_configured", "Not configured"], ["not_applicable", "Not applicable (disabled)"],
    ["mock_demo", "Mock/Demo"], ["live_verification_pending", "Live verification pending"],
    ["verified", "Verified"], ["failed", "Failed"],
  ])("renders Sheets evidence %s as %s", async (state, label) => {
    mount(vi.fn().mockResolvedValueOnce(json(session)).mockResolvedValueOnce(json({ ...summary, sheets_evidence_state: state })));
    expect(await screen.findByText(label)).toBeInTheDocument();
  });
});

it("keeps task entry points ahead of diagnostics and links each operation by full identity", async () => {
  const invoice = "11111111-1111-4111-8111-111111111111";
  const run = "22222222-2222-4222-8222-222222222222";
  const effect = "a".repeat(64);
  const event = { occurred_at: "2026-08-30T11:00:00Z", actor_origin: "system", result: "accepted" };
  mount(vi.fn().mockResolvedValueOnce(json(session)).mockResolvedValueOnce(json({
    ...summary,
    recent_activity: [
      { ...event, event_id: "r", action: "processing.failed", invoice_id: invoice, run_id: run },
      { ...event, event_id: "e", action: "effect.synchronized", invoice_id: invoice, effect_id: effect },
      { ...event, event_id: "l", action: "login" },
    ],
  })));
  const review = await screen.findByRole("link", { name: "Open review queue" });
  const evidence = screen.getByText("Integration evidence");
  expect(review.compareDocumentPosition(evidence) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();
  expect(review).toHaveAttribute("href", "/review");
  expect(screen.getByRole("link", { name: "Open Automation Runs" })).toHaveAttribute("href", "/runs");
  expect(screen.getByRole("link", { name: "Inspect processing run" })).toHaveAttribute("href", `/runs?invoice=${invoice}&run=${run}`);
  expect(screen.getByRole("link", { name: "Inspect Sheets effect" })).toHaveAttribute("href", `/runs?invoice=${invoice}&effect=${effect}`);
  expect(screen.getByText("Login", { selector: "strong" }).closest("li")).not.toBeNull();
  expect(screen.getByText("Login", { selector: "strong" }).closest("li")?.querySelector("a")).toBeNull();
});
