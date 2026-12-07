# SPDX-License-Identifier: Apache-2.0
"""Argument parser builder for the multigit CLI."""

from __future__ import annotations

import argparse

from .personauth import DEFAULT_CLIENT_ID, DEFAULT_ISSUER
from .providers import PROVIDERS


def build_parser(package_version: str) -> argparse.ArgumentParser:
    """Build top-level ArgumentParser and all subparsers for multigit."""
    parser = argparse.ArgumentParser(
        prog="multigit",
        description="Multi-forge Git & Planfile CLI with PersonAuth login and Lockerless credential leases.",
    )
    parser.add_argument("--version", action="version", version=f"%(prog)s {package_version}")
    parser.add_argument("--config", help="Optional path to multigit-lockerless.json overrides.")
    parser.add_argument("--lockerless-url", help="Override Lockerless base URL (default: https://lockerless.com).")

    sub = parser.add_subparsers(dest="group", required=True)

    auth_p = sub.add_parser("auth", help="Authenticate CLI via personauth.com (RFC 8628).")
    auth_sub = auth_p.add_subparsers(dest="auth_cmd", required=True)
    login_p = auth_sub.add_parser("login", help="Start RFC 8628 device authorization login.")
    login_p.add_argument("--issuer", default=DEFAULT_ISSUER)
    login_p.add_argument("--client-id", default=DEFAULT_CLIENT_ID)
    login_p.add_argument("--scope", default="openid email")
    auth_sub.add_parser("status", help="Show current CLI authentication state.")
    auth_sub.add_parser("logout", help="Revoke and remove saved CLI token.")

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

    pf_p = sub.add_parser("planfile", help="Run `planfile` with short-lived Lockerless credential leases.")
    pf_p.add_argument("--providers", required=True, help="Comma-separated providers (e.g. github,gitlab,onedev,gitea,jira).")
    pf_p.add_argument("--purpose", default="multigit planfile sync")
    pf_p.add_argument("--ttl", type=int, default=120)
    pf_p.add_argument("--ticket", default=None)
    pf_p.add_argument("--trace-id", default=None)
    pf_p.add_argument("args", nargs=argparse.REMAINDER, help="Arguments passed to `planfile` (prefix with --).")

    exec_p = sub.add_parser("exec", help="Run an arbitrary command with leased Lockerless credentials.")
    exec_p.add_argument("--providers", required=True)
    exec_p.add_argument("--purpose", default="multigit exec")
    exec_p.add_argument("--ttl", type=int, default=120)
    exec_p.add_argument("--ticket", default=None)
    exec_p.add_argument("--trace-id", default=None)
    exec_p.add_argument("cmd", nargs=argparse.REMAINDER, help="Command to run (prefix with --).")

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

    uri_p = sub.add_parser("uri", help="Inspect or invoke URI Bus (proc://uribus/... and proc://multigit/...) handlers.")
    uri_sub = uri_p.add_subparsers(dest="uri_cmd", required=True)
    uri_sub.add_parser("catalog", help="Print URI Bus autonomy profile catalog and supported URIs.")
    inv_p = uri_sub.add_parser("invoke", help="Invoke a proc://uribus/... or proc://multigit/... URI.")
    inv_p.add_argument("uri", help="Target proc:// URI.")
    inv_p.add_argument("--payload", default="{}", help="Optional JSON object payload.")
    inv_p.add_argument("--root", default=".", help="Workspace root directory.")
    inv_p.add_argument("--trace-id", default=None, help="Optional X-UriBus-Trace-Id override.")
    inv_p.add_argument("--ledger", default=None, help="Optional NDJSON plan->log ledger path.")

    tm_p = sub.add_parser("tellmesh-exec", help="Execute TellMesh proc_ops (ticket.create, pr.open, planfile.sync, plesk.*, vm.*) with Lockerless leases.")
    tm_p.add_argument("--op", default=None, help="Operation name: ticket.create, pr.open, planfile.sync, plesk.{plan,deploy,status}, or vm.{status,sync,deploy}.")
    tm_p.add_argument("--root", default=".", help="Workspace root directory.")
    tm_p.add_argument("--args-json", default=None, help="JSON argument object (defaults to stdin or TELLMESH_ARG_* env vars).")
    tm_p.add_argument("--trace-id", default=None, help="Optional X-UriBus-Trace-Id override.")
    tm_p.add_argument("--print-config", action="store_true", help="Print tellmesh_deploy_agent.py JSON config snippet and exit.")
    tm_p.add_argument("--profile", choices=("multigit", "plesk", "vm"), default="multigit", help="Config profile for --print-config (multigit, plesk, or vm).")
    tm_p.add_argument("--device-id", default="multigit-runner", help="TellMesh device_id for --print-config.")

    return parser
