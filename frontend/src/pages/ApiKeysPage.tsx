import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { type FormEvent, useState } from "react";
import { useAuth } from "../auth/AuthProvider";
import { SecretReveal } from "../components/SecretReveal";
import {
  Badge,
  Button,
  Card,
  ConfirmDialog,
  EmptyState,
  ErrorState,
  Field,
  Input,
  LoadingState,
  Modal,
  PageHeader,
} from "../components/ui";
import { api, fieldErrors } from "../lib/api";
import { fullDate, timeAgo } from "../lib/format";
import type { ApiKey, ApiKeyCreated, ApiKeyScope } from "../lib/types";
import {
  cidrList,
  collect,
  type Errors,
  hasErrors,
  optionalRateLimit,
  parseCidrList,
  requiredText,
} from "../lib/validate";

const KEYS = ["api-keys"] as const;

const SCOPE_OPTIONS: { value: ApiKeyScope; label: string; hint: string }[] = [
  { value: "events:write", label: "events:write", hint: "Send events and batch events" },
  { value: "events:read", label: "events:read", hint: "Read events and delivery history" },
  { value: "endpoints:read", label: "endpoints:read", hint: "List and inspect endpoints" },
  { value: "endpoints:write", label: "endpoints:write", hint: "Create, edit, and delete endpoints" },
];

/** A copy-and-paste request that sends one event with the new key. */
export function usageExample(key: string): string {
  return [
    `curl -X POST ${window.location.origin}/v1/events \\`,
    `  -H "Authorization: Bearer ${key}" \\`,
    `  -H "Content-Type: application/json" \\`,
    `  -H "Idempotency-Key: order-42-paid" \\`,
    `  -d '{"type": "order.paid", "payload": {"order_id": 42}}'`,
  ].join("\n");
}

function toLocalDateTimeValue(iso: string | null | undefined): string {
  if (!iso) return "";
  const d = new Date(iso);
  if (Number.isNaN(d.getTime())) return "";
  const pad = (n: number) => String(n).padStart(2, "0");
  return `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())}T${pad(d.getHours())}:${pad(d.getMinutes())}`;
}

function isExpired(key: ApiKey): boolean {
  return Boolean(key.expires_at && new Date(key.expires_at).getTime() <= Date.now());
}

