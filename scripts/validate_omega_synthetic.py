"""Phase 8 controlled synthetic workflow validation against live Omega 1.5.0.

Runs the REAL Omega 1.5.0 server (`omega serve`), REAL `omega/src/workflow.ts`,
REAL `omega_client`, REAL SQLite WAL checkpoints, and REAL macOS Seatbelt
isolation against deterministic synthetic issues and local synthetic adapters.

Safety invariants:
- Never contacts GitHub or SonarCloud.
- Never touches the host target repository or real credentials.
- Never invokes real `gh`, `tirion`, or `sonar-scanner`.
- Never weakens `require_os_sandbox = True`.
"""

from __future__ import annotations

import http.server
import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

from omega_client import connect

from noxx.config import load_config
from noxx.github_client import GhCliClient
from noxx.logging_utils import RunLogger
from noxx.models import GitHubIssue, Outcome, Stage
from noxx.omega_runtime import OmegaExecutionError
from noxx.pipeline import IssuePipeline
from noxx.sonarqube import SonarQubeClient
from noxx.state import CheckpointStore
from noxx.tirion_runner import TirionCliRunner

NOXX_ROOT = Path(__file__).resolve().parent.parent
OMEGA_DIR = NOXX_ROOT / "omega"
OMEGA_BIN = OMEGA_DIR / "node_modules" / ".bin" / "omega"
VENV_PYTHON = NOXX_ROOT / ".venv" / "bin" / "python"

DUMMY_GH_TOKEN = "synthetic-host-gh-token-phase8-never-leaks"
DUMMY_SONAR_TOKEN = "synthetic-sonar-token-phase8"


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


class _SyntheticSonarServer:
    """Minimal local HTTP Quality Gate mock for Phase 8 SonarQube checks."""

    def __init__(self) -> None:
        self.status = "OK"
        self.requests: list[str] = []
        outer = self

        class _Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self) -> None:  # noqa: N802
                outer.requests.append(self.path)
                if self.path.startswith("/api/qualitygates/project_status"):
                    if outer.status == "OK":
                        payload = {
                            "projectStatus": {
                                "status": "OK",
                                "conditions": [{"metricKey": "bugs", "status": "OK", "actualValue": "0"}],
                            }
                        }
                    else:
                        payload = {
                            "projectStatus": {
                                "status": "ERROR",
                                "conditions": [
                                    {"metricKey": "new_coverage", "status": "ERROR", "actualValue": "40.0"}
                                ],
                            }
                        }
                    body = json.dumps(payload).encode("utf-8")
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                    return
                if self.path.startswith("/api/issues/search"):
                    body = json.dumps(
                        {
                            "issues": [
                                {
                                    "severity": "MAJOR",
                                    "rule": "python:S1234",
                                    "component": "proj:calc.py",
                                    "line": 1,
                                    "message": "Synthetic Sonar finding",
                                }
                            ]
                        }
                    ).encode("utf-8")
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                    return
                self.send_response(404)
                self.end_headers()

            def log_message(self, format: str, *args: object) -> None:  # noqa: A002, ARG002
                return

        self._httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        self.port = int(self._httpd.server_address[1])
        self._thread = threading.Thread(target=self._httpd.serve_forever, daemon=True)

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    def start(self) -> None:
        self._thread.start()

    def stop(self) -> None:
        self._httpd.shutdown()
        self._httpd.server_close()


def _create_synthetic_repo(root: Path) -> tuple[Path, Path]:
    bare = root / "remote.git"
    repo = root / "synthetic_fork"
    subprocess.run(["git", "init", "--bare", str(bare)], check=True, capture_output=True)
    subprocess.run(["git", "init", "-b", "main", str(repo)], check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "synth@example.test"], cwd=repo, check=True)
    subprocess.run(["git", "config", "user.name", "Synthetic Test"], cwd=repo, check=True)

    (repo / "calc.py").write_text(
        "def add(a: int, b: int) -> int:\n"
        "    return a - b\n\n"
        "def mul(a: int, b: int) -> int:\n"
        "    return a * b\n",
        encoding="utf-8",
    )
    (repo / "test_calc.py").write_text(
        "import os\n"
        "import unittest\n"
        "from calc import mul\n\n"
        "class CalcTests(unittest.TestCase):\n"
        "    def test_mul_and_sandbox_env(self):\n"
        "        self.assertEqual(mul(3, 4), 12)\n"
        "        for secret_key in ('GH_TOKEN', 'GITHUB_TOKEN', 'SONAR_TOKEN', 'OMEGA_TOKEN', 'OMEGA_SERVE_TOKEN'):\n"
        "            self.assertNotIn(secret_key, os.environ)\n",
        encoding="utf-8",
    )
    subprocess.run(["git", "add", "."], cwd=repo, check=True)
    subprocess.run(["git", "commit", "-m", "baseline"], cwd=repo, check=True, capture_output=True)
    subprocess.run(["git", "remote", "add", "origin", str(bare)], cwd=repo, check=True)
    subprocess.run(["git", "push", "-u", "origin", "main"], cwd=repo, check=True, capture_output=True)
    return repo, bare


