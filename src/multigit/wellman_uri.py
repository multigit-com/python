# SPDX-License-Identifier: Apache-2.0
"""Wellman URI & URI Bus process adapter (proc://multigit/... and proc://uribus/...)."""

from __future__ import annotations

import json
import os
import re
import secrets
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .layout import inspect_planfile_repos, parse_coordinate, plan_migrate_legacy, scan_workspace, workspace_path, workspace_status
from .providers import PROVIDERS

SUPPORTED_URIS = (
    "proc://uribus/system/ping",
    "proc://uribus/metrics/plan-to-log",
    "proc://multigit/forges/list",
    "proc://multigit/workspace/resolve",
    "proc://multigit/workspace/scan",
    "proc://multigit/workspace/status",
    "proc://multigit/workspace/migrate-plan",
    "proc://multigit/repos/status",
    "proc://multigit/repos/planfile",
)
FORBIDDEN_URIS = frozenset({"proc://uribus/brief/get"})
URIBUS_PROFILE_SCHEMA = "wellmanifest.logs/uribus-autonomy-profile/v1"
TRACE_ID_RE = re.compile(r"^[A-Za-z0-9._:-]{4,96}$")
SECRET_KEY_PARTS = ("secret", "token", "password", "api_key", "private_key")


def new_trace_id(raw: str | None = None) -> str:
    """Return a validated caller trace ID or generate a fresh `ub_*` identifier."""
    candidate = str(raw or "").strip()
    if candidate and TRACE_ID_RE.fullmatch(candidate):
        return candidate
    return f"ub_{secrets.token_hex(8)}"


def new_span_id() -> str:
    """Generate a unique per-invocation span ID."""
    return f"sp_{secrets.token_hex(6)}"


def redact_sensitive(obj: Any) -> Any:
    """Apply vaultRedactionDefault so no secret/token/password enters the URI Bus ledger."""
    if isinstance(obj, dict):
        out: dict[str, Any] = {}
        for k, v in obj.items():
            kl = str(k).lower()
            if any(part in kl for part in SECRET_KEY_PARTS):
                out[str(k)] = "[REDACTED]"
            else:
                out[str(k)] = redact_sensitive(v)
        return out
    if isinstance(obj, list):
        return [redact_sensitive(item) for item in obj]
    return obj


def resolve_ledger_path(ledger_path: str | Path | None = None, *, workspace_root: str | Path = ".") -> Path | None:
    """Resolve explicit or `MULTIGIT_URIBUS_LEDGER` NDJSON ledger path."""
    raw = str(ledger_path or os.environ.get("MULTIGIT_URIBUS_LEDGER") or "").strip()
    if not raw:
        return None
    p = Path(raw).expanduser()
    if not p.is_absolute():
        p = Path(workspace_root).expanduser().resolve() / p
    return p


def _append_ledger_event(
    ledger: Path | None,
    *,
    phase: str,
    uri: str,
    trace_id: str,
    span_id: str,
    status: str,
    detail: dict[str, Any],
) -> None:
    if ledger is None:
        return
    ledger.parent.mkdir(parents=True, exist_ok=True)
    record = {
        "ts": datetime.now(timezone.utc).isoformat(),
        "schema": "wellmanifest.logs/uribus-event/v1",
        "phase": phase,
        "uri": uri,
        "trace_id": trace_id,
        "span_id": span_id,
        "status": status,
        "detail": redact_sensitive(detail),
    }
    with ledger.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(record, ensure_ascii=False) + "\n")


def compute_plan_to_log_metrics(ledger: Path | None, *, exclude_span_id: str | None = None) -> dict[str, Any]:
    """Compute paired plan->log counts and ratio, excluding an active in-flight span."""
    if ledger is None or not ledger.is_file():
        return {"ledger_configured": ledger is not None, "plan_count": 0, "log_count": 0, "ratio": 1.0}
    plan_count = 0
    log_count = 0
    for line in ledger.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        try:
            row = json.loads(line)
        except json.JSONDecodeError:
            continue
        if exclude_span_id and row.get("span_id") == exclude_span_id:
            continue
        phase = row.get("phase")
        if phase == "plan":
            plan_count += 1
        elif phase == "log":
            log_count += 1
    ratio = 1.0 if plan_count == 0 and log_count == 0 else round(log_count / max(1, plan_count), 4)
    return {
        "ledger_configured": True,
        "ledger_path": str(ledger),
        "plan_count": plan_count,
        "log_count": log_count,
        "ratio": ratio,
    }


def _provider_catalog_summary() -> list[dict[str, Any]]:
    return [
        {
            "id": spec.id,
            "name": spec.name,
            "default_entry": spec.default_entry,
            "default_origin": spec.default_origin,
            "env_vars": [b.env_var for b in spec.fields] + ([spec.password_file_env] if spec.password_file_env else []),
        }
        for spec in PROVIDERS.values()
    ]


