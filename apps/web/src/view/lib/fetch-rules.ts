// The link rules the web applies before it hands a link to the api (which does
// every fetch): which addresses and links a fetch may reach, and the failures a
// fetch reports. Pure: no network.

export type FetchFailure =
    | "invalid_link"
    | "blocked_address"
    | "host_not_allowed"
    | "robots_disallowed"
    | "site_refused"
    | "not_found"
    | "timeout"
    | "too_large"
    | "bad_content_type"
    | "too_many_redirects"
    | "http_error"
    | "network_error";

export type FetchOutcome =
    | {
          ok: true;
          url: string;
          status: number;
          contentType: string;
          body: string;
      }
    | {
          ok: false;
          reason: FetchFailure;
          status: number | null;
          detail: string;
          /** Final URL of the failing hop (when known). */
          url?: string;
          /** Normalized hostname of `url` for memory keys (`normalizeMemoryHost` in domain). */
          host?: string;
      };
function parseIpv4(ip: string): number[] | null {
    const parts = ip.split(".");
    if (parts.length !== 4) return null;
    const octets: number[] = [];
    for (const part of parts) {
        if (part === "" || !/^\d+$/.test(part)) return null;
        const n = Number(part);
        if (n > 255) return null;
        octets.push(n);
    }
    return octets;
}

function ipv4InCidr(
    octets: number[],
    base: number[],
    prefixLen: number,
): boolean {
    const ip =
        ((octets[0]! << 24) |
            (octets[1]! << 16) |
            (octets[2]! << 8) |
            octets[3]!) >>>
        0;
    const network =
        ((base[0]! << 24) | (base[1]! << 16) | (base[2]! << 8) | base[3]!) >>>
        0;
    const mask = prefixLen === 0 ? 0 : (~0 << (32 - prefixLen)) >>> 0;
    return (ip & mask) === (network & mask);
}

function stripIpv6Brackets(ip: string): string {
    const trimmed = ip.trim();
    if (trimmed.startsWith("[") && trimmed.endsWith("]")) {
        return trimmed.slice(1, -1);
    }
    return trimmed;
}

function ipv4OctetsToHextets(octets: number[]): [bigint, bigint] {
    const v =
        ((octets[0]! << 24) |
            (octets[1]! << 16) |
            (octets[2]! << 8) |
            octets[3]!) >>>
        0;
    return [BigInt(v >>> 16), BigInt(v & 0xffff)];
}

function expandIpv6SegmentList(segments: string[]): string[] | null {
    const out: string[] = [];
    for (const seg of segments) {
        if (seg.includes(".")) {
            const octets = parseIpv4(seg);
            if (!octets) return null;
            const [hi, lo] = ipv4OctetsToHextets(octets);
            out.push(hi.toString(16), lo.toString(16));
        } else if (seg) {
            out.push(seg);
        }
    }
    return out;
}

function expandIpv6(ip: string): bigint[] | null {
    const lower = stripIpv6Brackets(ip).toLowerCase();
    if (!/^[0-9a-f:.]+$/i.test(lower)) return null;
    let head: string[];
    let tail: string[];
    if (lower.includes("::")) {
        const [h, t] = lower.split("::");
        const headRaw = h ? h.split(":").filter(Boolean) : [];
        const tailRaw = t ? t.split(":").filter(Boolean) : [];
        const headExpanded = expandIpv6SegmentList(headRaw);
        const tailExpanded = expandIpv6SegmentList(tailRaw);
        if (!headExpanded || !tailExpanded) return null;
        head = headExpanded;
        tail = tailExpanded;
    } else {
        const expanded = expandIpv6SegmentList(lower.split(":"));
        if (!expanded) return null;
        head = expanded;
        tail = [];
    }
    const missing = 8 - head.length - tail.length;
    if (missing < 0) return null;
    const parts = [...head, ...Array(missing).fill("0"), ...tail];
    if (parts.length !== 8) return null;
    try {
        return parts.map((p) => BigInt(`0x${p}`));
    } catch {
        return null;
    }
}