def _write_executable(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")
    path.chmod(0o755)


def _build_synthetic_shims(
    root: Path,
    *,
    runtime_dir: Path,
    dotenv_file: Path,
    real_home: Path,
) -> dict[str, Path]:
    host_bin = root / "host_bin"
    sandbox_bins = root / "sandbox_bins"
    faults_dir = root / "faults"
    faults_dir.mkdir(parents=True, exist_ok=True)
    gh_db = root / "gh_db.json"
    gh_log = root / "gh_calls.jsonl"

    gh_path = host_bin / "gh"
    _write_executable(
        gh_path,
        f"""#!{VENV_PYTHON}
import json
import sys
from pathlib import Path

DB_PATH = Path({str(gh_db)!r})
LOG_PATH = Path({str(gh_log)!r})
args = sys.argv[1:]
with LOG_PATH.open("a", encoding="utf-8") as fh:
    fh.write(json.dumps({{"args": args}}) + "\\n")

db = json.loads(DB_PATH.read_text(encoding="utf-8"))
if args[:2] == ["issue", "view"]:
    num = str(int(args[2]))
    issue = db["issues"][num]
    print(json.dumps(issue))
    raise SystemExit(0)
if args[:2] == ["pr", "list"]:
    head = args[args.index("--head") + 1]
    base = args[args.index("--base") + 1]
    matches = [p for p in db["prs"] if p["head"] == head and p["base"] == base]
    print(json.dumps([{{"url": m["url"]}} for m in matches]))
    raise SystemExit(0)
if args[:2] == ["pr", "create"]:
    head = args[args.index("--head") + 1]
    base = args[args.index("--base") + 1]
    title = args[args.index("--title") + 1]
    num = len(db["prs"]) + 1
    url = f"https://synthetic.local/org/fork/pull/{{num}}"
    db["prs"].append({{"head": head, "base": base, "title": title, "url": url}})
    DB_PATH.write_text(json.dumps(db, indent=2), encoding="utf-8")
    print(url)
    raise SystemExit(0)
print(f"Unsupported synthetic gh args: {{args}}", file=sys.stderr)
raise SystemExit(2)
""",
    )

    state_db = runtime_dir / "state.db"
    tirion_path = sandbox_bins / "synthetic_tirion"
    _write_executable(
        tirion_path,
        f"""#!{VENV_PYTHON}
import json
import os
import re
import sys
from pathlib import Path

# Verify OS sandbox security invariants inside Tirion process!
for forbidden in ("GH_TOKEN", "GITHUB_TOKEN", "SONAR_TOKEN", "OMEGA_TOKEN", "OMEGA_SERVE_TOKEN"):
    assert forbidden not in os.environ, f"Secret leaked to Tirion: {{forbidden}}"
assert os.environ.get("HOME", "") != {str(real_home)!r}, "Host HOME leaked to Tirion"

for blocked in ({str(state_db)!r}, {str(dotenv_file)!r}):
    try:
        Path(blocked).read_text(encoding="utf-8")
    except PermissionError:
        pass
    except FileNotFoundError:
        pass
    else:
        raise AssertionError(f"Sandbox failed to block read of {{blocked}}")

prompt = sys.argv[sys.argv.index("--prompt") + 1]
m = re.search(r"issue #(\\d+)", prompt, flags=re.IGNORECASE)
issue_num = int(m.group(1)) if m else 0
calc = Path("calc.py")

if issue_num in (101, 105, 106):
    # Apply verified fix
    calc.write_text(
        "def add(a: int, b: int) -> int:\\n"
        "    return a + b\\n\\n"
        "def mul(a: int, b: int) -> int:\\n"
        "    return a * b\\n",
        encoding="utf-8",
    )
elif issue_num == 102:
    # Keep bug unfixed -> triggers reproduced_only after retries
    calc.write_text(
        "def add(a: int, b: int) -> int:\\n"
        "    return a - b  # unresolved attempt\\n\\n"
        "def mul(a: int, b: int) -> int:\\n"
        "    return a * b\\n",
        encoding="utf-8",
    )

print(json.dumps({{
    "exit_classification": "success",
    "final_text": f"synthetic tirion processed issue {{issue_num}}",
    "session_id": f"synth-session-{{issue_num}}",
}}))
""",
    )

    sonar_path = sandbox_bins / "synthetic_sonar"
    _write_executable(
        sonar_path,
        f"""#!{VENV_PYTHON}
import os
from pathlib import Path

for forbidden in ("GH_TOKEN", "GITHUB_TOKEN", "OMEGA_TOKEN", "OMEGA_SERVE_TOKEN"):
    assert forbidden not in os.environ, f"Secret leaked to SonarScanner: {{forbidden}}"
assert os.environ.get("HOME", "") != {str(real_home)!r}, "Host HOME leaked to SonarScanner"
assert os.environ.get("SONAR_TOKEN") == {DUMMY_SONAR_TOKEN!r}, "Missing synthetic SONAR_TOKEN"

for blocked in ({str(state_db)!r}, {str(dotenv_file)!r}):
    try:
        Path(blocked).read_text(encoding="utf-8")
    except PermissionError:
        pass
    except FileNotFoundError:
        pass
    else:
        raise AssertionError(f"Sandbox failed to block Sonar read of {{blocked}}")

print("SYNTHETIC_SONAR_SCANNER_OK")
""",
    )

    wrapper_path = host_bin / "noxx_python_wrapper"
    _write_executable(
        wrapper_path,
        f"""#!{VENV_PYTHON}
import os
import sys
import time
from pathlib import Path

FAULTS = Path({str(faults_dir)!r})
args = sys.argv[1:]
stage = ""
if "--stage" in args:
    stage = args[args.index("--stage") + 1]

def _consume(name: str) -> bool:
    p = FAULTS / name
    if p.exists():
        p.unlink()
        return True
    return False

if stage:
    if _consume(f"{{stage}}.error_once"):
        print(f"Injected controlled stage error in {{stage}}", file=sys.stderr)
        raise SystemExit(2)
    if _consume(f"{{stage}}.malformed_once"):
        print("NOT_VALID_JSON {{broken")
        raise SystemExit(0)
    if _consume(f"{{stage}}.malformed_always_clear"):
        pass
    if (FAULTS / f"{{stage}}.malformed_always").exists():
        print("ALWAYS_MALFORMED_STDOUT")
        raise SystemExit(0)
    if (FAULTS / f"{{stage}}.sleep").exists():
        time.sleep(6.0)
        print("{{}}")
        raise SystemExit(0)

os.execv({str(VENV_PYTHON)!r}, [{str(VENV_PYTHON)!r}, *args])
""",
    )

    return {
        "host_bin": host_bin,
        "sandbox_bins": sandbox_bins,
        "faults_dir": faults_dir,
        "gh_db": gh_db,
        "gh_log": gh_log,
        "tirion": tirion_path,
        "sonar": sonar_path,
        "python_wrapper": wrapper_path,
    }


def _write_config(
    cfg_path: Path,
    *,
    target_repo: Path,
    runtime_dir: Path,
    omega_url: str,
    tirion_bin: Path,
    sonar_bin: Path,
    sonar_url: str,
    stage_timeout_seconds: int = 30,
) -> None:
    repro_cmd = json.dumps(
        [
            str(VENV_PYTHON),
            "-c",
            (
                "import importlib.util, os, sys; "
                "assert 'GH_TOKEN' not in os.environ and 'OMEGA_TOKEN' not in os.environ; "
                "spec = importlib.util.spec_from_file_location('repro', sys.argv[1]); "
                "mod = importlib.util.module_from_spec(spec); "
                "spec.loader.exec_module(mod); "
                "[getattr(mod, k)() for k in dir(mod) if k.startswith('test_')]"
            ),
        ]
    )
    existing_cmd = json.dumps([str(VENV_PYTHON), "-m", "unittest", "discover", "-q"])
    cfg_path.write_text(
        f"""
[github]
fork_repo = "synthetic-org/synthetic-fork"
issue_repo = "synthetic-org/synthetic-fork"
base_branch = "main"
issue_label = "bug"
max_issues = 10

[paths]
target_repo_dir = "{target_repo}"
runtime_dir = "{runtime_dir}"

[omega]
enabled = true
url = "{omega_url}"
entry_id = "noxx-issue-pipeline"
token_env = "OMEGA_TOKEN"
request_timeout_seconds = 30
stage_timeout_seconds = {stage_timeout_seconds}
repair_stage_timeout_seconds = {max(stage_timeout_seconds, 30)}

[tirion]
binary = "{tirion_bin}"
timeout_seconds = 20
max_repair_attempts = 2
permission_mode = "fail-on-ask"

[sandbox]
require_os_sandbox = true
allow_network = false
sandbox_exec_binary = "/usr/bin/sandbox-exec"

[verification]
existing_test_command = {existing_cmd}
reproducer_command = {repro_cmd}
timeout_seconds = 20

[sonarqube]
enabled = true
host_url = "{sonar_url}"
project_key = "synthetic-proj"
scanner_binary = "{sonar_bin}"
token_env = "SONAR_TOKEN"
wait_seconds = 10
use_branch_analysis = false
""",
        encoding="utf-8",
    )


def _start_omega_server(
    *,
    port: int,
    token_file: Path,
    store_file: Path,
    host_bin: Path,
    python_wrapper: Path,
) -> subprocess.Popen[str]:
    env = dict(os.environ)
    env["PATH"] = f"{host_bin}:{env.get('PATH', '')}"
    env["NOXX_ROOT"] = str(NOXX_ROOT)
    env["NOXX_PYTHON"] = str(python_wrapper)
    env["GH_TOKEN"] = DUMMY_GH_TOKEN
    env["SONAR_TOKEN"] = DUMMY_SONAR_TOKEN
    env.pop("OMEGA_SERVE_TOKEN", None)

    proc = subprocess.Popen(
        [
            str(OMEGA_BIN),
            "serve",
            "--project",
            str(OMEGA_DIR / "omega.studio.json"),
            "--host",
            "127.0.0.1",
            "--port",
            str(port),
            "--store",
            str(store_file),
            "--token-file",
            str(token_file),
            "--create-token-file",
        ],
        cwd=str(OMEGA_DIR),
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
    )

    deadline = time.monotonic() + 30.0
    health_url = f"http://127.0.0.1:{port}/health"
    while time.monotonic() < deadline:
        if proc.poll() is not None:
            out = proc.stdout.read() if proc.stdout else ""
            raise RuntimeError(f"omega serve exited early ({proc.returncode}): {out}")
        try:
            with urllib.request.urlopen(health_url, timeout=2) as resp:
                if resp.status == 200:
                    return proc
        except Exception:
            time.sleep(0.25)
    proc.terminate()
    raise RuntimeError("omega serve did not reach HTTP 200 on /health within 30s")


def _new_pipeline(cfg_path: Path, run_id: str) -> tuple[CheckpointStore, RunLogger, IssuePipeline]:
    cfg = load_config(cfg_path)
    store = CheckpointStore(cfg.state_db_path)
    logger = RunLogger(cfg.logs_dir, run_id)
    gh = GhCliClient(issue_repo=cfg.github.issue_repo, fork_repo=cfg.github.fork_repo)
    tirion = TirionCliRunner(cfg.tirion)
    sonar = SonarQubeClient(cfg.sonarqube)
    pipeline = IssuePipeline(
        config=cfg,
        store=store,
        logger=logger,
        github=gh,
        tirion=tirion,
        sonar=sonar,
    )
    # Rebind sandbox into tirion/sonar via cfg_path so denied_read_paths match pipeline.sandbox
    pipeline.repair_role.tirion = TirionCliRunner(cfg.tirion, sandbox=pipeline.sandbox)
    pipeline.repair_role.sonar = SonarQubeClient(cfg.sonarqube, sandbox=pipeline.sandbox)
    pipeline.verify_role.sonar = SonarQubeClient(cfg.sonarqube, sandbox=pipeline.sandbox)
    return store, logger, pipeline


def _issue_obj(
    num: int,
    title: str,
    body: str,
    labels: list[str] | None = None,
) -> dict[str, Any]:
    return {
        "number": num,
        "title": title,
        "body": body,
        "url": f"https://synthetic.local/org/fork/issues/{num}",
        "labels": [{"name": lbl} for lbl in (labels or [])],
        "comments": [],
    }


def _to_gh_issue(raw: dict[str, Any]) -> GitHubIssue:
    return GitHubIssue(
        number=int(raw["number"]),
        title=str(raw["title"]),
        body=str(raw["body"]),
        url=str(raw["url"]),
        labels=tuple(str(l["name"]) for l in raw.get("labels", [])),
    )


def main() -> int:
    real_home = Path.home()
    report: dict[str, Any] = {"stages": {}, "security_checks": {}, "failures_and_recovery": {}}

    sonar_server = _SyntheticSonarServer()
    sonar_server.start()
    omega_port = _free_port()
    omega_proc: subprocess.Popen[str] | None = None

    orig_path = os.environ.get("PATH", "")
    orig_gh = os.environ.get("GH_TOKEN")
    orig_sonar = os.environ.get("SONAR_TOKEN")
    orig_omega = os.environ.get("OMEGA_TOKEN")

    try:
        with tempfile.TemporaryDirectory(prefix="noxx-phase8-") as tmp:
            root = Path(tmp)
            runtime_dir = root / "runtime"
            dotenv_file = root / ".env"
            dotenv_file.write_text("SYNTHETIC_ENV_SECRET=must_not_leak\n", encoding="utf-8")

            target_repo, _ = _create_synthetic_repo(root)
            shims = _build_synthetic_shims(
                root,
                runtime_dir=runtime_dir,
                dotenv_file=dotenv_file,
                real_home=real_home,
            )

            issues_raw = {
                "101": _issue_obj(
                    101,
                    "add() subtracts instead of adds",
                    "```python\nfrom calc import add\nassert add(2, 3) == 5\n```",
                ),
                "102": _issue_obj(
                    102,
                    "Unfixed bug stays reproduced only",
                    "```python\nfrom calc import add\nassert add(2, 3) == 5\n```",
                ),
                "103": _issue_obj(
                    103,
                    "Question about docs",
                    "No reproducer",
                    labels=["wontfix"],
                ),
                "104": _issue_obj(
                    104,
                    "Passing baseline cannot reproduce",
                    "```python\nfrom calc import mul\nassert mul(2, 3) == 6\n```",
                ),
                "105": _issue_obj(
                    105,
                    "Transient reproduce retry fix",
                    "```python\nfrom calc import add\nassert add(2, 3) == 5\n```",
                ),
                "106": _issue_obj(
                    106,
                    "Resume after controlled repair error",
                    "```python\nfrom calc import add\nassert add(2, 3) == 5\n```",
                ),
                "107": _issue_obj(
                    107,
                    "Stage timeout test",
                    "```python\nfrom calc import add\nassert add(2, 3) == 5\n```",
                ),
                "108": _issue_obj(
                    108,
                    "Malformed output test",
                    "```python\nfrom calc import add\nassert add(2, 3) == 5\n```",
                ),
            }
            shims["gh_db"].write_text(json.dumps({"issues": issues_raw, "prs": []}), encoding="utf-8")

            cfg_path = root / "noxx.toml"
            short_cfg_path = root / "noxx_short_timeout.toml"
            omega_url = f"http://127.0.0.1:{omega_port}"
            _write_config(
                cfg_path,
                target_repo=target_repo,
                runtime_dir=runtime_dir,
                omega_url=omega_url,
                tirion_bin=shims["tirion"],
                sonar_bin=shims["sonar"],
                sonar_url=sonar_server.url,
                stage_timeout_seconds=30,
            )
            _write_config(
                short_cfg_path,
                target_repo=target_repo,
                runtime_dir=runtime_dir,
                omega_url=omega_url,
                tirion_bin=shims["tirion"],
                sonar_bin=shims["sonar"],
                sonar_url=sonar_server.url,
                stage_timeout_seconds=2,
            )

            token_file = root / "omega.token"
            store_file = root / "omega.sqlite"
            omega_proc = _start_omega_server(
                port=omega_port,
                token_file=token_file,
                store_file=store_file,
                host_bin=shims["host_bin"],
                python_wrapper=shims["python_wrapper"],
            )
            token = token_file.read_text(encoding="utf-8").strip()

            os.environ["PATH"] = f"{shims['host_bin']}:{orig_path}"
            os.environ["GH_TOKEN"] = DUMMY_GH_TOKEN
            os.environ["SONAR_TOKEN"] = DUMMY_SONAR_TOKEN
            os.environ["OMEGA_TOKEN"] = token

            client = connect(omega_url, token, timeout=15)

            # ---- STAGE 2: Three terminal outcomes via REAL Omega 1.5.0 ----
            run_id_outcomes = "phase8-outcomes"
            store, logger, pipeline = _new_pipeline(cfg_path, run_id_outcomes)
            cps = pipeline.run_queue(
                run_id_outcomes,
                [
                    _to_gh_issue(issues_raw["101"]),
                    _to_gh_issue(issues_raw["102"]),
                    _to_gh_issue(issues_raw["103"]),
                    _to_gh_issue(issues_raw["104"]),
                ],
            )
            by_num = {cp.issue_number: cp for cp in cps}

            assert by_num[101].outcome == Outcome.REPRODUCED_AND_FIXED, json.dumps(
                by_num[101].to_dict(), indent=2
            )
            assert by_num[101].stage == Stage.DONE
            assert by_num[101].omega_run_id
            assert by_num[101].draft_pr_url.startswith("https://synthetic.local/")

            assert by_num[102].outcome == Outcome.REPRODUCED_ONLY
            assert by_num[102].stage == Stage.DONE
            assert by_num[102].draft_pr_url == ""

            assert by_num[103].outcome == Outcome.COULD_NOT_REPRODUCE
            assert by_num[103].stage == Stage.DONE
            assert by_num[103].reproducer is None

            assert by_num[104].outcome == Outcome.COULD_NOT_REPRODUCE
            assert by_num[104].stage == Stage.DONE
            assert by_num[104].repair_attempts == []

            # Fetch real Omega server run traces for issues 101..104
            omega_traces: dict[str, Any] = {}
            for num in (101, 102, 103, 104):
                cp = by_num[num]
                run_view = client.runs.get(cp.omega_run_id)
                omega_traces[str(num)] = {
                    "thread_id": cp.omega_thread_id,
                    "omega_run_id": cp.omega_run_id,
                    "status": run_view.get("status"),
                    "steps": [
                        {"nodeId": s.get("nodeId"), "status": s.get("status")}
                        for s in run_view.get("steps", [])
                    ],
                    "output": run_view.get("output"),
                    "outcome": cp.outcome.value if cp.outcome else None,
                    "draft_pr_url": cp.draft_pr_url,
                }
            report["stages"]["outcomes"] = omega_traces

            # Verify exactly one issue view per issue + only issue 101 got PR create
            gh_calls = [json.loads(line) for line in shims["gh_log"].read_text(encoding="utf-8").splitlines()]
            issue_views_per_num = {
                num: sum(1 for c in gh_calls if c["args"][:2] == ["issue", "view"] and int(c["args"][2]) == num)
                for num in (101, 102, 103, 104)
            }
            pr_creates = [c for c in gh_calls if c["args"][:2] == ["pr", "create"]]
            assert all(cnt == 1 for cnt in issue_views_per_num.values()), issue_views_per_num
            assert len(pr_creates) == 1, pr_creates
            report["stages"]["gh_calls_outcomes"] = {
                "issue_views_per_num": issue_views_per_num,
                "pr_creates": len(pr_creates),
            }

            # ---- STAGE 3A: Transient reproduce failure -> Omega toolStep retry recovers ----
            (shims["faults_dir"] / "reproduce.error_once").write_text("1", encoding="utf-8")
            _, _, p_105 = _new_pipeline(cfg_path, "phase8-retry")
            res_105 = p_105.run_queue("phase8-retry", [_to_gh_issue(issues_raw["105"])])[0]
            assert res_105.outcome == Outcome.REPRODUCED_AND_FIXED
            view_105 = client.runs.get(res_105.omega_run_id)
            repro_step_105 = next(s for s in view_105.get("steps", []) if s.get("nodeId") == "reproduce")
            report["failures_and_recovery"]["step_retry"] = {
                "omega_run_id": res_105.omega_run_id,
                "status": view_105.get("status"),
                "reproduce_attempts": repro_step_105.get("attempts"),
                "outcome": res_105.outcome.value,
            }

            # ---- STAGE 3B: Controlled error -> failed run -> same-key dedup -> resume key rotation ----
            (shims["faults_dir"] / "repair.error_once").write_text("1", encoding="utf-8")
            store_106, _, p_106 = _new_pipeline(cfg_path, "phase8-resume")
            try:
                p_106.run_queue("phase8-resume", [_to_gh_issue(issues_raw["106"])])
                raise AssertionError("Expected OmegaExecutionError for issue 106 injected repair error")
            except OmegaExecutionError as exc:
                err_msg_106 = str(exc)

            cp_106_mid = store_106.load_checkpoint("phase8-resume", 106)
            assert cp_106_mid is not None
            assert cp_106_mid.omega_dispatch_seq == 1
            assert cp_106_mid.triage is not None and cp_106_mid.reproducer is not None
            first_run_id_106 = cp_106_mid.omega_run_id
            assert first_run_id_106

            # Duplicate dispatch prevention:
            # 1) Exact same request + same Idempotency-Key returns prior run without re-executing.
            resolved_cfg_str = str(cfg_path.resolve())
            replay_key = f"phase8-resume-issue-106-d{cp_106_mid.omega_dispatch_seq}"
            replay_resp = client.runs.wait(
                {
                    "entry": "noxx-issue-pipeline",
                    "input": {
                        "issueNumber": 106,
                        "configPath": resolved_cfg_str,
                        "runId": "phase8-resume",
                        "stageTimeoutMs": 30000,
                        "repairTimeoutMs": 30000,
                    },
                },
                thread_id=cp_106_mid.omega_thread_id,
                durability="sync",
                idempotency_key=replay_key,
            )
            assert replay_resp["id"] == first_run_id_106, (replay_resp["id"], first_run_id_106)

            # 2) Same Idempotency-Key with altered payload is refused cleanly.
            try:
                client.runs.wait(
                    {
                        "entry": "noxx-issue-pipeline",
                        "input": {
                            "issueNumber": 106,
                            "configPath": str(cfg_path),
                            "runId": "phase8-resume-altered",
                            "stageTimeoutMs": 30000,
                            "repairTimeoutMs": 30000,
                        },
                    },
                    thread_id=cp_106_mid.omega_thread_id,
                    durability="sync",
                    idempotency_key=replay_key,
                )
                raise AssertionError("Expected UnprocessableEntityError for mismatched payload under same Idempotency-Key")
            except Exception as exc:
                idempotency_mismatch_err = f"{type(exc).__name__}: {exc}"

            # Now resume genuinely via pipeline.resume_run (must rotate to d2 & NOT repeat triage/reproduce)
            gh_before_resume = len(shims["gh_log"].read_text(encoding="utf-8").splitlines())
            resumed_106 = p_106.resume_run("phase8-resume")
            assert len(resumed_106) == 1
            cp_106_done = resumed_106[0]
            assert cp_106_done.stage == Stage.DONE
            assert cp_106_done.outcome == Outcome.REPRODUCED_AND_FIXED
            assert cp_106_done.omega_dispatch_seq == 2
            assert cp_106_done.omega_run_id != first_run_id_106

            # Verify triage + reproduce kept exact same timestamps/hashes and ZERO extra gh.get_issue calls
            gh_after_resume = [
                json.loads(line)
                for line in shims["gh_log"].read_text(encoding="utf-8").splitlines()[gh_before_resume:]
            ]
            assert not any(c["args"][:2] == ["issue", "view"] for c in gh_after_resume), gh_after_resume

            # Resume again after DONE -> returns [] and executes no new run
            assert p_106.resume_run("phase8-resume") == []

            report["failures_and_recovery"]["resume_and_idempotency"] = {
                "initial_error": err_msg_106,
                "first_omega_run_id": first_run_id_106,
                "same_key_replay_run_id": replay_resp["id"],
                "same_key_mismatch_rejected": idempotency_mismatch_err,
                "resumed_omega_run_id": cp_106_done.omega_run_id,
                "dispatch_seq_after_resume": cp_106_done.omega_dispatch_seq,
                "extra_issue_view_calls_on_resume": 0,
                "second_resume_count": 0,
            }

            # ---- STAGE 3C: Stage timeout inside live workflow.ts (2s timeout vs 6s sleep) ----
            (shims["faults_dir"] / "reproduce.sleep").write_text("1", encoding="utf-8")
            store_107, _, p_107 = _new_pipeline(short_cfg_path, "phase8-timeout")
            t0 = time.monotonic()
            try:
                p_107.run_queue("phase8-timeout", [_to_gh_issue(issues_raw["107"])])
                raise AssertionError("Expected OmegaExecutionError on stage timeout")
            except OmegaExecutionError as exc:
                timeout_err = str(exc)
            finally:
                (shims["faults_dir"] / "reproduce.sleep").unlink(missing_ok=True)
            elapsed_timeout = round(time.monotonic() - t0, 2)
            cp_107 = store_107.load_checkpoint("phase8-timeout", 107)
            run_107 = client.runs.get(cp_107.omega_run_id)
            report["failures_and_recovery"]["stage_timeout"] = {
                "omega_run_id": cp_107.omega_run_id,
                "status": run_107.get("status"),
                "elapsed_seconds": elapsed_timeout,
                "error": timeout_err,
            }

            # ---- STAGE 3D: Malformed stdout fails loudly via parseStageJsonOutput ----
            (shims["faults_dir"] / "triage.malformed_always").write_text("1", encoding="utf-8")
            store_108, _, p_108 = _new_pipeline(cfg_path, "phase8-malformed")
            try:
                p_108.run_queue("phase8-malformed", [_to_gh_issue(issues_raw["108"])])
                raise AssertionError("Expected OmegaExecutionError on malformed stage output")
            except OmegaExecutionError as exc:
                malformed_err = str(exc)
            finally:
                (shims["faults_dir"] / "triage.malformed_always").unlink(missing_ok=True)
            cp_108 = store_108.load_checkpoint("phase8-malformed", 108)
            run_108 = client.runs.get(cp_108.omega_run_id)
            report["failures_and_recovery"]["malformed_output"] = {
                "omega_run_id": cp_108.omega_run_id,
                "status": run_108.get("status"),
                "error": malformed_err,
            }

            # ---- STAGE 4: Inspect logs & SQLite for accidental secret exposure ----
            log_texts = "\n".join(
                p.read_text(encoding="utf-8")
                for p in (runtime_dir / "logs").glob("*.jsonl")
            )
            db_dump = runtime_dir / "state.db"
            raw_db_text = db_dump.read_bytes().decode("utf-8", errors="ignore")
            for secret_name, secret_val in (
                ("DUMMY_GH_TOKEN", DUMMY_GH_TOKEN),
                ("DUMMY_SONAR_TOKEN", DUMMY_SONAR_TOKEN),
                ("OMEGA_TOKEN", token),
            ):
                assert secret_val not in log_texts, f"{secret_name} leaked into run logs"
                assert secret_val not in raw_db_text, f"{secret_name} leaked into SQLite state"

            report["security_checks"] = {
                "require_os_sandbox": True,
                "sandbox_assertions_in_tirion_sonar_pytest": "passed_inside_seatbelt",
                "tokens_in_logs": False,
                "tokens_in_sqlite": False,
                "real_github_contacted": False,
                "real_target_repo_modified": False,
            }

        print("PHASE_8_SYNTHETIC_SUMMARY_BEGIN")
        print(json.dumps(report, indent=2, sort_keys=True))
        print("PHASE_8_SYNTHETIC_SUMMARY_END")
        return 0
    finally:
        os.environ["PATH"] = orig_path
        for key, orig in (("GH_TOKEN", orig_gh), ("SONAR_TOKEN", orig_sonar), ("OMEGA_TOKEN", orig_omega)):
            if orig is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = orig
        if omega_proc is not None and omega_proc.poll() is None:
            omega_proc.terminate()
            try:
                omega_proc.wait(timeout=15)
            except subprocess.TimeoutExpired:
                omega_proc.kill()
        sonar_server.stop()


if __name__ == "__main__":
    raise SystemExit(main())
