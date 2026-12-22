import { notFound } from "next/navigation";
import { PlainTopBar } from "@/components/shell/topbar";
import { ThemeToggle } from "@/components/shell/theme-toggle";
import { CopyButton } from "@/components/ui/copy";
import { listRuns, parseSource, sourceState } from "@/lib/server/runs";

const CONTROLS: [string, string][] = [
  ["Start a night shift", "noxx night-shift run --plan <plan.json> --state-dir <state>"],
  ["Cancel a running night shift", "noxx night-shift cancel --state-dir <state> --by <you> --reason \"<why>\""],
  ["Authorize a replay of an interrupted attempt", "noxx night-shift authorize-replay --state-dir <state> --issue <n> --attempt <k> --by <you> --reason \"<why>\""],
  ["Regenerate the morning report", "noxx night-shift report --state-dir <state>"],
];

function Row({ label, children }: { label: string; children: React.ReactNode }) {
  return (
    <div className="grid grid-cols-1 gap-2 border-t border-line py-3.5 first:border-t-0 md:grid-cols-[220px_1fr]">
      <dt className="text-[13px] text-fg-2">{label}</dt>
      <dd className="min-w-0 text-[13px] leading-relaxed">{children}</dd>
    </div>
  );
}

function Group({ id, title, intro, children }: { id: string; title: string; intro?: string; children: React.ReactNode }) {
  return (
    <section id={id} aria-labelledby={`${id}-h`} className="scroll-mt-6 rounded-lg border border-line bg-s1 px-5 py-4">
      <h3 id={`${id}-h`} className="text-[15px] font-medium">{title}</h3>
      {intro && <p className="mt-0.5 text-[12.5px] text-fg-3">{intro}</p>}
      <dl className="mt-2">{children}</dl>
    </section>
  );
}

const SECTIONS: [string, string][] = [
  ["workspace", "Workspace"],
  ["runtime", "Runtime connection"],
  ["appearance", "Appearance"],
  ["policy", "Execution policy"],
  ["developer", "Developer controls"],
  ["security", "Security and access"],
];

export default async function Settings({ params }: { params: Promise<{ source: string }> }) {
  const src = parseSource((await params).source);
  if (!src) notFound();
  const [live, demo, liveRuns, demoRuns] = await Promise.all([sourceState("live"), sourceState("demo"), listRuns("live"), listRuns("demo")]);
  const describe = (s: typeof live, n: number) => (!s.configured ? "Not configured. Start the server with NOXX_RUNS_DIR pointing at a night-shift state directory." : !s.available ? `${s.rootLabel}: unavailable (${s.error})` : `${s.rootLabel}: ${n} run${n === 1 ? "" : "s"}`);
  return (
    <>
      <PlainTopBar title="Settings" source={src} />
      <main className="flex-1 overflow-y-auto">
        <div className="mx-auto grid max-w-[1080px] grid-cols-1 gap-8 p-6 lg:grid-cols-[180px_1fr]">
          <nav aria-label="Settings sections" className="lg:sticky lg:top-6 lg:self-start">
            <h2 className="text-[24px] font-semibold tracking-[-0.02em]">Settings</h2>
            <p className="mt-1 text-[12.5px] text-fg-3">Read-only. Nothing here changes how Noxx runs.</p>
            <ul className="mt-4 hidden space-y-0.5 lg:block">
              {SECTIONS.map(([id, t]) => (
                <li key={id}><a href={`#${id}`} className="block rounded-md px-2 py-1.5 text-[13px] text-fg-2 hover:bg-s2 hover:text-fg">{t}</a></li>
              ))}
            </ul>
          </nav>
          <div className="flex min-w-0 flex-col gap-4">
            <Group id="workspace" title="Workspace" intro="Where the runs shown in this interface come from.">
              <Row label="Live runs">{describe(live, liveRuns.length)}</Row>
              <Row label="Recorded runs (demo)">{describe(demo, demoRuns.length)}</Row>
              <Row label="Repositories">Named in each night-shift plan file, not configured here. See Repositories for the ones that appear in runs.</Row>
            </Group>
            <Group id="runtime" title="Runtime connection" intro="How this interface follows a run that is still in progress.">
              <Row label="Connection">Reads the state directory directly from disk. There is no network connection to the runtime.</Row>
              <Row label="Live updates">While a live run has no recorded end, the page checks the size of events.jsonl every 4 seconds while visible, and refreshes only when it changes.</Row>
              <Row label="Fallback">None. If live runs are unavailable, this interface says so; it never substitutes recorded runs.</Row>
            </Group>
            <Group id="appearance" title="Appearance">
              <Row label="Theme"><ThemeToggle /></Row>
              <Row label="Sidebar">Collapse or expand with the button at the bottom of the sidebar, or press [. Your choice is remembered on this device.</Row>
              <Row label="Motion">Follows your system&apos;s reduced-motion setting. Motion never carries information that is not also shown as text.</Row>
            </Group>
            <Group id="policy" title="Execution policy" intro="What the night-shift driver enforces. These are properties of the runtime, shown for reference.">
              <Row label="Isolation">Every stage runs in a disposable virtual machine. The coding agent runs only inside the guest.</Row>
              <Row label="Request budget">Each plan sets a maximum number of provider requests. Noxx stops at the limit and never retries a budget or rate-limit failure on its own.</Row>
              <Row label="Interrupted repairs">A repair attempt that ended uncertainly is never replayed without a recorded authorization from a named person.</Row>
              <Row label="Publishing">The night shift publishes nothing: no push and no pull request. The Morning Brief lists each candidate for a person to review.</Row>
            </Group>
            <Group id="developer" title="Developer controls" intro="This interface cannot start, stop or authorize anything: no secure control API exists yet, so controls are not imitated here. Use the CLI.">
              {CONTROLS.map(([label, cmd]) => (
                <Row key={label} label={label}>
                  <div className="flex items-center gap-2 rounded-md border border-line bg-canvas py-1.5 pl-3 pr-1.5">
                    <code className="min-w-0 flex-1 overflow-x-auto whitespace-nowrap font-mono text-[12px] text-fg-2">{cmd}</code>
                    <CopyButton value={cmd} label={`Copy command: ${label}`} />
                  </div>
                </Row>
              ))}
            </Group>
            <Group id="security" title="Security and access">
              <Row label="Access">Read-only. The server reads only the artifacts named in the frontend handoff document from the two directories above. It never opens Omega&apos;s private store, tokens, VM images or credentials, and removes local paths from everything it serves.</Row>
              <Row label="Record integrity">Each stage record stores a SHA-256 hash of its own contents. Noxx recomputes it on every load and excludes any record that no longer matches from every claim. This detects changes to the files; it is not a signature and does not prove who wrote them.</Row>
              <Row label="Issue text">Issue titles and descriptions come from outside and are shown as untrusted plain text, never rendered as HTML.</Row>
              <Row label="Accounts">There are no accounts and no sign-in. Serve this interface on localhost only.</Row>
            </Group>
          </div>
        </div>
      </main>
    </>
  );
}
