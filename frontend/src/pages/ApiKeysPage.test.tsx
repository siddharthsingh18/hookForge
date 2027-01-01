import { screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { describe, expect, it } from "vitest";
import type { ApiKey } from "../lib/types";
import { fakeApi, renderPage } from "../test/helpers";
import { ApiKeysPage } from "./ApiKeysPage";

const BASE_KEY: ApiKey = {
  id: "k1",
  name: "ingest-prod",
  prefix: "rly_live_abcd1234",
  scopes: ["events:write", "endpoints:read"],
  expires_at: "2028-01-01T00:00:00Z",
  rate_limit_per_sec: 120,
  allowed_cidrs: ["203.0.113.0/24"],
  last_used_at: null,
  revoked_at: null,
  created_at: "2026-11-11T10:00:00Z",
};

describe("ApiKeysPage", () => {
  it("renders scopes, CIDR allowlist, rate limit, expiry, and hides actions from viewers", async () => {
    fakeApi({
      "GET /v1/api-keys": {
        body: [
          BASE_KEY,
          { ...BASE_KEY, id: "k2", name: "expired-key", expires_at: "2020-01-01T00:00:00Z" },
        ],
      },
    });

    renderPage(<ApiKeysPage />, { role: "viewer" });

    expect(await screen.findByText("ingest-prod")).toBeInTheDocument();
    expect(screen.getAllByText("events:write")).not.toHaveLength(0);
    expect(screen.getAllByText("endpoints:read")).not.toHaveLength(0);
    expect(screen.getAllByText("120/s")).not.toHaveLength(0);
    expect(screen.getAllByText("203.0.113.0/24")).not.toHaveLength(0);
    expect(screen.getByText("Expired")).toBeInTheDocument();

    for (const action of ["Create API key", "Edit", "Revoke"]) {
      expect(screen.queryByRole("button", { name: action })).not.toBeInTheDocument();
    }
  });

  it("creates a scoped API key with expiry, rate limit, and CIDR allowlist and shows secret once", async () => {
    const user = userEvent.setup();
    const calls = fakeApi({
      "GET /v1/api-keys": { body: [] },
      "POST /v1/api-keys": {
        status: 201,
        body: { ...BASE_KEY, key: "rly_test_once_secret" },
      },
    });

    renderPage(<ApiKeysPage />);
    await screen.findByText("No API keys yet");

    await user.click(screen.getAllByRole("button", { name: "Create API key" })[0]!);
    const dialog = screen.getByRole("dialog", { name: "Create API key" });
    await user.type(within(dialog).getByLabelText("Name"), "automation-worker");
    await user.click(within(dialog).getByLabelText(/endpoints:write/));
    await user.type(within(dialog).getByLabelText("Expires in (days)"), "30");
    await user.type(within(dialog).getByLabelText("Rate limit (requests per second)"), "50");
    await user.type(within(dialog).getByLabelText("IP / CIDR allowlist"), "198.51.100.10/32");
    await user.click(within(dialog).getByRole("button", { name: "Create key" }));

    const secretModal = await screen.findByRole("dialog", { name: "Save this API key" });
    expect(within(secretModal).getByTestId("secret-value")).toHaveTextContent(
      "rly_test_once_secret",
    );

    const post = calls.find((c) => c.method === "POST");
    expect(post?.body).toEqual({
      name: "automation-worker",
      scopes: ["events:write", "endpoints:write"],
      expires_in_days: 30,
      rate_limit_per_sec: 50,
      allowed_cidrs: ["198.51.100.10/32"],
    });

    await user.click(within(secretModal).getByRole("button", { name: "I have saved it" }));
    expect(screen.queryByText("rly_test_once_secret")).not.toBeInTheDocument();
  });

  it("edits an existing API key scopes and limits via PATCH and validates bad CIDRs", async () => {
    const user = userEvent.setup();
    const calls = fakeApi({
      "GET /v1/api-keys": { body: [BASE_KEY] },
      "PATCH /v1/api-keys/k1": { body: { ...BASE_KEY, rate_limit_per_sec: 300 } },
    });

    renderPage(<ApiKeysPage />);
    await screen.findByText("ingest-prod");

    await user.click(screen.getByRole("button", { name: "Edit" }));
    const dialog = screen.getByRole("dialog", { name: "Edit API key" });
    const cidrInput = within(dialog).getByLabelText("IP / CIDR allowlist");
    await user.clear(cidrInput);
    await user.type(cidrInput, "bad-cidr");
    await user.click(within(dialog).getByRole("button", { name: "Save changes" }));
    expect(cidrInput).toHaveAttribute("aria-invalid", "true");
    expect(calls.some((c) => c.method === "PATCH")).toBe(false);

    await user.clear(cidrInput);
    const rateInput = within(dialog).getByLabelText("Rate limit (requests per second)");
    await user.clear(rateInput);
    await user.type(rateInput, "300");
    await user.click(within(dialog).getByRole("button", { name: "Save changes" }));

    await waitFor(() => expect(calls.some((c) => c.method === "PATCH")).toBe(true));
    const patch = calls.find((c) => c.method === "PATCH");
    expect(patch?.body).toMatchObject({
      name: "ingest-prod",
      rate_limit_per_sec: 300,
      allowed_cidrs: null,
    });
  });

  it("shows loading and error states cleanly", async () => {
    fakeApi({
      "GET /v1/api-keys": {
        status: 500,
        body: { code: "internal_error", message: "DB unavailable", request_id: "req-k" },
      },
    });

    renderPage(<ApiKeysPage />);
    expect(await screen.findByRole("alert")).toHaveTextContent("DB unavailable");
    expect(screen.getByRole("alert")).toHaveTextContent("req-k");
  });
});
