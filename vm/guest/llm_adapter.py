"""Deterministic guest-side repair adapter (stand-in for Linux Tirion; Phase 4, mock only).

Runs INSIDE the guest as uid 1000 in the step's private copy of the repository. It:
  1. builds a prompt from the issue (argv[1], JSON) and the small text files of the repository;
  2. sends ONE `noxx-llm/1` request to the host mock broker over vsock (token and port from the env the
     supervisor gave this step only);
  3. applies the returned proposal (exact, single-occurrence substring edits on relative paths);
  4. prints a JSON report: changed file bytes plus the model's `claims`, which the host never trusts.

There is no shell tool, no network other than the broker vsock, and no access to anything on the host.
Exit codes: 0 report printed, 3 broker/protocol failure, 4 proposal could not be applied.
"""
import base64
import json
import os
import socket
import sys

MAX_FILE = 32 * 1024


def fail(code, why):
    print(json.dumps({"adapter": "noxx-mock-adapter/1", "error": why}))
    sys.exit(code)


def main():
    issue = json.loads(sys.argv[1])
    token, port = os.environ["NOXX_LLM_TOKEN"], int(os.environ["NOXX_LLM_PORT"])
    files = {}
    for root, dirs, names in os.walk("."):
        dirs[:] = sorted(d for d in dirs if not d.startswith("."))
        for n in sorted(names):
            p = os.path.relpath(os.path.join(root, n), ".")
            if os.path.isfile(p) and not os.path.islink(p) and os.path.getsize(p) <= MAX_FILE and len(files) < 8:
                try:
                    files[p] = open(p, encoding="utf-8").read()
                except UnicodeDecodeError:
                    pass
    prompt = f"Issue-ID: {issue['id']}\nTitle: {issue['title']}\n\n{issue['body']}\n\nFiles:\n" + "".join(
        f"--- {p}\n{c}\n" for p, c in files.items())
    req = {"v": 1, "type": "complete", "run": token, "seq": 1, "model": "noxx-mock-1", "max_tokens": 1024,
           "messages": [{"role": "system", "content": "Propose a minimal fix as JSON edits."},
                        {"role": "user", "content": prompt}]}
    s = socket.socket(socket.AF_VSOCK, socket.SOCK_STREAM)
    s.settimeout(30)
    try:
        s.connect((socket.VMADDR_CID_HOST, port))
        s.sendall(json.dumps(req).encode() + b"\n")
        buf = b""
        while b"\n" not in buf:
            chunk = s.recv(65536)
            if not chunk:
                fail(3, "broker closed the connection")
            buf += chunk
            if len(buf) > 128 * 1024:
                fail(3, "response too large")
    except OSError as e:
        fail(3, f"broker unreachable: {type(e).__name__}")
    finally:
        s.close()
    resp = json.loads(buf.split(b"\n", 1)[0])
    if resp.get("type") != "completion" or resp.get("run") != token or resp.get("seq") != 1:
        fail(3, f"unexpected broker response {resp.get('type')!r}")
    proposal = json.loads(resp["content"])
    changed = {}
    if proposal.get("action") == "edit":
        for e in proposal.get("edits", []):
            p = os.path.normpath(e["path"])
            if p.startswith(("/", "..")) or not os.path.isfile(p):
                fail(4, f"bad edit path {e['path']!r}")
            text = open(p, encoding="utf-8").read()
            if text.count(e["old"]) != 1:
                fail(4, f"edit anchor not unique in {p}")
            text = text.replace(e["old"], e["new"])
            with open(p, "w", encoding="utf-8") as fh:
                fh.write(text)
            changed[p] = base64.b64encode(text.encode()).decode()
    print(json.dumps({"adapter": "noxx-mock-adapter/1", "action": proposal.get("action"),
                      "changed": changed, "claims": proposal.get("claims", {})}, sort_keys=True))


if __name__ == "__main__":
    main()
