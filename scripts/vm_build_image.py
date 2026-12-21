#!/usr/bin/env python3
"""Build the Noxx guest image (kernel `Image` + initramfs) from the VERIFIED Alpine package cache.

Deterministic: fixed ordering, uid/gid 0, mtime 0, gzip mtime 0, so two builds give identical bytes (U10).
Only allowlisted packages are unpacked, and only five kernel modules are shipped (vsock transport,
virtio_blk, virtio-rng). Refuses to run if provenance.json is missing or a package hash differs from it.

Usage: vm_build_image.py <alpine-cache-dir> <output-dir> [--tirion <verified-tirion-dir>]
Writes <output-dir>/{Image,initramfs.cpio.gz,image.json}.

`--tirion` (guest-v5, Phase 6) additionally ships git and its libraries, the guest provider relay, and the
Tirion executable produced by scripts/vm_fetch_tirion.py (re-hashed here against tirion_pins.json) at
/opt/tirion/tirion. Without it the output is byte-identical to earlier builds (guest-v4).
"""
from __future__ import annotations

import gzip
import hashlib
import io
import json
import struct
import sys
import tarfile
import zlib
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
GUEST = REPO / "vm" / "guest"
USERLAND = ("musl", "busybox", "python3", "libbz2", "libexpat", "libffi", "xz-libs", "mpdecimal", "libncursesw",
            "libpanelw", "ncurses-terminfo-base", "readline", "sqlite-libs", "zlib", "libcrypto3", "libssl3",
            "libgcc", "zstd-libs")
GIT_USERLAND = ("git", "pcre2", "libcurl", "brotli-libs", "c-ares", "libidn2", "libpsl", "libunistring",
                "nghttp2-libs")
TIRION_PINS = REPO / "src" / "noxx" / "vm" / "tirion_pins.json"
MODULES = ("vsock", "vmw_vsock_virtio_transport_common", "vmw_vsock_virtio_transport", "virtio_blk", "virtio-rng")
SKIP_PREFIXES = ("usr/share/man/", "usr/share/doc/", "usr/include/", "usr/lib/python3.14/test/",
                 "usr/lib/python3.14/idlelib/", "usr/lib/python3.14/tkinter/", "usr/lib/python3.14/ensurepip/")


def members(blob: bytes) -> list[bytes]:
    out, rest = [], blob
    while rest:
        d = zlib.decompressobj(31)
        d.decompress(rest)
        out.append(rest[: len(rest) - len(d.unused_data)])
        rest = d.unused_data
    return out


class Cpio:
    def __init__(self) -> None:
        self.entries: dict[str, tuple[int, bytes]] = {}

    def add(self, path: str, mode: int, data: bytes = b"") -> None:
        path = path.strip("/")
        if not path:
            return
        parts = path.split("/")
        for i in range(1, len(parts)):
            self.entries.setdefault("/".join(parts[:i]), (0o040755, b""))
        self.entries[path] = (mode, data)

    def build(self) -> bytes:
        buf, ino = io.BytesIO(), 1
        for name in sorted(self.entries) + ["TRAILER!!!"]:
            mode, data = self.entries.get(name, (0, b""))
            nb = name.encode() + b"\0"
            hdr = b"070701" + b"".join(b"%08X" % v for v in (ino, mode, 0, 0, 1 if mode & 0o040000 == 0 else 2, 0,
                                                              len(data), 0, 0, 0, 0, len(nb), 0))
            buf.write(hdr + nb)
            buf.write(b"\0" * ((4 - (len(hdr) + len(nb)) % 4) % 4))
            buf.write(data)
            buf.write(b"\0" * ((4 - len(data) % 4) % 4))
            ino += 1
        return buf.getvalue()


def deterministic_gzip(data: bytes) -> bytes:
    """gzip member with a fixed header (mtime 0, XFL 2, OS 255) independent of the Python version."""
    c = zlib.compressobj(9, zlib.DEFLATED, -15)
    body = c.compress(data) + c.flush()
    return b"\x1f\x8b\x08\x00\x00\x00\x00\x00\x02\xff" + body + struct.pack("<II", zlib.crc32(data), len(data) & 0xFFFFFFFF)


