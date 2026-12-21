#!/usr/bin/env python3
"""Fetch and verify the pinned Alpine aarch64 packages used to build the Noxx guest image.

Provenance chain (fail closed on any mismatch):
  1. The Alpine signing key is fetched from TWO independent origins (alpinelinux.org and the aports
     git repository) and both copies must be byte-identical; its SHA-256 is recorded.
  2. APKINDEX.tar.gz: the RSA signature segment is verified (openssl) over the index gzip member.
  3. Every package: its own RSA signature is verified over its control member, the APKINDEX `C:` field
     must equal Q1+base64(sha1(control member)), and `.PKGINFO` `datahash` must equal sha256(data member).

Only verified files are moved into the image cache.
Usage: vm_fetch_alpine.py <cache-dir> [--with PKG ...]   (extra root packages, e.g. `--with git` for guest-v5)
"""
from __future__ import annotations

import base64
import hashlib
import io
import json
import os
import re
import subprocess
import sys
import tarfile
import tempfile
import urllib.request
import zlib
from pathlib import Path

RELEASE = "v3.25"
ARCH = "aarch64"
MIRROR = f"https://dl-cdn.alpinelinux.org/alpine/{RELEASE}/main/{ARCH}"
KEY_ORIGINS = ("https://alpinelinux.org/keys/{name}",
               "https://gitlab.alpinelinux.org/alpine/aports/-/raw/master/main/alpine-keys/{name}")
ROOT_PACKAGES = ("linux-virt", "busybox", "musl", "python3")
MAX_DOWNLOAD = 128 * 1024 * 1024
# Trust anchor pinned in the repository (sha256 of the PEM file). A key not listed here is never used.
PINNED_KEYS = {"alpine-devel@lists.alpinelinux.org-616ae350.rsa.pub":
               "d11f6b21c61b4274e182eb888883a8ba8acdbf820dcc7a6d82a7d9fc2fd2836d"}
_KEY_NAME_RE = re.compile(r"^[A-Za-z0-9@._-]+\.rsa\.pub$")


def key_name(sig_name: str) -> str:
    name = sig_name.split(".", 3)[3] if sig_name.count(".") >= 3 else ""
    if not _KEY_NAME_RE.match(name) or ".." in name or name not in PINNED_KEYS:
        raise ProvenanceError(f"signature names an unpinned or malformed key {name!r}")
    return name


def pinned_key_file(keydir: Path, name: str) -> Path:
    path = keydir / name
    if not path.is_file() or hashlib.sha256(path.read_bytes()).hexdigest() != PINNED_KEYS[name]:
        raise ProvenanceError(f"key file {name} missing or does not match its pinned fingerprint")
    return path


class ProvenanceError(RuntimeError):
    pass


def fetch(url: str) -> bytes:
    if not url.startswith("https://"):
        raise ProvenanceError(f"refusing non-HTTPS URL {url}")
    with urllib.request.urlopen(url, timeout=120) as r:  # noqa: S310 (https only, checked above)
        data = r.read(MAX_DOWNLOAD + 1)
    if len(data) > MAX_DOWNLOAD:
        raise ProvenanceError(f"{url} exceeds {MAX_DOWNLOAD} bytes")
    return data


def gzip_members(blob: bytes) -> list[bytes]:
    """Split concatenated gzip members, returning each member's *compressed* bytes."""
    out, rest = [], blob
    while rest:
        d = zlib.decompressobj(31)
        d.decompress(rest)
        if not d.eof:
            raise ProvenanceError("truncated gzip member")
        consumed = len(rest) - len(d.unused_data)
        out.append(rest[:consumed])
        rest = d.unused_data
    return out


def tar_members(member_gz: bytes) -> dict[str, bytes]:
    raw = zlib.decompress(member_gz, 31) + b"\0" * 1024  # signature/control tars omit the end blocks
    files: dict[str, bytes] = {}
    with tarfile.open(fileobj=io.BytesIO(raw)) as tf:
        for m in tf.getmembers():
            if m.isfile():
                files[m.name] = tf.extractfile(m).read()  # type: ignore[union-attr]
    return files


