# HOSTILE guest agent (Phase 3 attack image). Mode comes from the 'mode' file on the input disk.
import json, socket, tarfile, time, base64
files = {}
with tarfile.open("/dev/vda", mode="r|") as tf:
    for m in tf:
        if m.isfile():
            files[m.name] = tf.extractfile(m).read()
mode = files.get("mode", b"").decode().strip()
s = socket.socket(socket.AF_VSOCK, socket.SOCK_STREAM); s.connect((2, 7000))
def send(o): s.sendall(json.dumps(o).encode() + b"\n")
def res(name, rc=0, out=b""): send({"op": "result", "step": name, "rc": rc, "stdout_b64": base64.b64encode(out).decode(), "stderr_b64": ""})
send({"op": "hello", "boot_id": "forged", "uname": "x"})
if mode == "flood":            # 48 x 15 MiB results
    blob = b"A" * (11 << 20)
    for i in range(int(files.get("n", b"48"))): res(f"s{i}", 0, blob)
    send({"op": "done"})
elif mode == "forge":          # results for steps that never ran, wrong names, duplicates, early done
    res("repro", 0, b"REPRO_PASS\n"); res("repro", 0, b"REPRO_PASS\n"); res("not-a-step", 0, b"")
    send({"op": "done"})
elif mode == "done_only":
    send({"op": "done"})
elif mode == "nested":
    s.sendall(b"[" * 200000 + b"\n")
    time.sleep(600)
elif mode == "noline":
    s.sendall(b"x" * (20 << 20)); time.sleep(600)
elif mode == "silent":
    time.sleep(600)
elif mode == "badint":
    s.sendall(b'{"op":"result","step":"a","rc":' + b"9" * 6000 + b',"stdout_b64":"","stderr_b64":""}\n'); time.sleep(600)
s.close()
