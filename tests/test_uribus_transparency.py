# SPDX-License-Identifier: Apache-2.0
from __future__ import annotations

import io
import json
import secrets
import shutil
import subprocess
import sys
import unittest
from contextlib import redirect_stdout
from pathlib import Path

from multigit import FORBIDDEN_URIS, SUPPORTED_URIS, cli, invoke_uri

REPO_ROOT = Path(__file__).resolve().parents[1]


def _make_recovery_dir(prefix: str) -> Path:
    d = REPO_ROOT / ".subactor" / "recovery" / f"{prefix}-{secrets.token_hex(4)}"
    d.mkdir(parents=True, exist_ok=True)
    return d


def _cleanup_recovery_dir(d: Path) -> None:
    shutil.rmtree(d, ignore_errors=True)
    for parent in (REPO_ROOT / ".subactor" / "recovery", REPO_ROOT / ".subactor"):
        try:
            if parent.is_dir() and not any(parent.iterdir()):
                parent.rmdir()
        except OSError:
            pass


class MultiGitUriBusTests(unittest.TestCase):
    def test_uribus_autonomy_profile_validates_with_wellman(self) -> None:
        profile_path = REPO_ROOT / "contracts" / "uribus-autonomy.profile.v1.json"
        self.assertTrue(profile_path.is_file())
        data = json.loads(profile_path.read_text(encoding="utf-8"))
        self.assertEqual(data["schema"], "wellmanifest.logs/uribus-autonomy-profile/v1")
        self.assertFalse(data["autonomyBoundaries"]["busGrantsExecutionAuthority"])
        self.assertFalse(data["autonomyBoundaries"]["busGrantsLeaseAuthority"])
        self.assertFalse(data["autonomyBoundaries"]["busGrantsMergeAuthority"])

        wellman_src = Path("/home/tom/github/wellmanifest/wellman/src")
        if wellman_src.is_dir():
            if str(wellman_src) not in sys.path:
                sys.path.insert(0, str(wellman_src))
            from wellman.uribus_check import validate_uribus_autonomy_profile  # type: ignore

            findings = validate_uribus_autonomy_profile(REPO_ROOT)
            self.assertEqual(findings, [], f"Unexpected wellman findings: {findings}")

    def test_plan_to_log_pairing_redaction_forges_workspace_and_negative_boundaries(self) -> None:
        self.assertIn("proc://uribus/brief/get", FORBIDDEN_URIS)
        self.assertIn("proc://uribus/system/ping", SUPPORTED_URIS)
        self.assertIn("proc://multigit/forges/list", SUPPORTED_URIS)

        td = _make_recovery_dir("uribus-test")
        try:
            ws = td / "ws"
            repo_dir = ws / "github.com" / "multigit-com" / "python"
            repo_dir.mkdir(parents=True)
            subprocess.run(["git", "init", "-q", str(repo_dir)], check=True)
            ledger = td / "uribus-ledger.ndjson"

            with self.assertRaises(PermissionError):
                invoke_uri("proc://uribus/brief/get", {}, workspace_root=ws, ledger_path=ledger)
            with self.assertRaises(ValueError):
                invoke_uri("proc://multigit/unknown/op", {}, workspace_root=ws, ledger_path=ledger)

            ping = invoke_uri(
                "proc://uribus/system/ping",
                {
                    "api_key": "SYNTHETIC_VALUE_TO_REDACT_A",
                    "password": "SYNTHETIC_VALUE_TO_REDACT_B",
                    "nested": {"token": "SYNTHETIC_VALUE_TO_REDACT_C"},
                },
                workspace_root=ws,
                trace_id="ub_multigit_trace_01",
                ledger_path=ledger,
            )
            self.assertTrue(ping["ok"])
            self.assertEqual(ping["trace_id"], "ub_multigit_trace_01")
            self.assertTrue(ping["plan_to_log_paired"])
            self.assertFalse(ping["result"]["bus_grants_execution_authority"])
            self.assertFalse(ping["result"]["bus_grants_lease_authority"])
            self.assertFalse(ping["result"]["bus_grants_merge_authority"])

            forges = invoke_uri("proc://multigit/forges/list", {}, workspace_root=ws, ledger_path=ledger)
            self.assertGreaterEqual(len(forges["result"]["forges"]), 7)

            resolved = invoke_uri(
                "proc://multigit/workspace/resolve",
                {"target": "github.com/multigit-com/www"},
                workspace_root=ws,
                ledger_path=ledger,
            )
            self.assertEqual(resolved["result"]["canonical_path"], "github.com/multigit-com/www")
            self.assertEqual(resolved["result"]["local_path"], str(ws / "github.com/multigit-com/www"))

            scanned = invoke_uri("proc://multigit/workspace/scan", {}, workspace_root=ws, ledger_path=ledger)
            self.assertEqual(len(scanned["result"]["repositories"]), 1)
            self.assertEqual(scanned["result"]["repositories"][0]["layout"], "domain-org-project")

            ws_status = invoke_uri("proc://multigit/workspace/status", {"org": "multigit-com"}, workspace_root=ws, ledger_path=ledger)
            self.assertTrue(ws_status["plan_to_log_paired"])
            self.assertEqual(ws_status["result"]["count"], 1)
            self.assertEqual(ws_status["result"]["canonical"], 1)

            repos_status = invoke_uri("proc://multigit/repos/status", {}, workspace_root=ws, ledger_path=ledger)
            self.assertTrue(repos_status["plan_to_log_paired"])
            self.assertEqual(repos_status["result"]["count"], 1)

            (repo_dir / "onedev.planfile.yaml").write_text("integrations: {}\n", encoding="utf-8")
            pf_uri = invoke_uri("proc://multigit/repos/planfile", {"org": "multigit-com"}, workspace_root=ws, ledger_path=ledger)
            self.assertTrue(pf_uri["plan_to_log_paired"])
            self.assertEqual(pf_uri["result"]["count"], 1)
            self.assertEqual(pf_uri["result"]["planfile_enabled"], 1)
            self.assertEqual(pf_uri["result"]["repositories"][0]["planfile_configs"], ["onedev.planfile.yaml"])

            # Include one failing invocation to confirm error logs still pair plan->log 1:1
            with self.assertRaises(ValueError):
                invoke_uri("proc://multigit/workspace/resolve", {"target": "../bad"}, workspace_root=ws, ledger_path=ledger)

            metrics = invoke_uri("proc://uribus/metrics/plan-to-log", {}, workspace_root=ws, ledger_path=ledger)
            self.assertGreaterEqual(metrics["result"]["plan_count"], 5)
            self.assertEqual(metrics["result"]["log_count"], metrics["result"]["plan_count"])
            self.assertEqual(metrics["result"]["ratio"], 1.0)

            raw_ledger = ledger.read_text(encoding="utf-8")
            self.assertNotIn("SYNTHETIC_VALUE_TO_REDACT_A", raw_ledger)
            self.assertNotIn("SYNTHETIC_VALUE_TO_REDACT_B", raw_ledger)
            self.assertNotIn("SYNTHETIC_VALUE_TO_REDACT_C", raw_ledger)
            self.assertIn("[REDACTED]", raw_ledger)
        finally:
            _cleanup_recovery_dir(td)

    def test_cli_uri_catalog_and_invoke(self) -> None:
        td = _make_recovery_dir("uribus-cli-test")
        try:
            ledger = td / "cli-ledger.ndjson"
            buf_cat = io.StringIO()
            with redirect_stdout(buf_cat):
                rc_cat = cli.main(["uri", "catalog"])
            self.assertEqual(rc_cat, 0)
            cat = json.loads(buf_cat.getvalue())
            self.assertTrue(cat["ok"])
            self.assertFalse(cat["bus_grants_authority"])
            self.assertEqual(len(cat["supported_uris"]), 9)
            self.assertIn("proc://multigit/forges/list", cat["supported_uris"])
            self.assertIn("proc://multigit/repos/planfile", cat["supported_uris"])

            buf_inv = io.StringIO()
            with redirect_stdout(buf_inv):
                rc_inv = cli.main(
                    [
                        "uri",
                        "invoke",
                        "proc://uribus/system/ping",
                        "--root",
                        str(td),
                        "--trace-id",
                        "ub_cli_smoke_01",
                        "--ledger",
                        str(ledger),
                    ]
                )
            self.assertEqual(rc_inv, 0)
            inv = json.loads(buf_inv.getvalue())
            self.assertTrue(inv["ok"])
            self.assertEqual(inv["trace_id"], "ub_cli_smoke_01")
            self.assertTrue(inv["plan_to_log_paired"])

            buf_bad = io.StringIO()
            with redirect_stdout(buf_bad):
                rc_bad = cli.main(["uri", "invoke", "proc://uribus/brief/get"])
            self.assertEqual(rc_bad, 1)
            bad = json.loads(buf_bad.getvalue())
            self.assertFalse(bad["ok"])
            self.assertEqual(bad["error"], "PermissionError")
        finally:
            _cleanup_recovery_dir(td)

    def test_layout_srp_split_and_uribus_profile(self) -> None:
        from multigit import layout, layout_coords, layout_ops

        self.assertIs(layout.parse_coordinate, layout_coords.parse_coordinate)
        self.assertIs(layout.workspace_status, layout_ops.workspace_status)
        pkg_dir = Path(layout.__file__).resolve().parent
        self.assertLessEqual(len((pkg_dir / "layout.py").read_text(encoding="utf-8").splitlines()), 280)
        self.assertLessEqual(len((pkg_dir / "layout_coords.py").read_text(encoding="utf-8").splitlines()), 230)
        self.assertLessEqual(len((pkg_dir / "layout_ops.py").read_text(encoding="utf-8").splitlines()), 280)

        profile = Path(__file__).resolve().parents[1] / ".governance" / "uribus-autonomy.profile.v1.json"
        self.assertTrue(profile.is_file())
        data = json.loads(profile.read_text(encoding="utf-8"))
        self.assertEqual(data["schema"], "wellmanifest.logs/uribus-autonomy-profile/v1")


if __name__ == "__main__":
    unittest.main()
