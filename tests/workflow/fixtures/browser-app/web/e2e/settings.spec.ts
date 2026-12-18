import {test} from "@playwright/test";
import {visit} from "./helpers";

test("settings link to the profile", async ({page}) => {
  await visit(page, "/settings");
  await page.getByRole("link", {name: "Profile"}).click();
});
