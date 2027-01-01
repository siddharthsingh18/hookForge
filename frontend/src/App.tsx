import { Navigate, Route, Routes, useSearchParams } from "react-router-dom";
import { AuthProvider, useSessionQuery } from "./auth/AuthProvider";
import { Layout } from "./components/Layout";
import { lazyNamed, RouteBoundary } from "./components/RouteBoundary";
import { ErrorState, LoadingState } from "./components/ui";

const AccountPage = lazyNamed(() => import("./pages/AccountPage"), "AccountPage");
const ApiKeysPage = lazyNamed(() => import("./pages/ApiKeysPage"), "ApiKeysPage");
const AuditLogsPage = lazyNamed(() => import("./pages/AuditLogsPage"), "AuditLogsPage");
const ForgotPasswordPage = lazyNamed(() => import("./pages/AuthPages"), "ForgotPasswordPage");
const LoginPage = lazyNamed(() => import("./pages/AuthPages"), "LoginPage");
const RegisterPage = lazyNamed(() => import("./pages/AuthPages"), "RegisterPage");
const ResetPasswordPage = lazyNamed(() => import("./pages/AuthPages"), "ResetPasswordPage");
const VerifyEmailPage = lazyNamed(() => import("./pages/AuthPages"), "VerifyEmailPage");
const DeadLetterPage = lazyNamed(() => import("./pages/DeliveriesPage"), "DeadLetterPage");
const DeliveriesPage = lazyNamed(() => import("./pages/DeliveriesPage"), "DeliveriesPage");
const DeliveryDetailPage = lazyNamed(
  () => import("./pages/DeliveryDetailPage"),
  "DeliveryDetailPage",
);
const EndpointsPage = lazyNamed(() => import("./pages/EndpointsPage"), "EndpointsPage");
const InvitePage = lazyNamed(() => import("./pages/InvitePage"), "InvitePage");
const LivePage = lazyNamed(() => import("./pages/LivePage"), "LivePage");
const OverviewPage = lazyNamed(() => import("./pages/OverviewPage"), "OverviewPage");
const ReceiversPage = lazyNamed(() => import("./pages/ReceiversPage"), "ReceiversPage");
const TeamPage = lazyNamed(() => import("./pages/TeamPage"), "TeamPage");
const UsagePage = lazyNamed(() => import("./pages/UsagePage"), "UsagePage");

/** Where someone lands right after logging in: back on the invitation they came
 *  to accept, or on the dashboard. */
function AfterLogin() {
  const [params] = useSearchParams();
  const invite = params.get("invite");
  return <Navigate to={invite ? `/invite/${encodeURIComponent(invite)}` : "/overview"} replace />;
}

export function App() {
  const session = useSessionQuery();

  if (session.isPending) return <LoadingState />;
  if (session.isError) {
    return (
      <div className="mx-auto max-w-md p-8">
        <ErrorState error={session.error} onRetry={() => void session.refetch()} />
      </div>
    );
  }

  // Logged out: authentication, verification, reset, and invitations.
  if (session.data === null) {
    return (
      <RouteBoundary>
        <Routes>
          <Route path="/login" element={<LoginPage />} />
          <Route path="/register" element={<RegisterPage />} />
          <Route path="/forgot-password" element={<ForgotPasswordPage />} />
          <Route path="/reset-password" element={<ResetPasswordPage />} />
          <Route path="/verify-email" element={<VerifyEmailPage session={null} />} />
          <Route path="/invite/:token" element={<InvitePage session={null} />} />
          <Route path="/invitations/:token" element={<InvitePage session={null} />} />
          <Route path="*" element={<Navigate to="/login" replace />} />
        </Routes>
      </RouteBoundary>
    );
  }

  return (
    <RouteBoundary>
      <Routes>
        {/* Outside the dashboard: accepting an invitation must work even for
            someone who belongs to no organisation yet. */}
        <Route path="/invite/:token" element={<InvitePage session={session.data} />} />
        <Route path="/invitations/:token" element={<InvitePage session={session.data} />} />
        <Route path="/verify-email" element={<VerifyEmailPage session={session.data} />} />
        <Route path="/reset-password" element={<ResetPasswordPage />} />
        <Route path="/forgot-password" element={<ForgotPasswordPage />} />
        <Route path="/login" element={<AfterLogin />} />
        <Route
          path="*"
          element={
            <AuthProvider session={session.data}>
              <Routes>
                <Route element={<Layout />}>
                  <Route path="/overview" element={<OverviewPage />} />
                  <Route path="/endpoints" element={<EndpointsPage />} />
                  <Route path="/deliveries" element={<DeliveriesPage />} />
                  <Route path="/deliveries/:id" element={<DeliveryDetailPage />} />
                  <Route path="/dead-letter" element={<DeadLetterPage />} />
                  <Route path="/live" element={<LivePage />} />
                  <Route path="/receivers" element={<ReceiversPage />} />
                  <Route path="/api-keys" element={<ApiKeysPage />} />
                  <Route path="/audit-logs" element={<AuditLogsPage />} />
                  <Route path="/usage" element={<UsagePage />} />
                  <Route path="/team" element={<TeamPage />} />
                  <Route path="/account" element={<AccountPage />} />
                  <Route path="*" element={<Navigate to="/overview" replace />} />
                </Route>
              </Routes>
            </AuthProvider>
          }
        />
      </Routes>
    </RouteBoundary>
  );
}
