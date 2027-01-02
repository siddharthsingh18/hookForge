import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { type FormEvent, type ReactNode, useEffect, useRef, useState } from "react";
import { Link, useSearchParams } from "react-router-dom";
import { SESSION_QUERY_KEY } from "../auth/AuthProvider";
import { DispatchBackdrop } from "../components/DispatchBackdrop";
import { ThemeButton } from "../components/Layout";
import { ProductStory } from "../components/ProductStory";
import { Logo } from "../components/icons";
import { Button, ErrorState, Field, Input, LoadingState, Notice } from "../components/ui";
import { api, apiResult, fieldErrors, setCurrentOrgId } from "../lib/api";
import type { InvitationInfo, MfaChallenge, Session, StatusOut } from "../lib/types";
import {
  collect,
  emailAddress,
  type Errors,
  hasErrors,
  mfaCode,
  newPassword,
  requiredText,
} from "../lib/validate";

const LINK = "font-medium text-accent transition-colors hover:text-accent-hover";

export function AuthShell({
  title,
  children,
  footer,
}: {
  title: string;
  children: ReactNode;
  footer?: ReactNode;
}) {
  return (
    <div className="relative isolate min-h-screen overflow-hidden">
      <DispatchBackdrop />
      <div className="relative mx-auto flex min-h-screen max-w-6xl flex-col px-5 py-6 sm:px-8">
        <div className="flex items-center justify-between gap-4">
          <Link to="/login" className="flex w-fit items-center gap-2.5 rounded-md">
            <Logo className="h-7 w-7" />
            <span className="font-display text-xl font-semibold tracking-[-0.03em]">hookForge</span>
          </Link>
          <ThemeButton />
        </div>

        {/* Wide screens: the story on the left, the form on the right. On a phone
            the form comes first, then what hookForge is. */}
        <div className="grid flex-1 grid-cols-[minmax(0,1fr)] items-center gap-10 py-8 min-[1100px]:grid-cols-[minmax(0,1.15fr)_400px] min-[1100px]:gap-16">
          <div className="relative isolate order-2 min-w-0 before:pointer-events-none before:absolute before:-inset-x-8 before:-inset-y-6 before:-z-10 before:rounded-[48px] before:bg-canvas before:blur-2xl before:content-[''] min-[1100px]:order-1">
            <ProductStory />
          </div>

          <div className="relative isolate order-1 w-full max-w-[400px] before:pointer-events-none before:absolute before:-inset-x-8 before:-inset-y-6 before:-z-10 before:rounded-[48px] before:bg-canvas before:blur-2xl before:content-[''] animate-rise justify-self-center min-[1100px]:order-2">
            <div className="rounded-xl border border-line-strong bg-panel shadow-pop">
              <div className="px-7 pb-7 pt-6">
                <h1 className="mb-6 text-2xl font-semibold tracking-[-0.03em] text-fg">{title}</h1>
                {children}
              </div>
            </div>
            {footer && <p className="mt-5 text-center text-[13px] text-fg-2">{footer}</p>}
          </div>
        </div>
      </div>
    </div>
  );
}

/** Loads what an invitation link is for. Needs no login. */
export function useInvitation(token: string | null) {
  return useQuery({
    queryKey: ["invitation", token],
    queryFn: () =>
      api<InvitationInfo>(`/v1/invitations/${encodeURIComponent(token ?? "")}`, {
        skipRefresh: true,
      }),
    enabled: token !== null,
    retry: false,
    staleTime: 60_000,
  });
}

/** Carry the invitation along when moving between "log in" and "sign up". */
function withInvite(path: string, invite: string | null): string {
  return invite ? `${path}?invite=${encodeURIComponent(invite)}` : path;
}

function isMfaChallenge(data: Session | MfaChallenge): data is MfaChallenge {
  return "mfa_required" in data && data.mfa_required;
}

/** Both forms end the same way: the API set the session cookies, so store the
 *  session and let the router show the dashboard. */
