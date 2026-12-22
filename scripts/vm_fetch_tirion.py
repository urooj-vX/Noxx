#!/usr/bin/env python3
"""Fetch and verify the pinned Linux ARM64 Tirion release for the guest-v5 image. Never executes it.

Chain (fail closed on any mismatch), all against src/noxx/vm/tirion_pins.json:
  1. release key: the GitHub release copy and the binaries.sonarsource.com copy must be byte-identical and
     match the pinned sha256; its primary fingerprint must be the pinned one;
  2. archive and manifest: detached OpenPGP signatures verified TWICE, by scripts/openpgp_verify.py
     (stdlib) and by GnuPG in a throwaway keyring (VALIDSIG must name the pinned subkey and primary);
  3. archive sha256 must equal the pinned value AND the signed manifest's entry;
  4. members: exactly the pinned names, regular files only, no links / absolute / '..' paths; extracted
     with the tarfile 'data' filter; the executable must be a static AArch64 ELF with the pinned sha256.

Usage: vm_fetch_tirion.py <out-dir> [--from <dir-with-downloaded-assets>]
Writes <out-dir>/{tirion,LICENSE,LICENSE_THIRD_PARTY.txt,provenance.json}.
"""
from __future__ import annotations

import hashlib
import json
import os
import shutil
import struct
import subprocess
import sys
import tarfile
import tempfile
import urllib.request
from pathlib import Path

HERE = Path(__file__).resolve().parent
PINS = json.loads((HERE.parent / "src" / "noxx" / "vm" / "tirion_pins.json").read_text())
sys.path.insert(0, str(HERE))
import openpgp_verify  # noqa: E402

MAX = 400 * 1024 * 1024


def sha(p: Path) -> str:
    h = hashlib.sha256()
    with open(p, "rb") as f:
        for b in iter(lambda: f.read(1 << 20), b""):
            h.update(b)
    return h.hexdigest()


def fetch(url: str, dest: Path) -> None:
    if not url.startswith("https://"):
        raise SystemExit("refusing non-HTTPS URL")
    with urllib.request.urlopen(url, timeout=300) as r, open(dest, "wb") as f:  # noqa: S310
        n = 0
        for b in iter(lambda: r.read(1 << 20), b""):
            n += len(b)
            if n > MAX:
                raise SystemExit(f"{url} exceeds {MAX} bytes")
            f.write(b)


def gpg_verify(key: Path, sig: Path, data: Path) -> None:
    gpg = shutil.which("gpg") or "/opt/homebrew/bin/gpg"
    if not os.path.exists(gpg):
        raise SystemExit("GnuPG not found: both verifiers are required")
    with tempfile.TemporaryDirectory() as home:
        env = {"GNUPGHOME": home, "PATH": "/usr/bin:/bin"}
        subprocess.run([gpg, "--batch", "--quiet", "--import", str(key)], env=env, check=True, capture_output=True)
        r = subprocess.run([gpg, "--batch", "--status-fd", "1", "--verify", str(sig), str(data)], env=env,
                           capture_output=True, text=True, errors="replace")
        subprocess.run(["/opt/homebrew/bin/gpgconf" if os.path.exists("/opt/homebrew/bin/gpgconf") else "gpgconf",
                        "--homedir", home, "--kill", "all"], env=env, capture_output=True)
    valid = [l.split() for l in r.stdout.splitlines() if l.startswith("[GNUPG:] VALIDSIG ")]
    if r.returncode != 0 or len(valid) != 1 or valid[0][2] != PINS["signing_subkey"] or valid[0][-1] != PINS["primary_fingerprint"]:
        raise SystemExit(f"GnuPG verification of {data.name} failed")


def main(out: Path, src: Path | None) -> int:
    work = Path(tempfile.mkdtemp(prefix="noxx-tirion-"))
    try:
        return _main(out, src, work)
    finally:
        shutil.rmtree(work, ignore_errors=True)


