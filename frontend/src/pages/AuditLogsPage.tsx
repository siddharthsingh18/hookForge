import { useInfiniteQuery, useMutation, useQuery } from "@tanstack/react-query";
import { useState } from "react";
import { useSearchParams } from "react-router-dom";
import { JsonView } from "../components/JsonView";
import {
  Badge,
  Button,
  Card,
  EmptyState,
  ErrorState,
  Field,
  Input,
  LoadingState,
  Modal,
  PageHeader,
  Select,
  TABLE,
  TBODY,
  TD,
  TH,
  THEAD,
  TR,
  cx,
} from "../components/ui";
import { api, downloadFile } from "../lib/api";
import { fullDate, timeAgo } from "../lib/format";
import type { AuditLog, Member, Page } from "../lib/types";
import { DebouncedInput } from "./DeliveriesPage";

const FILTER_KEYS = ["action", "target_type", "target_id", "actor_user_id", "from", "to"] as const;
type FilterKey = (typeof FILTER_KEYS)[number];
type Filters = Partial<Record<FilterKey, string>>;

function useAuditFilters() {
  const [params, setParams] = useSearchParams();
  const filters: Filters = {};
  for (const key of FILTER_KEYS) {
    const value = params.get(key);
    if (value) filters[key] = value;
  }

  function setFilter(key: FilterKey, value: string) {
    setParams(
      (current) => {
        const next = new URLSearchParams(current);
        if (value) next.set(key, value);
        else next.delete(key);
        return next;
      },
      { replace: true },
    );
  }

  const active = FILTER_KEYS.some((key) => params.has(key));
  return { filters, setFilter, clear: () => setParams({}, { replace: true }), active };
}

function toIso(local: string | undefined): string | undefined {
  if (!local) return undefined;
  const date = new Date(local);
  return Number.isNaN(date.getTime()) ? undefined : date.toISOString();
}

function buildAuditQuery(filters: Filters): Record<string, string | undefined> {
  return {
    action: filters.action,
    target_type: filters.target_type,
    target_id: filters.target_id,
    actor_user_id: filters.actor_user_id,
    from: toIso(filters.from),
    to: toIso(filters.to),
  };
}

