# SPDX-License-Identifier: Apache-2.0
"""TellMesh PR opening, leased Git push, and proc_ops agent configuration helpers."""

from __future__ import annotations

import json
import os
import subprocess
import tempfile
from pathlib import Path
from typing import Any, Mapping
from urllib.parse import quote

from .forges import ForgeError, Transport, _check_origin, _http_transport


def run_git(repo: Path, *args: str) -> str:
    res = subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True, check=False)
    if res.returncode != 0:
        raise RuntimeError(f"git {' '.join(args)} failed: {(res.stderr or res.stdout).strip()}")
    return res.stdout.strip()


def find_branch_worktree(repo_path: Path, branch: str) -> Path:
    target_ref = f"refs/heads/{branch}"
    for block in run_git(repo_path, "worktree", "list", "--porcelain").split("\n\n"):
        lines = block.splitlines()
        wt = next((l.split(" ", 1)[1] for l in lines if l.startswith("worktree ")), "")
        br = next((l.split(" ", 1)[1] for l in lines if l.startswith("branch ")), "")
        if br == target_ref and wt:
            return Path(wt).resolve()
    raise ValueError(f"No linked worktree registered for branch {branch!r}")


def create_pull_request(
    provider: str, token: str, origin: str, repo_slug: str, *,
    head: str, base: str, title: str, body: str = "", username: str | None = None, transport: Transport | None = None,
) -> dict[str, Any]:
    """Open a pull/merge request on GitHub, GitLab, or Gitea without approving or merging."""
    prov, base_url = provider.strip().lower(), _check_origin(origin)
    if not token.strip():
        raise ForgeError(f"Missing leased API token for {prov} PR creation")
    parts = [p for p in repo_slug.strip("/").split("/") if p]
    if len(parts) < 2:
        raise ForgeError(f"Expected <org>/<project> repository coordinate, got {repo_slug!r}")
    owner_repo = f"{quote(parts[0], safe='')}/{quote(parts[1], safe='')}"
    routes = {
        "github": (f"/repos/{owner_repo}/pulls", "application/vnd.github+json", ("Authorization", f"Bearer {token}"),
                   {"title": title, "head": head, "base": base, "body": body}, "number", "html_url"),
        "gitlab": (f"/api/v4/projects/{quote('/'.join(parts), safe='')}/merge_requests", "application/json", ("PRIVATE-TOKEN", token),
                   {"title": title, "source_branch": head, "target_branch": base, "description": body}, "iid", "web_url"),
        "gitea": (f"/api/v1/repos/{owner_repo}/pulls", "application/json", ("Authorization", f"token {token}"),
                  {"title": title, "head": head, "base": base, "body": body}, "number", "html_url"),
    }
    if prov not in routes:
        raise ForgeError(f"PR creation supports github, gitlab, gitea; got {provider!r}")
    path, accept, (auth_hdr, auth_val), req_payload, num_key, url_key = routes[prov]
    headers = {"Accept": accept, "Content-Type": "application/json", "User-Agent": "multigit-cli", auth_hdr: auth_val}
    fn = transport or _http_transport
    status, raw_resp = fn("POST", base_url + path, headers, json.dumps(req_payload, ensure_ascii=False).encode("utf-8"))
    try:
        resp = json.loads(raw_resp or b"{}")
    except ValueError:
        raise ForgeError(f"{prov} PR API returned non-JSON response (HTTP {status})") from None
    if status < 200 or status >= 300 or not isinstance(resp, dict):
        msg = str(resp.get("message") or resp.get("error") or "") if isinstance(resp, dict) else ""
        raise ForgeError(f"{prov} PR creation failed (HTTP {status})" + (f": {msg[:160]}" if msg else ""))
    return {
        "provider": prov, "pr_number": resp.get(num_key), "pr_url": str(resp.get(url_key) or ""),
        "state": str(resp.get("state") or "open"), "head": head, "base": base,
        "merge_performed": False, "validator_required": True,
    }


