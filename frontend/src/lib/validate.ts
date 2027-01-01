/**
 * Checks done in the browser before a form is sent.
 *
 * They exist for the person filling in the form: an immediate, specific message
 * next to the field, with no round trip to the server. They are not a security
 * boundary. The API validates everything again, because anyone can call it
 * without this page.
 */

export type Errors<K extends string> = Partial<Record<K, string>>;

const EMAIL = /^[^\s@]+@[^\s@]+\.[^\s@]+$/;
const ENDPOINT_EVENT_TYPE = /^[A-Za-z0-9_.*-]{1,200}$/;
const HEADER_NAME = /^[A-Za-z0-9_-]{1,100}$/;

const BLOCKED_HEADER_NAMES = new Set([
  "authorization",
  "baggage",
  "cf-connecting-ip",
  "connection",
  "content-encoding",
  "content-length",
  "content-md5",
  "content-type",
  "cookie",
  "expect",
  "forwarded",
  "host",
  "keep-alive",
  "origin",
  "proxy-authenticate",
  "proxy-authorization",
  "proxy-connection",
  "referer",
  "set-cookie",
  "te",
  "traceparent",
  "tracestate",
  "trailer",
  "transfer-encoding",
  "true-client-ip",
  "upgrade",
  "user-agent",
  "via",
  "webhook-id",
  "webhook-signature",
  "webhook-timestamp",
  "x-real-ip",
]);

const BLOCKED_HEADER_PREFIXES = ["proxy-", "sec-", "webhook-", "x-forwarded-", "x-relay-"];

export function requiredText(value: string, what: string): string | undefined {
  return value.trim() ? undefined : `Enter ${what}.`;
}

export function emailAddress(value: string): string | undefined {
  if (!value.trim()) return "Enter your email address.";
  return EMAIL.test(value.trim()) ? undefined : "Enter a valid email address, like name@example.com.";
}

export function newPassword(value: string): string | undefined {
  if (!value) return "Choose a password.";
  if (value.length < 10) return "Use at least 10 characters.";
  if (value.length > 128) return "Use at most 128 characters.";
  return undefined;
}

export function webhookUrl(value: string): string | undefined {
  const url = value.trim();
  if (!url) return "Enter the URL that should receive your events.";
  if (!/^https?:\/\//i.test(url)) return "The URL must start with https:// (or http://).";
  try {
    new URL(url);
  } catch {
    return "This is not a valid URL.";
  }
  return undefined;
}

export function eventTypes(types: string[]): string | undefined {
  const bad = types.find((type) => !ENDPOINT_EVENT_TYPE.test(type));
  if (bad) {
    return `"${bad}" is not a valid event type. Use letters, numbers, dots, dashes, underscores, and *.`;
  }
  return types.length > 100 ? "Use at most 100 event types." : undefined;
}

export function optionalRateLimit(value: string, max = 10_000): string | undefined {
  const text = value.trim();
  if (!text) return undefined;
  const number = Number(text);
  if (!Number.isInteger(number) || number < 1) {
    return "Enter a whole number of 1 or more, or leave it empty.";
  }
  return number > max ? `Use ${max.toLocaleString()} or less.` : undefined;
}

export function parseCidrList(text: string): string[] {
  return text
    .split(/[\s,]+/)
    .map((part) => part.trim())
    .filter(Boolean);
}

function isValidIpv4(ip: string): boolean {
  const parts = ip.split(".");
  if (parts.length !== 4) return false;
  return parts.every((part) => /^\d{1,3}$/.test(part) && Number(part) >= 0 && Number(part) <= 255);
}

function isValidIpv6(ip: string): boolean {
  if (!ip.includes(":")) return false;
  try {
    new URL(`http://[${ip}]/`);
    return true;
  } catch {
    return false;
  }
}

export function cidrList(text: string): string | undefined {
  const entries = parseCidrList(text);
  if (entries.length > 50) return "Use at most 50 IP addresses or CIDR ranges.";
  for (const entry of entries) {
    const slash = entry.indexOf("/");
    const ip = slash === -1 ? entry : entry.slice(0, slash);
    const prefixRaw = slash === -1 ? null : entry.slice(slash + 1);
    const v4 = isValidIpv4(ip);
    const v6 = !v4 && isValidIpv6(ip);
    if (!v4 && !v6) return `"${entry}" is not a valid IP address or CIDR range.`;
    if (prefixRaw !== null) {
      if (!/^\d{1,3}$/.test(prefixRaw)) return `"${entry}" has an invalid prefix length.`;
      const prefix = Number(prefixRaw);
      const max = v4 ? 32 : 128;
      if (prefix < 0 || prefix > max) return `"${entry}" prefix must be between 0 and ${max}.`;
    }
  }
  return undefined;
}

export interface CustomHeaderDraft {
  name: string;
  value: string;
}

export function isBlockedCustomHeader(name: string): boolean {
  const lower = name.trim().toLowerCase();
  return (
    BLOCKED_HEADER_NAMES.has(lower) ||
    BLOCKED_HEADER_PREFIXES.some((prefix) => lower.startsWith(prefix))
  );
}

export function customHeadersError(entries: CustomHeaderDraft[]): string | undefined {
  const nonEmpty = entries.filter((e) => e.name.trim() !== "" || e.value.trim() !== "");
  if (nonEmpty.length > 20) return "Use at most 20 custom headers.";
  const seen = new Set<string>();
  for (const row of nonEmpty) {
    const name = row.name.trim();
    const value = row.value.trim();
    if (!name) return "Every custom header needs a name.";
    if (!HEADER_NAME.test(name)) {
      return `Header "${name}" may only use letters, numbers, '-' and '_'.`;
    }
    if (isBlockedCustomHeader(name)) {
      return `Header "${name}" is reserved and cannot be overridden.`;
    }
    const lower = name.toLowerCase();
    if (seen.has(lower)) return `Duplicate custom header "${name}".`;
    seen.add(lower);
    if (/[\r\n\x00]/.test(value)) {
      return `Header "${name}" must not contain line breaks or control characters.`;
    }
    if (value.length > 1024) {
      return `Header "${name}" exceeds the 1,024-character limit.`;
    }
  }
  return undefined;
}

export function mfaCode(value: string): string | undefined {
  const cleaned = value.trim();
  if (!cleaned) return "Enter your 6-digit authenticator code or a recovery code.";
  if (cleaned.length < 6 || cleaned.length > 32) {
    return "Enter a 6-digit code or a recovery code.";
  }
  return undefined;
}

/** Drop the entries that are undefined, so "no errors" is an empty object. */
export function collect<K extends string>(errors: Record<K, string | undefined>): Errors<K> {
  const result: Errors<K> = {};
  for (const key of Object.keys(errors) as K[]) {
    if (errors[key]) result[key] = errors[key];
  }
  return result;
}

export function hasErrors(errors: object): boolean {
  return Object.keys(errors).length > 0;
}
