import { lookup as dnsLookup } from 'node:dns/promises';
import { isIPv4, isIPv6 } from 'node:net';

export interface ResolvedAddress {
  address: string;
  family: number;
}

export type DnsLookupFn = (hostname: string) => Promise<ResolvedAddress[]>;

export const defaultDnsLookup: DnsLookupFn = async (hostname: string) => {
  const results = await dnsLookup(hostname, { all: true, verbatim: true });
  return results.map((r) => ({ address: r.address, family: r.family }));
};

const BLOCKED_HOSTNAMES = new Set([
  'localhost',
  'localhost.localdomain',
  'metadata',
  'metadata.google.internal',
  'metadata.goog',
]);

function ipv4ToInt(ip: string): number | null {
  const parts = ip.split('.');
  if (parts.length !== 4) return null;
  let value = 0;
  for (const part of parts) {
    if (!/^\d+$/.test(part)) return null;
    const n = Number(part);
    if (n < 0 || n > 255) return null;
    value = ((value << 8) | n) >>> 0;
  }
  return value;
}

function inIpv4Cidr(ipInt: number, baseIp: string, prefixLen: number): boolean {
  const baseInt = ipv4ToInt(baseIp);
  if (baseInt === null) return false;
  const mask = prefixLen === 0 ? 0 : (0xffffffff << (32 - prefixLen)) >>> 0;
  return (ipInt & mask) === (baseInt & mask);
}

function isBlockedIpv4(ip: string): boolean {
  const ipInt = ipv4ToInt(ip);
  if (ipInt === null) return true;

  return (
    inIpv4Cidr(ipInt, '0.0.0.0', 8) || // Unspecified / "this network"
    inIpv4Cidr(ipInt, '10.0.0.0', 8) || // RFC 1918 private
    inIpv4Cidr(ipInt, '100.64.0.0', 10) || // CGNAT
    inIpv4Cidr(ipInt, '127.0.0.0', 8) || // Loopback
    inIpv4Cidr(ipInt, '169.254.0.0', 16) || // Link-local / cloud metadata
    inIpv4Cidr(ipInt, '172.16.0.0', 12) || // RFC 1918 private
    inIpv4Cidr(ipInt, '192.168.0.0', 16) || // RFC 1918 private
    inIpv4Cidr(ipInt, '224.0.0.0', 4) || // Multicast
    inIpv4Cidr(ipInt, '240.0.0.0', 4) // Reserved & broadcast
  );
}

function expandIpv6(address: string): number[] | null {
  const withoutZone = address.split('%')[0].toLowerCase();
  const halves = withoutZone.split('::');
  if (halves.length > 2) return null;

  const parseGroups = (segment: string): number[] | null => {
    if (!segment) return [];
    const parts = segment.split(':');
    const out: number[] = [];
    for (let i = 0; i < parts.length; i++) {
      const part = parts[i];
      if (part.includes('.')) {
        // Dotted-quad tail (must be last)
        if (i !== parts.length - 1) return null;
        const v4 = ipv4ToInt(part);
        if (v4 === null) return null;
        out.push((v4 >>> 16) & 0xffff, v4 & 0xffff);
      } else {
        if (!/^[0-9a-f]{1,4}$/.test(part)) return null;
        out.push(parseInt(part, 16));
      }
    }
    return out;
  };

  if (halves.length === 1) {
    const groups = parseGroups(halves[0]);
    return groups && groups.length === 8 ? groups : null;
  }

  const left = parseGroups(halves[0]);
  const right = parseGroups(halves[1]);
  if (!left || !right) return null;
  const missing = 8 - left.length - right.length;
  if (missing < 0) return null;
  return [...left, ...new Array<number>(missing).fill(0), ...right];
}

function groupsToIpv4(high: number, low: number): string {
  return `${(high >>> 8) & 0xff}.${high & 0xff}.${(low >>> 8) & 0xff}.${low & 0xff}`;
}

