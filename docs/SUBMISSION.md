# Night Shift hackathon submission

This document holds the material for the submission: a project description, a demo video script under three
minutes, and a checklist mapped to the published rules. Every claim here is backed by evidence in this repository.
Whether the project meets a rule is for the organizers to decide; this document does not claim compliance.

## Submission package

| Item | Link |
|---|---|
| Repository (public, MIT) | <https://github.com/urooj-vX/Noxx> |
| Live public site (read-only; recorded runs only) | <https://noxx-ashen.vercel.app> |
| Guided tour of the real six-hour repair | <https://noxx-ashen.vercel.app/tour> |
| Engineering Morning Brief of that run | <https://noxx-ashen.vercel.app/demo/r/semver-real-repair/brief> |
| Proof of the repair (failing test, diff, verification, SonarQube gate) | <https://noxx-ashen.vercel.app/demo/r/semver-real-repair/proof/1> |
| Six-hour run log (`runs/`) | <https://github.com/urooj-vX/Noxx/tree/main/runs> |
| Pull-the-plug test (deterministic fixture, labelled) | <https://noxx-ashen.vercel.app/demo/r/inventory-crash-recovery/replay> |
| SonarQube Cloud project (gate passing on `main`) | <https://sonarcloud.io/project/overview?id=urooj-vX_Noxx> |
| Install and run on a Mac | <https://github.com/urooj-vX/Noxx/blob/main/docs/GETTING_STARTED.md> |
| Evidence index (real and fixture runs) | <https://github.com/urooj-vX/Noxx/blob/main/docs/EVIDENCE.md> |
| How the four agents work | <https://github.com/urooj-vX/Noxx/blob/main/docs/AGENTS.md> |
| Known limitations | <https://github.com/urooj-vX/Noxx/blob/main/docs/RELEASE.md#known-limitations> |

The public site cannot start, cancel or control anything. Its execution routes answer 404. It serves only the recorded
runs committed under `web/evidence/`.

## Project description

**Noxx: clock out, and let Noxx clock in.**

Noxx works through your GitHub issues overnight. For each issue that comes with a failing test, it:

1. reproduces the bug on the original code in a disposable virtual machine;
2. has the **Tirion** coding agent propose a fix in another disposable VM. The agent reaches a free-tier model
   only through a restricted broker;
3. re-runs the same failing test, the project's existing tests and a **SonarQube** quality gate on that exact
   change, in a fresh VM.

Every stage runs as a durable **Omega** workflow with sealed checkpoints. If the machine dies mid-repair, the next
run resumes from the last checkpoint, and it never replays an interrupted repair attempt without an operator's recorded
approval.
In the morning you get an engineering handover report. Noxx itself publishes nothing: no push, no comment, no pull
request. A person reviews each verified change and decides.

**What it has done.** On 2026-12-22, Noxx ran unattended for six hours (04:06–10:06 UTC) on a public repository. It
polled GitHub 72 times. When an issue appeared, it reproduced the bug. Google Gemini's free tier, through Tirion,
proposed a fix: three regular expressions changed from `\d` to `[0-9]`. Noxx then verified the fix independently in
a fresh VM. The local SonarQube gate passed on the exact candidate. The run used 12 model requests, cost $0.00 and
left no VMs running. The full log is in [`runs/`](../runs/README.md).

**How the tools work together.**
- **Omega** is the durable orchestrator. It runs triage, reproduce, repair and verify as workflow stages, keeps
  checkpoints, recovers from crashes, and handles cancel and replay authorization.
- **Tirion** is the repair agent. It runs inside a signature-verified, pinned VM image and is never run on the host.
- **SonarQube** gates every candidate: the local server analyses the exact candidate revision, and a candidate
  whose gate fails is not reported as fixed. SonarQube Cloud analyses Noxx's own code in CI.

**What is honest about it.** The bundled demos that use a deterministic fixture say so on every screen. Root cause is
never claimed: Noxx proves the fix, and labels the model's own explanation as unverified. Known limitations are in
[RELEASE.md](RELEASE.md).

**Try it.** The public site, <https://noxx-ashen.vercel.app>, is read-only. It has a six-chapter guided tour of the real repair and that run's full
Morning Brief.
To run Noxx on an Apple-silicon Mac, follow [GETTING_STARTED.md](GETTING_STARTED.md).

## Demo video script (2 min 50 s)

