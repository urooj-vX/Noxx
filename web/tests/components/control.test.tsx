// @vitest-environment jsdom
import { act, fireEvent, render, screen, within } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { PlanSummary } from "@/lib/server/control";
import "./setup";

const router = { push: vi.fn(), refresh: vi.fn() };
vi.mock("next/navigation", () => ({ useRouter: () => router }));

const { LaunchForm, RunControls } = await import("@/components/control/actions");
const { ConnectRepo, ShiftForm } = await import("@/components/control/shift");
const { PlanCard } = await import("@/components/control/plan-card");

const fetchMock = vi.fn();
const answer = (body: unknown, status = 200) => fetchMock.mockResolvedValueOnce(new Response(JSON.stringify(body), { status, headers: { "content-type": "application/json" } }));
const sent = (k = 0) => {
  const [url, init] = fetchMock.mock.calls[k] as [string, RequestInit];
  return { url, body: JSON.parse(String(init.body)) as Record<string, unknown>, headers: init.headers as Record<string, string> };
};
const submit = async (el: HTMLElement) => {
  await act(async () => {
    fireEvent.click(el);
  });
};

beforeEach(() => {
  fetchMock.mockReset();
  router.push.mockReset();
  router.refresh.mockReset();
  vi.stubGlobal("fetch", fetchMock);
});
afterEach(() => vi.unstubAllGlobals());

const plan: PlanSummary = {
  ok: true,
  file: "semver-161.json",
  sha256: "ab".repeat(32),
  queue_id: "q-20261222-0100",
  fixture: false,
  github: "uroojzahranaqvi/python-semanticversion",
  commit: "0123456789abcdef0123",
  issues: [{ number: 161, reproducer: "tests/test_issue_161.py", tests: ["python", "-m", "unittest"], harness_ok: true }],
  watch: null,
  provider: { mode: "disabled", model: null, key: null },
  sonar: null,
  budget: { max_requests: 20 },
  max_repair_attempts: 1,
  repair_seconds: 1200,
  max_queue_seconds: 6 * 3600,
};

describe("LaunchForm: Start stays disabled until the typed confirmation matches", () => {
  it("enables Start only for the exact queue id and posts the plan with the confirmation", async () => {
    render(<LaunchForm token="tok" plan="semver-161.json" queueId="q-20261222-0100" disabledReason={null} />);
    const input = screen.getByLabelText(/to approve these limits and start the run/);
    const start = screen.getByRole("button", { name: /Start run/ }) as HTMLButtonElement;
    expect(start.disabled).toBe(true);
    fireEvent.change(input, { target: { value: "q-20261222-010" } });
    expect(start.disabled).toBe(true);
    fireEvent.change(input, { target: { value: "Q-20261222-0100" } });
    expect(start.disabled).toBe(true);
    fireEvent.change(input, { target: { value: "q-20261222-0100" } });
    expect(start.disabled).toBe(false);

    answer({ ok: true, run: "night-1", message: "Run night-1 started." });
    await submit(start);
    const req = sent();
    expect(req.url).toBe("/api/control/start");
    expect(req.headers["x-noxx-control"]).toBe("tok");
    expect(req.body).toEqual({ plan: "semver-161.json", confirm: "q-20261222-0100" });
    expect(screen.getByRole("status").textContent).toBe("Run night-1 started.");
    expect(router.push).toHaveBeenCalledWith("/live/r/night-1");
    expect(router.refresh).toHaveBeenCalled();
  });

  it("shows the server's refusal and does not navigate", async () => {
    render(<LaunchForm token="tok" plan="p.json" queueId="q1" disabledReason={null} />);
    fireEvent.change(screen.getByLabelText(/to approve/), { target: { value: "q1" } });
    answer({ ok: false, error: "A plan was already started in this minute; wait and try again." }, 409);
    await submit(screen.getByRole("button", { name: /Start run/ }));
    expect(screen.getByRole("alert").textContent).toBe("A plan was already started in this minute; wait and try again.");
    expect(router.push).not.toHaveBeenCalled();
  });

  it("reports an unreachable workspace without claiming anything started", async () => {
    render(<LaunchForm token="tok" plan="p.json" queueId="q1" disabledReason={null} />);
    fireEvent.change(screen.getByLabelText(/to approve/), { target: { value: "q1" } });
    fetchMock.mockRejectedValueOnce(new TypeError("network down"));
    await submit(screen.getByRole("button", { name: /Start run/ }));
    expect(screen.getByRole("alert").textContent).toMatch(/^The workspace server did not answer\. Nothing is confirmed/);
  });

  it("a response with no JSON body is reported with its status", async () => {
    render(<LaunchForm token="tok" plan="p.json" queueId="q1" disabledReason={null} />);
    fireEvent.change(screen.getByLabelText(/to approve/), { target: { value: "q1" } });
    fetchMock.mockResolvedValueOnce(new Response("gateway", { status: 502 }));
    await submit(screen.getByRole("button", { name: /Start run/ }));
    expect(screen.getByRole("alert").textContent).toBe("The workspace answered 502 with no details.");
  });

  it("is locked with the reason when starting is not allowed", () => {
    render(<LaunchForm token="tok" plan="p.json" queueId="q1" disabledReason="Another run is already in progress." />);
    expect((screen.getByLabelText(/to approve/) as HTMLInputElement).disabled).toBe(true);
    expect((screen.getByRole("button", { name: /Start run/ }) as HTMLButtonElement).disabled).toBe(true);
    expect(screen.getByText("Another run is already in progress.")).toBeTruthy();
  });
});