function isBlockedIpv6(ip: string): boolean {
  const groups = expandIpv6(ip);
  if (!groups) return true;

  const allZero = groups.every((g) => g === 0);
  if (allZero) return true; // :: unspecified

  const isLoopback =
    groups.slice(0, 7).every((g) => g === 0) && groups[7] === 1;
  if (isLoopback) return true; // ::1 loopback

  // IPv4-mapped IPv6 (::ffff:0:0/96) — block all IPv4-mapped addresses carrying blocked IPs
  // and always block loopback/private/metadata forms.
  const isV4Mapped =
    groups.slice(0, 5).every((g) => g === 0) && groups[5] === 0xffff;
  if (isV4Mapped) {
    const embedded = groupsToIpv4(groups[6], groups[7]);
    // Explicitly block all IPv4-mapped IPv6 literals to prevent SSRF bypasses
    if (isBlockedIpv4(embedded)) return true;
    return true;
  }

  // Deprecated IPv4-compatible IPv6 (::0:0/96)
  const isV4Compat = groups.slice(0, 6).every((g) => g === 0);
  if (isV4Compat) return true;

  // NAT64 well-known prefix (64:ff9b::/96)
  const isNat64 =
    groups[0] === 0x0064 &&
    groups[1] === 0xff9b &&
    groups.slice(2, 6).every((g) => g === 0);
  if (isNat64) {
    return isBlockedIpv4(groupsToIpv4(groups[6], groups[7]));
  }

  // Unique local addresses fc00::/7 (includes AWS metadata fd00:ec2::254)
  if ((groups[0] & 0xfe00) === 0xfc00) return true;

  // Link-local fe80::/10
  if ((groups[0] & 0xffc0) === 0xfe80) return true;

  // Multicast ff00::/8
  if ((groups[0] & 0xff00) === 0xff00) return true;

  return false;
}

export function isBlockedIp(address: string): boolean {
  const cleaned = address.trim().replace(/^\[/, '').replace(/\]$/, '');
  if (isIPv4(cleaned)) return isBlockedIpv4(cleaned);
  if (isIPv6(cleaned)) return isBlockedIpv6(cleaned);
  return true;
}

function normalizeHostname(hostname: string): string {
  return hostname.trim().toLowerCase().replace(/\.+$/, '').replace(/^\[/, '').replace(/\]$/, '');
}

function isBlockedHostname(hostname: string): boolean {
  if (!hostname) return true;
  if (BLOCKED_HOSTNAMES.has(hostname)) return true;
  if (
    hostname.endsWith('.localhost') ||
    hostname.endsWith('.local') ||
    hostname.endsWith('.internal')
  ) {
    return true;
  }
  return false;
}

/**
 * Validate a user-provided custom OpenAI-compatible base URL against SSRF risks.
 */
export async function validateCustomBaseUrl(
  rawUrl: string,
  lookupFn: DnsLookupFn = defaultDnsLookup,
): Promise<URL> {
  if (typeof rawUrl !== 'string' || !rawUrl.trim()) {
    throw new Error('Custom base URL is required.');
  }

  let parsed: URL;
  try {
    parsed = new URL(rawUrl.trim());
  } catch {
    throw new Error('Custom base URL is not a valid URL.');
  }

  if (parsed.protocol !== 'https:') {
    throw new Error('Custom base URL must use https://.');
  }

  if (parsed.username !== '' || parsed.password !== '') {
    throw new Error('Custom base URL must not include embedded credentials.');
  }

  const hostname = normalizeHostname(parsed.hostname);
  if (isBlockedHostname(hostname)) {
    throw new Error('Custom base URL host is not allowed.');
  }

  if (isIPv4(hostname) || isIPv6(hostname)) {
    if (isBlockedIp(hostname)) {
      throw new Error('Custom base URL cannot point to a private or reserved IP address.');
    }
    return parsed;
  }

  let addresses: ResolvedAddress[];
  try {
    addresses = await lookupFn(hostname);
  } catch {
    throw new Error('Could not resolve custom base URL hostname.');
  }

  if (!Array.isArray(addresses) || addresses.length === 0) {
    throw new Error('Custom base URL hostname did not resolve to any IP address.');
  }

  for (const record of addresses) {
    if (!record || typeof record.address !== 'string' || isBlockedIp(record.address)) {
      throw new Error('Custom base URL resolves to a blocked private or reserved IP address.');
    }
  }

  return parsed;
}

/**
 * Fetch a custom external endpoint with SSRF validation, manual redirect blocking,
 * and a 10-second timeout.
 */
export async function safeFetch(
  rawUrl: string,
  init: RequestInit = {},
  lookupFn: DnsLookupFn = defaultDnsLookup,
  fetchFn: typeof fetch = fetch,
): Promise<Response> {
  const validated = await validateCustomBaseUrl(rawUrl, lookupFn);

  const timeoutSignal = AbortSignal.timeout(10_000);
  const signal = init.signal
    ? AbortSignal.any([init.signal, timeoutSignal])
    : timeoutSignal;

  const response = await fetchFn(validated.toString(), {
    ...init,
    redirect: 'manual',
    signal,
  });

  if (
    response.type === 'opaqueredirect' ||
    (response.status >= 300 && response.status < 400)
  ) {
    throw new Error('Redirects are not allowed for custom endpoints.');
  }

  return response;
}