function useStartSession(path: string) {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: (body: Record<string, string>) =>
      apiResult<Session | MfaChallenge>(path, { method: "POST", body, skipRefresh: true }),
    onSuccess: ({ status, data }) => {
      if (status === 202 || isMfaChallenge(data)) return;
      setCurrentOrgId(data.organizations[0]?.id ?? null);
      // Update the session in place. (Clearing the whole cache here would detach
      // the app's subscription to it, and the app would never see the login.)
      queryClient.setQueryData(SESSION_QUERY_KEY, data);
    },
  });
}

export function LoginPage() {
  const [params] = useSearchParams();
  const invite = params.get("invite");
  const queryClient = useQueryClient();
  const [email, setEmail] = useState("");
  const [password, setPassword] = useState("");
  const [mfaToken, setMfaToken] = useState<string | null>(null);
  const [code, setCode] = useState("");
  const [errors, setErrors] = useState<Errors<"email" | "password">>({});
  const [codeError, setCodeError] = useState<string>();
  const login = useStartSession("/v1/auth/login");

  const verifyMfa = useMutation({
    mutationFn: (payload: { mfa_token: string; code: string }) =>
      api<Session>("/v1/auth/mfa/verify", { method: "POST", body: payload, skipRefresh: true }),
    onSuccess: (session) => {
      setCurrentOrgId(session.organizations[0]?.id ?? null);
      queryClient.setQueryData(SESSION_QUERY_KEY, session);
    },
  });

  function submit(event: FormEvent) {
    event.preventDefault();
    const found = collect({
      email: emailAddress(email),
      password: password ? undefined : "Enter your password.",
    });
    setErrors(found);
    if (hasErrors(found)) {
      login.reset(); // drop any earlier server error: the form is what is wrong now
      return;
    }
    login.mutate(
      { email: email.trim(), password },
      {
        onSuccess: ({ data }) => {
          if (isMfaChallenge(data)) {
            setMfaToken(data.mfa_token);
            setCode("");
            setCodeError(undefined);
            verifyMfa.reset();
          }
        },
      },
    );
  }

  function submitMfa(event: FormEvent) {
    event.preventDefault();
    const problem = mfaCode(code);
    setCodeError(problem);
    if (problem || !mfaToken) {
      verifyMfa.reset();
      return;
    }
    verifyMfa.mutate({ mfa_token: mfaToken, code: code.trim() });
  }

  if (mfaToken !== null) {
    return (
      <AuthShell title="Two-factor verification">
        <form onSubmit={submitMfa} className="space-y-4" noValidate>
          <p className="text-[13px] leading-relaxed text-fg-2">
            Enter the 6-digit code from your authenticator app, or one of your saved recovery codes.
          </p>
          <Field label="Verification code" error={codeError}>
            {(props) => (
              <Input
                {...props}
                autoComplete="one-time-code"
                inputMode="text"
                placeholder="123456 or A1B2-C3D4"
                value={code}
                onChange={(event) => setCode(event.target.value)}
              />
            )}
          </Field>
          {verifyMfa.isError && <ErrorState error={verifyMfa.error} />}
          <Button type="submit" variant="primary" className="w-full" busy={verifyMfa.isPending}>
            Verify and log in
          </Button>
          <Button
            variant="ghost"
            className="w-full"
            onClick={() => {
              setMfaToken(null);
              setCode("");
              setCodeError(undefined);
              verifyMfa.reset();
              login.reset();
            }}
          >
            Back to log in
          </Button>
        </form>
      </AuthShell>
    );
  }

  return (
    <AuthShell
      title="Log in"
      footer={
        <>
          New to hookForge?{" "}
          <Link to={withInvite("/register", invite)} className={LINK}>
            Create an account
          </Link>
        </>
      }
    >
      <form onSubmit={submit} className="space-y-4" noValidate>
        {invite && (
          <p role="note" className="rounded-[5px] border-l-[3px] border-l-accent bg-accent-soft px-3.5 py-2.5 text-[13px] text-fg">
            Log in to accept your invitation.
          </p>
        )}
        <Field label="Email" error={errors.email}>
          {(props) => (
            <Input
              {...props}
              type="email"
              autoComplete="email"
              value={email}
              onChange={(event) => setEmail(event.target.value)}
            />
          )}
        </Field>
        <div>
          <Field label="Password" error={errors.password}>
            {(props) => (
              <Input
                {...props}
                type="password"
                autoComplete="current-password"
                value={password}
                onChange={(event) => setPassword(event.target.value)}
              />
            )}
          </Field>
          <div className="mt-1.5 text-right">
            <Link to="/forgot-password" className={`text-xs ${LINK}`}>
              Forgot password?
            </Link>
          </div>
        </div>
        {login.isError && <ErrorState error={login.error} />}
        <Button type="submit" variant="primary" className="w-full" busy={login.isPending}>
          Log in
        </Button>
      </form>
    </AuthShell>
  );
}

