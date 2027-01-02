import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { MemoryRouter } from "react-router-dom";
import { describe, expect, it } from "vitest";
import { App } from "../App";
import { EMPTY_DASHBOARD, fakeApi, renderPage, sessionAs } from "../test/helpers";
import { AccountPage } from "./AccountPage";

function renderApp(path: string) {
  const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return render(
    <QueryClientProvider client={queryClient}>
      <MemoryRouter initialEntries={[path]}>
        <App />
      </MemoryRouter>
    </QueryClientProvider>,
  );
}

const LOGGED_OUT = {
  "GET /v1/auth/me": { status: 401, body: { code: "not_authenticated", message: "Log in." } },
  "POST /v1/auth/refresh": { status: 401, body: { code: "invalid_session", message: "Ended." } },
};

describe("MFA login, password reset, and email verification flows", () => {
  it("handles a 202 MFA challenge during login and verifies with TOTP/recovery code", async () => {
    const user = userEvent.setup();
    const calls = fakeApi({
      ...LOGGED_OUT,
      ...EMPTY_DASHBOARD,
      "POST /v1/auth/login": {
        status: 202,
        body: { mfa_required: true, mfa_token: "mfa-challenge-jwt" },
      },
      "POST /v1/auth/mfa/verify": {
        status: 200,
        body: sessionAs("owner"),
      },
    });
    renderApp("/login");

    await user.type(await screen.findByLabelText("Email"), "dev@example.com");
    expect(screen.getByText("hookForge")).toBeInTheDocument();
    expect(screen.getByText(/New to hookForge\?/)).toBeInTheDocument();
    await user.type(screen.getByLabelText("Password"), "correct-password-123");
    await user.click(screen.getByRole("button", { name: "Log in" }));

    expect(await screen.findByRole("heading", { name: "Two-factor verification" })).toBeInTheDocument();
    await user.type(screen.getByLabelText("Verification code"), "123456");
    await user.click(screen.getByRole("button", { name: "Verify and log in" }));

    expect(await screen.findByRole("heading", { name: "Overview" })).toBeInTheDocument();
    const verifyCall = calls.find((c) => c.path === "/v1/auth/mfa/verify");
    expect(verifyCall?.body).toEqual({ mfa_token: "mfa-challenge-jwt", code: "123456" });
  });

  it("submits password reset request and handles expired/reused reset links", async () => {
    const user = userEvent.setup();
    fakeApi({
      ...LOGGED_OUT,
      "POST /v1/auth/password-reset/request": { status: 202, body: { status: "accepted" } },
      "POST /v1/auth/password-reset/confirm": {
        status: 404,
        body: {
          code: "invalid_reset_token",
          message: "This password reset link is invalid or has expired.",
        },
      },
    });

    renderApp("/forgot-password");
    await user.type(await screen.findByLabelText("Email"), "dev@example.com");
    expect(screen.getByText("hookForge")).toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: "Send reset link" }));
    expect(await screen.findByText(/password reset link has been sent/i)).toBeInTheDocument();

    // Now follow an expired or already-used reset link.
    renderApp("/reset-password?token=expired-tok");
    await user.type(await screen.findByLabelText("New password"), "new-strong-password-99");
    await user.click(screen.getByRole("button", { name: "Reset password" }));

    expect(await screen.findByRole("alert")).toHaveTextContent(
      "This password reset link is invalid or has expired.",
    );
    expect(screen.getAllByRole("link", { name: /Request a new reset link/i })).not.toHaveLength(0);
  });

  it("confirms valid password reset token cleanly", async () => {
    const user = userEvent.setup();
    const calls = fakeApi({
      ...LOGGED_OUT,
      "POST /v1/auth/password-reset/confirm": { status: 204 },
    });

    renderApp("/reset-password?token=valid-reset-tok");
    await user.type(await screen.findByLabelText("New password"), "new-strong-password-99");
    await user.click(screen.getByRole("button", { name: "Reset password" }));

    expect(await screen.findByText(/Your password has been updated/i)).toBeInTheDocument();
    const confirmCall = calls.find((c) => c.path === "/v1/auth/password-reset/confirm");
    expect(confirmCall?.body).toEqual({
      token: "valid-reset-tok",
      new_password: "new-strong-password-99",
    });
  });

  it("verifies email token once and shows recovery path for expired/reused links", async () => {
    const user = userEvent.setup();
    let used = false;
    fakeApi({
      "GET /v1/auth/me": { body: { ...sessionAs("owner"), user: { id: "user-1", email: "dev@example.com", email_verified: false } } },
      "POST /v1/auth/verify-email": () => {
        if (!used) {
          used = true;
          return { status: 204 };
        }
        return {
          status: 404,
          body: {
            code: "invalid_verification_token",
            message: "This verification link is invalid or has expired.",
          },
        };
      },
      "POST /v1/auth/verify-email/resend": { status: 202, body: { status: "sent" } },
    });

    renderApp("/verify-email?token=verify-tok-1");
    expect(await screen.findByText("Your email address has been verified.")).toBeInTheDocument();

    // Second render with reused/expired token allows logged-in resend cleanly.
    renderApp("/verify-email?token=verify-tok-1");
    expect(await screen.findByRole("alert")).toHaveTextContent(
      "This verification link is invalid or has expired.",
    );
    await user.click(screen.getByRole("button", { name: "Send a new verification link" }));
    expect(await screen.findByText("A new verification email has been sent.")).toBeInTheDocument();
  });
});