describe("RunControls", () => {
  it("a running run can be cancelled only with a reason of at least three characters", async () => {
    render(<RunControls token="tok" run="night-1" running canResume={false} replay={null} />);
    expect(screen.queryByRole("button", { name: /Resume run/ })).toBeNull();
    fireEvent.click(screen.getByRole("button", { name: /Cancel run/ }));
    const confirm = screen.getByRole("button", { name: /Cancel run/ }) as HTMLButtonElement;
    expect(confirm.disabled).toBe(true);
    fireEvent.change(screen.getByLabelText(/Why cancel this run\?/), { target: { value: "  ab " } });
    expect(confirm.disabled).toBe(true);
    fireEvent.change(screen.getByLabelText(/Why cancel this run\?/), { target: { value: "  wrong branch  " } });
    expect(confirm.disabled).toBe(false);
    answer({ ok: true, run: "night-1", message: "Cancellation requested." });
    await submit(confirm);
    expect(sent().url).toBe("/api/control/cancel");
    expect(sent().body).toEqual({ run: "night-1", reason: "wrong branch" });
    expect(screen.getByRole("status").textContent).toBe("Cancellation requested.");
  });

  it("Back and Escape leave the reason form without sending anything", () => {
    render(<RunControls token="tok" run="night-1" running canResume={false} replay={null} />);
    fireEvent.click(screen.getByRole("button", { name: /Cancel run/ }));
    fireEvent.click(screen.getByRole("button", { name: "Back" }));
    fireEvent.click(screen.getByRole("button", { name: /Cancel run/ }));
    fireEvent.keyDown(screen.getByLabelText(/Why cancel this run\?/), { key: "Escape" });
    expect(screen.queryByLabelText(/Why cancel this run\?/)).toBeNull();
    expect(fetchMock).not.toHaveBeenCalled();
  });

  it("a stopped run with an uncertain attempt offers Authorize replay and Resume, and shows refusals", async () => {
    render(<RunControls token="tok" run="night-1" running={false} canResume replay={{ issue: 7, attempt: 1 }} />);
    expect(screen.queryByRole("button", { name: /Cancel run/ })).toBeNull();
    answer({ ok: false, error: "The run is already running." });
    await submit(screen.getByRole("button", { name: /Resume run/ }));
    expect(sent().body).toEqual({ run: "night-1" });
    expect(screen.getByRole("alert").textContent).toBe("The run is already running.");
    expect(router.refresh).not.toHaveBeenCalled();

    fireEvent.click(screen.getByRole("button", { name: /Authorize replay/ }));
    const input = screen.getByLabelText(/Authorize a replay of repair attempt 1 for #7\?/);
    fireEvent.change(input, { target: { value: "checked provider dashboard" } });
    answer({ ok: true, run: "night-1", message: "Replay authorized." });
    await submit(screen.getByRole("button", { name: /Authorize replay/ }));
    expect(sent(1).url).toBe("/api/control/authorize");
    expect(sent(1).body).toEqual({ run: "night-1", issue: 7, attempt: 1, reason: "checked provider dashboard" });
    expect(screen.getByRole("status").textContent).toBe("Replay authorized.");
  });
});

describe("PlanCard", () => {
  it("shows the validated limits and a launch form bound to the plan's queue id", () => {
    render(<PlanCard p={plan} token="tok" disabledReason={null} />);
    expect(screen.getByText("No model. Repair is not attempted; issues are reproduced only.")).toBeTruthy();
    expect(screen.getByText("Queue of 1 issue")).toBeTruthy();
    expect(screen.getByText("20 per issue")).toBeTruthy();
    expect(screen.getByText("1 attempt · 20 min each")).toBeTruthy();
    expect(screen.getByText("6 h")).toBeTruthy();
    expect(screen.getByText("Not configured; fixes are reported as reproduced only")).toBeTruthy();
    expect(screen.getByText("q-20261222-0100")).toBeTruthy();
  });

  it("flags a provider key readable by others and a missing harness", () => {
    const p: PlanSummary = { ...plan, provider: { mode: "gemini", model: "gemini-2.5-flash", key: { present: true, owner_only: false } }, issues: [{ ...plan.issues[0]!, harness_ok: false }], watch: { label: "noxx", duration_seconds: 5400 } };
    render(<PlanCard p={p} token="tok" disabledReason={null} />);
    expect(screen.getByText("Real inference through Google Gemini's free tier (only when no billing is linked).")).toBeTruthy();
    expect(screen.getByText("Key file is readable by others; chmod 600 it")).toBeTruthy();
    expect(screen.getByText(/harness file missing/)).toBeTruthy();
    expect(screen.getByText("Watch “noxx” for 1.5 h")).toBeTruthy();
  });

  it("an invalid plan states why and offers no Start", () => {
    render(<PlanCard p={{ ok: false, file: "bad.json", error: "issues must not be empty" }} token="tok" disabledReason={null} />);
    expect(screen.getByText("This plan does not validate: issues must not be empty")).toBeTruthy();
    expect(screen.queryByRole("button", { name: /Start run/ })).toBeNull();
  });
});

describe("ConnectRepo", () => {
  it("connects a repository and continues to the launch step", async () => {
    render(<ConnectRepo token="tok" />);
    const connect = screen.getByRole("button", { name: /Connect/ }) as HTMLButtonElement;
    expect(connect.disabled).toBe(true);
    fireEvent.change(screen.getByLabelText("Public GitHub repository"), { target: { value: " https://github.com/a/b " } });
    answer({ ok: true, repo: { repo: "a/b" } });
    await submit(connect);
    expect(sent().body).toEqual({ repo: "https://github.com/a/b" });
    expect(router.push).toHaveBeenCalledWith("/live/launch?repo=a%2Fb");
  });

  it("shows why a repository was refused", async () => {
    render(<ConnectRepo token="tok" />);
    fireEvent.change(screen.getByLabelText("Public GitHub repository"), { target: { value: "https://gitlab.com/a/b" } });
    answer({ ok: false, error: "Only public github.com repositories can be connected." });
    await submit(screen.getByRole("button", { name: /Connect/ }));
    expect(screen.getByRole("alert").textContent).toBe("Only public github.com repositories can be connected.");
    expect(router.push).not.toHaveBeenCalled();
  });
});

describe("ShiftForm", () => {
  const keys = { openrouter: { present: false, ownerOnly: false, path: "~/.noxx/openrouter.key" }, gemini: { present: true, ownerOnly: true, path: "~/.noxx/gemini.key" } };
  const issues = [
    { number: 161, title: "Version() accepts non-ASCII digits", labels: ["noxx"], url: "https://github.com/o/r/issues/161", eligible: true, reason: "Reproducer harness supplied.", harness: "161.json" },
    { number: 162, title: "Docs typo", labels: [], url: "https://github.com/o/r/issues/162", eligible: false, reason: "No reproducer harness.", harness: null },
  ];
  const form = (blocking: string | null = null) => render(<ShiftForm token="tok" repo="o/r" head="0123456789abcdef" issues={issues} keys={keys} harnessDir="~/.noxx/harness/o-r" blocking={blocking} />);

  it("lists issues with their eligibility, preselects the only eligible one and disables the rest", () => {
    form();
    expect(screen.getByText("1 of 2 open issues are eligible. An issue is eligible when a reproducer harness (a failing test for it) has been supplied.")).toBeTruthy();
    const a = screen.getByRole("checkbox", { name: "Select issue #161" }) as HTMLInputElement;
    const b = screen.getByRole("checkbox", { name: "Select issue #162" }) as HTMLInputElement;
    expect(a.checked).toBe(true);
    expect(b.disabled).toBe(true);
    expect(screen.getByText(/Not eligible\. No reproducer harness\./)).toBeTruthy();
    expect(screen.getByText("How to make an issue eligible")).toBeTruthy();
    expect((screen.getByRole("radio", { name: /OpenRouter free model/ }) as HTMLInputElement).disabled).toBe(true);
    expect(screen.getByText("No key file at ~/.noxx/openrouter.key.")).toBeTruthy();
    fireEvent.click(a);
    expect((screen.getByRole("button", { name: /Review plan/ }) as HTMLButtonElement).disabled).toBe(true);
  });

  it("Gemini cannot be reviewed until the no-billing confirmation is ticked", () => {
    form();
    const review = screen.getByRole("button", { name: /Review plan/ }) as HTMLButtonElement;
    expect(review.disabled).toBe(false);
    fireEvent.click(screen.getByRole("radio", { name: /Google Gemini free tier/ }));
    expect(review.disabled).toBe(true);
    fireEvent.click(screen.getByRole("checkbox", { name: /no billing account linked/ }));
    expect(review.disabled).toBe(false);
  });

  it("composes a plan with clamped limits, shows the validated plan, and can go back", async () => {
    form("Another run is already in progress.");
    fireEvent.change(screen.getByLabelText("Run for at most (h)"), { target: { value: "99" } });
    fireEvent.change(screen.getByLabelText("Requests per issue"), { target: { value: "0" } });
    fireEvent.click(screen.getByRole("radio", { name: /Google Gemini free tier/ }));
    fireEvent.click(screen.getByRole("checkbox", { name: /no billing account linked/ }));
    answer({ ok: true, plan: { ...plan, provider: { mode: "gemini", model: "gemini-2.5-flash", key: { present: true, owner_only: true } } } });
    await submit(screen.getByRole("button", { name: /Review plan/ }));
    expect(sent().url).toBe("/api/control/compose");
    expect(sent().body).toMatchObject({ repo: "o/r", mode: "issues", issues: [161], hours: 12, maxRequests: 1, provider: "gemini", geminiNoBilling: true });
    expect(screen.getByText("Review and approve")).toBeTruthy();
    expect(screen.getByText("Key file present and owner-only. Its contents are never read by this page.")).toBeTruthy();
    // The blocking reason locks the Start control on the reviewed plan.
    expect(screen.getByText("Another run is already in progress.")).toBeTruthy();
    expect((screen.getByRole("button", { name: /Start run/ }) as HTMLButtonElement).disabled).toBe(true);
    fireEvent.click(screen.getByRole("button", { name: "Change settings" }));
    expect(screen.getByRole("button", { name: /Review plan/ })).toBeTruthy();
  });

  it("watch mode requires a valid label and shows the backend's refusal", async () => {
    form();
    fireEvent.click(screen.getByRole("radio", { name: "Watch a label" }));
    const label = screen.getByLabelText("Label");
    const review = screen.getByRole("button", { name: /Review plan/ }) as HTMLButtonElement;
    fireEvent.change(label, { target: { value: "bad;label" } });
    expect(review.disabled).toBe(true);
    fireEvent.change(label, { target: { value: "noxx" } });
    expect(review.disabled).toBe(false);
    answer({ ok: false, error: "No issue carries the label noxx." });
    await submit(review);
    expect(sent().body).toMatchObject({ mode: "watch", issues: [], label: "noxx", provider: "disabled" });
    expect(within(screen.getByRole("alert")).getByText("No issue carries the label noxx.")).toBeTruthy();
  });
});
