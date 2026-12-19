import type {Page} from "@playwright/test";
import {paths} from "../src/paths";

export async function open(page: Page, id: string) {
  await page.goto(paths.results(id));
}

export async function visit(page: Page, url: string) {
  await page.goto(url);
}
