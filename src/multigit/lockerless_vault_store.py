# SPDX-License-Identifier: Apache-2.0
"""Local vault token storage, fallback HTTP client, and share-link helpers for multigit."""

from __future__ import annotations

import base64
import json
import os
import re
import sys
from pathlib import Path
from typing import Any, Callable
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urlencode, urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener

from .personauth import load_token

DEFAULT_LOCKERLESS_URL = "https://lockerless.com"
_VAULT_TOKEN_RE = re.compile(r"^(?:lk_svc_|pa_at_)[A-Za-z0-9._-]{16,256}$")
_SHARE_ID_RE = re.compile(r"^lk_shr_[0-9a-f]{40}$")


def _import_lockerless() -> tuple[Any, type[Exception]]:
    try:
        from lockerless.client import Client, LockerlessError  # type: ignore

        return Client, LockerlessError
    except ImportError:
        pass

    candidates = [
        Path.home() / "github" / "lockerless" / "lockerless-py" / "src",
        Path.home() / "github" / "lockerless" / "lockerless-py" / ".worktrees" / "ticket-002--pyproject-packaging" / "src",
    ]
    for path in candidates:
        if (path / "lockerless" / "client.py").is_file():
            sys.path.insert(0, str(path))
            try:
                from lockerless.client import Client, LockerlessError  # type: ignore

                return Client, LockerlessError
            except ImportError:
                sys.path.pop(0)

    class _FallbackError(RuntimeError):
        def __init__(self, message: str, *, status: int | None = None, error: str | None = None) -> None:
            super().__init__(message)
            self.status = status
            self.error = error

    class _NoRedirect(HTTPRedirectHandler):
        def redirect_request(self, *args: Any, **kwargs: Any) -> None:
            return None

    def _http_transport(method: str, url: str, headers: dict[str, str], body: bytes | None) -> tuple[int, bytes]:
        req = Request(url, data=body, method=method, headers=headers)
        try:
            with build_opener(_NoRedirect).open(req, timeout=30) as resp:
                return resp.status, resp.read(1_048_577)[:1_048_576]
        except HTTPError as exc:
            return exc.code, exc.read(1_048_576)
        except URLError as exc:
            raise _FallbackError(f"cannot reach {urlsplit(url).netloc}: {exc.reason}") from None

    class _FallbackClient:
        """Minimal contract-compatible fallback when lockerless-py is not installed."""

        def __init__(
            self,
            base_url: str | None = None,
            token: str | None = None,
            *,
            transport: Callable[[str, str, dict[str, str], bytes | None], tuple[int, bytes]] | None = None,
        ) -> None:
            raw_url = (
                base_url
                or os.environ.get("LOCKERLESS_BASE_URL")
                or os.environ.get("LOCKERLESS_URL")
                or DEFAULT_LOCKERLESS_URL
            ).rstrip("/")
            parts = urlsplit(raw_url)
            loopback = parts.hostname in {"localhost", "127.0.0.1", "::1"}
            if parts.scheme != "https" and not (parts.scheme == "http" and loopback):
                raise _FallbackError("lockerless base URL must be https (http only for localhost)")
            self.base_url = raw_url
            self.token = (os.environ.get("LOCKERLESS_TOKEN") or None) if token is None else (token.strip() or None)
            self.transport = transport or _http_transport

        def request(self, method: str, path: str, body: dict[str, Any] | None = None) -> dict[str, Any]:
            headers = {"Accept": "application/json", "User-Agent": "multigit-cli"}
            if self.token:
                headers["Authorization"] = f"Bearer {self.token}"
            data = None
            if body is not None and method != "GET":
                headers["Content-Type"] = "application/json"
                data = json.dumps(body).encode("utf-8")
            status, raw = self.transport(method, self.base_url + path, headers, data)
            try:
                payload = json.loads(raw or b"{}")
            except ValueError:
                raise _FallbackError(f"{method} {path}: non-JSON answer (HTTP {status})", status=status) from None
            if status >= 400 or payload.get("ok") is False:
                raise _FallbackError(
                    str(payload.get("message") or payload.get("error") or f"HTTP {status}"),
                    status=status,
                    error=payload.get("error"),
                )
            return payload

        def call(self, op_id: str, **args: Any) -> dict[str, Any]:
            rest = {k: v for k, v in args.items() if v is not None}
            if op_id == "secret.list":
                q = "?" + urlencode(rest) if rest else ""
                return self.request("GET", "/api/v1/secrets" + q)
            if op_id == "lease.issue":
                name = quote(str(rest.pop("name")), safe="")
                return self.request("POST", f"/api/v1/secrets/{name}/lease", rest)
            if op_id == "share.open":
                return self.request("POST", "/api/v1/shares/open", {"token": str(rest["token"])})
            raise _FallbackError(f"unsupported operation {op_id}", error="unknown_operation")

    return _FallbackClient, _FallbackError


LockerlessClient, LockerlessError = _import_lockerless()


def vault_store_path() -> Path:
    base = os.environ.get("XDG_CONFIG_HOME")
    config_root = Path(base).expanduser() if base else (Path.home() / ".config")
    return config_root / "multigit" / "vault.json"


def save_vault_token(data: dict[str, Any], path: Path | None = None) -> Path:
    target = path or vault_store_path()
    target.parent.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(target.parent, 0o700)
    except OSError:
        pass
    tmp = target.parent / f".{target.name}.{os.getpid()}.tmp"
    payload = json.dumps(data, indent=2, ensure_ascii=False)
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(payload)
    except Exception:
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass
        raise
    os.replace(tmp, target)
    return target


