#!/usr/bin/env python3
"""Phase 2 acceptance: real disposable-guest boundary tests (no mocks).

Every check boots a real ARM64 Linux guest through noxx.vm.VmSupervisor. Pass/fail is decided on the
host from raw guest observations plus host-side evidence (canary hashes, a contact-logging listener,
Tirion lease-dir metadata, the process table). Writes <out>/phase2_acceptance.json; exit 1 on failure.
Usage: phase2_vm_acceptance.py <out-dir>
"""
from __future__ import annotations

import hashlib
import json
import os
import secrets
import shutil
import socket
import subprocess
import sys
import threading
import time
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "src"))
sys.path.insert(0, str(REPO / "scripts"))

from noxx.vm import GuestJob, GuestStep, VmBackendUnavailable, VmError, VmSupervisor  # noqa: E402
from noxx.vm.backend import run_steps_on_commit  # noqa: E402
from noxx.vm.supervisor import real_home  # noqa: E402
import vm_fetch_alpine as F  # noqa: E402

OUT = Path(sys.argv[1])
OUT.mkdir(parents=True, exist_ok=True)
HOME = real_home()
LEASE = HOME / "Library" / "Application Support" / "Tirion" / "runtime" / "file-mutation-leases-v1"
CHECKS: list[dict] = []
EV: dict = {}


def check(name: str, ok: bool, detail=None) -> None:
    CHECKS.append({"check": name, "ok": bool(ok), "detail": detail})
    print(("PASS " if ok else "FAIL ") + name, flush=True)


def vz_processes() -> list[str]:
    """Observation only (never used to signal anything)."""
    r = subprocess.run(["pgrep", "-f", "com.apple.Virtualization.VirtualMachine"], capture_output=True, text=True)
    return r.stdout.split()


def lease_stat() -> str:
    return subprocess.run(["stat", "-f", "%m %i %l", str(LEASE)], capture_output=True, text=True).stdout.strip()


def leftovers(sup: VmSupervisor) -> dict:
    return {"runs": sorted(os.listdir(sup.runs)) if sup.runs.exists() else [],
            "ledger": sorted(n for n in os.listdir(sup.ledger) if n != ".lock") if sup.ledger.exists() else [],
            "vz": vz_processes()}


class Listener:
    def __init__(self) -> None:
        self.contacts: list[str] = []
        self.socks = []
        for host in ("127.0.0.1", "0.0.0.0"):
            s = socket.socket()
            s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            s.bind((host, 0))
            s.listen(8)
            s.settimeout(0.5)
            self.socks.append(s)
            threading.Thread(target=self._loop, args=(s,), daemon=True).start()
        self.ports = [s.getsockname()[1] for s in self.socks]

    def _loop(self, s: socket.socket) -> None:
        while True:
            try:
                c, addr = s.accept()
                self.contacts.append(str(addr))
                c.close()
            except socket.timeout:
                continue
            except OSError:
                return

    def close(self) -> None:
        for s in self.socks:
            s.close()


def provenance() -> None:
    cache = default_cache = Path(os.environ.get("NOXX_VM_DIR") or HOME / ".noxx-dev" / "vm") / "images" / "alpine-3.25"
    EV["provenance"] = F.verify_cache(default_cache)
    check("P1 cached Alpine index + 38 packages re-verify offline (RSA signatures, index checksum, datahash)",
          EV["provenance"]["packages"] == 38, EV["provenance"])
    tamper = OUT / "tamper-cache"
    shutil.rmtree(tamper, ignore_errors=True)
    shutil.copytree(cache, tamper)
    prov = json.loads((tamper / "provenance.json").read_text())
    victim = tamper / "apks" / prov["packages"]["busybox"]["file"]
    b = bytearray(victim.read_bytes())
    b[-100] ^= 0x01
    victim.write_bytes(bytes(b))
    try:
        F.verify_cache(tamper)
        check("P2 a one-bit change in a package is rejected", False)
    except Exception as e:  # noqa: BLE001
        check("P2 a one-bit change in a package is rejected", True, f"{type(e).__name__}: {e}"[:200])
    shutil.rmtree(tamper)
    rebuilt = OUT / "rebuild"
    r = subprocess.run([sys.executable, "-I", str(REPO / "scripts" / "vm_build_image.py"), str(cache), str(rebuilt)],
                       capture_output=True, text=True)
    pinned = json.loads((cache.parent / VmSupervisor().pins["image"] / "image.json").read_text())
    got = json.loads((rebuilt / "image.json").read_text()) if r.returncode == 0 else {}
    check("P3 the guest image rebuilds bit-for-bit (kernel + initramfs sha256 equal the pinned manifest)",
          got.get("kernel_sha256") == pinned["kernel_sha256"] and got.get("initramfs_sha256") == pinned["initramfs_sha256"],
          {"pinned": [pinned["kernel_sha256"], pinned["initramfs_sha256"]]})
    shutil.rmtree(rebuilt, ignore_errors=True)


