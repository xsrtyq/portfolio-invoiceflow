import { afterEach, expect, it, vi } from "vitest";
import "../api/client";
import { getResponseBody } from "../api/generated/core/request";
import { CsvService } from "../api/generated/services/CsvService";
import { InvoicesService } from "../api/generated/services/InvoicesService";

const id = "b36500ac-6518-49aa-8500-444415a107ea";

afterEach(() => vi.unstubAllGlobals());

it.each([
  { mime: "application/pdf", contentType: "Application/PDF", bytes: [0x25, 0x50, 0x44, 0x46, 0xff] },
  { mime: "image/jpeg", contentType: "image/jpeg", bytes: [0xff, 0xd8, 0x80, 0xff, 0xd9] },
  { mime: "image/png", contentType: "image/png", bytes: [0x89, 0x50, 0x4e, 0x47, 0x0d, 0x0a, 0x1a, 0x0a] },
  { mime: "text/csv", contentType: "Text/CSV; charset=UTF-8", bytes: [0xef, 0xbb, 0xbf, 0x41, 0x0d, 0x0a] },
])("returns the exact $mime bytes from the generated service", async ({ mime, contentType, bytes }) => {
  const downloadCsv = mime === "text/csv";
  const response = new Response(Uint8Array.from(bytes), { headers: { "Content-Type": contentType } });
  const fetchMock = vi.fn().mockResolvedValue(response);
  vi.stubGlobal("fetch", fetchMock);

  const blob = await (downloadCsv
    ? CsvService.downloadCsvSnapshot({ csvSnapshotId: id })
    : InvoicesService.getInvoiceDocument({ invoiceId: id }));

  expect(Object.prototype.toString.call(blob)).toBe("[object Blob]");
  expect(blob.type.split(";")[0]).toBe(mime);
  expect(Array.from(new Uint8Array(await blob.arrayBuffer()))).toEqual(bytes);
  expect(fetchMock).toHaveBeenCalledWith(
    downloadCsv ? "/api/v1/csv-snapshots/" + id + "/download" : "/api/v1/invoices/" + id + "/document",
    expect.objectContaining({ method: "GET", credentials: "same-origin" }),
  );
});

it.each([
  { code: "INVOICE_NOT_FOUND", contentType: "application/problem+json", status: 404 },
  { code: "ARTIFACT_EXPIRED", contentType: "application/json; charset=utf-8", status: 410 },
])("preserves the $code error body", async ({ code, contentType, status }) => {
  const body = { code, message: "Protected resource is unavailable" };
  vi.stubGlobal("fetch", vi.fn().mockResolvedValue(new Response(JSON.stringify(body), {
    status,
    headers: { "Content-Type": contentType },
  })));
  const request = status === 404
    ? InvoicesService.getInvoiceDocument({ invoiceId: id })
    : CsvService.downloadCsvSnapshot({ csvSnapshotId: id });
  await expect(request).rejects.toMatchObject({ name: "ApiError", status, body });
});

it("keeps empty bodies, text payloads and unsuccessful binary-labeled bodies on their existing paths", async () => {
  await expect(getResponseBody(new Response(null, {
    status: 204, headers: { "Content-Type": "text/csv" },
  }))).resolves.toBeUndefined();
  await expect(getResponseBody(new Response(Uint8Array.of(0x41)))).resolves.toBeUndefined();
  await expect(getResponseBody(new Response("plain text", {
    headers: { "Content-Type": "text/plain" },
  }))).resolves.toBe("plain text");
  await expect(getResponseBody(new Response("unavailable", {
    status: 503, headers: { "Content-Type": "text/csv" },
  }))).resolves.toBe("unavailable");
});

it("keeps document requests cancellable after fetch has started", async () => {
  let markStarted!: (signal: AbortSignal) => void;
  const started = new Promise<AbortSignal>((resolve) => { markStarted = resolve; });
  vi.stubGlobal("fetch", vi.fn((_url: string, options: RequestInit) => {
    const signal = options.signal;
    if (!signal) throw new Error("Missing fetch abort signal");
    markStarted(signal);
    return new Promise<Response>((_resolve, reject) => {
      signal.addEventListener("abort", () => reject(signal.reason), { once: true });
    });
  }));

  const request = InvoicesService.getInvoiceDocument({ invoiceId: id });
  const cancelled = expect(request).rejects.toMatchObject({ name: "CancelError" });
  const signal = await started;
  request.cancel();
  expect(signal.aborted).toBe(true);
  await cancelled;
});
