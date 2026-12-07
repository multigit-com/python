# SPDX-License-Identifier: Apache-2.0
"""Provider specifications mapping Git & ticket systems to Lockerless entries and Planfile env vars."""

from __future__ import annotations

import json
import os
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Mapping
from urllib.parse import urlsplit


@dataclass(frozen=True)
class FieldBinding:
    field: str
    env_var: str
    required: bool = True


@dataclass(frozen=True)
class ProviderSpec:
    id: str
    name: str
    default_entry: str
    default_origin: str
    origin_env_var: str | None
    fields: tuple[FieldBinding, ...]
    password_file_env: str | None = None
    url_env_var: str | None = None

    def normalized_origin(self, raw_origin: str | None = None) -> str:
        candidate = (raw_origin or os.environ.get(self.origin_env_var or "", "") or self.default_origin).strip()
        parts = urlsplit(candidate)
        if parts.scheme != "https" or not parts.netloc:
            raise ValueError(f"Provider {self.id} requires an https:// origin, got {candidate!r}")
        return f"https://{parts.netloc.lower()}"


PROVIDERS: dict[str, ProviderSpec] = {
    "github": ProviderSpec(
        id="github",
        name="GitHub",
        default_entry="github",
        default_origin="https://api.github.com",
        origin_env_var="GITHUB_API_URL",
        fields=(FieldBinding("api_key", "GITHUB_TOKEN"),),
    ),
    "gitlab": ProviderSpec(
        id="gitlab",
        name="GitLab",
        default_entry="gitlab",
        default_origin="https://gitlab.com",
        origin_env_var="GITLAB_URL",
        url_env_var="GITLAB_URL",
        fields=(FieldBinding("api_key", "GITLAB_TOKEN"),),
    ),
    "onedev": ProviderSpec(
        id="onedev",
        name="OneDev",
        default_entry="onedev",
        default_origin="https://onedev.local",
        origin_env_var="ONEDEV_ORIGIN",
        url_env_var="ONEDEV_URL",
        fields=(
            FieldBinding("username", "ONEDEV_USER", required=False),
            FieldBinding("password", "ONEDEV_PASSWORD"),
        ),
        password_file_env="ONEDEV_PASSWORD_FILE",
    ),
    "gitea": ProviderSpec(
        id="gitea",
        name="Gitea / Forgejo",
        default_entry="gitea",
        default_origin="https://gitea.local",
        origin_env_var="GITEA_URL",
        url_env_var="GITEA_URL",
        fields=(FieldBinding("api_key", "GITEA_TOKEN"),),
    ),
    "bitbucket": ProviderSpec(
        id="bitbucket",
        name="Bitbucket",
        default_entry="bitbucket",
        default_origin="https://api.bitbucket.org",
        origin_env_var="BITBUCKET_URL",
        fields=(
            FieldBinding("username", "BITBUCKET_USERNAME", required=False),
            FieldBinding("api_key", "BITBUCKET_TOKEN"),
        ),
    ),
    "jira": ProviderSpec(
        id="jira",
        name="Jira",
        default_entry="jira",
        default_origin="https://your-domain.atlassian.net",
        origin_env_var="JIRA_URL",
        url_env_var="JIRA_URL",
        fields=(
            FieldBinding("username", "JIRA_EMAIL", required=False),
            FieldBinding("api_key", "JIRA_TOKEN"),
        ),
    ),
    "linear": ProviderSpec(
        id="linear",
        name="Linear",
        default_entry="linear",
        default_origin="https://api.linear.app",
        origin_env_var="LINEAR_API_URL",
        fields=(FieldBinding("api_key", "LINEAR_API_KEY"),),
    ),
    "tellmesh": ProviderSpec(
        id="tellmesh",
        name="TellMesh",
        default_entry="tellmesh",
        default_origin="https://tellmesh.com",
        origin_env_var="TELLMESH_BASE_URL",
        url_env_var="TELLMESH_BASE_URL",
        fields=(
            FieldBinding("device_token", "TELLMESH_DEVICE_TOKEN"),
            FieldBinding("device_id", "TELLMESH_DEVICE_ID", required=False),
            FieldBinding("gateway", "TELLMESH_GATEWAY", required=False),
        ),
    ),
    "plesk": ProviderSpec(
        id="plesk",
        name="Plesk SSH CA",
        default_entry="plesk-ssh-ca",
        default_origin="https://plesk.example.com",
        origin_env_var="PLESK_CA_ORIGIN",
        url_env_var="PLESK_CA_ORIGIN",
        fields=(
            FieldBinding("ca_private_key", "PLESK_SSH_CA_KEY", required=False),
            FieldBinding("ssh_target", "ECOSYS_SSH_TARGET", required=False),
        ),
    ),
}


def load_provider_overrides(config_path: str | Path | None = None) -> dict[str, dict[str, Any]]:
    """Load optional multi-account / custom-origin overrides from JSON (multigit-lockerless.json)."""
    candidate = config_path or os.environ.get("MULTIGIT_LOCKERLESS_CONFIG")
    if candidate is None:
        default_file = Path("multigit-lockerless.json")
        if not default_file.is_file():
            return {}
        candidate = default_file
    path = Path(candidate)
    if not path.is_file():
        raise FileNotFoundError(f"Config file not found: {path}")
    data = json.loads(path.read_text(encoding="utf-8"))
    raw = data.get("providers", data) if isinstance(data, dict) else {}
    if not isinstance(raw, dict):
        return {}
    return {str(k).lower(): dict(v) for k, v in raw.items() if isinstance(v, dict)}


def resolve_provider_specs(
    names: list[str] | tuple[str, ...],
    overrides: Mapping[str, Mapping[str, Any]] | None = None,
) -> list[tuple[ProviderSpec, str, str]]:
    """Return [(ProviderSpec, entry_name, https_origin)] for requested provider or profile names."""
    overrides = overrides or {}
    resolved: list[tuple[ProviderSpec, str, str]] = []
    for raw_name in names:
        key = raw_name.strip().lower()
        if not key:
            continue
        ov = overrides.get(key, {})
        base_id = str(ov.get("provider", key)).strip().lower()
        if base_id not in PROVIDERS:
            supported = ", ".join(sorted(PROVIDERS))
            raise ValueError(f"Unsupported provider {raw_name!r}. Supported: {supported}")
        spec = PROVIDERS[base_id]
        entry = str(ov.get("entry") or ov.get("entry_name") or spec.default_entry).strip()
        origin = spec.normalized_origin(ov.get("origin"))
        resolved.append((spec, entry, origin))
    return resolved