export function AuditLogsPage() {
  const { filters, setFilter, clear, active } = useAuditFilters();
  const [selected, setSelected] = useState<AuditLog | null>(null);

  const members = useQuery({
    queryKey: ["members"],
    queryFn: () => api<Member[]>("/v1/orgs/current/members"),
    staleTime: 60_000,
  });
  const memberEmails = new Map(members.data?.map((m) => [m.user_id, m.email]));

  const logs = useInfiniteQuery({
    queryKey: ["audit-logs", filters],
    queryFn: ({ pageParam }) =>
      api<Page<AuditLog>>("/v1/audit-logs", {
        query: {
          ...buildAuditQuery(filters),
          cursor: pageParam,
          limit: 25,
        },
      }),
    initialPageParam: null as string | null,
    getNextPageParam: (last) => last.next_cursor,
  });

  const exportLogs = useMutation({
    mutationFn: (format: "csv" | "ndjson") =>
      downloadFile("/v1/audit-logs", {
        query: {
          ...buildAuditQuery(filters),
          format,
          export_limit: 5000,
        },
        accept: format === "csv" ? "text/csv" : "application/x-ndjson",
        fallbackFilename: `audit-logs.${format}`,
      }),
  });

  const items = logs.data?.pages.flatMap((page) => page.items) ?? [];

  return (
    <>
      <PageHeader
        title="Audit log"
        description="Chronological record of security and configuration changes inside your organisation."
        action={
          <div className="flex flex-wrap gap-2">
            <Button
              size="sm"
              busy={exportLogs.isPending && exportLogs.variables === "csv"}
              onClick={() => exportLogs.mutate("csv")}
            >
              Export CSV
            </Button>
            <Button
              size="sm"
              busy={exportLogs.isPending && exportLogs.variables === "ndjson"}
              onClick={() => exportLogs.mutate("ndjson")}
            >
              Export NDJSON
            </Button>
          </div>
        }
      />

      {exportLogs.isError && (
        <div className="mb-4">
          <ErrorState error={exportLogs.error} />
        </div>
      )}

      <div className="mb-5 grid gap-3 rounded-xl border border-line bg-panel p-3.5 sm:grid-cols-2 lg:grid-cols-6">
        <Field label="Action">
          {(props) => (
            <DebouncedInput
              {...props}
              placeholder="endpoint.created"
              value={filters.action ?? ""}
              onCommit={(value) => setFilter("action", value)}
            />
          )}
        </Field>
        <Field label="Target type">
          {(props) => (
            <DebouncedInput
              {...props}
              placeholder="endpoint"
              value={filters.target_type ?? ""}
              onCommit={(value) => setFilter("target_type", value)}
            />
          )}
        </Field>
        <Field label="Target ID">
          {(props) => (
            <DebouncedInput
              {...props}
              placeholder="UUID or ID"
              value={filters.target_id ?? ""}
              onCommit={(value) => setFilter("target_id", value)}
            />
          )}
        </Field>
        <Field label="Actor">
          {(props) => (
            <Select
              {...props}
              value={filters.actor_user_id ?? ""}
              onChange={(event) => setFilter("actor_user_id", event.target.value)}
            >
              <option value="">Any actor</option>
              {members.data?.map((member) => (
                <option key={member.user_id} value={member.user_id}>
                  {member.email}
                </option>
              ))}
            </Select>
          )}
        </Field>
        <Field label="From">
          {(props) => (
            <Input
              {...props}
              type="datetime-local"
              value={filters.from ?? ""}
              onChange={(event) => setFilter("from", event.target.value)}
            />
          )}
        </Field>
        <Field label="To">
          {(props) => (
            <Input
              {...props}
              type="datetime-local"
              value={filters.to ?? ""}
              onChange={(event) => setFilter("to", event.target.value)}
            />
          )}
        </Field>
      </div>

      {active && (
        <div className="mb-4 flex items-center justify-between text-xs text-fg-2">
          <span>Showing filtered audit entries (exports include current filters).</span>
          <Button size="sm" variant="ghost" onClick={clear}>
            Clear filters
          </Button>
        </div>
      )}

      {logs.isPending && <LoadingState label="Loading audit logs…" />}
      {logs.isError && <ErrorState error={logs.error} onRetry={() => void logs.refetch()} />}

      {logs.data && items.length === 0 && (
        <EmptyState
          title={active ? "No matching audit entries" : "No audit entries yet"}
          action={
            active ? (
              <Button size="sm" onClick={clear}>
                Clear filters
              </Button>
            ) : undefined
          }
        >
          {active
            ? "Try broadening the action, actor, target, or date range filters."
            : "Administrative actions such as creating endpoints, keys, or invitations appear here."}
        </EmptyState>
      )}

      {items.length > 0 && (
        <>
          <Card className="overflow-x-auto">
            <table className={TABLE}>
              <thead className={THEAD}>
                <tr>
                  <th scope="col" className={TH}>When</th>
                  <th scope="col" className={TH}>Action</th>
                  <th scope="col" className={TH}>Target</th>
                  <th scope="col" className={TH}>Actor</th>
                  <th scope="col" className={cx(TH, "text-right")}>Details</th>
                </tr>
              </thead>
              <tbody className={TBODY}>
                {items.map((entry, index) => {
                  const actorLabel = entry.actor_user_id
                    ? (memberEmails.get(entry.actor_user_id) ?? entry.actor_user_id)
                    : "System";
                  const detailKeys = Object.keys(entry.details ?? {});
                  return (
                    <tr
                      key={entry.id}
                      style={{ animationDelay: `${Math.min(index, 12) * 24}ms` }}
                      className={cx(TR, "animate-rise [animation-fill-mode:both]")}
                    >
                      <td className={cx(TD, "whitespace-nowrap text-fg-2")} title={fullDate(entry.at)}>
                        {timeAgo(entry.at)}
                      </td>
                      <td className={TD}>
                        <Badge tone="slate" dot={false}>
                          <span className="font-mono text-xs text-fg">{entry.action}</span>
                        </Badge>
                      </td>
                      <td className={TD}>
                        <div className="text-xs font-medium text-fg">{entry.target_type}</div>
                        <div className="max-w-xs truncate font-mono text-2xs text-fg-3" title={entry.target_id}>
                          {entry.target_id}
                        </div>
                      </td>
                      <td className={cx(TD, "max-w-xs truncate text-xs text-fg-2")} title={actorLabel}>
                        {actorLabel}
                      </td>
                      <td className={cx(TD, "text-right")}>
                        <Button size="sm" variant="ghost" onClick={() => setSelected(entry)}>
                          {detailKeys.length > 0 ? `Inspect (${detailKeys.length})` : "Inspect"}
                        </Button>
                      </td>
                    </tr>
                  );
                })}
              </tbody>
            </table>
          </Card>

          {logs.hasNextPage && (
            <div className="mt-4 flex justify-center">
              <Button
                busy={logs.isFetchingNextPage}
                onClick={() => void logs.fetchNextPage()}
              >
                Load more
              </Button>
            </div>
          )}
        </>
      )}

      <Modal
        title={selected ? `Audit entry: ${selected.action}` : "Audit entry"}
        open={selected !== null}
        onClose={() => setSelected(null)}
      >
        {selected && (
          <div className="space-y-4">
            <dl className="grid grid-cols-2 gap-3 rounded-lg border border-line bg-canvas p-3 text-xs">
              <div>
                <dt className="text-fg-3">Timestamp</dt>
                <dd className="mt-0.5 text-fg">{fullDate(selected.at)}</dd>
              </div>
              <div>
                <dt className="text-fg-3">Actor</dt>
                <dd className="mt-0.5 truncate font-mono text-fg">
                  {selected.actor_user_id
                    ? (memberEmails.get(selected.actor_user_id) ?? selected.actor_user_id)
                    : "System"}
                </dd>
              </div>
              <div>
                <dt className="text-fg-3">Target</dt>
                <dd className="mt-0.5 truncate font-mono text-fg">
                  {selected.target_type}: {selected.target_id}
                </dd>
              </div>
              <div>
                <dt className="text-fg-3">Entry ID</dt>
                <dd className="mt-0.5 truncate font-mono text-fg">{selected.id}</dd>
              </div>
            </dl>
            <JsonView title="Details" value={selected.details} />
          </div>
        )}
      </Modal>
    </>
  );
}
