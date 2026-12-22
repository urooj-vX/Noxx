import { describe, expect, it } from "vitest";
import { controlConfig, controlToken, hostName, isLoopbackHost, OPERATOR, PLAN_FILE, REASON, refuse, RUN_ID, scrubText, type GuardInput } from "@/lib/server/control";
import { proxy } from "@/proxy";
import { NextRequest } from "next/server";

const good = (over: Partial<GuardInput> = {}): GuardInput => ({
  method: "POST",
  host: "127.0.0.1:4400",
  origin: "http://127.0.0.1:4400",
  secFetchSite: "same-origin",
  contentType: "application/json",
  token: controlToken(),
  ...over,
});

describe("execution control: request authenticity", () => {
  it("accepts a same-origin loopback request carrying the page token", () => {
    expect(refuse(good())).toBeNull();
    expect(refuse(good({ host: "localhost:4400", origin: "http://localhost:4400" }))).toBeNull();
    expect(refuse(good({ secFetchSite: null }))).toBeNull(); // older clients omit the header; Origin still binds it
  });

  it("refuses DNS rebinding: an attacker hostname resolving to 127.0.0.1 is still not a loopback Host", () => {
    expect(refuse(good({ host: "evil.example:4400", origin: "http://evil.example:4400" }))).toMatch(/loopback/);
    expect(refuse(good({ host: "127.0.0.1.evil.example", origin: "http://127.0.0.1.evil.example" }))).toMatch(/loopback/);
  });

  it("refuses cross-origin and cross-site requests", () => {
    expect(refuse(good({ origin: "http://evil.example" }))).toMatch(/cross-origin/);
    expect(refuse(good({ origin: null }))).toMatch(/cross-origin/);
    expect(refuse(good({ origin: "http://127.0.0.1:9999" }))).toMatch(/cross-origin/);
    expect(refuse(good({ secFetchSite: "cross-site" }))).toMatch(/cross-site/);
  });

  it("refuses simple requests (no preflight) and anything without the exact token", () => {
    expect(refuse(good({ contentType: "text/plain" }))).toMatch(/json/);
    expect(refuse(good({ contentType: "application/x-www-form-urlencoded" }))).toMatch(/json/);
    expect(refuse(good({ token: null }))).toMatch(/token/);
    expect(refuse(good({ token: controlToken().slice(0, -1) + "x" }))).toMatch(/token/);
    expect(refuse(good({ method: "GET" }))).toMatch(/method/);
  });

  it("parses Host headers strictly", () => {
    expect(hostName("127.0.0.1:4400")).toBe("127.0.0.1");
    expect(hostName("[::1]:4400")).toBe("[::1]");
    expect(hostName("LOCALHOST")).toBe("localhost");
    expect(hostName("a b")).toBeNull();
    expect(hostName("127.0.0.1:4400/x")).toBeNull();
    expect(isLoopbackHost("0.0.0.0:4400")).toBe(false);
    expect(isLoopbackHost(null)).toBe(false);
  });
});

describe("execution control: inputs are identifiers, never paths or commands", () => {
  it("plan files are bare names inside the plans directory", () => {
    expect(PLAN_FILE.test("fixture-inventory.json")).toBe(true);
    for (const bad of ["../x.json", "a/b.json", "/etc/passwd.json", ".hidden.json", "x.json\n", "x.sh", "x.json/.."]) expect(PLAN_FILE.test(bad)).toBe(false);
  });
  it("run ids cannot traverse", () => {
    expect(RUN_ID.test("fixture-inventory-20261222-061500z")).toBe(true);
    for (const bad of ["..", "../x", "a/b", ".noxx-ui", ""]) expect(RUN_ID.test(bad)).toBe(false);
  });
  it("reasons are short single-line text and operators are names", () => {
    expect(REASON.test("stop: wrong plan")).toBe(true);
    expect(REASON.test("ab")).toBe(false);
    expect(REASON.test("line\nbreak")).toBe(false);
    expect(REASON.test("x".repeat(201))).toBe(false);
    expect(OPERATOR.test("alice")).toBe(true);
    expect(OPERATOR.test("--by=x")).toBe(false);
    expect(OPERATOR.test("a b")).toBe(false);
  });
});

