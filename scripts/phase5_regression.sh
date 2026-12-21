#!/bin/sh
# Phase 5 consolidated regression (development machine; no sudo; no system changes).
#   Phase 2 real-VM acceptance, Phase 3 adversarial attacks (hostile scratch image + lifecycle),
#   Phase 4 broker acceptance, Phase 5 daemon smoke, full unittest suite; internet sockets of every
#   process in this run (and of the VZ worker) sampled every 2 s; final host-state audit.
# Usage: NOXX_HOSTILE_VM_DIR=<scratch VM dir with the hostile guest-v2 image> phase5_regression.sh
#   output: $NOXX_REGRESSION_DIR (default $TMPDIR/noxx-phase5-regression; must end in /noxx-phase5-regression)
#   the hostile image is built per scripts/phase3_attacks/README.md; it is required, never skipped.
set -u
REPO=$(cd "$(dirname "$0")/.." && pwd -P)
OUT=${NOXX_REGRESSION_DIR:-${TMPDIR:-/tmp}/noxx-phase5-regression}
OUT=${OUT%/}
P3VM=${NOXX_HOSTILE_VM_DIR:?set NOXX_HOSTILE_VM_DIR to the scratch VM dir holding the hostile guest-v2 image}
PY="$REPO/.venv/bin/python"
case "${OUT:?}" in /*/noxx-phase5-regression) ;; *) echo "refusing: output dir must end in /noxx-phase5-regression" >&2; exit 1 ;; esac
case "$OUT" in *..*|*" "*) echo "refusing: output dir contains '..' or spaces" >&2; exit 1 ;; esac
[ -d "$P3VM/images/guest-v2" ] || { echo "refusing: $P3VM has no hostile guest-v2 image" >&2; exit 1; }
mkdir -p "$OUT"
for d in p2 p3 p4 home tmp ev; do
  if [ -e "$OUT/$d" ] && [ ! -L "$OUT/$d" ]; then rm -rf -- "${OUT:?}/$d"; fi
  mkdir -p "$OUT/$d"
done
rm -f -- "$OUT/inet.txt" "$OUT/summary.txt" "$OUT/samples"
GUARD="env -i PATH=/opt/homebrew/bin:/usr/bin:/bin:/usr/sbin:/sbin HOME=$OUT/home TMPDIR=$OUT/tmp PYTHONDONTWRITEBYTECODE=1 \
HTTPS_PROXY=http://127.0.0.1:9 HTTP_PROXY=http://127.0.0.1:9 ALL_PROXY=http://127.0.0.1:9 \
https_proxy=http://127.0.0.1:9 http_proxy=http://127.0.0.1:9 GIT_CONFIG_NOSYSTEM=1"

descendants() { for c in $(pgrep -P "$1"); do echo "$c"; descendants "$c"; done; }
( n=0; while kill -0 $$ 2>/dev/null; do
    for pid in $(descendants $$) $(pgrep -f com.apple.Virtualization.VirtualMachine); do
      lsof -nP -a -i -p "$pid" 2>/dev/null | tail -n +2 >> "$OUT/inet.txt"
    done; n=$((n+1)); echo $n > "$OUT/samples"; sleep 2
  done ) &
: > "$OUT/inet.txt"

step() {  # $1 name, rest: command; records rc and wall time
  name=$1; shift; t0=$(date +%s)
  "$@" > "$OUT/$name.log" 2>&1; rc=$?
  echo "$name rc=$rc seconds=$(( $(date +%s) - t0 ))" | tee -a "$OUT/summary.txt"
}

cd "$REPO" || exit 1
step phase2_acceptance $GUARD "$PY" -I -B scripts/phase2_vm_acceptance.py "$OUT/p2"
for m in forge done_only flood nested noline silent badint; do
  step "phase3_broker_$m" $GUARD "$PY" -I -B scripts/phase3_attacks/atk_broker.py "$m" "$P3VM" 60
done
for m in hijack concurrent concurrent_max2 sigkill_supervisor guest_user forkbomb; do
  step "phase3_life_$m" $GUARD "$PY" -I -B scripts/phase3_attacks/atk_life.py "$m"
done
step phase4_acceptance $GUARD "$PY" -I -B scripts/phase4_acceptance.py "$OUT/p4"
step phase5_daemon_smoke /bin/sh scripts/phase5_daemon_smoke.sh
step full_suite $GUARD NOXX_U0_EVIDENCE_DIR="$OUT/ev" "$PY" -B -m unittest discover -s tests

# final host-state audit
{
  echo "vz_processes=$(pgrep -f com.apple.Virtualization.VirtualMachine | wc -l | tr -d ' ')"
  echo "vmctl_processes=$(pgrep -f '/runs/.*/noxx-vmctl' | wc -l | tr -d ' ')"
  for d in "$HOME/.noxx-dev/vm" "$P3VM"; do
    echo "$d runs=$(ls -A "$d/runs" | wc -l | tr -d ' ') ledger=$(ls -A "$d/ledger" | grep -vc '^\.lock$')"
    "$PY" -I -B -c "import sys; sys.path.insert(0, '$REPO/src'); from noxx.vm.admission import Admission; from pathlib import Path; print('  held_slots=%d' % len(Admission(Path(sys.argv[1])).snapshot()))" "$d"
    echo "  sockets=$(find "$d" -type s 2>/dev/null | wc -l | tr -d ' ')"
  done
  echo "tmp_test_sockets=$(find /tmp -maxdepth 2 -type s \( -path '/tmp/nvd-*' -o -path '/tmp/nl-*' -o -path '/tmp/p4e-*' \) 2>/dev/null | wc -l | tr -d ' ')"
  echo "inet_samples=$(cat "$OUT/samples") inet_lines=$(wc -l < "$OUT/inet.txt" | tr -d ' ')"
} | tee -a "$OUT/summary.txt"
