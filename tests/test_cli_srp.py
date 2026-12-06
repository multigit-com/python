# SPDX-License-Identifier: Apache-2.0
from __future__ import annotations

from pathlib import Path

from multigit import cli, cli_parser, cli_workspace_cmd


def test_cli_srp_split_and_line_budgets() -> None:
    pkg_dir = Path(cli.__file__).resolve().parent
    assert len((pkg_dir / "cli.py").read_text(encoding="utf-8").splitlines()) <= 250
    assert len((pkg_dir / "cli_parser.py").read_text(encoding="utf-8").splitlines()) <= 210
    assert len((pkg_dir / "cli_workspace_cmd.py").read_text(encoding="utf-8").splitlines()) <= 220

    parser = cli_parser.build_parser("0.2.0")
    assert parser.parse_args(["vault", "providers"]).vault_cmd == "providers"
    assert parser.parse_args(["uri", "catalog"]).uri_cmd == "catalog"
    assert parser.parse_args(["workspace", "scan"]).ws_cmd == "scan"
    assert parser.parse_args(["auth", "status"]).auth_cmd == "status"
    assert callable(cli_workspace_cmd.handle_workspace_cmd)


def test_cli_smoke_providers_and_uribus_catalog(capsys) -> None:
    assert cli.main(["vault", "providers"]) == 0
    assert "github" in capsys.readouterr().out
    assert cli.main(["uri", "catalog"]) == 0
    assert "supported_uris" in capsys.readouterr().out
