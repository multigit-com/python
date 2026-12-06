# SPDX-License-Identifier: Apache-2.0
from __future__ import annotations

from pathlib import Path

from multigit import lockerless_bridge, lockerless_vault_store


def test_lockerless_bridge_srp_split_and_line_budgets() -> None:
    pkg_dir = Path(lockerless_bridge.__file__).resolve().parent
    assert len((pkg_dir / "lockerless_bridge.py").read_text(encoding="utf-8").splitlines()) <= 255
    assert len((pkg_dir / "lockerless_vault_store.py").read_text(encoding="utf-8").splitlines()) <= 305

    for attr in (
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
    ):
        assert getattr(lockerless_bridge, attr) is getattr(lockerless_vault_store, attr)


def test_vault_token_store_and_parse_share_input(tmp_path, monkeypatch) -> None:
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))

    token = "lk_svc_" + ("a" * 24)
    assert lockerless_bridge.parse_share_input(token) == {"kind": "direct", "token": token}
    share_url = f"https://lockerless.com/s#lk_shr_{'0' * 40}.v1.a2V5.aXY"
    assert lockerless_bridge.parse_share_input(share_url) == {
        "kind": "share",
        "share_id": "lk_shr_" + ("0" * 40),
        "e2e_key": "a2V5",
        "e2e_iv": "aXY",
    }

    assert lockerless_bridge.load_vault_token() is None
    saved = lockerless_bridge.save_vault_token({"token": token, "base_url": "https://lockerless.com"})
    assert saved.is_file()
    assert lockerless_bridge.load_vault_token()["token"] == token
    assert lockerless_bridge.clear_vault_token() is True
    assert lockerless_bridge.load_vault_token() is None
