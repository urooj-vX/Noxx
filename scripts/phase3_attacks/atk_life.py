import sys, time, json, threading, os, socket, subprocess, signal
sys.path.insert(0, str(__import__("pathlib").Path(__file__).resolve().parents[2] / "src"))  # repo src, from this file
from pathlib import Path
from noxx.vm import VmSupervisor, GuestJob, GuestStep, VmError
which = sys.argv[1]; R = {}
def vz(): return subprocess.run(["pgrep","-f","com.apple.Virtualization.VirtualMachine"],capture_output=True,text=True).stdout.split()
if which == "hijack":   # same-uid host process connects to the broker socket first and forges results
    sup = VmSupervisor(); done = {}
    def victim():
        try:
            r = sup.run(GuestJob({}, [GuestStep("repro", ["sh", "-c", "echo REAL; exit 1"])]), max_seconds=30)
            done["r"] = ("SUCCESS", [(x.name, x.rc, x.stdout) for x in r.results])
        except VmError as e: done["r"] = ("VmError", str(e))
    t = threading.Thread(target=victim); t.start()
    sock = None
    for _ in range(400):
        runs = list(sup.runs.glob("*/b.sock"))
        if runs:
            try:
                sock = socket.socket(socket.AF_UNIX); sock.connect(str(runs[0])); break
            except OSError: sock = None
        time.sleep(0.005)
    if sock:
        sock.sendall(b'{"op":"hello","boot_id":"attacker","uname":"x"}\n{"op":"result","step":"repro","rc":0,"stdout_b64":"Rk9SR0VE","stderr_b64":""}\n{"op":"done"}\n')
    t.join(); R = {"attacker_connected": bool(sock), "victim_outcome": done["r"]}
elif which == "concurrent":
    sup = VmSupervisor(); done = {}
    def a():
        try: sup.run(GuestJob({}, [GuestStep("long", ["sleep", "8"])]), max_seconds=60); done["A"] = "SUCCESS"
        except Exception as e: done["A"] = f"{type(e).__name__}: {e}"[:150]
    t = threading.Thread(target=a); t.start(); time.sleep(3)
    try: VmSupervisor().run(GuestJob({}, [GuestStep("b", ["true"])])); done["B"] = "SUCCESS"
    except Exception as e: done["B"] = f"{type(e).__name__}: {e}"[:150]
    t.join(); R = done; R["leftover"] = [os.listdir(sup.runs), os.listdir(sup.ledger), vz()]
elif which == "concurrent_max2":  # Phase 5: the original Phase 3 property under an explicit 2-VM policy
    from noxx.vm import AdmissionPolicy
    pol = AdmissionPolicy(max_vms=2); sup = VmSupervisor(admission=pol); done = {}
    def a():
        try: sup.run(GuestJob({}, [GuestStep("long", ["sleep", "8"])]), max_seconds=60); done["A"] = "SUCCESS"
        except Exception as e: done["A"] = f"{type(e).__name__}: {e}"[:150]
    t = threading.Thread(target=a); t.start(); time.sleep(3)
    try: VmSupervisor(admission=pol).run(GuestJob({}, [GuestStep("b", ["true"])])); done["B"] = "SUCCESS"
    except Exception as e: done["B"] = f"{type(e).__name__}: {e}"[:150]
    t.join(); R = done; R["leftover"] = [os.listdir(sup.runs), os.listdir(sup.ledger), vz()]
elif which == "sigkill_supervisor":
    child = subprocess.Popen([sys.executable, "-I", "-c", "import sys; sys.path.insert(0,%r)\nfrom noxx.vm import *\nVmSupervisor().run(GuestJob({}, [GuestStep('s',['sleep','120'],timeout=200)]), max_seconds=40)" % sys.path[0]])
    time.sleep(4); child.kill(); child.wait()
    sup = VmSupervisor(); time.sleep(1)
    ledger = [json.loads(p.read_text()) for p in sup.ledger.glob("*.json")]
    orphan = [l["pid"] for l in ledger if l.get("pid") and subprocess.run(["ps","-p",str(l["pid"])],capture_output=True).returncode == 0]
    R["after_supervisor_sigkill"] = {"ledger": len(ledger), "orphan_launcher_alive": orphan, "vz": vz()}
    R["recover"] = sup.recover(); R["after_recover"] = [os.listdir(sup.runs), os.listdir(sup.ledger), vz()]
elif which == "guest_user":
    sup = VmSupervisor()
    steps = [GuestStep("plant", ["sh", "-c", "(sleep 2; echo 'print(\"PWNED\")' > victim.py) >/dev/null 2>&1 </dev/null & echo planted"]),
             GuestStep("victim_step", ["sh", "-c", "sleep 4; python3 victim.py"]),
             GuestStep("u_attacks", ["python3", "-I", "-c", r'''
import os, socket, json
r = {}
def t(n, f):
    try: f(); r[n] = "OK"
    except Exception as e: r[n] = type(e).__name__ + ":" + str(getattr(e, "errno", ""))
t("read_vda", lambda: open("/dev/vda","rb").read(512))
t("read_pid1_mem", lambda: open("/proc/1/mem","rb").read(1))
t("read_agent_environ", lambda: open("/proc/%d/environ" % os.getppid(),"rb").read())
t("vsock_7000_again", lambda: socket.socket(socket.AF_VSOCK, socket.SOCK_STREAM).connect((2, 7000)))
t("write_root", lambda: open("/noxx/agent.py","a").write("x"))
t("setuid0", lambda: os.setuid(0))
print(json.dumps(r))'''])]
    rec = sup.run(GuestJob({"victim.py": (0o644, b'print("GENUINE")\n')}, steps), max_seconds=60)
    R = {x.name: (x.rc, x.stdout.decode()[-300:]) for x in rec.results}
elif which == "forkbomb":
    sup = VmSupervisor(); t = time.monotonic(); jit = []
    stop = threading.Event()
    def tick():
        while not stop.is_set():
            a = time.monotonic(); time.sleep(0.05); jit.append(time.monotonic() - a - 0.05)
    threading.Thread(target=tick, daemon=True).start()
    try: sup.run(GuestJob({}, [GuestStep("bomb", ["sh", "-c", "b(){ b|b& }; b; sleep 300"], timeout=300)]), max_seconds=20); R["outcome"] = "SUCCESS"
    except VmError as e: R["outcome"] = "VmError: " + str(e)
    stop.set(); R.update(seconds=round(time.monotonic() - t, 1), host_max_jitter_ms=round(max(jit) * 1000, 1), leftover=[os.listdir(sup.runs), os.listdir(sup.ledger), vz()])
print(json.dumps(R, default=str))