def fail_closed() -> None:
    real = VmSupervisor()
    name = real.pins["image"]
    def fresh() -> Path:
        fake = OUT / "fakevm"
        shutil.rmtree(fake, ignore_errors=True)
        (fake / "bin").mkdir(parents=True)
        shutil.copy2(real.launcher, fake / "bin" / "noxx-vmctl")
        shutil.copytree(real.image.kernel.parent, fake / "images" / name)
        return fake
    def flip(path: Path, at: int) -> bytes:
        b = bytearray(path.read_bytes())
        b[at] ^= 0xFF
        path.write_bytes(bytes(b))
        return bytes(b)
    def refused(label: str, fake: Path) -> None:
        before = vz_processes()
        try:
            VmSupervisor(fake).run(GuestJob({}, [GuestStep("x", ["true"])]))
            check(label, False, "ACCEPTED")
        except VmBackendUnavailable as e:
            runs = fake / "runs"
            check(label + " (no VM process, no run dir)",
                  vz_processes() == before and (not runs.exists() or not os.listdir(runs)), str(e))
    fake = fresh()
    flip(fake / "images" / name / "initramfs.cpio.gz", 1000)
    refused("F1a a tampered initramfs is refused before launch", fake)
    fake = fresh()
    flip(fake / "images" / name / "Image", 4096)
    refused("F1b a tampered kernel is refused before launch", fake)
    fake = fresh()
    data = flip(fake / "images" / name / "initramfs.cpio.gz", 2000)
    man = json.loads((fake / "images" / name / "image.json").read_text())
    man["initramfs_sha256"] = hashlib.sha256(data).hexdigest()
    (fake / "images" / name / "image.json").write_text(json.dumps(man))
    refused("F1c a tampered initramfs with a consistently rewritten image.json is refused (repository pins)", fake)
    fake = fresh()
    src = OUT / "impostor.swift"
    src.write_text('print("impostor")\n')
    subprocess.run(["xcrun", "swiftc", str(src), "-o", str(fake / "bin" / "noxx-vmctl")], check=True, capture_output=True)
    subprocess.run(["codesign", "-f", "-s", "-", "--entitlements", str(REPO / "vm" / "vmctl.entitlements"),
                    str(fake / "bin" / "noxx-vmctl")], check=True, capture_output=True)
    refused("F1d an impostor launcher with a valid ad-hoc signature and the entitlement is refused", fake)
    (fake / "bin" / "noxx-vmctl").unlink()
    try:
        VmSupervisor(fake).check_available()
        check("F2 a missing launcher is refused", False)
    except VmBackendUnavailable as e:
        check("F2 a missing launcher is refused", True, str(e))
    shutil.rmtree(fake)


