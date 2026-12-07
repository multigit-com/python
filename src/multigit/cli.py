# SPDX-License-Identifier: Apache-2.0
"""CLI entrypoint for multigit (PersonAuth RFC 8628 + Lockerless + Planfile + Multi-Forge)."""

from __future__ import annotations

import importlib.metadata
import json
import os
import subprocess
import sys
from typing import Any

from . import __version__
from .cli_parser import build_parser
from .cli_workspace_cmd import handle_workspace_cmd
from .forges import list_repositories
from .layout import sync_repositories
from .lockerless_bridge import (
    build_lockerless_client,
    check_providers,
    clear_vault_token,
    connect_lockerless_share,
    lease_provider_env,
    load_vault_token,
    planfile_leased_environment,
    resolve_lockerless_token,
)
from .personauth import (
    PersonAuthDeviceClient,
    PersonAuthError,
    clear_token,
    load_token,
    save_token,
)
from .providers import PROVIDERS, load_provider_overrides, resolve_provider_specs
from .tellmesh_runner import handle_tellmesh_exec
from .wellman_uri import FORBIDDEN_URIS, SUPPORTED_URIS, URIBUS_PROFILE_SCHEMA, invoke_uri


def _parse_providers(raw: str) -> list[str]:
    return [part.strip() for part in raw.split(",") if part.strip()]


def _strip_leading_dash_dash(args: list[str]) -> list[str]:
    return args[1:] if args and args[0] == "--" else list(args)


def _package_version() -> str:
    try:
        return importlib.metadata.version("multigit")
    except importlib.metadata.PackageNotFoundError:
        return __version__


def _emit_json(payload: Any, *, indent: int | None = 2) -> None:
    print(json.dumps(payload, indent=indent, ensure_ascii=False))


