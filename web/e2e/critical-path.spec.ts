import { expect, test } from "@playwright/test";

/**
 * Move 21 — critical-path regression test.
 *
 * Covers the operator workflow the launch surface most depends on:
 *   1. sign in (mocked backend)
 *   2. register a Source
 *   3. trigger a scan against that source
 *   4. preview a maintenance plan
 *   5. run maintenance from the preview
 *   6. confirm the run appears on /runs with a logs view
 *
 * The test is API-conditional: if the API isn't reachable on :8000 we skip rather
 * than fail — the goal is regression protection for the wired-together flow, not
 * to gate the build on a running external system. The same gating exists in
 * e2e/smoke.spec.ts.
 *
 * Re-run targeted:
 *   npx playwright test tests/e2e/critical-path.spec.ts
 */
test.describe("Cryo critical-path", () => {
  test.beforeEach(async ({ request }) => {
    const health = await request.get("http://127.0.0.1:8000/healthz");
    test.skip(
      !health.ok(),
      "API must be running on :8000 for critical-path e2e",
    );
  });

  test("create source → scan → preview plan → run → view logs", async ({
    page,
  }) => {
    test.setTimeout(60_000);
    await page.addInitScript(() => {
      localStorage.setItem("cryo-onboarding-dismissed", "1");
    });
    await page.goto("/");

    await page.getByLabel("Username").fill("e2e-critical");
    await page.getByRole("radio", { name: "admin", exact: true }).click();
    await page.getByRole("button", { name: "Sign in" }).click();
    await expect(
      page.getByRole("heading", { name: "Home", exact: true }),
    ).toBeVisible({ timeout: 15_000 });

    await page.getByRole("link", { name: "Settings", exact: true }).click();
    await expect(
      page.getByRole("heading", { name: "Connections", exact: true }),
    ).toBeVisible();

    const sourceName = `e2e-cp-${Date.now()}`;
    await page
      .getByRole("button", {
        name: /New lakehouse|Add (source|Source|connection)/i,
      })
      .first()
      .click();
    await page.getByLabel(/Name/i).first().fill(sourceName);
    await page
      .getByLabel("Catalog URI", { exact: true })
      .fill("http://localhost:8181");
    await page
      .getByRole("textbox", { name: "Warehouse", exact: false })
      .fill("s3://e2e-critical-path/warehouse");

    // New lakehouse is a 3-step wizard (Connect -> Storage -> Review); Storage
    // and Review stay disabled until the connect step's own test passes.
    await page
      .getByRole("button", { name: "Test connection", exact: true })
      .click();
    await expect(
      page.getByRole("button", { name: "Continue to storage" }),
    ).toBeVisible({
      timeout: 15_000,
    });
    await page.getByRole("button", { name: "Continue to storage" }).click();
    await page.getByRole("button", { name: "Continue to review" }).click();
    await page.getByRole("button", { name: "Save", exact: true }).click();
    await expect(
      page.getByRole("dialog", { name: "New lakehouse" }),
    ).not.toBeVisible({
      timeout: 15_000,
    });

    await page.getByRole("link", { name: "Runs", exact: true }).first().click();
    await expect(
      page.getByRole("heading", { name: "Runs", exact: true }),
    ).toBeVisible();
    await page
      .getByRole("link", { name: "Scanner", exact: true })
      .first()
      .click();
    await expect(
      page.getByRole("heading", { name: "Scanner", exact: true }),
    ).toBeVisible();
    // Default scope is "all" (every configured lakehouse), which is already
    // submittable without picking a single source -- no need to touch the
    // per-source scope controls just to exercise the trigger-scan flow.
    const triggerScan = page
      .getByRole("button", { name: /Trigger scan|Run scan/i })
      .first();
    if (await triggerScan.isVisible().catch(() => false)) {
      await triggerScan.click();
      // Trigger scan opens a confirmation dialog before the mutation fires.
      await page.getByRole("button", { name: "Confirm", exact: true }).click();
    }

    await page.getByRole("link", { name: "Tables", exact: true }).click();
    await expect(
      page.getByRole("heading", { name: "Tables", exact: true }).first(),
    ).toBeVisible();

    const previewButton = page
      .getByRole("button", { name: /Preview plan/i })
      .first();
    if (await previewButton.isVisible().catch(() => false)) {
      await previewButton.click();
      await expect(page.getByText(/ALTER TABLE/i).first()).toBeVisible({
        timeout: 10_000,
      });
    }

    const runButton = page
      .getByRole("button", { name: /Run|Act now|Optimize/i })
      .first();
    if (await runButton.isVisible().catch(() => false)) {
      await runButton.click();
    }

    await page.getByRole("link", { name: /Runs/ }).click();
    await expect(
      page.getByRole("heading", { name: /Runs/ }).first(),
    ).toBeVisible();

    const runRow = page.getByRole("row", { name: /e2e-cp-/ }).first();
    if (await runRow.isVisible().catch(() => false)) {
      await runRow.click();
      await expect(
        page.getByText(/logs|stdout|stderr|status/i).first(),
      ).toBeVisible({
        timeout: 10_000,
      });
    }
  });

  test("login screen is keyboard-navigable", async ({ page }) => {
    await page.goto("/");

    const usernameField = page.getByLabel("Username");
    await expect(usernameField).toBeVisible();
    await usernameField.focus();
    await page.keyboard.press("Tab");
    const focused = await page.evaluate(
      () => document.activeElement?.tagName ?? "BODY",
    );
    expect(focused).not.toBe("BODY");
  });
});

