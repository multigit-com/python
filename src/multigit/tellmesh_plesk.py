# SPDX-License-Identifier: Apache-2.0
"""TellMesh Plesk device runner: exports exact committed Git trees and deploys via Lockerless SSH-CA."""

from __future__ import annotations

import fnmatch
import hashlib
import hmac
import io
import json
import os
import re
import secrets
import shutil
import subprocess
import tarfile
from pathlib import Path, PurePosixPath
from typing import Any, Callable, Mapping

from .lockerless_bridge import build_lockerless_client, planfile_leased_environment
from .providers import resolve_provider_specs
from .tellmesh_pr import _create_askpass_script, run_git
from .wellman_uri import new_trace_id

SUPPORTED_PLESK_TELLMESH_OPS = ("plesk.plan", "plesk.deploy", "plesk.status")
SHA40_RE = re.compile(r"^[0-9a-f]{40}$")
TICKET_ID_RE = re.compile(r"^ticket-[0-9]{3,}$")
DOMAIN_RE = re.compile(r"^[a-z0-9][a-z0-9.-]{1,120}[a-z0-9]$")
TTL_RE = re.compile(r"^[1-9][0-9]{0,2}[sm]$")
ALWAYS_EXCLUDED = (".git", ".git/*", ".subactor", ".subactor/*", ".DS_Store", "id_ed25519", "id_ed25519*")


def _as_bool(raw: Any, default: bool = False) -> bool:
    return raw if isinstance(raw, bool) else (default if raw in (None, "") else str(raw).strip().lower() not in {"0", "false", "no", "off"})


def _find_ssh_cert_tool() -> str:
    found = shutil.which("ecosys-ssh-cert") or str(Path.home() / ".local" / "bin" / "ecosys-ssh-cert")
    if Path(found).is_file() and os.access(found, os.X_OK):
        return found
    raise RuntimeError("ecosys-ssh-cert not found in PATH or ~/.local/bin/ecosys-ssh-cert")


def _cleanup_subactor_empty(repo_root: Path) -> None:
    for parent in (repo_root / ".subactor" / "recovery", repo_root / ".subactor"):
        if parent.is_dir() and not any(parent.iterdir()):
            parent.rmdir()


def _matches_exclude(rel_posix: str, name: str, patterns: list[str]) -> bool:
    parts = rel_posix.split("/")
    prefixes = ["/".join(parts[:i]) for i in range(1, len(parts) + 1)]
    return any(fnmatch.fnmatchcase(p, pat) for pat in patterns for p in prefixes) or any(
        "/" not in pat and fnmatch.fnmatchcase(name, pat) for pat in patterns
    )


def _export_commit_archive(repo_path: Path, commit_sha: str, expected_domain: str = "") -> dict[str, Any]:
    """Export strictly committed tree at `commit_sha`, excluding `scripts/deploy.jsonl` rules."""
    stage = repo_path / ".subactor" / "recovery" / f"plesk-stage-{secrets.token_hex(6)}"
    stage.mkdir(parents=True, exist_ok=True)
    try:
        arc = subprocess.run(["git", "-C", str(repo_path), "archive", "--format=tar", commit_sha], capture_output=True, check=False)
        if arc.returncode != 0:
            raise RuntimeError(f"git archive failed: {arc.stderr.decode('utf-8', 'replace').strip()[:200]}")
        with tarfile.open(fileobj=io.BytesIO(arc.stdout), mode="r:") as tf:
            for member in tf.getmembers():
                if member.issym() or member.islnk() or member.name.startswith("/") or ".." in PurePosixPath(member.name).parts:
                    raise ValueError(f"Unsafe committed path in git archive: {member.name}")
            try:
                tf.extractall(stage, filter="data")
            except TypeError:  # Python < 3.11.4
                tf.extractall(stage)

        jsonl_path = stage / "scripts" / "deploy.jsonl"
        if not jsonl_path.is_file():
            raise ValueError("Committed tree lacks scripts/deploy.jsonl")
        rec = next((json.loads(line) for line in jsonl_path.read_text(encoding="utf-8").splitlines() if line.strip()), None)
        domain = str(rec.get("domain") or "").strip().lower() if isinstance(rec, dict) else ""
        if not DOMAIN_RE.fullmatch(domain):
            raise ValueError(f"Invalid domain in deploy.jsonl: {domain!r}")
        if expected_domain and domain != expected_domain:
            raise ValueError(f"domain mismatch: requested {expected_domain!r}, deploy.jsonl declares {domain!r}")
        src_root = (stage / str(rec.get("source_dir") or ".")).resolve()
        if stage.resolve() not in (src_root, *src_root.parents) or not src_root.is_dir():
            raise ValueError("Unsafe source_dir in deploy.jsonl")
        patterns = list(ALWAYS_EXCLUDED) + [str(p) for p in (rec.get("exclude") or [])]

        collected: list[tuple[Path, str]] = []
        for cur_root, dirnames, filenames in os.walk(src_root, followlinks=False):
            cur = Path(cur_root)
            rel_dir = "" if cur == src_root else cur.relative_to(src_root).as_posix()
            dirnames[:] = [d for d in sorted(dirnames) if not (cur / d).is_symlink() and not _matches_exclude(f"{rel_dir}/{d}" if rel_dir else d, d, patterns)]
            for fn in sorted(filenames):
                fp, rel = cur / fn, f"{rel_dir}/{fn}" if rel_dir else fn
                if not fp.is_symlink() and not _matches_exclude(rel, fn, patterns):
                    collected.append((fp, rel))
        collected.sort(key=lambda item: item[1])

        buf, total_bytes = io.BytesIO(), 0
        with tarfile.open(fileobj=buf, mode="w:gz", format=tarfile.PAX_FORMAT, compresslevel=6) as out_tf:
            for fp, rel in collected:
                data = fp.read_bytes()
                total_bytes += len(data)
                info = tarfile.TarInfo(name=rel)
                info.size, info.mode, info.uid, info.gid, info.uname, info.gname, info.mtime = len(data), 0o644, 0, 0, "root", "root", 0
                out_tf.addfile(info, io.BytesIO(data))
        payload = buf.getvalue()
        return {"domain": domain, "payload": payload, "payload_sha256": hashlib.sha256(payload).hexdigest(),
                "files_planned": len(collected), "bytes_total": total_bytes, "archive_bytes": len(payload),
                "files": [rel for _, rel in collected]}
    finally:
        shutil.rmtree(stage, ignore_errors=True)
        _cleanup_subactor_empty(repo_path)


