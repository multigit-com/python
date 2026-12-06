# SPDX-License-Identifier: Apache-2.0
"""Workspace git status, fetch, exec, and pull operations across scanned repositories."""

from __future__ import annotations

import subprocess
from pathlib import Path
from typing import Any, Callable

from .layout_coords import _active_leases, _count_worktrees, _git_query, scan_workspace

def _filter_scanned_repos(
    items: list[dict[str, Any]],
    *,
    domain: str | None = None,
    org: str | None = None,
    only: list[str] | set[str] | tuple[str, ...] | None = None,
) -> list[dict[str, Any]]:
    only_set = {s.strip() for s in only if s and s.strip()} if only else set()
    filtered: list[dict[str, Any]] = []
    for item in items:
        if domain is not None and item.get("domain") != domain:
            continue
        if org is not None and item.get("org") != org:
            continue
        if only_set:
            candidates = {
                item.get("relative_path", ""),
                f"{item.get('org', '')}/{item.get('project', '')}",
                item.get("project", ""),
            }
            if not (candidates & only_set):
                continue
        filtered.append(item)
    return filtered


def _changed_files_count(repo: Path) -> int:
    """Count modified or untracked entries reported by git status --porcelain."""
    out = _git_query(repo, "status", "--porcelain")
    return sum(1 for line in out.splitlines() if line.strip())


def _ahead_behind(repo: Path) -> tuple[int, int]:
    """Return (ahead, behind) commit counts relative to upstream, or (0, 0) if unset."""
    out = _git_query(repo, "rev-list", "--left-right", "--count", "@{u}...HEAD")
    parts = out.split()
    if len(parts) != 2:
        return (0, 0)
    try:
        behind, ahead = int(parts[0]), int(parts[1])
        return (ahead, behind)
    except ValueError:
        return (0, 0)


def workspace_status(
    root: str | Path,
    *,
    domain: str | None = None,
    org: str | None = None,
    only: list[str] | set[str] | tuple[str, ...] | None = None,
    dirty_only: bool = False,
) -> dict[str, Any]:
    """Inspect workspace repositories with dirty/ahead/behind/worktree/lease status."""
    base = Path(root).expanduser().resolve()
    scanned = _filter_scanned_repos(scan_workspace(base), domain=domain, org=org, only=only)
    repos: list[dict[str, Any]] = []
    for item in scanned:
        rp = Path(item["path"])
        changed = _changed_files_count(rp)
        dirty = changed > 0
        if dirty_only and not dirty:
            continue
        ahead, behind = _ahead_behind(rp)
        repos.append(
            {
                **item,
                "head_sha": _git_query(rp, "rev-parse", "--short", "HEAD"),
                "changed_files": changed,
                "dirty": dirty,
                "ahead": ahead,
                "behind": behind,
                "worktrees": _count_worktrees(rp),
                "active_leases": _active_leases(rp),
            }
        )
    return {
        "root": str(base),
        "count": len(repos),
        "dirty": sum(1 for r in repos if r["dirty"]),
        "ahead": sum(1 for r in repos if r["ahead"] > 0),
        "behind": sum(1 for r in repos if r["behind"] > 0),
        "canonical": sum(1 for r in repos if r["layout"] == "domain-org-project"),
        "legacy": sum(1 for r in repos if r["layout"] == "legacy-org-project"),
        "repositories": repos,
    }


def workspace_exec(
    root: str | Path,
    cmd: list[str],
    *,
    domain: str | None = None,
    org: str | None = None,
    only: list[str] | set[str] | tuple[str, ...] | None = None,
    dirty_only: bool = False,
    fail_fast: bool = False,
    runner: Callable[..., Any] = subprocess.run,
) -> dict[str, Any]:
    """Run a command inside matching workspace repositories."""
    command = [str(part) for part in cmd]
    if not command:
        raise ValueError("Command must not be empty")
    status = workspace_status(root, domain=domain, org=org, only=only, dirty_only=dirty_only)
    results: list[dict[str, Any]] = []
    for repo in status["repositories"]:
        proc = runner(command, cwd=repo["path"], capture_output=True, text=True, check=False)
        rc = int(proc.returncode)
        results.append(
            {
                "path": repo["path"],
                "relative_path": repo["relative_path"],
                "returncode": rc,
                "stdout": str(proc.stdout or ""),
                "stderr": str(proc.stderr or ""),
            }
        )
        if fail_fast and rc != 0:
            break
    return {
        "root": status["root"],
        "command": command,
        "count": len(results),
        "succeeded": sum(1 for r in results if r["returncode"] == 0),
        "failed": sum(1 for r in results if r["returncode"] != 0),
        "results": results,
    }