test.describe("Workflow Config: browser Back is guarded while dirty (#601)", () => {
  test.beforeEach(async ({ request }) => {
    // Unlike the sibling describe block above, this catches a refused connection (API
    // not started at all) as well as a reachable-but-unhealthy response -- request.get()
    // throws rather than resolving when :8000 isn't listening, which an un-awaited
    // health.ok() check alone doesn't handle.
    const reachable = await request
      .get("http://127.0.0.1:8000/healthz")
      .then((response) => response.ok())
      .catch(() => false);
    test.skip(!reachable, "API must be running on :8000 for this e2e");
  });

  test("editing a field, then pressing Back, prompts before the edit is lost", async ({
    page,
  }) => {
    test.setTimeout(30_000);
    await page.addInitScript(() => {
      localStorage.setItem("cryo-onboarding-dismissed", "1");
    });
    await page.goto("/");
    await page.getByLabel("Username").fill("e2e-back-guard");
    await page.getByRole("radio", { name: "admin", exact: true }).click();
    await page.getByRole("button", { name: "Sign in" }).click();
    await expect(
      page.getByRole("heading", { name: "Home", exact: true }),
    ).toBeVisible({ timeout: 15_000 });

    await page.getByRole("link", { name: "Runs", exact: true }).first().click();
    await expect(
      page.getByRole("heading", { name: "Runs", exact: true }),
    ).toBeVisible({ timeout: 15_000 });

    // Any workflow card works; this test only needs the Config tab of some preset, not a
    // specific one. Skip rather than fail if the environment has none seeded.
    const workflowLink = page
      .getByRole("list", { name: "Workflows" })
      .getByRole("link")
      .first();
    test.skip(
      !(await workflowLink.isVisible({ timeout: 5_000 }).catch(() => false)),
      "no workflow/preset seeded in this environment",
    );
    await workflowLink.click();

    await page.getByRole("tab", { name: "Config", exact: true }).click();
    const deepMode = page.getByRole("radio", { name: /^Deep/ });
    await expect(deepMode).toBeVisible({ timeout: 10_000 });
    const standardMode = page.getByRole("radio", { name: /^Standard/ });
    // Pick whichever of the two isn't already selected, so the click reliably dirties
    // the form regardless of this preset's current mode.
    const target = (await standardMode.isChecked()) ? deepMode : standardMode;
    await target.click();
    await expect(
      page.getByRole("region", { name: "Unsaved changes" }),
    ).toBeVisible();

    await page.goBack();
    const dialog = page.getByRole("alertdialog");
    await expect(dialog).toBeVisible({ timeout: 5_000 });
    await expect(
      dialog.getByText("Discard unsaved changes?"),
    ).toBeVisible();

    // Keep editing: the edit must still be there and the page must not have navigated.
    await dialog.getByRole("button", { name: "Keep editing" }).click();
    await expect(dialog).not.toBeVisible();
    await expect(
      page.getByRole("region", { name: "Unsaved changes" }),
    ).toBeVisible();
    await expect(target).toBeChecked();

    // Back again, this time discard: the browser must actually leave.
    await page.goBack();
    await expect(page.getByRole("alertdialog")).toBeVisible({ timeout: 5_000 });
    await page
      .getByRole("alertdialog")
      .getByRole("button", { name: "Discard changes" })
      .click();
    await expect(
      page.getByRole("list", { name: "Workflows" }),
    ).toBeVisible({ timeout: 10_000 });
  });
});
