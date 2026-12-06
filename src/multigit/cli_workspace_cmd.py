# SPDX-License-Identifier: Apache-2.0
"""Workspace subcommand handlers for the multigit CLI."""

from __future__ import annotations

import argparse
import json
import sys

from .layout import (
    clone_coordinate,
    execute_migrate_legacy,
    parse_coordinate,
    plan_migrate_legacy,
    scan_workspace,
    workspace_exec,
    workspace_fetch,
    workspace_path,
    workspace_pull,
    workspace_status,
)


def handle_workspace_cmd(args: argparse.Namespace) -> int:
    """Execute a parsed ``multigit workspace ...`` command."""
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
        raw = list(args.cmd)
        cmd = raw[1:] if raw and raw[0] == "--" else raw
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

    return 2
