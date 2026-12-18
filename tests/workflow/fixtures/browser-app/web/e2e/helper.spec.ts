import {test} from "@playwright/test";
import {open} from "./helpers";

test("results open through a helper", async ({page}) => {
  await open(page, process.env.RESULT_ID ?? "1");
  await page.getByRole("button").click();
});