def main(cache: Path, out: Path, tirion: Path | None = None) -> int:
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    import vm_fetch_alpine  # noqa: PLC0415
    vm_fetch_alpine.verify_cache(cache)  # re-check every signature, checksum and datahash before use
    prov = json.loads((cache / "provenance.json").read_text())
    def apk(name: str) -> bytes:
        meta = prov["packages"][name]
        blob = (cache / "apks" / meta["file"]).read_bytes()
        if hashlib.sha256(blob).hexdigest() != meta["sha256"]:
            raise SystemExit(f"{meta['file']} does not match provenance.json; refusing")
        return blob

    userland = USERLAND + (GIT_USERLAND if tirion is not None else ())
    cpio = Cpio()
    for name in userland:
        data = members(apk(name))[2]
        with tarfile.open(fileobj=io.BytesIO(zlib.decompress(data, 31))) as tf:
            for m in tf.getmembers():
                if m.name.startswith(".") or m.name.startswith(SKIP_PREFIXES) or "__pycache__" in m.name:
                    continue
                if m.isdir():
                    cpio.add(m.name, 0o040000 | (m.mode & 0o7777))
                elif m.issym():
                    cpio.add(m.name, 0o120000 | 0o777, m.linkname.encode())
                elif m.isfile():
                    cpio.add(m.name, 0o100000 | (m.mode & 0o7777), tf.extractfile(m).read())  # type: ignore[union-attr]
                elif m.islnk():
                    target = tf.getmember(m.linkname)
                    cpio.add(m.name, 0o100000 | (target.mode & 0o7777), tf.extractfile(target).read())  # type: ignore[union-attr]

    kdata = members(apk("linux-virt"))[2]
    with tarfile.open(fileobj=io.BytesIO(zlib.decompress(kdata, 31))) as tf:
        names = tf.getnames()
        zimg = tf.extractfile("boot/vmlinuz-virt").read()  # type: ignore[union-attr]
        for mod in MODULES:
            hits = [n for n in names if n.endswith(f"/{mod}.ko.gz")]
            if len(hits) != 1:
                raise SystemExit(f"module {mod}: {hits}")
            cpio.add(f"lib/modules/{mod}.ko", 0o100644, gzip.decompress(tf.extractfile(hits[0]).read()))  # type: ignore[union-attr]
    if zimg[:2] != b"MZ" or zimg[4:8] != b"zimg" or zimg[24:28] != b"gzip":
        raise SystemExit("unexpected kernel container (expected EFI zboot/gzip)")
    off, size = struct.unpack_from("<II", zimg, 8)
    image = zlib.decompress(zimg[off:off + size], 31)
    if image[56:60] != b"ARM\x64":
        raise SystemExit("decompressed kernel is not an arm64 Image")

    cpio.add("init", 0o100755, (GUEST / "init").read_bytes())
    cpio.add("noxx/agent.py", 0o100644, (GUEST / "agent.py").read_bytes())
    cpio.add("noxx/probe.py", 0o100644, (GUEST / "probe.py").read_bytes())
    if (GUEST / "llm_adapter.py").exists():
        cpio.add("noxx/llm_adapter.py", 0o100644, (GUEST / "llm_adapter.py").read_bytes())
    cpio.add("etc/passwd", 0o100644, b"root:x:0:0:root:/root:/bin/sh\nnoxx:x:1000:1000:noxx:/work/in:/bin/sh\n")
    cpio.add("etc/group", 0o100644, b"root:x:0:\nnoxx:x:1000:\n")
    cpio.add("etc/hosts", 0o100644, b"127.0.0.1 localhost\n")
    for d in ("proc", "sys", "dev", "tmp", "work", "run", "root", "mnt", "bin", "sbin", "usr/sbin"):
        cpio.add(d, 0o040755)
    tirion_sha = None
    if tirion is not None:
        pins = json.loads(TIRION_PINS.read_text())
        exe = (tirion / "tirion").read_bytes()
        tirion_sha = hashlib.sha256(exe).hexdigest()
        if tirion_sha != pins["executable_sha256"] or len(exe) != pins["executable_size"]:
            raise SystemExit("tirion executable does not match tirion_pins.json; refusing")
        cpio.add("opt/tirion/tirion", 0o100755, exe)
        for n in ("LICENSE", "LICENSE_THIRD_PARTY.txt"):
            cpio.add(f"opt/tirion/{n}", 0o100644, (tirion / n).read_bytes())
        cpio.add("noxx/provider_relay.py", 0o100644, (GUEST / "provider_relay.py").read_bytes())
        # Tirion keeps machine-wide mutation leases under the account's passwd home (it ignores $HOME and
        # XDG_*), so the step user's home must be writable: /tmp is the step's private tmpfs, wiped between steps.
        cpio.add("etc/passwd", 0o100644, b"root:x:0:0:root:/root:/bin/sh\nnoxx:x:1000:1000:noxx:/tmp/noxx-home:/bin/sh\n")
        del exe

    initrd = deterministic_gzip(cpio.build())
    out.mkdir(parents=True, exist_ok=True)
    (out / "Image").write_bytes(image)
    (out / "initramfs.cpio.gz").write_bytes(initrd)
    manifest = {
        "kernel_sha256": hashlib.sha256(image).hexdigest(),
        "initramfs_sha256": hashlib.sha256(initrd).hexdigest(),
        "kernel_version": prov["packages"]["linux-virt"]["version"],
        "alpine_release": prov["release"], "apkindex_sha256": prov["apkindex_sha256"],
        "packages": {n: prov["packages"][n]["sha256"] for n in userland + ("linux-virt",)},
        "modules": list(MODULES), "entries": len(cpio.entries),
    }
    if tirion_sha is not None:
        manifest["tirion_executable_sha256"] = tirion_sha
        manifest["tirion_release"] = json.loads(TIRION_PINS.read_text())["release"]
    (out / "image.json").write_text(json.dumps(manifest, indent=1, sort_keys=True))
    print(json.dumps({k: manifest[k] for k in ("kernel_sha256", "initramfs_sha256", "entries")}))
    return 0


if __name__ == "__main__":
    a = sys.argv[1:]
    sys.exit(main(Path(a[0]), Path(a[1]), Path(a[a.index("--tirion") + 1]) if "--tirion" in a else None))
