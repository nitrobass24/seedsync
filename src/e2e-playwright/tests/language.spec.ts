import { test, expect } from "./fixtures";
import { SidebarPage } from "./pages/sidebar.page";

test.describe("Language Switching", () => {
  let sidebar: SidebarPage;

  test.beforeEach(async ({ page }) => {
    sidebar = new SidebarPage(page);
    await page.goto("/dashboard");
    await expect(sidebar.languageSelect).toHaveValue("en");
  });

  test("switching to French translates the UI and survives a reload", async ({
    page,
  }) => {
    await expect(sidebar.settingsLink).toHaveText("Settings");

    await sidebar.languageSelect.selectOption("fr");
    await expect(sidebar.settingsLink).toHaveText("Réglages");
    await expect(page.locator("html")).toHaveAttribute("lang", "fr");

    await page.reload();
    await expect(sidebar.languageSelect).toHaveValue("fr");
    await expect(sidebar.settingsLink).toHaveText("Réglages");
  });
});
