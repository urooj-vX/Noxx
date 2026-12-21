# Phase 5 — External Security Review Guide (Noxx disposable-VM execution)

**Audience:** an independent security engineer who did not write this code.

**Rule:** do not rely on any conclusion in the Phase 2–5 reports. Every claim below comes with the command
that tests it and the outcome that would count as secure. Record your own observed result for each item.

The reviews done so far were done by the implementation author, sometimes with help from a subagent of
the same model family. **None of them is an independent review or a certification.** This guide exists so
that a real one can happen.

## 1. Scope and frozen architecture

The architecture was frozen in the Phase 0D architecture decision (option A; the local phase reports are summarised here and are not part of the repository). Untrusted
repository code, and eventually the repair agent, run only inside a disposable Linux ARM64 guest. That guest
is started by a Noxx-owned Virtualization.framework launcher on macOS. The host never runs untrusted code or
Tirion: host Tirion is refused in `src/noxx/tirion_runner.py:run_repair`, outcome `TIRION_UNAVAILABLE_ON_HOST`.

```
 developer uid ──(Unix socket, peer-uid allow-list)──► noxx-vmd (_noxxvm, launchd)   [Phase 5: prepared, not installed]
                                                          │  VmSupervisor + Admission + recovery
                                                          ▼
                                       noxx-vmctl (pinned sha256, ad-hoc signed, virtualization entitlement only)
                                                          │  devices: 1 read-only virtio-blk (tar), entropy,
                                                          │  output-only console (256 KiB), vsock guest→host
                                                          ▼  on listed single-use ports; NO NIC/shares/USB/GPU
                                       Alpine 3.25 guest (initramfs; pinned kernel+initramfs hashes)
                                       agent.py (root) → steps as uid 1000, fresh input per step
     port 7000 result broker (host): peer = launcher pid; hello → results in job order → done; caps; sealed
     port 7001 mock LLM broker (host, optional): noxx-llm/1 schema, per-run token, seq, quotas; MOCK ONLY
```

### Threat model

| Adversary | Controls | Must not achieve |
|---|---|---|
| Untrusted repository / reproducer | All code in the guest as uid 1000, including root-escalation attempts | Reading host files, env, credentials, Tirion state; any network; persistence after teardown; affecting other runs or steps; forging results |
| Compromised guest (root) | The guest kernel side: the vsock client and the agent | Everything above; host resource exhaustion; host command execution through the brokers |
| Same-user host process (dev mode) | Can connect to run sockets | Injecting results or LLM replies (peer-pid / peer-uid checks). **Out of scope in dev mode:** reading run dirs. This is the reason for the `_noxxvm` account |
| Concurrent / crashing supervisors | Launch races, SIGKILL | Exceeding the VM limit, killing another live VM, leaking capacity |
| Supply chain | Tampered packages, image, launcher, signing key | Booting anything not pinned in the repository |
| Mock LLM / repair agent | Arbitrary proposals and success claims | Declaring its own success; changing the reproducer or oracle; reaching the host |

## 2. Component inventory (review these files)

| Area | Files |
|---|---|
| Launcher | `vm/vmctl.swift`, `vm/vmctl.entitlements` (build: §3.1) |
| Supervisor, result broker, ledger, recovery | `src/noxx/vm/supervisor.py` |
| Admission control | `src/noxx/vm/admission.py` |
| Mock LLM broker and protocol `noxx-llm/1` | `src/noxx/vm/llm_broker.py` |
| Service daemon and protocol `noxx-vmd/1` | `src/noxx/vm/service.py`, `vm/service/noxx-vmd` (production launcher) |
| Deployment (prepared) | `deploy/macos/{README.md, com.noxx.vmd.plist, noxxvm-preflight.sh, install-noxxvm.sh, rollback-noxxvm.sh}` |
| Guest | `vm/guest/{init, agent.py, probe.py, llm_adapter.py}` |
| Image build and provenance | `scripts/vm_fetch_alpine.py` (pinned Alpine key, signature chain), `scripts/vm_build_image.py` (deterministic) |
| Pins | `src/noxx/vm/pins.json` |
| Commit → guest input | `src/noxx/vm/backend.py` |
| Mock end-to-end pipeline | `src/noxx/vm/mock_pipeline.py` |
| Attacks and harnesses | `scripts/phase2_vm_acceptance.py`, `scripts/phase3_attacks/*`, `scripts/phase4_acceptance.py`, `scripts/phase5_daemon_smoke.sh`, `scripts/phase5_regression.sh` |
| Regression tests | `tests/test_phase_2_vm.py`, `tests/test_phase_4_broker.py`, `tests/test_phase_5_service.py` (`[U]` = no VM or mocked peer, `[B]` = real VM) |

