import { randomUUID } from "node:crypto";
import { resolve } from "node:path";
import { expect, test, type Locator, type Page } from "@playwright/test";
import AxeBuilder from "@axe-core/playwright";
import type { InvoiceDetail, InvoicePage, ReviewState, SheetsConfiguration, UpdateSheetsConfigurationRequest, UploadAccepted } from "../src/api/generated";
import { destinations, signIn } from "./fixtures";

async function expectNoSevereViolations(page: Page, state: string) {
  const result = await new AxeBuilder({ page }).analyze();
  const severe = result.violations.filter(violation => ["critical", "serious"].includes(violation.impact ?? ""));
  expect(severe.map(violation => ({ id: violation.id, nodes: violation.nodes.map(node => node.target) })), state).toEqual([]);
}

test("the five authenticated views have no serious or critical axe violations", async ({ page }) => {
  await signIn(page);
  for (const [name] of destinations) {
    await page.getByRole("link", { name, exact: true }).click();
    await expect(page.getByRole("heading", { name, exact: true })).toBeVisible();
    await expectNoSevereViolations(page, name);
  }
});

async function openReview(page: Page, storedState: ReviewState, invoiceNumber: string) {
  const listing = await page.request.get("/api/v1/invoices", { params: { review_state: storedState } });
  expect(listing.status()).toBe(200);
  const { items }: InvoicePage = await listing.json();
  const stored = items.find(item => item.invoice_number === invoiceNumber);
  if (!stored) throw new Error(`Missing synthetic ${storedState} invoice ${invoiceNumber}`);

  const path = `/api/v1/invoices/${stored.invoice_id}`;
  const response = await page.request.get(path);
  expect(response.status()).toBe(200);
  const original: InvoiceDetail = await response.json();
  const revision = original.current_revision;
  if (!revision) throw new Error("The synthetic invoice must have a current revision");
  const isDuplicate = storedState === "duplicate_confirmed";
  const possibleDuplicate = original.findings.find(finding => finding.finding_type === "possible_duplicate"
    && finding.revision_id === revision.revision_id);
  if (isDuplicate && !possibleDuplicate) throw new Error("The synthetic duplicate must have current evidence");
  const allowed = { allowed: true, reason_code: null };
  const pending: InvoiceDetail = {
    ...original, approved_revision_id: null, completed: false, external_effects: [],
    state_axes: { ...original.state_axes, review_state: "review_required", external_effect_state: "not_required" },
    findings: original.findings.map(finding => (isDuplicate && finding === possibleDuplicate
      ? { ...finding, disposition: "unresolved" } : finding)),
    action_eligibility: {
      ...original.action_eligibility, edit: allowed, reject: allowed,
      approve: isDuplicate ? { allowed: false, reason_code: "DUPLICATE_UNRESOLVED" } : allowed,
      resolve_duplicate: isDuplicate ? allowed : original.action_eligibility.resolve_duplicate,
    },
  };

  // The demo dependency has already finalized both invoices. Reopen the test projection in this browser only.
  const writes: string[] = [];
  await page.route(url => url.pathname === path || url.pathname.startsWith(`${path}/`), async route => {
    if (route.request().method() !== "GET") {
      writes.push(new URL(route.request().url()).pathname);
      return route.abort();
    }
    if (new URL(route.request().url()).pathname === path) {
      return route.fulfill({ headers: { etag: '"synthetic-pending-review"' }, json: pending });
    }
    return route.fallback();
  });
  await page.goto(`/review/${original.invoice_id}`);
  await expect(page.getByRole("heading", { name: original.display_identity, exact: true })).toBeVisible();
  return { original, writes };
}

async function expectFocusVisible(locator: Locator) {
  await expect(locator).toBeFocused();
  expect(await locator.evaluate(element => element.matches(":focus-visible"))).toBe(true);
  await expect(locator).toHaveCSS("outline-style", /^(auto|solid)$/);
}

async function expectNoHorizontalOverflow(page: Page) {
  expect(await page.evaluate(() => document.documentElement.scrollWidth)).toBeLessThanOrEqual(page.viewportSize()!.width);
}

const viewports = [
  { name: "desktop", width: 1280, height: 900 },
  { name: "narrow", width: 390, height: 844 },
] as const;