type RegisterField = "organization_name" | "email" | "password";

export function RegisterPage() {
  const [params] = useSearchParams();
  const invite = params.get("invite");
  // Someone who was invited joins that organisation: they do not name a new one,
  // and the email address is the one the invitation was sent to.
  const invitation = useInvitation(invite);

  const [email, setEmail] = useState("");
  const [password, setPassword] = useState("");
  const [organization, setOrganization] = useState("");
  const [clientErrors, setClientErrors] = useState<Errors<RegisterField>>({});
  const register = useStartSession("/v1/auth/register");

  // What the server says about a field wins only when the browser found nothing.
  const serverErrors = fieldErrors(register.error) as Errors<RegisterField>;
  const errors = hasErrors(clientErrors) ? clientErrors : serverErrors;

  const footer = (
    <>
      Already have an account?{" "}
      <Link to={withInvite("/login", invite)} className={LINK}>
        Log in
      </Link>
    </>
  );

  if (invite && invitation.isPending) return <LoadingState label="Loading your invitation…" />;
  if (invite && invitation.isError) {
    return (
      <AuthShell title="Create your account" footer={footer}>
        <ErrorState error={invitation.error} />
        <p className="mt-4 text-sm text-fg-2">
          Ask the person who invited you for a new link, or{" "}
          <Link to="/register" className={LINK}>
            create your own organisation
          </Link>
          .
        </p>
      </AuthShell>
    );
  }
  const invited = invite ? invitation.data : undefined;

  function submit(event: FormEvent) {
    event.preventDefault();
    const found = collect({
      organization_name: invited
        ? undefined
        : requiredText(organization, "the name of your organisation"),
      email: invited ? undefined : emailAddress(email),
      password: newPassword(password),
    });
    setClientErrors(found);
    if (hasErrors(found)) {
      register.reset();
      return;
    }
    register.mutate(
      invited && invite
        ? { email: invited.email, password, invitation_token: invite }
        : { email: email.trim(), password, organization_name: organization.trim() },
    );
  }

  return (
    <AuthShell
      title={invited ? `Join ${invited.organization_name}` : "Create your account"}
      footer={footer}
    >
      <form onSubmit={submit} className="space-y-4" noValidate>
        {invited ? (
          <p className="text-sm text-fg-2">
            You were invited as a <strong>{invited.role}</strong>. Choose a password to create your
            account.
          </p>
        ) : (
          <Field label="Organisation name" error={errors.organization_name}>
            {(props) => (
              <Input
                {...props}
                autoComplete="organization"
                value={organization}
                onChange={(event) => setOrganization(event.target.value)}
              />
            )}
          </Field>
        )}
        <Field
          label="Email"
          hint={invited ? "The invitation was sent to this address." : undefined}
          error={errors.email}
        >
          {(props) => (
            <Input
              {...props}
              type="email"
              autoComplete="email"
              readOnly={invited !== undefined}
              value={invited ? invited.email : email}
              onChange={(event) => setEmail(event.target.value)}
            />
          )}
        </Field>
        <Field label="Password" hint="At least 10 characters." error={errors.password}>
          {(props) => (
            <Input
              {...props}
              type="password"
              autoComplete="new-password"
              value={password}
              onChange={(event) => setPassword(event.target.value)}
            />
          )}
        </Field>
        {register.isError && !hasErrors(errors) && <ErrorState error={register.error} />}
        <Button type="submit" variant="primary" className="w-full" busy={register.isPending}>
          {invited ? "Create account and join" : "Create account"}
        </Button>
      </form>
    </AuthShell>
  );
}

