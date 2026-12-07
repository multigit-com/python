# SPDX-License-Identifier: Apache-2.0
from __future__ import annotations

import importlib.util
import io
import json
import os
import secrets
import shutil
import subprocess
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from typing import Any

from multigit import FORBIDDEN_TELLMESH_OPS, SUPPORTED_TELLMESH_OPS, build_tellmesh_agent_config, cli, execute_tellmesh_op
from multigit.tellmesh_runner import parse_tellmesh_arguments, resolve_repo_in_root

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
    res = subprocess.run(["git", "-C", str(cwd), *args], capture_output=True, text=True, check=True)
    return res.stdout.strip()


def _init_repo_with_bare_remote(ws: Path, rel: str = "github.com/acme/demo") -> tuple[Path, Path]:
    bare = ws.parent / f"{rel.replace('/', '_')}.git"
    subprocess.run(["git", "init", "--bare", "-q", str(bare)], check=True)
    repo = ws / rel
    repo.parent.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-q", "-b", "main", str(repo)], check=True)
    _git(repo, "config", "user.name", "Test")
    _git(repo, "config", "user.email", "test@example.org")
    (repo / "README.md").write_text("# demo\n", encoding="utf-8")
    _git(repo, "add", "README.md")
    _git(repo, "commit", "-q", "-m", "init")
    _git(repo, "remote", "add", "origin", str(bare))
    _git(repo, "push", "-q", "-u", "origin", "main")
    return repo, bare


class _FakeLockerless:
    def __init__(self, secret_token: str) -> None:
        self.secret_token = secret_token
        self.leases: list[dict[str, Any]] = []

    def call(self, op: str, **kwargs: Any) -> dict[str, Any]:
        self.leases.append({"op": op, **kwargs})
        return {
            "lease_id": f"lse_{len(self.leases)}",
            "vault_entry_id": kwargs.get("name", "github"),
            "expires_in_seconds": kwargs.get("ttl", 60),
            "secret": self.secret_token,
        }


