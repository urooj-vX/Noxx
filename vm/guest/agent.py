"""Noxx guest agent (runs as guest PID 1's child, inside the disposable VM).

1. Connects to the host broker over vsock (host CID 2, port from /proc/cmdline `noxx.port=`).
2. Reads the job (a tar stream) from the read-only input disk /dev/vda into /work/in.
3. Runs each job step *inside the guest* and streams every result to the host as one framed message.
4. Returns; init powers the VM off.

Messages are newline-delimited JSON. The agent can only *send* the broker ops `hello`, `result`, `done`
and `error`; the broker never sends commands to run, and nothing here runs anything on the host.
"""
import base64
import hashlib
import json
import os
import shutil
import signal
import socket
import subprocess
import tarfile
import time

CAP = 4 * 1024 * 1024


def cmdline_value(key, default):
    for tok in open("/proc/cmdline").read().split():
        if tok.startswith(key + "="):
            return tok.split("=", 1)[1]
    return default


def send(sock, obj):
    sock.sendall(json.dumps(obj, sort_keys=True).encode() + b"\n")


def demote(uid):
    def _f():
        os.setgroups([])
        os.setgid(uid)
        os.setuid(uid)
    return _f


def extract(dest):
    os.makedirs(dest)
    with tarfile.open("/dev/vda", mode="r|") as tf:
        tf.extractall(dest, filter="data")
    return {"job.json": open(os.path.join(dest, "job.json"), "rb").read()}


def kill_user(uid):
    """SIGKILL every process of `uid` (kill(-1) from a child demoted to that uid), until none remain."""
    for _ in range(50):
        pid = os.fork()
        if pid == 0:
            try:
                os.setgroups([])
                os.setgid(uid)
                os.setuid(uid)
                os.kill(-1, signal.SIGKILL)
            except OSError:
                pass
            os._exit(0)
        os.waitpid(pid, 0)
        alive = []
        for d in os.listdir("/proc"):
            try:
                if d.isdigit() and os.stat(f"/proc/{d}").st_uid == uid:
                    alive.append(d)
            except OSError:
                pass
        if not alive:
            wipe_tmp()
            return
        time.sleep(0.05)
    raise RuntimeError("could not stop all processes of the step user")


def wipe_tmp():
    """/tmp is the only other location uid 1000 can write; empty it between steps."""
    for n in os.listdir("/tmp"):
        p = os.path.join("/tmp", n)
        if os.path.isdir(p) and not os.path.islink(p):
            shutil.rmtree(p, ignore_errors=True)
        else:
            os.unlink(p)


def main():
    port = int(cmdline_value("noxx.port", "7000"))
    sock = socket.socket(socket.AF_VSOCK, socket.SOCK_STREAM)
    sock.settimeout(30)
    sock.connect((socket.VMADDR_CID_HOST, port))
    boot_id = open("/proc/sys/kernel/random/boot_id").read().strip()
    send(sock, {"op": "hello", "boot_id": boot_id, "uname": os.uname().release})
    try:
        steps = json.loads(extract("/work/spec")["job.json"])["steps"]
        shutil.rmtree("/work/spec")
        for i, step in enumerate(steps):
            # Every step gets a FRESH copy of the inputs and no surviving uid-1000 process from earlier steps.
            kill_user(1000)
            wd = f"/work/s{i}"
            extract(wd)
            os.remove(os.path.join(wd, "job.json"))
            for root, dirs, files in os.walk(wd):
                for n in dirs + files:
                    os.lchown(os.path.join(root, n), 1000, 1000)
            os.chown(wd, 1000, 1000)
            t0 = time.monotonic()
            env = {"PATH": "/usr/bin:/bin", "HOME": wd, "LANG": "C.UTF-8", "PYTHONDONTWRITEBYTECODE": "1"}
            env.update(step.get("env", {}))
            try:
                p = subprocess.run(step["argv"], cwd=os.path.join(wd, step.get("cwd", ".")), env=env,
                                   capture_output=True, timeout=step.get("timeout", 120),
                                   preexec_fn=None if step.get("user") == "root" else demote(1000))
                rc, out, err = p.returncode, p.stdout, p.stderr
            except subprocess.TimeoutExpired as e:
                rc, out, err = 124, e.stdout or b"", (e.stderr or b"") + b"\nnoxx: step timeout"
            kill_user(1000)
            shutil.rmtree(wd, ignore_errors=True)
            out, err = out[:CAP], err[:CAP]
            send(sock, {"op": "result", "step": step["name"], "rc": rc, "seconds": round(time.monotonic() - t0, 3),
                        "stdout_b64": base64.b64encode(out).decode(), "stderr_b64": base64.b64encode(err).decode(),
                        "stdout_sha256": hashlib.sha256(out).hexdigest()})
        send(sock, {"op": "done"})
    except Exception as e:  # report, then power off
        send(sock, {"op": "error", "message": f"{type(e).__name__}: {e}"[:2000]})
    finally:
        sock.close()


if __name__ == "__main__":
    main()
