import { readFile } from "node:fs/promises";
import { expect, test } from "@playwright/test";
import type { CsvSnapshot, DeletionStatus } from "../src/api/generated";
import { openSafeInvoice, readSyntheticDemoInvoice, signIn } from "./fixtures";

// Browser-only projections: no shared invoice or artifact is mutated.
test("member deletion reports unfinished cleanup and an invalidated CSV cannot download", async ({ page, context }) => {
  await signIn(page);
  const invoicePage = await context.newPage();
  await invoicePage.goto("/");
  await openSafeInvoice(invoicePage);
  const { pathname } = new URL(invoicePage.url());
  const invoiceId = pathname.slice("/invoices/".length);
  const invoicePath = `/api/v1${pathname}`;
  const deletion: DeletionStatus = {
    invoice_id: invoiceId,
    deletion_request_id: "8dc60999-dc42-40cc-a3ec-f355c60f7b80",
    state: "deletion_pending",
    remote_state_unknown: false,
    failure_code: null,
  };
  const snapshot: CsvSnapshot = {
    csv_snapshot_id: "9f893e40-2210-44f1-83d3-6df4e0a461a1",
    state: "ready",
    selection_at: "2026-01-01T00:00:00Z",
    expires_at: "2026-01-01T00:15:00Z",
    row_count: 2,
  };
  let state: CsvSnapshot["state"] = "ready";
  let deletionRequests = 0;
  await invoicePage.route(url => url.pathname === invoicePath, async route => {
    if (route.request().method() === "GET" && deletion.state === "deleted") {
      return route.fulfill({ status: 404, json: { code: "INVOICE_DELETED", message: "Invoice deleted.", field_errors: [] } });
    }
    if (route.request().method() !== "DELETE") return route.fallback();
    deletionRequests += 1;
    state = "invalidated";
    return route.fulfill({ status: 202, json: deletion });
  });
  const replacement: CsvSnapshot = {
    ...snapshot, csv_snapshot_id: "db4bbc18-69df-44f0-b63d-b73a9314144f", row_count: 1, state: "generating",
  };
  let createRequests = 0;
  let downloadRequests = 0;
  await page.route(url => url.pathname === "/api/v1/csv-snapshots" || url.pathname.startsWith("/api/v1/csv-snapshots/"), async route => {
    const request = route.request();
    const path = new URL(request.url()).pathname;
    if (path.endsWith("/download")) {
      downloadRequests += 1;
      return route.abort();
    }
    if (path === "/api/v1/csv-snapshots" && request.method() === "POST") {
      createRequests += 1;
      return route.fulfill({ status: 202, json: createRequests === 1 ? snapshot : replacement });
    }
    if (path === `/api/v1/csv-snapshots/${snapshot.csv_snapshot_id}` && request.method() === "GET") {
      return route.fulfill({ json: { ...snapshot, state } satisfies CsvSnapshot });
    }
    if (path === `/api/v1/csv-snapshots/${replacement.csv_snapshot_id}` && request.method() === "GET") {
      return route.fulfill({ json: replacement });
    }
    return route.abort();
  });

  await page.getByRole("link", { name: "Integrations", exact: true }).click();
  const csv = page.getByRole("region", { name: "CSV snapshots" });
  await csv.getByRole("button", { name: "Create CSV snapshot" }).click();
  await expect(csv.getByRole("button", { name: "Download CSV" })).toBeVisible();

  await invoicePage.getByRole("button", { name: "Delete invoice", exact: true }).click();
  await invoicePage.getByRole("checkbox", { name: /I confirm deletion/ }).check();
  await invoicePage.getByRole("button", { name: "Confirm deletion", exact: true }).click();
  await expect(invoicePage.getByText("Local deletion is pending. Check status again.")).toBeVisible();
  expect(deletionRequests).toBe(1);
  await csv.getByRole("button", { name: "Refresh snapshot status" }).click();
  await expect(csv.getByRole("status").filter({ hasText: "Invalidated" })).toBeVisible();
  await expect(csv.getByRole("button", { name: "Download CSV" })).toHaveCount(0);
  await expect(csv.getByText(/Deletion of a member invoice invalidated the whole shared snapshot/i)).toBeVisible();
  await expect(csv.getByText(/Check the affected invoice for deletion progress/i)).toBeVisible();
  await expect(csv.getByText(/does not establish whether the protected artifact bytes have been removed/i)).toBeVisible();

  const status = invoicePage.getByRole("button", { name: "Check deletion status" });
  deletion.state = "deletion_failed";
  deletion.failure_code = "DELETION_FAILED";
  await status.click();
  await expect(invoicePage.getByText("Local removal has not finished. The server will retry; check status again.")).toBeVisible();
  await expect(invoicePage.getByText(/Local deletion completed/)).toBeHidden();
  await expect(csv.getByRole("button", { name: "Download CSV" })).toHaveCount(0);
  expect(deletionRequests).toBe(2);

  deletion.state = "deleted";
  deletion.failure_code = null;
  await status.click();
  const tombstone = invoicePage.getByRole("heading", { name: "Invoice deleted" });
  await expect(tombstone).toBeVisible();
  await expect(invoicePage.getByText(/Local deletion completed/)).toBeVisible();
  await expect(invoicePage.getByRole("tab", { name: "Source" })).toHaveCount(0);
  await expect(invoicePage.getByRole("heading", { name: "Current values" })).toHaveCount(0);
  expect(deletionRequests).toBe(3);
  await invoicePage.reload();
  await expect(tombstone).toBeVisible();
  await expect(invoicePage.getByText("INV-3003", { exact: true })).toHaveCount(0);
  await expect(invoicePage.getByRole("link", { name: "Download source document" })).toHaveCount(0);
  await invoicePage.close();

  await csv.getByRole("button", { name: "Create CSV snapshot" }).click();
  await expect(csv.getByText("Generating", { exact: true })).toBeVisible();
  await expect(csv.getByRole("button", { name: "Download CSV" })).toHaveCount(0);
  replacement.state = "ready";
  await expect(csv.getByText(replacement.csv_snapshot_id, { exact: true })).toBeVisible();
  await expect(csv.getByRole("button", { name: "Download CSV" })).toBeVisible({ timeout: 8_000 });
  expect(createRequests).toBe(2);
  expect(downloadRequests).toBe(0);
});

