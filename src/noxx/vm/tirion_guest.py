"""Guest-side Tirion configuration for disposable-VM repair runs (Phase 6).

Builds the per-run Tirion settings file, environment and step command line. Tirion runs inside the
guest-v5 VM as the unprivileged step user, in OFFLINE mode (Tirion itself refuses every non-loopback
connection), and reaches the model only through the guest relay on 127.0.0.1 -> vsock -> host provider
broker. The guest settings name NO credential (`source = "none"`): the broker adds it on the host.
"""
from __future__ import annotations

import json
import re

from .supervisor import GuestStep

TIRION = "/opt/tirion/tirion"
RELAY = "/noxx/provider_relay.py"
RELAY_PORT = 18080
PROFILE = "noxx"

GUEST_ENV = {
    "TIRION_OFFLINE": "1",                 # Tirion refuses everything but loopback
    "TIRION_DISABLE_TELEMETRY": "1",
    "TIRION_DISABLE_TRACE_UPLOADS": "1",
    "TIRION_DISABLE_UPDATE_CHECK": "1",
    "TIRION_DISABLE_SELF_UPDATE": "1",
    "DO_NOT_TRACK": "1",
    "NO_UPDATE_NOTIFIER": "1",
}


def _toml_str(s: str) -> str:
    return json.dumps(s)  # a JSON string is a valid TOML basic string for the characters we allow


def settings_toml(model: str, *, wire_api: str = "chat", shell_sandbox: str = "best_effort") -> str:
    if not re.fullmatch(r"[A-Za-z0-9._/:-]{1,128}", model) or wire_api not in ("chat", "responses"):
        raise ValueError("bad model or wire api")
    if shell_sandbox not in ("best_effort", "required"):
        raise ValueError("bad shell sandbox mode")
    return (
        "# Written by Noxx for one disposable-VM run. No credential is configured here: the host broker adds it.\n"
        f"[provider_profiles.{PROFILE}]\n"
        'service = "openai_compatible"\n'
        f"base_url = {_toml_str(f'http://127.0.0.1:{RELAY_PORT}/v1')}\n"
        "allow_unsafe_endpoint = true\n"
        'authentication = { primary = { source = "none" } }\n'
        f"default_build_base_model = {_toml_str(model)}\n"
        f"wire_api = {_toml_str(wire_api)}\n"
        "[telemetry]\nenabled = false\n"
        "[update]\ncheck_enabled = false\nself_update_enabled = false\n"
        "[traces]\nuploads_enabled = false\n"
        '[tools]\nhide_from_agent = ["websearch", "webfetch"]\n'
        # Inside the disposable VM the VM is the boundary; guest user namespaces carry no capabilities, so
        # Tirion's own shell sandbox can only run in best_effort (seccomp) mode there.
        f"[permissions.shell_sandbox]\nmode = {_toml_str(shell_sandbox)}\n"
    )


def settings_files(model: str, **kw: str) -> dict[str, tuple[int, bytes]]:
    """Job input files: Tirion's TIRION_HOME defaults to $HOME/.tirion, and the step HOME is its workdir."""
    return {".tirion/config/user-settings.toml": (0o600, settings_toml(model, **kw).encode())}


def tirion_step(name: str, prompt: str, model: str, *, cwd: str = ".", timeout: int = 1200,
                extra_args: tuple[str, ...] = ()) -> GuestStep:
    argv = ["python3", "-I", "-B", RELAY, "--listen", str(RELAY_PORT), "--",
            TIRION, "--prompt", prompt, "--format", "result-json", "--timeout", str(max(30, timeout - 30)),
            "--build-provider-profile", PROFILE, "--build-base-model", model, *extra_args]
    return GuestStep(name, argv, cwd=cwd, timeout=timeout, env=dict(GUEST_ENV), provider=True)
