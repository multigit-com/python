# SPDX-License-Identifier: Apache-2.0
"""Normalized multi-forge repository listing for GitHub, GitLab, and Gitea/Forgejo."""

from __future__ import annotations

import json
from typing import Any, Callable
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener

from .layout import parse_coordinate

Transport = Callable[[str, str, dict[str, str], bytes | None], tuple[int, bytes]]
_MAX_RESPONSE = 2_097_152


class ForgeError(RuntimeError):
    pass


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args: Any, **kwargs: Any) -> None:
        return None


def _http_transport(method: str, url: str, headers: dict[str, str], body: bytes | None) -> tuple[int, bytes]:
    req = Request(url, data=body, method=method, headers=headers)
    try:
        with build_opener(_NoRedirect).open(req, timeout=30) as resp:
            return resp.status, resp.read(_MAX_RESPONSE + 1)[:_MAX_RESPONSE]
    except HTTPError as exc:
        return exc.code, exc.read(_MAX_RESPONSE)
    except URLError as exc:
        raise ForgeError(f"Cannot reach {urlsplit(url).netloc}: {exc.reason}") from None


def _check_origin(origin: str) -> str:
    cleaned = origin.strip().rstrip("/")
    parts = urlsplit(cleaned)
    loopback = parts.hostname in {"localhost", "127.0.0.1", "::1"}
    if parts.scheme != "https" and not (parts.scheme == "http" and loopback):
        raise ForgeError("Forge origin must use https (http only for localhost)")
    return cleaned


def list_repositories(
    provider: str,
    token: str,
    origin: str,
    *,
    org: str | None = None,
    transport: Transport | None = None,
) -> list[dict[str, Any]]:
    """List repositories from github, gitlab, or gitea and normalize their fields."""
    prov = provider.strip().lower()
    base = _check_origin(origin)
    headers: dict[str, str] = {"Accept": "application/json", "User-Agent": "multigit-cli"}

    if prov == "github":
        headers["Accept"] = "application/vnd.github+json"
        headers["Authorization"] = f"Bearer {token}"
        path = f"/orgs/{quote(org, safe='')}/repos?per_page=100" if org else "/user/repos?per_page=100"
    elif prov == "gitlab":
        headers["PRIVATE-TOKEN"] = token
        path = (
            f"/api/v4/groups/{quote(org, safe='')}/projects?per_page=100"
            if org
            else "/api/v4/projects?membership=true&per_page=100"
        )
    elif prov == "gitea":
        headers["Authorization"] = f"token {token}"
        path = f"/api/v1/orgs/{quote(org, safe='')}/repos?limit=100" if org else "/api/v1/user/repos?limit=100"
    else:
        raise ForgeError(f"Repository listing supports github, gitlab, gitea; got {provider!r}")

    fn = transport or _http_transport
    status, raw = fn("GET", base + path, headers, None)
    try:
        payload = json.loads(raw or b"[]")
    except ValueError:
        raise ForgeError(f"{prov} returned non-JSON response (HTTP {status})") from None
    if status >= 400 or not isinstance(payload, list):
        msg = payload.get("message") if isinstance(payload, dict) else f"HTTP {status}"
        raise ForgeError(f"{prov} repository listing failed: {msg}")

    out: list[dict[str, Any]] = []
    for item in payload:
        if not isinstance(item, dict):
            continue
        if prov == "gitlab":
            clone_url = str(item.get("http_url_to_repo") or "")
            ssh_url = str(item.get("ssh_url_to_repo") or "")
            full_name = str(item.get("path_with_namespace") or item.get("name") or "")
            private = str(item.get("visibility") or "") != "public"
        else:
            clone_url = str(item.get("clone_url") or "")
            ssh_url = str(item.get("ssh_url") or "")
            full_name = str(item.get("full_name") or item.get("name") or "")
            private = bool(item.get("private", False))

        coord = parse_coordinate(clone_url or ssh_url or f"{urlsplit(base).hostname}/{full_name}")
        out.append(
            {
                "provider": prov,
                "domain": coord.domain,
                "org": coord.org,
                "project": coord.project,
                "canonical_path": coord.canonical_path,
                "full_name": full_name,
                "clone_url": clone_url,
                "ssh_url": ssh_url,
                "private": private,
                "default_branch": str(item.get("default_branch") or "main"),
            }
        )
    return out