export function ForgotPasswordPage() {
  const [email, setEmail] = useState("");
  const [clientError, setClientError] = useState<string>();
  const requestReset = useMutation({
    mutationFn: (value: string) =>
      api<StatusOut>("/v1/auth/password-reset/request", {
        method: "POST",
        body: { email: value },
        skipRefresh: true,
      }),
  });

  function submit(event: FormEvent) {
    event.preventDefault();
    const problem = emailAddress(email);
    setClientError(problem);
    if (problem) {
      requestReset.reset();
      return;
    }
    requestReset.mutate(email.trim());
  }

  return (
    <AuthShell
      title="Reset password"
      footer={
        <>
          Remembered your password?{" "}
          <Link to="/login" className={LINK}>
            Back to log in
          </Link>
        </>
      }
    >
      {requestReset.isSuccess ? (
        <div className="space-y-4">
          <Notice>
            If an account exists for <strong>{email.trim()}</strong>, a password reset link has been
            sent.
          </Notice>
          <p className="text-xs text-fg-3">
            In local development without SMTP configured, reset links are written to the API logs.
          </p>
          <Link to="/login" className={`inline-block text-[13px] ${LINK}`}>
            Return to log in
          </Link>
        </div>
      ) : (
        <form onSubmit={submit} className="space-y-4" noValidate>
          <p className="text-[13px] leading-relaxed text-fg-2">
            Enter your account email and we will send a single-use link to choose a new password.
          </p>
          <Field label="Email" error={clientError ?? fieldErrors(requestReset.error).email}>
            {(props) => (
              <Input
                {...props}
                type="email"
                autoComplete="email"
                value={email}
                onChange={(event) => setEmail(event.target.value)}
              />
            )}
          </Field>
          {requestReset.isError && !clientError && <ErrorState error={requestReset.error} />}
          <Button type="submit" variant="primary" className="w-full" busy={requestReset.isPending}>
            Send reset link
          </Button>
        </form>
      )}
    </AuthShell>
  );
}

export function ResetPasswordPage() {
  const [params] = useSearchParams();
  const token = params.get("token")?.trim() ?? "";
  const [password, setPasswordValue] = useState("");
  const [clientError, setClientError] = useState<string>();
  const confirmReset = useMutation({
    mutationFn: (new_password: string) =>
      api<void>("/v1/auth/password-reset/confirm", {
        method: "POST",
        body: { token, new_password },
        skipRefresh: true,
      }),
  });

  function submit(event: FormEvent) {
    event.preventDefault();
    const problem = newPassword(password);
    setClientError(problem);
    if (problem || !token) {
      confirmReset.reset();
      return;
    }
    confirmReset.mutate(password);
  }

  const passwordFieldError = clientError ?? fieldErrors(confirmReset.error).new_password;

  return (
    <AuthShell
      title="Choose a new password"
      footer={
        <>
          Need another link?{" "}
          <Link to="/forgot-password" className={LINK}>
            Request password reset
          </Link>
        </>
      }
    >
      {!token ? (
        <div className="space-y-4">
          <ErrorState
            error={new Error("This password reset link is incomplete or missing its token.")}
          />
          <Link to="/forgot-password" className={`inline-block text-[13px] ${LINK}`}>
            Request a new reset link
          </Link>
        </div>
      ) : confirmReset.isSuccess ? (
        <div className="space-y-4">
          <Notice>
            Your password has been updated and all previous sessions have been logged out.
          </Notice>
          <Link
            to="/login"
            className="inline-flex h-9 w-full items-center justify-center rounded-[5px] bg-accent px-3.5 text-[13px] font-medium text-on-accent hover:bg-accent-hover"
          >
            Log in with new password
          </Link>
        </div>
      ) : (
        <form onSubmit={submit} className="space-y-4" noValidate>
          <Field label="New password" hint="At least 10 characters." error={passwordFieldError}>
            {(props) => (
              <Input
                {...props}
                type="password"
                autoComplete="new-password"
                value={password}
                onChange={(event) => setPasswordValue(event.target.value)}
              />
            )}
          </Field>
          {confirmReset.isError && !passwordFieldError && (
            <div className="space-y-2">
              <ErrorState error={confirmReset.error} />
              <p className="text-xs text-fg-2">
                Reset links work once and expire quickly.{" "}
                <Link to="/forgot-password" className={LINK}>
                  Request a new reset link
                </Link>
                .
              </p>
            </div>
          )}
          <Button type="submit" variant="primary" className="w-full" busy={confirmReset.isPending}>
            Reset password
          </Button>
        </form>
      )}
    </AuthShell>
  );
}

