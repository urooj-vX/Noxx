"""Guest-side provider relay (Phase 6). Runs INSIDE the disposable VM as the unprivileged step user.

    python3 -I -B /noxx/provider_relay.py --listen 18080 -- <agent argv...>

1. Opens the ONE provider vsock channel to the host (CID 2, port from NOXX_PROVIDER_PORT). The launcher
   accepts a single connection per port, so every agent HTTP request is multiplexed over it, one at a time.
2. Listens on 127.0.0.1:<listen> (loopback only; the guest has no network interface) for plain HTTP/1.1.
3. Starts the agent with NOXX_* removed from its environment, waits for it, and exits with its status.

For each request it forwards ONLY the method, the path below /v1 and the body. Headers (including any
Authorization the agent sends) are dropped: the host broker adds the real credential, which never enters
the guest. The host answers with head/data/end frames, written back as a chunked HTTP response. Anything
malformed is answered locally (4xx) without touching the channel; a host `error` frame ends the channel.
The run token is not a secret from the guest (it binds the channel to this run); budgets are host-side.
"""
import base64
import http
import json
import os
import socket
import subprocess
import sys
import threading

MAX_HEADER = 64 * 1024
MAX_BODY = 2 * 1024 * 1024
MAX_FRAME = 256 * 1024


class Channel:
    def __init__(self, port, token):
        self.sock = socket.socket(socket.AF_VSOCK, socket.SOCK_STREAM)
        self.sock.settimeout(900)
        self.sock.connect((socket.VMADDR_CID_HOST, port))
        self.rf = self.sock.makefile("rb")
        self.token, self.seq, self.dead = token, 0, None
        self.lock = threading.Lock()
        self.stats = {"requests": 0, "local_rejects": 0, "statuses": []}

    def frame(self):
        line = self.rf.readline(MAX_FRAME)
        if not line.endswith(b"\n"):
            raise OSError("channel closed or frame too large")
        return json.loads(line)


def reply(conn, status, body, ctype="application/json"):
    reason = http.HTTPStatus(status).phrase if status in http.HTTPStatus._value2member_map_ else "Status"
    conn.sendall(f"HTTP/1.1 {status} {reason}\r\nContent-Type: {ctype}\r\nContent-Length: {len(body)}\r\n"
                 f"Connection: close\r\n\r\n".encode() + body)


def local_error(conn, ch, status, msg):
    ch.stats["local_rejects"] += 1
    reply(conn, status, json.dumps({"error": {"message": "noxx relay: " + msg, "code": status}}).encode())


def read_request(conn):
    buf = b""
    while b"\r\n\r\n" not in buf:
        b = conn.recv(65536)
        if not b:
            return None
        buf += b
        if len(buf) > MAX_HEADER:
            raise ValueError(431)
    head, rest = buf.split(b"\r\n\r\n", 1)
    lines = head.decode("latin-1").split("\r\n")
    parts = lines[0].split(" ")
    if len(parts) != 3 or not parts[2].startswith("HTTP/1."):
        raise ValueError(400)
    hdrs = {}
    for l in lines[1:]:
        k, _, v = l.partition(":")
        hdrs[k.strip().lower()] = v.strip()
    if hdrs.get("expect", "").lower() == "100-continue":
        conn.sendall(b"HTTP/1.1 100 Continue\r\n\r\n")
    if "chunked" in hdrs.get("transfer-encoding", "").lower():
        body, data = b"", rest
        while True:
            while b"\r\n" not in data:
                more = conn.recv(65536)
                if not more:
                    raise ValueError(400)
                data += more
            size_line, data = data.split(b"\r\n", 1)
            size = int(size_line.split(b";")[0], 16)
            while len(data) < size + 2:
                more = conn.recv(65536)
                if not more:
                    raise ValueError(400)
                data += more
            if size == 0:
                break
            body += data[:size]
            data = data[size + 2:]
            if len(body) > MAX_BODY:
                raise ValueError(413)
    else:
        n = int(hdrs.get("content-length", "0"))
        if n < 0 or n > MAX_BODY:
            raise ValueError(413)
        body = rest
        while len(body) < n:
            more = conn.recv(min(65536, n - len(body)))
            if not more:
                raise ValueError(400)
            body += more
        body = body[:n]
    return parts[0], parts[1], body


