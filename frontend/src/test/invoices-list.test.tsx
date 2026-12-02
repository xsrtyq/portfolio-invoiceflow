import { act, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { SessionProvider, useSession } from "../auth/SessionProvider";
import { InvoicesPage } from "../pages/InvoicesPage";

const session = { operator: { operator_id: "11111111-1111-4111-8111-111111111111", display_name: "Operator" }, csrf_token: "c".repeat(32), idle_expires_at: "2026-08-30T01:00:00Z", absolute_expires_at: "2026-08-30T08:00:00Z" };
const invoice = (name: string) => ({ invoice_id: name, display_identity: name, current_revision_id: "revision-1", approved_revision_id: null, vendor_name: null, invoice_number: null, state_axes: { lifecycle: "active", processing_state: "succeeded", review_state: "review_required", external_effect_state: "not_required" }, completed: false, created_at: "2026-01-01T00:00:00Z", updated_at: "2026-01-01T00:00:00Z" });
const json = (body: unknown, status = 200) => new Response(JSON.stringify(body), { status, headers: { "Content-Type": "application/json" } });
const page = (name: string, next: string | null = null) => json({ items: [invoice(name)], page: { next_cursor: next, page_size: 25 } });
function mount(fetcher: ReturnType<typeof vi.fn>) { vi.stubGlobal("fetch", fetcher); render(<SessionProvider><InvoicesPage /></SessionProvider>); }
afterEach(() => vi.unstubAllGlobals());

describe("invoice list", () => {
  it("uses the generated client and displays actual identity, revision and axes", async () => {
    const sessionResponse = json(session);
    const listResponse = page("invoice-one", "cursor-one");
    const readSession = vi.spyOn(sessionResponse, "json");
    const readList = vi.spyOn(listResponse, "json");
    const fetcher = vi.fn().mockResolvedValueOnce(sessionResponse).mockResolvedValueOnce(listResponse);
    mount(fetcher);
    // Authentication must commit before the list request can start.
    await act(async () => vi.waitFor(() => expect(readSession).toHaveResolved()));
    await act(async () => vi.waitFor(() => expect(readList).toHaveResolved()));
    expect(screen.getByRole("heading", { name: "invoice-one" })).toBeInTheDocument();
    expect(screen.getByText("revision-1")).toBeInTheDocument();
    const axes = screen.getByLabelText("Invoice state");
    expect(within(axes).getByText("review required")).toBeInTheDocument();
    expect(within(axes).getByText("Not required")).toBeInTheDocument();
    expect(screen.queryByRole("link", { name: /invoice-one/ })).not.toBeInTheDocument();
    expect(fetcher.mock.calls[1][0]).toContain("/api/v1/invoices?");
    expect(fetcher.mock.calls[1][1].credentials).toBe("same-origin");
  });
  it("navigates server cursors and resets them when filters change", async () => {
    const fetcher = vi.fn().mockResolvedValueOnce(json(session)).mockResolvedValueOnce(page("first", "next-token")).mockResolvedValueOnce(page("second")).mockResolvedValueOnce(page("filtered")); mount(fetcher);
    await screen.findByRole("heading", { name: "first" }); fireEvent.click(screen.getByRole("button", { name: "Next page" }));
    await screen.findByRole("heading", { name: "second" }); expect(fetcher.mock.calls[2][0]).toContain("cursor=next-token");
    fireEvent.change(screen.getByLabelText("Search invoices"), { target: { value: "Acme" } });
    fireEvent.change(screen.getByLabelText("Lifecycle"), { target: { value: "active" } });
    fireEvent.change(screen.getByLabelText("Processing state"), { target: { value: "succeeded" } });
    fireEvent.change(screen.getByLabelText("Review state"), { target: { value: "review_required" } });
    fireEvent.change(screen.getByLabelText("External effect state"), { target: { value: "ambiguous" } });
    fireEvent.click(screen.getByRole("button", { name: "Apply filters" })); await screen.findByRole("heading", { name: "filtered" });
    expect(fetcher.mock.calls[3][0]).toContain("q=Acme"); expect(fetcher.mock.calls[3][0]).toContain("lifecycle=active"); expect(fetcher.mock.calls[3][0]).not.toContain("cursor=");
    expect(fetcher.mock.calls[3][0]).toContain("processing_state=succeeded"); expect(fetcher.mock.calls[3][0]).toContain("review_state=review_required"); expect(fetcher.mock.calls[3][0]).toContain("external_effect_state=ambiguous");
    expect(screen.getByRole("button", { name: "Previous page" })).toBeDisabled();
  });
  it("discards a late response for the previous query", async () => {
    let resolveOld!: (value: Response) => void;
    const old = new Promise<Response>((resolve) => { resolveOld = resolve; });
    const fetcher = vi.fn().mockResolvedValueOnce(json(session)).mockReturnValueOnce(old).mockResolvedValueOnce(page("new-result")); mount(fetcher);
    await screen.findByRole("button", { name: "Apply filters" });
    fireEvent.change(screen.getByLabelText("Search invoices"), { target: { value: "new" } }); fireEvent.click(screen.getByRole("button", { name: "Apply filters" }));
    await screen.findByRole("heading", { name: "new-result" }); await act(async () => resolveOld(page("old-result")));
    expect(screen.queryByText("old-result")).not.toBeInTheDocument();
  });
  it("returns to the prior page using the original cursor", async () => {
    const fetcher = vi.fn().mockResolvedValueOnce(json(session)).mockResolvedValueOnce(page("first", "a")).mockResolvedValueOnce(page("second", "b")).mockResolvedValueOnce(page("third")).mockResolvedValueOnce(page("second-again", "b")); mount(fetcher);
    await screen.findByRole("heading", { name: "first" }); fireEvent.click(screen.getByRole("button", { name: "Next page" }));
    await screen.findByRole("heading", { name: "second" }); fireEvent.click(screen.getByRole("button", { name: "Next page" }));
    await screen.findByRole("heading", { name: "third" }); fireEvent.click(screen.getByRole("button", { name: "Previous page" }));
    await screen.findByRole("heading", { name: "second-again" }); expect(fetcher.mock.calls[4][0]).toContain("cursor=a");
  });
  it("shows a genuine empty result and safely retries errors", async () => {
    const failure = { code: "INVALID_CURSOR", message: "private details", request_id: "req-1" };
    const fetcher = vi.fn().mockResolvedValueOnce(json(session)).mockResolvedValueOnce(json(failure, 400)).mockResolvedValueOnce(json({items: [], page: {next_cursor: null, page_size: 25}})); mount(fetcher);
    const alert = await screen.findByRole("alert"); expect(within(alert).getByText("req-1")).toBeInTheDocument(); expect(screen.queryByText("private details")).not.toBeInTheDocument();
    fireEvent.click(within(alert).getByRole("button", { name: /retry/i })); await waitFor(() => expect(screen.getByText("No invoices found")).toBeInTheDocument());
  });
  it("discards a pending response when the session changes", async () => {
    function SignOut() { const { logout, status } = useSession(); return <><button type="button" onClick={() => void logout()}>Sign out test</button><span>{status}</span><InvoicesPage /></>; }
    let resolveList!: (value: Response) => void;
    const pending = new Promise<Response>((resolve) => { resolveList = resolve; });
    const fetcher = vi.fn().mockResolvedValueOnce(json(session)).mockReturnValueOnce(pending).mockResolvedValueOnce(new Response(null, { status: 204 }));
    vi.stubGlobal("fetch", fetcher); render(<SessionProvider><SignOut /></SessionProvider>);
    await waitFor(() => expect(fetcher).toHaveBeenCalledTimes(2));
    fireEvent.click(screen.getByRole("button", { name: "Sign out test" })); await screen.findByText("anonymous");
    await act(async () => resolveList(page("prior-session")));
    expect(screen.queryByRole("heading", { name: "prior-session" })).not.toBeInTheDocument();
  });
  it("clears the authenticated view when the list returns 401", async () => {
    function Status() { const { status } = useSession(); return <><span>{status}</span><InvoicesPage /></>; }
    const fetcher = vi.fn().mockResolvedValueOnce(json(session)).mockResolvedValueOnce(json({ code: "SESSION_EXPIRED" }, 401));
    vi.stubGlobal("fetch", fetcher); render(<SessionProvider><Status /></SessionProvider>);
    expect(await screen.findByText("anonymous")).toBeInTheDocument();
    expect(screen.queryByRole("heading", { name: "Invoices" })).not.toBeInTheDocument();
  });
});
