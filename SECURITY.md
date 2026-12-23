# Security policy

Noxx runs code from GitHub repositories and lets a coding agent call a model, so its isolation is the product.
Reports of a way through it are very welcome.

## Supported versions

Noxx has no tagged releases yet. Security fixes go to `main`.

## Reporting a vulnerability

**Do not put vulnerability details in a public issue, pull request or discussion.**

1. If the repository's **Security** tab offers **Report a vulnerability**, use it. The report stays private.
2. Otherwise, open an issue titled `Security contact request`, with no details. The maintainer will reply there
   with a private channel.

Please include the affected commit, the steps to reproduce, the impact you observed and any proof of concept. You
can expect an acknowledgement within a few days. This is a volunteer project, and no bounty is offered.

## In scope

- Escaping a disposable VM, or running repository code or the agent on the host.
- Reaching a model, the network or the host other than through the provider broker's allowlist.
- Reading or exfiltrating a provider key or a GitHub token.
- Making a candidate count as verified when a gate did not pass, or changing the reproducer unnoticed.
- Tampering with sealed run records without detection.
- Starting or controlling runs through the public site, or through the workspace from a non-loopback origin.

## Security model in brief

- **Disposable VMs** (Apple Virtualization framework) with no network card, no shared folders and a read-only
  input disk. They talk to the host only over listed vsock ports.
- **Pinned artifacts.** The VM launcher, the guest images and the Tirion release are checked against hashes in
  `src/noxx/vm/`, and the Tirion release signature is verified twice.
- **The provider broker** is the only path to a model: one HTTPS host, a body allowlist, a pinned model and budgets.
- **Owner-only key files** on the host, read at the moment of use and never passed to a VM.
- **Sealed, hash-chained stage records,** and a verification stage that runs in a fresh VM.
- **A loopback-only workspace.** The public site cannot execute anything.

Details are in [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md) and
[docs/security/PHASE_5_EXTERNAL_REVIEW_GUIDE.md](docs/security/PHASE_5_EXTERNAL_REVIEW_GUIDE.md).

## Known limits

No independent security review has been done. The dedicated `_noxxvm` service account is prepared but not
installed, so VMs currently run under the operator's own account. Open findings are listed in
[docs/security/OPEN_FINDINGS.md](docs/security/OPEN_FINDINGS.md), and the full list of limitations is in
[docs/RELEASE.md](docs/RELEASE.md#known-limitations).