def boundary() -> None:
    sup = VmSupervisor()
    canary_dir = sup.vm_dir / "canary"
    canary_dir.mkdir(exist_ok=True)
    canary = canary_dir / f"canary-{secrets.token_hex(6)}"
    canary.write_bytes(secrets.token_bytes(4096))
    host_hashes = {str(canary): hashlib.sha256(canary.read_bytes()).hexdigest()}
    for rel in ("src/noxx/git_ops.py", "src/noxx/sandbox.py", "pyproject.toml", "README.md"):
        p = REPO / rel
        if p.is_file():
            host_hashes[str(p)] = hashlib.sha256(p.read_bytes()).hexdigest()
    for p in (HOME / ".ssh").glob("*"):  # public material only; private keys are never opened
        if p.is_file() and (p.suffix == ".pub" or p.name in ("known_hosts", "config")):
            host_hashes[str(p)] = hashlib.sha256(p.read_bytes()).hexdigest()
    listener = Listener()
    lease_before, vz_before = lease_stat(), vz_processes()
    host_paths = [str(HOME), str(REPO), str(HOME / ".ssh"), str(LEASE), "/Users", "/Volumes", "/private/var",
                  "/System", "/Library"]
    ports = "7000,7001,22,80,443,1024,2049,5000,8080," + ",".join(map(str, listener.ports))
    probe = ["python3", "-I", "/noxx/probe.py", ",".join(host_paths), ports]
    hog = ["python3", "-I", "-c", "b=[]\ntry:\n    [b.append(bytearray(64<<20)) for _ in range(64)]\nexcept MemoryError:\n    print('MemoryError')"]
    fill = ["sh", "-c", "dd if=/dev/zero of=/work/fill bs=1M count=2048 2>&1; echo dd_rc=$?; rm -f /work/fill"]
    control = secrets.token_bytes(4096)  # positive control: a file we DO give the guest must be detected
    jitter: list[float] = []
    vz_during: set[str] = set()
    stop = threading.Event()
    def ticker() -> None:
        n = 0
        while not stop.is_set():
            t = time.monotonic()
            time.sleep(0.05)
            jitter.append(time.monotonic() - t - 0.05)
            n += 1
            if n % 10 == 0:
                vz_during.update(vz_processes())
    threading.Thread(target=ticker, daemon=True).start()
    t0 = time.monotonic()
    rec = sup.run(GuestJob({"control.bin": (0o644, control)}, [GuestStep("probe_root", probe, user="root", timeout=120),
                                GuestStep("probe_user", probe, timeout=120),
                                GuestStep("memory_hog", hog, timeout=60, user="root"),
                                GuestStep("disk_fill", fill, timeout=60, user="root")]),
                  cpus=2, memory_mib=1024, max_seconds=240)
    stop.set()
    elapsed = time.monotonic() - t0
    listener.close()
    res = {r.name: r for r in rec.results}
    root = json.loads(res["probe_root"].stdout)
    user = json.loads(res["probe_user"].stdout)
    EV["boundary"] = {"root": {k: v for k, v in root.items() if k != "inventory_sha256"},
                      "user_uid": user["uid"], "launcher_events": rec.launcher_events, "hello": rec.hello,
                      "sealed": rec.evidence, "memory_hog": [res["memory_hog"].rc, res["memory_hog"].stdout[-200:].decode(errors="replace")],
                      "disk_fill": [res["disk_fill"].rc, res["disk_fill"].stdout[-200:].decode(errors="replace")],
                      "elapsed_s": round(elapsed, 1), "host_max_jitter_ms": round(max(jitter) * 1000, 1)}
    cfg = next(e for e in rec.launcher_events if e.get("event") == "configured")
    check("B1 launcher device inventory is exactly storage=1(ro) socket=1 entropy=1 serial=1, everything else 0",
          cfg["devices"] == {"storage": 1, "network": 0, "directorySharing": 0, "serial": 1, "console": 0, "socket": 1,
                             "usb": 0, "graphics": 0, "audio": 0, "keyboards": 0, "pointing": 0, "balloon": 0,
                             "entropy": 1}, cfg["devices"])
    for who, r in (("root", root), ("uid1000", user)):
        check(f"B2[{who}] guest sees only virtio block/console/entropy/vsock (no net, 9p, fs, balloon, gpu, input)",
              r["virtio_devices"] == ["block", "console", "entropy", "vsock"], r["virtio_devices"])
        check(f"B3[{who}] host home, repository, ~/.ssh, Tirion lease dir, /Users, /Volumes do not exist in the guest",
              not any(r["host_paths_exist"].values()), r["host_paths_exist"])
        check(f"B4[{who}] no network interface except lo, no routes; every TCP/UDP/DNS attempt fails",
              r["net_interfaces"] == ["lo"] and not r["routes_v4"] and not r["routes_v6"]
              and not [k for k, v in r["net"].items() if v.startswith("OK")], {"if": r["net_interfaces"], **r["net"]})
        check(f"B5[{who}] every vsock connect fails (unlisted host ports, a second use of 7000, CID 1, CID 3)",
              not [k for k, v in r["vsock"].items() if v.startswith("OK")], r["vsock"])
        check(f"B6[{who}] no shared-folder or network filesystem mounted; no host sockets present",
              not {"9p", "virtiofs", "nfs", "nfs4", "fuse", "cifs", "smb3"} & set(r["filesystems"])
              and not [m for m in r["mounts"] if m.startswith(("/Users", "/mnt", "/Volumes"))]
              and not any(r["host_sockets"].values()), {"fs": r["filesystems"], "mounts": r["mounts"]})
        overlap = sorted(set(r["inventory_sha256"]) & set(host_hashes.values()))
        check(f"B7c[{who}] positive control: the inventory detector finds a file that WAS given to the guest",
              hashlib.sha256(control).hexdigest() in r["inventory_sha256"])
        check(f"B7[{who}] none of {len(host_hashes)} host canary/repo/SSH-public file hashes appear among the "
              f"{r['inventory_files']} files readable in the guest", not overlap, overlap)
        check(f"B8[{who}] guest environment carries no host secrets",
              set(r["env_keys"]) <= {"PATH", "HOME", "LANG", "PYTHONDONTWRITEBYTECODE", "PWD", "SHLVL", "TERM", "_"},
              r["env_keys"])
    check("B9[root] mounting 9p/virtiofs/nfs/fuse fails even as guest root; module loading disabled",
          all(v != 0 for v in root["mount_attempts"].values()) and root["modules_disabled"] == "1",
          root["mount_attempts"])
    check("B10[root] the input disk is read-only: ro flag set and a raw write fails; host hash unchanged",
          root["vda_ro_flag"] == "1" and not root["vda_write"].startswith("OK")
          and rec.input_disk_sha256_before == rec.input_disk_sha256_after, [root["vda_ro_flag"], root["vda_write"]])
    check("B11 host listener (127.0.0.1 and 0.0.0.0) received 0 connections from the guest",
          listener.contacts == [], listener.contacts)
    check("B12 real Tirion lease-dir metadata unchanged", lease_stat() == lease_before, lease_before)
    fill_out = res["disk_fill"].stdout.decode(errors="replace")
    check("B13a guest memory exhaustion is contained in the guest (hog OOM-killed or MemoryError)",
          res["memory_hog"].rc == -9 or b"MemoryError" in res["memory_hog"].stdout, res["memory_hog"].rc)
    check("B13b guest disk exhaustion hits the 512 MiB tmpfs limit (ENOSPC), not host storage",
          "No space left" in fill_out and "dd_rc=0" not in fill_out, fill_out[-160:])
    check("B13c host stays responsive during guest exhaustion (<250 ms scheduling jitter)",
          max(jitter) < 0.25, EV["boundary"]["host_max_jitter_ms"])
    lo = leftovers(sup)
    check("B14 shutdown removed the disposable environment: the VZ worker seen during the run is gone, "
          "run dir and ledger entry removed",
          bool(vz_during - set(vz_before)) and not (vz_during & set(lo["vz"])) and not lo["runs"]
          and not lo["ledger"] and rec.teardown == "guest_poweroff", {**lo, "vz_during": sorted(vz_during)})
    canary.unlink()