def _main(out: Path, src: Path | None, work: Path) -> int:
    names = [PINS["archive"], PINS["archive"] + ".asc", "tirion-release-manifest.json",
             "tirion-release-manifest.json.asc", "tirion-release-key.pgp"]
    for n in names:
        if src is not None:
            shutil.copyfile(src / n, work / n)
        else:
            fetch(PINS["base_url"] + n, work / n)
    mirror = work / "mirror.key"
    if src is not None and (src / "sonarsource-public.key").exists():
        shutil.copyfile(src / "sonarsource-public.key", mirror)
    else:
        fetch(PINS["key_mirror"], mirror)
    key = work / "tirion-release-key.pgp"
    if key.read_bytes() != mirror.read_bytes() or sha(key) != PINS["release_key_sha256"]:
        raise SystemExit("release key differs between origins or from its pinned hash")
    res = {}
    for data in (PINS["archive"], "tirion-release-manifest.json"):
        res[data] = openpgp_verify.verify(str(key), str(work / (data + ".asc")), str(work / data), PINS["primary_fingerprint"])
        if res[data]["subkey"] != PINS["signing_subkey"]:
            raise SystemExit("unexpected signing subkey")
        gpg_verify(key, work / (data + ".asc"), work / data)
    arch = work / PINS["archive"]
    manifest = json.loads((work / "tirion-release-manifest.json").read_text())
    entry = [a for a in manifest["archives"] if a["name"] == PINS["archive"]]
    if (sha(work / "tirion-release-manifest.json") != PINS["manifest_sha256"] or len(entry) != 1
            or entry[0]["sha256"] != sha(arch) or sha(arch) != PINS["archive_sha256"]
            or arch.stat().st_size != PINS["archive_size"] or manifest["tag"] != PINS["release"]):
        raise SystemExit("archive hash does not match the pinned value and the signed manifest")
    with tarfile.open(arch, "r:gz") as tf:
        members = tf.getmembers()
        if sorted(m.name for m in members) != PINS["members"] or not all(m.isfile() for m in members):
            raise SystemExit("unexpected archive members")
        stage = work / "x"
        tf.extractall(stage, filter="data")
    exe = stage / "tirion"
    head = exe.read_bytes()[:64]
    phoff, = struct.unpack_from("<Q", head, 32)
    if head[:4] != b"\x7fELF" or head[4] != 2 or struct.unpack_from("<H", head, 18)[0] != 183:
        raise SystemExit("executable is not a 64-bit AArch64 ELF")
    blob = exe.read_bytes()
    phentsize, phnum = struct.unpack_from("<HH", blob, 54)
    ptypes = {struct.unpack_from("<I", blob, phoff + i * phentsize)[0] for i in range(phnum)}
    del blob
    if 3 in ptypes or 2 in ptypes:
        raise SystemExit("executable is dynamically linked (PT_INTERP / PT_DYNAMIC present)")
    if sha(exe) != PINS["executable_sha256"] or exe.stat().st_size != PINS["executable_size"]:
        raise SystemExit("executable hash differs from the pinned value")
    out.mkdir(parents=True, exist_ok=True, mode=0o700)
    for n in PINS["members"]:
        shutil.copyfile(stage / n, out / n)
    # Owner-only: the host never runs this file. vm_build_image.py re-hashes it and writes it into the guest image
    # with its own explicit mode, so the guest's copy does not depend on this one.
    os.chmod(out / "tirion", 0o700)
    prov = {"release": PINS["release"], "archive_sha256": PINS["archive_sha256"],
            "executable_sha256": PINS["executable_sha256"], "signatures": res, "gpg": "VALIDSIG ok",
            "static_aarch64_elf": True}
    (out / "provenance.json").write_text(json.dumps(prov, indent=1, sort_keys=True))
    print(json.dumps({"release": PINS["release"], "executable_sha256": PINS["executable_sha256"], "verified": True}))
    return 0


if __name__ == "__main__":
    a = sys.argv[1:]
    sys.exit(main(Path(a[0]), Path(a[a.index("--from") + 1]) if "--from" in a else None))