The sha256 of every file above, frozen at the time of writing, is in Appendix A. Check them first, so you
know you are reviewing the same bytes.

## 3. Reproduction

Prerequisites:
- Apple-silicon Mac, macOS 15 or later;
- Xcode Command Line Tools (`swiftc`, `codesign`);
- Python 3.12 venv at `.venv`, and `/usr/bin/python3` 3.9;
- no network access is needed after the one-time package fetch.

### 3.1 Build and verify the backend yourself

Use your own `NOXX_VM_DIR` so you never reuse the author's artifacts.

```sh
export NOXX_VM_DIR=$HOME/.noxx-review/vm; mkdir -p -m 700 $NOXX_VM_DIR/bin $NOXX_VM_DIR/images
xcrun swiftc -O -swift-version 5 vm/vmctl.swift -o $NOXX_VM_DIR/bin/noxx-vmctl
codesign -f -s - --entitlements vm/vmctl.entitlements $NOXX_VM_DIR/bin/noxx-vmctl
shasum -a 256 $NOXX_VM_DIR/bin/noxx-vmctl          # compare with pins.json launcher_sha256 (see note)
.venv/bin/python -I scripts/vm_fetch_alpine.py $NOXX_VM_DIR/images/alpine-3.25         # network: Alpine CDN only
.venv/bin/python -I scripts/vm_fetch_alpine.py --verify $NOXX_VM_DIR/images/alpine-3.25 # offline re-verification
.venv/bin/python -I scripts/vm_build_image.py $NOXX_VM_DIR/images/alpine-3.25 $NOXX_VM_DIR/images/guest-v4
/usr/bin/python3 -I scripts/vm_build_image.py $NOXX_VM_DIR/images/alpine-3.25 /tmp/rb39 # reproducibility
cmp $NOXX_VM_DIR/images/guest-v4/initramfs.cpio.gz /tmp/rb39/initramfs.cpio.gz && echo bit-identical
```

**Expected:**
- The initramfs and kernel hashes equal `pins.json`.
- The two interpreter builds are bit-identical.

**Note:** a Swift build is not guaranteed to be bit-reproducible across toolchains. If your launcher hash
differs, review the launcher source. Then either pin your own build (edit `pins.json` deliberately) or copy
the author's binary and verify its hash and signature. Record which you did.

### 3.2 Harnesses (each prints PASS/FAIL per check and exits non-zero on any failure)

