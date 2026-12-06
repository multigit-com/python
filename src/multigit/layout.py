# SPDX-License-Identifier: Apache-2.0
"""Canonical [domain]/[org]/[project] workspace layout and multi-forge repository sync."""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path
from typing import Any, Callable

from .layout_coords import (
    _ACTIVE_LEASE_STATES, _DOMAIN_RE, _SCP_RE, _SEGMENT_RE, _SKIP_SCAN_DIRS,
    RepoCoordinate, _active_leases, _count_worktrees, _git_query, _validate_segment,
    parse_coordinate, scan_workspace, workspace_path,
)
from .layout_ops import (
    _ahead_behind, _changed_files_count, _filter_scanned_repos, _pull_guard,
    _run_workspace_git_op, workspace_exec, workspace_fetch, workspace_pull, workspace_status,
)

def inspect_planfile_repos(
    root: str | Path,
    *,
    domain: str | None = None,
    org: str | None = None,
    only: list[str] | set[str] | tuple[str, ...] | None = None,
) -> dict[str, Any]:
    """Read-only discovery of Planfile configs, ticket indexes, and ticket directories across repos."""
    status = workspace_status(root, domain=domain, org=org, only=only)
    items: list[dict[str, Any]] = []
    for repo in status["repositories"]:
        rp = Path(repo["path"])
        configs: set[str] = set()
        for pat in ("planfile.yaml", "planfile.yml", "*.planfile.yaml", "*.planfile.yml"):
            for match in rp.glob(pat):
                if match.is_file():
                    configs.add(match.name)
        for cfg_rel in (".planfile/config.yaml", ".planfile/config.yml"):
            if (rp / cfg_rel).is_file():
                configs.add(cfg_rel)

        has_planfile_dir = (rp / ".planfile").is_dir()
        tickets_index = "project/TICKETS.md" if (rp / "project" / "TICKETS.md").is_file() else ""
        project_dir = rp / "project"
        ticket_dirs_count = sum(1 for p in project_dir.glob("ticket-*") if p.is_dir()) if project_dir.is_dir() else 0
        sorted_configs = sorted(configs)
        enabled = bool(sorted_configs or has_planfile_dir or tickets_index or ticket_dirs_count > 0)
        items.append(
            {
                "path": repo["path"],
                "relative_path": repo["relative_path"],
                "layout": repo["layout"],
                "branch": repo["branch"],
                "dirty": repo["dirty"],
                "planfile_enabled": enabled,
                "planfile_configs": sorted_configs,
                "has_planfile_dir": has_planfile_dir,
                "tickets_index": tickets_index,
                "ticket_dirs_count": ticket_dirs_count,
                "active_leases": repo["active_leases"],
            }
        )
    return {
        "root": status["root"],
        "count": len(items),
        "planfile_enabled": sum(1 for r in items if r["planfile_enabled"]),
        "repositories": items,
    }


def plan_migrate_legacy(
    source_root: str | Path,
    target_root: str | Path,
    *,
    org: str | None = None,
    only: list[str] | set[str] | tuple[str, ...] | None = None,
) -> list[dict[str, Any]]:
    """Read-only migration plan from <source_root>/<org>/<project> to <target_root>/<domain>/<org>/<project>."""
    legacy_items = [item for item in scan_workspace(source_root) if item["layout"] == "legacy-org-project"]
    items = _filter_scanned_repos(legacy_items, org=org, only=only)
    plan: list[dict[str, Any]] = []
    for item in items:
        origin = item.get("origin", "")
        repo_path = Path(item["path"])
        wt_count = _count_worktrees(repo_path)
        leases = _active_leases(repo_path)
        base_entry: dict[str, Any] = {
            "source_path": item["path"],
            "origin": origin,
            "org": item["org"],
            "project": item["project"],
            "worktrees": wt_count,
            "active_leases": leases,
        }

        if not origin:
            plan.append(
                {
                    **base_entry,
                    "target_path": "",
                    "canonical_path": "",
                    "status": "missing_origin",
                    "conflict": False,
                }
            )
            continue
        try:
            coord = parse_coordinate(origin)
        except ValueError:
            plan.append(
                {
                    **base_entry,
                    "target_path": "",
                    "canonical_path": "",
                    "status": "unparseable_origin",
                    "conflict": False,
                }
            )
            continue

        dest = workspace_path(target_root, coord)
        conflict = dest.exists() or dest.is_symlink()
        if wt_count > 1:
            status = "blocked_worktrees"
        elif leases:
            status = "blocked_active_lease"
        elif conflict:
            status = "conflict"
        else:
            status = "ready"

        plan.append(
            {
                **base_entry,
                "target_path": str(dest),
                "canonical_path": coord.canonical_path,
                "status": status,
                "conflict": conflict,
            }
        )
    return plan


