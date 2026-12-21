"""Phase 1 final sprint: NFD export, U4 accumulation and orphan journal, neutral attributes,
forbidden git subcommands, `.github/` review routing, U8 network policy, U9 Tirion pinning, U10 refusal.

Unit and real-git tests. The real-Seatbelt boundary evidence lives in scripts/phase1_acceptance.py.
"""
from __future__ import annotations

import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parent / "fixtures"))

import _u0_support as U  # noqa: E402
import hostile_outputs as HC  # noqa: E402
from _u0_support import G  # noqa: E402

from noxx import sandbox as SB  # noqa: E402
from noxx.config import TirionConfig  # noqa: E402
from noxx.publication_errors import PublicationIntegrityError  # noqa: E402
from noxx.sandbox import ExecutionProfile, NetworkPolicy, SandboxRunner  # noqa: E402
from noxx.tirion_runner import PINNED_TIRION_SETTINGS, TirionCliRunner  # noqa: E402


def _tmp(test: unittest.TestCase) -> Path:
    d = tempfile.TemporaryDirectory(prefix="noxx-fs-")
    test.addCleanup(d.cleanup)
    return U.assert_scratch(Path(d.name))


class NfdExportTests(unittest.TestCase):
    def test_B_cs_export_of_an_nfd_baseline_name_reproduces_exactly(self) -> None:
        root = U.volume("cs")
        corpus = {HC.NFD_CAFE: (0o644, b"nfd\n"), "README.md": (0o644, b"r\n")}
        _host, ws, base = U.prepare(root, corpus)
        snap = G.capture_worktree_snapshot(ws, include_artifacts=False)
        export = G.export_snapshot(ws, snap, U.volume("cs"), label="verify")  # previously refused
        self.addCleanup(G.remove_export, export)
        self.assertEqual((export / HC.NFD_CAFE).read_bytes(), b"nfd\n")
        self.assertEqual(G.list_changed_files(export), [])

    def test_collision_checks_still_refuse_nfc_nfd_pairs(self) -> None:
        with self.assertRaises(Exception):
            G.build_candidate_commit(*U.prepare(_tmp(self), HC.P0C_BASELINE)[::2],
                                     {HC.NFC_CAFE: ("100644", b"a"), HC.NFD_CAFE: ("100644", b"b")})


class CandidateAccumulationTests(unittest.TestCase):
    def test_imports_accumulate_into_the_candidate_ref_and_publication_requires_it(self) -> None:
        root = _tmp(self)
        host, ws, base = U.prepare(root, HC.P0C_BASELINE)
        cref = "refs/noxx/candidates/issue-7"
        (ws / "src/app.py").write_bytes(b"x = 2\n")
        c1 = G.record_candidate(ws)
        (ws / "src/new.py").write_bytes(b"n\n")
        c2 = G.record_candidate(ws)
        self.assertNotEqual(c1, c2)
        self.assertEqual(G._run_git(["rev-parse", cref], cwd=ws).stdout.strip(), c2)
        self.assertEqual(U.blob_at(ws, c2, "src/app.py"), b"x = 2\n")
        # A change that bypasses accumulation is refused at publication; refs stay put.
        (ws / "src/sneaky.py").write_bytes(b"s\n")
        with self.assertRaises(PublicationIntegrityError):
            U.production_commit(ws, host, base)
        self.assertEqual(G.head_commit(ws), base)
        (ws / "src/sneaky.py").unlink()
        sha = U.production_commit(ws, host, base)
        self.assertEqual(G._run_git(["rev-parse", cref], cwd=ws).stdout.strip(), sha)

    def test_reverting_everything_removes_the_candidate_ref(self) -> None:
        _host, ws, _base = U.prepare(_tmp(self), HC.P0C_BASELINE)
        (ws / "src/app.py").write_bytes(b"x = 2\n")
        G.record_candidate(ws)
        (ws / "src/app.py").write_bytes(HC.P0C_BASELINE["src/app.py"][1])
        self.assertIsNone(G.record_candidate(ws))
        self.assertEqual(G._run_git(["rev-parse", "-q", "--verify", "refs/noxx/candidates/issue-7"], cwd=ws,
                                    check=False).stdout.strip(), "")