export function VerifyEmailPage({ session }: { session: Session | null }) {
  const [params] = useSearchParams();
  const token = params.get("token")?.trim() ?? "";
  const queryClient = useQueryClient();
  const submittedFor = useRef<string | null>(null);

  const verify = useMutation({
    mutationFn: (value: string) =>
      api<void>("/v1/auth/verify-email", {
        method: "POST",
        body: { token: value },
        skipRefresh: true,
      }),
    onSuccess: () => {
      queryClient.setQueryData<Session | null>(SESSION_QUERY_KEY, (current) =>
        current ? { ...current, user: { ...current.user, email_verified: true } } : current,
      );
    },
  });

  const resend = useMutation({
    mutationFn: () => api<StatusOut>("/v1/auth/verify-email/resend", { method: "POST" }),
  });

  useEffect(() => {
    if (!token || submittedFor.current === token) return;
    submittedFor.current = token;
    verify.mutate(token);
  }, [token, verify]);

  return (
    <AuthShell
      title="Email verification"
      footer={
        session ? (
          <Link to="/overview" className={LINK}>
            Go to dashboard
          </Link>
        ) : (
          <Link to="/login" className={LINK}>
            Go to log in
          </Link>
        )
      }
    >
      {!token ? (
        <div className="space-y-4">
          <ErrorState
            error={new Error("This verification link is incomplete or missing its token.")}
          />
          {session && !session.user.email_verified && (
            <Button
              variant="primary"
              className="w-full"
              busy={resend.isPending}
              onClick={() => resend.mutate()}
            >
              Resend verification email
            </Button>
          )}
          {resend.isSuccess && (
            <Notice>Verification email requested. Check your inbox or mail logs.</Notice>
          )}
          {resend.isError && <ErrorState error={resend.error} />}
        </div>
      ) : verify.isPending || verify.isIdle ? (
        <LoadingState label="Verifying your email address…" rows={2} />
      ) : verify.isSuccess ? (
        <div className="space-y-4">
          <Notice>Your email address has been verified.</Notice>
          <Link
            to={session ? "/overview" : "/login"}
            className="inline-flex h-9 w-full items-center justify-center rounded-[5px] bg-accent px-3.5 text-[13px] font-medium text-on-accent hover:bg-accent-hover"
          >
            {session ? "Continue to dashboard" : "Log in"}
          </Link>
        </div>
      ) : (
        <div className="space-y-4">
          <ErrorState error={verify.error} />
          <p className="text-xs leading-relaxed text-fg-2">
            Verification links work once and may have expired or already been used.
          </p>
          {session && !session.user.email_verified && (
            <Button
              variant="primary"
              className="w-full"
              busy={resend.isPending}
              onClick={() => resend.mutate()}
            >
              Send a new verification link
            </Button>
          )}
          {resend.isSuccess && (
            <Notice>
              {resend.data.status === "already_verified"
                ? "Your email is already verified."
                : "A new verification email has been sent."}
            </Notice>
          )}
          {resend.isError && <ErrorState error={resend.error} />}
        </div>
      )}
    </AuthShell>
  );
}
