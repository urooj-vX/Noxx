#!/bin/sh
# Install the noxx-vmd service under a dedicated _noxxvm account.
# PREPARED, NOT EXECUTED. Requires an administrator; refuses to run otherwise or without explicit approval:
#   sudo NOXX_INSTALL_APPROVED=yes /bin/sh deploy/macos/install-noxxvm.sh <repo> <source-vm-dir> <client-user>
# Run deploy/macos/noxxvm-preflight.sh first (unprivileged). Reverse with rollback-noxxvm.sh.
set -eu
[ "$(id -u)" = 0 ] || { echo "must be run by an administrator via sudo" >&2; exit 1; }
[ "${NOXX_INSTALL_APPROVED:-}" = yes ] || { echo "set NOXX_INSTALL_APPROVED=yes to confirm approval" >&2; exit 1; }
REPO=${1:?repo}; SRC=${2:?source vm dir}; CLIENT=${3:?client user}
SUID=498; SGID=498; CGID=499
PREFIX=/usr/local/libexec/noxx; VM=/var/noxx/vm; RUN=/var/noxx/run; LOG=/var/log/noxx
PLIST=/Library/LaunchDaemons/com.noxx.vmd.plist

/bin/sh "$REPO/deploy/macos/noxxvm-preflight.sh" "$REPO" "$SRC" "$SUID" "$SGID" "$CGID"   # must be all OK

# 1. groups and the service account: hidden, no shell, no home, not admin, password login disabled
dscl . -create /Groups/_noxxvm; dscl . -create /Groups/_noxxvm PrimaryGroupID "$SGID"; dscl . -create /Groups/_noxxvm Password '*'
dscl . -create /Groups/noxxclients; dscl . -create /Groups/noxxclients PrimaryGroupID "$CGID"; dscl . -create /Groups/noxxclients Password '*'
dscl . -create /Users/_noxxvm
dscl . -create /Users/_noxxvm UniqueID "$SUID"
dscl . -create /Users/_noxxvm PrimaryGroupID "$SGID"
dscl . -create /Users/_noxxvm UserShell /usr/bin/false
dscl . -create /Users/_noxxvm NFSHomeDirectory /var/empty
dscl . -create /Users/_noxxvm RealName "Noxx VM service"
dscl . -create /Users/_noxxvm Password '*'
dscl . -create /Users/_noxxvm IsHidden 1
dseditgroup -o edit -a "$CLIENT" -t user noxxclients
# _noxxvm is NOT added to admin, staff or noxxclients.

# 2. code: root-owned, read-only to everyone (the production launcher refuses anything else)
install -d -o root -g wheel -m 0755 "$PREFIX" "$PREFIX/lib" "$PREFIX/lib/noxx" "$PREFIX/lib/noxx/vm"
install -o root -g wheel -m 0555 "$REPO/vm/service/noxx-vmd" "$PREFIX/noxx-vmd"
install -o root -g wheel -m 0444 "$REPO/src/noxx/__init__.py" "$PREFIX/lib/noxx/__init__.py"
for f in __init__.py supervisor.py admission.py llm_broker.py service.py pins.json; do
  install -o root -g wheel -m 0444 "$REPO/src/noxx/vm/$f" "$PREFIX/lib/noxx/vm/$f"
done

# 3. VM artifacts: root-owned and read-only; state dirs owned by _noxxvm, 0700
IMG=$(/usr/bin/python3 -I -c "import json,sys; print(json.load(open(sys.argv[1]))['image'])" "$PREFIX/lib/noxx/vm/pins.json")
install -d -o root -g wheel -m 0755 /var/noxx "$VM" "$VM/bin" "$VM/images" "$VM/images/$IMG"
install -o root -g wheel -m 0555 "$SRC/bin/noxx-vmctl" "$VM/bin/noxx-vmctl"
for f in Image initramfs.cpio.gz image.json; do install -o root -g wheel -m 0444 "$SRC/images/$IMG/$f" "$VM/images/$IMG/$f"; done
install -d -o _noxxvm -g _noxxvm -m 0700 "$VM/runs" "$VM/ledger" "$VM/slots"
install -d -o _noxxvm -g noxxclients -m 0750 "$RUN"    # socket inherits group noxxclients (BSD semantics)
install -d -o _noxxvm -g _noxxvm -m 0750 "$LOG"

# 4. daemon
install -o root -g wheel -m 0644 "$REPO/deploy/macos/com.noxx.vmd.plist" "$PLIST"
launchctl bootstrap system "$PLIST"
sleep 3
launchctl print system/com.noxx.vmd | grep -E "state|pid|last exit" || true
tail -5 "$LOG/vmd.log"
echo "installed. The client must log out and in again to pick up the noxxclients group."
