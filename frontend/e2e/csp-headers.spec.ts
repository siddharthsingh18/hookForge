import { expect, test } from "@playwright/test";

test("edge security headers are present and the dashboard produces zero CSP report-only violations", async ({
  page,
}) => {
  const violations: Array<{ directive: string; blockedURI: string; sourceFile: string }> = [];

  await page.addInitScript(() => {
    const win = window as unknown as {
      __cspViolations?: Array<{ directive: string; blockedURI: string; sourceFile: string }>;
    };
    win.__cspViolations = [];
    document.addEventListener("securitypolicyviolation", (event) => {
      win.__cspViolations?.push({
        directive: event.violatedDirective,
        blockedURI: event.blockedURI,
        sourceFile: event.sourceFile,
      });
    });
  });

  page.on("pageerror", (err) => {
    throw err;
  });

  const response = await page.goto("/register");
  expect(response).not.toBeNull();
  const headers = response!.headers();
  expect(headers["x-content-type-options"]).toBe("nosniff");
  expect(headers["x-frame-options"]).toBe("DENY");
  expect(headers["content-security-policy-report-only"]).toContain("default-src 'none'");
  expect(headers["content-security-policy-report-only"]).toContain("script-src 'self'");

  const email = `e2e-csp-${Date.now()}@example.com`;
  await page.getByLabel("Organisation name").fill("CSP Check Org");
  await page.getByLabel("Email").fill(email);
  await page.getByLabel("Password").fill("csp-check-passphrase-1");
  await page.getByRole("button", { name: "Create account" }).click();
  await expect(page.getByRole("heading", { name: "Overview", exact: true })).toBeVisible();

  for (const route of [
    "/endpoints",
    "/deliveries",
    "/dead-letter",
    "/live",
    "/receivers",
    "/api-keys",
    "/audit-logs",
    "/usage",
    "/team",
    "/account",
  ]) {
    await page.goto(route);
    await expect(page.getByRole("navigation", { name: "Main" })).toBeVisible();
  }

  // Trigger <select> SVG chevron & base-select picker opening on /deliveries and modal on /endpoints.
  await page.goto("/deliveries");
  const statusSelect = page.getByLabel("Status");
  await statusSelect.click();
  await statusSelect.selectOption("pending");
  await expect(statusSelect).toHaveValue("pending");

  await page.goto("/endpoints");
  await page.getByRole("button", { name: "Add endpoint" }).first().click();
  await expect(page.getByRole("dialog", { name: "Add endpoint" })).toBeVisible();

  const recorded = await page.evaluate(
    () =>
      (
        window as unknown as {
          __cspViolations?: Array<{ directive: string; blockedURI: string; sourceFile: string }>;
        }
      ).__cspViolations ?? [],
  );
  expect(recorded).toEqual(violations);
});
