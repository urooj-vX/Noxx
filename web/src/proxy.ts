import { NextResponse, type NextRequest } from "next/server";

/**
 * DNS-rebinding guard. A page on another site can make its own hostname resolve to 127.0.0.1 and then read
 * this server as "same origin"; the Host header still carries the attacker's name. So every request must name
 * a loopback host, or a host listed in NOXX_ALLOWED_HOSTS (for a public, read-only deployment of the recorded
 * demo). Execution control additionally refuses any non-loopback host on its own (see lib/server/control.ts).
 */
const LOOPBACK = new Set(["127.0.0.1", "localhost", "[::1]"]);

function hostName(host: string | null): string | null {
  if (!host || host.length > 300) return null;
  const m = /^(\[[0-9a-fA-F:]+\]|[A-Za-z0-9.-]+)(?::(\d{1,5}))?$/.exec(host);
  return m ? m[1]!.toLowerCase() : null;
}

export function proxy(req: NextRequest) {
  const name = hostName(req.headers.get("host"));
  const extra = (process.env.NOXX_ALLOWED_HOSTS ?? "").split(",").map((s) => s.trim().toLowerCase()).filter(Boolean);
  if (!name || !(LOOPBACK.has(name) || extra.includes(name))) {
    return new NextResponse("Host not allowed.\n", { status: 421, headers: { "content-type": "text/plain" } });
  }
  if (req.nextUrl.pathname.startsWith("/api/control/") && !LOOPBACK.has(name)) {
    return new NextResponse("Execution control answers only on a loopback host.\n", { status: 403, headers: { "content-type": "text/plain" } });
  }
  return NextResponse.next();
}

export const config = { matcher: ["/((?!_next/static|_next/image|favicon.ico|icon.svg).*)"] };
