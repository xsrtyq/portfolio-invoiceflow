import { defineConfig } from "@playwright/test";

const baseURL = process.env.INVOICEFLOW_E2E_BASE_URL ?? "http://127.0.0.1:5173";
const target = new URL(baseURL);
if (target.protocol !== "http:" || !["127.0.0.1", "localhost"].includes(target.hostname)
    || target.username || target.password || target.pathname !== "/" || target.search || target.hash) {
  throw new Error("InvoiceFlow E2E requires an isolated loopback app origin");
}

export default defineConfig({
  testDir: "./e2e",
  workers: 1,
  timeout: 30_000,
  projects: [
    { name: "demo", testMatch: "**/demo-workflows.spec.ts" },
    { name: "quality", testIgnore: "**/demo-workflows.spec.ts", dependencies: ["demo"] },
  ],
  use: {
    actionTimeout: 8_000,
    baseURL,
    browserName: "chromium",
    trace: "off",
    launchOptions: {
      executablePath: process.env.INVOICEFLOW_E2E_CHROMIUM,
    },
  },
});
