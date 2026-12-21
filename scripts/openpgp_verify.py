"""Strict OpenPGP v4 RSA PKCS#1 v1.5 detached-signature verifier (stdlib only).
verify(keyfile, sigfile, datafile, primary_fpr) -> raises on ANY failure. Checks: primary key fpr pinned;
signing subkey bound by primary (0x18) with valid embedded back-signature (0x19) and signing key flag;
subkey not expired at signature time; no key/subkey revocation present; signature type 0x00 over the data."""
import sys, hashlib, base64, time
HASH = {8: ("sha256", bytes.fromhex("3031300d060960864801650304020105000420")),
        10: ("sha512", bytes.fromhex("3051300d060960864801650304020305000440"))}
def dearmor(b):
    if b.lstrip().startswith(b"-----BEGIN"):
        t = b.decode("ascii"); body = t.split("\n\n", 1)[1].split("-----END")[0]
        lines = [l for l in body.split() if not l.startswith("=")]
        return base64.b64decode("".join(lines), validate=True)
    return b
def packets(d):
    i = 0
    while i < len(d):
        h = d[i]; i += 1
        if not h & 0x80: raise ValueError("bad packet header")
        if h & 0x40:
            tag = h & 0x3f; l = d[i]; i += 1
            if 192 <= l < 224: l = ((l - 192) << 8) + d[i] + 192; i += 1
            elif l == 255: l = int.from_bytes(d[i:i+4], "big"); i += 4
            elif l >= 224: raise ValueError("partial lengths not allowed")
        else:
            tag = (h >> 2) & 0xf; n = [1, 2, 4, None][h & 3]
            if n is None: raise ValueError("indeterminate length")
            l = int.from_bytes(d[i:i+n], "big"); i += n
        if i + l > len(d): raise ValueError("truncated packet")
        yield tag, d[i:i+l]; i += l
def mpi(b, o):
    bits = int.from_bytes(b[o:o+2], "big"); n = (bits + 7) // 8
    return int.from_bytes(b[o+2:o+2+n], "big"), o + 2 + n
def rsa_key(body):
    if body[0] != 4 or body[5] != 1: raise ValueError("only v4 RSA keys")
    n, o = mpi(body, 6); e, o = mpi(body, o)
    if o != len(body) or n.bit_length() < 3072: raise ValueError("bad/short RSA key")
    return {"n": n, "e": e, "created": int.from_bytes(body[1:5], "big"), "body": body,
            "fpr": hashlib.sha1(b"\x99" + len(body).to_bytes(2, "big") + body).hexdigest().upper()}
def subpackets(b):
    j = 0; out = []
    while j < len(b):
        l = b[j]; j += 1
        if 192 <= l < 255: l = ((l - 192) << 8) + b[j] + 192; j += 1
        elif l == 255: l = int.from_bytes(b[j:j+4], "big"); j += 4
        out.append((b[j] & 0x7f, b[j+1:j+l])); j += l
    if j != len(b): raise ValueError("bad subpackets")
    return out
def parse_sig(body):
    if body[0] != 4: raise ValueError("only v4 signatures")
    st, alg, ha = body[1], body[2], body[3]
    hl = int.from_bytes(body[4:6], "big"); hashed = body[6:6+hl]; o = 6 + hl
    ul = int.from_bytes(body[o:o+2], "big"); unhashed = body[o+2:o+2+ul]; o += 2 + ul
    left16 = body[o:o+2]; s, o = mpi(body, o + 2)
    if o != len(body) or alg != 1 or ha not in HASH: raise ValueError("unsupported signature")
    return {"type": st, "hash": ha, "hashed": hashed, "hsub": dict(subpackets(hashed)),
            "usub": dict(subpackets(unhashed)), "left16": left16, "s": s, "prefix": body[:6+hl]}
def check(sig, key, signed_data):
    name, info = HASH[sig["hash"]]
    h = hashlib.new(name, signed_data + sig["prefix"] + b"\x04\xff" + len(sig["prefix"]).to_bytes(4, "big")).digest()
    if h[:2] != sig["left16"]: raise ValueError("hash prefix mismatch")
    k = (key["n"].bit_length() + 7) // 8; t = info + h
    em = b"\x00\x01" + b"\xff" * (k - len(t) - 3) + b"\x00" + t
    if sig["s"] >= key["n"] or pow(sig["s"], key["e"], key["n"]).to_bytes(k, "big") != em:
        raise ValueError("RSA signature invalid")
def keyhash(k): return b"\x99" + len(k["body"]).to_bytes(2, "big") + k["body"]
def verify(keyfile, sigfile, datafile, primary_fpr):
    pk = None; subs = []; cur = None
    for tag, body in packets(dearmor(open(keyfile, "rb").read())):
        if tag == 6: pk = rsa_key(body); cur = pk
        elif tag == 14: cur = rsa_key(body); cur["sigs"] = []; subs.append(cur)
        elif tag == 2:
            s = parse_sig(body)
            if s["type"] in (0x20, 0x28): raise ValueError("revocation present")
            if s["type"] == 0x18 and cur is not pk: cur["sigs"].append(s)
    if pk is None or pk["fpr"] != primary_fpr: raise ValueError("primary fingerprint mismatch: %s" % (pk and pk["fpr"]))
    sigs = [parse_sig(b) for t, b in packets(dearmor(open(sigfile, "rb").read())) if t == 2]
    if len(sigs) != 1 or sigs[0]["type"] != 0x00: raise ValueError("expected one binary-document signature")
    sig = sigs[0]; issuer = sig["hsub"].get(33, b"")[1:].hex().upper()
    sub = next((s for s in subs if s["fpr"] == issuer), None)
    if sub is None: raise ValueError("issuer not a subkey of the pinned key: " + issuer)
    sig_t = int.from_bytes(sig["hsub"][2], "big")
    bound = False
    for b in sub["sigs"]:
        check(b, pk, keyhash(pk) + keyhash(sub))                      # primary binds subkey
        if not (b["hsub"].get(27, b"\x00")[0] & 0x02): continue        # must be signing-capable
        emb = b["usub"].get(32) or b["hsub"].get(32)
        if emb is None: raise ValueError("signing subkey lacks back-signature")
        back = parse_sig(emb)
        if back["type"] != 0x19: raise ValueError("bad back-signature type")
        check(back, sub, keyhash(pk) + keyhash(sub))                  # subkey cross-certifies primary
        exp = int.from_bytes(b["hsub"][9], "big") if 9 in b["hsub"] else None
        if sig_t < sub["created"] or (exp is not None and sig_t > sub["created"] + exp): raise ValueError("subkey not valid at signature time")
        bound = True
    if not bound: raise ValueError("no valid signing binding")
    check(sig, sub, open(datafile, "rb").read())
    return {"primary": pk["fpr"], "subkey": sub["fpr"], "sig_created": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(sig_t)),
            "hash": HASH[sig["hash"]][0], "rsa_bits": sub["n"].bit_length()}
if __name__ == "__main__":
    print(verify(*sys.argv[1:5]))
