# SPDX-License-Identifier: Apache-2.0
"""TellMesh VM workflow operations (`vm.status`, `vm.sync`, `vm.deploy`) via Lockerless leases."""

from __future__ import annotations

import os
import re
import subprocess
from pathlib import Path
from typing import Any, Callable, Mapping

from .layout import parse_coordinate, workspace_path, workspace_status
from .lockerless_bridge import LockerlessError, build_lockerless_client, check_providers, planfile_leased_environment
from .providers import PROVIDERS, resolve_provider_specs
from .tellmesh_plesk import execute_plesk_tellmesh_op
from .tellmesh_pr import _create_askpass_script, run_git
from .wellman_uri import new_trace_id

SUPPORTED_VM_TELLMESH_OPS = ("vm.status", "vm.sync", "vm.deploy")
_BRANCH_RE = re.compile(r"^[A-Za-z0-9._/@-]{1,120}$")
_REMOTE_URL_RE = re.compile(r"^(?:https?://|ssh://|file://|/)[^\s]+$")
_as_bool = lambda r, d=False: r if isinstance(r, bool) else (d if r in (None, "") else str(r).strip().lower() not in {"0", "false", "no", "off"})


def _parse_providers_arg(raw: Any) -> list[str]:
    if raw is None or str(raw).strip() in {"", "all"}:
        return list(PROVIDERS.keys())
    items = [str(p).strip().lower() for p in (raw if isinstance(raw, (list, tuple, set)) else str(raw).split(",")) if str(p).strip()]
    for item in items:
        if item not in PROVIDERS:
            raise ValueError(f"Unsupported provider in vm op: {item!r}")
    return items


def _clean_branch(raw: Any) -> str:
    branch = str(raw or "").strip()
    if not branch:
        return ""
    if branch.startswith("-") or ".." in branch or not _BRANCH_RE.fullmatch(branch):
        raise ValueError(f"Invalid branch name: {branch!r}")
    return branch


def _run_leased_git(
    git_args: list[str], *, remote_url: str, provider: str, purpose: str, ticket: str | None,
    trace_id: str, client: Any | None, lockerless_url: str | None,
    overrides: Mapping[str, Mapping[str, Any]] | None, exec_fn: Callable[..., Any],
) -> tuple[bool, str]:
    """Run a git network command with short-lived Lockerless HTTPS credentials when needed."""
    def _exec(env: Mapping[str, str]) -> str:
        res = exec_fn(["git", *git_args], env=dict(env), capture_output=True, text=True, check=False, timeout=180)
        if res.returncode != 0:
            raise RuntimeError(f"git {git_args[0]} failed: {(res.stderr or res.stdout or '').strip()[:240]}")
        return (res.stdout or "").strip()

    if provider in PROVIDERS and remote_url.startswith(("https://", "http://")):
        ll_client = client or build_lockerless_client(base_url=lockerless_url)
        with planfile_leased_environment(ll_client, [provider], purpose=purpose, ttl=60, ticket_id=ticket, trace_id=trace_id, overrides=overrides) as (env, _):
            spec = resolve_provider_specs([provider], overrides)[0][0]
            token = next((str(env.get(b.env_var) or "").strip() for b in spec.fields if b.env_var in env), "")
            proc_env, askpass = {**os.environ, **env, "GIT_TERMINAL_PROMPT": "0"}, None
            try:
                if token:
                    askpass = _create_askpass_script()
                    proc_env.update({"GIT_ASKPASS": str(askpass), "MULTIGIT_ASKPASS_USER": "x-access-token", "MULTIGIT_ASKPASS_TOKEN": token})
                return True, _exec(proc_env)
            except Exception as exc:
                raise RuntimeError(str(exc).replace(token, "[REDACTED]") if token else str(exc)) from exc
            finally:
                if askpass is not None:
                    askpass.unlink(missing_ok=True)
    return False, _exec({**os.environ, "GIT_TERMINAL_PROMPT": "0"})


def _resolve_or_plan_repo(workspace_root: Path, raw_repo: str) -> tuple[Path, str, str, str]:
    raw = str(raw_repo or "").strip()
    if not raw:
        raise ValueError("vm operation requires non-empty 'repo'")
    from .tellmesh_runner import resolve_repo_in_root
    try:
        repo_path, slug_ref, detected = resolve_repo_in_root(workspace_root, raw)
        rel = repo_path.relative_to(workspace_root.expanduser().resolve()).as_posix()
        return repo_path, slug_ref, detected, f"https://{rel}.git"
    except ValueError as exc:
        msg = str(exc)
        if not any(s in msg for s in ("escapes workspace or is not a git repo", "not uniquely found", "Expected <org>/<project>")):
            raise
        coord = parse_coordinate(raw)
        root_res = workspace_root.expanduser().resolve()
        target = workspace_path(root_res, coord).resolve()
        if root_res not in target.parents:
            raise PermissionError("Repository path escapes workspace_root")
        default_url = raw if raw.startswith(("https://", "http://", "ssh://")) else f"https://{coord.canonical_path}.git"
        return target, f"{coord.org}/{coord.project}", coord.detected_provider, default_url