def _run_workspace_git_op(
    root: str | Path,
    cmd: list[str],
    *,
    success_status: str,
    guard_fn: Callable[[dict[str, Any]], str | None],
    domain: str | None = None,
    org: str | None = None,
    only: list[str] | set[str] | tuple[str, ...] | None = None,
    dry_run: bool = False,
    fail_fast: bool = False,
    runner: Callable[..., Any] = subprocess.run,
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    status = workspace_status(root, domain=domain, org=org, only=only)
    results: list[dict[str, Any]] = []
    for repo in status["repositories"]:
        base_item: dict[str, Any] = {
            "path": repo["path"],
            "relative_path": repo["relative_path"],
            "branch": repo["branch"],
            "origin": repo["origin"],
            "dry_run": dry_run,
        }
        guard_status = guard_fn(repo)
        if guard_status is not None:
            results.append({**base_item, "status": guard_status, "executed": False, "returncode": None, "stdout": "", "stderr": ""})
            continue
        if dry_run:
            results.append({**base_item, "status": "planned", "executed": False, "returncode": None, "stdout": "", "stderr": ""})
            continue
        proc = runner(cmd, cwd=repo["path"], capture_output=True, text=True, check=False)
        rc = int(proc.returncode)
        results.append(
            {
                **base_item,
                "status": success_status if rc == 0 else "error",
                "executed": True,
                "returncode": rc,
                "stdout": str(proc.stdout or ""),
                "stderr": str(proc.stderr or ""),
            }
        )
        if fail_fast and rc != 0:
            break
    return status, results


def workspace_fetch(
    root: str | Path,
    *,
    domain: str | None = None,
    org: str | None = None,
    only: list[str] | set[str] | tuple[str, ...] | None = None,
    prune: bool = True,
    dry_run: bool = False,
    fail_fast: bool = False,
    runner: Callable[..., Any] = subprocess.run,
) -> dict[str, Any]:
    """Fetch origin remotes across matching workspace repositories."""
    cmd = ["git", "fetch", "--prune"] if prune else ["git", "fetch"]
    status, results = _run_workspace_git_op(
        root,
        cmd,
        success_status="fetched",
        guard_fn=lambda repo: "skipped_no_origin" if not repo.get("origin") else None,
        domain=domain,
        org=org,
        only=only,
        dry_run=dry_run,
        fail_fast=fail_fast,
        runner=runner,
    )
    return {
        "root": status["root"],
        "dry_run": dry_run,
        "command": cmd,
        "count": len(results),
        "fetched": sum(1 for r in results if r["status"] == "fetched"),
        "planned": sum(1 for r in results if r["status"] == "planned"),
        "skipped": sum(1 for r in results if str(r["status"]).startswith("skipped")),
        "failed": sum(1 for r in results if r["status"] == "error"),
        "results": results,
    }


def _pull_guard(repo: dict[str, Any]) -> str | None:
    if not repo.get("origin"):
        return "skipped_no_origin"
    if repo.get("branch") in ("", "HEAD"):
        return "skipped_detached"
    if repo.get("dirty"):
        return "skipped_dirty"
    if repo.get("active_leases"):
        return "blocked_active_lease"
    return None


def workspace_pull(
    root: str | Path,
    *,
    domain: str | None = None,
    org: str | None = None,
    only: list[str] | set[str] | tuple[str, ...] | None = None,
    dry_run: bool = False,
    fail_fast: bool = False,
    runner: Callable[..., Any] = subprocess.run,
) -> dict[str, Any]:
    """Fail-closed `git pull --ff-only` across clean, unleased workspace repositories."""
    cmd = ["git", "pull", "--ff-only"]
    status, results = _run_workspace_git_op(
        root,
        cmd,
        success_status="pulled",
        guard_fn=_pull_guard,
        domain=domain,
        org=org,
        only=only,
        dry_run=dry_run,
        fail_fast=fail_fast,
        runner=runner,
    )
    return {
        "root": status["root"],
        "dry_run": dry_run,
        "command": cmd,
        "count": len(results),
        "pulled": sum(1 for r in results if r["status"] == "pulled"),
        "planned": sum(1 for r in results if r["status"] == "planned"),
        "skipped": sum(1 for r in results if str(r["status"]).startswith("skipped")),
        "blocked": sum(1 for r in results if str(r["status"]).startswith("blocked")),
        "failed": sum(1 for r in results if r["status"] == "error"),
        "results": results,
    }


