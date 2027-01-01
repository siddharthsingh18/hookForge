import crypto from "node:crypto";
import fs from "node:fs/promises";
import { expect, test } from "@playwright/test";

function base32ToBytes(input: string): Buffer {
  const alphabet = "ABCDEFGHIJKLMNOPQRSTUVWXYZ234567";
  const cleaned = input.replace(/=+$/g, "").replace(/\s+/g, "").toUpperCase();
  let bits = 0;
  let value = 0;
  const out: number[] = [];
  for (const ch of cleaned) {
    const idx = alphabet.indexOf(ch);
    if (idx === -1) throw new Error(`Invalid base32 character: ${ch}`);
    value = (value << 5) | idx;
    bits += 5;
    if (bits >= 8) {
      out.push((value >>> (bits - 8)) & 0xff);
      bits -= 8;
    }
  }
  return Buffer.from(out);
}

function generateTotp(secretB32: string, atMs = Date.now()): string {
  const counter = Math.floor(atMs / 1000 / 30);
  const msg = Buffer.alloc(8);
  msg.writeBigUInt64BE(BigInt(counter), 0);
  const hmac = crypto.createHmac("sha1", base32ToBytes(secretB32)).update(msg).digest();
  const offset = hmac[hmac.length - 1]! & 0x0f;
  const binary =
    ((hmac[offset]! & 0x7f) << 24) |
    ((hmac[offset + 1]! & 0xff) << 16) |
    ((hmac[offset + 2]! & 0xff) << 8) |
    (hmac[offset + 3]! & 0xff);
  return String(binary % 1_000_000).padStart(6, "0");
}

