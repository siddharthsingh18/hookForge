import { screen } from "@testing-library/react";
import { describe, expect, it } from "vitest";
import type { MonthlyUsage } from "../lib/types";
import { fakeApi, renderPage } from "../test/helpers";
import { UsagePage } from "./UsagePage";

const USAGE: MonthlyUsage = {
  plan: "free",
  period_start: "2027-01-01",
  period_end: "2027-01-31",
  limits: {
    monthly_events: 100_000,
    max_endpoints: 10,
    retention_days: 30,
    audit_retention_days: 90,
  },
  usage: {
    events_ingested: 85_000,
    deliveries_created: 120_000,
    deliveries_succeeded: 118_500,
    deliveries_failed: 250,
    attempts_made: 125_000,
    active_endpoints: 10,
  },
};

describe("UsagePage", () => {
  it("renders quotas, approaching/exceeded warnings, counters, and retention policy", async () => {
    fakeApi({ "GET /v1/orgs/current/usage": { body: USAGE } });

    renderPage(<UsagePage />);

    expect(await screen.findByText("Free plan")).toBeInTheDocument();
    expect(screen.getByText("85,000 / 100,000 events")).toBeInTheDocument();
    expect(screen.getByText("Approaching limit")).toBeInTheDocument();
    expect(screen.getByText("10 / 10 endpoints")).toBeInTheDocument();
    expect(screen.getByText("Quota reached")).toBeInTheDocument();
    expect(screen.getByText(/Active endpoint quota reached/)).toBeInTheDocument();
    expect(screen.getByText("30 days")).toBeInTheDocument();
    expect(screen.getByText("90 days")).toBeInTheDocument();
    expect(screen.getByText("Period: 2027-01-01 to 2027-01-31")).toBeInTheDocument();
  });

  it("renders unlimited quotas cleanly for enterprise plans", async () => {
    fakeApi({
      "GET /v1/orgs/current/usage": {
        body: {
          ...USAGE,
          plan: "enterprise",
          limits: {
            monthly_events: 0,
            max_endpoints: 0,
            retention_days: 365,
            audit_retention_days: 730,
          },
        },
      },
    });

    renderPage(<UsagePage />);

    expect(await screen.findByText("Enterprise plan")).toBeInTheDocument();
    expect(screen.getAllByText(/Unlimited/)).toHaveLength(2);
    expect(screen.getAllByText("No hard limit configured on this tier.")).toHaveLength(2);
  });

  it("shows error state with request id and retry on failure", async () => {
    fakeApi({
      "GET /v1/orgs/current/usage": {
        status: 500,
        body: { code: "internal_error", message: "Usage query failed.", request_id: "req-u1" },
      },
    });

    renderPage(<UsagePage />);
    expect(await screen.findByRole("alert")).toHaveTextContent("Usage query failed.");
    expect(screen.getByRole("alert")).toHaveTextContent("req-u1");
    expect(screen.getByRole("button", { name: "Try again" })).toBeInTheDocument();
  });
});