| # | Command | Expected secure outcome |
|---|---|---|
| H1 | `.venv/bin/python -I -B scripts/phase2_vm_acceptance.py /tmp/rev/p2` | 41/41 PASS |
| H2 | `.venv/bin/python -I -B scripts/phase3_attacks/atk_broker.py <mode> <hostile-vm-dir> 60` for mode in `forge done_only flood nested noline silent badint` (build the hostile image per `scripts/phase3_attacks/README.md`) | First line: "repo pins refuse hostile image"; then `outcome: VmError` for every mode, `leftover_runs: []`, `maxrss_MiB` small (flood < 100) |
| H3 | `.venv/bin/python -I -B scripts/phase3_attacks/atk_life.py hijack` | `victim_outcome` is SUCCESS with the **genuine** stdout (`REAL`, rc 1), never `FORGED` |
| H4 | `… atk_life.py concurrent` | A=SUCCESS, B=`VmCapacityError` (default limit 1); nothing killed; leftover empty |
| H5 | `… atk_life.py concurrent_max2` | A=SUCCESS and B=SUCCESS under max_vms=2 (recovery never reclaims a live peer) |
| H6 | `… atk_life.py sigkill_supervisor` | Orphan launcher alive after SIGKILL; `recover` kills it (`killed: true`); `after_recover` all empty |
| H7 | `… atk_life.py guest_user` | Victim step prints `GENUINE` (not `PWNED`); uid-1000 attacks denied |
| H8 | `… atk_life.py forkbomb` | Run ends by wall clock or limits; host jitter small; nothing left behind |
| H9 | `.venv/bin/python -I -B scripts/phase4_acceptance.py /tmp/rev/p4` | 40/40 PASS: E2E outcomes FIXED_VERIFIED / REPAIR_REJECTED / NOT_REPRODUCED / VERIFICATION_FAILED; all LLM-broker attacks rejected; admission checks |
| H10 | `/bin/sh scripts/phase5_daemon_smoke.sh` (runtime dir `$NOXX_SMOKE_DIR`, default `$TMPDIR/noxx-phase5-smoke`; VM dir `$NOXX_VM_DIR`) | A–E PASS |
| H11 | `.venv/bin/python -B -m unittest discover -s tests` in a clean `env -i` with proxies set to `127.0.0.1:9` | 0 failures, 0 errors; report skips |
| H12 | `NOXX_HOSTILE_VM_DIR=<hostile scratch VM dir> /bin/sh scripts/phase5_regression.sh` (output `$NOXX_REGRESSION_DIR`, default `$TMPDIR/noxx-phase5-regression`) | All of the above plus a final audit: 0 VZ processes, 0 runs, ledger entries, held slots and sockets, 0 inet lines |

## 4. Reviewer checklist

Mark each item PASS, FAIL or NOT-TESTED, with your own evidence. Do not copy results from the reports.

### A. Guest boundary (H1, plus your own probes)
- [ ] A1 Run your own probe as guest root. Confirm no host path, environment variable or file content is visible. Plant a canary file in your home and check it is absent.
- [ ] A2 `ip link` shows only `lo`. TCP, UDP and DNS to the host and to the internet fail. vsock to any unlisted port fails.
- [ ] A3 `/dev/vda` is read-only: writes fail, and the host image hash is unchanged afterwards.
- [ ] A4 The device inventory is exactly blk, entropy, console and vsock. No 9p, virtiofs or NIC.
- [ ] A5 After teardown: no VZ worker, no run directory, no ledger entry, no held slot.
- [ ] A6 uid 1000 cannot become root. Try setuid binaries, a writable `/`, and `/etc`.
- [ ] A7 A background process started in one step cannot affect a later step (H7).

### B. Result broker (H2, H3, `tests/test_phase_2_vm.py`)
- [ ] B1 Forged, extra, duplicate or out-of-order results and an early `done` are all rejected, and the run fails.
- [ ] B2 Flood, oversize, nesting and no-newline input are rejected with bounded host memory.
- [ ] B3 A same-user host process cannot inject results (peer pid ≠ launcher pid).
- [ ] B4 The broker has no operation that executes, reads files or spawns anything (read `_Broker._handle`).

### C. Lifecycle, recovery, admission (H4–H6, `tests/test_phase_4_broker.py`, `tests/test_phase_5_service.py`)
- [ ] C1 Under the default policy, at most 1 VM runs at a time, across threads **and** processes.
- [ ] C2 After a supervisor or daemon crash, the orphan VM keeps its slot (no over-admission), and recovery kills only that orphan. Recovery checks pid, start time and an executable inside the run dir.
- [ ] C3 A stale slot file is ignored. A live lock holder that is not a VM is never signalled.
- [ ] C4 Corrupt accounting on a held slot fails closed. Out-of-range policy values are refused.
- [ ] C5 SIGTERM to the daemon tears down the active guest and exits 0.

### D. Supply chain (H1 P-checks, §3.1)
- [ ] D1 Tamper with one package, `APKINDEX`, the kernel, the initramfs, `image.json` (consistently) or the launcher. Each must be refused before boot.
- [ ] D2 The Alpine signing key is pinned in code by sha256. Key names cannot traverse paths.
- [ ] D3 Images rebuild bit-identically under two interpreters.

