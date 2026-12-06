# SPDX-License-Identifier: Apache-2.0
"""Canonical [domain]/[org]/[project] workspace layout and multi-forge repository sync."""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable
from urllib.parse import urlsplit

_SEGMENT_RE = re.compile(r"^[A-Za-z0-9._-]+$")
_DOMAIN_RE = re.compile(r"^[a-z0-9](?:[a-z0-9.-]*[a-z0-9])?$")
_SCP_RE = re.compile(r"^(?:[^@/\s]+@)?([A-Za-z0-9.-]+):(.+)$")
_SKIP_SCAN_DIRS = {".git", "node_modules", ".venv", "venv", ".worktrees", "__pycache__"}
_ACTIVE_LEASE_STATES = {"active", "claimed", "in_progress", "leased"}


@dataclass(frozen=True)
class RepoCoordinate:
    domain: str
    org: str
    project: str

    @property
    def canonical_path(self) -> str:
        return f"{self.domain}/{self.org}/{self.project}"

    @property
    def detected_provider(self) -> str:
        d = self.domain.lower()
        if "github" in d:
            return "github"
        if "gitlab" in d:
            return "gitlab"
        if "gitea" in d or "forgejo" in d:
            return "gitea"
        if "bitbucket" in d:
            return "bitbucket"
        if "onedev" in d:
            return "onedev"
        return "git"

    @property
    def lockerless_origin(self) -> str:
        if self.domain.lower() == "github.com":
            return "https://api.github.com"
        return f"https://{self.domain.lower()}"


def _validate_segment(seg: str, *, label: str) -> str:
    cleaned = seg.strip()
    if not cleaned or cleaned in {".", ".."} or "\\" in cleaned or not _SEGMENT_RE.fullmatch(cleaned):
        raise ValueError(f"Invalid {label} segment: {seg!r}")
    return cleaned


def parse_coordinate(raw: str) -> RepoCoordinate:
    """Parse HTTPS/SSH/SCP remote URLs or canonical domain/org/project paths into RepoCoordinate."""
    text = (raw or "").strip()
    if not text or any(ord(c) < 32 for c in text) or "\\" in text:
        raise ValueError(f"Invalid repository coordinate: {raw!r}")

    domain = ""
    raw_path = ""

    if "://" in text:
        parsed = urlsplit(text)
        if not parsed.hostname:
            raise ValueError(f"Missing host in repository URL: {raw!r}")
        domain = parsed.hostname.lower()
        raw_path = parsed.path
    else:
        scp = _SCP_RE.fullmatch(text)
        if scp and "/" not in text.split(":", 1)[0]:
            domain = scp.group(1).lower()
            raw_path = scp.group(2)
        else:
            parts = [p for p in text.strip("/").split("/") if p != ""]
            if len(parts) < 3:
                raise ValueError(f"Expected <domain>/<org>/<project>, got: {raw!r}")
            domain = parts[0].split(":", 1)[0].lower()
            raw_path = "/".join(parts[1:])

    if not domain or domain in {".", ".."} or not _DOMAIN_RE.fullmatch(domain):
        raise ValueError(f"Invalid domain in coordinate: {domain!r}")

    path_parts = [p for p in raw_path.strip("/").split("/") if p != ""]
    if len(path_parts) < 2:
        raise ValueError(f"Expected <org>/<project> in {raw!r}")

    validated_parts = [_validate_segment(p, label="path") for p in path_parts]
    project = validated_parts[-1]
    if project.endswith(".git") and len(project) > 4:
        project = project[:-4]
    project = _validate_segment(project, label="project")
    org = "/".join(validated_parts[:-1])
    return RepoCoordinate(domain=domain, org=org, project=project)


def workspace_path(root: str | Path, coord: RepoCoordinate | str) -> Path:
    resolved = coord if isinstance(coord, RepoCoordinate) else parse_coordinate(coord)
    base = Path(root).expanduser()
    return base / resolved.domain / Path(*resolved.org.split("/")) / resolved.project


def _git_query(repo: Path, *args: str) -> str:
    try:
        proc = subprocess.run(
            ["git", "-C", str(repo), *args],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
        return proc.stdout.strip() if proc.returncode == 0 else ""
    except (OSError, subprocess.SubprocessError):
        return ""


def scan_workspace(root: str | Path) -> list[dict[str, Any]]:
    """Scan <root> without following symlinks and classify repos as domain-org-project or legacy-org-project."""
    base = Path(root).expanduser().resolve()
    if not base.is_dir():
        raise FileNotFoundError(f"Workspace root does not exist: {base}")

    discovered: list[dict[str, Any]] = []
    for current, dirs, _files in os.walk(base, followlinks=False):
        cur_path = Path(current)
        if cur_path != base and ((cur_path / ".git").is_dir() or (cur_path / ".git").is_file()):
            dirs[:] = []
            rel_parts = cur_path.relative_to(base).parts
            origin = _git_query(cur_path, "remote", "get-url", "origin")
            branch = _git_query(cur_path, "rev-parse", "--abbrev-ref", "HEAD")

            if len(rel_parts) >= 3 and ("." in rel_parts[0] or rel_parts[0] == "localhost"):
                layout = "domain-org-project"
                domain = rel_parts[0]
                org = "/".join(rel_parts[1:-1])
                project = rel_parts[-1]
            elif len(rel_parts) == 2:
                layout = "legacy-org-project"
                domain = ""
                org, project = rel_parts
            else:
                layout = "other"
                domain = ""
                org = ""
                project = rel_parts[-1] if rel_parts else cur_path.name

            discovered.append(
                {
                    "path": str(cur_path),
                    "relative_path": "/".join(rel_parts),
                    "layout": layout,
                    "domain": domain,
                    "org": org,
                    "project": project,
                    "origin": origin,
                    "branch": branch,
                }
            )
            continue

        dirs[:] = sorted(
            d
            for d in dirs
            if d not in _SKIP_SCAN_DIRS and not d.startswith(".") and not (cur_path / d).is_symlink()
        )

    return sorted(discovered, key=lambda item: item["relative_path"])


def _count_worktrees(repo: Path) -> int:
    """Count git worktrees attached to repo; returns 1 on empty/unavailable output."""
    out = _git_query(repo, "worktree", "list", "--porcelain")
    if not out:
        return 1
    count = sum(1 for line in out.splitlines() if line.startswith("worktree "))
    return count or 1


def _active_leases(repo: Path) -> list[str]:
    """Return sorted active lease filenames under <repo>/.subactor/leases/*.json."""
    leases_dir = repo / ".subactor" / "leases"
    if not leases_dir.is_dir():
        return []
    active: list[str] = []
    for lf in sorted(leases_dir.glob("*.json")):
        try:
            data = json.loads(lf.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if isinstance(data, dict):
            state = str(data.get("status") or data.get("state") or "").strip().lower()
            if state in _ACTIVE_LEASE_STATES:
                active.append(lf.name)
    return active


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
