import {defineConfig} from "@playwright/test";

export default defineConfig({testDir: "e2e", use: {baseURL: "http://example-app.localhost:5173"}});