def _run_vm_status(
    arguments: Mapping[str, Any], workspace_root: Path, tid: str, *,
    client: Any | None, lockerless_url: str | None, overrides: Mapping[str, Mapping[str, Any]] | None,
) -> dict[str, Any]:
    repo_filter = str(arguments.get("repo") or "").strip()
    ws_report = workspace_status(workspace_root, only={repo_filter} if repo_filter else None)
    providers = _parse_providers_arg(arguments.get("providers"))
    integrations, ll_connected, ll_error = [], False, ""
    try:
        ll_client = client or build_lockerless_client(base_url=lockerless_url)
        integrations = check_providers(ll_client, providers, overrides=overrides)
        ll_connected = True
    except LockerlessError as exc:
        if _as_bool(arguments.get("strict"), False):
            raise
        ll_error = str(exc)
    return {
        "schema": "multigit.vm-status/v1", "ok": True, "op": "vm.status", "workspace_root": str(workspace_root),
        "lockerless_connected": ll_connected, "lockerless_error": ll_error, "integrations": integrations,
        "repos_count": ws_report["count"], "dirty_count": ws_report["dirty"], "repositories": ws_report["repositories"], "trace_id": tid,
    }


def _has_origin_branch(repo_path: Path, branch: str) -> bool:
    return subprocess.run(["git", "-C", str(repo_path), "show-ref", "--verify", "--quiet", f"refs/remotes/origin/{branch}"], capture_output=True).returncode == 0


def _run_vm_sync(
    arguments: Mapping[str, Any], workspace_root: Path, tid: str, *,
    client: Any | None, lockerless_url: str | None, overrides: Mapping[str, Mapping[str, Any]] | None, exec_fn: Callable[..., Any],
) -> dict[str, Any]:
    repo_path, slug_ref, detected_provider, default_url = _resolve_or_plan_repo(workspace_root, str(arguments.get("repo") or ""))
    branch = _clean_branch(arguments.get("branch"))
    provider = str(arguments.get("provider") or detected_provider).strip().lower()
    provider = "github" if provider == "git" and detected_provider == "git" else provider
    ticket = str(arguments.get("ticket") or "").strip() or None
    if not (repo_path / ".git").exists():
        remote_url = str(arguments.get("remote_url") or default_url).strip()
        if not remote_url or remote_url.startswith("-") or not _REMOTE_URL_RE.fullmatch(remote_url):
            raise ValueError(f"Invalid remote_url for vm.sync clone: {remote_url!r}")
        repo_path.parent.mkdir(parents=True, exist_ok=True)
        clone_args = ["clone", *(("--branch", branch) if branch else ()), "--", remote_url, str(repo_path)]
        leased, _ = _run_leased_git(
            clone_args, remote_url=remote_url, provider=provider, purpose=f"multigit vm.sync clone {slug_ref}",
            ticket=ticket, trace_id=tid, client=client, lockerless_url=lockerless_url, overrides=overrides, exec_fn=exec_fn,
        )
        action = "cloned"
    else:
        if run_git(repo_path, "status", "--porcelain"):
            raise RuntimeError("vm_sync_dirty_worktree: commit or stash uncommitted changes before vm.sync")
        remote_url = run_git(repo_path, "remote", "get-url", "origin")
        leased, _ = _run_leased_git(
            ["-C", str(repo_path), "fetch", "--prune", "origin"], remote_url=remote_url, provider=provider,
            purpose=f"multigit vm.sync fetch {slug_ref}", ticket=ticket, trace_id=tid,
            client=client, lockerless_url=lockerless_url, overrides=overrides, exec_fn=exec_fn,
        )
        target_branch = branch or run_git(repo_path, "rev-parse", "--abbrev-ref", "HEAD")
        if branch:
            run_git(repo_path, "checkout", *(("-B", branch, f"origin/{branch}") if _has_origin_branch(repo_path, branch) else (branch,)))
        elif target_branch != "HEAD" and _has_origin_branch(repo_path, target_branch):
            run_git(repo_path, "merge", "--ff-only", f"origin/{target_branch}")
        action = "synced"
    return {
        "schema": "multigit.vm-sync/v1", "ok": True, "op": "vm.sync", "repo": slug_ref, "path": str(repo_path),
        "action": action, "branch": run_git(repo_path, "rev-parse", "--abbrev-ref", "HEAD"),
        "commit": run_git(repo_path, "rev-parse", "HEAD"), "provider": provider, "leased": leased, "trace_id": tid,
    }


