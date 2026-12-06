import os
import sys
from pathlib import Path


def _ensure_multigit_on_path() -> None:
    src_dir = Path(__file__).resolve().parent.parent / "src"
    if src_dir.is_dir() and str(src_dir) not in sys.path:
        sys.path.insert(0, str(src_dir))


def load_api_token(filename=".token", provider="github"):
    prov = (provider or "github").strip().lower()
    if prov == "github":
        env_token = os.environ.get("GITHUB_TOKEN", "").strip()
        if env_token:
            return env_token

    try:
        _ensure_multigit_on_path()
        from multigit.lockerless_bridge import (
            build_lockerless_client,
            lease_provider_env,
            resolve_lockerless_token,
        )
        from multigit.providers import PROVIDERS

        if resolve_lockerless_token() and prov in PROVIDERS:
            client = build_lockerless_client()
            env_updates, _ = lease_provider_env(
                client,
                [prov],
                purpose=f"multigit load_api_token ({prov})",
                ttl=60,
            )
            spec = PROVIDERS[prov]
            for binding in reversed(spec.fields):
                if binding.env_var in env_updates:
                    return env_updates[binding.env_var]
    except Exception:
        pass

    if os.path.isfile(filename):
        with open(filename, "r", encoding="utf-8") as file:
            return file.readline().strip()
    return None