function ApiKeyFormModal({
  editing,
  open,
  onClose,
  onCreated,
}: {
  editing: ApiKey | null;
  open: boolean;
  onClose: () => void;
  onCreated: (created: ApiKeyCreated) => void;
}) {
  const queryClient = useQueryClient();
  const [name, setName] = useState(editing?.name ?? "");
  const [scopes, setScopes] = useState<ApiKeyScope[]>(
    editing?.scopes?.length ? editing.scopes : ["events:write"],
  );
  const [expiresInDays, setExpiresInDays] = useState("");
  const [expiresAtLocal, setExpiresAtLocal] = useState(() =>
    toLocalDateTimeValue(editing?.expires_at),
  );
  const [rateLimit, setRateLimit] = useState(editing?.rate_limit_per_sec?.toString() ?? "");
  const [cidrsText, setCidrsText] = useState(editing?.allowed_cidrs?.join(", ") ?? "");
  const [clientErrors, setClientErrors] = useState<
    Errors<"name" | "scopes" | "expires_in_days" | "expires_at" | "rate_limit_per_sec" | "allowed_cidrs">
  >({});

  const save = useMutation({
    mutationFn: () => {
      const parsedCidrs = parseCidrList(cidrsText);
      const rateValue = rateLimit.trim() ? Number(rateLimit.trim()) : null;
      if (editing) {
        const isoExpiry = expiresAtLocal.trim()
          ? new Date(expiresAtLocal.trim()).toISOString()
          : null;
        return api<ApiKey>(`/v1/api-keys/${editing.id}`, {
          method: "PATCH",
          body: {
            name: name.trim(),
            scopes,
            expires_at: isoExpiry,
            rate_limit_per_sec: rateValue,
            allowed_cidrs: parsedCidrs.length > 0 ? parsedCidrs : null,
          },
        });
      }
      const body: Record<string, unknown> = {
        name: name.trim(),
        scopes,
      };
      if (expiresInDays.trim()) body.expires_in_days = Number(expiresInDays.trim());
      if (rateValue !== null) body.rate_limit_per_sec = rateValue;
      if (parsedCidrs.length > 0) body.allowed_cidrs = parsedCidrs;
      return api<ApiKeyCreated>("/v1/api-keys", { method: "POST", body });
    },
    onSuccess: async (saved) => {
      await queryClient.invalidateQueries({ queryKey: KEYS });
      onClose();
      if (!editing && "key" in saved) onCreated(saved as ApiKeyCreated);
    },
  });

  function toggleScope(scope: ApiKeyScope) {
    setScopes((current) =>
      current.includes(scope) ? current.filter((item) => item !== scope) : [...current, scope],
    );
  }

  function validateExpiry(): string | undefined {
    if (!editing) {
      const raw = expiresInDays.trim();
      if (!raw) return undefined;
      const days = Number(raw);
      if (!Number.isInteger(days) || days < 1 || days > 3650) {
        return "Enter a whole number between 1 and 3,650 days.";
      }
      return undefined;
    }
    const raw = expiresAtLocal.trim();
    if (!raw) return undefined;
    const parsed = new Date(raw);
    if (Number.isNaN(parsed.getTime())) return "Enter a valid expiration date and time.";
    if (parsed.getTime() <= Date.now()) return "Expiration must be in the future.";
    return undefined;
  }

  function submit(event: FormEvent) {
    event.preventDefault();
    const expiryErr = validateExpiry();
    const found = collect({
      name: requiredText(name, "a name for the key"),
      scopes: scopes.length === 0 ? "Select at least one permission scope." : undefined,
      expires_in_days: editing ? undefined : expiryErr,
      expires_at: editing ? expiryErr : undefined,
      rate_limit_per_sec: optionalRateLimit(rateLimit, 100_000),
      allowed_cidrs: cidrList(cidrsText),
    });
    setClientErrors(found);
    if (hasErrors(found)) {
      save.reset();
      return;
    }
    save.mutate();
  }

  const serverErrors = fieldErrors(save.error);
  const errors = hasErrors(clientErrors) ? clientErrors : serverErrors;
  const hasFieldErr = Object.values(errors).some(Boolean);

  return (
    <Modal title={editing ? "Edit API key" : "Create API key"} open={open} onClose={onClose}>
      <form onSubmit={submit} className="space-y-4" noValidate>
        <Field label="Name" hint="For example the service that will use it." error={errors.name}>
          {(props) => (
            <Input
              {...props}
              value={name}
              onChange={(event) => setName(event.target.value)}
              placeholder="orders-service"
            />
          )}
        </Field>

        <fieldset>
          <legend className="mb-1.5 text-[13px] font-medium text-fg">Scopes</legend>
          <div className="space-y-2 rounded-lg border border-line bg-canvas/50 p-3">
            {SCOPE_OPTIONS.map((option) => (
              <label
                key={option.value}
                className="flex cursor-pointer items-start gap-2.5 text-xs text-fg-2"
              >
                <input
                  type="checkbox"
                  checked={scopes.includes(option.value)}
                  onChange={() => toggleScope(option.value)}
                  className="mt-0.5 rounded border-line-strong accent-accent"
                />
                <span>
                  <span className="font-mono font-medium text-fg">{option.label}</span>{" "}
                  <span className="text-fg-3">— {option.hint}</span>
                </span>
              </label>
            ))}
          </div>
          {errors.scopes && (
            <p role="alert" className="mt-1.5 text-xs text-bad">
              {errors.scopes}
            </p>
          )}
        </fieldset>

        {!editing ? (
          <Field
            label="Expires in (days)"
            hint="Optional (1–3650 days). Leave empty for a key that does not expire."
            error={errors.expires_in_days}
          >
            {(props) => (
              <Input
                {...props}
                type="number"
                min={1}
                max={3650}
                inputMode="numeric"
                placeholder="90"
                value={expiresInDays}
                onChange={(event) => setExpiresInDays(event.target.value)}
              />
            )}
          </Field>
        ) : (
          <Field
            label="Expires at"
            hint="Leave empty to remove expiration."
            error={errors.expires_at}
          >
            {(props) => (
              <Input
                {...props}
                type="datetime-local"
                value={expiresAtLocal}
                onChange={(event) => setExpiresAtLocal(event.target.value)}
              />
            )}
          </Field>
        )}

        <Field
          label="Rate limit (requests per second)"
          hint="Optional per-key cap (1–100,000)."
          error={errors.rate_limit_per_sec}
        >
          {(props) => (
            <Input
              {...props}
              type="number"
              min={1}
              max={100_000}
              inputMode="numeric"
              placeholder="250"
              value={rateLimit}
              onChange={(event) => setRateLimit(event.target.value)}
            />
          )}
        </Field>

        <Field
          label="IP / CIDR allowlist"
          hint="Optional. Separate IPv4/IPv6 addresses or CIDR blocks with commas."
          error={errors.allowed_cidrs}
        >
          {(props) => (
            <Input
              {...props}
              placeholder="203.0.113.0/24, 198.51.100.12"
              value={cidrsText}
              onChange={(event) => setCidrsText(event.target.value)}
            />
          )}
        </Field>

        {save.isError && !hasFieldErr && <ErrorState error={save.error} />}
        <div className="flex justify-end gap-3">
          <Button onClick={onClose}>Cancel</Button>
          <Button type="submit" variant="primary" busy={save.isPending}>
            {editing ? "Save changes" : "Create key"}
          </Button>
        </div>
      </form>
    </Modal>
  );
}

