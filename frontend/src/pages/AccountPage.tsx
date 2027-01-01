import { useMutation, useQueryClient } from "@tanstack/react-query";
import { type FormEvent, useState } from "react";
import { endSessionLocally, SESSION_QUERY_KEY, useAuth } from "../auth/AuthProvider";
import { SecretReveal } from "../components/SecretReveal";
import { CheckIcon, CopyIcon, ShieldIcon } from "../components/icons";
import {
  Badge,
  Button,
  Card,
  ConfirmDialog,
  ErrorState,
  Field,
  Input,
  Modal,
  Notice,
  PageHeader,
} from "../components/ui";
import { api, fieldErrors } from "../lib/api";
import type { MfaRecoveryCodes, MfaSetup, Session, StatusOut } from "../lib/types";
import { collect, hasErrors, mfaCode, newPassword, requiredText } from "../lib/validate";

function RecoveryCodesModal({
  codes,
  onClose,
}: {
  codes: string[] | null;
  onClose: () => void;
}) {
  const [copied, setCopied] = useState(false);

  async function copyAll() {
    if (!codes) return;
    try {
      await navigator.clipboard.writeText(codes.join("\n"));
      setCopied(true);
      setTimeout(() => setCopied(false), 1800);
    } catch {
      // Selection stays available if clipboard permission is denied.
    }
  }

  return (
    <Modal
      title="Save your recovery codes"
      open={codes !== null}
      onClose={onClose}
      dismissible={false}
    >
      {codes && (
        <div className="space-y-4">
          <div className="flex items-start gap-2.5 rounded-lg border border-warn/25 bg-warn-soft/50 px-3.5 py-3">
            <ShieldIcon className="mt-0.5 shrink-0 text-warn" />
            <p className="text-xs leading-relaxed text-fg-2">
              Each recovery code works once if you lose access to your authenticator app. Store them
              in a password manager now; they will not be shown again.
            </p>
          </div>
          <div
            data-testid="mfa-recovery-codes"
            className="grid grid-cols-2 gap-2 rounded-lg border border-line bg-canvas p-3 font-mono text-xs text-fg"
          >
            {codes.map((code) => (
              <span key={code} className="select-all rounded bg-panel px-2 py-1 text-center">
                {code}
              </span>
            ))}
          </div>
          <div className="flex flex-wrap items-center justify-between gap-3">
            <Button
              size="sm"
              onClick={copyAll}
              icon={
                copied ? (
                  <CheckIcon width={13} height={13} className="text-ok" />
                ) : (
                  <CopyIcon width={13} height={13} />
                )
              }
            >
              {copied ? "Copied all" : "Copy all codes"}
            </Button>
            <Button variant="primary" onClick={onClose}>
              I have saved them
            </Button>
          </div>
        </div>
      )}
    </Modal>
  );
}