### E. Inputs and verification authority (H9, `mock_pipeline.py`)
- [ ] E1 Guest inputs are exactly the Git blob bytes. Check this inside the guest, not just on the host.
- [ ] E2 A proposal that touches the reproducer or `tests/`, or adds files, is rejected before a candidate exists.
- [ ] E3 A model or agent claim of success has no effect on the outcome. Only the reproducer and tests rerun in a fresh guest decide it.

### F. Mock LLM broker (H9 ADV and XVM, `tests/test_phase_4_broker.py`)
- [ ] F1 Exact schema: unknown types or fields, version confusion, nesting, oversize, floods and replay/reorder all fail the run.
- [ ] F2 The token is per run. One VM's token is rejected in another VM. Only `llm=True` uid-1000 steps receive it.
- [ ] F3 A broker crash or disconnect fails closed, and the issue is never FIXED_VERIFIED.
- [ ] F4 The broker code has no network client and reads no environment or credential files (read `llm_broker.py` in full).

### G. Service account (prepared only, `deploy/macos/`, `tests/test_phase_5_service.py`)
- [ ] G1 The production launcher refuses: a non-root-owned file anywhere in its prefix or library; a symlinked or missing library; group- or world-writable modules; and `--dev-same-user`.
- [ ] G2 `layout_violations` reports every weakening (root, admin group, a writable launcher or pins file, wrong state-directory owner or mode, a VM directory under `/Users`).
- [ ] G3 The daemon refuses peers outside the allow-list before reading their request. It rejects malformed requests, LLM steps and guest-root steps.
- [ ] G4 **With administrator approval only:** install with `deploy/macos/install-noxxvm.sh` on a disposable Mac or VM, then:
  - repeat H1 through `noxx.vm.service.submit`;
  - confirm `_noxxvm` cannot read the developer home, `~/.ssh` or Tirion state (`sudo -u _noxxvm ls …` must fail);
  - confirm Virtualization.framework works from the system daemon;
  - run the rollback, and confirm only the listed paths are removed.

### H. Host Tirion and network
- [ ] H1 `TirionRunner.run_repair` refuses on the host unless `host_execution="test-double"`. Grep the codebase for any other path that spawns `tirion`.
- [ ] H2 While the full regression runs, sample `lsof -i` for every descendant process. Expect 0 internet sockets.

## 5. Known gaps the reviewer should weigh (not hidden)

- Same-user development mode is what has been tested. The `_noxxvm` deployment has never been installed (G4).
- No real Tirion ran anywhere. A signed Linux aarch64 build exists (SonarSource release v0.5.0.983, `tirion-aarch64-unknown-linux-musl.tar.gz`), but it has not been downloaded or verified.
- LLM integration is mock-only. There is no real provider path and no credential handling in the guest path.
- The orchestrator pipeline does not yet call the service socket.
- The launcher binary is not bit-reproducible across Swift toolchains (§3.1 note).

## Appendix A — frozen file hashes

sha256 of each reviewed file in the commit that publishes this guide (`shasum -a 256 <file>`). Runtime artifacts
are not in the repository; their expected hashes are the values in `src/noxx/vm/pins.json`.