test("Phase 1 hardening flows: scoped API keys, masked headers, 410 re-enable, audit export, usage, MFA, and expired auth links", async ({
  page,
}) => {
  const email = `e2e-p1-${Date.now()}@example.com`;
  const password = "phase1-e2e-strong-passphrase";

  await test.step("register account", async () => {
    await page.goto("/register");
    await page.getByLabel("Organisation name").fill("Hardening E2E Org");
    await page.getByLabel("Email").fill(email);
    await page.getByLabel("Password").fill(password);
    await page.getByRole("button", { name: "Create account" }).click();
    await expect(page.getByRole("heading", { name: "Overview", exact: true })).toBeVisible();
  });

  await test.step("create and edit scoped API key with expiry, rate limit, and CIDR allowlist", async () => {
    await page.getByRole("link", { name: "API keys" }).click();
    await page.getByRole("button", { name: "Create API key" }).first().click();

    const dialog = page.getByRole("dialog", { name: "Create API key" });
    await dialog.getByLabel("Name").fill("e2e-ingest-key");
    await dialog.getByLabel(/endpoints:read/).check();
    await dialog.getByLabel("Expires in (days)").fill("45");
    await dialog.getByLabel("Rate limit (requests per second)").fill("120");
    await dialog.getByLabel("IP / CIDR allowlist").fill("198.51.100.0/24");
    await dialog.getByRole("button", { name: "Create key" }).click();

    const secretDialog = page.getByRole("dialog", { name: "Save this API key" });
    await expect(secretDialog.getByTestId("secret-value")).toContainText("rly_");
    await secretDialog.getByRole("button", { name: "I have saved it" }).click();

    const row = page.getByRole("row", { name: /e2e-ingest-key/ });
    await expect(row.getByText("events:write")).toBeVisible();
    await expect(row.getByText("endpoints:read")).toBeVisible();
    await expect(row.getByText("120/s")).toBeVisible();
    await expect(row.getByText("198.51.100.0/24")).toBeVisible();

    await row.getByRole("button", { name: "Edit" }).click();
    const editDialog = page.getByRole("dialog", { name: "Edit API key" });
    await editDialog.getByLabel("Rate limit (requests per second)").fill("240");
    await editDialog.getByRole("button", { name: "Save changes" }).click();
    await expect(row.getByText("240/s")).toBeVisible();
  });

  await test.step("create endpoint with masked custom headers, trigger 410 auto-disable, and re-enable", async () => {
    // Create test receiver returning HTTP 410 Gone via UI + API patch.
    await page.getByRole("link", { name: "Test receivers" }).click();
    await page.getByRole("button", { name: "Create test receiver" }).first().click();
    await page.getByRole("dialog").getByLabel("Name").fill("Gone receiver");
    await page.getByRole("dialog").getByRole("button", { name: "Create receiver" }).click();
    await expect(page.getByText("Gone receiver")).toBeVisible();
    const receiverUrl = (await page.locator("code").first().textContent()) ?? "";
    const receiversList = await (await page.request.get("/v1/receivers")).json();
    const receiverId = receiversList[0].id as string;
    const patchRes = await page.request.patch(`/v1/receivers/${receiverId}`, {
      data: { mode: "error", status_code: 410 },
    });
    expect(patchRes.ok()).toBe(true);

    await page.getByRole("link", { name: "Endpoints" }).click();
    await page.getByRole("button", { name: "Add endpoint" }).first().click();
    const epDialog = page.getByRole("dialog", { name: "Add endpoint" });
    await epDialog.getByLabel("URL").fill(receiverUrl);
    await epDialog.getByLabel("Event types").fill("relay.*, order.*");
    await epDialog.getByRole("button", { name: "Add header" }).click();
    await epDialog.getByLabel("Header 1 name").fill("X-Partner-Token");
    await epDialog.getByLabel("Header 1 value").fill("e2e-hidden-header-secret");
    await epDialog.getByRole("button", { name: "Create endpoint" }).click();

    await page
      .getByRole("dialog", { name: "Save this secret" })
      .getByRole("button", { name: "I have saved it" })
      .click();

    // Header name visible without exposing its value (backend canonicalizes header names lowercase).
    await expect(page.getByText(/header: x-partner-token/i)).toBeVisible();
    await expect(page.getByText("e2e-hidden-header-secret")).toHaveCount(0);

    // Trigger test event -> worker delivers -> 410 Gone -> endpoint auto-disabled.
    await page.getByRole("button", { name: "Send test event" }).click();
    await expect(async () => {
      await page.reload();
      await expect(
        page.getByText(/Disabled automatically because the receiver answered 410 Gone/),
      ).toBeVisible({ timeout: 2_000 });
    }).toPass({ timeout: 30_000 });

    // Switch receiver back to 200 and re-enable via UI.
    await page.request.patch(`/v1/receivers/${receiverId}`, { data: { mode: "ok" } });
    await page.getByRole("button", { name: "Re-enable" }).click();
    await expect(page.getByText("Active", { exact: true })).toBeVisible();
  });

  await test.step("browse audit logs, filter, inspect JSON, and export CSV", async () => {
    await page.getByRole("link", { name: "Audit log" }).click();
    await expect(page.getByRole("heading", { name: "Audit log", exact: true })).toBeVisible();

    await page.getByLabel("Action").fill("api_key.created");
    await expect(page.getByRole("row", { name: /endpoint\.auto_disabled/ })).toHaveCount(0);
    const keyAuditRow = page.getByRole("row", { name: /api_key\.created/ }).first();
    await expect(keyAuditRow).toBeVisible();
    await keyAuditRow.getByRole("button", { name: /Inspect/ }).click();
    await expect(page.getByTestId("json-view")).toContainText("e2e-ingest-key");
    await page.keyboard.press("Escape");

    const downloadPromise = page.waitForEvent("download");
    await page.getByRole("button", { name: "Export CSV" }).click();
    const download = await downloadPromise;
    expect(download.suggestedFilename()).toContain("audit-logs.csv");
    const filePath = await download.path();
    if (filePath) {
      const content = await fs.readFile(filePath, "utf8");
      expect(content).toContain("api_key.created");
    }
  });

  await test.step("view organisation usage and quotas", async () => {
    await page.getByRole("link", { name: "Usage" }).click();
    await expect(page.getByRole("heading", { name: "Usage & quotas", exact: true })).toBeVisible();
    await expect(page.getByText("Free plan")).toBeVisible();
    await expect(page.getByText("1 / 10 endpoints")).toBeVisible();
    await expect(page.getByText("30 days")).toBeVisible();
  });

  await test.step("verify expired email token state, enable MFA, log in via 202 challenge, and test expired reset link", async () => {
    // Visit expired/invalid email verification link while logged in.
    await page.goto("/verify-email?token=nonexistent-expired-token");
    await expect(page.getByRole("alert")).toContainText(/invalid or has expired/i);
    await page.getByRole("button", { name: "Send a new verification link" }).click();
    await expect(page.getByRole("status")).toContainText(/verification email/i);

    // Go to Account security page and enable TOTP MFA.
    await page.goto("/account");
    await expect(page.getByRole("heading", { name: "Account security" })).toBeVisible();
    await page.getByRole("button", { name: "Set up MFA" }).click();
    const setupDialog = page.getByRole("dialog", { name: "Set up two-factor authentication" });
    await setupDialog.getByLabel("Current password").fill(password);
    await setupDialog.getByRole("button", { name: "Continue" }).click();

    const secretEl = setupDialog.getByTestId("secret-value");
    let secret = "";
    await expect(async () => {
      const first = (await secretEl.textContent()) ?? "";
      await page.waitForTimeout(250);
      const second = (await secretEl.textContent()) ?? "";
      expect(first).toBe(second);
      expect(first).toMatch(/^[A-Z2-7]{16,}$/);
      secret = first;
    }).toPass();

    await setupDialog.getByLabel("6-digit code from your app").fill(generateTotp(secret));
    await setupDialog.getByRole("button", { name: "Enable MFA" }).click();

    const codesDialog = page.getByRole("dialog", { name: "Save your recovery codes" });
    const recoveryText = (await codesDialog.getByTestId("mfa-recovery-codes").textContent()) ?? "";
    const firstRecoveryCode = recoveryText.match(/[A-Z0-9]{4}-[A-Z0-9]{4}/)?.[0] ?? "";
    expect(firstRecoveryCode).toMatch(/^[A-Z0-9]{4}-[A-Z0-9]{4}$/);
    await codesDialog.getByRole("button", { name: "I have saved them" }).click();
    await expect(page.getByText("Enabled", { exact: true })).toBeVisible();

    // Log out and log back in via 202 MFA verification using saved recovery code.
    await page.getByRole("button", { name: "Log out", exact: true }).click();
    await expect(page.getByRole("heading", { name: "Log in" })).toBeVisible();
    await page.getByLabel("Email").fill(email);
    await page.getByLabel("Password").fill(password);
    await page.getByRole("button", { name: "Log in" }).click();

    await expect(page.getByRole("heading", { name: "Two-factor verification" })).toBeVisible();
    await page.getByLabel("Verification code").fill(firstRecoveryCode);
    await page.getByRole("button", { name: "Verify and log in" }).click();
    await expect(page.getByRole("heading", { name: "Overview", exact: true })).toBeVisible();

    // Expired/invalid reset password link flow.
    await page.getByRole("button", { name: "Log out", exact: true }).click();
    await page.goto("/forgot-password");
    await page.getByLabel("Email").fill(email);
    await page.getByRole("button", { name: "Send reset link" }).click();
    await expect(page.getByRole("status")).toContainText(/password reset link has been sent/i);

    await page.goto("/reset-password?token=expired-reset-token");
    await page.getByLabel("New password").fill("another-strong-password-123");
    await page.getByRole("button", { name: "Reset password" }).click();
    await expect(page.getByRole("alert")).toContainText(/invalid or has expired/i);
  });
});