test("expired and failed CSV artifacts both give a fresh snapshot action", async ({ page }) => {
  await signIn(page);
  const base = "/api/v1/csv-snapshots";
  const ready: CsvSnapshot = {
    csv_snapshot_id: "139242e6-cc49-4de1-bc52-c0dd24753da5",
    selection_at: "2026-11-01T00:00:00Z", expires_at: "2026-11-01T00:15:00Z", row_count: 2, state: "ready",
  };
  const failed: CsvSnapshot = {
    ...ready, csv_snapshot_id: "4fb33c84-9fba-4a91-a512-2adcdcb9cae3", state: "failed", failure_code: "EXPORT_FAILED",
  };
  let expired = false;
  let creates = 0;
  await page.route(url => url.pathname === base || url.pathname.startsWith(`${base}/`), route => {
    const request = route.request();
    const path = new URL(request.url()).pathname;
    if (path === base && request.method() === "POST") {
      creates += 1;
      return route.fulfill({ status: 202, json: creates === 1 ? ready : failed });
    }
    if (path === `${base}/${ready.csv_snapshot_id}/download` && request.method() === "GET") {
      expired = true;
      return route.fulfill({ status: 410, json: { code: "ARTIFACT_EXPIRED", message: "The artifact expired.", field_errors: [] } });
    }
    if (path === `${base}/${ready.csv_snapshot_id}` && request.method() === "GET") {
      return route.fulfill({ json: { ...ready, state: expired ? "expired" : "ready" } satisfies CsvSnapshot });
    }
    if (path === `${base}/${failed.csv_snapshot_id}` && request.method() === "GET") {
      return route.fulfill({ json: failed });
    }
    return route.abort();
  });

  await page.getByRole("link", { name: "Integrations", exact: true }).click();
  const csv = page.getByRole("region", { name: "CSV snapshots" });
  const create = csv.getByRole("button", { name: "Create CSV snapshot" });
  const download = csv.getByRole("button", { name: "Download CSV" });
  await create.click();
  await download.click();
  await expect(csv.getByText("Expired", { exact: true })).toBeVisible();
  await expect(csv.getByText(/Create a new snapshot for a fresh download/i)).toBeVisible();
  await expect(csv.getByText("This state does not establish whether the protected artifact bytes have been removed.")).toBeVisible();
  await expect(download).toHaveCount(0);
  await create.click();
  await expect(csv.getByText("Failed", { exact: true })).toBeVisible();
  await expect(csv.getByText("Failure code EXPORT_FAILED")).toBeVisible();
  await expect(create).toBeEnabled();
  await expect(download).toHaveCount(0);
});

test("a durable CSV snapshot downloads approved rows without changing the recorded Sheets effect", async ({ page }) => {
  await signIn(page);
  const { detail, path } = await readSyntheticDemoInvoice(page);
  expect(detail.external_effects).toEqual([expect.objectContaining({ state: "succeeded" })]);
  await page.getByRole("link", { name: "Integrations", exact: true }).click();
  const sheets = page.getByRole("region", { name: "Google Sheets", exact: true });
  await expect(sheets.getByText("Mock/Demo", { exact: true })).toBeVisible();

  const writes: string[] = [];
  page.on("request", (request) => {
    const url = new URL(request.url());
    if (url.pathname.startsWith("/api/v1/") && ["POST", "PATCH", "PUT", "DELETE"].includes(request.method())) {
      writes.push(`${request.method()} ${url.pathname}`);
    }
  });
  const csv = page.getByRole("region", { name: "CSV snapshots" });
  await expect(csv.getByText(/leaves invoice approval and Google Sheets synchronization unchanged/i)).toBeVisible();
  const create = page.waitForResponse(response => response.request().method() === "POST"
    && new URL(response.url()).pathname === "/api/v1/csv-snapshots");
  await csv.getByRole("button", { name: "Create CSV snapshot" }).click();
  const response = await create;
  expect(response.status()).toBe(202);
  const snapshot: CsvSnapshot = await response.json();
  await expect(csv.getByText(snapshot.csv_snapshot_id, { exact: true })).toBeVisible();
  await expect(csv.getByRole("status")).toHaveText("Ready");

  const download = page.waitForEvent("download");
  await csv.getByRole("button", { name: "Download CSV" }).click();
  const artifact = await download;
  expect(artifact.suggestedFilename()).toBe("invoiceflow-snapshot.csv");
  const rows = (await readFile(await artifact.path(), "utf8")).trimEnd().split("\r\n");
  expect(rows[0]).toBe("\uFEFFinvoice_id,vendor_name,invoice_number,invoice_date,due_date,currency,subtotal,tax,total,approved_at");
  expect(rows.filter(row => row.startsWith(`${detail.invoice_id},`))).toEqual([expect.stringContaining(",Contoso Stationery,INV-3003,")]);

  const latest = await page.request.get(path);
  expect(latest.status()).toBe(200);
  expect(await latest.json()).toMatchObject({
    approved_revision_id: detail.approved_revision_id, external_effects: detail.external_effects,
  });
  await expect(sheets.getByText("Mock/Demo", { exact: true })).toBeVisible();
  expect(writes).toEqual(["POST /api/v1/csv-snapshots"]);
});
