// noxx-vmctl: Noxx-owned Virtualization.framework launcher (Phase 0D option A).
//
// Boots ONE disposable ARM64 Linux guest with exactly:
//   - a Linux kernel + initramfs (root filesystem lives in guest RAM, so it vanishes with the VM),
//   - one READ-ONLY virtio block disk (the job input),
//   - one virtio-vsock device: the host listens only on the ports named in the config and relays each
//     accepted guest connection to a host Unix socket owned by the Noxx broker; the host never connects
//     into the guest,
//   - one virtio entropy device,
//   - one output-only virtio console written to a size-capped log file.
// No network device, no shared directories, no USB, graphics, audio, keyboard, pointer or balloon.
//
// Usage: noxx-vmctl <config.json>   (prints one JSON line per lifecycle event on stdout)
// Exit codes: 0 guest stopped itself, 2 bad usage/config, 3 device validation failed, 4 start failed,
//             5 VM stopped with error, 6 wall-clock limit reached (VM force-stopped), 7 stopped on SIGTERM.
import Foundation
import Virtualization

setvbuf(stdout, nil, _IOLBF, 0)

func emit(_ obj: [String: Any]) {
    if let d = try? JSONSerialization.data(withJSONObject: obj, options: [.sortedKeys]),
       let s = String(data: d, encoding: .utf8) { print(s) }
}

func fail(_ code: Int32, _ msg: String) -> Never {
    emit(["event": "error", "code": Int(code), "message": msg])
    exit(code)
}

struct PortSpec: Decodable { let port: UInt32; let unix_socket: String }
struct Config: Decodable {
    let kernel: String
    let initrd: String
    let cmdline: String
    let cpus: Int
    let memory_mib: UInt64
    let input_disk: String
    let console_log: String
    let console_cap_bytes: Int
    let max_seconds: Double
    let vsock_ports: [PortSpec]
}

let args = CommandLine.arguments
guard args.count == 2 else { fail(2, "usage: noxx-vmctl <config.json>") }
let cfgData: Data
do { cfgData = try Data(contentsOf: URL(fileURLWithPath: args[1])) } catch { fail(2, "cannot read config: \(error)") }
let conf: Config
do { conf = try JSONDecoder().decode(Config.self, from: cfgData) } catch { fail(2, "bad config: \(error)") }
guard conf.cpus >= 1, conf.cpus <= 4, conf.memory_mib >= 256, conf.memory_mib <= 4096,
      conf.max_seconds > 0, conf.max_seconds <= 3600, conf.console_cap_bytes <= 4 * 1024 * 1024,
      conf.vsock_ports.count <= 4 else { fail(2, "resource limits out of bounds") }

// ---- Configuration: exactly the permitted devices. ----
let vmcfg = VZVirtualMachineConfiguration()
let boot = VZLinuxBootLoader(kernelURL: URL(fileURLWithPath: conf.kernel))
boot.initialRamdiskURL = URL(fileURLWithPath: conf.initrd)
boot.commandLine = conf.cmdline
vmcfg.bootLoader = boot
vmcfg.cpuCount = conf.cpus
vmcfg.memorySize = conf.memory_mib * 1024 * 1024
vmcfg.platform = VZGenericPlatformConfiguration()

do {
    let disk = try VZDiskImageStorageDeviceAttachment(url: URL(fileURLWithPath: conf.input_disk), readOnly: true)
    vmcfg.storageDevices = [VZVirtioBlockDeviceConfiguration(attachment: disk)]
} catch { fail(2, "input disk: \(error)") }
vmcfg.socketDevices = [VZVirtioSocketDeviceConfiguration()]
vmcfg.entropyDevices = [VZVirtioEntropyDeviceConfiguration()]

// Output-only console: guest writes go to a pipe we drain into a capped file; there is no input side.
let consolePipe = Pipe()
let console = VZVirtioConsoleDeviceSerialPortConfiguration()
console.attachment = VZFileHandleSerialPortAttachment(fileHandleForReading: nil,
                                                      fileHandleForWriting: consolePipe.fileHandleForWriting)
vmcfg.serialPorts = [console]
FileManager.default.createFile(atPath: conf.console_log, contents: nil, attributes: [.posixPermissions: 0o600])
guard let consoleOut = FileHandle(forWritingAtPath: conf.console_log) else { fail(2, "console log not writable") }
var consoleWritten = 0
consolePipe.fileHandleForReading.readabilityHandler = { h in
    let d = h.availableData
    if d.isEmpty { return }
    let room = conf.console_cap_bytes - consoleWritten
    if room > 0 { consoleOut.write(d.prefix(room)); consoleWritten += min(room, d.count) }
}

let inventory: [String: Int] = [
    "storage": vmcfg.storageDevices.count, "network": vmcfg.networkDevices.count,
    "directorySharing": vmcfg.directorySharingDevices.count, "serial": vmcfg.serialPorts.count,
    "console": vmcfg.consoleDevices.count, "socket": vmcfg.socketDevices.count,
    "usb": vmcfg.usbControllers.count, "graphics": vmcfg.graphicsDevices.count,
    "audio": vmcfg.audioDevices.count, "keyboards": vmcfg.keyboards.count,
    "pointing": vmcfg.pointingDevices.count, "balloon": vmcfg.memoryBalloonDevices.count,
    "entropy": vmcfg.entropyDevices.count]