def invoke_uri(
    uri: str,
    payload: dict[str, Any] | None = None,
    *,
    workspace_root: str | Path = ".",
    trace_id: str | None = None,
    ledger_path: str | Path | None = None,
) -> dict[str, Any]:
    """Invoke a `proc://uribus/...` or `proc://multigit/...` handler with paired plan->log tracing."""
    if uri in FORBIDDEN_URIS:
        raise PermissionError(f"Forbidden URI Bus route per autonomy profile: {uri!r}")

    data = dict(payload or {})
    tid = new_trace_id(trace_id or data.get("trace_id") or os.environ.get("MULTIGIT_URIBUS_TRACE_ID"))
    sid = new_span_id()
    root = Path(workspace_root).expanduser().resolve()
    ledger = resolve_ledger_path(ledger_path, workspace_root=root)

    _append_ledger_event(
        ledger,
        phase="plan",
        uri=uri,
        trace_id=tid,
        span_id=sid,
        status="planned",
        detail={"workspace_root": str(root), "payload": data},
    )

    try:
        if uri == "proc://uribus/system/ping":
            res: Any = {
                "bus": "uribus",
                "profile_schema": URIBUS_PROFILE_SCHEMA,
                "trace_id": tid,
                "bus_grants_execution_authority": False,
                "bus_grants_lease_authority": False,
                "bus_grants_merge_authority": False,
                "supported_uris": list(SUPPORTED_URIS),
            }
        elif uri == "proc://uribus/metrics/plan-to-log":
            res = compute_plan_to_log_metrics(ledger, exclude_span_id=sid)
        elif uri == "proc://multigit/forges/list":
            res = {"forges": _provider_catalog_summary()}
        elif uri == "proc://multigit/workspace/resolve":
            coord = parse_coordinate(str(data.get("target") or ""))
            res = {
                "domain": coord.domain,
                "org": coord.org,
                "project": coord.project,
                "canonical_path": coord.canonical_path,
                "local_path": str(workspace_path(root, coord)),
                "provider": coord.detected_provider,
                "lockerless_origin": coord.lockerless_origin,
            }
        elif uri == "proc://multigit/workspace/scan":
            scan_root = Path(str(data.get("root") or root)).expanduser().resolve()
            res = {"root": str(scan_root), "repositories": scan_workspace(scan_root)}
        elif uri in ("proc://multigit/workspace/status", "proc://multigit/repos/status"):
            scan_root = Path(str(data.get("root") or root)).expanduser().resolve()
            raw_only = data.get("only")
            only_list = list(raw_only) if isinstance(raw_only, (list, tuple, set)) else ([str(raw_only)] if raw_only else None)
            res = workspace_status(
                scan_root,
                domain=data.get("domain"),
                org=data.get("org"),
                only=only_list,
                dirty_only=bool(data.get("dirty_only", False)),
            )
        elif uri == "proc://multigit/repos/planfile":
            scan_root = Path(str(data.get("root") or root)).expanduser().resolve()
            raw_only = data.get("only")
            only_list = list(raw_only) if isinstance(raw_only, (list, tuple, set)) else ([str(raw_only)] if raw_only else None)
            res = inspect_planfile_repos(
                scan_root,
                domain=data.get("domain"),
                org=data.get("org"),
                only=only_list,
            )
        elif uri == "proc://multigit/workspace/migrate-plan":
            from_root = Path(str(data.get("from_root") or root)).expanduser().resolve()
            to_root = Path(str(data.get("to_root") or root)).expanduser().resolve()
            plan = plan_migrate_legacy(
                from_root,
                to_root,
                org=data.get("org"),
                only=data.get("only"),
            )
            res = {"from_root": str(from_root), "to_root": str(to_root), "count": len(plan), "plan": plan}
        else:
            raise ValueError(f"Unsupported MultiGit URI: {uri!r}")
    except Exception as exc:
        _append_ledger_event(
            ledger,
            phase="log",
            uri=uri,
            trace_id=tid,
            span_id=sid,
            status="error",
            detail={"error": type(exc).__name__, "message": str(exc)},
        )
        raise

    _append_ledger_event(
        ledger,
        phase="log",
        uri=uri,
        trace_id=tid,
        span_id=sid,
        status="ok",
        detail={"ok": True},
    )

    return {
        "schema": "uriprocess.invocation-result/v1",
        "uri": uri,
        "ok": True,
        "trace_id": tid,
        "span_id": sid,
        "plan_to_log_paired": ledger is not None,
        "result": res,
    }


def register_processes(workspace_root: str | Path = ".") -> list[str]:
    """Optionally register proc://multigit/... & proc://uribus/... handlers into Wellman URI."""
    try:
        from wellman import uri as wellman_uri  # type: ignore
    except ImportError:
        return []
    register = getattr(wellman_uri, "register", None)
    if callable(register):
        for target_uri in SUPPORTED_URIS:
            register(
                target_uri,
                lambda payload=None, _u=target_uri: invoke_uri(
                    _u, payload, workspace_root=workspace_root
                ),
            )
    return list(SUPPORTED_URIS)
