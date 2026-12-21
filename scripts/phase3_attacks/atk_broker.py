import sys, time, resource, json, threading, os
sys.path.insert(0, str(__import__("pathlib").Path(__file__).resolve().parents[2] / "src"))  # repo src, from this file
from pathlib import Path
from noxx.vm import VmSupervisor, GuestJob, GuestStep, VmError
mode = sys.argv[1]
import hashlib
img = json.load(open(Path(sys.argv[2]) / "images/guest-v2/image.json"))
try:
    VmSupervisor(Path(sys.argv[2]), image="guest-v2").check_available(); print("REPO PINS ACCEPTED HOSTILE IMAGE")
except Exception as e:
    print("repo pins refuse hostile image:", str(e)[:90])
sup = VmSupervisor(Path(sys.argv[2]), image="guest-v2", pins={"kernel_sha256": img["kernel_sha256"], "initramfs_sha256": img["initramfs_sha256"],
      "launcher_sha256": hashlib.sha256(open(Path(sys.argv[2]) / "bin/noxx-vmctl", "rb").read()).hexdigest()})
t = time.monotonic(); out = {"mode": mode}
try:
    rec = sup.run(GuestJob({"mode": (0o644, mode.encode())}, [GuestStep("repro", ["true"])]), max_seconds=float(sys.argv[3]), ready_timeout=30)
    out.update(outcome="SUCCESS_RETURNED", results=[(r.name, r.rc, len(r.stdout)) for r in rec.results][:6], n=len(rec.results))
except VmError as e:
    out.update(outcome="VmError", error=str(e)[:160])
except Exception as e:
    out.update(outcome="OTHER_EXC", error=f"{type(e).__name__}: {e}"[:160])
out["seconds"] = round(time.monotonic() - t, 1)
out["maxrss_MiB"] = round(resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 2**20)
out["leftover_runs"] = os.listdir(sup.runs); out["leftover_ledger"] = os.listdir(sup.ledger)
print(json.dumps(out))
