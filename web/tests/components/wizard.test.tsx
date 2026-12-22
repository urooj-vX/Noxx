// @vitest-environment jsdom
import { act, fireEvent, render, screen, within } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { PlanSummary } from "@/lib/server/control";
import { installBrowserShims } from "./setup";

const router = { push: vi.fn(), refresh: vi.fn() };
vi.mock("next/navigation", () => ({ useRouter: () => router }));

const { ShiftWizard, spendingSummary } = await import("@/components/control/wizard");

const fetchMock = vi.fn();
const answer = (body: unknown, status = 200) => fetchMock.mockResolvedValueOnce(new Response(JSON.stringify(body), { status, headers: { "content-type": "application/json" } }));
const sent = (k = 0) => {
  const [url, init] = fetchMock.mock.calls[k] as [string, RequestInit];
  return { url, body: JSON.parse(String(init.body)) as Record<string, unknown>, headers: init.headers as Record<string, string> };
};
const click = async (el: HTMLElement) => {
  await act(async () => {
    fireEvent.click(el);
  });
};

beforeEach(() => {
  fetchMock.mockReset();
  router.push.mockReset();
  router.refresh.mockReset();
  localStorage.clear();
  vi.stubGlobal("fetch", fetchMock);
});
afterEach(() => {
  vi.unstubAllGlobals();
  installBrowserShims();
});

const plan: PlanSummary = {
  ok: true, file: "shift-r-1.json", sha256: "ab".repeat(32), queue_id: "shift-r-1", fixture: false, github: "o/r", commit: "0123456789abcdef0123",
  issues: [{ number: 161, reproducer: "tests/test_issue_161.py", tests: ["python", "-m", "unittest"], harness_ok: true }],
  watch: null, provider: { mode: "gemini", model: "gemini-helium", key: { present: true, owner_only: true } }, sonar: null, budget: { max_requests: 1 }, max_repair_attempts: 1, repair_seconds: 1200, max_queue_seconds: 12 * 3600,
};
const repos = [{ repo: "o/r", description: "A library", defaultBranch: "main", head: "0123456789abcdef0123456789abcdef01234567", url: "https://github.com/o/r" }];
const keys = { openrouter: { present: false, ownerOnly: false, path: "~/.noxx-secrets/openrouter.key" }, gemini: { present: true, ownerOnly: true, path: "~/.noxx-secrets/gemini.key" } };
const issues = [
  { number: 161, title: "Version() accepts non-ASCII digits", labels: ["noxx"], url: "https://github.com/o/r/issues/161", eligible: true, reason: "pinned", harness: "tests/test_issue_161.py" },
  { number: 162, title: "Docs typo", labels: [], url: "https://github.com/o/r/issues/162", eligible: false, reason: "needs a reproducer", harness: null },
];
const gh = { ok: true, detail: "Authenticated." };
const wizard = (over: Partial<Parameters<typeof ShiftWizard>[0]> = {}) =>
  render(<ShiftWizard token="tok" repos={repos} selected="o/r" gh={gh} issues={issues} issuesError={null} keys={keys} harnessDir="~/.noxx-dev/workspace/harness/o__r" blockers={[]} {...over} />);
const step = (name: RegExp) => screen.getByRole("button", { name }) as HTMLButtonElement;

