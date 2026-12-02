import { expect, test } from "@playwright/test";
import type { AutomationRunPage, Health } from "../src/api/generated";
import { signIn } from "./fixtures";

test("database failure is distinct from empty run history and a filtered empty result", async ({ page }) => {
  await signIn(page);
  let databaseDown = true;
  const unavailable = { status: 503, json: {
    code: "DATABASE_UNAVAILABLE", message: "The database is unavailable.", field_errors: [],
  } };
  const empty: AutomationRunPage = { items: [], page: { page_size: 25, next_cursor: null } };
  await page.route(url => url.pathname === "/health", route => databaseDown ? route.fulfill(unavailable) : route.fallback());
  await page.route(url => url.pathname === "/api/v1/automation-runs", route =>
    route.fulfill(databaseDown ? unavailable : { json: empty }));

  await page.getByRole("link", { name: "Automation Runs", exact: true }).click();
  const history = page.getByRole("region", { name: "Run history" });
  await expect(page.getByRole("heading", { name: "Database unavailable" })).toBeVisible();
  await expect(history.getByRole("heading", { name: "Run history unavailable" })).toBeVisible();
  await expect(history.getByRole("heading", { name: "No automation runs yet" })).toBeHidden();

  databaseDown = false;
  await page.getByRole("button", { name: "Refresh system health" }).click();
  await history.getByRole("button", { name: "Refresh runs" }).click();
  await expect(page.getByRole("heading", { name: "Database unavailable" })).toBeHidden();
  await expect(history.getByRole("heading", { name: "No automation runs yet" })).toBeVisible();
  const filtered = page.waitForRequest(request => {
    const url = new URL(request.url());
    return url.pathname === "/api/v1/automation-runs" && url.searchParams.get("kind") === "processing";
  });
  await page.getByRole("combobox", { name: "Kind", exact: true }).selectOption("processing");
  await filtered;
  await expect(history.getByRole("heading", { name: "No matching runs" })).toBeVisible();
  await expect(history.getByRole("heading", { name: "No automation runs yet" })).toBeHidden();
});

test("worker degradation preserves run history when one attempt detail is unavailable", async ({ page }) => {
  await signIn(page);
  const historyResponse = await page.request.get("/api/v1/automation-runs?kind=processing");
  expect(historyResponse.status()).toBe(200);
  const history: AutomationRunPage = await historyResponse.json();
  const run = history.items.find(item => item.state === "succeeded");
  if (!run) throw new Error("The disposable demo must have a completed processing run");

  await page.route(url => url.pathname === "/health", async route => {
    const response = await route.fetch();
    expect(response.status()).toBe(200);
    const health: Health = await response.json();
    await route.fulfill({ response, json: { ...health, status: "degraded", worker: "stale" } });
  });
  const runPath = `/api/v1/automation-runs/${run.item_id}`;
  const isRunDetail = (url: URL) => url.pathname === runPath;
  await page.route(isRunDetail, route => route.fulfill({
    status: 503,
    json: { code: "DATABASE_UNAVAILABLE", message: "The current run is unavailable." },
  }));

  await page.goto(`/runs?invoice=${run.invoice_id}&run=${run.item_id}`);
  const list = page.getByRole("region", { name: "Run history" });
  const detail = page.getByRole("region", { name: "Selected operation" });
  await expect(page.getByText("Processing workers are degraded. Accepted work can remain queued while the service recovers.")).toBeVisible();
  await expect(list.getByRole("button", { name: "Inspect processing run" }).first()).toBeVisible();
  await expect(detail.getByRole("heading", { name: "Attempt detail unavailable" })).toBeVisible();
  await expect(detail.getByRole("link", { name: "Open affected invoice" })).toBeVisible();
  await expect(detail.getByRole("button", { name: "Retry processing" })).toBeHidden();

  await page.unroute(isRunDetail);
  await detail.getByRole("button", { name: "Refresh detail" }).click();
  const runDetails = detail.getByRole("region", { name: "Processing run details" });
  await expect(runDetails.getByText(run.item_id, { exact: true })).toBeVisible();
  await expect(detail.getByRole("heading", { name: "Attempt detail unavailable" })).toBeHidden();
  await expect(list.getByRole("button", { name: "Inspect processing run" }).first()).toBeVisible();
});