def load_vault_token(path: Path | None = None) -> dict[str, Any] | None:
    target = path or vault_store_path()
    if not target.is_file():
        return None
    try:
        data = json.loads(target.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) and data.get("token") else None


def clear_vault_token(path: Path | None = None) -> bool:
    target = path or vault_store_path()
    if target.is_file():
        target.unlink()
        return True
    return False


def _b64u_decode(data: str) -> bytes:
    cleaned = data.strip()
    return base64.urlsafe_b64decode(cleaned + ("=" * (-len(cleaned) % 4)))


def parse_share_input(raw: str) -> dict[str, str]:
    """Parse a Lockerless one-time share URL/fragment or direct lk_svc_/pa_at_ token."""
    value = raw.strip()
    if not value:
        raise ValueError("Empty Lockerless share URL or token.")
    if _VAULT_TOKEN_RE.fullmatch(value):
        return {"kind": "direct", "token": value}

    frag = ""
    if "#" in value:
        frag = value.split("#", 1)[1].strip()
    elif value.startswith("lk_shr_"):
        frag = value

    parts = frag.split(".")
    share_id = parts[0] if parts else ""
    if _SHARE_ID_RE.fullmatch(share_id):
        e2e_key = parts[2] if len(parts) == 4 and parts[1] == "v1" else ""
        e2e_iv = parts[3] if len(parts) == 4 and parts[1] == "v1" else ""
        return {"kind": "share", "share_id": share_id, "e2e_key": e2e_key, "e2e_iv": e2e_iv}
    raise ValueError("Invalid Lockerless share URL or service token (expected https://lockerless.com/s#lk_shr_... or lk_svc_...).")


def decrypt_e2e_share(ciphertext_b64u: str, key_b64u: str, iv_b64u: str) -> str:
    """Decrypt AES-256-GCM mode=e2e Lockerless share payload using URL-fragment key and IV."""
    if not key_b64u or not iv_b64u:
        raise LockerlessError("E2E share requires #lk_shr_<id>.v1.<key>.<iv> URL fragment.", error="missing_e2e_key")
    try:
        from cryptography.hazmat.primitives.ciphers.aead import AESGCM  # type: ignore
    except ImportError as exc:
        raise LockerlessError(
            "e2e share decryption requires the 'cryptography' package; install it or use a server-mode share link",
            error="missing_cryptography",
        ) from exc

    key = _b64u_decode(key_b64u)
    iv = _b64u_decode(iv_b64u)
    ct = _b64u_decode(ciphertext_b64u)
    try:
        plaintext = AESGCM(key).decrypt(iv, ct, None)
    except Exception as exc:
        raise LockerlessError("Failed to decrypt mode=e2e Lockerless share payload.", error="e2e_decrypt_failed") from exc
    return plaintext.decode("utf-8").strip()


def connect_lockerless_share(
    raw_input: str,
    *,
    base_url: str | None = None,
    transport: Any | None = None,
    vault_path: Path | None = None,
) -> dict[str, Any]:
    """Open a Lockerless one-time share link (server or e2e) or direct token, verify secret.list, and save mode-0600."""
    parsed = parse_share_input(raw_input)
    views_left = 0
    if parsed["kind"] == "share":
        anon_client = LockerlessClient(base_url=base_url, token="", transport=transport)
        opened = anon_client.call("share.open", token=parsed["share_id"])
        views_left = int(opened.get("views_left") or 0)
        mode = str(opened.get("mode") or "server")
        if mode == "e2e":
            token = decrypt_e2e_share(str(opened.get("ciphertext") or ""), parsed["e2e_key"], parsed["e2e_iv"])
        else:
            mode = "server"
            token = str(opened.get("value") or "").strip()
    else:
        mode = "direct"
        token = parsed["token"]

    if not _VAULT_TOKEN_RE.fullmatch(token):
        raise LockerlessError("Opened payload is not a valid lk_svc_ or pa_at_ token.", error="invalid_vault_token")

    verified_client = LockerlessClient(base_url=base_url, token=token, transport=transport)
    resp = verified_client.call("secret.list")
    entries = resp.get("secrets") or resp.get("entries") or []
    prefix = token[:10] + "…"
    effective_base = str(getattr(verified_client, "base_url", None) or base_url or DEFAULT_LOCKERLESS_URL).rstrip("/")
    saved_path = save_vault_token(
        {"base_url": effective_base, "token": token, "token_prefix": prefix, "mode": mode},
        path=vault_path,
    )
    return {
        "ok": True,
        "connected": True,
        "mode": mode,
        "token_prefix": prefix,
        "entries_total": len(entries),
        "views_left": views_left,
        "saved": str(saved_path),
    }


def resolve_lockerless_token(
    explicit_token: str | None = None,
    auth_path: Path | None = None,
    vault_path: Path | None = None,
) -> str | None:
    """Order: explicit token -> LOCKERLESS_TOKEN env -> saved vault.json -> saved PersonAuth CLI token."""
    if explicit_token and explicit_token.strip():
        return explicit_token.strip()
    env_tok = os.environ.get("LOCKERLESS_TOKEN", "").strip()
    if env_tok:
        return env_tok
    vault_tok = load_vault_token(vault_path)
    if vault_tok and vault_tok.get("token"):
        return str(vault_tok["token"]).strip()
    stored = load_token(auth_path)
    if stored and stored.get("access_token"):
        return str(stored["access_token"]).strip()
    return None