def execute_migrate_legacy(
    source_root: str | Path,
    target_root: str | Path,
    *,
    apply: bool = False,
    symlink_legacy: bool = True,
    org: str | None = None,
    only: list[str] | set[str] | tuple[str, ...] | None = None,
) -> list[dict[str, Any]]:
    """Safely move ready legacy <org>/<project> checkouts into <domain>/<org>/<project> layout."""
    planned = plan_migrate_legacy(source_root, target_root, org=org, only=only)
    results: list[dict[str, Any]] = []
    for entry in planned:
        item = {
            **entry,
            "dry_run": not apply,
            "executed": False,
            "symlink_created": False,
        }
        if apply and entry["status"] == "ready":
            src = Path(entry["source_path"])
            dest = Path(entry["target_path"])
            if dest.exists() or dest.is_symlink():
                item["status"] = "conflict"
                item["conflict"] = True
            else:
                dest.parent.mkdir(parents=True, exist_ok=True)
                shutil.move(str(src), str(dest))
                if symlink_legacy:
                    src.symlink_to(dest)
                    item["symlink_created"] = True
                item["executed"] = True
                item["status"] = "migrated"
        results.append(item)
    return results


def clone_coordinate(
    root: str | Path,
    target: str,
    *,
    use_ssh: bool | None = None,
    dry_run: bool = False,
    runner: Callable[..., Any] = subprocess.run,
) -> dict[str, Any]:
    """Clone or fetch a single repository target into <root>/<domain>/<org>/<project>."""
    raw = (target or "").strip()
    coord = parse_coordinate(raw)
    ssh_url = f"git@{coord.domain}:{coord.org}/{coord.project}.git"
    clone_url = f"https://{coord.domain}/{coord.org}/{coord.project}.git"

    if raw.startswith(("http://", "https://")):
        clone_url = raw
        effective_ssh = bool(use_ssh) if use_ssh is not None else False
    elif raw.startswith("ssh://") or (_SCP_RE.fullmatch(raw) and "/" not in raw.split(":", 1)[0]):
        ssh_url = raw
        effective_ssh = True if use_ssh is None else use_ssh
    else:
        effective_ssh = True if use_ssh is None else use_ssh

    repo_spec = {
        "canonical_path": coord.canonical_path,
        "ssh_url": ssh_url,
        "clone_url": clone_url,
    }
    return sync_repositories(root, [repo_spec], use_ssh=effective_ssh, dry_run=dry_run, runner=runner)[0]


def sync_repositories(
    root: str | Path,
    repos: list[dict[str, Any]],
    *,
    use_ssh: bool = True,
    dry_run: bool = True,
    runner: Callable[..., Any] = subprocess.run,
) -> list[dict[str, Any]]:
    """Clone or fetch repositories into <root>/<domain>/<org>/<project>."""
    base = Path(root).expanduser()
    results: list[dict[str, Any]] = []
    for repo in repos:
        raw_coord = (
            repo.get("canonical_path")
            or (f"{repo['domain']}/{repo['org']}/{repo['project']}" if repo.get("domain") and repo.get("org") and repo.get("project") else "")
            or repo.get("clone_url")
            or repo.get("ssh_url")
            or ""
        )
        coord = parse_coordinate(str(raw_coord))
        target = workspace_path(base, coord)
        ssh_url = str(repo.get("ssh_url") or "")
        clone_url = str(repo.get("clone_url") or "")
        remote_url = ssh_url if (use_ssh and ssh_url) else (clone_url or ssh_url)

        if not target.exists():
            action = "clone"
            cmd = ["git", "clone", remote_url, str(target)]
        elif (target / ".git").is_dir() or (target / ".git").is_file():
            action = "fetch"
            cmd = ["git", "-C", str(target), "fetch", "--prune"]
        else:
            action = "conflict"
            cmd = []

        executed = False
        if not dry_run and cmd:
            if action == "clone":
                target.parent.mkdir(parents=True, exist_ok=True)
            runner(cmd, check=True)
            executed = True

        results.append(
            {
                "canonical_path": coord.canonical_path,
                "target_path": str(target),
                "remote_url": remote_url,
                "action": action,
                "dry_run": dry_run,
                "executed": executed,
            }
        )
    return results