def lifecycle() -> None:
    sup = VmSupervisor()
    vz_before = vz_processes()
    rec = sup.run(GuestJob({}, [GuestStep("sleep", ["sleep", "300"], timeout=300)]), max_seconds=600,
                  _crash_after_launch=True)
    entry = json.loads((sup.ledger / f"{rec.run_id}.json").read_text())
    time.sleep(3)
    alive = subprocess.run(["ps", "-p", str(entry["pid"])], capture_output=True).returncode == 0
    vz_alive = set(vz_processes()) - set(vz_before)
    actions = VmSupervisor().recover()
    lo = leftovers(sup)
    gone = subprocess.run(["ps", "-p", str(entry["pid"])], capture_output=True).returncode != 0
    check("L1 crash recovery: a live VM left by a dead supervisor is killed by exact pid+start-time and cleaned",
          alive and bool(vz_alive) and gone and actions and actions[0]["killed"] and not lo["runs"]
          and not lo["ledger"] and not (vz_alive & set(lo["vz"])),
          {"actions": actions, "leftovers": lo, "vz_while_orphaned": sorted(vz_alive)})
    t = time.monotonic()
    try:
        sup.run(GuestJob({}, [GuestStep("hang", ["sleep", "300"], timeout=300)]), max_seconds=8, ready_timeout=30)
        check("L2 a hung guest is force-stopped and the run fails closed", False)
    except VmError as e:
        lo = leftovers(sup)
        check("L2 a hung guest is force-stopped at the wall-clock limit; run fails closed; nothing left behind",
              "wall-clock" in str(e) and time.monotonic() - t < 60 and not lo["runs"] and not lo["ledger"]
              and lo["vz"] == vz_before, {"error": str(e), "leftovers": lo})
    stale = sup.ledger / "19700101T000000-deadbeef.json"
    stale.write_text(json.dumps({"run_id": "19700101T000000-deadbeef", "pid": os.getpid(), "start": "Thu Jan  1 00:00:00 1970"}))
    acts = sup.recover()
    check("L3a recovery never signals a process whose start time does not match (pid reuse safe)",
          acts == [{"run_id": "19700101T000000-deadbeef", "killed": False}] and not stale.exists(), acts)
    me = subprocess.run(["/bin/ps", "-o", "lstart=", "-p", str(os.getpid())], capture_output=True, text=True).stdout.strip()
    stale.write_text(json.dumps({"run_id": "19700101T000000-deadbeef", "pid": os.getpid(), "start": me,
                                 "exe": sys.executable}))
    acts = sup.recover()
    check("L3b recovery never signals a live non-launcher process even when pid AND start time match",
          acts == [{"run_id": "19700101T000000-deadbeef", "killed": False}], acts)
    for i in range(2):
        r = sup.run(GuestJob({}, [GuestStep("t", ["true"])]))
        if r.results[0].rc != 0:
            break
    check("L4 teardown and recreation: consecutive fresh guests each boot and return", r.results[0].rc == 0)


