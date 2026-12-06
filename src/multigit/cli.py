# SPDX-License-Identifier: Apache-2.0
"""CLI entrypoint for multigit (PersonAuth RFC 8628 + Lockerless + Planfile + Multi-Forge)."""

from __future__ import annotations

import argparse
import importlib.metadata
import json
import os
import subprocess
import sys

from . import __version__
from .forges import list_repositories
from .layout import (
    clone_coordinate,
    execute_migrate_legacy,
    parse_coordinate,
    plan_migrate_legacy,
    scan_workspace,
    sync_repositories,
    workspace_exec,
    workspace_fetch,
    workspace_path,
    workspace_pull,
    workspace_status,
)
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
    DEFAULT_CLIENT_ID,
    DEFAULT_ISSUER,
    PersonAuthDeviceClient,
    PersonAuthError,
    clear_token,
    load_token,
    save_token,
)
from .providers import PROVIDERS, load_provider_overrides, resolve_provider_specs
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


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="multigit",
        description="Multi-forge Git & Planfile CLI with PersonAuth login and Lockerless credential leases.",
    )
    parser.add_argument("--version", action="version", version=f"%(prog)s {_package_version()}")
    parser.add_argument("--config", help="Optional path to multigit-lockerless.json overrides.")
    parser.add_argument("--lockerless-url", help="Override Lockerless base URL (default: https://lockerless.com).")

    sub = parser.add_subparsers(dest="group", required=True)

    # auth
    auth_p = sub.add_parser("auth", help="Authenticate CLI via personauth.com (RFC 8628).")
    auth_sub = auth_p.add_subparsers(dest="auth_cmd", required=True)

    login_p = auth_sub.add_parser("login", help="Start RFC 8628 device authorization login.")
    login_p.add_argument("--issuer", default=DEFAULT_ISSUER)
    login_p.add_argument("--client-id", default=DEFAULT_CLIENT_ID)
    login_p.add_argument("--scope", default="openid email")

    auth_sub.add_parser("status", help="Show current CLI authentication state.")
    auth_sub.add_parser("logout", help="Revoke and remove saved CLI token.")

    # vault
    vault_p = sub.add_parser("vault", help="Inspect Lockerless entries for Git and ticket providers.")
    vault_sub = vault_p.add_subparsers(dest="vault_cmd", required=True)
    vault_sub.add_parser("providers", help="List supported providers and Planfile env var mappings.")

    doctor_p = vault_sub.add_parser("doctor", help="Check Lockerless entries without revealing secrets.")
    doctor_p.add_argument("--providers", default=",".join(PROVIDERS.keys()))

    conn_p = vault_sub.add_parser("connect-share", help="Connect a Lockerless one-time share link (share.open) or service token.")
    conn_p.add_argument("target", nargs="?", help="Share URL (https://lockerless.com/s#lk_shr_...) or lk_svc_... token.")
    conn_p.add_argument("--stdin", action="store_true", help="Read share URL or token from stdin instead of argv.")

    vault_sub.add_parser("status", help="Show active Lockerless token source without revealing secret values.")
    vault_sub.add_parser("disconnect", help="Remove locally saved Lockerless vault token (vault.json).")

    # planfile
    pf_p = sub.add_parser("planfile", help="Run `planfile` with short-lived Lockerless credential leases.")
    pf_p.add_argument("--providers", required=True, help="Comma-separated providers (e.g. github,gitlab,onedev,gitea,jira).")
    pf_p.add_argument("--purpose", default="multigit planfile sync")
    pf_p.add_argument("--ttl", type=int, default=120)
    pf_p.add_argument("--ticket", default=None)
    pf_p.add_argument("--trace-id", default=None)
    pf_p.add_argument("args", nargs=argparse.REMAINDER, help="Arguments passed to `planfile` (prefix with --).")

    # exec
    exec_p = sub.add_parser("exec", help="Run an arbitrary command with leased Lockerless credentials.")
    exec_p.add_argument("--providers", required=True)
    exec_p.add_argument("--purpose", default="multigit exec")
    exec_p.add_argument("--ttl", type=int, default=120)
    exec_p.add_argument("--ticket", default=None)
    exec_p.add_argument("--trace-id", default=None)
    exec_p.add_argument("cmd", nargs=argparse.REMAINDER, help="Command to run (prefix with --).")

    # repos
    repos_p = sub.add_parser("repos", help="Multi-forge repository operations.")
    repos_sub = repos_p.add_subparsers(dest="repos_cmd", required=True)
    list_p = repos_sub.add_parser("list", help="List repositories on github, gitlab, gitea, bitbucket, or onedev using a Lockerless lease.")
    list_p.add_argument("--provider", required=True, help="Provider or profile name (github, gitlab, gitea, bitbucket, onedev).")
    list_p.add_argument("--org", default=None, help="Optional organization or group name.")
    list_p.add_argument("--ttl", type=int, default=60)

    sync_p = repos_sub.add_parser("sync", help="Clone or fetch repositories into <root>/<domain>/<org>/<project>.")
    sync_p.add_argument("--provider", required=True, help="Provider or profile name (github, gitlab, gitea, bitbucket, onedev).")
    sync_p.add_argument("--org", default=None, help="Optional organization or group name.")
    sync_p.add_argument("--root", default=".", help="Workspace root directory.")
    sync_p.add_argument("--https", action="store_true", help="Prefer HTTPS clone_url instead of ssh_url.")
    sync_p.add_argument("--dry-run", action="store_true", help="Show clone/fetch plan without writing to disk.")
    sync_p.add_argument("--ttl", type=int, default=60)

    # workspace ([domain]/[org]/[project])
    ws_p = sub.add_parser("workspace", help="Manage [domain]/[org]/[project] workspace layout.")
    ws_sub = ws_p.add_subparsers(dest="ws_cmd", required=True)

    res_p = ws_sub.add_parser("resolve", help="Resolve remote URL or domain/org/project into canonical layout.")
    res_p.add_argument("target", help="Remote URL (HTTPS/SSH) or <domain>/<org>/<project>.")
    res_p.add_argument("--root", default=".", help="Workspace root directory.")

    clone_p = ws_sub.add_parser("clone", help="Clone or fetch a single URL or <domain>/<org>/<project> into canonical layout.")
    clone_p.add_argument("target", help="Remote URL (HTTPS/SSH) or <domain>/<org>/<project>.")
    clone_p.add_argument("--root", default=".", help="Workspace root directory.")
    clone_p.add_argument("--https", action="store_true", help="Force HTTPS clone URL.")
    clone_p.add_argument("--ssh", action="store_true", help="Force SSH clone URL.")
    clone_p.add_argument("--dry-run", action="store_true", help="Show planned clone/fetch without modifying disk.")

    scan_p = ws_sub.add_parser("scan", help="Scan workspace root and classify [domain]/[org]/[project] vs legacy repos.")
    scan_p.add_argument("--root", default=".", help="Workspace root directory.")

    st_p = ws_sub.add_parser("status", help="Inspect dirty/ahead/behind/worktree/lease state across workspace repos.")
    st_p.add_argument("--root", default=".", help="Workspace root directory.")
    st_p.add_argument("--domain", default=None, help="Filter by hosting domain.")
    st_p.add_argument("--org", default=None, help="Filter by organization.")
    st_p.add_argument("--only", action="append", default=None, help="Filter to specific <org>/<project> or <project> (repeatable).")
    st_p.add_argument("--dirty-only", action="store_true", help="Include only dirty repositories.")

    wexec_p = ws_sub.add_parser("exec", help="Run a shell command across matching workspace repositories.")
    wexec_p.add_argument("--root", default=".", help="Workspace root directory.")
    wexec_p.add_argument("--domain", default=None, help="Filter by hosting domain.")
    wexec_p.add_argument("--org", default=None, help="Filter by organization.")
    wexec_p.add_argument("--only", action="append", default=None, help="Filter to specific <org>/<project> or <project> (repeatable).")
    wexec_p.add_argument("--dirty-only", action="store_true", help="Run only inside dirty repositories.")
    wexec_p.add_argument("--fail-fast", action="store_true", help="Stop on first non-zero exit code.")
    wexec_p.add_argument("cmd", nargs=argparse.REMAINDER, help="Command to execute (prefix with --).")

    fetch_p = ws_sub.add_parser("fetch", help="Fetch origin remotes across matching workspace repositories.")
    fetch_p.add_argument("--root", default=".", help="Workspace root directory.")
    fetch_p.add_argument("--domain", default=None, help="Filter by hosting domain.")
    fetch_p.add_argument("--org", default=None, help="Filter by organization.")
    fetch_p.add_argument("--only", action="append", default=None, help="Filter to specific <org>/<project> or <project> (repeatable).")
    fetch_p.add_argument("--no-prune", action="store_true", help="Do not pass --prune to git fetch.")
    fetch_p.add_argument("--dry-run", action="store_true", help="Show fetch plan without executing git fetch.")
    fetch_p.add_argument("--fail-fast", action="store_true", help="Stop on first non-zero exit code.")

    pull_p = ws_sub.add_parser("pull", help="Fail-closed git pull --ff-only across clean, unleased workspace repositories.")
    pull_p.add_argument("--root", default=".", help="Workspace root directory.")
    pull_p.add_argument("--domain", default=None, help="Filter by hosting domain.")
    pull_p.add_argument("--org", default=None, help="Filter by organization.")
    pull_p.add_argument("--only", action="append", default=None, help="Filter to specific <org>/<project> or <project> (repeatable).")
    pull_p.add_argument("--dry-run", action="store_true", help="Show pull plan without executing git pull.")
    pull_p.add_argument("--fail-fast", action="store_true", help="Stop on first non-zero exit code.")

    mig_p = ws_sub.add_parser("migrate-plan", help="Plan read-only migration from legacy <org>/<project> to [domain]/[org]/[project].")
    mig_p.add_argument("--from-root", required=True, help="Source workspace root.")
    mig_p.add_argument("--to-root", required=True, help="Target workspace root.")
    mig_p.add_argument("--org", default=None, help="Filter legacy repositories by org.")
    mig_p.add_argument("--only", action="append", default=None, help="Filter to specific <org>/<project> or <project> (repeatable).")

    apply_mig_p = ws_sub.add_parser("migrate", help="Safely move ready legacy <org>/<project> repos into [domain]/[org]/[project].")
    apply_mig_p.add_argument("--from-root", required=True, help="Source workspace root.")
    apply_mig_p.add_argument("--to-root", required=True, help="Target workspace root.")
    apply_mig_p.add_argument("--org", default=None, help="Filter legacy repositories by org.")
    apply_mig_p.add_argument("--only", action="append", default=None, help="Filter to specific <org>/<project> or <project> (repeatable).")
    apply_mig_p.add_argument("--apply", action="store_true", help="Execute moves (default is dry-run plan).")
    apply_mig_p.add_argument("--no-symlink-legacy", action="store_true", help="Do not create compatibility symlink at legacy path.")

    # uri (Wellman URI / URI Bus)
    uri_p = sub.add_parser("uri", help="Inspect or invoke URI Bus (proc://uribus/... and proc://multigit/...) handlers.")
    uri_sub = uri_p.add_subparsers(dest="uri_cmd", required=True)
    uri_sub.add_parser("catalog", help="Print URI Bus autonomy profile catalog and supported URIs.")
    inv_p = uri_sub.add_parser("invoke", help="Invoke a proc://uribus/... or proc://multigit/... URI.")
    inv_p.add_argument("uri", help="Target proc:// URI.")
    inv_p.add_argument("--payload", default="{}", help="Optional JSON object payload.")
    inv_p.add_argument("--root", default=".", help="Workspace root directory.")
    inv_p.add_argument("--trace-id", default=None, help="Optional X-UriBus-Trace-Id override.")
    inv_p.add_argument("--ledger", default=None, help="Optional NDJSON plan->log ledger path.")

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
            saved_path = save_token(
                {
                    "issuer": client.issuer,
                    "client_id": client.client_id,
                    "access_token": tok["access_token"],
                    "email": info.get("email"),
                    "sub": info.get("sub"),
                }
            )
            print(json.dumps({"ok": True, "email": info.get("email"), "saved": str(saved_path)}, ensure_ascii=False))
            return 0

        if args.auth_cmd == "status":
            stored = load_token()
            if not stored:
                print(json.dumps({"ok": True, "authenticated": False}, ensure_ascii=False))
                return 0
            try:
                client = PersonAuthDeviceClient(issuer=stored.get("issuer"), client_id=stored.get("client_id"))
                info = client.userinfo(str(stored["access_token"]))
                print(
                    json.dumps(
                        {"ok": True, "authenticated": True, "email": info.get("email"), "sub": info.get("sub")},
                        ensure_ascii=False,
                    )
                )
            except PersonAuthError as exc:
                print(json.dumps({"ok": False, "authenticated": False, "error": exc.error or str(exc)}, ensure_ascii=False))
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
            removed = clear_token()
            print(json.dumps({"ok": True, "logged_out": True, "removed": removed}, ensure_ascii=False))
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
            print(json.dumps(payload, indent=2, ensure_ascii=False))
            return 0

        if args.vault_cmd == "doctor":
            client = build_lockerless_client(base_url=args.lockerless_url)
            report = check_providers(client, _parse_providers(args.providers), overrides=overrides)
            print(json.dumps({"ok": True, "providers": report}, indent=2, ensure_ascii=False))
            return 0

        if args.vault_cmd == "connect-share":
            raw_target = sys.stdin.read().strip() if args.stdin else (args.target or "").strip()
            if not raw_target:
                print("Missing share URL or token (pass positional argument or --stdin).", file=sys.stderr)
                return 2
            res = connect_lockerless_share(raw_target, base_url=args.lockerless_url)
            print(json.dumps(res, indent=2, ensure_ascii=False))
            return 0

        if args.vault_cmd == "status":
            env_tok = os.environ.get("LOCKERLESS_TOKEN", "").strip()
            saved_vault = load_vault_token()
            resolved = resolve_lockerless_token()
            source = "env" if env_tok else ("vault.json" if saved_vault else ("auth.json" if resolved else "none"))
            prefix = (resolved[:10] + "…") if resolved else None
            print(
                json.dumps(
                    {
                        "ok": True,
                        "configured": bool(resolved),
                        "source": source,
                        "token_prefix": prefix,
                        "vault_file_present": bool(saved_vault),
                    },
                    indent=2,
                    ensure_ascii=False,
                )
            )
            return 0

        if args.vault_cmd == "disconnect":
            removed = clear_vault_token()
            print(json.dumps({"ok": True, "disconnected": True, "removed": removed}, indent=2, ensure_ascii=False))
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
            print(json.dumps({"ok": True, "provider": spec.id, "count": len(repos), "repositories": repos}, indent=2, ensure_ascii=False))
            return 0
        actions = sync_repositories(args.root, repos, use_ssh=not args.https, dry_run=args.dry_run)
        print(json.dumps({"ok": True, "provider": spec.id, "root": str(args.root), "count": len(actions), "actions": actions}, indent=2, ensure_ascii=False))
        return 0

    if args.group == "workspace":
        if args.ws_cmd == "resolve":
            coord = parse_coordinate(args.target)
            local = workspace_path(args.root, coord)
            print(
                json.dumps(
                    {
                        "ok": True,
                        "domain": coord.domain,
                        "org": coord.org,
                        "project": coord.project,
                        "canonical_path": coord.canonical_path,
                        "local_path": str(local),
                        "provider": coord.detected_provider,
                        "lockerless_origin": coord.lockerless_origin,
                    },
                    indent=2,
                    ensure_ascii=False,
                )
            )
            return 0

        if args.ws_cmd == "clone":
            use_ssh = False if args.https else (True if args.ssh else None)
            result = clone_coordinate(args.root, args.target, use_ssh=use_ssh, dry_run=args.dry_run)
            print(json.dumps({"ok": True, **result}, indent=2, ensure_ascii=False))
            return 0

        if args.ws_cmd == "scan":
            items = scan_workspace(args.root)
            print(json.dumps({"ok": True, "root": str(args.root), "count": len(items), "repositories": items}, indent=2, ensure_ascii=False))
            return 0

        if args.ws_cmd == "status":
            st = workspace_status(
                args.root,
                domain=args.domain,
                org=args.org,
                only=args.only,
                dirty_only=args.dirty_only,
            )
            print(json.dumps({"ok": True, **st}, indent=2, ensure_ascii=False))
            return 0

        if args.ws_cmd == "exec":
            cmd = _strip_leading_dash_dash(args.cmd)
            if not cmd:
                print("Missing command after --", file=sys.stderr)
                return 2
            res = workspace_exec(
                args.root,
                cmd,
                domain=args.domain,
                org=args.org,
                only=args.only,
                dirty_only=args.dirty_only,
                fail_fast=args.fail_fast,
            )
            print(json.dumps({"ok": res["failed"] == 0, **res}, indent=2, ensure_ascii=False))
            return 0 if res["failed"] == 0 else 1

        if args.ws_cmd == "fetch":
            res = workspace_fetch(
                args.root,
                domain=args.domain,
                org=args.org,
                only=args.only,
                prune=not args.no_prune,
                dry_run=args.dry_run,
                fail_fast=args.fail_fast,
            )
            print(json.dumps({"ok": res["failed"] == 0, **res}, indent=2, ensure_ascii=False))
            return 0 if res["failed"] == 0 else 1

        if args.ws_cmd == "pull":
            res = workspace_pull(
                args.root,
                domain=args.domain,
                org=args.org,
                only=args.only,
                dry_run=args.dry_run,
                fail_fast=args.fail_fast,
            )
            print(json.dumps({"ok": res["failed"] == 0, **res}, indent=2, ensure_ascii=False))
            return 0 if res["failed"] == 0 else 1

        if args.ws_cmd == "migrate-plan":
            plan = plan_migrate_legacy(args.from_root, args.to_root, org=args.org, only=args.only)
            print(json.dumps({"ok": True, "from_root": args.from_root, "to_root": args.to_root, "count": len(plan), "plan": plan}, indent=2, ensure_ascii=False))
            return 0

        if args.ws_cmd == "migrate":
            results = execute_migrate_legacy(
                args.from_root,
                args.to_root,
                apply=args.apply,
                symlink_legacy=not args.no_symlink_legacy,
                org=args.org,
                only=args.only,
            )
            summary = {
                "migrated": sum(1 for r in results if r["status"] == "migrated"),
                "ready": sum(1 for r in results if r["status"] == "ready"),
                "blocked": sum(1 for r in results if str(r["status"]).startswith("blocked")),
                "conflict": sum(1 for r in results if r["status"] == "conflict"),
            }
            print(
                json.dumps(
                    {
                        "ok": True,
                        "from_root": args.from_root,
                        "to_root": args.to_root,
                        "dry_run": not args.apply,
                        "count": len(results),
                        **summary,
                        "results": results,
                    },
                    indent=2,
                    ensure_ascii=False,
                )
            )
            return 0

    if args.group == "uri":
        if args.uri_cmd == "catalog":
            print(
                json.dumps(
                    {
                        "ok": True,
                        "schema": URIBUS_PROFILE_SCHEMA,
                        "supported_uris": list(SUPPORTED_URIS),
                        "forbidden_uris": sorted(FORBIDDEN_URIS),
                        "bus_grants_authority": False,
                    },
                    indent=2,
                    ensure_ascii=False,
                )
            )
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
                print(json.dumps(out, indent=2, ensure_ascii=False))
                return 0
            except (PermissionError, ValueError, json.JSONDecodeError) as exc:
                print(
                    json.dumps(
                        {
                            "ok": False,
                            "uri": args.uri,
                            "error": type(exc).__name__,
                            "message": str(exc),
                        },
                        indent=2,
                        ensure_ascii=False,
                    )
                )
                return 1

    return 2
