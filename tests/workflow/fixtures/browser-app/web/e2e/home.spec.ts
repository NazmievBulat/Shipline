import {expect, test} from "@playwright/test";

test("the home page greets", async ({page}) => {
  await page.goto("/");
  await expect(page.getByRole("heading")).toBeVisible();
});
