import { expect, test } from "@playwright/test";

test("creates a workflow, reloads it, and inspects a persisted run", async ({ page }) => {
  const pageErrors = [];
  page.on("pageerror", (error) => pageErrors.push(error.message));

  await page.goto("/");
  await expect(page.getByRole("heading", { name: "Workflow studio" })).toBeVisible();
  await expect(page.getByRole("region", { name: "Workflow dependency graph" })).toBeVisible();

  await page.getByRole("button", { name: "New project", exact: true }).click();
  await page.getByLabel("Project name").fill("Browser test project");
  await page.getByRole("button", { name: "Create project", exact: true }).click();
  await expect(page.getByLabel("Current project").locator("option:checked")).toHaveText("Browser test project");

  await page.getByLabel("Select workflow").selectOption("");
  await page.getByLabel("Workflow name").fill("Browser workflow");
  await page.getByRole("button", { name: "Save workflow", exact: true }).click();
  await expect(page.getByText("Version 1", { exact: true })).toBeVisible();

  await page.reload();
  await page.getByLabel("Current project").selectOption({ label: "Browser test project" });
  await page.getByLabel("Select workflow").selectOption({ label: "Browser workflow · v1" });
  await expect(page.getByLabel("Workflow name")).toHaveValue("Browser workflow");
  await expect(page.getByRole("region", { name: "Workflow dependency graph" }).getByRole("button")).toHaveCount(3);

  const sample = "<img src=x onerror=window.injected=1> AgentOS";
  await page.getByLabel("Input text").fill(sample);
  await page.getByRole("button", { name: "Run workflow" }).click();
  await expect(page.getByRole("heading", { name: "Workflow runs" })).toBeVisible();

  const details = page.getByRole("region", { name: "Run details" });
  await expect(details.getByRole("button", { name: "Replay", exact: true })).toBeVisible();
  await expect(details.getByRole("heading", { name: "Task execution" })).toBeVisible();
  await expect(details.getByText("run.completed", { exact: true })).toBeVisible();
  await expect(details.locator("pre").filter({ hasText: sample })).toHaveCount(1);
  await expect(page.locator("img")).toHaveCount(0);
  expect(await page.evaluate(() => window.injected)).toBeUndefined();

  await page.getByRole("link", { name: "Benchmarks" }).click();
  await expect(page.getByRole("heading", { name: "Routing benchmarks" })).toBeVisible();
  await expect(page.getByRole("row", { name: /Adaptive \(LinUCB\)/ })).toBeVisible();

  expect(pageErrors).toEqual([]);
});

test("limits controls for viewer keys and removes the key from the signed-out tab", async ({ page, request }) => {
  const tokenResponse = await request.post("/api/v1/projects/default/tokens", { data: { role: "viewer" } });
  expect(tokenResponse.ok()).toBeTruthy();
  const { token } = await tokenResponse.json();

  await page.goto("/");
  await expect(page.getByRole("button", { name: "Save new version" })).toBeEnabled();

  await page.getByRole("button", { name: "API access" }).click();
  await page.getByLabel("API key", { exact: true }).fill(token);
  await page.getByRole("button", { name: "Apply key", exact: true }).click();
  await expect(page.getByRole("button", { name: "Save new version" })).toBeDisabled();
  await expect(page.getByRole("button", { name: "Run workflow" })).toBeDisabled();

  await page.getByRole("button", { name: "API access" }).click();
  await page.getByRole("button", { name: "Sign out", exact: true }).click();
  await expect(page.getByRole("button", { name: "Save new version" })).toBeEnabled();
  expect(await page.evaluate(() => sessionStorage.getItem("agentos-api-key"))).toBeNull();
  expect((await request.get("/api/v1/projects", { headers: { Authorization: "Bearer " + token } })).ok()).toBeTruthy();
});