export function AccountPage() {
  const { session } = useAuth();
  const queryClient = useQueryClient();
  const [mfaOverride, setMfaOverride] = useState<boolean | null>(null);
  const mfaEnabled = mfaOverride ?? Boolean(session.user.mfa_enabled);
  const emailVerified = Boolean(session.user.email_verified);

  // --------------------------------------------------- email verification
  const resendVerification = useMutation({
    mutationFn: () => api<StatusOut>("/v1/auth/verify-email/resend", { method: "POST" }),
    onSuccess: (res) => {
      if (res.status === "already_verified") {
        queryClient.setQueryData<Session | null>(SESSION_QUERY_KEY, (current) =>
          current ? { ...current, user: { ...current.user, email_verified: true } } : current,
        );
      }
    },
  });

  // ------------------------------------------------------------ MFA setup
  const [setupOpen, setSetupOpen] = useState(false);
  const [setupPassword, setSetupPassword] = useState("");
  const [setupPasswordErr, setSetupPasswordErr] = useState<string>();
  const [setupData, setSetupData] = useState<MfaSetup | null>(null);
  const [enableCode, setEnableCode] = useState("");
  const [enableCodeErr, setEnableCodeErr] = useState<string>();
  const [recoveryCodes, setRecoveryCodes] = useState<string[] | null>(null);
  const [mfaNotice, setMfaNotice] = useState<string | null>(null);

  const startSetup = useMutation({
    mutationFn: (password: string) =>
      api<MfaSetup>("/v1/auth/mfa/setup", { method: "POST", body: { password } }),
    onSuccess: (data) => {
      setSetupData(data);
      setSetupPassword("");
      setEnableCode("");
      setEnableCodeErr(undefined);
    },
  });

  const confirmEnable = useMutation({
    mutationFn: (code: string) =>
      api<MfaRecoveryCodes>("/v1/auth/mfa/enable", { method: "POST", body: { code } }),
    onSuccess: (data) => {
      setSetupOpen(false);
      setSetupData(null);
      setEnableCode("");
      setMfaOverride(true);
      setRecoveryCodes(data.recovery_codes);
      setMfaNotice("Two-factor authentication is now enabled on your account.");
      queryClient.setQueryData<Session | null>(SESSION_QUERY_KEY, (current) =>
        current ? { ...current, user: { ...current.user, mfa_enabled: true } } : current,
      );
    },
  });

  function openSetup() {
    setSetupPassword("");
    setSetupPasswordErr(undefined);
    setSetupData(null);
    setEnableCode("");
    setEnableCodeErr(undefined);
    startSetup.reset();
    confirmEnable.reset();
    setSetupOpen(true);
  }

  function submitSetupPassword(event: FormEvent) {
    event.preventDefault();
    const err = requiredText(setupPassword, "your current password");
    setSetupPasswordErr(err);
    if (err) {
      startSetup.reset();
      return;
    }
    startSetup.mutate(setupPassword);
  }

  function submitEnableCode(event: FormEvent) {
    event.preventDefault();
    const err = mfaCode(enableCode);
    setEnableCodeErr(err);
    if (err) {
      confirmEnable.reset();
      return;
    }
    confirmEnable.mutate(enableCode.trim());
  }

  // -------------------------------------- disable MFA / regenerate codes
  const [manageMode, setManageMode] = useState<"disable" | "regenerate" | null>(null);
  const [managePassword, setManagePassword] = useState("");
  const [manageCode, setManageCode] = useState("");
  const [manageErrors, setManageErrors] = useState<{ password?: string; code?: string }>({});

  const disableMfa = useMutation({
    mutationFn: (body: { password: string; code: string }) =>
      api<void>("/v1/auth/mfa/disable", { method: "POST", body }),
    onSuccess: () => {
      setManageMode(null);
      setMfaOverride(false);
      setMfaNotice("Two-factor authentication has been disabled.");
      queryClient.setQueryData<Session | null>(SESSION_QUERY_KEY, (current) =>
        current ? { ...current, user: { ...current.user, mfa_enabled: false } } : current,
      );
    },
  });

  const regenerateCodes = useMutation({
    mutationFn: (body: { password: string; code: string }) =>
      api<MfaRecoveryCodes>("/v1/auth/mfa/recovery-codes/regenerate", { method: "POST", body }),
    onSuccess: (data) => {
      setManageMode(null);
      setRecoveryCodes(data.recovery_codes);
      setMfaNotice("Generated new recovery codes. Previous unused codes no longer work.");
    },
  });

  function openManage(mode: "disable" | "regenerate") {
    setManageMode(mode);
    setManagePassword("");
    setManageCode("");
    setManageErrors({});
    disableMfa.reset();
    regenerateCodes.reset();
  }

  function submitManage(event: FormEvent) {
    event.preventDefault();
    const found = collect({
      password: requiredText(managePassword, "your current password"),
      code: mfaCode(manageCode),
    });
    setManageErrors(found);
    if (hasErrors(found)) {
      disableMfa.reset();
      regenerateCodes.reset();
      return;
    }
    const payload = { password: managePassword, code: manageCode.trim() };
    if (manageMode === "disable") disableMfa.mutate(payload);
    else if (manageMode === "regenerate") regenerateCodes.mutate(payload);
  }

  // ------------------------------------------------------ change password
  const [currentPassword, setCurrentPassword] = useState("");
  const [nextPassword, setNextPassword] = useState("");
  const [pwErrors, setPwErrors] = useState<{ current?: string; next?: string }>({});

  const changePassword = useMutation({
    mutationFn: (body: { current_password: string; new_password: string }) =>
      api<Session>("/v1/auth/change-password", { method: "POST", body }),
    onSuccess: (updated) => {
      setCurrentPassword("");
      setNextPassword("");
      queryClient.setQueryData(SESSION_QUERY_KEY, updated);
    },
  });

  function submitPasswordChange(event: FormEvent) {
    event.preventDefault();
    const found = collect({
      current: requiredText(currentPassword, "your current password"),
      next: newPassword(nextPassword),
    });
    setPwErrors(found);
    if (hasErrors(found)) {
      changePassword.reset();
      return;
    }
    changePassword.mutate({ current_password: currentPassword, new_password: nextPassword });
  }

  // ----------------------------------------------------------- logout all
  const [confirmLogoutAll, setConfirmLogoutAll] = useState(false);
  const logoutAll = useMutation({
    mutationFn: () => api<void>("/v1/auth/logout-all", { method: "POST" }),
    onSuccess: () => {
      setConfirmLogoutAll(false);
      endSessionLocally(queryClient);
    },
  });

  const activeManageMutation = manageMode === "disable" ? disableMfa : regenerateCodes;

  return (
    <>
      <PageHeader
        title="Account security"
        description="Manage email verification, two-factor authentication, password, and active sessions."
      />

      <div className="space-y-6">
        <Card className="p-5">
          <div className="flex flex-wrap items-center justify-between gap-4">
            <div className="min-w-0">
              <div className="flex flex-wrap items-center gap-2.5">
                <h2 className="text-sm font-semibold text-fg">Email address</h2>
                {emailVerified ? (
                  <Badge tone="green">Verified</Badge>
                ) : (
                  <Badge tone="amber">Unverified</Badge>
                )}
              </div>
              <p className="mt-1 truncate text-sm text-fg-2">{session.user.email}</p>
            </div>
            {!emailVerified && (
              <Button
                busy={resendVerification.isPending}
                onClick={() => resendVerification.mutate()}
              >
                Resend verification email
              </Button>
            )}
          </div>
          {resendVerification.isSuccess && (
            <div className="mt-4">
              <Notice>
                {resendVerification.data.status === "already_verified"
                  ? "Your email address is already verified."
                  : "Verification email sent. Check your inbox or development logs."}
              </Notice>
            </div>
          )}
          {resendVerification.isError && (
            <div className="mt-4">
              <ErrorState error={resendVerification.error} />
            </div>
          )}
        </Card>

        <Card className="p-5">
          <div className="flex flex-wrap items-center justify-between gap-4">
            <div className="min-w-0">
              <div className="flex flex-wrap items-center gap-2.5">
                <h2 className="text-sm font-semibold text-fg">Two-factor authentication</h2>
                {mfaEnabled ? (
                  <Badge tone="green">Enabled</Badge>
                ) : (
                  <Badge tone="slate">Not enabled</Badge>
                )}
              </div>
              <p className="mt-1 text-xs leading-relaxed text-fg-2">
                {mfaEnabled
                  ? "A 6-digit authenticator code (or saved recovery code) is required whenever you log in."
                  : "Protect your account with an authenticator app (TOTP) and single-use recovery codes."}
              </p>
            </div>
            <div className="flex flex-wrap gap-2">
              {mfaEnabled ? (
                <>
                  <Button onClick={() => openManage("regenerate")}>
                    Regenerate recovery codes
                  </Button>
                  <Button variant="danger" onClick={() => openManage("disable")}>
                    Disable MFA
                  </Button>
                </>
              ) : (
                <Button variant="primary" onClick={openSetup}>
                  Set up MFA
                </Button>
              )}
            </div>
          </div>
          {mfaNotice && (
            <div className="mt-4">
              <Notice>{mfaNotice}</Notice>
            </div>
          )}
        </Card>

        <Card className="p-5">
          <h2 className="text-sm font-semibold text-fg">Change password</h2>
          <p className="mt-1 text-xs text-fg-2">
            Changing your password rotates your active session and invalidates older tokens.
          </p>
          <form onSubmit={submitPasswordChange} className="mt-4 max-w-md space-y-4" noValidate>
            <Field label="Current password" error={pwErrors.current}>
              {(props) => (
                <Input
                  {...props}
                  type="password"
                  autoComplete="current-password"
                  value={currentPassword}
                  onChange={(event) => setCurrentPassword(event.target.value)}
                />
              )}
            </Field>
            <Field
              label="New password"
              hint="At least 10 characters."
              error={pwErrors.next ?? fieldErrors(changePassword.error).new_password}
            >
              {(props) => (
                <Input
                  {...props}
                  type="password"
                  autoComplete="new-password"
                  value={nextPassword}
                  onChange={(event) => setNextPassword(event.target.value)}
                />
              )}
            </Field>
            {changePassword.isError && !pwErrors.next && (
              <ErrorState error={changePassword.error} />
            )}
            {changePassword.isSuccess && <Notice>Password updated.</Notice>}
            <Button type="submit" busy={changePassword.isPending}>
              Update password
            </Button>
          </form>
        </Card>

        <Card className="flex flex-wrap items-center justify-between gap-4 p-5">
          <div>
            <h2 className="text-sm font-semibold text-fg">Active sessions</h2>
            <p className="mt-1 text-xs text-fg-2">
              Immediately revoke all active access and refresh tokens across every device.
            </p>
          </div>
          <Button variant="danger" onClick={() => setConfirmLogoutAll(true)}>
            Log out everywhere
          </Button>
        </Card>
      </div>

      <Modal
        title="Set up two-factor authentication"
        open={setupOpen}
        onClose={() => setSetupOpen(false)}
      >
        {!setupData ? (
          <form onSubmit={submitSetupPassword} className="space-y-4" noValidate>
            <p className="text-xs leading-relaxed text-fg-2">
              Confirm your current password to generate a new authenticator key.
            </p>
            <Field label="Current password" error={setupPasswordErr}>
              {(props) => (
                <Input
                  {...props}
                  type="password"
                  autoComplete="current-password"
                  value={setupPassword}
                  onChange={(event) => setSetupPassword(event.target.value)}
                />
              )}
            </Field>
            {startSetup.isError && !setupPasswordErr && <ErrorState error={startSetup.error} />}
            <div className="flex justify-end gap-3">
              <Button onClick={() => setSetupOpen(false)}>Cancel</Button>
              <Button type="submit" variant="primary" busy={startSetup.isPending}>
                Continue
              </Button>
            </div>
          </form>
        ) : (
          <form onSubmit={submitEnableCode} className="space-y-4" noValidate>
            <SecretReveal label="Authenticator setup key (Base32)" secret={setupData.secret} />
            <div className="rounded-lg border border-line bg-canvas p-3">
              <p className="text-xs font-medium text-fg">Provisioning URI</p>
              <p className="mt-1 break-all font-mono text-2xs text-fg-3">
                {setupData.otpauth_uri}
              </p>
            </div>
            <Field
              label="6-digit code from your app"
              hint="Enter a generated code to confirm your authenticator is configured."
              error={enableCodeErr}
            >
              {(props) => (
                <Input
                  {...props}
                  autoComplete="one-time-code"
                  inputMode="numeric"
                  placeholder="123456"
                  value={enableCode}
                  onChange={(event) => setEnableCode(event.target.value)}
                />
              )}
            </Field>
            {confirmEnable.isError && !enableCodeErr && <ErrorState error={confirmEnable.error} />}
            <div className="flex justify-end gap-3">
              <Button onClick={() => setSetupOpen(false)}>Cancel</Button>
              <Button type="submit" variant="primary" busy={confirmEnable.isPending}>
                Enable MFA
              </Button>
            </div>
          </form>
        )}
      </Modal>

      <Modal
        title={manageMode === "disable" ? "Disable two-factor authentication" : "Regenerate recovery codes"}
        open={manageMode !== null}
        onClose={() => setManageMode(null)}
      >
        <form onSubmit={submitManage} className="space-y-4" noValidate>
          <p className="text-xs leading-relaxed text-fg-2">
            {manageMode === "disable"
              ? "Verify your password and an authenticator or recovery code to turn off two-factor authentication."
              : "Verify your password and an authenticator or recovery code to replace all existing recovery codes."}
          </p>
          <Field label="Current password" error={manageErrors.password}>
            {(props) => (
              <Input
                {...props}
                type="password"
                autoComplete="current-password"
                value={managePassword}
                onChange={(event) => setManagePassword(event.target.value)}
              />
            )}
          </Field>
          <Field label="Authenticator or recovery code" error={manageErrors.code}>
            {(props) => (
              <Input
                {...props}
                autoComplete="one-time-code"
                placeholder="123456 or A1B2-C3D4"
                value={manageCode}
                onChange={(event) => setManageCode(event.target.value)}
              />
            )}
          </Field>
          {activeManageMutation.isError && !hasErrors(manageErrors) && (
            <ErrorState error={activeManageMutation.error} />
          )}
          <div className="flex justify-end gap-3">
            <Button onClick={() => setManageMode(null)}>Cancel</Button>
            <Button
              type="submit"
              variant={manageMode === "disable" ? "danger" : "primary"}
              busy={activeManageMutation.isPending}
            >
              {manageMode === "disable" ? "Disable MFA" : "Generate new codes"}
            </Button>
          </div>
        </form>
      </Modal>

      <RecoveryCodesModal codes={recoveryCodes} onClose={() => setRecoveryCodes(null)} />

      <ConfirmDialog
        open={confirmLogoutAll}
        title="Log out of all sessions?"
        confirmLabel="Log out everywhere"
        danger
        busy={logoutAll.isPending}
        error={logoutAll.isError ? logoutAll.error : undefined}
        onConfirm={() => logoutAll.mutate()}
        onClose={() => setConfirmLogoutAll(false)}
      >
        This invalidates all access and refresh tokens across every browser and device. You will need
        to log in again.
      </ConfirmDialog>
    </>
  );
}