class OrphanJournalTests(unittest.TestCase):
    def test_orphan_is_journalled_and_blocks_later_publication(self) -> None:
        import test_phase_1_u0_security_regressions as T0
        from noxx.publication_errors import ManualReviewRequiredError
        from noxx.publisher import JOURNAL_ORPHAN_LOCAL_COMMIT, publish_verified_change
        import test_phase_12_2_8 as t1228
        from _publication_fakes import InMemoryPushTransport

        t = T0.LeftoverCommitTests("test_orphan_local_commit_is_routed_to_manual_review")
        t.addCleanup = self.addCleanup  # type: ignore[method-assign]
        fx, _gh, transport, orphan, err = t._orphan_fixture()
        self.assertIsInstance(err, ManualReviewRequiredError)
        j = fx.store.get_journal(fx.run_id, 1, JOURNAL_ORPHAN_LOCAL_COMMIT)
        self.assertIsNotNone(j)
        self.assertEqual(j["commit_sha"], orphan)
        with self.assertRaises(ManualReviewRequiredError):  # a resumed run stays blocked
            publish_verified_change(t1228._request(fx, t1228._RecordingGitHub(), InMemoryPushTransport()))
        self.assertEqual(transport.pushes, [])


class NeutralAttributesTests(unittest.TestCase):
    def test_in_tree_hostile_attributes_are_overridden_for_status_and_check_attr(self) -> None:
        _host, ws, _base = U.prepare(_tmp(self), HC.P0C_BASELINE)
        (ws / ".gitattributes").write_bytes(b"* filter=evil text eol=crlf ident working-tree-encoding=UTF-16\n")
        git_dir, wt = G._resolve_workspace_git(ws)
        out = G._run_git(["check-attr", "filter", "text", "ident", "eol", "working-tree-encoding", "--", "src/app.py"],
                         cwd=ws, git_dir=git_dir, work_tree=wt).stdout
        self.assertIn("filter: unset", out)
        self.assertIn("text: unset", out)
        self.assertIn("ident: unset", out)
        self.assertIn("working-tree-encoding: unset", out)
        self.assertEqual(G.list_changed_files(ws), [".gitattributes"])  # no phantom conversions elsewhere


class ForbiddenGitTests(unittest.TestCase):
    def test_interceptor_refuses_checkout_like_subcommands(self) -> None:
        root = _tmp(self)
        for args in (["checkout", "HEAD"], ["-c", "x=y", "checkout", "."], ["stash"], ["archive", "HEAD"],
                     ["reset", "--hard"], ["read-tree", "-u", "HEAD"], ["clone", "a", "b"], ["restore", "."],
                     ["switch", "main"], ["checkout-index", "-a"]):
            with self.assertRaises(PublicationIntegrityError, msg=args):
                G._run_git(args, cwd=root)
        G._assert_allowed_git_args(["clone", "--no-checkout", "a", "b"])
        G._assert_allowed_git_args(["read-tree", "HEAD"])


class NetworkPolicyTests(unittest.TestCase):
    def setUp(self) -> None:
        root = _tmp(self)
        self.wt = root / "wt"
        self.wt.mkdir()
        self.runner = SandboxRunner(root / "home", require_os_sandbox=True, tirion_home=root / "th")

    def _prof(self, profile: ExecutionProfile, net: object = None) -> str:
        kw = {} if net is None else {"allow_network_override": net}
        return self.runner.build_macos_seatbelt_profile(worktree_dir=self.wt, profile=profile, **kw)  # type: ignore[arg-type]

    def test_profiles_never_contain_broad_network_rules(self) -> None:
        for profile in ExecutionProfile:
            for net in (None, True, False, NetworkPolicy((9000,))):
                text = self._prof(profile, net)
                self.assertNotIn("(allow network*)", text)
                self.assertNotIn("local ip", text)
                SB.assert_profile_is_safe(text, real_tirion_dir=Path.home() / "Library" / "Application Support" / "Tirion")
        self.assertIn('(allow network-outbound (remote ip "localhost:9000"))',
                      self._prof(ExecutionProfile.TIRION, NetworkPolicy((9000,))))

    def test_policy_construction(self) -> None:
        self.assertEqual(NetworkPolicy.for_loopback_url("http://localhost:9000").loopback_ports, (9000,))
        self.assertEqual(NetworkPolicy.for_loopback_url("https://sonarcloud.io").loopback_ports, ())
        with self.assertRaises(SB.SandboxIsolationError):
            NetworkPolicy((0,))
        with self.assertRaises(SB.SandboxIsolationError):
            SB.assert_profile_is_safe('(allow network-outbound (remote ip "*:443"))', real_tirion_dir=Path("/x"))
        with self.assertRaises(SB.SandboxIsolationError):
            SandboxRunner(self.wt.parent / "h2", require_os_sandbox=True, allow_network=True
                          ).build_macos_seatbelt_profile(worktree_dir=self.wt)

    def test_no_call_site_requests_unrestricted_network(self) -> None:
        src = Path(__file__).resolve().parents[1] / "src" / "noxx"
        hits = [f"{p.name}:{n}" for p in src.rglob("*.py") for n, line in enumerate(p.read_text().splitlines(), 1)
                if "allow_network_override=True" in line]
        self.assertEqual(hits, [])