for (const { name, width, height } of viewports) {
  test.describe(`${name} keyboard and accessibility`, () => {
    test.use({ viewport: { width, height } });

    test("login and file selection remain usable by keyboard", async ({ page }) => {
      await page.goto("/");
      const signInButton = page.getByRole("button", { name: "Sign in", exact: true });
      const identifier = page.getByLabel("Operator identifier");
      const password = page.getByLabel("Password", { exact: true });
      await expect(signInButton).toBeVisible();
      await expectNoSevereViolations(page, "Sign in form");
      await page.keyboard.press("Tab");
      await expectFocusVisible(identifier);
      await identifier.fill(process.env.INVOICEFLOW_DEMO_OPERATOR ?? "demo");
      await page.keyboard.press("Tab");
      await expectFocusVisible(password);
      const secret = process.env.INVOICEFLOW_DEMO_OPERATOR_PASSWORD;
      if (!secret) throw new Error("Provide the synthetic operator password in INVOICEFLOW_DEMO_OPERATOR_PASSWORD");
      await password.fill(secret);
      await page.keyboard.press("Tab");
      await expectFocusVisible(signInButton);
      await page.keyboard.press("Enter");
      await expect(page.getByRole("heading", { name: "Dashboard", exact: true })).toBeVisible();

      await page.getByRole("link", { name: "Invoices", exact: true }).press("Enter");
      const uploadArea = page.getByRole("region", { name: "Upload invoice", exact: true });
      const file = uploadArea.getByRole("button", { name: "Invoice document", exact: true });
      const upload = uploadArea.getByRole("button", { name: "Upload invoice", exact: true });
      await expect(file).toHaveAccessibleDescription(/This demo only processes these three synthetic PDFs/);
      const [invalidChoice] = await Promise.all([page.waitForEvent("filechooser"), file.press("Enter")]);
      await invalidChoice.setFiles({ name: "unsupported.txt", mimeType: "text/plain", buffer: Buffer.from("synthetic") });
      await expect(uploadArea.getByRole("alert")).toHaveText("Choose an unchanged sample PDF from this page.");
      await expect(file).toHaveAttribute("aria-invalid", "true");
      await expect(file).toHaveAccessibleDescription(/Choose an unchanged sample PDF from this page/);
      await expect(upload).toBeDisabled();
      await expectNoSevereViolations(page, "File picker with validation error");

      const [validChoice] = await Promise.all([page.waitForEvent("filechooser"), file.press("Enter")]);
      await validChoice.setFiles(resolve("../backend/tests/fixtures/invoices/safe.pdf"));
      await expect(uploadArea.getByText("Selected: safe.pdf")).toBeVisible();
      await expect(uploadArea.getByRole("alert")).toBeHidden();
      await page.keyboard.press("Tab");
      await expectFocusVisible(upload);
      const receipt: UploadAccepted = {
        invoice_id: randomUUID(), processing_intent_id: randomUUID(), run_id: randomUUID(), processing_state: "pending",
      };
      await page.route(url => url.pathname === "/api/v1/invoices", route => route.request().method() === "POST"
        ? route.fulfill({ status: 202, json: receipt }) : route.fallback());
      await page.keyboard.press("Enter");
      const status = uploadArea.getByRole("status", { name: "Received — pending processing" });
      await expect(status).toContainText(receipt.invoice_id);
      await expectNoHorizontalOverflow(page);
    });

    test("review links validation to the field and keeps the source download usable when rendering fails", async ({ page }) => {
      await signIn(page);
      await page.route(url => /\/pdf\.worker[^/]*\.m?js$/.test(url.pathname)
        && !url.searchParams.has("url"), route => route.abort());
      const { original, writes } = await openReview(page, "approved_auto", "INV-3003");
      const fieldsTab = page.getByRole("tab", { name: "Fields and findings" });
      const sourceTab = page.getByRole("tab", { name: "Source and evidence" });
      const form = page.getByRole("form", { name: "Invoice fields" });
      if (name === "narrow") {
        await page.getByRole("button", { name: "Refresh review" }).focus();
        await page.keyboard.press("Tab");
        await expectFocusVisible(page.locator("summary").filter({ hasText: "Revision details" }));
        await page.keyboard.press("Tab");
        await expectFocusVisible(fieldsTab);
        await page.keyboard.press("ArrowRight");
        await expect(sourceTab).toBeFocused();
        await expect(sourceTab).toHaveAttribute("aria-selected", "true");
        await expect(form).toBeHidden();
      }

      const preview = page.getByRole("region", { name: "Original document" });
      await expect(preview.getByRole("alert")).toHaveText("PDF preview unavailable. Download the source document to open it.");
      const download = preview.getByRole("link", { name: "Download source document" });
      if (name === "narrow") await page.keyboard.press("Tab");
      else await download.focus();
      await expectFocusVisible(download);
      const [fallback] = await Promise.all([page.waitForEvent("download"), page.keyboard.press("Enter")]);
      expect(fallback.suggestedFilename()).toBe("invoice-source.pdf");
      expect(await fallback.failure()).toBeNull();
      await expectNoSevereViolations(page, "Source download fallback");

      if (name === "narrow") {
        await sourceTab.press("Home");
        await expect(fieldsTab).toBeFocused();
        await expect(fieldsTab).toHaveAttribute("aria-selected", "true");
        await expect(preview).toBeHidden();
      }
      const vendor = form.getByLabel("Vendor name", { exact: true });
      await expect(vendor).toHaveValue(original.vendor_name ?? "");
      await expect(page.getByRole("region", { name: "Findings", exact: true })).toBeVisible();
      await vendor.clear();
      await form.getByRole("button", { name: "Save revision" }).press("Enter");
      const summary = form.getByRole("alert");
      await expect(summary).toContainText("Check these invoice fields.");
      await expect(vendor).toHaveAttribute("aria-invalid", "true");
      await expect(vendor).toHaveAccessibleDescription("Enter a vendor name up to 500 characters.");
      await summary.getByRole("link", { name: "Vendor name", exact: true }).press("Enter");
      await expectFocusVisible(vendor);
      await expectNoSevereViolations(page, "Review form with linked validation error");
      await form.getByRole("button", { name: "Discard edits" }).press("Enter");
      await expect(vendor).toHaveValue(original.vendor_name ?? "");
      await expect(summary).toBeHidden();
      await expectNoHorizontalOverflow(page);
      expect(writes).toEqual([]);
    });

    for (const duplicate of [false, true]) {
      test(duplicate ? "both duplicate decisions have an accessible confirmation" : "approval and rejection have an accessible confirmation", async ({ page }) => {
        await signIn(page);
        const { original, writes } = await openReview(page, duplicate ? "duplicate_confirmed" : "approved_auto", "INV-3003");
        const actions = page.getByRole("region", { name: "Review actions" });
        if (duplicate) {
          await expect(actions.getByRole("button", { name: "Approve", exact: true })).toBeDisabled();
          const fields = page.getByRole("tabpanel", { name: "Fields and findings" });
          await expect(fields.getByText("Approval is blocked.", { exact: true })).toBeVisible();
          const findings = fields.getByRole("region", { name: "Findings", exact: true });
          await expect(findings).toContainText("possible duplicate requires review");
          await expect(findings.getByText("Blocks approval", { exact: true })).toBeVisible();
        }
        const choices = duplicate ? [
          { title: "Confirm duplicate", consequence: "prevents normal approval of this invoice", requiresReason: false },
          { title: "Mark as different invoice", consequence: "records your decision against the current duplicate evidence", requiresReason: true },
        ] : [
          { title: "Approve", consequence: "may allow configured downstream processing", requiresReason: false },
          { title: "Reject", consequence: "removes this invoice from normal review and approval", requiresReason: true },
        ];
        for (const { title, consequence, requiresReason } of choices) {
          const trigger = actions.getByRole("button", { name: title, exact: true });
          await trigger.press("Enter");
          const dialog = page.getByRole("dialog", { name: title, exact: true });
          await expect(dialog).toBeVisible();
          expect(original.display_identity).toMatch(/Contoso Stationery.*INV-3003/);
          await expect(dialog).toHaveAccessibleDescription(/Contoso Stationery.*INV-3003/);
          await expect(dialog).toHaveAccessibleDescription(new RegExp(consequence));
          const cancel = dialog.getByRole("button", { name: "Cancel", exact: true });
          const confirm = dialog.getByRole("button", { name: title, exact: true });
          await expectFocusVisible(cancel);
          if (requiresReason) {
            await expect(confirm).toBeDisabled();
            const reason = dialog.getByRole("textbox", { name: "Reason", exact: true });
            await reason.fill("Reviewed the source and finding.");
            await expect(confirm).toBeEnabled();
          } else {
            await page.keyboard.press("Tab");
            await expectFocusVisible(confirm);
          }
          await expectNoSevereViolations(page, title);
          await page.keyboard.press("Escape");
          await expect(dialog).toBeHidden();
          await expectFocusVisible(trigger);
        }
        await expectNoHorizontalOverflow(page);
        expect(writes).toEqual([]);
      });
    }

    test("Sheets mapping keeps keyboard focus through cancellation and confirmed replacement", async ({ page }) => {
      await signIn(page);
      await page.getByRole("link", { name: "Integrations", exact: true }).press("Enter");
      const panel = page.getByRole("region", { name: "Google Sheets" });
      await panel.getByRole("button", { name: "Edit Sheets configuration" }).press("Enter");
      const form = panel.getByRole("form", { name: "Edit Sheets configuration" });
      const mode = form.getByRole("combobox", { name: "Mode" });
      const spreadsheet = form.getByRole("textbox", { name: "Spreadsheet ID" });
      const worksheet = form.getByRole("textbox", { name: "Worksheet ID" });
      await expect(mode).toHaveValue("mock");
      await mode.focus();
      await page.keyboard.press("Tab");
      await expectFocusVisible(spreadsheet);
      await page.keyboard.press("Tab");
      await expectFocusVisible(worksheet);
      await page.keyboard.press("Tab");
      const mapping = form.getByRole("group", { name: "Column mapping" });
      await expectFocusVisible(mapping.getByRole("textbox", { name: "Invoice ID column" }));
      await expect(mapping.getByRole("textbox")).toHaveCount(10);
      const vendor = mapping.getByRole("textbox", { name: "Vendor name column" });
      await vendor.fill("vendor_test_column");
      await expectNoSevereViolations(page, "Google Sheets mapping form");

      const sheetsPath = "/api/v1/integrations/sheets";
      const current = await page.request.get(sheetsPath);
      expect(current.status()).toBe(200);
      const original: SheetsConfiguration = await current.json();
      if (!original.column_mapping) throw new Error("The demo Sheets configuration must have a saved column mapping");
      const replacement: SheetsConfiguration = {
        ...original, configuration_id: randomUUID(), version: original.version + 1,
        column_mapping: { ...original.column_mapping, vendor_name: "vendor_test_column" },
      };
      const writes: UpdateSheetsConfigurationRequest[] = [];
      let replaced = false;
      let sendReceipt!: () => void;
      const holdReceipt = new Promise<void>(resolve => { sendReceipt = resolve; });
      await page.route(url => url.pathname === sheetsPath, async route => {
        const request = route.request();
        if (request.method() === "GET") return replaced ? route.fulfill({ json: replacement }) : route.fallback();
        if (request.method() !== "PUT") return route.abort();
        writes.push(request.postDataJSON());
        await holdReceipt;
        replaced = true;
        return route.fulfill({ status: 200, json: replacement });
      });
      const save = form.getByRole("button", { name: "Save configuration", exact: true });
      await save.press("Enter");
      const dialog = panel.getByRole("dialog", { name: "Replace the enabled Sheets configuration?" });
      await expect(dialog).toHaveAccessibleDescription(/effects that have not been claimed are cancelled.*already claimed call may still finish.*outcomes stay recorded.*remote-write risk remains/);
      await expectFocusVisible(dialog.getByRole("button", { name: "Cancel", exact: true }));
      await expectNoSevereViolations(page, "Replacing Sheets mapping confirmation");
      await page.keyboard.press("Escape");
      await expect(dialog).toBeHidden();
      await expectFocusVisible(save);
      await expect(vendor).toHaveValue("vendor_test_column");
      expect(writes).toEqual([]);

      await save.press("Enter");
      await expectFocusVisible(dialog.getByRole("button", { name: "Cancel", exact: true }));
      await page.keyboard.press("Tab");
      await expectFocusVisible(dialog.getByRole("button", { name: "Confirm configuration change" }));
      const heading = panel.getByRole("heading", { name: "Google Sheets", exact: true });
      const status = panel.getByRole("status");
      try {
        await page.keyboard.press("Enter");
        await expect(dialog).toBeHidden();
        await expect(status).toHaveText("Sending Sheets request…");
        await expect(save).toBeDisabled();
        await expectFocusVisible(heading);
      } finally {
        sendReceipt();
      }
      await expect(status).toHaveText("Configuration saved.");
      await expect(form).toBeHidden();
      await expect(heading).toBeFocused();
      expect(writes).toEqual([{
        base_version: original.version, mode: "mock", enabled: true,
        target: original.target, column_mapping: replacement.column_mapping,
      }]);
      await expectNoHorizontalOverflow(page);
    });
  });
}