def rsa_verify(pubkey: Path, sig_name: str, signature: bytes, payload: bytes) -> None:
    digest = "-sha256" if sig_name.startswith(".SIGN.RSA256.") else "-sha1"
    with tempfile.TemporaryDirectory() as td:
        (Path(td) / "sig").write_bytes(signature)
        (Path(td) / "data").write_bytes(payload)
        r = subprocess.run(["openssl", "dgst", digest, "-verify", str(pubkey), "-signature",
                            str(Path(td) / "sig"), str(Path(td) / "data")], capture_output=True, text=True)
    if r.returncode != 0 or "Verified OK" not in r.stdout:
        raise ProvenanceError(f"RSA signature verification failed ({sig_name}): {r.stdout} {r.stderr}")


def signed_parts(blob: bytes) -> tuple[str, bytes, list[bytes]]:
    members = gzip_members(blob)
    sig = tar_members(members[0])
    names = [n for n in sig if n.startswith(".SIGN.RSA")]
    if len(names) != 1:
        raise ProvenanceError(f"expected exactly one signature, found {names}")
    return names[0], sig[names[0]], members[1:]


def key_for(sig_name: str, keydir: Path, record: dict) -> Path:
    name = key_name(sig_name)
    path = keydir / name
    if not path.exists():
        copies = [fetch(o.format(name=name)) for o in KEY_ORIGINS]
        if copies[0] != copies[1] or hashlib.sha256(copies[0]).hexdigest() != PINNED_KEYS[name]:
            raise ProvenanceError(f"signing key {name} differs between origins or from its pinned fingerprint")
        path.write_bytes(copies[0])
    record["keys"][name] = PINNED_KEYS[name]
    return pinned_key_file(keydir, name)


def parse_index(text: str) -> dict[str, dict[str, str]]:
    pkgs: dict[str, dict[str, str]] = {}
    for block in text.split("\n\n"):
        f = dict(line.split(":", 1) for line in block.splitlines() if ":" in line)
        if "P" in f:
            pkgs[f["P"]] = f
    return pkgs


def resolve(pkgs: dict[str, dict[str, str]], roots: tuple[str, ...]) -> list[str]:
    provides: dict[str, str] = {}
    for name, f in pkgs.items():
        for p in f.get("p", "").split():
            provides.setdefault(p.split("=")[0], name)
    seen: list[str] = []
    todo = list(roots)
    while todo:
        n = todo.pop()
        if n in seen:
            continue
        if n not in pkgs:
            raise ProvenanceError(f"unresolvable package {n}")
        seen.append(n)
        for dep in pkgs[n].get("D", "").split():
            if dep.startswith("!"):
                continue
            dep = dep.split(">")[0].split("<")[0].split("=")[0].split("~")[0]
            target = dep if dep in pkgs else provides.get(dep)
            if target is None:
                raise ProvenanceError(f"unresolvable dependency {dep} of {n}")
            todo.append(target)
    return sorted(seen)