describe("AccountPage security controls", () => {
  it("supports resending verification email, setting up MFA with non-dismissible recovery codes, regenerating codes, and disabling MFA", async () => {
    const user = userEvent.setup();
    fakeApi({
      "POST /v1/auth/verify-email/resend": { status: 202, body: { status: "sent" } },
      "POST /v1/auth/mfa/setup": {
        body: { secret: "JBSWY3DPEHPK3PXP", otpauth_uri: "otpauth://totp/hookForge:dev@example.com?secret=JBSWY3DPEHPK3PXP" },
      },
      "POST /v1/auth/mfa/enable": {
        body: {
          recovery_codes: ["CODE-0001", "CODE-0002", "CODE-0003", "CODE-0004"],
        },
      },
      "POST /v1/auth/mfa/recovery-codes/regenerate": {
        body: {
          recovery_codes: ["NEWC-0001", "NEWC-0002"],
        },
      },
      "POST /v1/auth/mfa/disable": { status: 204 },
    });

    renderPage(<AccountPage />);

    // Email verification resend
    expect(await screen.findByText("Unverified")).toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: "Resend verification email" }));
    expect(await screen.findByText(/Verification email sent/i)).toBeInTheDocument();

    // Start MFA setup and verify Escape closes setup dialog before activation
    await user.click(screen.getByRole("button", { name: "Set up MFA" }));
    expect(screen.getByRole("dialog", { name: "Set up two-factor authentication" })).toBeInTheDocument();
    await user.keyboard("{Escape}");
    await waitFor(() =>
      expect(
        screen.queryByRole("dialog", { name: "Set up two-factor authentication" }),
      ).not.toBeInTheDocument(),
    );

    // Complete MFA setup & enable
    await user.click(screen.getByRole("button", { name: "Set up MFA" }));
    const setupDialog = screen.getByRole("dialog", { name: "Set up two-factor authentication" });
    await user.type(within(setupDialog).getByLabelText("Current password"), "my-secret-pw");
    await user.click(within(setupDialog).getByRole("button", { name: "Continue" }));

    expect(await within(setupDialog).findByTestId("secret-value")).toHaveTextContent("JBSWY3DPEHPK3PXP");
    await user.type(within(setupDialog).getByLabelText("6-digit code from your app"), "654321");
    await user.click(within(setupDialog).getByRole("button", { name: "Enable MFA" }));

    // Non-dismissible recovery codes dialog stays open on Escape
    const codesDialog = await screen.findByRole("dialog", { name: "Save your recovery codes" });
    await user.keyboard("{Escape}");
    expect(codesDialog).toBeInTheDocument();
    expect(within(codesDialog).getByTestId("mfa-recovery-codes")).toHaveTextContent("CODE-0001");
    await user.click(within(codesDialog).getByRole("button", { name: "I have saved them" }));

    expect(await screen.findByText("Enabled")).toBeInTheDocument();

    // Regenerate recovery codes
    await user.click(screen.getByRole("button", { name: "Regenerate recovery codes" }));
    const regenDialog = screen.getByRole("dialog", { name: "Regenerate recovery codes" });
    await user.type(within(regenDialog).getByLabelText("Current password"), "my-secret-pw");
    await user.type(within(regenDialog).getByLabelText("Authenticator or recovery code"), "123456");
    await user.click(within(regenDialog).getByRole("button", { name: "Generate new codes" }));

    const regenCodesDialog = await screen.findByRole("dialog", { name: "Save your recovery codes" });
    expect(within(regenCodesDialog).getByTestId("mfa-recovery-codes")).toHaveTextContent("NEWC-0001");
    await user.click(within(regenCodesDialog).getByRole("button", { name: "I have saved them" }));

    // Disable MFA
    await user.click(screen.getByRole("button", { name: "Disable MFA" }));
    const disableDialog = screen.getByRole("dialog", { name: "Disable two-factor authentication" });
    await user.type(within(disableDialog).getByLabelText("Current password"), "my-secret-pw");
    await user.type(within(disableDialog).getByLabelText("Authenticator or recovery code"), "NEWC-0001");
    await user.click(within(disableDialog).getByRole("button", { name: "Disable MFA" }));

    expect(await screen.findByText("Not enabled")).toBeInTheDocument();
  });

  it("changes password and supports logging out of all sessions", async () => {
    const user = userEvent.setup();
    const calls = fakeApi({
      "POST /v1/auth/change-password": { body: sessionAs("owner") },
      "POST /v1/auth/logout-all": { status: 204 },
    });

    renderPage(<AccountPage />);

    await user.type(await screen.findByLabelText("Current password"), "old-password-1");
    await user.type(screen.getByLabelText("New password"), "new-password-longer-2");
    await user.click(screen.getByRole("button", { name: "Update password" }));

    expect(await screen.findByText("Password updated.")).toBeInTheDocument();

    await user.click(screen.getByRole("button", { name: "Log out everywhere" }));
    const confirm = screen.getByRole("dialog", { name: "Log out of all sessions?" });
    await user.click(within(confirm).getByRole("button", { name: "Log out everywhere" }));

    await waitFor(() => expect(calls.some((c) => c.path === "/v1/auth/logout-all")).toBe(true));
  });
});
