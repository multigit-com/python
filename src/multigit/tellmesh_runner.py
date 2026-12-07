# SPDX-License-Identifier: Apache-2.0
"""Fail-closed TellMesh `proc_ops` runner for ticket creation, PR opening, and planfile sync."""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
from pathlib import Path
from typing import Any, Callable, Mapping

from .forges import ForgeError, Transport
from .layout import parse_coordinate, workspace_path
from .lockerless_bridge import LockerlessError, build_lockerless_client, planfile_leased_environment
from .providers import resolve_provider_specs
from .tellmesh_plesk import SUPPORTED_PLESK_TELLMESH_OPS, build_tellmesh_plesk_device_config, execute_plesk_tellmesh_op
from .tellmesh_pr import build_tellmesh_agent_config, create_pull_request, find_branch_worktree, push_branch_with_leased_token, run_git
from .tellmesh_vm import SUPPORTED_VM_TELLMESH_OPS, build_tellmesh_vm_device_config, execute_vm_tellmesh_op
from .wellman_uri import new_trace_id

SUPPORTED_TELLMESH_OPS = ("ticket.create", "pr.open", "planfile.sync")
FORBIDDEN_TELLMESH_OPS = frozenset({"pr.merge", "pr.approve", "pr.review", "branch.force_push"})
TICKET_BRANCH_RE = re.compile(r"^ticket/[0-9]{3,}-[a-z0-9][a-z0-9-]{0,80}$")
SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,60}$")
BASE_BRANCH_RE = re.compile(r"^[A-Za-z0-9._/-]{1,80}$")
SECRET_ARG_PARTS = ("secret", "token", "password", "passwd", "api_key", "private_key", "credential")


def _slugify(raw: str) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", raw.strip().lower()).strip("-")[:60].strip("-")
    return slug or "work"


def _as_bool(raw: Any, default: bool = False) -> bool:
    if isinstance(raw, bool):
        return raw
    if raw is None or raw == "":
        return default
    return str(raw).strip().lower() not in {"0", "false", "no", "off"}


def _validate_arg_keys(args: Mapping[str, Any]) -> dict[str, Any]:
    cleaned: dict[str, Any] = {}
    for k, v in args.items():
        key = str(k).strip()
        if any(part in key.lower() for part in SECRET_ARG_PARTS):
            raise PermissionError(f"secret_argument_forbidden: argument {key!r} is disallowed")
        cleaned[key] = v
    return cleaned


def parse_tellmesh_arguments(*, args_json: str | None = None, stdin_text: str | None = None, environ: Mapping[str, str] | None = None) -> tuple[dict[str, Any], dict[str, str]]:
    """Decode TellMesh `pass_args_json` envelope, `--args-json`, or `TELLMESH_ARG_*` env vars."""
    meta: dict[str, str] = {}
    raw_source = args_json if args_json is not None else (stdin_text or "")
    if raw_source.strip():
        decoded = json.loads(raw_source)
        if not isinstance(decoded, dict):
            raise ValueError("TellMesh arguments JSON must decode to an object")
        if "arguments" in decoded and isinstance(decoded.get("arguments"), dict) and {"uri", "device"} & set(decoded):
            for k in ("uri", "device"):
                if isinstance(decoded.get(k), str):
                    meta[k] = decoded[k]
            return _validate_arg_keys(decoded["arguments"]), meta
        return _validate_arg_keys(decoded), meta
    env_map = environ if environ is not None else os.environ
    return _validate_arg_keys({k[13:].lower(): v for k, v in env_map.items() if k.startswith("TELLMESH_ARG_")}), meta


