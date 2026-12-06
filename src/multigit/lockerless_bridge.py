# SPDX-License-Identifier: Apache-2.0
"""Bridge to lockerless.Client for secret metadata checks and short-lived Planfile credential leases."""

from __future__ import annotations

import os
import tempfile
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator, Mapping

from .lockerless_vault_store import (
    DEFAULT_LOCKERLESS_URL,
    LockerlessClient,
    LockerlessError,
    _SHARE_ID_RE,
    _VAULT_TOKEN_RE,
    _b64u_decode,
    _import_lockerless,
    clear_vault_token,
    connect_lockerless_share,
    decrypt_e2e_share,
    load_vault_token,
    parse_share_input,
    resolve_lockerless_token,
    save_vault_token,
    vault_store_path,
)
from .providers import resolve_provider_specs

__all__ = [
    "DEFAULT_LOCKERLESS_URL",
    "LockerlessClient",
    "LockerlessError",
    "vault_store_path",
    "save_vault_token",
    "load_vault_token",
    "clear_vault_token",
    "parse_share_input",
    "decrypt_e2e_share",
    "connect_lockerless_share",
    "resolve_lockerless_token",
    "build_lockerless_client",
    "check_providers",
    "lease_provider_env",
    "planfile_leased_environment",
]


def build_lockerless_client(
    base_url: str | None = None,
    token: str | None = None,
    *,
    transport: Any | None = None,
    auth_path: Path | None = None,
    vault_path: Path | None = None,
) -> Any:
    resolved_token = resolve_lockerless_token(token, auth_path=auth_path, vault_path=vault_path)
    return LockerlessClient(base_url=base_url, token=resolved_token, transport=transport)


def check_providers(
    client: Any,
    provider_names: list[str] | tuple[str, ...],
    overrides: Mapping[str, Mapping[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    """Inspect secret metadata in Lockerless without revealing any secret values."""
    resp = client.call("secret.list")
    entries = resp.get("secrets") or resp.get("entries") or []
    by_name = {str(e.get("name", "")).lower(): e for e in entries if isinstance(e, dict)}

    report: list[dict[str, Any]] = []
    for spec, entry_name, origin in resolve_provider_specs(provider_names, overrides):
        entry = by_name.get(entry_name.lower())
        available_fields = set(str(f) for f in (entry.get("fields") or [])) if entry else set()
        available_origins = [str(o) for o in (entry.get("origins") or [])] if entry else []
        missing_required = [b.field for b in spec.fields if b.required and b.field not in available_fields]
        origin_ok = origin.lower() in {o.lower() for o in available_origins} if entry else False
        report.append(
            {
                "provider": spec.id,
                "name": spec.name,
                "entry": entry_name,
                "origin": origin,
                "present": entry is not None,
                "origin_matched": origin_ok,
                "missing_fields": missing_required,
                "ready": bool(entry is not None and origin_ok and not missing_required),
                "env_vars": [b.env_var for b in spec.fields],
            }
        )
    return report


def _is_missing_field_error(exc: Exception) -> bool:
    err = str(getattr(exc, "error", "") or "").lower()
    msg = str(exc).lower()
    return err in {"vault_field_empty", "not_found", "vault_field_not_leasable"} or "vault_field_empty" in msg


def lease_provider_env(
    client: Any,
    provider_names: list[str] | tuple[str, ...],
    *,
    purpose: str,
    ttl: int = 120,
    ticket_id: str | None = None,
    trace_id: str | None = None,
    overrides: Mapping[str, Mapping[str, Any]] | None = None,
) -> tuple[dict[str, str], list[dict[str, Any]]]:
    """Lease short-lived secrets for requested providers and return (env_updates, secret-free receipts)."""
    env_updates: dict[str, str] = {}
    receipts: list[dict[str, Any]] = []

    for spec, entry_name, origin in resolve_provider_specs(provider_names, overrides):
        if spec.url_env_var and spec.url_env_var not in env_updates:
            env_updates[spec.url_env_var] = origin
        for binding in spec.fields:
            kwargs: dict[str, Any] = {
                "name": entry_name,
                "origin": origin,
                "field": binding.field,
                "purpose": purpose,
                "ttl": max(15, min(300, int(ttl))),
            }
            if ticket_id:
                kwargs["ticket_id"] = ticket_id
            if trace_id:
                kwargs["trace_id"] = trace_id
            try:
                resp = client.call("lease.issue", **kwargs)
            except Exception as exc:
                if not binding.required and _is_missing_field_error(exc):
                    continue
                raise

            secret_val = str(resp.get("secret", ""))
            if not secret_val:
                if not binding.required:
                    continue
                raise LockerlessError(f"Empty secret returned for {entry_name}.{binding.field}")

            env_updates[binding.env_var] = secret_val
            receipts.append(
                {
                    "provider": spec.id,
                    "entry": str(resp.get("vault_entry_id") or entry_name),
                    "origin": origin,
                    "field": binding.field,
                    "env_var": binding.env_var,
                    "lease_id": str(resp.get("lease_id", "")),
                    "expires_in_seconds": int(resp.get("expires_in_seconds", ttl)),
                }
            )
    return env_updates, receipts


@contextmanager
def planfile_leased_environment(
    client: Any,
    provider_names: list[str] | tuple[str, ...],
    *,
    purpose: str = "multigit planfile sync",
    ttl: int = 120,
    ticket_id: str | None = None,
    trace_id: str | None = None,
    overrides: Mapping[str, Mapping[str, Any]] | None = None,
    base_env: Mapping[str, str] | None = None,
) -> Iterator[tuple[dict[str, str], list[dict[str, Any]]]]:
    """Context manager yielding (process_env, receipts) and cleaning up mode-0600 temp files on exit."""
    env_updates, receipts = lease_provider_env(
        client,
        provider_names,
        purpose=purpose,
        ttl=ttl,
        ticket_id=ticket_id,
        trace_id=trace_id,
        overrides=overrides,
    )

    merged_env = dict(os.environ if base_env is None else base_env)
    merged_env.update(env_updates)

    temp_files: list[Path] = []
    try:
        for spec, _, _ in resolve_provider_specs(provider_names, overrides):
            if spec.password_file_env and "ONEDEV_PASSWORD" in env_updates:
                fd, raw_path = tempfile.mkstemp(prefix="multigit-onedev-", suffix=".secret")
                temp_path = Path(raw_path)
                temp_files.append(temp_path)
                try:
                    os.fchmod(fd, 0o600)
                    with os.fdopen(fd, "w", encoding="utf-8") as handle:
                        handle.write(env_updates["ONEDEV_PASSWORD"])
                except Exception:
                    try:
                        os.close(fd)
                    except OSError:
                        pass
                    raise
                merged_env[spec.password_file_env] = str(temp_path)
                receipts.append(
                    {
                        "provider": spec.id,
                        "entry": spec.default_entry,
                        "origin": spec.default_origin,
                        "field": "password_file",
                        "env_var": spec.password_file_env,
                        "lease_id": "ephemeral-temp-0600",
                        "expires_in_seconds": ttl,
                    }
                )
        yield merged_env, receipts
    finally:
        for temp_path in temp_files:
            try:
                temp_path.unlink(missing_ok=True)
            except OSError:
                pass
