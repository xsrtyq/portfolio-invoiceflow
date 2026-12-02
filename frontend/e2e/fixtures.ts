import { expect, type Page } from "@playwright/test";

export const destinations = [
  ["Dashboard", "/"],
  ["Invoices", "/invoices"],
  ["Review Queue", "/review"],
  ["Automation Runs", "/runs"],
  ["Integrations", "/integrations"],
] as const;

export async function signIn(page: Page) {
  const password = process.env.INVOICEFLOW_DEMO_OPERATOR_PASSWORD;
  if (!password) throw new Error("Provide the synthetic operator password in INVOICEFLOW_DEMO_OPERATOR_PASSWORD");
  await page.goto("/");
  await page.getByLabel("Operator identifier").fill(process.env.INVOICEFLOW_DEMO_OPERATOR ?? "demo");
  await page.getByLabel("Password", { exact: true }).fill(password);
  await page.getByRole("button", { name: "Sign in", exact: true }).click();
  await expect(page.getByRole("heading", { name: "Dashboard", exact: true })).toBeVisible();
}

export async function openSafeInvoice(page: Page) {
  await page.getByRole("link", { name: "Invoices", exact: true }).click();
  const approved = page.getByRole("article").filter({ has: page.getByText("approved auto", { exact: true }) });
  await approved.getByRole("button", { name: /Contoso Stationery.*INV-3003/ }).click();
  await expect(page.getByRole("heading", { name: "Invoice details", exact: true })).toBeVisible();
}