def handle(conn, ch):
    with conn:
        conn.settimeout(900)
        try:
            req = read_request(conn)
        except (ValueError, OSError) as e:
            code = e.args[0] if e.args and isinstance(e.args[0], int) else 400
            try:
                local_error(conn, ch, code, "malformed request")
            except OSError:
                pass
            return
        if req is None:
            return
        method, target, body = req
        # Origin-form under /v1 only: absolute URIs, authority-form and query strings are refused locally.
        if not target.startswith("/v1/") or "?" in target or "#" in target or ".." in target or "//" in target[1:]:
            return local_error(conn, ch, 400, "unsupported request target")
        if method != "POST":
            return local_error(conn, ch, 405, "method not allowed")
        with ch.lock:
            if ch.dead:
                return local_error(conn, ch, 503, "provider channel closed: " + ch.dead)
            ch.seq += 1
            seq = ch.seq
            ch.stats["requests"] += 1
            frame = {"v": 1, "type": "request", "run": ch.token, "seq": seq, "method": method,
                     "path": target[3:], "body_b64": base64.b64encode(body).decode()}
            try:
                ch.sock.sendall(json.dumps(frame).encode() + b"\n")
                started = False
                while True:
                    f = ch.frame()
                    if f.get("seq") != seq:
                        raise OSError("frame for another request")
                    t = f.get("type")
                    if t == "head":
                        started = True
                        ch.stats["statuses"].append(f["status"])
                        status = int(f["status"])
                        reason = http.HTTPStatus(status).phrase if status in http.HTTPStatus._value2member_map_ else "Status"
                        conn.sendall(f"HTTP/1.1 {status} {reason}\r\nContent-Type: {f.get('content_type', 'application/json')}"
                                     f"\r\nTransfer-Encoding: chunked\r\nConnection: close\r\n\r\n".encode())
                    elif t == "data" and started:
                        data = base64.b64decode(f["b64"], validate=True)
                        try:
                            conn.sendall(b"%x\r\n" % len(data) + data + b"\r\n")
                        except OSError:
                            pass  # agent went away; keep draining frames so the channel stays in step
                    elif t == "end" and started:
                        try:
                            conn.sendall(b"0\r\n\r\n")
                        except OSError:
                            pass
                        return
                    elif t == "error":
                        ch.dead = str(f.get("code", "error"))[:100]
                        if not started:
                            local_error(conn, ch, 502, "provider broker refused: " + ch.dead)
                        return
                    else:
                        raise OSError("unexpected frame")
            except (OSError, ValueError) as e:
                ch.dead = ch.dead or f"channel failure: {type(e).__name__}"
                try:
                    local_error(conn, ch, 502, ch.dead)
                except OSError:
                    pass


def main():
    argv = sys.argv[1:]
    listen = int(argv[argv.index("--listen") + 1])
    cmd = argv[argv.index("--") + 1:]
    token, port = os.environ.pop("NOXX_PROVIDER_TOKEN"), int(os.environ.pop("NOXX_PROVIDER_PORT"))
    ch = Channel(port, token)
    srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    srv.bind(("127.0.0.1", listen))
    srv.listen(16)

    def accept_loop():
        while True:
            try:
                c, _ = srv.accept()
            except OSError:
                return
            threading.Thread(target=handle, args=(c, ch), daemon=True).start()

    threading.Thread(target=accept_loop, daemon=True).start()
    env = {k: v for k, v in os.environ.items() if not k.startswith("NOXX_")}
    rc = subprocess.call(cmd, env=env)
    srv.close()
    try:
        ch.sock.close()
    except OSError:
        pass
    sys.stderr.write("\nnoxx-relay " + json.dumps({"agent_rc": rc, **ch.stats, "channel_dead": ch.dead}) + "\n")
    sys.exit(rc)


if __name__ == "__main__":
    main()