function ipv6InCidr(
    parts: bigint[],
    base: bigint[],
    prefixLen: number,
): boolean {
    let ip = 0n;
    for (const part of parts) {
        ip = (ip << 16n) | part;
    }
    let network = 0n;
    for (const part of base) {
        network = (network << 16n) | part;
    }
    const shift = 128 - prefixLen;
    return ip >> BigInt(shift) === network >> BigInt(shift);
}

function isPrivateIpv4(octets: number[]): boolean {
    if (octets.join(".") === "255.255.255.255") return true;
    const checks: Array<[number[], number]> = [
        [[0, 0, 0, 0], 8],
        [[10, 0, 0, 0], 8],
        [[100, 64, 0, 0], 10],
        [[127, 0, 0, 0], 8],
        [[169, 254, 0, 0], 16],
        [[172, 16, 0, 0], 12],
        [[192, 0, 0, 0], 24],
        [[192, 0, 2, 0], 24],
        [[192, 168, 0, 0], 16],
        [[198, 18, 0, 0], 15],
        [[198, 51, 100, 0], 24],
        [[203, 0, 113, 0], 24],
        [[224, 0, 0, 0], 4],
        [[240, 0, 0, 0], 4],
    ];
    return checks.some(([base, len]) => ipv4InCidr(octets, base, len));
}

function isPrivateIpv6(parts: bigint[]): boolean {
    // Every prefix below is refused outright rather than by its embedded
    // IPv4 address: a recipe site never needs a tunnel or transition address,
    // and refusing the prefix leaves nothing to mis-parse.
    const checks: Array<[bigint[], number]> = [
        // ::/96: unspecified, loopback and the deprecated IPv4-compatible form
        [[0n, 0n, 0n, 0n, 0n, 0n, 0n, 0n], 96],
        // ::ffff:0:0:0/96: IPv4-translated (SIIT)
        [[0n, 0n, 0n, 0n, 0xffffn, 0n, 0n, 0n], 96],
        // 100::/64: discard-only
        [[0x0100n, 0n, 0n, 0n, 0n, 0n, 0n, 0n], 64],
        // 64:ff9b::/96 NAT64 and 64:ff9b:1::/48 local-use NAT64
        [[0x0064n, 0xff9bn, 0n, 0n, 0n, 0n, 0n, 0n], 96],
        [[0x0064n, 0xff9bn, 0x0001n, 0n, 0n, 0n, 0n, 0n], 48],
        // 2001::/32 Teredo, 2001:db8::/32 documentation
        [[0x2001n, 0n, 0n, 0n, 0n, 0n, 0n, 0n], 32],
        [[0x2001n, 0x0db8n, 0n, 0n, 0n, 0n, 0n, 0n], 32],
        // 2002::/16 6to4
        [[0x2002n, 0n, 0n, 0n, 0n, 0n, 0n, 0n], 16],
        // fc00::/7 unique local, fe80::/10 link-local, fec0::/10 site-local,
        // ff00::/8 multicast
        [[0xfc00n, 0n, 0n, 0n, 0n, 0n, 0n, 0n], 7],
        [[0xfe80n, 0n, 0n, 0n, 0n, 0n, 0n, 0n], 10],
        [[0xfec0n, 0n, 0n, 0n, 0n, 0n, 0n, 0n], 10],
        [[0xff00n, 0n, 0n, 0n, 0n, 0n, 0n, 0n], 8],
    ];
    if (checks.some(([base, len]) => ipv6InCidr(parts, base, len))) {
        return true;
    }
    // ::ffff:a.b.c.d (IPv4-mapped) is judged by the address it carries.
    if (parts.slice(0, 5).every((p) => p === 0n) && parts[5] === 0xffffn) {
        const octets = [
            Number(parts[6]! >> 8n),
            Number(parts[6]! & 0xffn),
            Number(parts[7]! >> 8n),
            Number(parts[7]! & 0xffn),
        ];
        return isPrivateIpv4(octets);
    }
    return false;
}

export function isPublicAddress(ip: string): boolean {
    const trimmed = stripIpv6Brackets(ip.trim());
    if (!trimmed) return false;
    const v4 = parseIpv4(trimmed);
    if (v4) return !isPrivateIpv4(v4);
    if (trimmed.includes(":")) {
        const parts = expandIpv6(trimmed);
        if (!parts) return false;
        return !isPrivateIpv6(parts);
    }
    return false;
}
