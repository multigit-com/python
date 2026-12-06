# SPDX-License-Identifier: Apache-2.0
"""Normalized multi-forge repository listing for GitHub, GitLab, Gitea/Forgejo, Bitbucket, and OneDev."""

from __future__ import annotations

import base64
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


def _basic_or_bearer(token: str, username: str | None) -> str:
    user = (username or "").strip()
    if user:
        raw = base64.b64encode(f"{user}:{token}".encode("utf-8")).decode("ascii")
        return f"Basic {raw}"
    return f"Bearer {token}"


def _strip_url_userinfo(url: str) -> str:
    if not url or "@" not in url:
        return url
    parts = urlsplit(url)
    if parts.username is None and parts.password is None:
        return url
    if not parts.hostname:
        return url
    host = f"[{parts.hostname}]" if ":" in parts.hostname else parts.hostname
    netloc = f"{host}:{parts.port}" if parts.port else host
    query = f"?{parts.query}" if parts.query else ""
    frag = f"#{parts.fragment}" if parts.fragment else ""
    return f"{parts.scheme}://{netloc}{parts.path}{query}{frag}"


def list_repositories(
    provider: str,
    token: str,
    origin: str,
    *,
    org: str | None = None,
    username: str | None = None,
    transport: Transport | None = None,
) -> list[dict[str, Any]]:
    """List repositories from github, gitlab, gitea, bitbucket, or onedev and normalize their fields."""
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
    elif prov == "bitbucket":
        headers["Authorization"] = _basic_or_bearer(token, username)
        path = f"/2.0/repositories/{quote(org, safe='')}?pagelen=100" if org else "/2.0/repositories?role=member&pagelen=100"
    elif prov == "onedev":
        headers["Authorization"] = _basic_or_bearer(token, username)
        if org:
            query_expr = f'"Path" is "{org}/*"'
            path = f"/~api/projects?query={quote(query_expr, safe='')}&offset=0&count=100"
        else:
            path = "/~api/projects?offset=0&count=100"
    else:
        raise ForgeError(
            f"Repository listing supports github, gitlab, gitea, bitbucket, onedev; got {provider!r}"
        )

    fn = transport or _http_transport
    status, raw = fn("GET", base + path, headers, None)
    try:
        payload = json.loads(raw or b"[]")
    except ValueError:
        raise ForgeError(f"{prov} returned non-JSON response (HTTP {status})") from None

    if prov == "bitbucket":
        items = payload.get("values") if isinstance(payload, dict) else None
    else:
        items = payload

    if status >= 400 or not isinstance(items, list):
        msg = payload.get("message") if isinstance(payload, dict) else f"HTTP {status}"
        raise ForgeError(f"{prov} repository listing failed: {msg}")

    out: list[dict[str, Any]] = []
    host = urlsplit(base).hostname or ""
    for item in items:
        if not isinstance(item, dict):
            continue
        if prov == "gitlab":
            clone_url = str(item.get("http_url_to_repo") or "")
            ssh_url = str(item.get("ssh_url_to_repo") or "")
            full_name = str(item.get("path_with_namespace") or item.get("name") or "")
            private = str(item.get("visibility") or "") != "public"
            default_branch = str(item.get("default_branch") or "main")
        elif prov == "bitbucket":
            links_clone = (item.get("links") or {}).get("clone") or []
            clone_url = ""
            ssh_url = ""
            if isinstance(links_clone, list):
                for entry in links_clone:
                    if not isinstance(entry, dict):
                        continue
                    cname = str(entry.get("name") or "").lower()
                    href = str(entry.get("href") or "")
                    if cname == "https" and href:
                        clone_url = _strip_url_userinfo(href)
                    elif cname == "ssh" and href:
                        ssh_url = href
            full_name = str(item.get("full_name") or item.get("slug") or "")
            private = bool(item.get("is_private", True))
            mainbranch = item.get("mainbranch")
            default_branch = str(mainbranch.get("name") if isinstance(mainbranch, dict) else "") or "main"
        elif prov == "onedev":
            raw_path = str(item.get("path") or item.get("name") or "").strip("/")
            if not raw_path:
                continue
            onedev_host = host or "onedev.local"
            full_name = raw_path if "/" in raw_path else f"{org or 'default'}/{raw_path}"
            clone_url = f"{base}/{raw_path}.git"
            ssh_url = f"ssh://git@{onedev_host}/{raw_path}.git"
            private = not bool(item.get("guestRoleId"))
            default_branch = str(item.get("defaultBranch") or "main")
        else:
            clone_url = str(item.get("clone_url") or "")
            ssh_url = str(item.get("ssh_url") or "")
            full_name = str(item.get("full_name") or item.get("name") or "")
            private = bool(item.get("private", False))
            default_branch = str(item.get("default_branch") or "main")

        coord_source = (
            f"{host or 'onedev.local'}/{full_name}"
            if prov == "onedev"
            else (clone_url or ssh_url or f"{host or 'bitbucket.org'}/{full_name}")
        )
        coord = parse_coordinate(coord_source)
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
                "default_branch": default_branch,
            }
        )
    return out
