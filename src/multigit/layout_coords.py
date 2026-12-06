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


