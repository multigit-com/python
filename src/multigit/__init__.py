# SPDX-License-Identifier: Apache-2.0
"""MultiGit CLI & Python SDK with PersonAuth RFC 8628 and Lockerless credential leases."""

from .forges import ForgeError, list_repositories
from .layout import (
    RepoCoordinate,
    parse_coordinate,
    plan_migrate_legacy,
    scan_workspace,
    sync_repositories,
    workspace_path,
)
from .lockerless_bridge import (
    LockerlessClient,
    LockerlessError,
    build_lockerless_client,
    check_providers,
    clear_vault_token,
    connect_lockerless_share,
    lease_provider_env,
    load_vault_token,
    parse_share_input,
    planfile_leased_environment,
    resolve_lockerless_token,
    save_vault_token,
    vault_store_path,
)
from .personauth import (
    DEFAULT_CLIENT_ID,
    DEFAULT_ISSUER,
    PersonAuthDeviceClient,
    PersonAuthError,
    clear_token,
    load_token,
    save_token,
    token_store_path,
)
from .providers import PROVIDERS, ProviderSpec, load_provider_overrides, resolve_provider_specs

__all__ = [
    "DEFAULT_CLIENT_ID",
    "DEFAULT_ISSUER",
    "ForgeError",
    "LockerlessClient",
    "LockerlessError",
    "PROVIDERS",
    "PersonAuthDeviceClient",
    "PersonAuthError",
    "ProviderSpec",
    "RepoCoordinate",
    "build_lockerless_client",
    "check_providers",
    "clear_token",
    "clear_vault_token",
    "connect_lockerless_share",
    "lease_provider_env",
    "list_repositories",
    "load_provider_overrides",
    "load_token",
    "load_vault_token",
    "parse_coordinate",
    "parse_share_input",
    "plan_migrate_legacy",
    "planfile_leased_environment",
    "resolve_lockerless_token",
    "resolve_provider_specs",
    "save_token",
    "save_vault_token",
    "scan_workspace",
    "sync_repositories",
    "token_store_path",
    "vault_store_path",
    "workspace_path",
]