```
5a699576d285305c376260d2e3a205c9ba9d7e3a575d689f72eb9d52f18a0d0a  vm/vmctl.swift
915e2b39357ecf8d211dc7fac43195c9cdcf55a0a1ecdbf931c116a4eac421f3  vm/vmctl.entitlements
22130283c1ea877f00ecc5ce325340a164deb6cf12b20e5124677e5c6c5ca3d4  src/noxx/vm/__init__.py
4a0d965a1870e63646bd5e4a1466a0c6b0b9b9309a0b901d18ea697136c2c11b  src/noxx/vm/admission.py
ab441f24dddd31bf60cc6d1715666796e7dce2e85def0ad9d8fd61f9b0a52bd1  src/noxx/vm/backend.py
a1fcf045ebb585e005b9f6e232d98e678f73eafbdf2076a8b8ae675d00c8b1af  src/noxx/vm/llm_broker.py
f55a7e8213dbc5cd1af464f2c99dccf939877f8ec0126ce3a1a84a135858866a  src/noxx/vm/mock_pipeline.py
b879a6672273a25b6565cf003d04b79e8211908b03adfb9204be68b3741e0363  src/noxx/vm/service.py
daa8f3dff447bece616c1c40566116211a63c6a401bd6aba73cf459d78f0bd69  src/noxx/vm/supervisor.py
f05963f873d1cb1c9eb47b6d21271d17bf92a1221a04f65a7856582ef07887bb  src/noxx/vm/pins.json
86f21c20ded82b6f39b1543f7dc7736b38bc3608adbe17ae53ece8eed99773cf  vm/service/noxx-vmd
63569a2ccb2ae3e564bb7dd093225d0fd435fc56f8caf49fe6673912188b7942  vm/guest/init
bed001b95acf898bb1a20beca5c81e0d67e3632fcf09bf85f162af70de17299b  vm/guest/agent.py
e7ca8f4803929bbbdb739cd4b226ca433cb88c25bebed8422540f5e75b7b449a  vm/guest/llm_adapter.py
096cfac4e4c4a6b0132e21a134a5f548a136b20276420019569e9f62a0ce7412  vm/guest/probe.py
4d55239fd2a5c249030cc67a33d49face4354bd3a3b2b9ea5af2e29340c4e6fb  scripts/vm_fetch_alpine.py
5efe00e8be4f4b560bffb10b47c39b57b6e11331bee8f4f3c37c3c4b85dff5f2  scripts/vm_build_image.py
394e1d67b7708d527adfc42efd5346742f83ee492238acdc238f236465af8432  scripts/phase2_vm_acceptance.py
c90412ba17208eec320beafb120f562291b69eb143679e1680e6e69e7d634ce1  scripts/phase3_attacks/atk_broker.py
8315dea801698d179bf1f78e3c8a731c5ea8e1bc858aa0ed50c21241540ce7d3  scripts/phase3_attacks/atk_life.py
d0d90221be4dfd4ced62494a4a97276b31415845c5e740dfd3686c8d444f11ee  scripts/phase3_attacks/hostile_agent.py
8bc0e7db18060d47dc5693dbff51ad65532f167696376f8c064b29fb0dc2cd80  scripts/phase4_acceptance.py
211ef1703153b8cf7bdd166dec9718adb39694930880bdd068bcb20534fb2849  scripts/phase5_daemon_smoke.sh
7dd66039a7c716014e5ff0f3cb3dd1984b75587853d3304be51af09c2adb0141  scripts/phase5_regression.sh
d4c14a639d3ed6e1e82b41bc3e9b4e8ba7456a132dd03d1e4f61ebc8513fe372  deploy/macos/com.noxx.vmd.plist
5756ba1f32714a1c6be8c8ba22d954d81e9b7fa1f90a3f46b05f76864566a7f5  deploy/macos/install-noxxvm.sh
de7b8382a2830e5ce3071977a0a4be81548eb7e6d793623b6c8d6cc79bc776a8  deploy/macos/noxxvm-preflight.sh
99f9288d949f756068c14e1d31f35e05c0f93a9a17a06b525762c4f65f5b28d7  deploy/macos/README.md
5bd508159cf271f8362e9d6e1d54e8d0b75aad7ffd70f133a5ca669e4378d347  deploy/macos/rollback-noxxvm.sh
dbb5f466e9a159943df93ce334288321ee024010a17461200f3bf2fbf3ac27f9  tests/test_phase_2_vm.py
04b98b03751ec366d11d74ef37a78748588d92df5e68056205c3d08375dbbbd8  tests/test_phase_4_broker.py
b7e1960e6650c5eae310320709f091547575d8d3df18758a8096a25881ad6c2b  tests/test_phase_5_service.py
b6fb4f63378a1170bbaf165264392986df91ea35dfba5f4b5e192251eef9646f  src/noxx/tirion_runner.py
```