describe("New shift wizard", () => {
  it("with no repository, later steps are locked, and connecting one loads it", async () => {
    wizard({ repos: [], selected: null, issues: null });
    expect(screen.getByRole("heading", { name: "Which repository should Noxx work on?" })).toBeTruthy();
    expect(step(/Issues/).disabled).toBe(true);
    fireEvent.click(screen.getByRole("button", { name: /Use rbarrois\/python-semanticversion/ }));
    expect((screen.getByLabelText("Connect a public GitHub repository") as HTMLInputElement).value).toBe("rbarrois/python-semanticversion");
    answer({ ok: true, repo: { repo: "rbarrois/python-semanticversion" } });
    await click(screen.getByRole("button", { name: /Connect/ }));
    expect(sent().url).toBe("/api/control/connect");
    expect(sent().headers["x-noxx-control"]).toBe("tok");
    expect(router.push).toHaveBeenCalledWith("/live/launch?repo=rbarrois%2Fpython-semanticversion");
  });

  it("shows why a repository was refused", async () => {
    wizard({ repos: [], selected: null, issues: null });
    fireEvent.change(screen.getByLabelText("Connect a public GitHub repository"), { target: { value: "https://gitlab.com/a/b" } });
    answer({ ok: false, error: "Only public github.com repositories can be connected." });
    await click(screen.getByRole("button", { name: /Connect/ }));
    expect(screen.getByRole("alert").textContent).toBe("Only public github.com repositories can be connected.");
    expect(router.push).not.toHaveBeenCalled();
  });

  it("without the GitHub CLI signed in, it says what to run and can check again", () => {
    wizard({ repos: [], selected: null, issues: null, gh: { ok: false, detail: "Run gh auth login." } });
    expect(screen.getByText("Sign in to the GitHub CLI first")).toBeTruthy();
    fireEvent.click(screen.getByRole("button", { name: /Check again/ }));
    expect(router.refresh).toHaveBeenCalled();
  });

  it("opens on Issues for a chosen repository; only ready issues can be picked", () => {
    wizard();
    expect(screen.getByRole("heading", { name: "What should Noxx work on tonight?" })).toBeTruthy();
    const ready = screen.getByRole("checkbox", { name: "Select issue #161" }) as HTMLInputElement;
    expect(ready.checked).toBe(true);
    expect(screen.queryByRole("checkbox", { name: "Select issue #162" })).toBeNull();
    expect(screen.getByText("1 other open issue need a reproducer first")).toBeTruthy();
    const next = step(/Continue/);
    expect(next.disabled).toBe(false);
    fireEvent.click(ready);
    expect(step(/Continue/).disabled).toBe(true);
  });

  it("Gemini cannot be reviewed until the no-billing confirmation is ticked, and the spending limit is stated", async () => {
    wizard();
    await click(step(/Continue/));
    expect(screen.getByText(/^Nothing\. No model is called/)).toBeTruthy();
    expect((screen.getByRole("radio", { name: /OpenRouter, free models/ }) as HTMLInputElement).disabled).toBe(true);
    fireEvent.click(screen.getByRole("radio", { name: /Google Gemini, free tier/ }));
    expect(step(/Review the plan/).disabled).toBe(true);
    fireEvent.click(screen.getByRole("checkbox", { name: /no billing account linked/ }));
    expect(step(/Review the plan/).disabled).toBe(false);
    expect(screen.getByText(/At most 20 model requests per issue \(20 in total\), on the Gemini free tier/)).toBeTruthy();
  });

  it("composes once with clamped limits, shows the validated plan and preflight, and keeps Start locked when not ready", async () => {
    wizard({ blockers: [{ id: "vmctl", label: "VM launcher", ok: false, detail: "", requiredFor: "vm" }] });
    await click(step(/Continue/));
    fireEvent.click(screen.getByRole("radio", { name: "12 h" }));
    fireEvent.change(screen.getByLabelText(/Model requests per issue/), { target: { value: "0" } });
    fireEvent.click(screen.getByRole("radio", { name: /Google Gemini, free tier/ }));
    fireEvent.click(screen.getByRole("checkbox", { name: /no billing account linked/ }));
    answer({ ok: true, plan });
    await click(step(/Review the plan/));
    expect(sent().url).toBe("/api/control/compose");
    expect(sent().body).toMatchObject({ repo: "o/r", mode: "issues", issues: [161], hours: 12, maxRequests: 1, provider: "gemini", geminiNoBilling: true });
    expect(screen.getByText("Preflight: not ready")).toBeTruthy();
    expect((screen.getByRole("button", { name: /Start run/ }) as HTMLButtonElement).disabled).toBe(true);
    // Going back and returning with the same choices reuses the validated plan instead of writing another.
    await click(screen.getByRole("button", { name: /Back/ }));
    await click(step(/Review the plan/));
    expect(fetchMock).toHaveBeenCalledTimes(1);
  });

  it("watch mode requires a valid label and shows the backend's refusal", async () => {
    wizard();
    fireEvent.click(screen.getByRole("radio", { name: /Watch a label/ }));
    const label = screen.getByLabelText("Label to watch");
    fireEvent.change(label, { target: { value: "bad;label" } });
    expect(step(/Continue/).disabled).toBe(true);
    fireEvent.change(label, { target: { value: "noxx" } });
    await click(step(/Continue/));
    answer({ ok: false, error: "No issue carries the label noxx." });
    await click(step(/Review the plan/));
    expect(sent().body).toMatchObject({ mode: "watch", issues: [], label: "noxx", provider: "disabled" });
    expect(within(screen.getByRole("alert")).getByText("No issue carries the label noxx.")).toBeTruthy();
  });

  it("resumes an unfinished draft for the same repository", () => {
    localStorage.setItem("noxx-shift-draft", JSON.stringify({ repo: "o/r", mode: "watch", sel: [], label: "nightly", hours: 2, provider: "disabled", maxRequests: 5, attempts: 2, repairMinutes: 10 }));
    wizard();
    expect((screen.getByRole("radio", { name: /Watch a label/ }) as HTMLElement).getAttribute("aria-checked")).toBe("true");
    expect((screen.getByLabelText("Label to watch") as HTMLInputElement).value).toBe("nightly");
  });

  it("states the spending ceiling in words", () => {
    expect(spendingSummary("disabled", 20, 2, "issues")).toMatch(/^Nothing\./);
    expect(spendingSummary("openrouter", 5, 3, "issues")).toBe("At most 5 model requests per issue (15 in total), on the OpenRouter free tier. Noxx stops at the limit and records the cost the provider reports.");
    expect(spendingSummary("gemini", 5, 0, "watch")).toMatch(/5 for each issue it picks up/);
  });
});
