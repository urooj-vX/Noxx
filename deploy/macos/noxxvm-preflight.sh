#!/bin/sh
# Read-only preflight for the _noxxvm service install. Needs NO privileges and changes NOTHING.
# Usage: noxxvm-preflight.sh <repo> <source-vm-dir> [service-uid] [service-gid] [clients-gid]
set -eu
REPO=${1:?repo}; SRC=${2:?source vm dir}; SUID=${3:-498}; SGID=${4:-498}; CGID=${5:-499}
ok=0
say() { printf '%-6s %s\n' "$1" "$2"; [ "$1" = FAIL ] && ok=1 || true; }

[ "$(id -u)" != 0 ] && say INFO "running unprivileged as uid $(id -u) (expected)"
for u in $(dscl . -list /Users UniqueID | awk -v u="$SUID" '$2==u{print $1}'); do say FAIL "uid $SUID already used by $u"; done
for g in $(dscl . -list /Groups PrimaryGroupID | awk -v a="$SGID" -v b="$CGID" '$2==a||$2==b{print $1}'); do say FAIL "gid already used by $g"; done
dscl . -read /Users/_noxxvm >/dev/null 2>&1 && say FAIL "user _noxxvm already exists" || say OK "user _noxxvm does not exist yet"
dscl . -read /Groups/noxxclients >/dev/null 2>&1 && say FAIL "group noxxclients already exists" || say OK "group noxxclients does not exist yet"
for p in /usr/local/libexec/noxx /var/noxx /var/log/noxx /Library/LaunchDaemons/com.noxx.vmd.plist; do
  [ -e "$p" ] && say FAIL "$p already exists" || say OK "$p is free"
done
PY=/Library/Developer/CommandLineTools/Library/Frameworks/Python3.framework/Versions/3.9/bin/python3
[ -x "$PY" ] && [ "$(stat -L -f %u "$PY")" = 0 ] && say OK "daemon interpreter $PY is root-owned" || say FAIL "daemon interpreter $PY missing or not root-owned"
[ -x /usr/bin/python3 ] && say OK "system $(/usr/bin/python3 -c 'import platform; print("Python", platform.python_version())')" || say FAIL "/usr/bin/python3 missing"
/usr/bin/python3 -I -B -c "import sys; sys.path.insert(0, '$REPO/src'); import noxx.vm.service" && say OK "daemon imports on system Python" || say FAIL "daemon does not import on system Python"
PIN=$(/usr/bin/python3 -I -c "import json,sys; print(json.load(open(sys.argv[1]))['launcher_sha256'])" "$REPO/src/noxx/vm/pins.json")
IMG=$(/usr/bin/python3 -I -c "import json,sys; print(json.load(open(sys.argv[1]))['image'])" "$REPO/src/noxx/vm/pins.json")
[ "$(shasum -a 256 "$SRC/bin/noxx-vmctl" | cut -d' ' -f1)" = "$PIN" ] && say OK "launcher matches pin $PIN" || say FAIL "launcher does not match pin"
codesign --verify --strict "$SRC/bin/noxx-vmctl" && say OK "launcher signature valid" || say FAIL "launcher signature invalid"
codesign -d --entitlements - --xml "$SRC/bin/noxx-vmctl" 2>/dev/null | grep -q com.apple.security.virtualization \
  && say OK "launcher has the virtualization entitlement" || say FAIL "launcher lacks the entitlement"
[ -f "$SRC/images/$IMG/image.json" ] && say OK "pinned image $IMG present" || say FAIL "pinned image $IMG missing"
plutil -lint "$REPO/deploy/macos/com.noxx.vmd.plist" >/dev/null && say OK "plist is well-formed" || say FAIL "plist is malformed"
for s in install-noxxvm.sh rollback-noxxvm.sh; do sh -n "$REPO/deploy/macos/$s" && say OK "$s parses" || say FAIL "$s has a syntax error"; done
H=$(dscl . -read "/Users/$(id -un)" NFSHomeDirectory | awk '{print $2}')
say INFO "developer home $H mode $(stat -f %Sp "$H") (other users get no access unless 'o' bits are set)"
case "$(stat -f %Sp "$H")" in ????????-?) say OK "home is not world-traversable";; *) say WARN "home is world-traversable";; esac
TL="$H/Library/Application Support/Tirion"
[ -d "$TL" ] && { case "$(stat -f %Sp "$TL")" in *---) say OK "Tirion state dir is closed to other users";; *) say WARN "Tirion state dir mode $(stat -f %Sp "$TL")";; esac; } || true
exit $ok
