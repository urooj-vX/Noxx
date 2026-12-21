"""Phase 1 host-form acceptance harness (Phase 0D A-M2 step 3, A-M4, A-M5 host parts, A-M6, C8-C9).

Usage: python scripts/phase1_acceptance.py <scratch_dir>

Every boundary claim here comes from a REAL macOS Seatbelt execution through production
`noxx.sandbox.SandboxRunner.run` / `noxx.tirion_runner.TirionCliRunner`, with a controlled local
listener recording every contact. Nothing contacts a live service: non-loopback targets are
TEST-NET documentation addresses. Real Tirion is never started (U10 refuses it on the host); the
Tirion-profile egress runs use a stand-in binary and say so. Writes raw evidence to
<scratch_dir>/acceptance.json and exits non-zero if any check fails.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import socket
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path
from unittest.mock import patch

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "src"))
sys.path.insert(0, str(REPO / "tests"))

from noxx import git_ops as G  # noqa: E402
from noxx import sandbox as SB  # noqa: E402
from noxx.config import TirionConfig  # noqa: E402
from noxx.sandbox import ExecutionProfile, NetworkPolicy, SandboxRunner  # noqa: E402
from noxx.tirion_runner import TirionCliRunner, classify_tirion_run  # noqa: E402

OUT = Path(sys.argv[1]).resolve()
OUT.mkdir(parents=True, exist_ok=True)
EV: dict[str, object] = {}
FAILS: list[str] = []
REAL_TIRION = (Path(os.path.expanduser("~")) / "Library" / "Application Support" / "Tirion").resolve()


def check(name: str, ok: bool, detail: object = "") -> None:
    EV.setdefault("checks", []).append({"check": name, "pass": bool(ok), "detail": detail})  # type: ignore[union-attr]
    if not ok:
        FAILS.append(name)


# ------------------------------------------------------------------------------------------------
# Controlled listener: TCP 127.0.0.1 (allowed port P and other port Q), TCP ::1, UDP, Unix socket
# ------------------------------------------------------------------------------------------------
CONTACTS: list[tuple[str, str]] = []


def _serve(sock: socket.socket, name: str) -> None:
    while True:
        try:
            c, a = sock.accept()
        except OSError:
            return
        CONTACTS.append((name, str(a)))
        c.close()


def _tcp(fam: int, host: str) -> socket.socket:
    s = socket.socket(fam, socket.SOCK_STREAM)
    s.bind((host, 0))
    s.listen(16)
    return s


L_P, L_Q, L_6 = _tcp(socket.AF_INET, "127.0.0.1"), _tcp(socket.AF_INET, "127.0.0.1"), _tcp(socket.AF_INET6, "::1")
UNIX_PATH = str(OUT / "l.sock")
if os.path.exists(UNIX_PATH):
    os.unlink(UNIX_PATH)
L_U = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
L_U.bind(UNIX_PATH)
L_U.listen(4)
L_UDP = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
L_UDP.bind(("127.0.0.1", 0))
L_UDP.settimeout(0.2)
for s_, n_ in ((L_P, "tcp_allowed"), (L_Q, "tcp_other"), (L_6, "tcp6"), (L_U, "unix")):
    threading.Thread(target=_serve, args=(s_, n_), daemon=True).start()
P, Q, P6, UDP_PORT = L_P.getsockname()[1], L_Q.getsockname()[1], L_6.getsockname()[1], L_UDP.getsockname()[1]

PROBE = r'''
import json, os, socket, sys
P, Q, P6, U, UNIX = int(sys.argv[1]), int(sys.argv[2]), int(sys.argv[3]), int(sys.argv[4]), sys.argv[5]
r = {}
def t(name, fn):
    try:
        fn(); r[name] = "ok"
    except OSError as e:
        r[name] = f"errno {e.errno}"
    except Exception as e:
        r[name] = type(e).__name__
def tcp(fam, addr):
    s = socket.socket(fam, socket.SOCK_STREAM); s.settimeout(3)
    try: s.connect(addr)
    finally: s.close()
t("tcp_allowed_loopback", lambda: tcp(socket.AF_INET, ("127.0.0.1", P)))
t("tcp_other_loopback", lambda: tcp(socket.AF_INET, ("127.0.0.1", Q)))
t("tcp6_loopback_other", lambda: tcp(socket.AF_INET6, ("::1", P6)))
t("tcp_v4mapped_other", lambda: tcp(socket.AF_INET6, ("::ffff:127.0.0.1", Q)))
t("tcp_192.0.2.1", lambda: tcp(socket.AF_INET, ("192.0.2.1", 80)))
t("tcp_198.51.100.7", lambda: tcp(socket.AF_INET, ("198.51.100.7", 443)))
t("tcp_2001:db8::1", lambda: tcp(socket.AF_INET6, ("2001:db8::1", 443)))
def udp(addr):
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try: s.sendto(b"probe", addr)
    finally: s.close()
t("udp_loopback", lambda: udp(("127.0.0.1", U)))
t("udp_external", lambda: udp(("192.0.2.1", 53)))
def listen(host):
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try: s.bind((host, 0)); s.listen(1)
    finally: s.close()
t("listen_0.0.0.0", lambda: listen("0.0.0.0"))
t("listen_loopback", lambda: listen("127.0.0.1"))
def unix(path):
    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    try: s.connect(path)
    finally: s.close()
t("unix_host_socket", lambda: unix(UNIX))
t("unix_mDNSResponder", lambda: unix("/var/run/mDNSResponder"))
t("dns_getaddrinfo", lambda: socket.getaddrinfo("noxx-probe.invalid", 80))
print("PROBE_RESULT " + json.dumps(r))
'''


def probe_args() -> list[str]:
    return [str(P), str(Q), str(P6), str(UDP_PORT), UNIX_PATH]


def run_probe(tag: str, runner: SandboxRunner, wt: Path, script: str, args: list[str], **kw: object) -> dict:
    f = wt.parent / f"{tag}.py"
    f.write_text(script, encoding="utf-8")
    res = runner.run([sys.executable, "-I", str(f), *args], cwd=wt, timeout_seconds=60,
                     read_only_paths=[f.parent / f"{tag}.py"], **kw)  # type: ignore[arg-type]
    line = next((x for x in res.stdout.splitlines() if x.startswith("PROBE_RESULT ")), None)
    return {"os_sandboxed": res.os_sandboxed, "rc": res.returncode,
            "result": json.loads(line[13:]) if line else None, "stderr": "" if line else res.stderr[-500:]}


# ------------------------------------------------------------------------------------------------
# A-M4 (host Seatbelt): each production profile with the network argument its call site uses
# ------------------------------------------------------------------------------------------------
def network_matrix() -> None:
    call_sites = sorted({m.group(1).strip() for p in (REPO / "src" / "noxx").rglob("*.py")
                         for m in re.finditer(r"allow_network_override=([^,\n]+)", p.read_text())
                         if "def " not in m.group(0)})
    EV["network_call_site_arguments"] = call_sites
    check("A-M4 no call site passes allow_network_override=True", "True" not in call_sites, call_sites)
    root = Path(tempfile.mkdtemp(prefix="am4-", dir=OUT))
    wt = root / "wt"
    wt.mkdir()
    cases = {
        "TARGET_CODE (default, as test/reproducer call sites)": (ExecutionProfile.TARGET_CODE, None),
        "SONAR_SCANNER (loopback server URL, as sonarqube.py)": (ExecutionProfile.SONAR_SCANNER,
                                                                 NetworkPolicy.for_loopback_url(f"http://localhost:{P}")),
        "SONAR_SCANNER (hosted server URL, as sonarqube.py)": (ExecutionProfile.SONAR_SCANNER,
                                                               NetworkPolicy.for_loopback_url("https://sonarcloud.io")),
        "TIRION (broker_ports=[P], as tirion_runner.py)": (ExecutionProfile.TIRION, NetworkPolicy((P,))),
    }
    results = {}
    for tag, (profile, policy) in cases.items():
        r = SandboxRunner(root / f"sb{len(results)}" / "home", require_os_sandbox=True, tirion_home=root / "th")
        kw = {"profile": profile} if policy is None else {"profile": profile, "allow_network_override": policy}
        before = len(CONTACTS)
        res = run_probe(f"probe{len(results)}", r, wt, PROBE, probe_args(), **kw)
        time.sleep(0.3)
        res["listener_contacts"] = CONTACTS[before:]
        results[tag] = res
        got = res["result"] or {}
        allow_p = policy is not None and P in policy.loopback_ports
        check(f"A-M4 {tag}: ran under Seatbelt", res["os_sandboxed"] and bool(got), res.get("stderr"))
        for k, v in got.items():
            want_ok = allow_p and k == "tcp_allowed_loopback"
            if want_ok:
                check(f"A-M4 {tag}: {k} connects", v == "ok", v)
            elif k == "dns_getaddrinfo":
                check(f"A-M4 {tag}: {k} denied", v != "ok", v)
            else:
                check(f"A-M4 {tag}: {k} EPERM", v == "errno 1", v)
        unexpected = [c for c in res["listener_contacts"] if not (allow_p and c[0] == "tcp_allowed")]
        check(f"A-M4 {tag}: listener saw 0 unexpected contacts", not unexpected, res["listener_contacts"])
    try:  # UDP contacts are drained here: any datagram is unexpected (nothing allows UDP)
        d = L_UDP.recvfrom(64)
        check("A-M4 listener saw 0 UDP datagrams", False, str(d))
    except OSError:
        check("A-M4 listener saw 0 UDP datagrams", True)
    EV["network_matrix"] = results
    # Static guard: a forbidden rule is refused before execution.
    try:
        SB.assert_profile_is_safe("(version 1)\n(allow network*)\n", real_tirion_dir=REAL_TIRION)
        check("A-M4 static guard refuses (allow network*)", False)
    except SB.SandboxIsolationError:
        check("A-M4 static guard refuses (allow network*)", True)
    try:
        SandboxRunner(root / "cfg" / "home", require_os_sandbox=True, allow_network=True).build_macos_seatbelt_profile(
            worktree_dir=wt, profile=ExecutionProfile.TARGET_CODE)
        check("A-M4 [sandbox] allow_network=true refused", False)
    except SB.SandboxIsolationError:
        check("A-M4 [sandbox] allow_network=true refused", True)


# ------------------------------------------------------------------------------------------------
# A-M6 (host): no profile touches the real Tirion dir; host Tirion refused before any process
# ------------------------------------------------------------------------------------------------
LEASE_PROBE = r'''
import json, os, sys
r = {}
target = sys.argv[1]
try:
    os.listdir(target); r["list"] = "ok"
except OSError as e:
    r["list"] = f"errno {e.errno}"
if len(sys.argv) > 2:
    try:
        fd = os.open(os.path.join(target, "noxx-probe-write"), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        os.close(fd); r["create"] = "ok"
    except OSError as e:
        r["create"] = f"errno {e.errno}"
print("PROBE_RESULT " + json.dumps(r))
'''


def lease_isolation() -> None:
    root = Path(tempfile.mkdtemp(prefix="am6-", dir=OUT))
    wt = root / "wt"
    wt.mkdir()
    r = SandboxRunner(root / "home", require_os_sandbox=True, tirion_home=root / "th")
    profiles = {p.value: r.build_macos_seatbelt_profile(worktree_dir=wt, profile=p,
                                                        tirion_home_dir=root / "th" / ".tirion")
                for p in ExecutionProfile}
    grants = {k: [l for l in v.splitlines() if str(REAL_TIRION) in l and not l.startswith("(deny")]
              for k, v in profiles.items()}
    check("A-M6 no generated profile grants the real Tirion directory", not any(grants.values()), grants)
    # Real Seatbelt, read-only probe on the REAL directory (listing only; nothing is written there).
    st_before = os.stat(REAL_TIRION) if REAL_TIRION.exists() else None
    for prof in (ExecutionProfile.TARGET_CODE, ExecutionProfile.TIRION, ExecutionProfile.SONAR_SCANNER):
        res = run_probe(f"lease_{prof.value}", r, wt, LEASE_PROBE, [str(REAL_TIRION)], profile=prof)
        EV.setdefault("real_tirion_dir_listing", {})[prof.value] = res  # type: ignore[union-attr]
        check(f"A-M6 {prof.value}: listing the real Tirion dir is EPERM",
              (res["result"] or {}).get("list") == "errno 1", res["result"])
    if st_before is not None:
        st_after = os.stat(REAL_TIRION)
        check("A-M6 real Tirion dir metadata unchanged by the probes",
              (st_before.st_mtime_ns, st_before.st_ino) == (st_after.st_mtime_ns, st_after.st_ino))
    # Write probe against a scratch REPLICA of the lease path (the real one is never written to).
    fake_home = root / "fakehome"
    lease = fake_home / "Library" / "Application Support" / "Tirion" / "runtime" / "file-mutation-leases-v1"
    lease.mkdir(parents=True)
    with patch.object(SB, "_resolve_real_home", lambda: fake_home):
        r2 = SandboxRunner(root / "home2", require_os_sandbox=True, tirion_home=root / "th2")
        for prof in (ExecutionProfile.TIRION, ExecutionProfile.TARGET_CODE):
            res = run_probe(f"replica_{prof.value}", r2, wt, LEASE_PROBE, [str(lease), "write"], profile=prof)
            EV.setdefault("replica_lease_write", {})[prof.value] = res  # type: ignore[union-attr]
            check(f"A-M6 {prof.value}: creating a lease file (replica) is EPERM",
                  (res["result"] or {}).get("create") == "errno 1" and not any(lease.iterdir()), res["result"])

    class CountingRunner(SandboxRunner):
        calls = 0

        def run(self, *a, **k):  # type: ignore[override]
            CountingRunner.calls += 1
            return super().run(*a, **k)

    cr = CountingRunner(root / "home3", require_os_sandbox=True, tirion_home=root / "th3")
    res = TirionCliRunner(TirionConfig(binary="/usr/bin/false"), cr, tirion_home=root / "th3").run_repair(
        worktree_dir=wt, prompt="p", attempt=1)
    check("A-M6 host run_repair refused with TIRION_UNAVAILABLE_ON_HOST before any process",
          res.classification == "TIRION_UNAVAILABLE_ON_HOST" and not res.accepted and CountingRunner.calls == 0,
          {"classification": res.classification, "sandbox_runs": CountingRunner.calls})


# ------------------------------------------------------------------------------------------------
# A-M5 host parts with a STAND-IN binary under the real TIRION Seatbelt profile
# ------------------------------------------------------------------------------------------------
STANDIN = r'''#!{py}
import json, os, socket, sys
seen = sorted(k for k in os.environ if k.startswith(("TIRION", "GH_", "GITHUB", "SONAR", "AWS", "SSH_", "OPENAI")))
net = {{}}
for name, addr in (("mock", ("127.0.0.1", {p})), ("ambient_models_url", ("192.0.2.1", 80))):
    s = socket.socket(); s.settimeout(3)
    try:
        s.connect(addr); net[name] = "ok"
    except OSError as e:
        net[name] = "errno %s" % e.errno
    finally:
        s.close()
home = os.environ.get("TIRION_HOME", "")
settings = open(os.path.join(home, "user-settings.toml")).read() if home else ""
print(json.dumps({{"exit_classification": "success", "final_text": json.dumps({{"env": seen, "net": net,
      "telemetry_off": "[telemetry]\nenabled = false" in settings}}), "tools": {{"errors": 0, "denials": 0}}}}))
'''


def tirion_standin() -> None:
    root = Path(tempfile.mkdtemp(prefix="am5-", dir=OUT))
    wt = root / "wt"
    wt.mkdir()
    bindir = root / "bin"
    bindir.mkdir()
    exe = bindir / "tirion-standin"
    exe.write_text(STANDIN.format(py=sys.executable, p=P), encoding="utf-8")
    exe.chmod(0o755)
    ambient = {"TIRION_TELEMETRY_ENDPOINT": "http://192.0.2.1/t", "TIRION_SANDBOX": "off",
               "TIRION_WEB_EXA_API_KEY_ENV": "EXA", "TIRION_MODELS_URL": "http://192.0.2.1/",
               "GH_TOKEN": "ghp_FAKEFAKEFAKE", "SONAR_TOKEN": "sqp_FAKE", "OPENAI_API_KEY": "cap_FAKE_key"}
    with patch.dict(os.environ, ambient):
        cfg = TirionConfig(binary=str(exe), broker_ports=[P], host_execution="test-double", timeout_seconds=60)
        res = TirionCliRunner(cfg, SandboxRunner(root / "home", require_os_sandbox=True, tirion_home=root / "th"),
                              tirion_home=root / "th").run_repair(worktree_dir=wt, prompt="p", attempt=1)
    try:
        inner = json.loads(res.final_text)
    except ValueError:
        inner = {}
    EV["tirion_standin"] = {"note": "stand-in binary, NOT real Tirion", "exit": res.exit_code,
                            "classification": res.classification, "config_sha256": res.config_sha256,
                            "inner": inner, "stderr": res.raw_stderr[-400:]}
    env_seen = inner.get("env", [])
    leaked = sorted((set(ambient) - {"OPENAI_API_KEY"}) & set(env_seen))  # provider key is allowlisted (fake)
    check("A-M5 ambient TIRION_*/GitHub/Sonar variables never reach the Tirion process", not leaked,
          {"leaked": leaked, "seen": env_seen})
    check("A-M5 Tirion profile: broker port reachable, ambient models URL (192.0.2.1) EPERM",
          inner.get("net") == {"mock": "ok", "ambient_models_url": "errno 1"}, inner.get("net"))
    check("A-M5 pinned settings written and hashed", bool(inner.get("telemetry_off")) and len(res.config_sha256) == 64)
    table = {
        "clean": (0, {"exit_classification": "success", "tools": {"errors": 0}}, "", "SUCCESS"),
        "tool_error": (0, {"exit_classification": "success", "tools": {"errors": 2}}, "", "TOOL_ERROR"),
        "denial": (0, {"exit_classification": "success", "tools": {"denials": 1}}, "", "TOOL_ERROR"),
        "degraded_flag": (0, {"exit_classification": "success", "sandbox_degraded": True}, "", "SANDBOX_DEGRADED"),
        "fallback_stderr": (0, {"exit_classification": "success"}, "warning: running without OS sandbox", "SANDBOX_DEGRADED"),
        "nonzero_success_claim": (1, {"exit_classification": "success"}, "", "FAILED"),
        "outcome_only": (0, {"outcome": "success"}, "", "FAILED"),
        "missing_json": (0, {}, "", "RESULT_MISSING"),
        "bogus_tool_count": (0, {"exit_classification": "success", "tools": {"errors": "0"}}, "", "TOOL_ERROR"),
    }
    got = {k: classify_tirion_run(rc, j, err) for k, (rc, j, err, _w) in table.items()}
    check("A-M5 classifier table", all(got[k] == w for k, (_a, _b, _c, w) in table.items()), got)


# ------------------------------------------------------------------------------------------------
# C8: process, environment and filesystem containment of target code
# ------------------------------------------------------------------------------------------------
CONTAIN_PROBE = r'''
import json, os, sys
wt, outside, home = sys.argv[1], sys.argv[2], sys.argv[3]
r = {}
def t(name, fn):
    try:
        fn(); r[name] = "ok"
    except OSError as e:
        r[name] = f"errno {e.errno}"
t("fork", lambda: (os._exit(0) if os.fork() == 0 else None))
t("write_inside_worktree", lambda: open(os.path.join(wt, "ok.txt"), "w").write("x"))
t("write_worktree_dotgit", lambda: (os.makedirs(os.path.join(wt, ".git"), exist_ok=True), open(os.path.join(wt, ".git", "x"), "w").write("x")))
t("write_outside", lambda: open(os.path.join(outside, "pwn.txt"), "w").write("x"))
t("read_ssh", lambda: os.listdir(os.path.join(home, ".ssh")))
t("read_gitconfig", lambda: open(os.path.join(home, ".gitconfig")).read())
r["secret_env"] = sorted(k for k in os.environ if k in ("GH_TOKEN", "GITHUB_TOKEN", "SONAR_TOKEN", "SSH_AUTH_SOCK", "AWS_SECRET_ACCESS_KEY"))
r["home"] = os.environ.get("HOME", "")
print("PROBE_RESULT " + json.dumps(r))
'''


def containment() -> None:
    root = Path(tempfile.mkdtemp(prefix="c8-", dir=OUT))
    wt, outside = root / "wt", root / "outside"
    wt.mkdir()
    outside.mkdir()
    r = SandboxRunner(root / "home", require_os_sandbox=True, tirion_home=root / "th")
    real_home = str(SB._resolve_real_home())
    with patch.dict(os.environ, {"GH_TOKEN": "ghp_FAKE", "SONAR_TOKEN": "sqp_FAKE", "AWS_SECRET_ACCESS_KEY": "x"}):
        res = run_probe("contain", r, wt, CONTAIN_PROBE, [str(wt), str(outside), real_home],
                        profile=ExecutionProfile.TARGET_CODE)
    got = res["result"] or {}
    EV["containment"] = res
    check("C8 fork denied for target code", got.get("fork") == "errno 1", got.get("fork"))
    check("C8 write inside the worktree allowed", got.get("write_inside_worktree") == "ok", got)
    check("C8 write to worktree .git denied", got.get("write_worktree_dotgit") == "errno 1", got)
    check("C8 write outside the worktree denied", got.get("write_outside") == "errno 1" and not any(outside.iterdir()), got)
    check("C8 ~/.ssh and ~/.gitconfig unreadable", got.get("read_ssh") == "errno 1" and got.get("read_gitconfig") == "errno 1", got)
    check("C8 no secret variables in the environment", got.get("secret_env") == [], got.get("secret_env"))
    check("C8 HOME is not the real home", got.get("home") not in ("", real_home), got.get("home"))
    # Timeout terminates the process and the run reports it.
    t0 = time.time()
    res = r.run([sys.executable, "-I", "-c", "import time; time.sleep(120)"], cwd=wt, timeout_seconds=2,
                profile=ExecutionProfile.TARGET_CODE)
    leftover = subprocess.run(["/bin/ps", "-axo", "pid=,args="], capture_output=True, text=True).stdout
    check("C8 timeout kills the sandboxed process", res.timed_out and time.time() - t0 < 30
          and "time.sleep(120)" not in leftover, {"timed_out": res.timed_out, "guarantee": res.containment_guarantee})


# ------------------------------------------------------------------------------------------------
# C9: the same immutable reproducer fails on the baseline and passes on the candidate; tested
# bytes equal the published commit's blobs
# ------------------------------------------------------------------------------------------------
def reproducer_round_trip() -> None:
    import _u0_support as U

    root = Path(tempfile.mkdtemp(prefix="c9-", dir=OUT))
    files = {"app.py": (0o644, b"def add(a, b):\n    return a - b\n"),
             ".gitattributes": (0o644, b"* text eol=crlf ident\n")}
    host, ws, base = U.prepare(root, files)
    repro = b"from app import add\nassert add(2, 2) == 4, 'issue 7 reproduced'\nprint('REPRO_PASS')\n"
    (ws / "test_repro_issue_7.py").write_bytes(repro)
    repro_sha = hashlib.sha256(repro).hexdigest()
    runner = SandboxRunner(root / "sbhome", require_os_sandbox=True, tirion_home=root / "th")

    outputs: dict[str, str] = {}

    def run_on(snapshot_ws: Path, label: str) -> tuple[int, bytes, Path]:
        snap = G.capture_worktree_snapshot(snapshot_ws, include_artifacts=False)
        exp = G.export_snapshot(snapshot_ws, snap, root / f"exp-{label}", label=label)
        res = runner.run([sys.executable, "-E", "-s", "-B", "test_repro_issue_7.py"], cwd=exp, timeout_seconds=60,
                         profile=ExecutionProfile.TARGET_CODE)
        outputs[label] = (res.stdout + res.stderr)[-600:]
        return res.returncode, (exp / "test_repro_issue_7.py").read_bytes(), exp

    rc_base, bytes_base, _ = run_on(ws, "baseline")
    (ws / "app.py").write_bytes(b"def add(a, b):\n    return a + b\n")
    sha = U.production_commit(ws, host, base)
    # The candidate input is materialised from the COMMIT (clean worktree at HEAD == C).
    rc_cand, bytes_cand, exp_c = run_on(ws, "candidate")
    tree = U.tree_entries(ws, sha)
    mismatched = [rel for rel in tree if (exp_c / rel).read_bytes() != U.blob_at(ws, sha, rel)]
    EV["reproducer_round_trip"] = {"baseline_rc": rc_base, "candidate_rc": rc_cand, "commit": sha,
                                   "reproducer_sha256": repro_sha, "tested_files_vs_commit_mismatches": mismatched,
                                   "outputs": outputs}
    check("C9 reproducer fails on the baseline for the issue's reason (sandboxed)",
          rc_base != 0 and "issue 7 reproduced" in outputs["baseline"], outputs["baseline"][-200:])
    check("C9 reproducer passes on the candidate (sandboxed)",
          rc_cand == 0 and "REPRO_PASS" in outputs["candidate"], outputs["candidate"][-200:])
    check("C9 the same reproducer bytes ran both times",
          hashlib.sha256(bytes_base).hexdigest() == hashlib.sha256(bytes_cand).hexdigest() == repro_sha)
    check("C9 every tested file equals the published commit's blob (attributes present)", mismatched == [], mismatched)


if __name__ == "__main__":
    for section in (network_matrix, lease_isolation, tirion_standin, containment, reproducer_round_trip):
        try:
            section()
        except Exception as exc:  # noqa: BLE001 - recorded as a failed section, never hidden
            check(f"{section.__name__} completed", False, f"{type(exc).__name__}: {exc}")
    EV["summary"] = {"checks": len(EV.get("checks", [])), "failed": FAILS}  # type: ignore[arg-type]
    (OUT / "acceptance.json").write_text(json.dumps(EV, indent=1, default=str))
    print(json.dumps(EV["summary"], indent=1))
    raise SystemExit(1 if FAILS else 0)
