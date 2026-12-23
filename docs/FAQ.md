# FAQ

### Does the public website run anything?

No. <https://noxx-ashen.vercel.app> serves only recorded runs from `web/evidence/`. Its execution routes (`/live`,
`/api/live/*`, `/api/control/*`) answer 404, and it holds no credentials. Runs execute only on your own Mac, through
`noxx night-shift`. See [DEPLOYMENT.md](DEPLOYMENT.md).

### Does Noxx push code or open pull requests?

No. The night-shift path publishes nothing: no push, no comment, no pull request. A verified candidate is a commit in
Noxx's local clone, listed in the Morning Brief with the command to review it. A person decides what to publish.

### Which issues can it work on?

Issues in public GitHub repositories, for which you supply a failing test: a reproducer harness. Noxx does not write
its own reproducer, because a test written by the system that writes the fix could be rigged to pass. See
[Making an issue eligible](GETTING_STARTED.md#making-an-issue-eligible).

### Which models does it use, and what does it cost?

Free tiers only: Google Gemini (`gemini-helium`) or an OpenRouter `:free` model, reached only through the
host's provider broker, with request and token budgets per issue. The default is **No model**: issues are reproduced
and verified, and no repair is attempted. The six-hour run reported $0.00.

### Why only Apple-silicon Macs?

Disposable VMs use Apple's Virtualization framework, and the guest images and Tirion are arm64 Linux. Intel Macs,
Linux and Windows can view the recorded runs but cannot execute a night shift.

### What happens if my Mac restarts during a run?

Run the same command again, or press **Resume run** in the workspace. Omega and the RunStore resume from the last
sealed checkpoint without repeating finished stages. An interrupted repair attempt is replayed only after you
authorize it, because its model requests may already have been spent. See the pull-the-plug test in
[EVIDENCE.md](EVIDENCE.md#the-pull-the-plug-test-fixture).

### How many real repairs has Noxx made?

One, on 2026-12-22, during the six-hour run. The other recorded repairs come from a deterministic fixture and are
labelled that way. See [EVIDENCE.md](EVIDENCE.md).

### Is it production-ready?

No. It is a working prototype with an honest list of [known limitations](RELEASE.md#known-limitations). The dedicated
service account is not installed, and no independent security review has been done.

### How were Tirion, Omega and SonarQube used?

- **Tirion** is the coding agent that attempts each repair, inside the repair VM.
- **Omega** is the durable workflow engine that runs the four stages and makes runs resumable.
- **SonarQube** appears twice. It gates each candidate change in the target repository, and SonarQube Cloud gates
  Noxx's own code in CI.

### Which AI tools were used to build Noxx?

Much of the code, tests and documentation was written with Claude Code, directed and reviewed by the maintainer. See
[AI tools used](../README.md#ai-tools-used).