export function ApiKeysPage() {
  const { canEdit } = useAuth();
  const queryClient = useQueryClient();
  const [formState, setFormState] = useState<{ open: boolean; editing: ApiKey | null }>({
    open: false,
    editing: null,
  });
  const [created, setCreated] = useState<ApiKeyCreated | null>(null);
  const [revoking, setRevoking] = useState<ApiKey | null>(null);

  const keys = useQuery({
    queryKey: KEYS,
    queryFn: () => api<ApiKey[]>("/v1/api-keys"),
    refetchInterval: 15_000, // "last used" changes as the key is used
  });

  const revoke = useMutation({
    mutationFn: (key: ApiKey) => api<void>(`/v1/api-keys/${key.id}`, { method: "DELETE" }),
    onSuccess: async () => {
      setRevoking(null);
      await queryClient.invalidateQueries({ queryKey: KEYS });
    },
  });

  const addButton = canEdit && (
    <Button variant="primary" onClick={() => setFormState({ open: true, editing: null })}>
      Create API key
    </Button>
  );

  return (
    <>
      <PageHeader
        title="API keys"
        description="Your backend uses an API key to send events or manage endpoints programmatically. Treat keys like passwords."
        action={addButton}
      />

      {keys.isPending && <LoadingState label="Loading API keys…" />}
      {keys.isError && <ErrorState error={keys.error} onRetry={() => void keys.refetch()} />}
      {keys.data?.length === 0 && (
        <EmptyState title="No API keys yet" action={addButton}>
          Create a key, then send your first event with it.
        </EmptyState>
      )}
      {keys.data && keys.data.length > 0 && (
        <Card className="relative overflow-x-auto">
          <table className="min-w-full text-[13px]">
            <thead className="border-b border-line text-left text-xs text-fg-3">
              <tr>
                <th scope="col" className="px-5 py-3">Name</th>
                <th scope="col" className="px-5 py-3">Key</th>
                <th scope="col" className="px-5 py-3">Scopes & limits</th>
                <th scope="col" className="px-5 py-3">Expires</th>
                <th scope="col" className="px-5 py-3">Last used</th>
                <th scope="col" className="px-5 py-3">
                  <span className="sr-only">Actions</span>
                </th>
              </tr>
            </thead>
            <tbody className="divide-y divide-line">
              {keys.data.map((key, index) => {
                const expired = isExpired(key);
                const inactive = Boolean(key.revoked_at) || expired;
                const scopes = key.scopes?.length ? key.scopes : (["events:write"] as ApiKeyScope[]);
                return (
                  <tr
                    key={key.id}
                    style={{ animationDelay: `${Math.min(index, 12) * 40}ms` }}
                    className={`animate-rise [animation-fill-mode:both] ${inactive ? "text-fg-3" : "text-fg-2"}`}
                  >
                    <td className={`px-5 py-3 font-medium ${inactive ? "" : "text-fg"}`}>
                      <div>{key.name}</div>
                      <div className="mt-0.5 text-2xs font-normal text-fg-3" title={fullDate(key.created_at)}>
                        created {timeAgo(key.created_at)}
                      </div>
                    </td>
                    <td className="px-5 py-3 font-mono text-xs">{key.prefix}…</td>
                    <td className="px-5 py-3">
                      <div className="flex flex-wrap gap-1">
                        {scopes.map((scope) => (
                          <span
                            key={scope}
                            className="rounded border border-line bg-raised px-1.5 py-0.5 font-mono text-2xs text-fg-2"
                          >
                            {scope}
                          </span>
                        ))}
                        {key.rate_limit_per_sec != null && (
                          <span className="rounded border border-line px-1.5 py-0.5 text-2xs">
                            {key.rate_limit_per_sec}/s
                          </span>
                        )}
                        {key.allowed_cidrs && key.allowed_cidrs.length > 0 && (
                          <span
                            className="rounded border border-line px-1.5 py-0.5 font-mono text-2xs"
                            title={key.allowed_cidrs.join(", ")}
                          >
                            {key.allowed_cidrs.length === 1
                              ? key.allowed_cidrs[0]
                              : `${key.allowed_cidrs.length} CIDRs`}
                          </span>
                        )}
                      </div>
                    </td>
                    <td className="px-5 py-3" title={fullDate(key.expires_at ?? null)}>
                      {key.expires_at ? (
                        expired ? (
                          <Badge tone="amber">Expired</Badge>
                        ) : (
                          timeAgo(key.expires_at)
                        )
                      ) : (
                        "Never"
                      )}
                    </td>
                    <td className="px-5 py-3" title={fullDate(key.last_used_at)}>
                      {timeAgo(key.last_used_at)}
                    </td>
                    <td className="px-5 py-3 text-right">
                      {key.revoked_at ? (
                        <Badge tone="red">Revoked</Badge>
                      ) : (
                        canEdit && (
                          <div className="inline-flex gap-1">
                            <Button
                              size="sm"
                              variant="ghost"
                              onClick={() => setFormState({ open: true, editing: key })}
                            >
                              Edit
                            </Button>
                            <Button size="sm" variant="ghost" onClick={() => setRevoking(key)}>
                              Revoke
                            </Button>
                          </div>
                        )
                      )}
                    </td>
                  </tr>
                );
              })}
            </tbody>
          </table>
        </Card>
      )}

      {formState.open && (
        <ApiKeyFormModal
          key={formState.editing?.id ?? "new-key"}
          editing={formState.editing}
          open={formState.open}
          onClose={() => setFormState({ open: false, editing: null })}
          onCreated={(newKey) => setCreated(newKey)}
        />
      )}

      <Modal
        title="Save this API key"
        open={created !== null}
        onClose={() => setCreated(null)}
        dismissible={false}
      >
        {created && (
          <>
            <SecretReveal label={`API key "${created.name}"`} secret={created.key} />
            <div className="mt-4">
              <p className="text-sm font-medium text-fg">Send your first event</p>
              <p className="mt-1 text-xs text-fg-3">
                Run this from your backend or a terminal. The key goes in the Authorization header.
              </p>
              <pre
                data-testid="usage-example"
                className="mt-2 overflow-x-auto rounded-lg border border-line bg-canvas p-3.5 font-mono text-xs leading-relaxed text-fg-2"
              >
                {usageExample(created.key)}
              </pre>
            </div>
            <div className="mt-5 flex justify-end">
              <Button variant="primary" onClick={() => setCreated(null)}>
                I have saved it
              </Button>
            </div>
          </>
        )}
      </Modal>

      <ConfirmDialog
        open={revoking !== null}
        title="Revoke this API key?"
        confirmLabel="Revoke key"
        danger
        busy={revoke.isPending}
        error={revoke.isError ? revoke.error : undefined}
        onConfirm={() => revoking && revoke.mutate(revoking)}
        onClose={() => setRevoking(null)}
      >
        Anything still using <strong>{revoking?.name}</strong> will immediately stop being able to
        send events. This cannot be undone.
      </ConfirmDialog>
    </>
  );
}
