/** Shapes returned by the hookForge API. They mirror the backend's response models. */

export type Role = "owner" | "developer" | "viewer";
export type ApiKeyScope = "events:write" | "events:read" | "endpoints:read" | "endpoints:write";
export type PlanTier = "free" | "pro" | "enterprise";

export interface User {
  id: string;
  email: string;
  email_verified?: boolean;
  mfa_enabled?: boolean;
}

export interface MfaChallenge {
  mfa_required: true;
  mfa_token: string;
}

export interface MfaSetup {
  secret: string;
  otpauth_uri: string;
}

export interface MfaRecoveryCodes {
  recovery_codes: string[];
}

export interface StatusOut {
  status: string;
}

export interface Organization {
  id: string;
  name: string;
  role: Role;
}

export interface Session {
  user: User;
  organizations: Organization[];
}

export type EndpointStatus = "active" | "paused" | "disabled";
export type BreakerState = "closed" | "open" | "half_open";

export interface Endpoint {
  id: string;
  url: string;
  description: string;
  event_types: string[];
  custom_headers?: Record<string, string>;
  status: EndpointStatus;
  rate_limit_per_sec: number | null;
  breaker_state: BreakerState;
  disabled_at?: string | null;
  disabled_reason?: string | null;
  created_at: string;
  updated_at: string;
}

export interface EndpointCreated extends Endpoint {
  secret: string;
}

export interface EndpointHealth {
  endpoint_id: string;
  attempts: number;
  successes: number;
  success_rate: number | null;
  p95_ms: number | null;
}

export interface RotatedSecret {
  secret: string;
  previous_secret_expires_at: string;
}

export interface ApiKey {
  id: string;
  name: string;
  prefix: string;
  scopes?: ApiKeyScope[];
  expires_at?: string | null;
  rate_limit_per_sec?: number | null;
  allowed_cidrs?: string[] | null;
  last_used_at: string | null;
  revoked_at: string | null;
  created_at: string;
}

export interface ApiKeyCreated extends ApiKey {
  key: string;
}

export type ReceiverMode = "ok" | "error" | "rate_limit" | "slow" | "timeout";

export interface Receiver {
  id: string;
  name: string;
  url: string;
  mode: ReceiverMode;
  status_code: number;
  delay_ms: number;
  retry_after_seconds: number;
  requests_received: number;
  last_received_at: string | null;
  created_at: string;
}

export type DeliveryStatus = "pending" | "in_flight" | "retrying" | "succeeded" | "dead";

export type ErrorKind =
  | "timeout"
  | "dns"
  | "tls"
  | "connect"
  | "http_status"
  | "ssrf_blocked"
  | "other";

export interface Delivery {
  id: string;
  event_id: string;
  event_type: string;
  endpoint_id: string;
  endpoint_url: string;
  status: DeliveryStatus;
  attempts: number;
  next_attempt_at: string;
  last_error: string | null;
  created_at: string;
  updated_at: string;
}

export interface Attempt {
  id: string;
  attempt_number: number;
  started_at: string;
  duration_ms: number;
  status_code: number | null;
  error_kind: ErrorKind | null;
  response_snippet: string | null;
  request_headers: Record<string, string>;
  response_headers: Record<string, string> | null;
}

export interface DeliveryDetail extends Delivery {
  payload: Record<string, unknown>;
  endpoint_status: EndpointStatus;
  endpoint_breaker_state: BreakerState;
  attempt_log: Attempt[];
}

export interface Page<T> {
  items: T[];
  next_cursor: string | null;
}

/** One message on the live feed. */
export interface LiveUpdate {
  type: "delivery.attempt";
  delivery_id: string;
  event_id: string;
  event_type: string;
  endpoint_id: string;
  status: DeliveryStatus;
  attempt: number;
  status_code: number | null;
  error_kind: ErrorKind | null;
  duration_ms: number;
  at: string;
}

export interface Member {
  user_id: string;
  email: string;
  role: Role;
  joined_at: string;
}

export interface Invitation {
  id: string;
  email: string;
  role: Role;
  expires_at: string;
  created_at: string;
}

/** The token goes in the invitation link and is shown once. */
export interface InvitationCreated extends Invitation {
  token: string;
}

/** What someone holding an invitation link is allowed to see. */
export interface InvitationInfo {
  organization_name: string;
  email: string;
  role: Role;
  expires_at: string;
}

/** GET /v1/stats/overview: the last 24 hours, hour by hour. */
export interface StatsBucket {
  start: string;
  succeeded: number;
  failed: number;
  p95_ms: number | null;
}

export interface EndpointSeries {
  endpoint_id: string;
  succeeded: number[];
  failed: number[];
}

export interface Overview {
  since: string;
  buckets: StatsBucket[];
  endpoints: EndpointSeries[];
  deliveries_by_status: Record<DeliveryStatus, number>;
  events: number;
  attempts: number;
  successes: number;
  success_rate: number | null;
  p95_ms: number | null;
}

export interface AuditLog {
  id: string;
  org_id: string;
  actor_user_id: string | null;
  action: string;
  target_type: string;
  target_id: string;
  at: string;
  details: Record<string, unknown>;
}

export interface UsageLimits {
  monthly_events: number;
  max_endpoints: number;
  retention_days: number;
  audit_retention_days: number;
}

export interface UsageCounters {
  events_ingested: number;
  deliveries_created: number;
  deliveries_succeeded: number;
  deliveries_failed: number;
  attempts_made: number;
  active_endpoints: number;
}

export interface MonthlyUsage {
  plan: PlanTier;
  period_start: string;
  period_end: string;
  limits: UsageLimits;
  usage: UsageCounters;
}
