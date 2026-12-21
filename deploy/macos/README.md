# noxx-vmd on macOS: dedicated `_noxxvm` service account

Status: **prepared, not installed.** Every command marked *admin* needs explicit administrator approval and was
never run during development. Running as the developer (`--dev-same-user`) is a test mode only. It is not
equivalent to this deployment, and the daemon reports its layout violations in every reply while in that mode.

## Architecture

| Item | Path | Owner, mode | Why |
|---|---|---|---|
| Service account | `_noxxvm` (uid 498, gid 498), hidden, shell `/usr/bin/false`, home `/var/empty`, password `*` | — | Not root and not `admin`: it can run VMs but cannot change what runs, and cannot read user homes |
| Client group | `noxxclients` (gid 499); members are the developer accounts that may submit jobs | — | The daemon allows only these UIDs (`LOCAL_PEERCRED`) |
| Code | `/usr/local/libexec/noxx/noxx-vmd`, `…/lib/noxx/{__init__,vm/*}.py`, `…/vm/pins.json` | root:wheel 0555/0444 | The launcher refuses to start unless every file is root-owned and not writable by group or other. It imports only from `lib` |
| Interpreter | `/Library/Developer/CommandLineTools/Library/Frameworks/Python3.framework/Versions/3.9/bin/python3 -I -B` | root:wheel | Root-owned real interpreter. The `/usr/bin/python3` xcrun shim is not used |
| VM artifacts | `/var/noxx/vm/bin/noxx-vmctl`, `/var/noxx/vm/images/<pinned image>/…` | root:wheel 0555/0444 | Pinned by hash in `pins.json`; the supervisor verifies them again before every run |
| VM state | `/var/noxx/vm/{runs,ledger,slots}` | _noxxvm 0700 | Run directories, ledger, admission slots |
| Socket | `/var/noxx/run/vmd.sock` in a `_noxxvm:noxxclients 0750` directory; socket 0660 | — | Directory permissions are the first layer, the peer-UID allow-list the second |
| Logs | `/var/log/noxx/vmd.log` | _noxxvm 0750 | JSON lines: start (including recovery actions), peer_refused, run_start/done/failed, stop |
| Daemon | `/Library/LaunchDaemons/com.noxx.vmd.plist` | root:wheel 0644 | `UserName`/`GroupName _noxxvm`, `Umask 077`, env `PATH` only, `KeepAlive` on crash, `ExitTimeOut 120` |

The service account gets **no** access to:
- developer homes (`/Users/<dev>` is `drwxr-x---` with group staff, and `_noxxvm` is not in staff);
- SSH keys, GitHub or Sonar credentials, keychains;
- Tirion state (`~/Library/Application Support/Tirion`).

It also has no network entitlement, needs none, and holds no admin rights at runtime.

**Lifecycle:**
- **Start:** the startup layout check fails closed on any violation. Then `recover()` reclaims orphaned guests, with pid, start time and executable path all checked, and removes only its own stale socket.
- **Stop:** SIGTERM from `launchctl bootout` cancels active runs through the normal teardown path, removes the socket and exits 0.
- **Crash:** `KeepAlive` restarts the daemon, and recovery kills the orphaned guest. Admission capacity stays held by the orphan until then. All of this is tested in `tests/test_phase_5_service.py`.

## Install (admin)

```sh
# 0. unprivileged, read-only: must print no FAIL
/bin/sh deploy/macos/noxxvm-preflight.sh "$PWD" "$HOME/.noxx-dev/vm"
# 1. admin: creates the account/groups, installs code, artifacts and daemon (see script for every command)
sudo NOXX_INSTALL_APPROVED=yes /bin/sh deploy/macos/install-noxxvm.sh "$PWD" "$HOME/.noxx-dev/vm" "$(id -un)"
# 2. verify (after logging out and in so the client picks up the noxxclients group)
sudo launchctl print system/com.noxx.vmd | grep -E "state|pid"
id -Gn | tr ' ' '\n' | grep -x noxxclients
```

## Rollback (admin)

```sh
sudo NOXX_ROLLBACK_APPROVED=yes /bin/sh deploy/macos/rollback-noxxvm.sh "$(id -un)"
```

Rollback works in this order:
1. Boots the daemon out. That SIGTERM tears down any active guest.
2. Refuses to continue if runs or `_noxxvm` processes remain.
3. Archives the logs to `/var/tmp/noxx-vmd-logs-<time>.tgz`.
4. Removes exactly the installed paths, then the account and groups.

It never touches `~/.noxx-dev/vm`.

## Open risks (must be checked on first approved install)

- Virtualization.framework from a system `LaunchDaemon` under a non-login account has **not** been exercised on this machine.
- The client-side pipeline still uses `VmSupervisor` in-process. Switching it to `noxx.vm.service.submit` is not done.
- LLM broker sessions are not offered over the service protocol: LLM steps are rejected.
