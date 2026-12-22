# Open findings

Intermittent results that are recorded, not explained. Their causes are **not established**. The checks were
not weakened, and none of these findings is claimed fixed.

## F1d: Phase 2 impostor-launcher check (intermittent)

- **Check:** `scripts/phase2_vm_acceptance.py`, F1d. An impostor launcher with a valid ad-hoc signature and the
  virtualization entitlement must be refused, with no VM process and no run directory left behind.
- **Observed:**
  - It failed once, in a consolidated regression run on 2026-12-21. It passed in the other run and in two
    standalone reruns (41/41).
  - The impostor **was** refused. What failed was the side condition that the machine-wide number of
    `com.apple.Virtualization.VirtualMachine` processes is unchanged.

## F2: Phase 4 peak-VM check (intermittent)

- **Check:** Phase 4 acceptance. The peak number of VM worker processes stays within the admission limit.
- **Observed:** it failed 1 time in 4 during the Phase 8.1 regression, and passed in 3 standalone reruns and
  in every earlier regression.
- **Candidate explanation investigated:** the VM worker outlives the launcher, so it is still alive after the
  admission slot is released.

## F3: daemon tests seeing pre-existing VM processes

Recorded in Phase 8.2. VM worker processes were present before the daemon tests started. Other software on
this Mac can start VMs. It was not established whether those processes came from other software or from a
lingering Noxx worker.

## Investigation on 2026-12-22 (bounded)

The following observations do not establish a cause:

1. **Linger:**
   - Setup: 6 minimal VM jobs, run back to back through `VmSupervisor` (default admission, 1 VM); worker
     processes sampled every 25 ms; nothing else using VMs.
   - Result: the worker never outlived `run()` (0 ms after return, every time), and the peak was 1 worker.
   - This does **not** support the linger explanation for F2 in sequential use. It says nothing about the
     two-VM lifecycle test or about load.
2. **Attribution:**
   - A VM worker is an XPC service. Its parent is `launchd` (ppid 1), and its command line has no arguments.
   - A machine-wide count therefore cannot tell Noxx's VMs from another application's.
   - Attributing a worker to its client would need privileged tools, which this project does not use.
   - This is consistent with interference from other software, as F3 suspected, but does not prove it.

## What would settle them

- Re-run the acceptance suites repeatedly on a machine where no other software uses the Virtualization
  framework, such as a dedicated or freshly booted account with no other VM-capable apps running.
- If they never fail there, the side conditions are measuring the machine, not Noxx. They could then be
  rewritten to watch only processes that start during the check, which needs review because it narrows them.
- If they still fail, the timing around launcher exit needs a closer look, especially in the two-VM test.

The impostor launcher was refused in every run; F1d's failing part was the machine-wide observation. F2's
failing check is itself a machine-wide observation. So it is not known whether Noxx exceeded its admission
limit in that run, or whether another application's VM was counted.
