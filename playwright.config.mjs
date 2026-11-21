import { mkdtempSync, rmSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";

import { defineConfig, devices } from "@playwright/test";

const port = Number(process.env.AGENTOS_BROWSER_TEST_PORT ?? 8741);
if (!Number.isInteger(port) || port < 1 || port > 65535) {
  throw new Error("AGENTOS_BROWSER_TEST_PORT must be a valid TCP port");
}

const tempDir = mkdtempSync(join(tmpdir(), "agentos-playwright-"));
process.once("exit", () => rmSync(tempDir, { recursive: true, force: true }));
const baseURL = "http://127.0.0.1:" + port;

export default defineConfig({
  testDir: "./tests/browser",
  workers: 1,
  use: { baseURL, trace: "retain-on-failure" },
  projects: [{ name: "chromium", use: { ...devices["Desktop Chrome"] } }],
  webServer: {
    command: "python -m uvicorn main:app --host 127.0.0.1 --port " + port,
    url: baseURL + "/health",
    reuseExistingServer: false,
    env: {
      AGENTOS_DATABASE_URL: join(tempDir, "browser.sqlite3"),
      AGENTOS_LEGACY_DATABASE: join(tempDir, "legacy.sqlite3"),
      AGENTOS_EMBEDDED_WORKERS: "2",
      AGENTOS_REQUIRE_AUTH: "false",
      AGENTOS_ALLOW_REGISTRATION: "false",
      AGENTOS_API_KEY: "",
    },
  },
});
