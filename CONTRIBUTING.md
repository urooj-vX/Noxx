# Contributing to Noxx

Thank you for your interest. Noxx runs untrusted code and talks to model providers, so changes are judged first on
whether they keep its boundaries intact. This guide explains how to propose one.

## Ways to help

- **Bug reports.** Use the [bug report form](https://github.com/urooj-vX/Noxx/issues/new?template=bug_report.yml).
  Say what you ran, what you expected and what happened. Run logs help, but remove tokens and local paths first.
- **Documentation.** Corrections and clearer explanations are always welcome.
- **Tests.** Especially adversarial ones: inputs that should be refused, and refusals that should hold.
- **Features.** Open a [feature request](https://github.com/urooj-vX/Noxx/issues/new?template=feature_request.yml)
  before writing code, so the design can be agreed first.

Security vulnerabilities go through [SECURITY.md](SECURITY.md), never a public issue.

## Development setup

```bash
git clone https://github.com/urooj-vX/Noxx.git
cd Noxx
scripts/noxx-setup            # .venv, Noxx, the Omega workflow and the workspace
scripts/noxx-setup --vm       # optional: the disposable-VM backend (Apple silicon)
```

Manual steps, every command and the security harnesses are in [docs/DEVELOPMENT.md](docs/DEVELOPMENT.md).

## Checks before a pull request

These are the checks CI runs. Run them locally first:

```bash
# Python (needs the Omega build from scripts/noxx-setup)
.venv/bin/python -m unittest discover -s tests

# Workspace and public site
cd web
npm ci --ignore-scripts
npm test
npm run typecheck
npm run lint
npm run build
```

Tests marked `[B]` start real VMs. They are skipped, with the reason, when the VM backend is not built, and always
on CI, whose hosted runners cannot start nested VMs. If your change touches `src/noxx/vm/`, `vm/` or `scripts/vm_*`,
run them on an Apple-silicon Mac and say so in the pull request.

SonarQube Cloud analyses every pull request. The quality gate must pass, including coverage on new code. Do not
change the gate, the coverage settings or exclusions to make a change pass.

## Rules that are not negotiable

- **No host execution of repository code or of the agent.** Anything that runs code from a target repository, or
  runs Tirion, belongs in a disposable VM.
- **No new paths to a model.** The provider broker is the only one. Do not add hosted tools, web access or provider
  fallbacks to it.
- **Verification stays authoritative.** A gate that cannot be evaluated is a failure, never a pass.
- **No publication by default.** The night-shift path does not push, comment or open pull requests.
- **No credentials in the repository,** in logs, on command lines or in a VM.
- **Recorded evidence is immutable.** Do not edit `runs/` or `web/evidence/`. Add a new bundle instead.

## Commits and pull requests

- Write a conventional subject (`fix(vm): ...`, `docs: ...`), then a body that explains what changed and why.
- Keep each pull request focused, and fill in the [template](.github/PULL_REQUEST_TEMPLATE.md).
- Do not rewrite published history or force-push shared branches.
- If you used AI tools, that is fine; describe how in the pull request rather than with automatic trailers.

## Code of conduct

Everyone taking part is expected to follow the [Code of Conduct](CODE_OF_CONDUCT.md).

## Licence

By contributing, you agree that your contributions are licensed under the [MIT License](LICENSE).
