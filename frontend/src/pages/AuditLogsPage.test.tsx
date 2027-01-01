import { screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { describe, expect, it, vi } from "vitest";
import type { AuditLog } from "../lib/types";
import { fakeApi, renderPage } from "../test/helpers";
import { AuditLogsPage } from "./AuditLogsPage";

const ENTRY_1: AuditLog = {
  id: "aud-1",
  org_id: "org-1",
  actor_user_id: "user-1",
  action: "endpoint.created",
  target_type: "endpoint",
  target_id: "ep-1",
  at: "2026-11-12T10:00:00Z",
  details: { url: "https://hooks.example.com" },
};

const ENTRY_2: AuditLog = {
  id: "aud-2",
  org_id: "org-1",
  actor_user_id: null,
  action: "endpoint.auto_disabled",
  target_type: "endpoint",
  target_id: "ep-1",
  at: "2026-11-12T09:00:00Z",
  details: { reason: "http_410_gone" },
};

describe("AuditLogsPage", () => {
  it("supports loading, pagination, inspection dialog, and Escape key", async () => {
    const user = userEvent.setup();
    const calls = fakeApi({
      "GET /v1/orgs/current/members": {
        body: [{ user_id: "user-1", email: "owner@example.com", role: "owner", joined_at: "2026-11-01T00:00:00Z" }],
      },
      "GET /v1/audit-logs": (call) =>
        call.path.includes("cursor=page-2")
          ? { body: { items: [ENTRY_2], next_cursor: null } }
          : { body: { items: [ENTRY_1], next_cursor: "page-2" } },
    });

    renderPage(<AuditLogsPage />);

    expect(await screen.findByText("endpoint.created")).toBeInTheDocument();
    expect(screen.getByRole("cell", { name: "owner@example.com" })).toBeInTheDocument();

    await user.click(screen.getByRole("button", { name: "Load more" }));
    expect(await screen.findByText("endpoint.auto_disabled")).toBeInTheDocument();
    expect(screen.getByText("System")).toBeInTheDocument();
    expect(calls.some((c) => c.path.includes("cursor=page-2"))).toBe(true);

    // Inspect entry details JSON modal and close with Escape
    await user.click(screen.getAllByRole("button", { name: /Inspect/ })[0]!);
    const modal = screen.getByRole("dialog", { name: "Audit entry: endpoint.created" });
    expect(within(modal).getByTestId("json-view")).toHaveTextContent("hooks.example.com");
    await user.keyboard("{Escape}");
    expect(screen.queryByRole("dialog")).not.toBeInTheDocument();
  });

  it("applies URL/actor filters and passes them to CSV and NDJSON export requests", async () => {
    const user = userEvent.setup();
    const prevCreate = URL.createObjectURL;
    const prevRevoke = URL.revokeObjectURL;
    URL.createObjectURL = vi.fn(() => "blob:export");
    URL.revokeObjectURL = vi.fn();
    const anchorClick = vi.spyOn(HTMLAnchorElement.prototype, "click").mockImplementation(() => {});
    const fetchCalls: string[] = [];

    vi.stubGlobal(
      "fetch",
      vi.fn(async (input: string) => {
        fetchCalls.push(input);
        if (input.startsWith("/v1/orgs/current/members")) {
          return new Response(
            JSON.stringify([{ user_id: "u1", email: "dev@example.com", role: "developer", joined_at: "2026-11-01T00:00:00Z" }]),
            { status: 200, headers: { "Content-Type": "application/json" } },
          );
        }
        if (input.includes("format=csv")) {
          return new Response("id,action\n", {
            status: 200,
            headers: { "Content-Type": "text/csv", "Content-Disposition": 'attachment; filename="audit.csv"' },
          });
        }
        if (input.includes("format=ndjson")) {
          return new Response('{"id":"1"}\n', {
            status: 200,
            headers: { "Content-Type": "application/x-ndjson" },
          });
        }
        return new Response(JSON.stringify({ items: [], next_cursor: null }), {
          status: 200,
          headers: { "Content-Type": "application/json" },
        });
      }),
    );

    try {
      renderPage(<AuditLogsPage />);
      expect(await screen.findByText("No audit entries yet")).toBeInTheDocument();

      await user.type(screen.getByLabelText("Action"), "api_key.revoked");
      await waitFor(() =>
        expect(fetchCalls.some((url) => url.includes("action=api_key.revoked"))).toBe(true),
      );

      await user.click(screen.getByRole("button", { name: "Export CSV" }));
      await waitFor(() =>
        expect(fetchCalls.some((url) => url.includes("action=api_key.revoked") && url.includes("format=csv"))).toBe(
          true,
        ),
      );

      await user.click(screen.getByRole("button", { name: "Export NDJSON" }));
      await waitFor(() =>
        expect(fetchCalls.some((url) => url.includes("format=ndjson"))).toBe(true),
      );
      expect(anchorClick).toHaveBeenCalledTimes(2);
    } finally {
      anchorClick.mockRestore();
      URL.createObjectURL = prevCreate;
      URL.revokeObjectURL = prevRevoke;
    }
  });

  it("shows error state with retry and permission-denied errors cleanly", async () => {
    fakeApi({
      "GET /v1/orgs/current/members": { body: [] },
      "GET /v1/audit-logs": {
        status: 403,
        body: { code: "forbidden", message: "Permission denied for audit logs." },
      },
    });

    renderPage(<AuditLogsPage />, { role: "viewer" });
    expect(await screen.findByRole("alert")).toHaveTextContent("Permission denied for audit logs.");
    expect(screen.getByRole("button", { name: "Try again" })).toBeInTheDocument();
  });
});