Record on the release build. Use the public site for recorded runs and the local workspace for the live parts.
Read the captions aloud or overlay them. Times are cumulative.

| Time | Screen | Say |
|---|---|---|
| 0:00–0:15 | Landing page | "Issues pile up overnight. Noxx works on them while you sleep, proves every fix, publishes nothing, and hands you a report in the morning." |
| 0:15–0:40 | Local workspace: **New shift** wizard. Pick `rbarrois/python-semanticversion`, issue #161 under *Ready to work on*, then *No model* and the spending line, then **Review and start**. | "You choose the repository and the issues. Only issues with a failing test qualify, because Noxx never writes the test that judges its own fix. The plan is validated by the runtime itself before you can start it." |
| 0:40–1:10 | Tour, chapters 1–2 (`/tour`): the six-hour numbers, then the issue | "This is a real night shift. Six hours unattended on a public repository: 72 polls, one issue, 12 model requests, zero dollars. Omega ran every stage as a durable workflow." |
| 1:10–1:40 | Tour, chapters 3–4: reproduction, then the diff | "First Noxx reproduces the bug on the original code, in a disposable VM. Then Tirion, the coding agent, works inside its own throwaway VM. It reaches Gemini's free tier only through a broker that allows one endpoint and nothing else. Here is the change it made." |
| 1:40–2:05 | Tour, chapter 5: verification and the SonarQube gate | "A patch is not proof. Noxx re-runs the original failing test, the existing tests and a SonarQube quality gate on that exact commit, in a fresh VM. Only then is it called fixed." |
| 2:05–2:35 | Recorded run `inventory-crash-recovery`: Execution Replay, then Mission Control. Optionally cut to a terminal running `scripts/phase8_pull_the_plug.py --kill driver --at repair`. | "The pull-the-plug test: we SIGKILL the driver while Tirion is mid-repair. The next run finds the orphaned work, resumes from Omega's checkpoints, and will not replay the interrupted repair attempt until an operator authorizes it, which is recorded. This recorded run uses a deterministic test fixture, not a model, and the screen says so." |
| 2:35–2:50 | The six-hour run's **Morning Brief**: summary, *Recommended next action*, then *Download .md* | "In the morning you get an engineering handover: what was fixed, the proof, the cost, what needs you. Nothing was pushed. You decide." |

Recording rules:
- Never present a fixture repair as a model's work. Keep the fixture label visible during the crash-recovery segment.
- Do not click **Start run** on camera unless you mean to start a real run, which needs a VM and possibly model quota.
- The video must be three minutes or less. Aim for 2:50, to leave a margin.

## Submission checklist, mapped to the published rules

These are taken from the event's rules page as read on 2026-12-22. Submissions close **Wednesday, 23 December, 11:59
PM IST**. "Done" means the evidence exists; it is not a claim that a rule is met.

| Item | State | Evidence or action |
|---|---|---|
| Public GitHub repository with a README explaining what the agents do and how to run them | Done | `README.md`, `docs/GETTING_STARTED.md` |
| Open-source licence | Done | `LICENSE` (MIT) |
| SonarQube Cloud project link, with the quality gate passing on `main` | Done | <https://sonarcloud.io/project/overview?id=urooj-vX_Noxx>. The gate passed on `main` at `b634292` (new-code coverage 81.5%, every rating A). Findings: `docs/security/SONAR_FINDINGS_REVIEW.md` |
| Run log of at least six hours unattended, in a `runs/` folder | Done | `runs/six-hour-watch-20261222/`, which ran 6 h 00 min 01 s |
| Built with Tirion; agents run on Omega | **Needs the maintainer's judgement** | The agents run on Omega, and Tirion is the repair agent at run time. The README discloses that much of Noxx's own code was written with Claude Code. The rules say Tirion has to be the main tool you build with. |
| Other AI tools listed in the README | Done | README, *AI tools used* |
| Demo video of three minutes or less, showing Tirion, the agents at work and the pull-the-plug test | Script ready | This document. The video still has to be recorded. |
| Feedback form on Tirion and Omega | To do | Maintainer |
| Every team member registered on WeMakeDevs | To do | Maintainer |
| No secrets committed | Checked | The repository was scanned for keys and local paths before each push |
| Public demo (not required by the rules) | Done | <https://noxx-ashen.vercel.app>, deployed on Vercel's Hobby plan at no cost |
| Social posts (optional) | Optional | Maintainer |