def execute_vm_tellmesh_op(
    op: str, arguments: Mapping[str, Any], *, workspace_root: Path,
    lockerless_client: Any | None = None, lockerless_url: str | None = None,
    overrides: Mapping[str, Mapping[str, Any]] | None = None, trace_id: str | None = None, runner: Callable[..., Any] | None = None,
) -> dict[str, Any]:
    """Execute fail-closed VM operations (`vm.status`, `vm.sync`, `vm.deploy`)."""
    tid, exec_fn = new_trace_id(trace_id), runner or subprocess.run
    if op == "vm.status":
        return _run_vm_status(arguments, workspace_root, tid, client=lockerless_client, lockerless_url=lockerless_url, overrides=overrides)
    if op == "vm.sync":
        return _run_vm_sync(arguments, workspace_root, tid, client=lockerless_client, lockerless_url=lockerless_url, overrides=overrides, exec_fn=exec_fn)
    if op != "vm.deploy":
        raise ValueError(f"Unsupported TellMesh VM op: {op!r}")
    sync_res: dict[str, Any] | None = None
    if _as_bool(arguments.get("sync"), False):
        sync_args = {k: arguments[k] for k in ("repo", "branch", "provider", "remote_url", "ticket") if k in arguments}
        if not sync_args.get("branch") and arguments.get("ref") and not re.fullmatch(r"[0-9a-f]{40}", str(arguments["ref"]).strip().lower()):
            sync_args["branch"] = arguments["ref"]
        sync_res = _run_vm_sync(sync_args, workspace_root, tid, client=lockerless_client, lockerless_url=lockerless_url, overrides=overrides, exec_fn=exec_fn)
    from .tellmesh_runner import resolve_repo_in_root
    repo_path, slug_ref, detected = resolve_repo_in_root(workspace_root, str(arguments.get("repo") or ""))
    commit_sha = run_git(repo_path, "rev-parse", "--verify", f"{str(arguments.get('ref') or 'HEAD').strip()}^{{commit}}").lower()
    deploy_args = {**{k: v for k, v in arguments.items() if k not in {"sync", "branch", "remote_url"}}, "ref": commit_sha, "provider": str(arguments.get("provider") or detected or "github").strip().lower()}
    res = execute_plesk_tellmesh_op("plesk.deploy", deploy_args, repo_path, slug_ref, workspace_root=workspace_root, lockerless_client=lockerless_client, lockerless_url=lockerless_url, overrides=overrides, trace_id=tid, runner=runner)
    return {**res, "schema": "multigit.vm-deploy/v1", "op": "vm.deploy", "synced": sync_res is not None, "sync_action": sync_res["action"] if sync_res else None}


def build_tellmesh_vm_device_config(
    device_id: str, workspace_root: str | Path, *, multigit_bin: str = "multigit",
    gateway: str = "https://tellmesh.com/gw", state_dir: str = "/var/lib/tellmesh-vm-device",
) -> dict[str, Any]:
    """Emit a TellMesh node config for VM repo work and Lockerless-leased Plesk deployment."""
    root_abs = str(Path(workspace_root).expanduser().resolve())
    entry = lambda op, effect, risk, keys, timeout, summary: {
        "effect": effect, "risk_tier": risk, "argv": [multigit_bin, "tellmesh-exec", "--op", op, "--root", root_abs],
        "allowed_arg_keys": keys, "pass_args_json": True, "cwd": root_abs, "timeout_s": timeout, "summary": summary,
    }
    return {
        "gateway": gateway.rstrip("/"), "device_id": device_id,
        "device_token_file": f"/etc/{device_id}/device.token", "state_dir": state_dir, "poll_interval_s": 10,
        "proc_ops": {
            "vm/status/v1": entry("vm.status", "read", "low", ["repo", "providers", "strict"], 60, "Inspect VM workspace repos and Lockerless integration readiness"),
            "vm/sync/v1": entry("vm.sync", "write", "medium", ["repo", "branch", "provider", "remote_url", "ticket"], 180, "Clone or fast-forward sync a VM workspace repo using a Lockerless lease"),
            "vm/deploy/v1": entry("vm.deploy", "write", "high", ["repo", "ref", "branch", "ticket", "domain", "ssh_target", "expected_payload_sha256", "lockerless_entry", "ca_origin", "ttl", "provider", "sync", "dry_run"], 300, "Optionally sync, verify committed tree, and deploy VM repo to Plesk"),
            "ticket/create/v1": entry("ticket.create", "write", "low", ["repo", "slug", "title", "goal"], 60, "Allocate a new delivery ticket branch and worktree"),
            "pr/open/v1": entry("pr.open", "write", "medium", ["repo", "branch", "title", "body", "base", "ticket", "provider"], 120, "Push branch and open PR with Lockerless lease"),
            "planfile/sync/v1": entry("planfile.sync", "read", "low", ["repo", "providers", "ticket", "ttl", "planfile_cmd"], 120, "Run planfile command inside a short-lived Lockerless lease"),
        },
    }
