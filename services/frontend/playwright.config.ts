import { defineConfig } from "@playwright/test";

/**
 * e2e в режиме fake: настоящий backend (scripts/e2e_backend.py — порты в памяти, фейковые
 * модели) + собранный frontend (`next start`). Браузер — системный Chrome (PW_CHROME) или
 * Chromium Playwright (`npx playwright install chromium`).
 */
const chrome = process.env.PW_CHROME;

export default defineConfig({
  testDir: "./e2e",
  timeout: 60_000,
  retries: process.env.CI ? 1 : 0,
  workers: 1,
  reporter: [["list"]],
  use: {
    baseURL: "http://127.0.0.1:3100",
    trace: "retain-on-failure",
    launchOptions: chrome ? { executablePath: chrome } : {},
  },
  webServer: [
    {
      command: "cd ../.. && uv run python scripts/e2e_backend.py --port 8100 --fixtures services/frontend/e2e/fixtures",
      url: "http://127.0.0.1:8100/health",
      reuseExistingServer: false,
      timeout: 120_000,
    },
    {
      command: "npx next start -p 3100 -H 127.0.0.1",
      url: "http://127.0.0.1:3100/api/health",
      env: { BACKEND_INTERNAL_URL: "http://127.0.0.1:8100", S3_PUBLIC_ENDPOINT: "http://127.0.0.1:8100" },
      reuseExistingServer: false,
      timeout: 120_000,
    },
  ],
});