def resolve_repo_in_root(workspace_root: Path, repo_ref: str) -> tuple[Path, str, str]:
    """Resolve `<domain>/<org>/<project>` or `<org>/<project>` strictly inside `workspace_root`."""
    ref = str(repo_ref or "").strip().strip("/")
    root = workspace_root.expanduser().resolve()
    if not ref or "\x00" in ref or ref.startswith("/") or ".." in Path(ref).parts:
        raise ValueError(f"Unsafe repository reference: {repo_ref!r}")
    parts = [p for p in ref.split("/") if p]
    if len(parts) == 3:
        coord = parse_coordinate(ref)
        candidate = workspace_path(root, coord).resolve()
        slug_ref, domain = f"{coord.org}/{coord.project}", coord.domain
    elif len(parts) == 2:
        org, proj = parts
        hits = [p.resolve() for p in (root / "github.com" / org / proj, root / org / proj, *sorted(root.glob(f"*/{org}/{proj}"))) if (p / ".git").exists()]
        dedup = list(dict.fromkeys(hits))
        if len(dedup) != 1:
            raise ValueError(f"Repository {ref!r} not uniquely found under {root}")
        candidate = dedup[0]
        rel_parts = candidate.relative_to(root).parts
        domain, slug_ref = (rel_parts[0] if len(rel_parts) == 3 else "github.com"), f"{org}/{proj}"
    else:
        raise ValueError(f"Expected <org>/<project> or <domain>/<org>/<project>, got {repo_ref!r}")
    if root not in candidate.parents or not (candidate / ".git").exists():
        raise ValueError(f"Repository {ref!r} escapes workspace or is not a git repo")
    return candidate, slug_ref, domain


def _run_ticket_create(repo_path: Path, slug_ref: str, arguments: Mapping[str, Any], tid: str) -> dict[str, Any]:
    title = str(arguments.get("title") or "").strip()
    if not title or len(title) > 160:
        raise ValueError("ticket.create requires non-empty `title` (<= 160 chars)")
    if run_git(repo_path, "status", "--porcelain"):
        raise RuntimeError("Primary repository checkout must be clean before ticket allocation")
    new_ticket = repo_path / "project" / "new-ticket.sh"
    if new_ticket.is_file() and os.access(new_ticket, os.X_OK):
        cmd = [str(new_ticket), "--title", title, "--agent", str(arguments.get("agent") or "tellmesh-runner"),
               "--workstream", str(arguments.get("workstream") or "application"), "--kind", str(arguments.get("kind") or "FEATURE"),
               "--priority", str(arguments.get("priority") or "P2"), "--origin", str(arguments.get("origin") or "requested")]
        res = subprocess.run(cmd, cwd=repo_path, env=dict(os.environ, PYTHONDONTWRITEBYTECODE="1"), capture_output=True, text=True, check=False, timeout=90)
        if res.returncode != 0:
            raise RuntimeError(f"new-ticket.sh failed: {(res.stderr or res.stdout).strip()[:240]}")
        alloc = next((json.loads(line) for line in reversed(res.stdout.splitlines()) if line.strip().startswith("{")), {})
        return {"schema": "multigit.tellmesh-exec/v1", "ok": True, "op": "ticket.create", "repo": slug_ref,
                "ticket": alloc.get("ticket"), "branch": alloc.get("branch"), "worktree": alloc.get("worktreePath"),
                "mode": "new-ticket.sh", "trace_id": tid}
    nums = [int(m.group(1)) for line in run_git(repo_path, "branch", "-a", "--format=%(refname:short)").splitlines()
            if (m := re.search(r"(?:^|/)ticket[-/](\d{3,})-", line))]
    if (repo_path / ".worktrees").is_dir():
        nums.extend(int(m.group(1)) for d in (repo_path / ".worktrees").iterdir() if (m := re.match(r"^ticket-(\d{3,})--", d.name)))
    num = (max(nums) + 1) if nums else 1
    slug = str(arguments.get("slug") or "").strip().lower() or _slugify(title)
    if not SLUG_RE.fullmatch(slug):
        raise ValueError(f"Invalid ticket slug: {slug!r}")
    ticket_id, branch = f"ticket-{num:03d}", f"ticket/{num:03d}-{slug}"
    wt_path = repo_path / ".worktrees" / f"{ticket_id}--{slug}"
    run_git(repo_path, "worktree", "add", "-b", branch, str(wt_path), "HEAD")
    return {"schema": "multigit.tellmesh-exec/v1", "ok": True, "op": "ticket.create", "repo": slug_ref,
            "ticket": ticket_id, "branch": branch, "worktree": str(wt_path), "mode": "git-worktree", "trace_id": tid}


