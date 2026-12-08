import { act, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { createMemoryRouter, RouterProvider } from "react-router-dom";
import { afterEach, describe, expect, it, vi } from "vitest";
import type { MockInstance } from "vitest";

import { createUploadAttempt } from "../api/upload";
import { appRoutes } from "../app/router";
import { SessionProvider } from "../auth/SessionProvider";
import { useSession } from "../auth/SessionProvider";
import { UploadProvider, useInvoiceUpload } from "../upload/UploadProvider";

const operatorA = "11111111-1111-4111-8111-111111111111";
const operatorB = "33333333-3333-4333-8333-333333333333";
const csrfA = "a".repeat(32);
const csrfB = "b".repeat(32);
const csrfA2 = "d".repeat(32);
const session = (operator_id: string, csrf_token: string, display_name: string) => ({
  operator: { operator_id, display_name }, csrf_token,
  idle_expires_at: "2026-08-30T01:00:00Z", absolute_expires_at: "2026-08-30T08:00:00Z",
});
const firstSession = session(operatorA, csrfA, "Operator A");
const secondSession = session(operatorB, csrfB, "Operator B");

const receipt = {
  invoice_id: "44444444-4444-4444-8444-444444444444",
  processing_intent_id: "55555555-5555-4555-8555-555555555555",
  run_id: "66666666-6666-4666-8666-666666666666",
  processing_state: "pending",
};
const requestError = (code: string, retry: { disposition: string; retry_after_seconds: number | null } = { disposition: "none", retry_after_seconds: null }) => ({
  code, message: "Request could not be completed", request_id: "77777777-7777-4777-8777-777777777777",
  field_errors: [], retry, current_etag: null,
});
const json = (body: unknown, status = 200) => Promise.resolve(new Response(status === 204 ? null : JSON.stringify(body), {
  status, headers: { "Content-Type": "application/json" },
}));
const nonJson = (status = 502) => Promise.resolve(new Response("upstream unavailable", { status, headers: { "Content-Type": "text/html" } }));

function setup(initial = "/invoices") {
  const router = createMemoryRouter(appRoutes, { initialEntries: [initial] });
  const view = render(<SessionProvider><RouterProvider router={router} /></SessionProvider>);
  return { router, ...view };
}
function file(name = "synthetic.pdf", type = "application/pdf", size = 8) {
  const result = new File([new Uint8Array(size).fill(1)], name, { type });
  // jsdom's File lacks stream(), which the generated client uses to distinguish
  // binary parts from JSON values. Supply the browser File method for this fixture.
  Object.defineProperty(result, "stream", {
    value: () => new ReadableStream({ start(controller) { controller.enqueue(new Uint8Array(size).fill(1)); controller.close(); } }),
  });
  return result;
}
function select(input: HTMLElement, ...files: File[]) {
  fireEvent.change(input, { target: { files } });
}
function picker() {
  const input = document.querySelector('input[type="file"]');
  if (!input) throw new Error("Upload file picker is missing");
  return input as HTMLInputElement;
}
type FetchMock = MockInstance<typeof fetch>;
function uploadAndSessionFetchMock() {
  const mock = vi.fn<typeof fetch>();
  vi.spyOn(globalThis, "fetch").mockImplementation((url, init) => {
    if (String(url).split("?", 1)[0] === "/api/v1/invoices" && (init?.method ?? "GET") === "GET") {
      return json({ items: [], page: { next_cursor: null, page_size: 25 } });
    }
    return mock(url, init);
  });
  return mock;
}

function uploadCalls(fetchMock: FetchMock) {
  return fetchMock.mock.calls.filter(([url, init]) => String(url).includes("/invoices") && init?.method === "POST");
}
function requestParts(call: ReturnType<typeof uploadCalls>[number]) {
  const init = call[1] as RequestInit;
  const headers = new Headers(init.headers);
  expect(headers.get("X-Idempotency-Key")).toMatch(/^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i);
  expect(headers.get("X-CSRF-Token")).toBeTruthy();
  expect(init.body).toBeInstanceOf(FormData);
  return { headers, body: init.body as FormData };
}
async function authenticated(fetchMock: FetchMock, state = firstSession) {
  fetchMock.mockImplementationOnce(() => json(state));
  expect(await screen.findByRole("heading", { name: "Upload invoice" })).toBeInTheDocument();
}

function UploadRaceProbe() {
  const sessionContext = useSession();
  const upload = useInvoiceUpload();
  return <>
    <span data-testid="operator">{sessionContext.session?.operator.operator_id ?? sessionContext.status}</span>
    <button onClick={() => upload.selectFiles([file("race.pdf")])}>Select upload</button>
    <button onClick={() => void upload.submit()}>Start upload</button>
    <button onClick={() => void sessionContext.login({ operator_identifier: "operator-b", password: "synthetic-password" })}>Login B</button>
  </>;
}

afterEach(() => vi.restoreAllMocks());

describe("single invoice upload recovery", () => {
  it("does not let a stale upload 401 clear a newer session", async () => {
    const fetchMock = uploadAndSessionFetchMock();
    fetchMock.mockImplementationOnce(() => json(firstSession));
    let resolveUpload!: (response: Response) => void;
    fetchMock.mockImplementationOnce(() => new Promise<Response>((resolve) => { resolveUpload = resolve; }));
    fetchMock.mockImplementationOnce(() => json(secondSession));
    render(<SessionProvider><UploadProvider><UploadRaceProbe /></UploadProvider></SessionProvider>);
    await waitFor(() => expect(screen.getByTestId("operator")).toHaveTextContent(operatorA));
    fireEvent.click(screen.getByRole("button", { name: "Select upload" }));
    fireEvent.click(screen.getByRole("button", { name: "Start upload" }));
    await waitFor(() => expect(uploadCalls(fetchMock)).toHaveLength(1));
    fireEvent.click(screen.getByRole("button", { name: "Login B" }));
    await waitFor(() => expect(screen.getByTestId("operator")).toHaveTextContent(operatorB));
    await act(async () => resolveUpload(new Response(JSON.stringify(requestError("SESSION_EXPIRED")), {
      status: 401, headers: { "Content-Type": "application/json" },
    })));
    expect(screen.getByTestId("operator")).toHaveTextContent(operatorB);
  });

  it("admits a PDF and sends the multipart command with session headers", async () => {
    const name = "invoice.pdf";
    const type = "application/pdf";
    const fetchMock = uploadAndSessionFetchMock();
    const { router } = setup();
    await authenticated(fetchMock);
    fetchMock.mockImplementationOnce(() => json(receipt, 202));
    select(picker(), file(name, type));
    fireEvent.click(screen.getByRole("button", { name: "Upload invoice" }));
    expect(await screen.findByText(receipt.invoice_id)).toBeInTheDocument();
    expect(screen.getByText(receipt.processing_intent_id)).toBeInTheDocument();
    expect(screen.getByText(receipt.run_id)).toBeInTheDocument();
    expect(screen.getByRole("heading", { name: /pending processing/i })).toBeInTheDocument();
    expect(screen.queryByText(/completed/i)).not.toBeInTheDocument();
    const call = uploadCalls(fetchMock)[0];
    const { headers, body } = requestParts(call);
    expect(headers.get("X-CSRF-Token")).toBe(csrfA);
    expect(body.get("document")).toBeInstanceOf(File);
    expect((body.get("document") as File).name).toBe(name);
    expect(router.state.location.pathname).toBe("/invoices");
  });

  it("rejects empty, multiple, unsupported and oversize selections without uploading", async () => {
    const fetchMock = uploadAndSessionFetchMock();
    setup();
    await authenticated(fetchMock);
    const input = picker();
    select(input);
    expect(fetchMock).toHaveBeenCalledTimes(1);
    select(input, file("a.pdf"), file("b.pdf"));
    expect(await screen.findByRole("alert")).toHaveTextContent(/exactly one/i);
    for (const [name, type] of [["bad.gif", "image/gif"], ["photo.jpg", "image/jpeg"], ["scan.png", "image/png"]]) {
      select(input, file(name, type));
      expect(await screen.findByRole("alert")).toHaveTextContent("Choose an unchanged sample PDF from this page.");
    }
    select(input, file("large.pdf", "application/pdf", 5 * 1024 * 1024 + 1));
    expect(await screen.findByRole("alert")).toHaveTextContent(/no larger than 5 MiB/i);
    expect(uploadCalls(fetchMock)).toHaveLength(0);
  });

  it("admits a file with zero bytes into selection feedback but never submits it", async () => {
    const fetchMock = uploadAndSessionFetchMock();
    const router = createMemoryRouter(appRoutes, { initialEntries: ["/invoices"] });
    render(<SessionProvider><RouterProvider router={router} /></SessionProvider>);
    fetchMock.mockImplementationOnce(() => json(firstSession));
    expect(await screen.findByRole("heading", { name: "Upload invoice" })).toBeInTheDocument();
    select(picker(), file("empty.pdf", "application/pdf", 0));
    expect(await screen.findByRole("alert")).toHaveTextContent(/non-empty/i);
    expect(screen.getByRole("button", { name: "Upload invoice" })).toBeDisabled();
    expect(uploadCalls(fetchMock)).toHaveLength(0);
  });

  it("coalesces a double click while the POST is pending and renders the accepted receipt", async () => {
    const fetchMock = uploadAndSessionFetchMock();
    const { router } = setup();
    await authenticated(fetchMock);
    let resolvePost!: (response: Response) => void;
    fetchMock.mockImplementationOnce(() => new Promise<Response>((resolve) => { resolvePost = resolve; }));
    select(picker(), file());
    const button = screen.getByRole("button", { name: "Upload invoice" });
    fireEvent.click(button);
    await screen.findByRole("status");
    fireEvent.click(button);
    expect(uploadCalls(fetchMock)).toHaveLength(1);
    const { headers } = requestParts(uploadCalls(fetchMock)[0]);
    await act(async () => resolvePost(new Response(JSON.stringify(receipt), { status: 202, headers: { "Content-Type": "application/json" } })));
    expect(await screen.findByText(receipt.invoice_id)).toBeInTheDocument();
    expect(screen.getByText(receipt.processing_intent_id)).toBeInTheDocument();
    expect(screen.getByText(receipt.run_id)).toBeInTheDocument();
    expect(screen.getByRole("heading", { name: /pending processing/i })).toBeInTheDocument();
    expect(screen.queryByText(/completed/i)).not.toBeInTheDocument();
    expect(router.state.location.pathname).toBe("/invoices");
    expect(headers.get("X-Idempotency-Key")).toBeTruthy();
  });

  it.each(["transport", "malformed response", "invalid 202 receipt"] as const)("keeps %s outcome unknown and retries the same file with the same UUID", async (failureKind) => {
    const fetchMock = uploadAndSessionFetchMock();
    const { router } = setup();
    await authenticated(fetchMock);
    fetchMock.mockImplementationOnce(() => {
      if (failureKind === "transport") return Promise.reject(new TypeError("lost"));
      if (failureKind === "invalid 202 receipt") return json({ invoice_id: "not-a-uuid" }, 202);
      return nonJson();
    });
    fetchMock.mockImplementationOnce(() => json(receipt, 202));
    const source = file("uncertain.pdf");
    select(picker(), source);
    fireEvent.click(screen.getByRole("button", { name: "Upload invoice" }));
    expect(await screen.findByRole("heading", { name: "Upload result unknown" })).toBeInTheDocument();
    const [first] = uploadCalls(fetchMock);
    const firstParts = requestParts(first);
    fireEvent.click(screen.getByRole("button", { name: "Retry same upload" }));
    expect(await screen.findByText(receipt.invoice_id)).toBeInTheDocument();
    const calls = uploadCalls(fetchMock);
    expect(calls).toHaveLength(2);
    const retry = requestParts(calls[1]);
    expect(retry.headers.get("X-Idempotency-Key")).toBe(firstParts.headers.get("X-Idempotency-Key"));
    expect(retry.body.get("document")).toBeInstanceOf(File);
    expect(retry.body.get("document")).toBe(source);
    expect(router.state.location.pathname).toBe("/invoices");
  });

  it.each([
    { initialFailure: "HTTP 500", status: 400, code: "INVALID_FIELD" },
    { initialFailure: "transport loss", status: 413, code: "FILE_LIMIT" },
    { initialFailure: "HTTP 500", status: 415, code: "UNSUPPORTED_MEDIA" },
  ])("keeps the original upload after $initialFailure and replay preflight $status $code", async ({ initialFailure, status, code }) => {
    const fetchMock = uploadAndSessionFetchMock();
    setup();
    await authenticated(fetchMock);
    fetchMock.mockImplementationOnce(() => initialFailure === "transport loss"
      ? Promise.reject(new TypeError("lost"))
      : json(requestError("INTERNAL_ERROR"), 500));
    fetchMock.mockImplementationOnce(() => json(requestError(code), status));
    fetchMock.mockImplementationOnce(() => json(receipt, 202));

    const source = file("uncertain.pdf");
    select(picker(), source);
    fireEvent.click(screen.getByRole("button", { name: "Upload invoice" }));
    expect(await screen.findByRole("heading", { name: "Upload result unknown" })).toBeInTheDocument();
    expect(uploadCalls(fetchMock)).toHaveLength(1);
    const key = requestParts(uploadCalls(fetchMock)[0]).headers.get("X-Idempotency-Key")!;

    fireEvent.click(screen.getByRole("button", { name: "Retry same upload" }));
    expect(await screen.findByRole("heading", { name: "Upload result unknown" })).toBeInTheDocument();
    expect(screen.getByText(key)).toBeInTheDocument();
    expect(screen.queryByLabelText("Invoice document", { selector: 'input[type="file"]' })).not.toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Choose another file" })).not.toBeInTheDocument();
    expect(uploadCalls(fetchMock)).toHaveLength(2);

    fireEvent.click(screen.getByRole("button", { name: "Retry same upload" }));
    expect(await screen.findByText(receipt.invoice_id)).toBeInTheDocument();
    const calls = uploadCalls(fetchMock);
    expect(calls).toHaveLength(3);
    for (const call of calls) {
      const { headers, body } = requestParts(call);
      expect(headers.get("X-Idempotency-Key")).toBe(key);
      expect(headers.get("X-CSRF-Token")).toBe(csrfA);
      expect(body.get("document")).toBe(source);
    }
  });

  it("keeps a receipt hash conflict definitive after an unknown upload outcome", async () => {
    const fetchMock = uploadAndSessionFetchMock();
    fetchMock.mockImplementationOnce(() => json(requestError("INTERNAL_ERROR"), 500));
    fetchMock.mockImplementationOnce(() => json(requestError("IDEMPOTENCY_CONFLICT"), 409));
    const attempt = createUploadAttempt(file(), operatorA);
    await expect(attempt.execute(csrfA)).resolves.toMatchObject({ kind: "unknown" });
    const conflict = { kind: "rejected", failure: { code: "IDEMPOTENCY_CONFLICT" } };
    await expect(attempt.execute(csrfA)).resolves.toMatchObject(conflict);
    await expect(attempt.execute(csrfA)).resolves.toMatchObject(conflict);
    expect(uploadCalls(fetchMock)).toHaveLength(2);
  });

  it.each([
    { status: 401, code: "SESSION_EXPIRED", replay: false },
    { status: 403, code: "CSRF_INVALID", replay: false },
    { status: 403, code: "CSRF_INVALID", replay: true },
  ])("does not auto-replay after $status $code (prior unknown: $replay); same operator login retries with fresh CSRF", async ({ status, code, replay }) => {
    const fetchMock = uploadAndSessionFetchMock();
    const { router } = setup();
    await authenticated(fetchMock);
    if (replay) fetchMock.mockImplementationOnce(() => json(requestError("INTERNAL_ERROR"), 500));
    fetchMock.mockImplementationOnce(() => json(requestError(code, { disposition: "reauthenticate", retry_after_seconds: null }), status));
    const source = file("same.pdf");
    select(picker(), source);
    fireEvent.click(screen.getByRole("button", { name: "Upload invoice" }));
    if (replay) {
      await screen.findByRole("heading", { name: "Upload result unknown" });
      fireEvent.click(screen.getByRole("button", { name: "Retry same upload" }));
    }
    expect(await screen.findByRole("heading", { name: "Sign in" })).toBeInTheDocument();
    const original = requestParts(uploadCalls(fetchMock)[0]);
    expect(router.state.location.pathname).toBe("/login");
    const priorRequests = replay ? 2 : 1;
    expect(uploadCalls(fetchMock)).toHaveLength(priorRequests);
    const refreshedSession = session(operatorA, csrfA2, "Operator A");
    fetchMock.mockImplementationOnce(() => json(refreshedSession)); // login
    fireEvent.change(screen.getByLabelText("Operator identifier"), { target: { value: "operator-a" } });
    fireEvent.change(screen.getByLabelText("Password"), { target: { value: "synthetic-password" } });
    fireEvent.click(screen.getByRole("button", { name: "Sign in" }));
    expect(await screen.findByRole("heading", { name: "Sign in to continue" })).toBeInTheDocument();
    expect(uploadCalls(fetchMock)).toHaveLength(priorRequests);
    if (replay) {
      fetchMock.mockImplementationOnce(() => json(requestError("FILE_LIMIT"), 413));
      fireEvent.click(screen.getByRole("button", { name: "Retry same upload" }));
      expect(await screen.findByRole("heading", { name: "Upload result unknown" })).toBeInTheDocument();
      expect(uploadCalls(fetchMock)).toHaveLength(priorRequests + 1);
    }
    fetchMock.mockImplementationOnce(() => json(receipt, 202));
    fireEvent.click(screen.getByRole("button", { name: "Retry same upload" }));
    expect(await screen.findByText(receipt.invoice_id)).toBeInTheDocument();
    const calls = uploadCalls(fetchMock);
    expect(calls).toHaveLength(priorRequests + (replay ? 2 : 1));
    for (const [index, call] of calls.entries()) {
      const { headers, body } = requestParts(call);
      expect(headers.get("X-CSRF-Token")).toBe(index < priorRequests ? csrfA : csrfA2);
      expect(headers.get("X-Idempotency-Key")).toBe(original.headers.get("X-Idempotency-Key"));
      expect(body.get("document")).toBe(source);
    }
  });

  it.each([
    [400, "INVALID_FIELD"],
    [409, "IDEMPOTENCY_CONFLICT"],
    [413, "FILE_LIMIT"],
    [415, "UNSUPPORTED_MEDIA"],
  ] as const)("shows structured %s %s rejection and requires an explicit new-file command", async (status, code) => {
    const fetchMock = uploadAndSessionFetchMock();
    setup();
    await authenticated(fetchMock);
    fetchMock.mockImplementationOnce(() => json(requestError(code), status));
    fetchMock.mockImplementationOnce(() => json(receipt, 202));
    select(picker(), file("rejected.pdf"));
    fireEvent.click(screen.getByRole("button", { name: "Upload invoice" }));
    expect(await screen.findByRole("heading", { name: "Upload rejected" })).toBeInTheDocument();
    expect(screen.getByText(code)).toBeInTheDocument();
    expect(screen.getByText("77777777-7777-4777-8777-777777777777")).toBeInTheDocument();
    expect(uploadCalls(fetchMock)).toHaveLength(1);
    fireEvent.click(screen.getByRole("button", { name: "Choose another file" }));
    select(picker(), file("replacement.pdf"));
    fireEvent.click(screen.getByRole("button", { name: "Upload invoice" }));
    expect(await screen.findByText(receipt.invoice_id)).toBeInTheDocument();
    const calls = uploadCalls(fetchMock);
    expect(calls).toHaveLength(2);
    const firstKey = requestParts(calls[0]).headers.get("X-Idempotency-Key");
    const next = requestParts(calls[1]);
    expect(next.headers.get("X-Idempotency-Key")).toMatch(/^[0-9a-f-]{36}$/i);
    expect(next.headers.get("X-Idempotency-Key")).not.toBe(firstKey);
    expect((next.body.get("document") as File).name).toBe("replacement.pdf");
  });

  it.each([429, 503])("waits for retry_after on %s and does not schedule a replay", async (status) => {
    const now = vi.spyOn(Date, "now").mockReturnValue(1_000);
    const fetchMock = uploadAndSessionFetchMock();
    const router = createMemoryRouter(appRoutes, { initialEntries: ["/invoices"] });
    render(<SessionProvider><RouterProvider router={router} /></SessionProvider>);
    fetchMock.mockImplementationOnce(() => json(firstSession));
    await screen.findByRole("heading", { name: "Upload invoice" });
    fetchMock.mockImplementationOnce(() => json({ ...requestError(status === 429 ? "UPLOAD_CAPACITY" : "DATABASE_UNAVAILABLE", { disposition: "retry_after", retry_after_seconds: 10 }) }, status));
    select(picker(), file());
    fireEvent.click(screen.getByRole("button", { name: "Upload invoice" }));
    expect(await screen.findByRole("button", { name: /Retry same upload in/i })).toBeDisabled();
    expect(uploadCalls(fetchMock)).toHaveLength(1);
    now.mockRestore();
  });

  it("keeps the original upload after database 503 backoff and a manually replayed preflight rejection", async () => {
    const fetchMock = uploadAndSessionFetchMock();
    setup();
    await authenticated(fetchMock);
    fetchMock.mockImplementationOnce(() => json(requestError("DATABASE_UNAVAILABLE", {
      disposition: "retry_after", retry_after_seconds: 1,
    }), 503));
    fetchMock.mockImplementationOnce(() => json(requestError("FILE_LIMIT"), 413));
    fetchMock.mockImplementationOnce(() => json(receipt, 202));

    const source = file("uncertain.pdf");
    vi.useFakeTimers();
    try {
      select(picker(), source);
      await act(async () => fireEvent.click(screen.getByRole("button", { name: "Upload invoice" })));
      const key = requestParts(uploadCalls(fetchMock)[0]).headers.get("X-Idempotency-Key")!;
      const waiting = screen.getByRole("button", { name: "Retry same upload in 1s" });
      expect(waiting).toBeDisabled();
      await act(async () => vi.advanceTimersByTimeAsync(750));
      expect(waiting).toBeDisabled();
      await act(async () => vi.advanceTimersByTimeAsync(250));
      const retry = screen.getByRole("button", { name: "Retry same upload" });
      expect(retry).toBeEnabled();
      expect(uploadCalls(fetchMock)).toHaveLength(1);

      await act(async () => fireEvent.click(retry));
      expect(screen.queryByRole("button", { name: "Choose another file" })).not.toBeInTheDocument();
      expect(screen.getByRole("heading", { name: "Upload result unknown" })).toBeInTheDocument();
      expect(screen.getByText(key)).toBeInTheDocument();
      expect(uploadCalls(fetchMock)).toHaveLength(2);

      await act(async () => fireEvent.click(screen.getByRole("button", { name: "Retry same upload" })));
      expect(screen.getByText(receipt.invoice_id)).toBeInTheDocument();
      const calls = uploadCalls(fetchMock);
      expect(calls).toHaveLength(3);
      for (const call of calls) {
        const { headers, body } = requestParts(call);
        expect(headers.get("X-Idempotency-Key")).toBe(key);
        expect(headers.get("X-CSRF-Token")).toBe(csrfA);
        expect(body.get("document")).toBe(source);
      }
    } finally {
      vi.useRealTimers();
    }
  });

  it.each([
    [429, "UPLOAD_CAPACITY"],
    [503, "STORAGE_UNAVAILABLE"],
  ])("keeps a replay preflight rejection definitive after %s %s", async (status, code) => {
    const fetchMock = uploadAndSessionFetchMock();
    fetchMock.mockImplementationOnce(() => json(requestError(code, {
      disposition: "retry_after", retry_after_seconds: 0,
    }), status));
    fetchMock.mockImplementationOnce(() => json(requestError("FILE_LIMIT"), 413));
    const attempt = createUploadAttempt(file(), operatorA);
    await expect(attempt.execute(csrfA)).resolves.toMatchObject({ kind: "retryable" });
    await expect(attempt.execute(csrfA)).resolves.toMatchObject({
      kind: "rejected", failure: { code: "FILE_LIMIT" },
    });
    expect(uploadCalls(fetchMock)).toHaveLength(2);
  });

  it("makes retry_after=0 immediately actionable without automatically replaying", async () => {
    const fetchMock = uploadAndSessionFetchMock();
    setup();
    await authenticated(fetchMock);
    fetchMock.mockImplementationOnce(() => json({ ...requestError("UPLOAD_CAPACITY", { disposition: "retry_after", retry_after_seconds: 0 }) }, 429));
    select(picker(), file());
    fireEvent.click(screen.getByRole("button", { name: "Upload invoice" }));
    const retry = await screen.findByRole("button", { name: /Retry same upload/ });
    await waitFor(() => expect(retry).toBeEnabled());
    expect(uploadCalls(fetchMock)).toHaveLength(1);
  });

  it("hides an in-memory attempt after switching operators and sends no request", async () => {
    const fetchMock = uploadAndSessionFetchMock();
    const { router } = setup();
    await authenticated(fetchMock);
    fetchMock.mockRejectedValueOnce(new TypeError("connection lost"));
    select(picker(), file("private-old.pdf"));
    fireEvent.click(screen.getByRole("button", { name: "Upload invoice" }));
    expect(await screen.findByRole("heading", { name: "Upload result unknown" })).toBeInTheDocument();
    const original = requestParts(uploadCalls(fetchMock)[0]);
    fetchMock.mockImplementationOnce(() => json(null, 204)); // logout
    fireEvent.click(screen.getByRole("button", { name: "Sign out" }));
    expect(await screen.findByRole("heading", { name: "Sign in" })).toBeInTheDocument();
    fetchMock.mockImplementationOnce(() => json(secondSession)); // login as another operator
    fireEvent.change(screen.getByLabelText("Operator identifier"), { target: { value: "operator-b" } });
    fireEvent.change(screen.getByLabelText("Password"), { target: { value: "synthetic-password" } });
    fireEvent.click(screen.getByRole("button", { name: "Sign in" }));
    expect(await screen.findByText(/available only to the operator/i)).toBeInTheDocument();
    expect(screen.queryByText(/private-old\.pdf/i)).not.toBeInTheDocument();
    expect(screen.queryByText(original.headers.get("X-Idempotency-Key")!)).not.toBeInTheDocument();
    expect(uploadCalls(fetchMock)).toHaveLength(1);
    expect(router.state.location.pathname).toBe("/invoices");
  });

  it("preserves an unknown attempt when navigating away and back", async () => {
    const fetchMock = uploadAndSessionFetchMock();
    const { router } = setup();
    await authenticated(fetchMock);
    fetchMock.mockRejectedValueOnce(new TypeError("connection lost"));
    select(picker(), file("nav.pdf"));
    fireEvent.click(screen.getByRole("button", { name: "Upload invoice" }));
    expect(await screen.findByRole("heading", { name: "Upload result unknown" })).toBeInTheDocument();
    const key = requestParts(uploadCalls(fetchMock)[0]).headers.get("X-Idempotency-Key");
    await act(async () => router.navigate("/review"));
    expect(await screen.findByRole("heading", { name: "Review Queue" })).toBeInTheDocument();
    await act(async () => router.navigate("/invoices"));
    expect(await screen.findByRole("heading", { name: "Upload result unknown" })).toBeInTheDocument();
    expect(screen.getByText(key!)).toBeInTheDocument();
    expect(uploadCalls(fetchMock)).toHaveLength(1);
  });

  it("keeps a timed-out upload unknown and retries the same file with the same key", async () => {
    vi.useFakeTimers();
    try {
      const fetchMock = uploadAndSessionFetchMock();
      const source = file("timeout.pdf");
      fetchMock.mockImplementationOnce((_input, init) => new Promise<Response>((_resolve, reject) => {
        init?.signal?.addEventListener("abort", () => reject(new DOMException("Aborted", "AbortError")), { once: true });
      }));
      fetchMock.mockImplementationOnce(() => json({ invoice_id: "invalid" }, 202));
      const attempt = createUploadAttempt(source, operatorA, 100);
      const first = attempt.execute(csrfA);
      for (let turn = 0; turn < 10 && fetchMock.mock.calls.length === 0; turn += 1) await Promise.resolve();
      const firstCall = uploadCalls(fetchMock)[0];
      const firstParts = requestParts(firstCall);
      await vi.advanceTimersByTimeAsync(100);
      await expect(first).resolves.toMatchObject({ kind: "unknown" });

      const second = attempt.execute(csrfA);
      await expect(second).resolves.toMatchObject({ kind: "unknown" });
      const calls = uploadCalls(fetchMock);
      expect(calls).toHaveLength(2);
      const retry = requestParts(calls[1]);
      expect(retry.headers.get("X-Idempotency-Key")).toBe(firstParts.headers.get("X-Idempotency-Key"));
      expect(retry.body.get("document")).toBe(source);
    } finally {
      vi.useRealTimers();
    }
  });
});
