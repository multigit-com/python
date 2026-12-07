# SPDX-License-Identifier: Apache-2.0
from __future__ import annotations

import hashlib
import importlib.util
import io
import json
import secrets
import shutil
import subprocess
import tarfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from typing import Any
from unittest.mock import patch

from multigit import SUPPORTED_PLESK_TELLMESH_OPS, build_tellmesh_plesk_device_config, cli, execute_tellmesh_op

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


def _git(cwd: Path, *args: str) -> str:
    return subprocess.run(["git", "-C", str(cwd), *args], capture_output=True, text=True, check=True).stdout.strip()


def _init_deploy_repo(ws: Path) -> tuple[Path, str]:
    repo = ws / "github.com" / "acme" / "site"
    repo.parent.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-q", "-b", "main", str(repo)], check=True)
    _git(repo, "config", "user.name", "Test")
    _git(repo, "config", "user.email", "test@example.org")
    (repo / "scripts").mkdir()
    (repo / "scripts" / "deploy.jsonl").write_text(
        json.dumps({"domain": "cotermin.com", "source_dir": ".", "exclude": ["scripts", "scripts/*", "README.md"]}) + "\n",
        encoding="utf-8",
    )
    (repo / "index.php").write_text("<?php echo 'ok';\n", encoding="utf-8")
    (repo / "index.html").write_text("<h1>cotermin</h1>\n", encoding="utf-8")
    (repo / "README.md").write_text("# ignored\n", encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-q", "-m", "site v1")
    commit = _git(repo, "rev-parse", "HEAD")
    # Uncommitted file in working directory must NEVER enter plesk.plan / plesk.deploy tarballs.
    (repo / "dirty-uncommitted.php").write_text("<?php echo 'leaked';\n", encoding="utf-8")
    return repo, commit


class TellmeshPleskTests(unittest.TestCase):
    def test_plesk_plan_exports_only_committed_tree_and_excludes_dirty_files(self) -> None:
        td = _make_recovery_dir("plesk-plan")
        try:
            ws = td / "ws"
            _, commit = _init_deploy_repo(ws)
            res = execute_tellmesh_op("plesk.plan", {"repo": "acme/site", "ref": commit}, workspace_root=ws)
            self.assertTrue(res["ok"])
            self.assertTrue(res["dry_run"])
            self.assertEqual(res["domain"], "cotermin.com")
            self.assertEqual(res["commit"], commit)
            self.assertEqual(res["files"], ["index.html", "index.php"])
            self.assertEqual(res["files_planned"], 2)
            self.assertEqual(len(res["payload_sha256"]), 64)
        finally:
            _cleanup_recovery_dir(td)

    def test_plesk_deploy_rejects_bad_inputs_and_supports_dry_run(self) -> None:
        td = _make_recovery_dir("plesk-reject")
        try:
            ws = td / "ws"
            _, commit = _init_deploy_repo(ws)
            with self.assertRaises(PermissionError):
                execute_tellmesh_op("plesk.deploy", {"repo": "acme/site", "ref": commit, "ticket": "ticket-015", "api_key": "x"}, workspace_root=ws)
            with self.assertRaisesRegex(ValueError, "40-hex"):
                execute_tellmesh_op("plesk.deploy", {"repo": "acme/site", "ref": "main", "ticket": "ticket-015"}, workspace_root=ws)
            with self.assertRaisesRegex(ValueError, "ticket"):
                execute_tellmesh_op("plesk.deploy", {"repo": "acme/site", "ref": commit, "ticket": "bad"}, workspace_root=ws)
            with self.assertRaisesRegex(ValueError, "domain mismatch"):
                execute_tellmesh_op("plesk.deploy", {"repo": "acme/site", "ref": commit, "ticket": "ticket-015", "domain": "other.example"}, workspace_root=ws)
            with self.assertRaisesRegex(ValueError, "payload_sha256 mismatch"):
                execute_tellmesh_op(
                    "plesk.deploy",
                    {"repo": "acme/site", "ref": commit, "ticket": "ticket-015", "expected_payload_sha256": "0" * 64, "dry_run": True},
                    workspace_root=ws,
                )
            dry = execute_tellmesh_op(
                "plesk.deploy",
                {"repo": "acme/site", "ref": commit, "ticket": "ticket-015", "dry_run": True},
                workspace_root=ws,
            )
            self.assertTrue(dry["ok"] and dry["dry_run"] and not dry["executed"])
        finally:
            _cleanup_recovery_dir(td)

    def test_plesk_deploy_live_with_lockerless_ssh_ca_and_ops_receipt_verification(self) -> None:
        td = _make_recovery_dir("plesk-deploy")
        try:
            ws = td / "ws"
            repo, commit = _init_deploy_repo(ws)
            calls: list[dict[str, Any]] = []

            def fake_runner(argv: list[str], **kw: Any) -> Any:
                calls.append({"argv": argv, "input": kw.get("input")})
                if len(calls) == 1:
                    out_dir = Path(argv[argv.index("--out") + 1])
                    self.assertTrue(out_dir.is_dir())
                    (out_dir / "id_ed25519").write_text("DUMMY_KEY", encoding="utf-8")
                    (out_dir / "id_ed25519-cert.pub").write_text("DUMMY_CERT", encoding="utf-8")
                    return subprocess.CompletedProcess(argv, 0, stdout="CERT issued caSource=lockerless:plesk-ssh-ca\n", stderr="")
                payload = kw["input"]
                assert isinstance(payload, (bytes, bytearray))
                with tarfile.open(fileobj=io.BytesIO(payload), mode="r:gz") as tf:
                    names = sorted(m.name for m in tf.getmembers())
                    self.assertEqual(names, ["index.html", "index.php"])
                sha = hashlib.sha256(payload).hexdigest()
                receipt_line = json.dumps({"schema": "ecosys.ops-receipt/v1", "action": "deploy", "domain": "cotermin.com", "payloadSha256": sha})
                return subprocess.CompletedProcess(argv, 0, stdout=b"ok\n" + receipt_line.encode() + b"\n", stderr=b"")

            with patch("multigit.tellmesh_plesk._find_ssh_cert_tool", return_value="ecosys-ssh-cert"):
                res = execute_tellmesh_op(
                    "plesk.deploy",
                    {"repo": "acme/site", "ref": commit, "ticket": "ticket-015"},
                    workspace_root=ws,
                    runner=fake_runner,
                )
            self.assertTrue(res["ok"] and res["executed"])
            self.assertEqual(res["ca_source"], "lockerless:plesk-ssh-ca")
            self.assertEqual(res["ops_receipt"]["payloadSha256"], res["payload_sha256"])
            self.assertIn("--ca-from-lockerless", calls[0]["argv"])
            self.assertIn("cotermin.com", calls[0]["argv"])
            self.assertEqual(calls[1]["argv"][-1], "deploy@prototypowanie.pl")
            self.assertFalse((repo / ".subactor").exists())
        finally:
            _cleanup_recovery_dir(td)

    def test_plesk_status_executes_without_repo_via_lockerless_ssh_ca(self) -> None:
        td = _make_recovery_dir("plesk-status")
        try:
            ws = td / "ws"
            ws.mkdir(parents=True)
            calls: list[list[str]] = []

            def fake_runner(argv: list[str], **kw: Any) -> Any:
                calls.append(argv)
                if len(calls) == 1:
                    return subprocess.CompletedProcess(argv, 0, stdout="CERT issued\n", stderr="")
                return subprocess.CompletedProcess(argv, 0, stdout=b"Domain name: cotermin.com\nDomain status: OK\n", stderr=b"")

            with patch("multigit.tellmesh_plesk._find_ssh_cert_tool", return_value="ecosys-ssh-cert"):
                res = execute_tellmesh_op("plesk.status", {"domain": "cotermin.com", "ticket": "ticket-015"}, workspace_root=ws, runner=fake_runner)
            self.assertTrue(res["ok"])
            self.assertIn("Domain status: OK", res["output"])
            self.assertIn("status", calls[0])
            self.assertFalse((ws / ".subactor").exists())
        finally:
            _cleanup_recovery_dir(td)

    def test_print_config_profile_plesk_and_srp_line_budgets(self) -> None:
        buf = io.StringIO()
        with redirect_stdout(buf):
            rc = cli.main(["tellmesh-exec", "--print-config", "--profile", "plesk", "--device-id", "plesk-lockerless", "--root", str(REPO_ROOT)])
        self.assertEqual(rc, 0)
        cfg = json.loads(buf.getvalue())
        self.assertEqual(cfg["gateway"], "https://tellmesh.com/gw")
        self.assertEqual(set(cfg["proc_ops"]), {"plesk/plan/v1", "plesk/deploy/v1", "plesk/status/v1"})

        td = _make_recovery_dir("plesk-cfg")
        try:
            cfg_path = td / "config.json"
            cfg_path.write_text(json.dumps(build_tellmesh_plesk_device_config("plesk-lockerless", td)), encoding="utf-8")
            agent_file = Path("/home/tom/github/tellmesh/tellmesh-com/infra/deploy-agent/tellmesh_deploy_agent.py")
            if agent_file.is_file():
                spec = importlib.util.spec_from_file_location("tellmesh_deploy_agent", agent_file)
                assert spec and spec.loader
                mod = importlib.util.module_from_spec(spec)
                spec.loader.exec_module(mod)
                manifest = mod.resource_manifest(mod.load_config(cfg_path))
                uris = {item["uri"] for item in manifest["operations"]}
                self.assertEqual(uris, {f"proc://device/plesk-lockerless/{op.replace('.', '/')}/v1" for op in SUPPORTED_PLESK_TELLMESH_OPS})
        finally:
            _cleanup_recovery_dir(td)

        src_dir = REPO_ROOT / "src" / "multigit"
        self.assertLessEqual(len((src_dir / "tellmesh_plesk.py").read_text(encoding="utf-8").splitlines()), 250)
        self.assertLessEqual(len((src_dir / "tellmesh_runner.py").read_text(encoding="utf-8").splitlines()), 260)


if __name__ == "__main__":
    unittest.main()