describe("execution control: configuration", () => {
  it("is off unless explicitly enabled, and needs both directories", () => {
    expect(controlConfig({} as NodeJS.ProcessEnv).enabled).toBe(false);
    expect(controlConfig({ NOXX_CONTROL: "1" } as unknown as NodeJS.ProcessEnv).enabled).toBe(false);
    expect(controlConfig({ NOXX_CONTROL: "1", NOXX_RUNS_DIR: "/r" } as unknown as NodeJS.ProcessEnv).enabled).toBe(false);
    const c = controlConfig({ NOXX_CONTROL: "1", NOXX_RUNS_DIR: "/r", NOXX_PLANS_DIR: "/p", NOXX_HOME: "/h", NOXX_OPERATOR: "alice" } as unknown as NodeJS.ProcessEnv);
    expect(c).toMatchObject({ enabled: true, runsDir: "/r", plansDir: "/p", home: "/h", operator: "alice", python: "/h/.venv/bin/python" });
    expect(controlConfig({ NOXX_CONTROL: "1", NOXX_RUNS_DIR: "/r", NOXX_PLANS_DIR: "/p", NOXX_OPERATOR: "-x y" } as unknown as NodeJS.ProcessEnv).enabled).toBe(false);
  });
  it("removes machine paths from text shown in the browser", () => {
    expect(scrubText("PlanError: /h/src failed for /r/run-1 and /p/x.json", { home: "/h", runsDir: "/r", plansDir: "/p" })).toBe("PlanError: $NOXX_HOME/src failed for $RUNS/run-1 and $PLANS/x.json");
  });
});

describe("host guard (proxy)", () => {
  const req = (host: string, path = "/live") => new NextRequest(`http://${host}${path}`, { headers: { host } });
  it("serves loopback hosts and refuses every other Host header", () => {
    expect(proxy(req("127.0.0.1:4400")).status).toBe(200);
    expect(proxy(req("localhost:4400")).status).toBe(200);
    expect(proxy(req("evil.example:4400")).status).toBe(421);
  });
  it("a host allowed for a public read-only demo still cannot reach execution control", () => {
    process.env.NOXX_ALLOWED_HOSTS = "demo.example";
    try {
      expect(proxy(req("demo.example", "/demo")).status).toBe(200);
      expect(proxy(req("demo.example", "/api/control/start")).status).toBe(403);
    } finally {
      delete process.env.NOXX_ALLOWED_HOSTS;
    }
  });
});

describe("public deployment (NOXX_PUBLIC=1)", () => {
  const req = (path: string, host = "noxx.example") => new NextRequest(`https://${host}${path}`, { headers: { host } });
  it("serves the website and demo, and nothing of the live runtime or the control plane", () => {
    process.env.NOXX_PUBLIC = "1";
    process.env.NOXX_ALLOWED_HOSTS = "noxx.example";
    try {
      for (const ok of ["/", "/demo", "/demo/r/inventory-watch-mode/brief"]) expect(proxy(req(ok)).status, ok).toBe(200);
      for (const gone of ["/live", "/live/launch", "/live/r/x", "/api/control/start", "/api/live/runs/x/head"]) expect(proxy(req(gone)).status, gone).toBe(404);
      // even from loopback, and even if execution control is also switched on
      expect(proxy(req("/api/control/start", "127.0.0.1:4400")).status).toBe(404);
      expect(controlConfig({ NOXX_PUBLIC: "1", NOXX_CONTROL: "1", NOXX_RUNS_DIR: "/r", NOXX_PLANS_DIR: "/p" } as unknown as NodeJS.ProcessEnv).enabled).toBe(false);
    } finally {
      delete process.env.NOXX_PUBLIC;
      delete process.env.NOXX_ALLOWED_HOSTS;
    }
  });
});