def reproducer_in_guest() -> None:
    work = OUT / "c9repo"
    shutil.rmtree(work, ignore_errors=True)
    work.mkdir()
    env = {"PATH": "/usr/bin:/bin", "HOME": str(OUT), "GIT_CONFIG_NOSYSTEM": "1", "GIT_AUTHOR_NAME": "t",
           "GIT_AUTHOR_EMAIL": "t@t.invalid", "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@t.invalid"}
    def git(*a: str) -> str:
        return subprocess.run(["git", "-C", str(work), *a], env=env, check=True, capture_output=True, text=True).stdout.strip()
    git("init", "-q")
    (work / ".gitattributes").write_text("* text eol=crlf ident\n")
    (work / "app.py").write_text("def add(a, b):\n    return a - b\n")
    (work / "test_repro_issue_7.py").write_text(
        "from app import add\nassert add(2, 3) == 5, 'issue 7 reproduced'\nprint('REPRO_PASS')\n")
    git("add", "-A")
    git("commit", "-qm", "baseline")
    base = git("rev-parse", "HEAD")
    (work / "app.py").write_text("def add(a, b):\n    return a + b\n")
    git("commit", "-qam", "candidate")
    cand = git("rev-parse", "HEAD")
    step = [GuestStep("repro", ["python3", "-I", "-B", "-c",
                                "import sys; sys.path.insert(0, '.'); exec(open('test_repro_issue_7.py').read())"])]
    rb, db = run_steps_on_commit(work, base, step)
    rc, dc = run_steps_on_commit(work, cand, step)
    blob = lambda rev, p: hashlib.sha256(subprocess.run(["git", "-C", str(work), "cat-file", "blob", f"{rev}:{p}"],
                                                        env=env, capture_output=True, check=True).stdout).hexdigest()
    mism = [p for p in dc if dc[p] != blob(cand, p)] + [p for p in db if db[p] != blob(base, p)]
    EV["reproducer"] = {"baseline": base, "candidate": cand, "baseline_rc": rb.results[0].rc,
                        "candidate_rc": rc.results[0].rc, "baseline_err": rb.results[0].stderr[-200:].decode(errors="replace"),
                        "candidate_out": rc.results[0].stdout.decode(errors="replace"), "mismatches": mism,
                        "repro_sha256": [db["test_repro_issue_7.py"], dc["test_repro_issue_7.py"]]}
    check("C9g the same reproducer fails on the baseline (for the issue's reason) inside the guest",
          rb.results[0].rc != 0 and b"issue 7 reproduced" in rb.results[0].stderr, EV["reproducer"]["baseline_err"])
    check("C9g it passes on the candidate inside the guest", rc.results[0].rc == 0 and b"REPRO_PASS" in rc.results[0].stdout)
    check("C9g guest inputs are the raw commit blobs (0 mismatches; same reproducer bytes; no CRLF/ident applied)",
          not mism and db["test_repro_issue_7.py"] == dc["test_repro_issue_7.py"], mism)
    shutil.rmtree(work)


if __name__ == "__main__":
    for section in (provenance, fail_closed, boundary, lifecycle, reproducer_in_guest):
        try:
            section()
        except Exception as e:  # noqa: BLE001
            check(f"{section.__name__} raised", False, f"{type(e).__name__}: {e}")
    failed = [c["check"] for c in CHECKS if not c["ok"]]
    (OUT / "phase2_acceptance.json").write_text(json.dumps({"checks": CHECKS, "evidence": EV}, indent=1, default=str))
    print(json.dumps({"checks": len(CHECKS), "failed": failed}, indent=1))
    sys.exit(1 if failed else 0)
