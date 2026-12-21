Phase 3 adversarial attack scripts (run against real disposable guests).

- `hostile_agent.py`: replacement guest agent for a *scratch* attack image (modes: forge, done_only, flood,
  nested, noline, silent, badint). Build it into a scratch VM dir with `vm_build_image.py` (GUEST pointed at a
  directory holding init, probe.py and this file renamed agent.py). The repository pins refuse such an image, so
  `atk_broker.py` passes explicit test pins for the scratch dir only.
- `atk_broker.py <mode> <scratch-vm-dir> <max_seconds>`: hostile-guest broker attacks.
- `atk_life.py <hijack|concurrent|sigkill_supervisor|guest_user|forkbomb>`: host-side and lifecycle attacks
  against the real image.
- Phase 5 note: with admission control (default limit 1 VM), `concurrent` now expects A=SUCCESS and
  B=VmCapacityError (refused, nothing killed). `concurrent_max2` re-tests the original property (two live
  supervisors never reclaim each other's VMs) under an explicit 2-VM policy: both SUCCESS.