def _fetch_if_missing_commit(
    repo_path: Path, commit_sha: str, *, client: Any | None, lockerless_url: str | None,
    overrides: Mapping[str, Mapping[str, Any]] | None, provider: str, ticket: str | None, trace_id: str,
) -> None:
    if subprocess.run(["git", "-C", str(repo_path), "cat-file", "-t", commit_sha], capture_output=True, text=True).stdout.strip() == "commit":
        return
    remote_url = run_git(repo_path, "remote", "get-url", "origin")
    ll_client = client or build_lockerless_client(base_url=lockerless_url)
    with planfile_leased_environment(
        ll_client, [provider], purpose=f"multigit tellmesh fetch {commit_sha[:12]}", ttl=60, ticket_id=ticket, trace_id=trace_id, overrides=overrides,
    ) as (env, _):
        token = str(env.get(resolve_provider_specs([provider], overrides)[0][0].fields[0].env_var) or "").strip()
        proc_env, askpass = {**env, "GIT_TERMINAL_PROMPT": "0"}, None
        try:
            if token and remote_url.startswith(("https://", "http://")):
                askpass = _create_askpass_script()
                proc_env.update({"GIT_ASKPASS": str(askpass), "MULTIGIT_ASKPASS_USER": "x-access-token", "MULTIGIT_ASKPASS_TOKEN": token})
            res = subprocess.run(["git", "-C", str(repo_path), "fetch", "--quiet", "--prune", "origin"], env=proc_env, capture_output=True, text=True, timeout=120)
            if res.returncode != 0:
                err = (res.stderr or res.stdout or "").replace(token, "[REDACTED]") if token else (res.stderr or res.stdout or "")
                raise RuntimeError(f"git fetch failed: {err.strip()[:200]}")
        finally:
            if askpass is not None:
                askpass.unlink(missing_ok=True)
    if subprocess.run(["git", "-C", str(repo_path), "cat-file", "-t", commit_sha], capture_output=True, text=True).stdout.strip() != "commit":
        raise ValueError(f"Commit {commit_sha} not found after fetch")


