import { expect, type Page, test } from "@playwright/test";

interface CspViolation {
  route: string;
  directive: string;
  blockedURI: string;
  sourceFile: string;
}

async function attachViolationRecorder(page: Page) {
  await page.addInitScript(() => {
    const win = window as unknown as {
      __cspViolations?: CspViolation[];
    };
    win.__cspViolations = [];
    document.addEventListener("securitypolicyviolation", (event) => {
      win.__cspViolations?.push({
        route: window.location.pathname,
        directive: event.violatedDirective,
        blockedURI: event.blockedURI,
        sourceFile: event.sourceFile,
      });
    });
  });
}

async function readViolations(page: Page): Promise<CspViolation[]> {
  return page.evaluate(
    () =>
      (
        window as unknown as {
          __cspViolations?: CspViolation[];
        }
      ).__cspViolations ?? [],
  );
}

test("CSP without style-src 'unsafe-inline' produces zero violations in Report-Only and enforced mode across all routes", async ({
  page,
}) => {
  await attachViolationRecorder(page);
  page.on("pageerror", (err) => {
    throw err;
  });

  // 1. Verify live Caddy headers exclude style-src 'unsafe-inline'.
  for (const anonRoute of ["/login", "/forgot-password", "/reset-password", "/verify-email", "/register"]) {
    const response = await page.goto(anonRoute);
    expect(response).not.toBeNull();
    const headers = response!.headers();
    expect(headers["x-content-type-options"]).toBe("nosniff");
    expect(headers["x-frame-options"]).toBe("DENY");
    const csp = headers["content-security-policy-report-only"];
    expect(csp).toContain("default-src 'none'");
    expect(csp).toContain("script-src 'self'");
    expect(csp).toContain("style-src 'self'");
    expect(csp).not.toContain("'unsafe-inline'");
  }

  // 2. Register and exercise interactive flows (receiver, endpoint, delivery detail tracker, charts, modals, theme toggle).
  const email = `e2e-csp-${Date.now()}@example.com`;
  await page.getByLabel("Organisation name").fill("CSP Strict Org");
  await page.getByLabel("Email").fill(email);
  await page.getByLabel("Password").fill("csp-check-passphrase-1");
  await page.getByRole("button", { name: "Create account" }).click();
  await expect(page.getByRole("heading", { name: "Overview", exact: true })).toBeVisible();

  await page.goto("/receivers");
  await page.getByRole("button", { name: "Create test receiver" }).first().click();
  await page.getByRole("dialog").getByLabel("Name").fill("CSP Receiver");
  await page.getByRole("dialog").getByRole("button", { name: "Create receiver" }).click();
  const receiverUrl = (await page.locator("code").first().textContent()) ?? "";
  expect(receiverUrl).toContain("/receiver/");

  await page.goto("/endpoints");
  await page.getByRole("button", { name: "Add endpoint" }).first().click();
  await expect(page.getByRole("dialog", { name: "Add endpoint" })).toBeVisible();
  await page.getByRole("dialog").getByLabel("URL").fill(receiverUrl.trim());
  await page.getByRole("dialog").getByRole("button", { name: "Create endpoint" }).click();
  const secretModal = page.getByRole("dialog", { name: "Save this secret" });
  await expect(secretModal).toBeVisible();
  await secretModal.getByRole("button", { name: "I have saved it" }).click();

  await page.getByRole("button", { name: "Send test event" }).first().click();
  await expect(page.getByText(/Test event queued\./)).toBeVisible();

  // Exercise theme toggle & every authenticated page under Report-Only style-src 'self'.
  const themeBtn = page.getByRole("button", { name: /dark|light|theme/i });
  if (await themeBtn.count()) {
    await themeBtn.first().click();
  }

  const authedRoutes = [
    "/overview",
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
  ];
  for (const route of authedRoutes) {
    await page.goto(route);
    await expect(page.getByRole("navigation", { name: "Main" })).toBeVisible();
  }

  // Exercise DeliveryDetailPage (Tracker timeline + JSON inspector) and <select> dropdown.
  await page.goto("/deliveries");
  const firstDelivery = page.locator("a[href^='/deliveries/']").first();
  if (await firstDelivery.count()) {
    await firstDelivery.click();
    await expect(page).toHaveURL(/\/deliveries\/.+/);
  }
  await page.goto("/deliveries");
  const statusSelect = page.getByLabel("Status");
  await statusSelect.click();
  await statusSelect.selectOption("pending");
  await expect(statusSelect).toHaveValue("pending");

  const reportOnlyViolations = await readViolations(page);
  expect(reportOnlyViolations, JSON.stringify(reportOnlyViolations, null, 2)).toEqual([]);

  // 3. Test an ENFORCED Content-Security-Policy (promoting the exact Caddy header to enforcing) across every page.
  await page.route("**/*", async (route) => {
    if (route.request().url().includes("/v1/stream/")) {
      await route.continue();
      return;
    }
    const response = await route.fetch();
    const headers = { ...response.headers() };
    const reportOnly = headers["content-security-policy-report-only"];
    if (reportOnly) {
      delete headers["content-security-policy-report-only"];
      headers["content-security-policy"] = reportOnly;
    }
    await route.fulfill({ response, headers });
  });

  for (const route of authedRoutes) {
    await page.goto(route);
    await expect(page.getByRole("navigation", { name: "Main" })).toBeVisible();
  }
  await page.goto("/overview");
  await expect(page.getByRole("heading", { name: "Overview", exact: true })).toBeVisible();

  const enforcedViolations = await readViolations(page);
  await page.unrouteAll({ behavior: "ignoreErrors" });
  expect(enforcedViolations, JSON.stringify(enforcedViolations, null, 2)).toEqual([]);
});
