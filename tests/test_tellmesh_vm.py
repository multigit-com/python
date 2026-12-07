# SPDX-License-Identifier: Apache-2.0
from __future__ import annotations

import io
import json
import secrets
import shutil
import subprocess
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from typing import Any
from unittest.mock import patch

from multigit import (
    PROVIDERS,
    SUPPORTED_VM_TELLMESH_OPS,
    build_tellmesh_vm_device_config,
    check_providers,
    cli,
    execute_tellmesh_op,
)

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


class _FakeLockerless:
    def __init__(self) -> None:
        self.calls: list[tuple[str, dict[str, Any]]] = []

    def call(self, op: str, **kwargs: Any) -> dict[str, Any]:
        self.calls.append((op, kwargs))
        if op == "secret.list":
            return {
                "secrets": [
                    {"name": "github", "origins": ["https://api.github.com"], "fields": ["token"]},
                    {"name": "gitlab", "origins": ["https://gitlab.com"], "fields": ["token"]},
                    {"name": "tellmesh", "origins": ["https://tellmesh.com"], "fields": ["device_token", "gateway"]},
                    {"name": "plesk-ssh-ca", "origins": ["https://plesk.example.com"], "fields": ["ca_private_key"]},
                ]
            }
        if op == "lease.issue":
            return {"lease_id": "lease_vm_1", "secret": "mock_leased_secret_value"}
        raise AssertionError(f"Unexpected Lockerless op: {op}")


def _init_repo_with_bare_remote(base: Path) -> tuple[Path, Path, str]:
    bare = base / "remote.git"
    subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(bare)], check=True)
    seed = base / "seed"
    subprocess.run(["git", "init", "-q", "-b", "main", str(seed)], check=True)
    _git(seed, "config", "user.name", "Test")
    _git(seed, "config", "user.email", "test@example.org")
    (seed / "scripts").mkdir()
    (seed / "scripts" / "deploy.jsonl").write_text(
        json.dumps({"domain": "vm-site.example", "source_dir": ".", "exclude": ["scripts", "scripts/*"]}) + "\n",
        encoding="utf-8",
    )
    (seed / "index.html").write_text("<h1>v1</h1>\n", encoding="utf-8")
    _git(seed, "add", ".")
    _git(seed, "commit", "-q", "-m", "v1")
    _git(seed, "remote", "add", "origin", str(bare))
    _git(seed, "push", "-q", "-u", "origin", "main")
    repo = base / "ws" / "github.com" / "acme" / "app"
    repo.parent.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "clone", "-q", str(bare), str(repo)], check=True)
    _git(repo, "config", "user.name", "Test")
    _git(repo, "config", "user.email", "test@example.org")
    # Advance bare remote by one commit via seed
    (seed / "index.html").write_text("<h1>v2</h1>\n", encoding="utf-8")
    _git(seed, "add", "index.html")
    _git(seed, "commit", "-q", "-m", "v2")
    _git(seed, "push", "-q", "origin", "main")
    v2_sha = _git(seed, "rev-parse", "HEAD")
    return bare, repo, v2_sha