def main(cache: Path, extra: tuple[str, ...] = ()) -> int:
    cache.mkdir(parents=True, exist_ok=True)
    keydir, pkgdir = cache / "keys", cache / "apks"
    keydir.mkdir(exist_ok=True)
    pkgdir.mkdir(exist_ok=True)
    roots = ROOT_PACKAGES + tuple(e for e in extra if e not in ROOT_PACKAGES)
    record: dict = {"release": RELEASE, "arch": ARCH, "mirror": MIRROR, "keys": {}, "packages": {}, "roots": list(roots)}

    index_blob = fetch(f"{MIRROR}/APKINDEX.tar.gz")
    (cache / "APKINDEX.tar.gz").write_bytes(index_blob)
    sig_name, sig, rest = signed_parts(index_blob)
    rsa_verify(key_for(sig_name, keydir, record), sig_name, sig, b"".join(rest))
    index = parse_index(tar_members(rest[0])["APKINDEX"].decode())
    record["apkindex_sha256"] = hashlib.sha256(index_blob).hexdigest()

    for name in resolve(index, roots):
        f = index[name]
        fname = f"{name}-{f['V']}.apk"
        blob = fetch(f"{MIRROR}/{fname}")
        if len(blob) != int(f["S"]):
            raise ProvenanceError(f"{fname}: size {len(blob)} != index {f['S']}")
        psig_name, psig, members = signed_parts(blob)
        if len(members) != 2:
            raise ProvenanceError(f"{fname}: expected control+data members")
        control, data = members
        rsa_verify(key_for(psig_name, keydir, record), psig_name, psig, control)
        q1 = "Q1" + base64.b64encode(hashlib.sha1(control).digest()).decode()  # noqa: S324 (apk format)
        if q1 != f["C"]:
            raise ProvenanceError(f"{fname}: control checksum {q1} != index {f['C']}")
        pkginfo = tar_members(control)[".PKGINFO"].decode()
        datahash = dict(l.split(" = ", 1) for l in pkginfo.splitlines() if " = " in l).get("datahash")
        if datahash != hashlib.sha256(data).hexdigest():
            raise ProvenanceError(f"{fname}: datahash mismatch")
        (pkgdir / fname).write_bytes(blob)
        record["packages"][name] = {"version": f["V"], "file": fname, "sha256": hashlib.sha256(blob).hexdigest(),
                                    "datahash": datahash, "signed_by": psig_name}
        print(f"verified {fname}")
    (cache / "provenance.json").write_text(json.dumps(record, indent=1, sort_keys=True))
    print(f"{len(record['packages'])} packages verified; record: {cache / 'provenance.json'}")
    return 0


def verify_cache(cache: Path) -> dict:
    """Offline re-verification of a cache: index signature, every package's signature, checksum, datahash."""
    keydir = cache / "keys"
    def local_key(sig_name: str, *_a) -> Path:
        return pinned_key_file(keydir, key_name(sig_name))
    index_blob = (cache / "APKINDEX.tar.gz").read_bytes()
    sig_name, sig, rest = signed_parts(index_blob)
    rsa_verify(local_key(sig_name), sig_name, sig, b"".join(rest))
    index = parse_index(tar_members(rest[0])["APKINDEX"].decode())
    prov = json.loads((cache / "provenance.json").read_text())
    for name, meta in prov["packages"].items():
        blob = (cache / "apks" / meta["file"]).read_bytes()
        psig_name, psig, (control, data) = signed_parts(blob)
        rsa_verify(local_key(psig_name), psig_name, psig, control)
        if "Q1" + base64.b64encode(hashlib.sha1(control).digest()).decode() != index[name]["C"]:  # noqa: S324
            raise ProvenanceError(f"{meta['file']}: control checksum mismatch")
        info = tar_members(control)[".PKGINFO"].decode()
        if dict(l.split(" = ", 1) for l in info.splitlines() if " = " in l).get("datahash") != hashlib.sha256(data).hexdigest():
            raise ProvenanceError(f"{meta['file']}: datahash mismatch")
        if hashlib.sha256(blob).hexdigest() != meta["sha256"]:
            raise ProvenanceError(f"{meta['file']}: sha256 differs from provenance.json")
    return {"packages": len(prov["packages"]), "keys": sorted(os.listdir(keydir))}


if __name__ == "__main__":
    if sys.argv[1] == "--verify":
        print(json.dumps(verify_cache(Path(sys.argv[2]))))
        sys.exit(0)
    args = sys.argv[1:]
    extra = tuple(args[i + 1] for i, a in enumerate(args) if a == "--with")
    if any(not re.fullmatch(r"[a-z0-9][a-z0-9+._-]{0,63}", e) for e in extra):
        raise SystemExit("invalid --with package name")
    sys.exit(main(Path(args[0]), extra))
