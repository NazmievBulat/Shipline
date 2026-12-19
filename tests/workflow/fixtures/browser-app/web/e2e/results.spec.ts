import {expect, test} from "@playwright/test";

const id = "7";

test("results show a chart", async ({page}) => {
  await page.goto(`/results/${id}?tab=chart`);
  await expect(page.locator("svg")).toBeVisible();
});
