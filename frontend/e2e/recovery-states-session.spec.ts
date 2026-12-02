import { expect, test, type APIResponse } from "@playwright/test";
import type { DeletionStatus, InvoiceDetail } from "../src/api/generated";
import { openSafeInvoice, signIn } from "./fixtures";

for (const [title, previousOutcomeUnknown] of [
  ["session loss during deletion requires a new confirmation after sign-in", false],
  ["reauthentication preserves the original deletion request after an unknown outcome", true],
] as const) {
  test(title, async ({ page, context }) => {
    await signIn(page);
    await openSafeInvoice(page);
    const invoiceUrl = page.url();
    const invoicePath = `/api/v1${new URL(invoiceUrl).pathname}`;
    const before = await page.request.get(invoicePath);
    expect(before.status()).toBe(200);
    const invoice: InvoiceDetail = await before.json();

    const writes: Array<{ key?: string; etag?: string; body: string | null }> = [];
    let rejection: APIResponse | undefined;
    const authRejectedRequest = previousOutcomeUnknown ? 2 : 1;
    await page.route(url => url.pathname === invoicePath, async route => {
      const request = route.request();
      if (request.method() === "GET") return route.fallback();
      if (request.method() !== "DELETE") return route.abort();
      const headers = request.headers();
      writes.push({ key: headers["x-idempotency-key"], etag: headers["if-match"], body: request.postData() });
      if (previousOutcomeUnknown && writes.length === 1) {
        return route.fulfill({ status: 503, json: { code: "DATABASE_UNAVAILABLE", message: "Acknowledgement unavailable." } });
      }
      if (rejection && writes.length === authRejectedRequest) {
        return route.fulfill({ response: rejection });
      }
      if (previousOutcomeUnknown && writes.length === 3) {
        const receipt: DeletionStatus = {
          invoice_id: invoice.invoice_id, deletion_request_id: "f92071b3-ed05-4f09-a11d-726a4d147831",
          state: "deleted", remote_state_unknown: false,
        };
        return route.fulfill({ status: 202, json: receipt });
      }
      return route.abort();
    });

    await page.getByRole("button", { name: "Delete invoice", exact: true }).click();
    const dialog = page.getByRole("dialog", { name: "Delete local invoice content?" });
    const confirm = dialog.getByRole("button", { name: "Confirm deletion" });
    await expect(confirm).toBeDisabled();
    await dialog.getByRole("checkbox", { name: /I confirm deletion/ }).check();

    const checkStatus = page.getByRole("button", { name: "Check deletion status" });
    if (previousOutcomeUnknown) {
      await confirm.click();
      await expect(page.getByText(/deletion acknowledgement is unknown/i)).toBeVisible();
      await expect(checkStatus).toBeEnabled();
    }
    await context.clearCookies({ name: /^(?:invoiceflow_dev_session|__Host-invoiceflow_session)$/ });
    // Relay the real auth rejection of a read. The browser's DELETE never reaches the backend.
    const unauthorized = await page.request.get(invoicePath);
    expect(unauthorized.status()).toBe(401);
    expect(await unauthorized.json()).toMatchObject({ code: "SESSION_REQUIRED" });
    expect(writes).toHaveLength(authRejectedRequest - 1);
    rejection = unauthorized;
    const [denied] = await Promise.all([
      page.waitForResponse(response => new URL(response.url()).pathname === invoicePath && response.request().method() === "DELETE"),
      (previousOutcomeUnknown ? checkStatus : confirm).click(),
    ]);
    expect(denied.status()).toBe(401);
    await expect(page.getByRole("heading", { name: "Sign in", exact: true })).toBeVisible();
    await expect(page.getByLabel("Password", { exact: true })).toHaveValue("");
    await expect(dialog).toBeHidden();

    // Submit on the current page so pending in-memory state survives the sign-in transition.
    await page.getByLabel("Operator identifier").fill(process.env.INVOICEFLOW_DEMO_OPERATOR ?? "demo");
    await page.getByLabel("Password", { exact: true }).fill(process.env.INVOICEFLOW_DEMO_OPERATOR_PASSWORD!);
    await page.getByRole("button", { name: "Sign in", exact: true }).click();
    await expect(page).toHaveURL(invoiceUrl);
    await expect(page.getByRole("heading", { name: "Invoice details", exact: true })).toBeVisible();
    if (previousOutcomeUnknown) {
      await expect(checkStatus).toBeEnabled();
      await expect(page.getByRole("tab", { name: "Source" })).toBeHidden();
      expect(writes).toHaveLength(2);
      await checkStatus.click();
      await expect(page.getByRole("heading", { name: "Invoice deleted" })).toBeVisible();
      expect(writes).toEqual([writes[0], writes[0], writes[0]]);
    } else {
      await expect(page.getByRole("button", { name: "Delete invoice", exact: true })).toBeEnabled();
      await expect(checkStatus).toBeHidden();
      expect(writes).toHaveLength(1);
    }
    await expect(dialog).toBeHidden();
    expect(writes[0]).toMatchObject({ key: expect.any(String), etag: expect.any(String), body: expect.any(String) });

    const after = await page.request.get(invoicePath);
    expect(after.status()).toBe(200);
    expect(await after.json()).toMatchObject({
      invoice_id: invoice.invoice_id,
      state_axes: invoice.state_axes,
      current_revision_id: invoice.current_revision_id,
      approved_revision_id: invoice.approved_revision_id,
    });
  });
}