def _issue_and_ssh(
    cert_base: Path, *, domain: str, action: str, ticket: str, ca_entry: str, ca_origin: str,
    ssh_target: str, ttl: str, payload: bytes | None, exec_fn: Callable[..., Any],
) -> tuple[str, dict[str, Any] | None]:
    cert_dir = cert_base / ".subactor" / "recovery" / f"ssh-cert-{secrets.token_hex(6)}"
    cert_dir.mkdir(parents=True, exist_ok=True)
    os.chmod(cert_dir, 0o700)
    try:
        iss = exec_fn(
            [_find_ssh_cert_tool(), "issue", "--ca-from-lockerless", ca_entry, "--ca-origin", ca_origin,
             "--domain", domain, "--action", action, "--ticket", ticket, "--ttl", ttl, "--out", str(cert_dir)],
            capture_output=True, text=True, check=False, timeout=60,
        )
        if iss.returncode != 0:
            raise RuntimeError(f"ecosys-ssh-cert issue failed: {(iss.stderr or iss.stdout or '').strip()[:200]}")
        res = exec_fn(
            ["ssh", "-i", str(cert_dir / "id_ed25519"), "-o", f"CertificateFile={cert_dir / 'id_ed25519-cert.pub'}",
             "-o", "IdentitiesOnly=yes", "-o", "BatchMode=yes", ssh_target],
            input=payload, capture_output=True, check=False, timeout=240,
        )
        stdout = res.stdout.decode("utf-8", "replace") if isinstance(res.stdout, (bytes, bytearray)) else str(res.stdout or "")
        stderr = res.stderr.decode("utf-8", "replace") if isinstance(res.stderr, (bytes, bytearray)) else str(res.stderr or "")
        if res.returncode != 0:
            raise RuntimeError(f"plesk ssh {action} failed (rc={res.returncode}): {(stderr or stdout).strip()[:240]}")
        receipt = next((json.loads(line) for line in reversed(stdout.splitlines()) if line.strip().startswith("{")), None) if action == "deploy" else None
        return stdout, receipt
    finally:
        shutil.rmtree(cert_dir, ignore_errors=True)
        _cleanup_subactor_empty(cert_base)


def _validate_plesk_deploy_args(arguments: Mapping[str, Any]) -> tuple[str, str, str, str, str, str, str, bool]:
    commit_sha = str(arguments.get("ref") or "").strip().lower()
    ticket = str(arguments.get("ticket") or "").strip()
    expected_domain = str(arguments.get("domain") or "").strip().lower()
    expected_sha = str(arguments.get("expected_payload_sha256") or "").strip().lower()
    ca_entry = str(arguments.get("lockerless_entry") or "plesk-ssh-ca").strip()
    ca_origin = str(arguments.get("ca_origin") or "https://prototypowanie.pl").strip()
    ttl = str(arguments.get("ttl") or "10m").strip()
    if not SHA40_RE.fullmatch(commit_sha):
        raise ValueError("plesk.deploy requires a 40-hex commit SHA ref")
    if not TICKET_ID_RE.fullmatch(ticket):
        raise ValueError("plesk.deploy requires ticket matching ^ticket-[0-9]{3,}$")
    if expected_domain and not DOMAIN_RE.fullmatch(expected_domain):
        raise ValueError(f"Invalid domain: {expected_domain!r}")
    if not TTL_RE.fullmatch(ttl):
        raise ValueError(f"Invalid ssh cert ttl: {ttl!r}")
    return commit_sha, ticket, expected_domain, expected_sha, ca_entry, ca_origin, ttl, _as_bool(arguments.get("dry_run"), False)