class TellMeshRunnerTests(unittest.TestCase):
    def test_srp_line_budgets(self) -> None:
        pkg = REPO_ROOT / "src" / "multigit"
        self.assertLessEqual(len((pkg / "tellmesh_runner.py").read_text(encoding="utf-8").splitlines()), 260)
        self.assertLessEqual(len((pkg / "tellmesh_pr.py").read_text(encoding="utf-8").splitlines()), 190)

    def test_argument_parsing_envelopes_and_secret_rejection(self) -> None:
        envelope = json.dumps({
            "uri": "proc://device/multigit-runner/multigit/ticket.create/v1",
            "device": "multigit-runner",
            "arguments": {"repo": "acme/demo", "title": "Fix 403 guard"},
        })
        args, meta = parse_tellmesh_arguments(stdin_text=envelope)
        self.assertEqual(args, {"repo": "acme/demo", "title": "Fix 403 guard"})
        self.assertEqual(meta["device"], "multigit-runner")

        env_args, _ = parse_tellmesh_arguments(environ={"TELLMESH_ARG_REPO": "acme/demo", "TELLMESH_ARG_DRY_RUN": "true"})
        self.assertEqual(env_args, {"repo": "acme/demo", "dry_run": "true"})

        with self.assertRaises(PermissionError):
            parse_tellmesh_arguments(args_json=json.dumps({"repo": "acme/demo", "api_key": "ghp_secret"}))
        with self.assertRaises(PermissionError):
            parse_tellmesh_arguments(args_json=json.dumps({"repo": "acme/demo", "token": "lk_svc_x"}))

    def test_security_boundaries_merge_forbidden_and_path_traversal(self) -> None:
        td = _make_recovery_dir("tm-sec")
        try:
            ws = td / "ws"
            _init_repo_with_bare_remote(ws)
            for op in ("pr.merge", "pr.approve", "pr.review"):
                self.assertIn(op, FORBIDDEN_TELLMESH_OPS)
                with self.assertRaises(PermissionError):
                    execute_tellmesh_op(op, {"repo": "acme/demo"}, workspace_root=ws)
            with self.assertRaises(ValueError):
                execute_tellmesh_op("not.real", {"repo": "acme/demo"}, workspace_root=ws)
            for bad in ("../evil", "/etc/passwd", "github.com/acme/../../etc"):
                with self.assertRaises(ValueError):
                    resolve_repo_in_root(ws, bad)
        finally:
            _cleanup_recovery_dir(td)

    def test_ticket_create_plain_and_governed_script(self) -> None:
        td = _make_recovery_dir("tm-ticket")
        try:
            ws = td / "ws"
            repo, _ = _init_repo_with_bare_remote(ws)
            res = execute_tellmesh_op(
                "ticket.create",
                {"repo": "acme/demo", "title": "Add 403 PHP guard", "slug": "php-403-guard"},
                workspace_root=ws,
            )
            self.assertTrue(res["ok"])
            self.assertEqual(res["ticket"], "ticket-001")
            self.assertEqual(res["branch"], "ticket/001-php-403-guard")
            self.assertEqual(res["mode"], "git-worktree")
            self.assertTrue(Path(res["worktree"]).is_dir())

            # Governed repository with executable project/new-ticket.sh
            repo2, _ = _init_repo_with_bare_remote(ws, "github.com/acme/gov")
            proj_dir = repo2 / "project"
            proj_dir.mkdir()
            script = proj_dir / "new-ticket.sh"
            script.write_text(
                "#!/bin/sh\n"
                'printf \'{"ticket":"ticket-009","branch":"ticket/009-from-script","worktreePath":"%s/.worktrees/ticket-009--from-script"}\\n\' "$(pwd)"\n',
                encoding="utf-8",
            )
            script.chmod(0o755)
            _git(repo2, "add", "project/new-ticket.sh")
            _git(repo2, "commit", "-q", "-m", "add allocator")
            res2 = execute_tellmesh_op(
                "ticket.create",
                {"repo": "github.com/acme/gov", "title": "From allocator"},
                workspace_root=ws,
            )
            self.assertEqual(res2["mode"], "new-ticket.sh")
            self.assertEqual(res2["ticket"], "ticket-009")
            self.assertEqual(res2["branch"], "ticket/009-from-script")
        finally:
            _cleanup_recovery_dir(td)

    def test_pr_open_push_and_planfile_sync_fail_closed_and_redacted(self) -> None:
        td = _make_recovery_dir("tm-pr")
        secret_tok = "ghp_SYNTHETIC_LEASED_SECRET_999"
        try:
            ws = td / "ws"
            repo, bare = _init_repo_with_bare_remote(ws)

            with self.assertRaises(ValueError):
                execute_tellmesh_op("pr.open", {"repo": "acme/demo", "branch": "main", "title": "bad"}, workspace_root=ws)

            tk = execute_tellmesh_op("ticket.create", {"repo": "acme/demo", "title": "Fix handler", "slug": "fix-handler"}, workspace_root=ws)
            wt = Path(tk["worktree"])
            (wt / "feature.txt").write_text("dirty", encoding="utf-8")
            with self.assertRaises(RuntimeError):
                execute_tellmesh_op("pr.open", {"repo": "acme/demo", "branch": tk["branch"], "title": "Fix"}, workspace_root=ws)

            _git(wt, "add", "feature.txt")
            _git(wt, "commit", "-q", "-m", "feat: add feature")
            dry = execute_tellmesh_op(
                "pr.open", {"repo": "acme/demo", "branch": tk["branch"], "title": "Fix", "dry_run": True}, workspace_root=ws,
            )
            self.assertTrue(dry["dry_run"])
            self.assertFalse(dry["merge_performed"])
            self.assertTrue(dry["validator_required"])
            self.assertEqual(dry["head_sha"], _git(wt, "rev-parse", "HEAD"))

            pr_requests: list[tuple[str, str, dict[str, Any]]] = []

            def fake_transport(method: str, url: str, headers: dict[str, str], body: bytes | None) -> tuple[int, bytes]:
                pr_requests.append((method, url, json.loads((body or b"{}").decode())))
                self.assertEqual(headers.get("Authorization"), f"Bearer {secret_tok}")
                return 201, json.dumps({"number": 42, "html_url": "https://github.com/acme/demo/pull/42", "state": "open"}).encode()

            vault = _FakeLockerless(secret_tok)
            live = execute_tellmesh_op(
                "pr.open",
                {"repo": "acme/demo", "branch": tk["branch"], "title": "Fix handler PR", "ticket": "ticket-001"},
                workspace_root=ws, lockerless_client=vault, transport=fake_transport,
            )
            self.assertTrue(live["pushed"])
            self.assertEqual(live["pr_number"], 42)
            self.assertEqual(live["pr_url"], "https://github.com/acme/demo/pull/42")
            self.assertFalse(live["merge_performed"])
            self.assertTrue(live["validator_required"])
            self.assertIn(tk["branch"], _git(bare, "branch", "--list"))
            self.assertNotIn(secret_tok, json.dumps(live))
            self.assertEqual(pr_requests[0][0], "POST")
            self.assertEqual(pr_requests[0][2]["head"], tk["branch"])

            # planfile.sync dry-run & live
            pf_dry = execute_tellmesh_op(
                "planfile.sync", {"repo": "acme/demo", "providers": "github,onedev", "dry_run": True}, workspace_root=ws,
            )
            self.assertTrue(pf_dry["dry_run"])
            self.assertEqual(pf_dry["command"], ["planfile", "sync", "github", "--direction", "from"])

            seen_cmd: dict[str, Any] = {}

            def fake_runner(cmd, **kwargs):
                seen_cmd["cmd"] = cmd
                seen_cmd["token"] = kwargs["env"].get("GITHUB_TOKEN")
                return subprocess.CompletedProcess(cmd, 0, stdout="ok", stderr="")

            pf_live = execute_tellmesh_op(
                "planfile.sync",
                {"repo": "acme/demo", "providers": "github", "target": "github", "direction": "to"},
                workspace_root=ws, lockerless_client=vault, runner=fake_runner,
            )
            self.assertTrue(pf_live["executed"])
            self.assertEqual(seen_cmd["cmd"], ["planfile", "sync", "github", "--direction", "to"])
            self.assertEqual(seen_cmd["token"], secret_tok)
            self.assertNotIn(secret_tok, json.dumps(pf_live))
        finally:
            _cleanup_recovery_dir(td)

    def test_print_config_matches_tellmesh_deploy_agent_schema(self) -> None:
        buf = io.StringIO()
        with redirect_stdout(buf):
            rc = cli.main(["tellmesh-exec", "--print-config", "--device-id", "multigit-runner", "--root", str(REPO_ROOT)])
        self.assertEqual(rc, 0)
        cfg = json.loads(buf.getvalue())
        self.assertEqual(set(cfg["proc_ops"]), {f"multigit/{op}/v1" for op in SUPPORTED_TELLMESH_OPS})
        for op_cfg in cfg["proc_ops"].values():
            self.assertTrue(op_cfg["pass_args_json"])

        td = _make_recovery_dir("tm-cfg")
        try:
            cfg_path = td / "config.json"
            cfg_path.write_text(json.dumps(build_tellmesh_agent_config("multigit-runner", td)), encoding="utf-8")
            agent_file = Path("/home/tom/github/tellmesh/tellmesh-com/infra/deploy-agent/tellmesh_deploy_agent.py")
            if agent_file.is_file():
                spec = importlib.util.spec_from_file_location("tellmesh_deploy_agent", agent_file)
                assert spec and spec.loader
                mod = importlib.util.module_from_spec(spec)
                spec.loader.exec_module(mod)
                loaded = mod.load_config(cfg_path)
                manifest = mod.resource_manifest(loaded)
                uris = {item["uri"] for item in manifest["operations"]}
                self.assertEqual(uris, {
                    "proc://device/multigit-runner/multigit/ticket.create/v1",
                    "proc://device/multigit-runner/multigit/pr.open/v1",
                    "proc://device/multigit-runner/multigit/planfile.sync/v1",
                })
        finally:
            _cleanup_recovery_dir(td)


if __name__ == "__main__":
    unittest.main()