class TirionPinningAndRefusalTests(unittest.TestCase):
    def test_host_execution_is_refused_before_any_process(self) -> None:
        root = _tmp(self)
        runner = SandboxRunner(root / "home", require_os_sandbox=True, tirion_home=root / "th")
        with patch.object(SandboxRunner, "run", side_effect=AssertionError("a process was started")):
            res = TirionCliRunner(TirionConfig(binary="/usr/bin/true"), runner, tirion_home=root / "th").run_repair(
                worktree_dir=root, prompt="p", attempt=1)
        self.assertEqual((res.classification, res.accepted, res.outcome),
                         ("TIRION_UNAVAILABLE_ON_HOST", False, "tirion_unavailable_on_host"))

    def test_environment_is_an_allowlist_and_settings_are_pinned(self) -> None:
        root = _tmp(self)
        runner = TirionCliRunner(TirionConfig(host_execution="test-double"),
                                 SandboxRunner(root / "home", require_os_sandbox=False, tirion_home=root / "th"),
                                 tirion_home=root / "th")
        ambient = {"TIRION_TELEMETRY_ENDPOINT": "http://192.0.2.1", "TIRION_MODELS_URL": "http://192.0.2.1/",
                   "TIRION_SANDBOX": "off", "TIRION_WEB_EXA_API_KEY_ENV": "EXA", "GH_TOKEN": "x"}
        with patch.dict(os.environ, ambient):
            env = runner.build_env()
        self.assertFalse(set(ambient) & set(env))
        sha = runner.write_pinned_settings(root / "th")
        self.assertEqual(len(sha), 64)
        text = (root / "th" / ".tirion" / "user-settings.toml").read_text()
        self.assertTrue(text.startswith(PINNED_TIRION_SETTINGS))
        for needle in ("[telemetry]\nenabled = false", "check_enabled = false", 'mode = "required"',
                       "[web_search]\nenabled = false", "uploads_enabled = false"):
            self.assertIn(needle, text)

    def test_repair_never_imports_a_rejected_run(self) -> None:
        from noxx.roles.repair import RepairRole
        from noxx.tirion_runner import TirionRunResult

        role = RepairRole.__new__(RepairRole)
        role.tirion = type("T", (), {"run_repair": lambda self, **k: TirionRunResult(
            exit_code=0, outcome="cli_completed", final_text="", accepted=False, classification="TOOL_ERROR")})()
        host, ws, _base = U.prepare(_tmp(self), HC.P0C_BASELINE)
        role.config = type("C", (), {"paths": type("P", (), {"runtime_dir": ws.parent.parent})(),
                                     "state_db_path": ws.parent.parent / "s.db"})()
        with patch.object(G, "import_export_changes", side_effect=AssertionError("imported")):
            with patch("noxx.roles.repair.import_export_changes", side_effect=AssertionError("imported")):
                res = role._run_agent_in_repair_workspace(ws, prompt="p", attempt=1, issue_number=7)
        self.assertEqual(res.classification, "TOOL_ERROR")


if __name__ == "__main__":
    unittest.main()