def execute_plesk_tellmesh_op(
    op: str, arguments: Mapping[str, Any], repo_path: Path | None, slug_ref: str, *,
    workspace_root: Path, lockerless_client: Any | None = None, lockerless_url: str | None = None,
    overrides: Mapping[str, Mapping[str, Any]] | None = None, trace_id: str | None = None, runner: Callable[..., Any] | None = None,
) -> dict[str, Any]:
    """Execute fail-closed `plesk.plan`, `plesk.deploy`, or `plesk.status` via Lockerless SSH-CA."""
    tid, exec_fn = new_trace_id(trace_id), runner or subprocess.run
    ssh_target = str(arguments.get("ssh_target") or os.environ.get("ECOSYS_SSH_TARGET") or "deploy@prototypowanie.pl").strip()
    if op == "plesk.status":
        domain, ticket = str(arguments.get("domain") or "").strip().lower(), str(arguments.get("ticket") or "ticket-000").strip()
        ca_entry, ca_origin = str(arguments.get("lockerless_entry") or "plesk-ssh-ca").strip(), str(arguments.get("ca_origin") or "https://prototypowanie.pl").strip()
        ttl = str(arguments.get("ttl") or "5m").strip()
        if not DOMAIN_RE.fullmatch(domain) or not TICKET_ID_RE.fullmatch(ticket) or not TTL_RE.fullmatch(ttl):
            raise ValueError("plesk.status requires valid domain, ticket, and ttl")
        out, _ = _issue_and_ssh(repo_path or workspace_root, domain=domain, action="status", ticket=ticket, ca_entry=ca_entry, ca_origin=ca_origin, ssh_target=ssh_target, ttl=ttl, payload=None, exec_fn=exec_fn)
        return {"schema": "multigit.plesk-status/v1", "ok": True, "op": op, "domain": domain, "ticket": ticket, "ca_source": f"lockerless:{ca_entry}", "output": out[:4000], "trace_id": tid}

    assert repo_path is not None
    if op == "plesk.plan":
        commit = run_git(repo_path, "rev-parse", "--verify", f"{str(arguments.get('ref') or 'HEAD').strip()}^{{commit}}")
        expected_domain = str(arguments.get("domain") or "").strip().lower()
        bundle = _export_commit_archive(repo_path, commit, expected_domain)
        return {"schema": "multigit.plesk-plan/v1", "ok": True, "op": op, "dry_run": True, "executed": False, "repo": slug_ref, "commit": commit, "domain": bundle["domain"], "files_planned": bundle["files_planned"], "bytes_total": bundle["bytes_total"], "archive_bytes": bundle["archive_bytes"], "payload_sha256": bundle["payload_sha256"], "files": bundle["files"], "trace_id": tid}

    commit_sha, ticket, expected_domain, expected_sha, ca_entry, ca_origin, ttl, dry_run = _validate_plesk_deploy_args(arguments)
    _fetch_if_missing_commit(repo_path, commit_sha, client=lockerless_client, lockerless_url=lockerless_url, overrides=overrides, provider=str(arguments.get("provider") or "github").strip().lower(), ticket=ticket, trace_id=tid)
    bundle = _export_commit_archive(repo_path, commit_sha, expected_domain)
    if expected_sha and not hmac.compare_digest(expected_sha, bundle["payload_sha256"]):
        raise ValueError(f"payload_sha256 mismatch: expected {expected_sha[:12]}, got {bundle['payload_sha256'][:12]}")
    if dry_run:
        return {"schema": "multigit.plesk-deploy/v1", "ok": True, "op": op, "dry_run": True, "executed": False, "repo": slug_ref, "commit": commit_sha, "domain": bundle["domain"], "ticket": ticket, "files_planned": bundle["files_planned"], "payload_sha256": bundle["payload_sha256"], "trace_id": tid}
    _, receipt = _issue_and_ssh(repo_path, domain=bundle["domain"], action="deploy", ticket=ticket, ca_entry=ca_entry, ca_origin=ca_origin, ssh_target=ssh_target, ttl=ttl, payload=bundle["payload"], exec_fn=exec_fn)
    if not isinstance(receipt, dict) or not hmac.compare_digest(str(receipt.get("payloadSha256") or ""), bundle["payload_sha256"]):
        raise RuntimeError("ops_receipt_sha_mismatch")
    return {"schema": "multigit.plesk-deploy/v1", "ok": True, "op": op, "dry_run": False, "executed": True, "repo": slug_ref, "commit": commit_sha, "domain": bundle["domain"], "ticket": ticket, "payload_sha256": bundle["payload_sha256"], "files_planned": bundle["files_planned"], "ca_source": f"lockerless:{ca_entry}", "ops_receipt": receipt, "trace_id": tid}


def build_tellmesh_plesk_device_config(
    device_id: str, workspace_root: str | Path, *, multigit_bin: str = "multigit",
    gateway: str = "https://tellmesh.com/gw", state_dir: str = "/var/lib/tellmesh-plesk-device",
) -> dict[str, Any]:
    """Emit a TellMesh node config exposing Plesk as a Lockerless-leased deployment device."""
    root_abs = str(Path(workspace_root).expanduser().resolve())
    entry = lambda op, effect, risk, keys, timeout, summary: {
        "effect": effect, "risk_tier": risk, "argv": [multigit_bin, "tellmesh-exec", "--op", op, "--root", root_abs],
        "allowed_arg_keys": keys, "pass_args_json": True, "cwd": root_abs, "timeout_s": timeout, "summary": summary,
    }
    return {
        "gateway": gateway.rstrip("/"), "device_id": device_id,
        "device_token_file": f"/etc/{device_id}/device.token", "state_dir": state_dir, "poll_interval_s": 10,
        "proc_ops": {
            "plesk/plan/v1": entry("plesk.plan", "read", "low", ["repo", "ref", "domain"], 120, "Build a committed tar.gz deploy plan from a multigit repository"),
            "plesk/deploy/v1": entry("plesk.deploy", "write", "high", ["repo", "ref", "ticket", "domain", "expected_payload_sha256", "lockerless_entry", "ca_origin", "ttl", "dry_run"], 300, "Deploy an exact multigit commit to Plesk via a short-lived Lockerless SSH-CA lease"),
            "plesk/status/v1": entry("plesk.status", "read", "low", ["domain", "ticket", "lockerless_entry", "ca_origin", "ttl"], 60, "Query Plesk site status via a short-lived Lockerless SSH-CA lease"),
        },
    }