def _run_pr_open(
    repo_path: Path, slug_ref: str, arguments: Mapping[str, Any], tid: str,
    *, client: Any, overrides: Mapping[str, Mapping[str, Any]] | None, transport: Transport | None,
) -> dict[str, Any]:
    branch = str(arguments.get("branch") or "").strip()
    title = str(arguments.get("title") or "").strip()
    base = str(arguments.get("base") or "main").strip()
    provider = str(arguments.get("provider") or "github").strip().lower()
    dry_run = _as_bool(arguments.get("dry_run"), False)
    ttl = max(15, min(300, int(arguments.get("ttl") or 90)))
    if not TICKET_BRANCH_RE.fullmatch(branch):
        raise ValueError(f"Branch must match ticket/NNN-slug, got {branch!r}")
    if not BASE_BRANCH_RE.fullmatch(base) or not title or len(title) > 160:
        raise ValueError("pr.open requires valid `base` and non-empty `title`")
    wt = find_branch_worktree(repo_path, branch)
    if run_git(wt, "status", "--porcelain"):
        raise RuntimeError(f"Worktree for {branch} has uncommitted changes")
    if int(run_git(wt, "rev-list", "--count", f"{base}..HEAD") or "0") < 1:
        raise ValueError(f"Branch {branch} has no commits ahead of {base}")
    head_sha = run_git(wt, "rev-parse", "HEAD")
    if dry_run:
        return {"schema": "multigit.tellmesh-exec/v1", "ok": True, "op": "pr.open", "dry_run": True, "executed": False,
                "repo": slug_ref, "branch": branch, "base": base, "head_sha": head_sha, "title": title,
                "provider": provider, "merge_performed": False, "validator_required": True, "trace_id": tid}
    spec, _, origin = resolve_provider_specs([provider], overrides=overrides)[0]
    ticket = str(arguments.get("ticket") or "").strip() or None
    with planfile_leased_environment(client, [provider], purpose=f"multigit tellmesh pr.open {slug_ref} {branch}",
                                     ttl=ttl, ticket_id=ticket, trace_id=tid, overrides=overrides) as (env, receipts):
        token_var = next((b.env_var for b in spec.fields if b.field == "api_key"), spec.fields[-1].env_var)
        user_var = next((b.env_var for b in spec.fields if b.field == "username"), None)
        push_info = push_branch_with_leased_token(wt, branch, env, token_env_var=token_var,
                                                  username=str(env.get(user_var or "", "x-access-token") or "x-access-token"))
        pr = create_pull_request(spec.id, env[token_var], origin, slug_ref, head=branch, base=base, title=title,
                                 body=str(arguments.get("body") or ""), username=env.get(user_var) if user_var else None, transport=transport)
    return {"schema": "multigit.tellmesh-exec/v1", "ok": True, "op": "pr.open", "dry_run": False, "executed": True,
            "repo": slug_ref, "head_sha": head_sha, **push_info, **pr, "lease_receipts": receipts, "trace_id": tid}


def _run_planfile_sync(
    repo_path: Path, slug_ref: str, arguments: Mapping[str, Any], tid: str,
    *, client: Any, overrides: Mapping[str, Mapping[str, Any]] | None, runner: Callable[..., Any] | None,
) -> dict[str, Any]:
    providers = [p.strip().lower() for p in str(arguments.get("providers") or "").split(",") if p.strip()]
    if not providers:
        raise ValueError("planfile.sync requires non-empty comma-separated `providers`")
    target = str(arguments.get("target") or providers[0]).strip().lower()
    direction = str(arguments.get("direction") or "from").strip().lower()
    if direction not in {"from", "to"} or not re.fullmatch(r"[a-z0-9_-]{1,32}", target):
        raise ValueError("planfile.sync requires direction in {from, to} and valid target")
    dry_run = _as_bool(arguments.get("dry_run"), False)
    ttl = max(15, min(300, int(arguments.get("ttl") or 120)))
    cmd = ["planfile", "sync", target, "--direction", direction]
    if dry_run:
        return {
            "schema": "multigit.tellmesh-exec/v1", "ok": True, "op": "planfile.sync", "dry_run": True,
            "executed": False, "repo": slug_ref, "providers": providers, "command": cmd, "trace_id": tid,
        }
    ticket = str(arguments.get("ticket") or "").strip() or None
    exec_fn = runner or subprocess.run
    with planfile_leased_environment(
        client, providers, purpose=f"multigit tellmesh planfile.sync {slug_ref}",
        ttl=ttl, ticket_id=ticket, trace_id=tid, overrides=overrides,
    ) as (env, receipts):
        res = exec_fn(cmd, cwd=repo_path, env=env, capture_output=True, text=True, check=False, timeout=240)
    if res.returncode != 0:
        raise RuntimeError(f"planfile sync failed (rc={res.returncode})")
    return {
        "schema": "multigit.tellmesh-exec/v1", "ok": True, "op": "planfile.sync", "dry_run": False,
        "executed": True, "repo": slug_ref, "providers": providers, "command": cmd,
        "returncode": res.returncode, "lease_receipts": receipts, "trace_id": tid,
    }