def _create_askpass_script() -> Path:
    fd, raw_path = tempfile.mkstemp(prefix="multigit-askpass-", suffix=".sh")
    try:
        os.fchmod(fd, 0o700)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write('#!/bin/sh\ncase "$1" in\n*sername*) printf "%s\\n" "$MULTIGIT_ASKPASS_USER" ;;\n*) printf "%s\\n" "$MULTIGIT_ASKPASS_TOKEN" ;;\nesac\n')
    except Exception:
        try:
            os.close(fd)
        except OSError:
            pass
        raise
    return Path(raw_path)


def push_branch_with_leased_token(
    worktree: Path, branch: str, env: Mapping[str, str], *,
    token_env_var: str = "GITHUB_TOKEN", username: str = "x-access-token",
) -> dict[str, Any]:
    """Push a branch to `origin` using an ephemeral GIT_ASKPASS script without touching git config."""
    token = str(env.get(token_env_var) or "").strip()
    remote_url = run_git(worktree, "remote", "get-url", "origin")
    proc_env = {**env, "GIT_TERMINAL_PROMPT": "0"}
    askpass_path: Path | None = None
    try:
        if token and remote_url.startswith(("https://", "http://")):
            askpass_path = _create_askpass_script()
            proc_env.update({"GIT_ASKPASS": str(askpass_path), "MULTIGIT_ASKPASS_USER": username, "MULTIGIT_ASKPASS_TOKEN": token})
        res = subprocess.run(["git", "-C", str(worktree), "push", "-u", "origin", branch],
                             env=proc_env, capture_output=True, text=True, check=False, timeout=120)
        if res.returncode != 0:
            err = (res.stderr or res.stdout or "").strip()
            if token:
                err = err.replace(token, "[REDACTED]")
            raise RuntimeError(f"git push failed (rc={res.returncode}): {err[:240]}")
        return {"pushed": True, "branch": branch, "remote": "origin"}
    finally:
        if askpass_path is not None:
            askpass_path.unlink(missing_ok=True)


def build_tellmesh_agent_config(
    device_id: str, workspace_root: str | Path, *,
    multigit_bin: str = "multigit", gateway: str = "https://tellmesh.com/gw",
    state_dir: str = "/var/lib/tellmesh-multigit-runner",
) -> dict[str, Any]:
    """Emit a `tellmesh_deploy_agent.py` config exposing safe MultiGit `proc_ops`."""
    root_abs = str(Path(workspace_root).expanduser().resolve())
    op_entry = lambda op, risk, keys, timeout, summary: {
        "effect": "write", "risk_tier": risk,
        "argv": [multigit_bin, "tellmesh-exec", "--op", op, "--root", root_abs],
        "allowed_arg_keys": keys, "pass_args_json": True, "cwd": root_abs, "timeout_s": timeout, "summary": summary,
    }
    return {
        "gateway": gateway.rstrip("/"), "device_id": device_id,
        "device_token_file": f"/etc/{device_id}/device.token", "state_dir": state_dir, "poll_interval_s": 10,
        "proc_ops": {
            "multigit/ticket.create/v1": op_entry(
                "ticket.create", "medium", ["repo", "title", "workstream", "agent", "kind", "priority", "origin", "slug"],
                120, "Allocate a clean ticket branch and linked worktree inside a workspace repository"),
            "multigit/pr.open/v1": op_entry(
                "pr.open", "high", ["repo", "branch", "title", "base", "body", "provider", "ticket", "ttl", "dry_run"],
                300, "Push a clean ticket branch and open a pull request using a Lockerless lease (never merges)"),
            "multigit/planfile.sync/v1": op_entry(
                "planfile.sync", "medium", ["repo", "providers", "target", "direction", "ticket", "ttl", "dry_run"],
                300, "Run `planfile sync` with short-lived Lockerless credential leases"),
        },
    }
