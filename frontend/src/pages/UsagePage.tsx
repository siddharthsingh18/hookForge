import { useQuery } from "@tanstack/react-query";
import {
  Badge,
  Card,
  CountUp,
  ErrorState,
  LoadingState,
  Notice,
  PageHeader,
  SectionTitle,
  Stat,
  cx,
} from "../components/ui";
import { api } from "../lib/api";
import type { MonthlyUsage, PlanTier } from "../lib/types";

const PLAN_LABELS: Record<PlanTier, { label: string; tone: "slate" | "blue" | "green" }> = {
  free: { label: "Free plan", tone: "slate" },
  pro: { label: "Pro plan", tone: "blue" },
  enterprise: { label: "Enterprise plan", tone: "green" },
};

function QuotaMeter({
  label,
  used,
  limit,
  unit,
}: {
  label: string;
  used: number;
  limit: number;
  unit: string;
}) {
  const unlimited = limit === 0;
  const pct = unlimited ? 0 : Math.min(100, Math.round((used / limit) * 100));
  const tone = unlimited
    ? "bg-accent"
    : pct >= 100
      ? "bg-bad"
      : pct >= 80
        ? "bg-warn"
        : "bg-ok";

  return (
    <Card className="p-5">
      <div className="flex flex-wrap items-baseline justify-between gap-2">
        <h3 className="text-sm font-medium text-fg">{label}</h3>
        <span className="tabular font-mono text-xs text-fg-2">
          {used.toLocaleString()} / {unlimited ? "Unlimited" : `${limit.toLocaleString()} ${unit}`}
        </span>
      </div>
      <div className="mt-3 h-2 overflow-hidden rounded-full bg-hover" aria-hidden="true">
        <div
          className={cx("h-full rounded-full transition-[width] duration-300", tone)}
          style={{ width: unlimited ? "0%" : `${pct}%` }}
        />
      </div>
      <div className="mt-2 flex items-center justify-between text-xs text-fg-3">
        <span>
          {unlimited ? "No hard limit configured on this tier." : `${pct}% of quota used`}
        </span>
        {!unlimited && pct >= 100 && <span className="font-medium text-bad">Quota reached</span>}
        {!unlimited && pct >= 80 && pct < 100 && (
          <span className="font-medium text-warn">Approaching limit</span>
        )}
      </div>
    </Card>
  );
}

export function UsagePage() {
  const usageQuery = useQuery({
    queryKey: ["org-usage"],
    queryFn: () => api<MonthlyUsage>("/v1/orgs/current/usage"),
    refetchInterval: 30_000,
  });

  const data = usageQuery.data;
  const planMeta = data ? PLAN_LABELS[data.plan] : null;
  const eventsOverLimit =
    data && data.limits.monthly_events > 0 && data.usage.events_ingested >= data.limits.monthly_events;
  const endpointsOverLimit =
    data && data.limits.max_endpoints > 0 && data.usage.active_endpoints >= data.limits.max_endpoints;

  return (
    <>
      <PageHeader
        title="Usage & quotas"
        description="Current billing-period event ingestion, active endpoints, and data retention policy for this organisation."
        action={
          planMeta && (
            <Badge tone={planMeta.tone}>
              {planMeta.label}
            </Badge>
          )
        }
      />

      {usageQuery.isPending && <LoadingState label="Loading organisation usage…" />}
      {usageQuery.isError && (
        <ErrorState error={usageQuery.error} onRetry={() => void usageQuery.refetch()} />
      )}

      {data && (
        <div className="space-y-8">
          {(eventsOverLimit || endpointsOverLimit) && (
            <Notice tone="warn">
              {eventsOverLimit
                ? "Monthly event ingestion quota reached. New ingest requests return HTTP 429 until the next period or an administrator increases the plan."
                : "Active endpoint quota reached. Archive unused endpoints or contact an administrator to increase the limit."}
            </Notice>
          )}

          <section aria-labelledby="quotas-heading">
            <SectionTitle
              id="quotas-heading"
              action={
                <span className="font-mono text-xs text-fg-3">
                  Period: {data.period_start} to {data.period_end}
                </span>
              }
            >
              Plan quotas
            </SectionTitle>
            <div className="grid gap-4 md:grid-cols-2">
              <QuotaMeter
                label="Monthly events ingested"
                used={data.usage.events_ingested}
                limit={data.limits.monthly_events}
                unit="events"
              />
              <QuotaMeter
                label="Active endpoints"
                used={data.usage.active_endpoints}
                limit={data.limits.max_endpoints}
                unit="endpoints"
              />
            </div>
          </section>

          <section aria-labelledby="activity-heading">
            <SectionTitle id="activity-heading">Period delivery counters</SectionTitle>
            <Card className="p-5">
              <dl className="grid grid-cols-2 gap-6 sm:grid-cols-3 lg:grid-cols-6">
                <Stat label="Events ingested" value={<CountUp value={data.usage.events_ingested} />} />
                <Stat
                  label="Deliveries queued"
                  value={<CountUp value={data.usage.deliveries_created} />}
                />
                <Stat
                  label="Deliveries succeeded"
                  value={<CountUp value={data.usage.deliveries_succeeded} />}
                  tone="ok"
                />
                <Stat
                  label="Deliveries failed"
                  value={<CountUp value={data.usage.deliveries_failed} />}
                  tone={data.usage.deliveries_failed > 0 ? "warn" : undefined}
                />
                <Stat label="Attempts made" value={<CountUp value={data.usage.attempts_made} />} />
                <Stat
                  label="Active endpoints"
                  value={<CountUp value={data.usage.active_endpoints} />}
                />
              </dl>
            </Card>
          </section>

          <section aria-labelledby="retention-heading">
            <SectionTitle id="retention-heading">Retention policy</SectionTitle>
            <Card className="grid gap-6 p-5 sm:grid-cols-2">
              <div>
                <p className="text-xs text-fg-3">Events, deliveries & attempts retention</p>
                <p className="mt-1 text-lg font-semibold text-fg">
                  {data.limits.retention_days} days
                </p>
              </div>
              <div>
                <p className="text-xs text-fg-3">Audit logs retention</p>
                <p className="mt-1 text-lg font-semibold text-fg">
                  {data.limits.audit_retention_days} days
                </p>
              </div>
              <p className="text-xs text-fg-3 sm:col-span-2">
                Plan tier and quota limits are managed by server configuration (no self-serve billing
                endpoint is enabled on this deployment).
              </p>
            </Card>
          </section>
        </div>
      )}
    </>
  );
}