def execute_tellmesh_op(
    op: str, arguments: Mapping[str, Any], *, workspace_root: str | Path = ".",
    lockerless_client: Any | None = None, lockerless_url: str | None = None,
    overrides: Mapping[str, Mapping[str, Any]] | None = None, trace_id: str | None = None,
    transport: Transport | None = None, runner: Callable[..., Any] | None = None,
) -> dict[str, Any]:
    """Execute one fail-closed TellMesh `proc_op` strictly under `workspace_root`."""
    if op in FORBIDDEN_TELLMESH_OPS:
        raise PermissionError(f"merge_authority_forbidden: operation {op!r} is forbidden by wellmanifest/merge")
    if op not in (*SUPPORTED_TELLMESH_OPS, *SUPPORTED_PLESK_TELLMESH_OPS, *SUPPORTED_VM_TELLMESH_OPS):
        raise ValueError(f"Unsupported TellMesh op: {op!r}")
    tid = new_trace_id(trace_id)
    cleaned = _validate_arg_keys(arguments)
    ws = Path(workspace_root).expanduser().resolve()
    if op in SUPPORTED_VM_TELLMESH_OPS:
        return execute_vm_tellmesh_op(op, cleaned, workspace_root=ws, lockerless_client=lockerless_client, lockerless_url=lockerless_url, overrides=overrides, trace_id=tid, runner=runner)
    if op == "plesk.status" and not str(cleaned.get("repo") or "").strip():
        return execute_plesk_tellmesh_op(op, cleaned, None, "", workspace_root=ws, lockerless_client=lockerless_client, lockerless_url=lockerless_url, overrides=overrides, trace_id=tid, runner=runner)
    repo_path, slug_ref, _ = resolve_repo_in_root(ws, str(cleaned.get("repo") or ""))
    if op in SUPPORTED_PLESK_TELLMESH_OPS:
        return execute_plesk_tellmesh_op(op, cleaned, repo_path, slug_ref, workspace_root=ws, lockerless_client=lockerless_client, lockerless_url=lockerless_url, overrides=overrides, trace_id=tid, runner=runner)
    if op == "ticket.create":
        return _run_ticket_create(repo_path, slug_ref, cleaned, tid)
    client = lockerless_client or build_lockerless_client(base_url=lockerless_url)
    if op == "pr.open":
        return _run_pr_open(repo_path, slug_ref, cleaned, tid, client=client, overrides=overrides, transport=transport)
    return _run_planfile_sync(repo_path, slug_ref, cleaned, tid, client=client, overrides=overrides, runner=runner)


def handle_tellmesh_exec(args: Any, overrides: Mapping[str, Mapping[str, Any]]) -> int:
    """CLI handler for `multigit tellmesh-exec`."""
    if getattr(args, "print_config", False):
        profile = getattr(args, "profile", "multigit")
        cfg = build_tellmesh_plesk_device_config(args.device_id, args.root) if profile == "plesk" else (build_tellmesh_vm_device_config(args.device_id, args.root) if profile == "vm" else build_tellmesh_agent_config(args.device_id, args.root))
        print(json.dumps(cfg, indent=2, ensure_ascii=False))
        return 0
    if not args.op:
        print("Missing --op (unless --print-config is specified).", file=sys.stderr)
        return 2
    try:
        stdin_text = "" if sys.stdin is None or sys.stdin.isatty() else sys.stdin.read()
        arguments, _ = parse_tellmesh_arguments(args_json=args.args_json, stdin_text=stdin_text)
        out = execute_tellmesh_op(
            args.op, arguments, workspace_root=args.root, lockerless_url=args.lockerless_url,
            overrides=overrides, trace_id=args.trace_id,
        )
        print(json.dumps(out, indent=2, ensure_ascii=False))
        return 0
    except (PermissionError, ValueError, RuntimeError, ForgeError, LockerlessError, json.JSONDecodeError) as exc:
        print(json.dumps({"ok": False, "op": args.op, "error": type(exc).__name__, "message": str(exc)}, ensure_ascii=False))
        return 1
