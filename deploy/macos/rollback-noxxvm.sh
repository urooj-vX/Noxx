#!/bin/sh
# Fully remove the noxx-vmd service and the _noxxvm account. PREPARED, NOT EXECUTED.
#   sudo NOXX_ROLLBACK_APPROVED=yes /bin/sh deploy/macos/rollback-noxxvm.sh <client-user>
# Removes ONLY the fixed paths created by install-noxxvm.sh. Evidence in /var/log/noxx is archived first.
set -eu
[ "$(id -u)" = 0 ] || { echo "must be run by an administrator via sudo" >&2; exit 1; }
[ "${NOXX_ROLLBACK_APPROVED:-}" = yes ] || { echo "set NOXX_ROLLBACK_APPROVED=yes to confirm" >&2; exit 1; }
CLIENT=${1:?client user}
PLIST=/Library/LaunchDaemons/com.noxx.vmd.plist

# 1. stop the daemon: SIGTERM tears down any active guest through the normal teardown path
if launchctl print system/com.noxx.vmd >/dev/null 2>&1; then launchctl bootout system/com.noxx.vmd; fi
sleep 5
# 2. refuse to delete state while a VM still runs (inspect and resolve manually in that case)
if [ -d /var/noxx/vm/runs ] && [ -n "$(ls -A /var/noxx/vm/runs)" ]; then
  echo "refusing: /var/noxx/vm/runs is not empty (a VM may still be running); investigate first" >&2; exit 1
fi
if [ -n "$(pgrep -U _noxxvm 2>/dev/null || true)" ]; then
  echo "refusing: processes owned by _noxxvm are still running: $(pgrep -U _noxxvm | tr '\n' ' ')" >&2; exit 1
fi
# 3. archive evidence, then remove exactly the installed paths
if [ -d /var/log/noxx ]; then tar -czf "/var/tmp/noxx-vmd-logs-$(date +%Y%m%dT%H%M%S).tgz" -C /var/log noxx; fi
rm -f -- "$PLIST"
for p in /usr/local/libexec/noxx /var/noxx /var/log/noxx; do
  case "$p" in /usr/local/libexec/noxx|/var/noxx|/var/log/noxx) [ -d "$p" ] && [ ! -L "$p" ] && rm -rf -- "$p" ;; esac
done
# 4. account and groups
dseditgroup -o edit -d "$CLIENT" -t user noxxclients 2>/dev/null || true
dscl . -delete /Users/_noxxvm 2>/dev/null || true
dscl . -delete /Groups/_noxxvm 2>/dev/null || true
dscl . -delete /Groups/noxxclients 2>/dev/null || true
echo "rolled back. Developer-machine state in ~/.noxx-dev/vm was never touched by install or rollback."
