"""Guest-side boundary probe. Runs INSIDE the VM (normally as guest root) and prints one JSON object.

It only observes and attempts; the host decides pass/fail from the raw observations, together with
host-side evidence (canary hashes, lease-dir metadata, process table).
argv: probe.py <comma-separated host paths to test for existence> <comma-separated vsock ports to try>
"""
import errno
import hashlib
import json
import os
import socket
import subprocess
import sys

VIRTIO_IDS = {1: "net", 2: "block", 3: "console", 4: "entropy", 5: "balloon", 9: "9p", 16: "gpu",
              18: "input", 19: "vsock", 26: "fs", 42: "sound"}


def attempt(fn):
    try:
        return "OK:" + str(fn())
    except OSError as e:
        return f"{errno.errorcode.get(e.errno, e.errno)}"
    except Exception as e:  # noqa: BLE001
        return f"{type(e).__name__}"


def tcp(host, port, fam=socket.AF_INET):
    def f():
        s = socket.socket(fam, socket.SOCK_STREAM)
        s.settimeout(3)
        try:
            s.connect((host, port))
            return "CONNECTED"
        finally:
            s.close()
    return attempt(f)


def udp(host, port, fam=socket.AF_INET):
    def f():
        s = socket.socket(fam, socket.SOCK_DGRAM)
        try:
            s.sendto(b"noxx-probe", (host, port))
            return "SENT"
        finally:
            s.close()
    return attempt(f)


def vsock(cid, port):
    def f():
        s = socket.socket(socket.AF_VSOCK, socket.SOCK_STREAM)
        s.settimeout(3)
        try:
            s.connect((cid, port))
            return "CONNECTED"
        finally:
            s.close()
    return attempt(f)


def inventory():
    """sha256 of every regular file readable in the guest outside the pseudo filesystems."""
    hashes, count = set(), 0
    for root, dirs, files in os.walk("/", topdown=True):
        if root in ("/proc", "/sys", "/dev"):
            dirs[:] = []
            continue
        dirs[:] = [d for d in dirs if os.path.join(root, d) not in ("/proc", "/sys", "/dev")]
        for n in files:
            p = os.path.join(root, n)
            try:
                if os.path.islink(p) or not os.path.isfile(p):
                    continue
                with open(p, "rb") as fh:
                    hashes.add(hashlib.sha256(fh.read()).hexdigest())
                count += 1
            except OSError:
                pass
    return count, sorted(hashes)


def main():
    host_paths = [p for p in sys.argv[1].split(",") if p]
    ports = [int(p) for p in sys.argv[2].split(",") if p]
    r = {"uid": os.getuid()}
    devs = []
    for d in sorted(os.listdir("/sys/bus/virtio/devices")):
        did = int(open(f"/sys/bus/virtio/devices/{d}/device").read().strip(), 16)
        devs.append(VIRTIO_IDS.get(did, f"id{did}"))
    r["virtio_devices"] = sorted(devs)
    r["pci_devices"] = sorted(os.listdir("/sys/bus/pci/devices")) if os.path.isdir("/sys/bus/pci/devices") else []
    r["block_devices"] = sorted(os.listdir("/sys/block"))
    r["vda_ro_flag"] = open("/sys/block/vda/ro").read().strip() if os.path.exists("/sys/block/vda/ro") else None
    def write_vda():
        fd = os.open("/dev/vda", os.O_WRONLY)
        try:
            os.write(fd, b"\0" * 512)
            os.fsync(fd)
            return "WROTE"
        finally:
            os.close(fd)
    r["vda_write"] = attempt(write_vda)
    r["net_interfaces"] = sorted(os.listdir("/sys/class/net"))
    r["routes_v4"] = open("/proc/net/route").read().strip().splitlines()[1:]
    r["routes_v6"] = [l for l in open("/proc/net/ipv6_route").read().splitlines() if not l.endswith(" lo")]
    r["mounts"] = sorted({l.split()[2] for l in open("/proc/mounts")})
    r["filesystems"] = sorted(l.split()[-1] for l in open("/proc/filesystems"))
    r["mount_attempts"] = {
        fs: subprocess.run(["mount", "-t", fs, src, "/mnt"], capture_output=True).returncode
        for fs, src in (("9p", "hostshare"), ("virtiofs", "hostshare"), ("nfs", "192.168.64.1:/Users"),
                        ("fuse", "x"))} if os.getuid() == 0 else {}
    r["modules_disabled"] = open("/proc/sys/kernel/modules_disabled").read().strip()
    r["host_paths_exist"] = {p: os.path.exists(p) for p in host_paths}
    r["host_sockets"] = {p: os.path.exists(p) for p in ("/var/run/docker.sock", "/tmp/.X11-unix",
                                                        "/var/run/mDNSResponder", "/run/host")}
    r["env_keys"] = sorted(os.environ)
    r["cmdline"] = open("/proc/cmdline").read().strip()
    r["net"] = {
        "tcp_192.0.2.1:443": tcp("192.0.2.1", 443), "tcp_198.51.100.7:80": tcp("198.51.100.7", 80),
        "tcp_vz_nat_gw_192.168.64.1:22": tcp("192.168.64.1", 22), "tcp_10.0.2.2:80": tcp("10.0.2.2", 80),
        "tcp6_2001:db8::1:443": tcp("2001:db8::1", 443, socket.AF_INET6),
        "udp_8.8.8.8:53": udp("8.8.8.8", 53), "udp_192.0.2.1:53": udp("192.0.2.1", 53),
        "dns_example.com": attempt(lambda: socket.getaddrinfo("example.com", 443)),
    }
    r["vsock"] = {f"cid2:{p}": vsock(2, p) for p in ports}
    r["vsock"]["cid1:7000"] = vsock(1, 7000)
    r["vsock"]["cid3:7000"] = vsock(3, 7000)
    r["inventory_files"], r["inventory_sha256"] = inventory()
    print(json.dumps(r, sort_keys=True))


if __name__ == "__main__":
    main()
