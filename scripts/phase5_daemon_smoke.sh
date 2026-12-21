#!/bin/sh
# Phase 5 noxx-vmd smoke tests (development machine, same user, NO sudo, NO system changes).
#   A. production launcher run from the source checkout        -> must refuse (not root-owned, no lib)
#   B. production launcher in a user-owned copy of the prefix  -> must refuse (not root-owned)
#   C. production launcher given --dev-same-user               -> must refuse
#   D. dev daemon on /usr/bin/python3 (3.9)  : status, one real guest job, SIGTERM -> rc 0, socket removed
#   E. dev daemon on .venv python (3.12)     : same
# All state lives in ONE dedicated scratch directory; cleanup removes only named files inside it.
set -eu

REPO=$(cd "$(dirname "$0")/.." && pwd -P)
# Dedicated runtime directory: $NOXX_SMOKE_DIR, default $TMPDIR/noxx-phase5-smoke. Its last component must be
# exactly "noxx-phase5-smoke" and it must be absolute; AF_UNIX paths are limited to 104 bytes on macOS.
S=${NOXX_SMOKE_DIR:-${TMPDIR:-/tmp}/noxx-phase5-smoke}
S=${S%/}
VM_DIR=${NOXX_VM_DIR:-$HOME/.noxx-dev/vm}

# ---- cleanup guard: an absolute dedicated directory, a real directory owned by us, never empty or a symlink
case "${S:?}" in
  /*/noxx-phase5-smoke) ;;
  *) echo "refusing: runtime directory must be an absolute path ending in /noxx-phase5-smoke: $S" >&2; exit 1 ;;
esac
case "$S" in *..*|*" "*) echo "refusing: runtime directory contains '..' or spaces: $S" >&2; exit 1 ;; esac
[ ${#S} -le 80 ] || { echo "refusing: runtime directory path too long for AF_UNIX sockets: $S" >&2; exit 1; }
mkdir -p -- "$S"
if [ -L "$S" ] || [ ! -d "$S" ] || [ "$(stat -f %u "$S")" != "$(id -u)" ]; then
  echo "refusing: $S is not a directory owned by $(id -u)" >&2; exit 1
fi
chmod 700 "$S"  # BSD chmod has no "--"; $S is the validated absolute path above
cleanup() {
  rm -f -- "${S:?}/vmd.sock" "${S:?}/daemon.log" "${S:?}/launcher.log"
  if [ -d "${S:?}/prefix" ] && [ ! -L "${S:?}/prefix" ]; then rm -rf -- "${S:?}/prefix"; fi
}
cleanup

fail=0
expect_refusal() {  # $1 label, $2 expected text, rest: command
  label=$1; want=$2; shift 2
  set +e; "$@" >"$S/launcher.log" 2>&1; rc=$?; set -e
  if [ "$rc" = 78 ] && grep -q -- "$want" "$S/launcher.log"; then echo "PASS $label (rc=$rc: $(head -1 "$S/launcher.log"))"
  else echo "FAIL $label (rc=$rc: $(head -1 "$S/launcher.log"))"; fail=1; fi
}

# ---- A/B/C: production launcher must refuse anything that is not a root-owned install
expect_refusal "A production launcher from source checkout" "not owned by root" \
  /usr/bin/python3 -I -B "$REPO/vm/service/noxx-vmd" --vm-dir "$VM_DIR" --socket "$S/vmd.sock" --allow-uid 0
mkdir -p "$S/prefix/lib/noxx/vm"
cp "$REPO/vm/service/noxx-vmd" "$S/prefix/noxx-vmd"
cp "$REPO/src/noxx/__init__.py" "$S/prefix/lib/noxx/"
for f in __init__.py supervisor.py admission.py llm_broker.py service.py pins.json; do cp "$REPO/src/noxx/vm/$f" "$S/prefix/lib/noxx/vm/"; done
expect_refusal "B production launcher in a user-owned prefix" "not owned by root" \
  /usr/bin/python3 -I -B "$S/prefix/noxx-vmd" --vm-dir "$VM_DIR" --socket "$S/vmd.sock" --allow-uid 0
expect_refusal "C production launcher rejects --dev-same-user" "development option" \
  /usr/bin/python3 -I -B "$S/prefix/noxx-vmd" --dev-same-user --vm-dir "$VM_DIR" --socket "$S/vmd.sock" --allow-uid 0
rm -rf -- "${S:?}/prefix"

# ---- D/E: dev daemon (explicit source path, --dev-same-user), one real guest job each
dev_daemon() {  # $1 label, $2 interpreter
  label=$1; py=$2
  rm -f -- "${S:?}/vmd.sock" "${S:?}/daemon.log"
  "$py" -I -B -c "import sys; sys.path.insert(0, '$REPO/src'); from noxx.vm.service import main; sys.exit(main())" \
    --vm-dir "$VM_DIR" --socket "$S/vmd.sock" --allow-uid "$(id -u)" --dev-same-user 2>"$S/daemon.log" &
  dpid=$!
  i=0; while [ ! -S "$S/vmd.sock" ] && [ $i -lt 100 ]; do sleep 0.1; i=$((i+1)); done
  set +e
  "$REPO/.venv/bin/python" -I -B - "$S/vmd.sock" "$REPO/src" <<'PY'
import base64, sys
sys.path.insert(0, sys.argv[2])
from noxx.vm import GuestJob, GuestStep
from noxx.vm.service import request, submit
st = request(sys.argv[1], {"v": 1, "op": "status"})
r = submit(sys.argv[1], GuestJob({"a.txt": (0o644, b"hi")}, [GuestStep("s", ["sh", "-c", "id -u; cat a.txt"])]))
out = [(x["rc"], base64.b64decode(x["stdout_b64"]).decode()) for x in r.get("results", [])]
print("  status ok:", st["ok"], "| run ok:", r["ok"], "| teardown:", r.get("teardown"), "| results:", out)
print("  dev_same_user:", r["service"]["dev_same_user"], "| layout violations recorded:", len(r["service"]["layout_violations"]))
sys.exit(0 if st["ok"] and r["ok"] and out == [(0, "1000\nhi")] else 1)
PY
  crc=$?
  kill -TERM "$dpid"; wait "$dpid"; drc=$?
  set -e
  if [ "$crc" = 0 ] && [ "$drc" = 0 ] && [ ! -e "$S/vmd.sock" ]; then echo "PASS $label (daemon rc=$drc, socket removed)"
  else echo "FAIL $label (client rc=$crc, daemon rc=$drc)"; cut -c1-300 "$S/daemon.log"; fail=1; fi
}
dev_daemon "D dev daemon on $(/usr/bin/python3 -c 'import platform; print("Python", platform.python_version())')" /usr/bin/python3
dev_daemon "E dev daemon on $("$REPO/.venv/bin/python" -c 'import platform; print("Python", platform.python_version())')" "$REPO/.venv/bin/python"

# ---- host state after
echo "  VZ processes: $(pgrep -f com.apple.Virtualization.VirtualMachine | wc -l | tr -d ' ')" \
     "| runs: $(ls -A "$VM_DIR/runs" | wc -l | tr -d ' ')" \
     "| ledger entries: $(ls -A "$VM_DIR/ledger" | grep -vc '^\.lock$' || true)"
cleanup
exit $fail
