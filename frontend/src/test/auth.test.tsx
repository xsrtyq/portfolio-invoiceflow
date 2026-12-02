import { StrictMode } from "react";
import { act, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { MemoryRouter, Route, RouterProvider, Routes, createMemoryRouter } from "react-router-dom";
import { describe, expect, it, vi } from "vitest";

import { ApiFailure, apiRequest, businessMutation } from "../api/client";
import { appRoutes } from "../app/router";
import { SessionProvider, useSession } from "../auth/SessionProvider";
import { LoginPage, safeReturnTo } from "../pages/LoginPage";

const session = {
  operator: { operator_id: "11111111-1111-4111-8111-111111111111", display_name: "Local operator" },
  csrf_token: "c".repeat(32),
  idle_expires_at: "2026-08-30T01:00:00Z",
  absolute_expires_at: "2026-08-30T08:00:00Z",
};
const secondSession = {
  operator: { operator_id: "33333333-3333-4333-8333-333333333333", display_name: "New operator" },
  csrf_token: "d".repeat(32),
  idle_expires_at: "2026-08-30T01:00:00Z",
  absolute_expires_at: "2026-08-30T08:00:00Z",
};

function response(body: unknown, status = 200) {
  return Promise.resolve(new Response(status === 204 ? null : JSON.stringify(body), {
    status,
    headers: { "Content-Type": "application/json" },
  }));
}

function error(code: "SESSION_REQUIRED" | "SESSION_EXPIRED", status = 401) {
  return {
    code,
    message: "authentication required",
    request_id: "22222222-2222-4222-8222-222222222222",
    field_errors: [],
    retry: { disposition: "reauthenticate", retry_after_seconds: null },
    current_etag: null,
  };
}

function SessionRaceProbe() {
  const context = useSession();
  return <>
    <span data-testid="operator">{context.session?.operator.operator_id ?? context.status}</span>
    <button onClick={() => void context.login({ operator_identifier: "operator-b", password: "synthetic-password" })}>Login B</button>
    <button onClick={() => void context.refresh()}>Refresh</button>
    <button onClick={() => void context.logout()}>Logout</button>
  </>;
}

describe("session boundary", () => {
  it("accepts only allowlisted local return paths", () => {
    expect(safeReturnTo("/review")).toBe("/review");
    const invoice = "/invoices/53300000-0000-4000-8000-000000000001";
    expect(safeReturnTo(invoice)).toBe(invoice);
    expect(safeReturnTo(encodeURIComponent(invoice))).toBe(invoice);
    const review = "/review/53300000-0000-4000-8000-000000000001";
    expect(safeReturnTo(review)).toBe(review);
    expect(safeReturnTo(encodeURIComponent(review))).toBe(review);
    expect(safeReturnTo("/review/not-a-uuid")).toBe("/");
    expect(safeReturnTo(`${review}%0a`)).toBe("/");
    const run = "/runs?invoice=53300000-0000-4000-8000-000000000001&run=53300000-0000-4000-8000-000000000002";
    expect(safeReturnTo(encodeURIComponent(run))).toBe(run);
    expect(safeReturnTo(`${run}&next=https://evil.example`)).toBe("/");
    expect(safeReturnTo(`${invoice}%0a`)).toBe("/");
    expect(safeReturnTo("/invoices/not-a-uuid")).toBe("/");
    expect(safeReturnTo("https://evil.example")).toBe("/");
    expect(safeReturnTo("//evil.example")).toBe("/");
    expect(safeReturnTo("%2F%2Fevil.example")).toBe("/");
    expect(safeReturnTo("/invoices%3Fnext%3Dhttps%3A%2F%2Fevil.example")).toBe("/");
  });

  it("keeps the CSRF token in memory and never browser storage", async () => {
    vi.spyOn(globalThis, "fetch").mockImplementationOnce(() => response(session));
    function Probe() {
      const context = useSession();
      return <span>{context.session?.csrf_token ?? context.status}</span>;
    }
    render(<SessionProvider><Probe /></SessionProvider>);
    expect(await screen.findByText("c".repeat(32))).toBeInTheDocument();
    expect(localStorage.length).toBe(0);
    expect(sessionStorage.length).toBe(0);
  });

  it("renders login for an absent session without treating it as a product workspace", async () => {
    vi.spyOn(globalThis, "fetch").mockImplementationOnce(() => response(error("SESSION_REQUIRED"), 401));
    render(
      <SessionProvider>
        <MemoryRouter initialEntries={["/login?returnTo=%2Freview"]}>
          <Routes>
            <Route path="/login" element={<LoginPage />} />
            <Route path="/review" element={<h1>Review Queue</h1>} />
          </Routes>
        </MemoryRouter>
      </SessionProvider>,
    );
    expect(await screen.findByRole("heading", { name: "Sign in" })).toBeInTheDocument();
    expect(screen.queryByRole("navigation", { name: "Primary navigation" })).not.toBeInTheDocument();
  });

  it("returns to the same review invoice after signing in", async () => {
    const path = "/review/53300000-0000-4000-8000-000000000001";
    vi.spyOn(globalThis, "fetch")
      .mockImplementationOnce(() => response(error("SESSION_REQUIRED"), 401))
      .mockImplementationOnce(() => response(session));
    const router = createMemoryRouter([
      { path: "/login", element: <LoginPage /> },
      { path: "/review/:invoiceId", element: <h1>Review invoice</h1> },
    ], { initialEntries: [`/login?returnTo=${encodeURIComponent(path)}`] });
    render(<SessionProvider><RouterProvider router={router} /></SessionProvider>);
    await screen.findByRole("heading", { name: "Sign in" });
    fireEvent.change(screen.getByLabelText("Operator identifier"), { target: { value: "operator" } });
    fireEvent.change(screen.getByLabelText("Password"), { target: { value: "synthetic-password" } });
    fireEvent.click(screen.getByRole("button", { name: "Sign in" }));
    expect(await screen.findByRole("heading", { name: "Review invoice" })).toBeInTheDocument();
    expect(router.state.location.pathname).toBe(path);
  });

  it("redirects a protected route to login and renders the authenticated five-view shell", async () => {
    const fetchMock = vi.spyOn(globalThis, "fetch");
    fetchMock.mockImplementationOnce(() => response(error("SESSION_REQUIRED"), 401));
    const anonymousRouter = createMemoryRouter(appRoutes, { initialEntries: ["/review"] });
    const anonymous = render(
      <SessionProvider><RouterProvider router={anonymousRouter} /></SessionProvider>,
    );
    expect(await screen.findByRole("heading", { name: "Sign in" })).toBeInTheDocument();
    expect(anonymousRouter.state.location.pathname).toBe("/login");
    expect(anonymousRouter.state.location.search).toContain("returnTo=%2Freview");
    anonymous.unmount();

    fetchMock.mockImplementationOnce(() => response(session));
    const authenticatedRouter = createMemoryRouter(appRoutes, { initialEntries: ["/"] });
    render(<SessionProvider><RouterProvider router={authenticatedRouter} /></SessionProvider>);
    const navigation = await screen.findByRole("navigation", { name: "Primary navigation" });
    expect(within(navigation).getAllByRole("link")).toHaveLength(5);
    expect(screen.getByRole("heading", { name: "Dashboard" })).toBeInTheDocument();
  });

  it("does not expose login while the initial session request is unresolved", async () => {
    let resolveCurrent: ((value: Response) => void) | undefined;
    vi.spyOn(globalThis, "fetch").mockImplementationOnce(
      () => new Promise<Response>((resolve) => { resolveCurrent = resolve; }),
    );
    render(
      <SessionProvider>
        <MemoryRouter initialEntries={["/login"]}>
          <Routes>
            <Route path="/login" element={<LoginPage />} />
            <Route path="/" element={<h1>Dashboard</h1>} />
          </Routes>
        </MemoryRouter>
      </SessionProvider>,
    );
    expect(screen.getByRole("status")).toHaveTextContent("Checking session");
    expect(screen.queryByRole("button", { name: "Sign in" })).not.toBeInTheDocument();
    await waitFor(() => expect(resolveCurrent).toBeTypeOf("function"));
    await act(async () => resolveCurrent?.(new Response(JSON.stringify(session), {
      status: 200,
      headers: { "Content-Type": "application/json" },
    })));
    expect(await screen.findByRole("heading", { name: "Dashboard" })).toBeInTheDocument();
  });

  it("invalidates the in-memory session when an ordinary authenticated GET expires", async () => {
    const fetchMock = vi.spyOn(globalThis, "fetch");
    fetchMock.mockImplementationOnce(() => response(session));
    function Probe() {
      const context = useSession();
      return <span>{context.status}</span>;
    }
    render(<SessionProvider><Probe /></SessionProvider>);
    expect(await screen.findByText("authenticated")).toBeInTheDocument();
    fetchMock.mockImplementationOnce(() => response(error("SESSION_EXPIRED"), 401));
    await expect(apiRequest("/invoices")).rejects.toBeInstanceOf(ApiFailure);
    expect(await screen.findByText("anonymous")).toBeInTheDocument();
  });

  it("ignores an old generated-client 401 after a newer login establishes B", async () => {
    let resolveInitial!: (response: Response) => void;
    const fetchMock = vi.spyOn(globalThis, "fetch");
    fetchMock.mockImplementationOnce(() => new Promise<Response>((resolve) => { resolveInitial = resolve; }));
    fetchMock.mockImplementationOnce(() => response(secondSession));
    render(<SessionProvider><SessionRaceProbe /></SessionProvider>);
    fireEvent.click(screen.getByRole("button", { name: "Login B" }));
    await waitFor(() => expect(screen.getByTestId("operator")).toHaveTextContent(secondSession.operator.operator_id));
    await act(async () => resolveInitial(new Response(JSON.stringify(error("SESSION_EXPIRED")), {
      status: 401, headers: { "Content-Type": "application/json" },
    })));
    expect(screen.getByTestId("operator")).toHaveTextContent(secondSession.operator.operator_id);
  });

  it("keeps the second StrictMode initial session result when the abandoned first request expires", async () => {
    let resolveFirst!: (response: Response) => void;
    const fetchMock = vi.spyOn(globalThis, "fetch");
    fetchMock.mockImplementationOnce(() => new Promise<Response>((resolve) => { resolveFirst = resolve; }));
    fetchMock.mockImplementationOnce(() => response(secondSession));
    render(
      <StrictMode>
        <SessionProvider><SessionRaceProbe /></SessionProvider>
      </StrictMode>,
    );
    await waitFor(() => expect(screen.getByTestId("operator")).toHaveTextContent(secondSession.operator.operator_id));
    await act(async () => resolveFirst(new Response(JSON.stringify(error("SESSION_EXPIRED")), {
      status: 401, headers: { "Content-Type": "application/json" },
    })));
    expect(screen.getByTestId("operator")).toHaveTextContent(secondSession.operator.operator_id);
    expect(fetchMock).toHaveBeenCalledTimes(2);
  });

  it("ignores an old direct apiRequest 401 after a newer login establishes B", async () => {
    const fetchMock = vi.spyOn(globalThis, "fetch");
    fetchMock.mockImplementationOnce(() => response(session));
    let resolveRequest!: (response: Response) => void;
    fetchMock.mockImplementationOnce(() => new Promise<Response>((resolve) => { resolveRequest = resolve; }));
    fetchMock.mockImplementationOnce(() => response(secondSession));
    render(<SessionProvider><SessionRaceProbe /></SessionProvider>);
    await waitFor(() => expect(screen.getByTestId("operator")).toHaveTextContent(session.operator.operator_id));
    const oldRequest = apiRequest("/invoices").then(
      () => ({ error: null }),
      (error: unknown) => ({ error }),
    );
    fireEvent.click(screen.getByRole("button", { name: "Login B" }));
    await waitFor(() => expect(screen.getByTestId("operator")).toHaveTextContent(secondSession.operator.operator_id));
    await act(async () => resolveRequest(new Response(JSON.stringify(error("SESSION_EXPIRED")), {
      status: 401, headers: { "Content-Type": "application/json" },
    })));
    expect((await oldRequest).error).toBeInstanceOf(ApiFailure);
    expect(screen.getByTestId("operator")).toHaveTextContent(secondSession.operator.operator_id);
  });

  it("does not reuse a generation when a provider remounts", async () => {
    const fetchMock = vi.spyOn(globalThis, "fetch");
    let resolveOldRequest!: (response: Response) => void;
    fetchMock.mockImplementationOnce(() => new Promise<Response>((resolve) => { resolveOldRequest = resolve; }));
    const first = render(<SessionProvider><SessionRaceProbe /></SessionProvider>);
    first.unmount();
    fetchMock.mockImplementationOnce(() => response(secondSession));
    render(<SessionProvider><SessionRaceProbe /></SessionProvider>);
    await waitFor(() => expect(screen.getByTestId("operator")).toHaveTextContent(secondSession.operator.operator_id));
    await act(async () => resolveOldRequest(new Response(JSON.stringify(error("SESSION_EXPIRED")), {
      status: 401, headers: { "Content-Type": "application/json" },
    })));
    expect(screen.getByTestId("operator")).toHaveTextContent(secondSession.operator.operator_id);
  });

  it("ignores stale refresh and logout completion after a newer login", async () => {
    const fetchMock = vi.spyOn(globalThis, "fetch");
    fetchMock.mockImplementationOnce(() => response(session));
    let resolveRefresh!: (response: Response) => void;
    fetchMock.mockImplementationOnce(() => new Promise<Response>((resolve) => { resolveRefresh = resolve; }));
    fetchMock.mockImplementationOnce(() => response(secondSession));
    render(<SessionProvider><SessionRaceProbe /></SessionProvider>);
    await waitFor(() => expect(screen.getByTestId("operator")).toHaveTextContent(session.operator.operator_id));
    fireEvent.click(screen.getByRole("button", { name: "Refresh" }));
    fireEvent.click(screen.getByRole("button", { name: "Login B" }));
    await waitFor(() => expect(screen.getByTestId("operator")).toHaveTextContent(secondSession.operator.operator_id));
    await act(async () => resolveRefresh(new Response(JSON.stringify(error("SESSION_EXPIRED")), {
      status: 401, headers: { "Content-Type": "application/json" },
    })));
    expect(screen.getByTestId("operator")).toHaveTextContent(secondSession.operator.operator_id);

    let resolveLogout!: (response: Response) => void;
    fetchMock.mockImplementationOnce(() => new Promise<Response>((resolve) => { resolveLogout = resolve; }));
    fetchMock.mockImplementationOnce(() => response(session));
    fireEvent.click(screen.getByRole("button", { name: "Logout" }));
    fireEvent.click(screen.getByRole("button", { name: "Login B" }));
    await waitFor(() => expect(screen.getByTestId("operator")).toHaveTextContent(session.operator.operator_id));
    await act(async () => resolveLogout(new Response(null, { status: 204 })));
    expect(screen.getByTestId("operator")).toHaveTextContent(session.operator.operator_id);
  });

  it("logs out with CSRF but no business idempotency key and does not replay automatically", async () => {
    const fetchMock = vi.spyOn(globalThis, "fetch");
    fetchMock.mockImplementation((input, init) => {
      if (input === "/api/v1/session") {
        return init?.method === "DELETE" ? response(null, 204) : response(session);
      }
      if (input === "/api/v1/dashboard/summary") {
        return response({
          generated_at: "2026-11-29T12:00:00Z",
          counts: { review_required: 0, processing_or_recoverable: 0, approved: 0, external_action_required: 0 },
          unavailable_sections: [], recent_activity: [],
          extraction_evidence_state: "deterministic_demo", sheets_evidence_state: "not_configured",
        });
      }
      return Promise.reject(new Error(`Unexpected request: ${String(input)}`));
    });
    const testRouter = createMemoryRouter(appRoutes, { initialEntries: ["/"] });
    render(<SessionProvider><RouterProvider router={testRouter} /></SessionProvider>);
    fireEvent.click(await screen.findByRole("button", { name: "Sign out" }));
    expect(await screen.findByRole("heading", { name: "Sign in" })).toBeInTheDocument();
    const logoutRequests = fetchMock.mock.calls.filter(([url, init]) => url === "/api/v1/session" && init?.method === "DELETE");
    expect(logoutRequests).toHaveLength(1);
    const logoutRequest = logoutRequests[0][1];
    expect(logoutRequest?.method).toBe("DELETE");
    const headers = new Headers(logoutRequest?.headers);
    expect(headers.get("X-CSRF-Token")).toBe(session.csrf_token);
    expect(headers.has("X-Idempotency-Key")).toBe(false);
  });

  it("reuses a mutation key only after transport-unknown and never auto-replays on session expiry", async () => {
    const fetchMock = vi.spyOn(globalThis, "fetch");
    fetchMock.mockRejectedValueOnce(new TypeError("connection lost"));
    fetchMock.mockImplementationOnce(() => response({ accepted: true }));
    const reauthenticate = vi.fn();
    const attempt = businessMutation<{ accepted: boolean }>(
      "/invoices/example/approve",
      "csrf",
      { method: "POST" },
      reauthenticate,
    );
    await expect(attempt.execute()).rejects.toThrow("connection lost");
    expect(attempt.settled).toBe(false);
    const firstKey = new Headers(fetchMock.mock.calls[0][1]?.headers).get("X-Idempotency-Key");
    await expect(attempt.execute()).resolves.toEqual({ accepted: true });
    const secondKey = new Headers(fetchMock.mock.calls[1][1]?.headers).get("X-Idempotency-Key");
    expect(secondKey).toBe(firstKey);
    expect(attempt.settled).toBe(true);

    fetchMock.mockImplementationOnce(() => response(error("SESSION_EXPIRED"), 401));
    const expired = businessMutation("/invoices/example/reject", "csrf", { method: "POST" }, reauthenticate);
    await expect(expired.execute()).rejects.toBeInstanceOf(ApiFailure);
    expect(reauthenticate).toHaveBeenCalledOnce();
    expect(fetchMock).toHaveBeenCalledTimes(3);
    await act(async () => Promise.resolve());
    expect(fetchMock).toHaveBeenCalledTimes(3);
  });

  it("preserves mutation headers from records, tuples, and Headers while retaining a replay key", async () => {
    const fetchMock = vi.spyOn(globalThis, "fetch");
    fetchMock.mockImplementation(() => response({ accepted: true }));
    const headerInputs: HeadersInit[] = [
      { "If-Match": "record-etag", "Content-Type": "application/json" },
      [["If-Match", "tuple-etag"], ["Content-Type", "application/json"]],
      new Headers({ "If-Match": "headers-etag", "Content-Type": "application/json" }),
    ];

    for (const [index, input] of headerInputs.entries()) {
      const attempt = businessMutation<{ accepted: boolean }>(
        "/invoices/example/approve",
        `csrf-${index}`,
        { method: "POST", body: JSON.stringify({ approved: true }), headers: input },
        vi.fn(),
      );
      await expect(attempt.execute()).resolves.toEqual({ accepted: true });
      const firstHeaders = new Headers(fetchMock.mock.calls.at(-1)?.[1]?.headers);
      expect(firstHeaders.get("Accept")).toBe("application/json");
      expect(firstHeaders.get("Content-Type")).toBe("application/json");
      expect(firstHeaders.get("If-Match")).toBe(`${["record", "tuple", "headers"][index]}-etag`);
      expect(firstHeaders.get("X-CSRF-Token")).toBe(`csrf-${index}`);
      expect(firstHeaders.get("X-Idempotency-Key")).toBeTruthy();
    }

    const replay = businessMutation<{ accepted: boolean }>(
      "/invoices/example/approve",
      "csrf-replay",
      { method: "POST", headers: new Headers({ "If-Match": "replay-etag", "Content-Type": "application/json" }) },
      vi.fn(),
    );
    fetchMock.mockRejectedValueOnce(new TypeError("connection lost"));
    await expect(replay.execute()).rejects.toThrow("connection lost");
    const first = new Headers(fetchMock.mock.calls.at(-1)?.[1]?.headers);
    await expect(replay.execute()).resolves.toEqual({ accepted: true });
    const second = new Headers(fetchMock.mock.calls.at(-1)?.[1]?.headers);
    expect(second.get("X-Idempotency-Key")).toBe(first.get("X-Idempotency-Key"));
    expect(second.get("If-Match")).toBe("replay-etag");
    expect(second.get("X-CSRF-Token")).toBe("csrf-replay");
  });

  it("calls a business mutation authentication callback only for the current request generation", async () => {
    let resolveStale!: (response: Response) => void;
    const fetchMock = vi.spyOn(globalThis, "fetch");
    fetchMock.mockImplementationOnce(() => response(session));
    fetchMock.mockImplementationOnce(() => new Promise<Response>((resolve) => { resolveStale = resolve; }));
    fetchMock.mockImplementationOnce(() => response(secondSession));
    const onAuthenticationFailure = vi.fn();
    render(<SessionProvider><SessionRaceProbe /></SessionProvider>);
    await waitFor(() => expect(screen.getByTestId("operator")).toHaveTextContent(session.operator.operator_id));
    const stale = businessMutation("/invoices/example/approve", "csrf", { method: "POST" }, onAuthenticationFailure);
    const staleResult = stale.execute().catch((error: unknown) => error);
    fireEvent.click(screen.getByRole("button", { name: "Login B" }));
    await waitFor(() => expect(screen.getByTestId("operator")).toHaveTextContent(secondSession.operator.operator_id));
    await act(async () => resolveStale(new Response(JSON.stringify(error("SESSION_EXPIRED")), {
      status: 401, headers: { "Content-Type": "application/json" },
    })));
    expect(await staleResult).toBeInstanceOf(ApiFailure);
    expect(onAuthenticationFailure).not.toHaveBeenCalled();

    fetchMock.mockImplementationOnce(() => response(error("SESSION_EXPIRED"), 401));
    const current = businessMutation("/invoices/example/approve", "csrf", { method: "POST" }, onAuthenticationFailure);
    await expect(current.execute()).rejects.toBeInstanceOf(ApiFailure);
    expect(onAuthenticationFailure).toHaveBeenCalledOnce();
  });
});