class TellmeshVmTests(unittest.TestCase):
    def test_srp_line_budget(self) -> None:
        tellmesh_vm_path = REPO_ROOT / "src" / "multigit" / "tellmesh_vm.py"
        self.assertLessEqual(len(tellmesh_vm_path.read_text(encoding="utf-8").splitlines()), 220)

    def test_providers_include_tellmesh_and_plesk(self) -> None:
        self.assertIn("tellmesh", PROVIDERS)
        self.assertIn("plesk", PROVIDERS)
        self.assertEqual(len(PROVIDERS), 9)
        report = check_providers(_FakeLockerless(), ["github", "gitlab", "tellmesh", "plesk"])
        by_id = {row["provider"]: row for row in report}
        self.assertTrue(by_id["tellmesh"]["ready"])
        self.assertTrue(by_id["plesk"]["ready"])

    def test_vm_status_reports_workspace_and_integrations(self) -> None:
        td = _make_recovery_dir("vm-status")
        try:
            _, _, _ = _init_repo_with_bare_remote(td)
            res = execute_tellmesh_op(
                "vm.status",
                {"providers": "github,gitlab,tellmesh,plesk"},
                workspace_root=td / "ws",
                lockerless_client=_FakeLockerless(),
            )
            self.assertEqual(res["schema"], "multigit.vm-status/v1")
            self.assertTrue(res["ok"])
            self.assertTrue(res["lockerless_connected"])
            self.assertEqual(res["repos_count"], 1)
            self.assertEqual({item["provider"] for item in res["integrations"]}, {"github", "gitlab", "tellmesh", "plesk"})
        finally:
            _cleanup_recovery_dir(td)

    def test_vm_sync_fast_forwards_clean_repo_and_blocks_dirty_tree(self) -> None:
        td = _make_recovery_dir("vm-sync")
        try:
            _, repo, v2_sha = _init_repo_with_bare_remote(td)
            res = execute_tellmesh_op(
                "vm.sync",
                {"repo": "acme/app", "branch": "main", "ticket": "ticket-016"},
                workspace_root=td / "ws",
                lockerless_client=_FakeLockerless(),
            )
            self.assertEqual(res["schema"], "multigit.vm-sync/v1")
            self.assertEqual(res["action"], "synced")
            self.assertEqual(res["commit"], v2_sha)
            (repo / "dirty.txt").write_text("dirty\n", encoding="utf-8")
            with self.assertRaisesRegex(RuntimeError, "vm_sync_dirty_worktree"):
                execute_tellmesh_op("vm.sync", {"repo": "acme/app"}, workspace_root=td / "ws", lockerless_client=_FakeLockerless())
        finally:
            _cleanup_recovery_dir(td)

    def test_vm_sync_https_leases_lockerless_secret_via_askpass(self) -> None:
        td = _make_recovery_dir("vm-sync-lease")
        try:
            seen_cmds: list[list[str]] = []
            seen_envs: list[dict[str, str]] = []

            def fake_run(cmd: list[str], **kwargs: Any) -> Any:
                seen_cmds.append(cmd)
                seen_envs.append(dict(kwargs.get("env") or {}))
                if cmd[1] == "clone":
                    target = Path(cmd[-1])
                    target.mkdir(parents=True, exist_ok=True)
                    subprocess.run(["git", "init", "-q", "-b", "main", str(target)], check=True)
                    _git(target, "config", "user.name", "Test")
                    _git(target, "config", "user.email", "test@example.org")
                    (target / "README.md").write_text("ok\n", encoding="utf-8")
                    _git(target, "add", ".")
                    _git(target, "commit", "-q", "-m", "init")
                return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

            client = _FakeLockerless()
            res = execute_tellmesh_op(
                "vm.sync",
                {"repo": "github.com/acme/cloned", "branch": "main", "ticket": "ticket-016"},
                workspace_root=td / "ws",
                lockerless_client=client,
                runner=fake_run,
            )
            self.assertEqual(res["action"], "cloned")
            self.assertTrue(res["leased"])
            self.assertTrue(any(op == "lease.issue" and kw["name"] == "github" for op, kw in client.calls))
            self.assertEqual(seen_envs[0].get("MULTIGIT_ASKPASS_TOKEN"), "mock_leased_secret_value")
            self.assertIn("--", seen_cmds[0])
        finally:
            _cleanup_recovery_dir(td)

    def test_vm_deploy_syncs_and_runs_dry_run_plesk_deploy(self) -> None:
        td = _make_recovery_dir("vm-deploy")
        try:
            _, _, v2_sha = _init_repo_with_bare_remote(td)
            res = execute_tellmesh_op(
                "vm.deploy",
                {"repo": "acme/app", "branch": "main", "sync": True, "ticket": "ticket-016", "dry_run": True},
                workspace_root=td / "ws",
                lockerless_client=_FakeLockerless(),
            )
            self.assertEqual(res["schema"], "multigit.vm-deploy/v1")
            self.assertTrue(res["ok"])
            self.assertTrue(res["dry_run"])
            self.assertTrue(res["synced"])
            self.assertEqual(res["commit"], v2_sha)
            self.assertEqual(res["domain"], "vm-site.example")
        finally:
            _cleanup_recovery_dir(td)

    def test_cli_print_config_vm_profile_and_constants(self) -> None:
        self.assertEqual(SUPPORTED_VM_TELLMESH_OPS, ("vm.status", "vm.sync", "vm.deploy"))
        cfg = build_tellmesh_vm_device_config("vm-runner", "/srv/repos")
        self.assertIn("vm/status/v1", cfg["proc_ops"])
        self.assertIn("vm/sync/v1", cfg["proc_ops"])
        self.assertIn("vm/deploy/v1", cfg["proc_ops"])
        buf = io.StringIO()
        with patch("sys.argv", ["multigit", "tellmesh-exec", "--print-config", "--profile", "vm", "--device-id", "vm-box", "--root", "."]), redirect_stdout(buf):
            rc = cli.main(["tellmesh-exec", "--print-config", "--profile", "vm", "--device-id", "vm-box", "--root", "."])
        self.assertEqual(rc, 0)
        parsed = json.loads(buf.getvalue())
        self.assertEqual(parsed["device_id"], "vm-box")
        self.assertIn("vm/deploy/v1", parsed["proc_ops"])


if __name__ == "__main__":
    unittest.main()
