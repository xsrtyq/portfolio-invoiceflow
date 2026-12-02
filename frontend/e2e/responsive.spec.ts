import { expect, test } from "@playwright/test";
import AxeBuilder from "@axe-core/playwright";
import { destinations, openSafeInvoice, signIn } from "./fixtures";

const narrow = { width: 390, height: 844 };

test("the five views stay within the narrow viewport", async ({ page }) => {
  await page.setViewportSize(narrow);
  await signIn(page);
  for (const [name] of destinations) {
    await page.getByRole("link", { name, exact: true }).click();
    await expect(page.getByRole("heading", { name, exact: true })).toBeVisible();
    expect(await page.evaluate(() => document.documentElement.scrollWidth)).toBeLessThanOrEqual(narrow.width);
  }
});

for (const [name, viewport] of [["desktop", { width: 1280, height: 900 }], ["narrow", narrow]] as const) {
  test(`${name} deletion confirmation is accessible and restores focus after keyboard cancellation`, async ({ page }) => {
    await page.setViewportSize(viewport);
    await signIn(page);
    await openSafeInvoice(page);
    const trigger = page.getByRole("button", { name: "Delete invoice", exact: true });
    await trigger.press("Enter");
    const dialog = page.getByRole("dialog", { name: "Delete local invoice content?" });
    const confirm = dialog.getByRole("button", { name: "Confirm deletion" });
    await expect(dialog).toBeFocused();
    await expect(confirm).toBeDisabled();
    await expect(dialog).toHaveAccessibleDescription(/Contoso Stationery.*INV-3003.*external copies/i);
    const result = await new AxeBuilder({ page }).include("dialog[open]").analyze();
    const severe = result.violations.filter(violation => ["serious", "critical"].includes(violation.impact ?? ""));
    expect(severe.map(violation => ({ id: violation.id, nodes: violation.nodes.map(node => node.target) }))).toEqual([]);

    await page.keyboard.press("Tab");
    await expect(dialog.getByRole("checkbox", { name: /I accept local-only deletion/ })).toBeFocused();
    await page.keyboard.press("Tab");
    const consent = dialog.getByRole("checkbox", { name: /I confirm deletion/ });
    await expect(consent).toBeFocused();
    await page.keyboard.press("Space");
    await expect(confirm).toBeEnabled();
    await page.keyboard.press("Escape");
    await expect(dialog).toBeHidden();
    await expect(trigger).toBeFocused();
  });
}
