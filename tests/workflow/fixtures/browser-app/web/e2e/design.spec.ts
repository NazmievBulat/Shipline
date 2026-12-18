import {expect, test} from "@playwright/test";

test("the design page shows buttons", async ({page}) => {
  await page.goto("/design/buttons.html");
  await expect(page.locator("button")).toBeVisible();
});
