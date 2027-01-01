import { describe, expect, it } from "vitest";
import {
  cidrList,
  customHeadersError,
  eventTypes,
  isBlockedCustomHeader,
  mfaCode,
  optionalRateLimit,
} from "./validate";

describe("validate hardening rules", () => {
  it("allows wildcard subscription patterns matching backend ENDPOINT_EVENT_PATTERN", () => {
    expect(eventTypes(["*", "order.*", "invoice.paid"])).toBeUndefined();
    expect(eventTypes(["order paid"])).toContain("not a valid event type");
  });

  it("validates IPv4/IPv6 CIDR allowlists", () => {
    expect(cidrList("192.0.2.10, 10.0.0.0/8\n2001:db8::/32")).toBeUndefined();
    expect(cidrList("not-an-ip")).toContain("not a valid IP address");
    expect(cidrList("10.0.0.0/33")).toContain("between 0 and 32");
  });

  it("blocks reserved/unsafe custom headers and allows safe custom ones", () => {
    expect(isBlockedCustomHeader("Webhook-Signature")).toBe(true);
    expect(isBlockedCustomHeader("X-Relay-Foo")).toBe(true);
    expect(isBlockedCustomHeader("Authorization")).toBe(true);
    expect(isBlockedCustomHeader("X-Tenant-ID")).toBe(false);

    expect(
      customHeadersError([{ name: "X-Tenant-ID", value: "acme" }]),
    ).toBeUndefined();
    expect(
      customHeadersError([{ name: "Webhook-Id", value: "123" }]),
    ).toContain("reserved");
    expect(
      customHeadersError([{ name: "X-Bad", value: "line1\nline2" }]),
    ).toContain("control characters");
  });

  it("validates optional rate limits with custom bounds and MFA code lengths", () => {
    expect(optionalRateLimit("50000", 100_000)).toBeUndefined();
    expect(optionalRateLimit("50000", 10_000)).toContain("10,000");
    expect(mfaCode("123456")).toBeUndefined();
    expect(mfaCode("12")).toContain("6-digit");
  });
});