let expected: [String: Int] = ["storage": 1, "network": 0, "directorySharing": 0, "serial": 1, "console": 0,
                               "socket": 1, "usb": 0, "graphics": 0, "audio": 0, "keyboards": 0, "pointing": 0,
                               "balloon": 0, "entropy": 1]
guard inventory == expected else { fail(3, "device inventory \(inventory) != \(expected)") }
do { try vmcfg.validate() } catch { fail(3, "validate: \(error)") }
emit(["event": "configured", "devices": inventory, "cpus": conf.cpus, "memory_mib": Int(conf.memory_mib),
      "vsock_ports": conf.vsock_ports.map { Int($0.port) }, "pid": Int(getpid())])

// ---- vsock relay: guest -> host only, listed ports only. ----
func relay(_ from: Int32, _ to: Int32) {
    var buf = [UInt8](repeating: 0, count: 65536)
    while true {
        let n = read(from, &buf, buf.count)
        if n <= 0 { break }
        var off = 0
        while off < n {
            let w = buf.withUnsafeBytes { write(to, $0.baseAddress! + off, n - off) }
            if w <= 0 { shutdown(from, SHUT_RDWR); shutdown(to, SHUT_RDWR); return }
            off += w
        }
    }
    shutdown(to, SHUT_WR)
}

func connectUnix(_ path: String) -> Int32 {
    let fd = socket(AF_UNIX, SOCK_STREAM, 0)
    if fd < 0 { return -1 }
    var addr = sockaddr_un()
    addr.sun_family = sa_family_t(AF_UNIX)
    let bytes = Array(path.utf8)
    guard bytes.count < MemoryLayout.size(ofValue: addr.sun_path) else { close(fd); return -1 }
    withUnsafeMutableBytes(of: &addr.sun_path) { p in
        for (i, b) in bytes.enumerated() { p[i] = b }
        p[bytes.count] = 0
    }
    let r = withUnsafePointer(to: &addr) {
        $0.withMemoryRebound(to: sockaddr.self, capacity: 1) { connect(fd, $0, socklen_t(MemoryLayout<sockaddr_un>.size)) }
    }
    if r != 0 { close(fd); return -1 }
    return fd
}

final class Listener: NSObject, VZVirtioSocketListenerDelegate {
    let spec: PortSpec
    var used = false
    init(_ s: PortSpec) { spec = s }
    func listener(_ listener: VZVirtioSocketListener, shouldAcceptNewConnection c: VZVirtioSocketConnection,
                  from device: VZVirtioSocketDevice) -> Bool {
        // Single use: one guest connection per listed port for the VM's lifetime.
        if used { emit(["event": "vsock_reject", "port": Int(spec.port), "reason": "already used"]); return false }
        used = true
        let host = connectUnix(spec.unix_socket)
        if host < 0 { emit(["event": "vsock_reject", "port": Int(spec.port), "reason": "broker unavailable"]); return false }
        let guestFd = dup(c.fileDescriptor)
        emit(["event": "vsock_accept", "port": Int(spec.port), "source_port": Int(c.sourcePort)])
        Thread.detachNewThread { relay(guestFd, host); close(guestFd) }
        Thread.detachNewThread { relay(host, guestFd); close(host) }
        _ = c  // keep the connection object alive for the accept callback's duration
        return true
    }
}

final class Delegate: NSObject, VZVirtualMachineDelegate {
    func guestDidStop(_ vm: VZVirtualMachine) { emit(["event": "guest_stopped"]); exit(0) }
    func virtualMachine(_ vm: VZVirtualMachine, didStopWithError error: Error) {
        emit(["event": "stopped_with_error", "error": "\(error)"]); exit(5)
    }
}

let vm = VZVirtualMachine(configuration: vmcfg)
let delegate = Delegate()
vm.delegate = delegate
var listeners: [Listener] = []
if let dev = vm.socketDevices.first as? VZVirtioSocketDevice {
    for spec in conf.vsock_ports {
        let l = Listener(spec)
        listeners.append(l)
        let vl = VZVirtioSocketListener()
        vl.delegate = l
        dev.setSocketListener(vl, forPort: spec.port)
    }
}

signal(SIGTERM, SIG_IGN)
let term = DispatchSource.makeSignalSource(signal: SIGTERM, queue: .main)
term.setEventHandler {
    emit(["event": "sigterm"])
    vm.stop { _ in emit(["event": "stopped", "reason": "sigterm"]); exit(7) }
}
term.resume()

vm.start { r in
    switch r {
    case .success:
        emit(["event": "running"])
        DispatchQueue.main.asyncAfter(deadline: .now() + conf.max_seconds) {
            emit(["event": "wall_clock_limit"])
            vm.stop { _ in exit(6) }
        }
    case .failure(let e): fail(4, "start: \(e)")
    }
}
dispatchMain()