def main(argv: list[str] | None = None) -> int:
    parser = build_parser(_package_version())
    args = parser.parse_args(argv)
    overrides = load_provider_overrides(args.config)

    if args.group == "auth":
        if args.auth_cmd == "login":
            client = PersonAuthDeviceClient(issuer=args.issuer, client_id=args.client_id)
            start = client.start_device(scope=args.scope)
            verify_url = start.get("verification_uri_complete") or start.get("verification_uri") or ""
            print(f"Open: {verify_url}", flush=True)
            print(f"Code: {start.get('user_code', '')}", flush=True)
            tok = client.poll_token(
                str(start["device_code"]),
                interval=int(start.get("interval", 5)),
                expires_in=int(start.get("expires_in", 600)),
            )
            info = client.userinfo(str(tok["access_token"]))
            saved_path = save_token({
                "issuer": client.issuer,
                "client_id": client.client_id,
                "access_token": tok["access_token"],
                "email": info.get("email"),
                "sub": info.get("sub"),
            })
            _emit_json({"ok": True, "email": info.get("email"), "saved": str(saved_path)}, indent=None)
            return 0

        if args.auth_cmd == "status":
            stored = load_token()
            if not stored:
                _emit_json({"ok": True, "authenticated": False}, indent=None)
                return 0
            try:
                client = PersonAuthDeviceClient(issuer=stored.get("issuer"), client_id=stored.get("client_id"))
                info = client.userinfo(str(stored["access_token"]))
                _emit_json({"ok": True, "authenticated": True, "email": info.get("email"), "sub": info.get("sub")}, indent=None)
            except PersonAuthError as exc:
                _emit_json({"ok": False, "authenticated": False, "error": exc.error or str(exc)}, indent=None)
                return 1
            return 0

        if args.auth_cmd == "logout":
            stored = load_token()
            if stored and stored.get("access_token"):
                try:
                    client = PersonAuthDeviceClient(issuer=stored.get("issuer"), client_id=stored.get("client_id"))
                    client.revoke(str(stored["access_token"]))
                except PersonAuthError:
                    pass
            _emit_json({"ok": True, "logged_out": True, "removed": clear_token()}, indent=None)
            return 0

    if args.group == "vault":
        if args.vault_cmd == "providers":
            payload = [
                {
                    "id": spec.id,
                    "name": spec.name,
                    "default_entry": spec.default_entry,
                    "default_origin": spec.default_origin,
                    "env_vars": [b.env_var for b in spec.fields] + ([spec.password_file_env] if spec.password_file_env else []),
                }
                for spec in PROVIDERS.values()
            ]
            _emit_json(payload)
            return 0

        if args.vault_cmd == "doctor":
            client = build_lockerless_client(base_url=args.lockerless_url)
            report = check_providers(client, _parse_providers(args.providers), overrides=overrides)
            _emit_json({"ok": True, "providers": report})
            return 0

        if args.vault_cmd == "connect-share":
            raw_target = sys.stdin.read().strip() if args.stdin else (args.target or "").strip()
            if not raw_target:
                print("Missing share URL or token (pass positional argument or --stdin).", file=sys.stderr)
                return 2
            _emit_json(connect_lockerless_share(raw_target, base_url=args.lockerless_url))
            return 0

        if args.vault_cmd == "status":
            env_tok = os.environ.get("LOCKERLESS_TOKEN", "").strip()
            saved_vault = load_vault_token()
            resolved = resolve_lockerless_token()
            source = "env" if env_tok else ("vault.json" if saved_vault else ("auth.json" if resolved else "none"))
            prefix = (resolved[:10] + "…") if resolved else None
            _emit_json({
                "ok": True,
                "configured": bool(resolved),
                "source": source,
                "token_prefix": prefix,
                "vault_file_present": bool(saved_vault),
            })
            return 0

        if args.vault_cmd == "disconnect":
            _emit_json({"ok": True, "disconnected": True, "removed": clear_vault_token()})
            return 0

    if args.group in ("planfile", "exec"):
        raw_cmd = _strip_leading_dash_dash(args.args if args.group == "planfile" else args.cmd)
        if not raw_cmd:
            print("Missing command/arguments after --", file=sys.stderr)
            return 2
        cmd = ["planfile", *raw_cmd] if args.group == "planfile" else raw_cmd
        client = build_lockerless_client(base_url=args.lockerless_url)
        with planfile_leased_environment(
            client,
            _parse_providers(args.providers),
            purpose=args.purpose,
            ttl=args.ttl,
            ticket_id=args.ticket,
            trace_id=args.trace_id,
            overrides=overrides,
        ) as (env, _receipts):
            return subprocess.run(cmd, env=env).returncode

    if args.group == "repos" and args.repos_cmd in ("list", "sync"):
        specs = resolve_provider_specs([args.provider], overrides=overrides)
        spec, _, origin = specs[0]
        client = build_lockerless_client(base_url=args.lockerless_url)
        env_updates, _ = lease_provider_env(
            client,
            [args.provider],
            purpose=f"multigit repos {args.repos_cmd}",
            ttl=args.ttl,
            overrides=overrides,
        )
        token_var = next((b.env_var for b in spec.fields if b.field == "api_key"), spec.fields[-1].env_var)
        user_var = next((b.env_var for b in spec.fields if b.field == "username"), None)
        username = env_updates.get(user_var) if user_var else None
        repos = list_repositories(spec.id, env_updates[token_var], origin, org=args.org, username=username)
        if args.repos_cmd == "list":
            _emit_json({"ok": True, "provider": spec.id, "count": len(repos), "repositories": repos})
            return 0
        actions = sync_repositories(args.root, repos, use_ssh=not args.https, dry_run=args.dry_run)
        _emit_json({"ok": True, "provider": spec.id, "root": str(args.root), "count": len(actions), "actions": actions})
        return 0

    if args.group == "workspace":
        return handle_workspace_cmd(args)

    if args.group == "tellmesh-exec":
        return handle_tellmesh_exec(args, overrides)

    if args.group == "uri":
        if args.uri_cmd == "catalog":
            _emit_json({
                "ok": True,
                "schema": URIBUS_PROFILE_SCHEMA,
                "supported_uris": list(SUPPORTED_URIS),
                "forbidden_uris": sorted(FORBIDDEN_URIS),
                "bus_grants_authority": False,
            })
            return 0
        if args.uri_cmd == "invoke":
            try:
                payload_obj = json.loads(args.payload) if args.payload else {}
                if not isinstance(payload_obj, dict):
                    raise ValueError("--payload must decode to a JSON object")
                out = invoke_uri(
                    args.uri,
                    payload_obj,
                    workspace_root=args.root,
                    trace_id=args.trace_id,
                    ledger_path=args.ledger,
                )
                _emit_json(out)
                return 0
            except (PermissionError, ValueError, json.JSONDecodeError) as exc:
                _emit_json({"ok": False, "uri": args.uri, "error": type(exc).__name__, "message": str(exc)})
                return 1

    return 2
