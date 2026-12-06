# SPDX-License-Identifier: Apache-2.0
from __future__ import annotations

import io
import json
import os
import stat
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

from local.load_api_token import load_api_token
from multigit import (
    cli,
    clone_coordinate,
    execute_migrate_legacy,
    inspect_planfile_repos,
    workspace_exec,
    workspace_fetch,
    workspace_pull,
    workspace_status,
)
from multigit.forges import list_repositories
from multigit.layout import (
    parse_coordinate,
    plan_migrate_legacy,
    scan_workspace,
    sync_repositories,
    workspace_path,
)
from multigit.lockerless_bridge import (
    LockerlessClient,
    LockerlessError,
    check_providers,
    clear_vault_token,
    connect_lockerless_share,
    lease_provider_env,
    load_vault_token,
    parse_share_input,
    planfile_leased_environment,
    resolve_lockerless_token,
    save_vault_token,
    vault_store_path,
)
from multigit.personauth import (
    PersonAuthDeviceClient,
    PersonAuthError,
    clear_token,
    load_token,
    save_token,
    token_store_path,
)


class FakePersonAuthTransport:
    def __init__(self) -> None:
        self.poll_step = 0
        self.revoked: list[str] = []

    def __call__(self, method: str, url: str, headers: dict[str, str], body: bytes | None) -> tuple[int, bytes]:
        raw_body = body.decode("utf-8") if body else ""
        if method == "POST" and url.endswith("/oauth/device"):
            return 200, json.dumps(
                {
                    "device_code": "pa_dev_mock_1",
                    "user_code": "ABCD-EFGH",
                    "verification_uri": "https://personauth.com/device",
                    "verification_uri_complete": "https://personauth.com/device?user_code=ABCD-EFGH",
                    "expires_in": 600,
                    "interval": 5,
                }
            ).encode()

        if method == "POST" and url.endswith("/oauth/token"):
            self.poll_step += 1
            if self.poll_step == 1:
                return 400, json.dumps({"error": "authorization_pending"}).encode()
            if self.poll_step == 2:
                return 400, json.dumps({"error": "slow_down"}).encode()
            return 200, json.dumps(
                {"access_token": "pa_tok_cli_999", "token_type": "Bearer", "expires_in": 2592000}
            ).encode()

        if method == "GET" and url.endswith("/oauth/userinfo"):
            if headers.get("Authorization") != "Bearer pa_tok_cli_999":
                return 401, json.dumps({"error": "invalid_token"}).encode()
            return 200, json.dumps(
                {"sub": "pa_user_7", "email": "dev@prototypowanie.pl", "client_id": "lockerless-cli"}
            ).encode()

        if method == "POST" and url.endswith("/oauth/revoke"):
            self.revoked.append(raw_body)
            return 200, b"{}"

        return 404, json.dumps({"error": "not_found"}).encode()


class FakeLockerlessTransport:
    def __init__(self) -> None:
        self.e2e_shares: dict[str, str] = {}
        self.secrets = {
            "github": {
                "name": "github",
                "origins": ["https://api.github.com"],
                "fields": {"api_key": "ghp_mock_secret_1"},
            },
            "gitlab": {
                "name": "gitlab",
                "origins": ["https://gitlab.com"],
                "fields": {"api_key": "glpat_mock_secret_2"},
            },
            "gitlab-work": {
                "name": "gitlab-work",
                "origins": ["https://gitlab.company.example"],
                "fields": {"api_key": "glpat_work_secret_2b"},
            },
            "onedev": {
                "name": "onedev",
                "origins": ["https://onedev.local"],
                "fields": {"username": "onedev-bot", "password": "onedev_mock_password_3"},
            },
            "gitea": {
                "name": "gitea",
                "origins": ["https://gitea.local"],
                "fields": {"api_key": "gitea_mock_secret_4"},
            },
            "bitbucket": {
                "name": "bitbucket",
                "origins": ["https://api.bitbucket.org"],
                "fields": {"username": "bb-bot", "api_key": "bb_mock_secret_5"},
            },
            "jira": {
                "name": "jira",
                "origins": ["https://your-domain.atlassian.net"],
                "fields": {"username": "dev@prototypowanie.pl", "api_key": "jira_mock_secret_6"},
            },
            "linear": {
                "name": "linear",
                "origins": ["https://api.linear.app"],
                "fields": {"api_key": "lin_api_mock_secret_7"},
            },
        }

    def __call__(self, method: str, url: str, headers: dict[str, str], body: bytes | None) -> tuple[int, bytes]:
        if method == "POST" and url.endswith("/api/v1/shares/open"):
            payload = json.loads(body.decode("utf-8")) if body else {}
            tok = str(payload.get("token", ""))
            if tok == "lk_shr_" + "1" * 40:
                return 200, json.dumps({"ok": True, "mode": "server", "value": "lk_svc_shared_9999999999", "views_left": 0}).encode()
            if tok in self.e2e_shares:
                return 200, json.dumps({"ok": True, "mode": "e2e", "ciphertext": self.e2e_shares[tok], "views_left": 0}).encode()
            if tok == "lk_shr_" + "2" * 40:
                return 200, json.dumps({"ok": True, "mode": "e2e", "ciphertext": "dummy_ct", "views_left": 0}).encode()
            return 404, json.dumps({"ok": False, "error": "share_not_found"}).encode()

        if headers.get("Authorization") not in {"Bearer lk_svc_test", "Bearer lk_svc_shared_9999999999", "Bearer pa_tok_cli_999"}:
            return 401, json.dumps({"ok": False, "error": "unauthorized"}).encode()

        if method == "GET" and url.endswith("/api/v1/secrets"):
            listing = [
                {"name": e["name"], "origins": e["origins"], "fields": list(e["fields"].keys())}
                for e in self.secrets.values()
            ]
            return 200, json.dumps({"ok": True, "secrets": listing}).encode()

        if method == "POST" and "/api/v1/secrets/" in url and url.endswith("/lease"):
            payload = json.loads(body.decode("utf-8")) if body else {}
            entry_name = url.split("/api/v1/secrets/")[1].split("/lease")[0]
            entry = self.secrets.get(entry_name)
            if not entry:
                return 404, json.dumps({"ok": False, "error": "not_found"}).encode()
            if payload.get("origin") not in entry["origins"]:
                return 403, json.dumps({"ok": False, "error": "vault_origin_mismatch"}).encode()
            field = str(payload.get("field", ""))
            if field not in entry["fields"]:
                return 403, json.dumps({"ok": False, "error": "vault_field_empty"}).encode()
            return 200, json.dumps(
                {
                    "ok": True,
                    "lease_id": f"lease_{entry_name}_{field}",
                    "secret": entry["fields"][field],
                    "expires_in_seconds": int(payload.get("ttl", 60)),
                    "vault_entry_id": entry_name,
                    "field": field,
                }
            ).encode()

        return 404, json.dumps({"ok": False, "error": "not_found"}).encode()


class PersonAuthTests(unittest.TestCase):
    def test_device_flow_poll_userinfo_store_and_revoke(self) -> None:
        transport = FakePersonAuthTransport()
        client = PersonAuthDeviceClient(transport=transport)
        start = client.start_device()
        self.assertEqual(start["user_code"], "ABCD-EFGH")

        sleeps: list[float] = []
        tok = client.poll_token(start["device_code"], interval=5, expires_in=600, sleep_fn=sleeps.append)
        self.assertEqual(tok["access_token"], "pa_tok_cli_999")
        self.assertEqual(sleeps, [5, 5, 10])

        info = client.userinfo(tok["access_token"])
        self.assertEqual(info["email"], "dev@prototypowanie.pl")

        with tempfile.TemporaryDirectory() as tmp:
            with mock.patch.dict(os.environ, {"XDG_CONFIG_HOME": tmp}):
                saved = save_token({"access_token": tok["access_token"], "email": info["email"]})
                self.assertEqual(saved, token_store_path())
                self.assertEqual(stat.S_IMODE(saved.stat().st_mode), 0o600)
                loaded = load_token()
                assert loaded is not None
                self.assertEqual(loaded["access_token"], "pa_tok_cli_999")
                self.assertTrue(clear_token())
                self.assertIsNone(load_token())

        client.revoke(tok["access_token"])
        self.assertEqual(len(transport.revoked), 1)

    def test_poll_denied_raises(self) -> None:
        def deny_transport(method: str, url: str, headers: dict[str, str], body: bytes | None) -> tuple[int, bytes]:
            return 400, json.dumps({"error": "access_denied", "error_description": "Denied"}).encode()

        client = PersonAuthDeviceClient(transport=deny_transport)
        with self.assertRaises(PersonAuthError) as ctx:
            client.poll_token("dev1", interval=1, expires_in=10, sleep_fn=lambda _: None)
        self.assertEqual(ctx.exception.error, "access_denied")

    def test_poll_retries_transient_network_errors_then_succeeds(self) -> None:
        calls = 0

        def flaky_transport(method: str, url: str, headers: dict[str, str], body: bytes | None) -> tuple[int, bytes]:
            nonlocal calls
            calls += 1
            if calls == 1:
                return 400, json.dumps({"error": "authorization_pending"}).encode()
            if calls == 2:
                raise PersonAuthError("Cannot reach personauth.com: timed out", error="network_error")
            if calls == 3:
                return 503, json.dumps({"error": "temporarily_unavailable"}).encode()
            return 200, json.dumps({"access_token": "pa_tok_recovered"}).encode()

        sleeps: list[float] = []
        client = PersonAuthDeviceClient(transport=flaky_transport)
        tok = client.poll_token("dev1", interval=2, expires_in=120, sleep_fn=sleeps.append, monotonic_fn=lambda: 0.0)
        self.assertEqual(tok["access_token"], "pa_tok_recovered")
        self.assertEqual(calls, 4)
        self.assertEqual(sleeps, [2, 2, 4, 6])

        def always_timeout(method: str, url: str, headers: dict[str, str], body: bytes | None) -> tuple[int, bytes]:
            raise PersonAuthError("Cannot reach personauth.com: timed out", error="network_error")

        failing_client = PersonAuthDeviceClient(transport=always_timeout)
        with self.assertRaises(PersonAuthError) as exc_ctx:
            failing_client.poll_token(
                "dev2", interval=1, expires_in=300, sleep_fn=lambda _: None, monotonic_fn=lambda: 0.0, max_transient_errors=2
            )
        self.assertEqual(exc_ctx.exception.error, "network_error")


class LockerlessAndPlanfileTests(unittest.TestCase):
    def setUp(self) -> None:
        self.transport = FakeLockerlessTransport()
        self.client = LockerlessClient(base_url="https://lockerless.com", token="lk_svc_test", transport=self.transport)

    def test_resolve_lockerless_token_priority(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            auth_file = Path(tmp) / "auth.json"
            vault_file = Path(tmp) / "vault.json"
            save_token({"access_token": "pa_tok_cli_999"}, path=auth_file)
            save_vault_token({"token": "lk_svc_vault_888888"}, path=vault_file)
            self.assertEqual(stat.S_IMODE(vault_file.stat().st_mode), 0o600)
            with mock.patch.dict(os.environ, {"LOCKERLESS_TOKEN": "lk_svc_env"}, clear=False):
                self.assertEqual(resolve_lockerless_token("explicit_1", auth_path=auth_file, vault_path=vault_file), "explicit_1")
                self.assertEqual(resolve_lockerless_token(None, auth_path=auth_file, vault_path=vault_file), "lk_svc_env")
            with mock.patch.dict(os.environ, {"LOCKERLESS_TOKEN": ""}, clear=False):
                self.assertEqual(resolve_lockerless_token(None, auth_path=auth_file, vault_path=vault_file), "lk_svc_vault_888888")
                self.assertTrue(clear_vault_token(vault_file))
                self.assertIsNone(load_vault_token(vault_file))
                self.assertEqual(resolve_lockerless_token(None, auth_path=auth_file, vault_path=vault_file), "pa_tok_cli_999")

    def test_connect_share_server_direct_e2e_and_cli(self) -> None:
        share_id = "lk_shr_" + "1" * 40
        parsed_srv = parse_share_input(f"https://lockerless.com/s#{share_id}")
        self.assertEqual(parsed_srv, {"kind": "share", "share_id": share_id, "e2e_key": "", "e2e_iv": ""})

        parsed_e2e = parse_share_input(f"https://lockerless.com/s#lk_shr_{'2'*40}.v1.abcKey.defIv")
        self.assertEqual(parsed_e2e["e2e_key"], "abcKey")
        self.assertEqual(parsed_e2e["e2e_iv"], "defIv")

        parsed_dir = parse_share_input("lk_svc_shared_9999999999")
        self.assertEqual(parsed_dir, {"kind": "direct", "token": "lk_svc_shared_9999999999"})

        with self.assertRaises(ValueError):
            parse_share_input("https://lockerless.com/not-a-share")

        with tempfile.TemporaryDirectory() as tmp:
            vault_file = Path(tmp) / "vault.json"
            res_srv = connect_lockerless_share(
                f"https://lockerless.com/s#{share_id}",
                base_url="https://lockerless.com",
                transport=self.transport,
                vault_path=vault_file,
            )
            self.assertTrue(res_srv["connected"])
            self.assertEqual(res_srv["mode"], "server")
            self.assertEqual(res_srv["entries_total"], 8)
            self.assertNotIn("99999999", json.dumps(res_srv))
            self.assertEqual(stat.S_IMODE(vault_file.stat().st_mode), 0o600)
            loaded = load_vault_token(vault_file)
            assert loaded is not None
            self.assertEqual(loaded["token"], "lk_svc_shared_9999999999")

            # Missing E2E key raises LockerlessError
            with self.assertRaises(LockerlessError):
                connect_lockerless_share(
                    f"lk_shr_{'2'*40}",
                    base_url="https://lockerless.com",
                    transport=self.transport,
                    vault_path=vault_file,
                )

            # Test real AES-256-GCM mode=e2e when cryptography is installed
            try:
                import base64
                from cryptography.hazmat.primitives.ciphers.aead import AESGCM  # type: ignore

                key = os.urandom(32)
                iv = os.urandom(12)
                ct = AESGCM(key).encrypt(iv, b"lk_svc_shared_9999999999", None)
                e2e_id = "lk_shr_" + "3" * 40
                self.transport.e2e_shares[e2e_id] = base64.urlsafe_b64encode(ct).decode().rstrip("=")
                k_b64 = base64.urlsafe_b64encode(key).decode().rstrip("=")
                iv_b64 = base64.urlsafe_b64encode(iv).decode().rstrip("=")
                res_e2e = connect_lockerless_share(
                    f"https://lockerless.com/s#{e2e_id}.v1.{k_b64}.{iv_b64}",
                    base_url="https://lockerless.com",
                    transport=self.transport,
                    vault_path=vault_file,
                )
                self.assertEqual(res_e2e["mode"], "e2e")
                self.assertEqual(res_e2e["entries_total"], 8)
            except ImportError:
                pass

            # CLI connect-share --stdin, status, disconnect
            with mock.patch.dict(os.environ, {"XDG_CONFIG_HOME": tmp, "LOCKERLESS_TOKEN": ""}, clear=False), mock.patch(
                "multigit.cli.connect_lockerless_share",
                side_effect=lambda raw, base_url=None: connect_lockerless_share(
                    raw, base_url=base_url, transport=self.transport, vault_path=vault_store_path()
                ),
            ):
                buf_conn = io.StringIO()
                with mock.patch.object(cli.sys, "stdin", io.StringIO("lk_svc_shared_9999999999\n")), redirect_stdout(buf_conn):
                    rc_c = cli.main(["vault", "connect-share", "--stdin"])
                self.assertEqual(rc_c, 0)
                self.assertTrue(json.loads(buf_conn.getvalue())["connected"])

                buf_stat = io.StringIO()
                with redirect_stdout(buf_stat):
                    rc_s = cli.main(["vault", "status"])
                self.assertEqual(rc_s, 0)
                stat_data = json.loads(buf_stat.getvalue())
                self.assertTrue(stat_data["configured"])
                self.assertEqual(stat_data["source"], "vault.json")

                buf_disc = io.StringIO()
                with redirect_stdout(buf_disc):
                    rc_d = cli.main(["vault", "disconnect"])
                self.assertEqual(rc_d, 0)
                self.assertTrue(json.loads(buf_disc.getvalue())["removed"])

    def test_check_and_lease_all_seven_plus_multi_account(self) -> None:
        report = check_providers(self.client, ["github", "gitlab", "onedev", "gitea", "bitbucket", "jira", "linear"])
        self.assertEqual(len(report), 7)
        self.assertTrue(all(r["ready"] for r in report))

        overrides = {
            "gitlab-work": {
                "provider": "gitlab",
                "entry": "gitlab-work",
                "origin": "https://gitlab.company.example",
            }
        }
        env, receipts = lease_provider_env(
            self.client,
            ["github", "gitlab-work", "onedev", "gitea", "bitbucket", "jira", "linear"],
            purpose="multigit planfile test",
            ttl=90,
            ticket_id="PLF-321",
            overrides=overrides,
        )
        self.assertEqual(env["GITHUB_TOKEN"], "ghp_mock_secret_1")
        self.assertEqual(env["GITLAB_TOKEN"], "glpat_work_secret_2b")
        self.assertEqual(env["GITLAB_URL"], "https://gitlab.company.example")
        self.assertEqual(env["ONEDEV_USER"], "onedev-bot")
        self.assertEqual(env["ONEDEV_PASSWORD"], "onedev_mock_password_3")
        self.assertEqual(env["GITEA_TOKEN"], "gitea_mock_secret_4")
        self.assertEqual(env["BITBUCKET_TOKEN"], "bb_mock_secret_5")
        self.assertEqual(env["JIRA_TOKEN"], "jira_mock_secret_6")
        self.assertEqual(env["LINEAR_API_KEY"], "lin_api_mock_secret_7")
        self.assertNotIn("ghp_mock_secret_1", json.dumps(receipts))
        self.assertNotIn("onedev_mock_password_3", json.dumps(receipts))

    def test_planfile_and_exec_cli_inject_and_cleanup_temp_password_file(self) -> None:
        pw_file: Path | None = None
        with planfile_leased_environment(self.client, ["onedev", "github"], ttl=60) as (env, _):
            pw_file = Path(env["ONEDEV_PASSWORD_FILE"])
            self.assertEqual(stat.S_IMODE(pw_file.stat().st_mode), 0o600)
            self.assertEqual(pw_file.read_text(encoding="utf-8"), "onedev_mock_password_3")
        assert pw_file is not None
        self.assertFalse(pw_file.exists())

        probe = (
            "import os; "
            "assert os.environ['GITHUB_TOKEN'] == 'ghp_mock_secret_1'; "
            "assert os.environ['GITLAB_TOKEN'] == 'glpat_mock_secret_2'; "
            "assert os.environ['JIRA_TOKEN'] == 'jira_mock_secret_6'"
        )
        with mock.patch("multigit.cli.build_lockerless_client", return_value=self.client):
            rc = cli.main(["exec", "--providers", "github,gitlab,jira", "--", sys.executable, "-c", probe])
            self.assertEqual(rc, 0)

        with mock.patch("multigit.cli.build_lockerless_client", return_value=self.client), mock.patch(
            "multigit.cli.subprocess.run", return_value=mock.Mock(returncode=0)
        ) as sub_mock:
            rc = cli.main(["planfile", "--providers", "onedev,github", "--ticket", "PLF-12", "--", "sync", "onedev"])
            self.assertEqual(rc, 0)
            called_cmd = sub_mock.call_args[0][0]
            called_env = sub_mock.call_args[1]["env"]
            self.assertEqual(called_cmd, ["planfile", "sync", "onedev"])
            self.assertEqual(called_env["GITHUB_TOKEN"], "ghp_mock_secret_1")
            self.assertEqual(called_env["ONEDEV_USER"], "onedev-bot")

    def test_load_api_token_backward_compatibility(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tok_file = Path(tmp) / ".token"
            tok_file.write_text("file_token_abc\n", encoding="utf-8")

            # 1. GITHUB_TOKEN env takes precedence
            with mock.patch.dict(os.environ, {"GITHUB_TOKEN": "env_gh_tok"}):
                self.assertEqual(load_api_token(str(tok_file)), "env_gh_tok")

            # 2. Lockerless lease when LOCKERLESS_TOKEN is available
            with mock.patch.dict(os.environ, {"GITHUB_TOKEN": "", "LOCKERLESS_TOKEN": "lk_svc_test"}), mock.patch(
                "multigit.lockerless_bridge.build_lockerless_client", return_value=self.client
            ):
                self.assertEqual(load_api_token(str(tok_file), provider="github"), "ghp_mock_secret_1")
                self.assertEqual(load_api_token(str(tok_file), provider="gitlab"), "glpat_mock_secret_2")

            # 3. Fallback to legacy .token file
            with mock.patch.dict(os.environ, {"GITHUB_TOKEN": "", "LOCKERLESS_TOKEN": ""}, clear=False), mock.patch(
                "multigit.lockerless_bridge.resolve_lockerless_token", return_value=None
            ):
                self.assertEqual(load_api_token(str(tok_file)), "file_token_abc")


class ForgesTests(unittest.TestCase):
    def test_list_repositories_github_gitlab_gitea(self) -> None:
        def forge_transport(method: str, url: str, headers: dict[str, str], body: bytes | None) -> tuple[int, bytes]:
            if "api.github.com" in url:
                self.assertEqual(headers.get("Authorization"), "Bearer gh_tok")
                return 200, json.dumps(
                    [{"full_name": "multigit-com/www", "clone_url": "https://github.com/multigit-com/www.git", "ssh_url": "git@github.com:multigit-com/www.git", "private": False, "default_branch": "main"}]
                ).encode()
            if "gitlab.com" in url:
                self.assertEqual(headers.get("PRIVATE-TOKEN"), "gl_tok")
                return 200, json.dumps(
                    [{"path_with_namespace": "team/core", "http_url_to_repo": "https://gitlab.com/team/core.git", "ssh_url_to_repo": "git@gitlab.com:team/core.git", "visibility": "private", "default_branch": "main"}]
                ).encode()
            if "gitea.local" in url:
                self.assertEqual(headers.get("Authorization"), "token gt_tok")
                return 200, json.dumps(
                    [{"full_name": "ops/infra", "clone_url": "https://gitea.local/ops/infra.git", "ssh_url": "git@gitea.local:ops/infra.git", "private": True, "default_branch": "main"}]
                ).encode()
            return 404, b"[]"

        gh = list_repositories("github", "gh_tok", "https://api.github.com", org="multigit-com", transport=forge_transport)
        self.assertEqual(gh[0]["full_name"], "multigit-com/www")
        self.assertEqual(gh[0]["domain"], "github.com")
        self.assertEqual(gh[0]["org"], "multigit-com")
        self.assertEqual(gh[0]["project"], "www")
        self.assertEqual(gh[0]["canonical_path"], "github.com/multigit-com/www")
        self.assertFalse(gh[0]["private"])

        gl = list_repositories("gitlab", "gl_tok", "https://gitlab.com", org="team", transport=forge_transport)
        self.assertEqual(gl[0]["full_name"], "team/core")
        self.assertEqual(gl[0]["canonical_path"], "gitlab.com/team/core")
        self.assertTrue(gl[0]["private"])

        gt = list_repositories("gitea", "gt_tok", "https://gitea.local", transport=forge_transport)
        self.assertEqual(gt[0]["full_name"], "ops/infra")
        self.assertEqual(gt[0]["canonical_path"], "gitea.local/ops/infra")
        self.assertTrue(gt[0]["private"])

    def test_list_repositories_bitbucket_and_onedev(self) -> None:
        import base64

        expected_basic = "Basic " + base64.b64encode(b"alice:sec_tok").decode("ascii")

        def forge_transport(method: str, url: str, headers: dict[str, str], body: bytes | None) -> tuple[int, bytes]:
            if "api.bitbucket.org" in url:
                self.assertIn(headers.get("Authorization"), {expected_basic, "Bearer bb_bearer"})
                return 200, json.dumps(
                    {
                        "values": [
                            {
                                "full_name": "acme/portal",
                                "is_private": True,
                                "mainbranch": {"name": "main"},
                                "links": {
                                    "clone": [
                                        {"name": "https", "href": "https://x-token-auth@bitbucket.org/acme/portal.git"},
                                        {"name": "ssh", "href": "git@bitbucket.org:acme/portal.git"},
                                    ]
                                },
                            }
                        ]
                    }
                ).encode()
            if "onedev.local" in url:
                self.assertEqual(headers.get("Authorization"), expected_basic)
                return 200, json.dumps(
                    [
                        {"path": "subactor/doctor-agent", "defaultBranch": "main"},
                        {"name": "standalone-tool", "guestRoleId": 2, "defaultBranch": "master"},
                    ]
                ).encode()
            return 404, b"{}"

        bb_basic = list_repositories(
            "bitbucket", "sec_tok", "https://api.bitbucket.org", org="acme", username="alice", transport=forge_transport
        )
        self.assertEqual(bb_basic[0]["full_name"], "acme/portal")
        self.assertEqual(bb_basic[0]["clone_url"], "https://bitbucket.org/acme/portal.git")
        self.assertEqual(bb_basic[0]["canonical_path"], "bitbucket.org/acme/portal")
        self.assertTrue(bb_basic[0]["private"])

        bb_bearer = list_repositories("bitbucket", "bb_bearer", "https://api.bitbucket.org", transport=forge_transport)
        self.assertEqual(bb_bearer[0]["domain"], "bitbucket.org")

        od = list_repositories(
            "onedev", "sec_tok", "https://onedev.local", org="subactor", username="alice", transport=forge_transport
        )
        self.assertEqual(len(od), 2)
        self.assertEqual(od[0]["canonical_path"], "onedev.local/subactor/doctor-agent")
        self.assertTrue(od[0]["private"])
        self.assertEqual(od[1]["canonical_path"], "onedev.local/subactor/standalone-tool")
        self.assertFalse(od[1]["private"])
        self.assertEqual(od[1]["default_branch"], "master")


class LayoutTests(unittest.TestCase):
    def test_parse_coordinate_and_reject_traversal(self) -> None:
        c1 = parse_coordinate("github.com/multigit-com/www")
        self.assertEqual((c1.domain, c1.org, c1.project), ("github.com", "multigit-com", "www"))
        self.assertEqual(c1.lockerless_origin, "https://api.github.com")

        c2 = parse_coordinate("git@gitlab.com:team/subgroup/core.git")
        self.assertEqual((c2.domain, c2.org, c2.project), ("gitlab.com", "team/subgroup", "core"))
        self.assertEqual(c2.detected_provider, "gitlab")

        c3 = parse_coordinate("https://gitea.local:3000/ops/infra.git")
        self.assertEqual((c3.domain, c3.org, c3.project), ("gitea.local", "ops", "infra"))
        self.assertEqual(c3.lockerless_origin, "https://gitea.local")

        self.assertEqual(workspace_path("/tmp/repos", c2), Path("/tmp/repos/gitlab.com/team/subgroup/core"))

        for bad in ("github.com/../etc/passwd", "github.com/org", "", "http://bad\\path/org/repo"):
            with self.assertRaises(ValueError):
                parse_coordinate(bad)

    def test_scan_workspace_migrate_plan_and_sync_repositories(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp) / "ws"
            canonical_repo = ws / "github.com" / "multigit-com" / "www"
            legacy_repo = ws / "legacy-org" / "app1"
            canonical_repo.mkdir(parents=True)
            legacy_repo.mkdir(parents=True)
            subprocess.run(["git", "init", "-q", str(canonical_repo)], check=True)
            subprocess.run(["git", "-C", str(canonical_repo), "remote", "add", "origin", "git@github.com:multigit-com/www.git"], check=True)
            subprocess.run(["git", "init", "-q", str(legacy_repo)], check=True)
            subprocess.run(["git", "-C", str(legacy_repo), "remote", "add", "origin", "https://gitlab.com/legacy-org/app1.git"], check=True)

            scanned = scan_workspace(ws)
            by_rel = {r["relative_path"]: r for r in scanned}
            self.assertEqual(by_rel["github.com/multigit-com/www"]["layout"], "domain-org-project")
            self.assertEqual(by_rel["legacy-org/app1"]["layout"], "legacy-org-project")

            plan = plan_migrate_legacy(ws, ws)
            self.assertEqual(len(plan), 1)
            self.assertEqual(plan[0]["canonical_path"], "gitlab.com/legacy-org/app1")
            self.assertEqual(plan[0]["status"], "ready")

            repos_input = [
                {"canonical_path": "github.com/multigit-com/www", "ssh_url": "git@github.com:multigit-com/www.git", "clone_url": "https://github.com/multigit-com/www.git"},
                {"canonical_path": "gitlab.com/legacy-org/app1", "ssh_url": "git@gitlab.com:legacy-org/app1.git", "clone_url": "https://gitlab.com/legacy-org/app1.git"},
            ]
            dry = sync_repositories(ws, repos_input, use_ssh=True, dry_run=True)
            self.assertEqual(dry[0]["action"], "fetch")
            self.assertEqual(dry[1]["action"], "clone")
            self.assertFalse((ws / "gitlab.com/legacy-org/app1").exists())

            ran_cmds: list[list[str]] = []
            applied = sync_repositories(ws, repos_input, use_ssh=False, dry_run=False, runner=lambda cmd, check=True: ran_cmds.append(cmd))
            self.assertTrue(all(a["executed"] for a in applied))
            self.assertEqual(ran_cmds[0], ["git", "-C", str(canonical_repo), "fetch", "--prune"])
            self.assertEqual(ran_cmds[1], ["git", "clone", "https://gitlab.com/legacy-org/app1.git", str(ws / "gitlab.com/legacy-org/app1")])

            buf = io.StringIO()
            with redirect_stdout(buf):
                rc = cli.main(["workspace", "resolve", "https://gitlab.com/team/core.git", "--root", str(ws)])
            self.assertEqual(rc, 0)
            res = json.loads(buf.getvalue())
            self.assertEqual(res["canonical_path"], "gitlab.com/team/core")
            self.assertEqual(res["local_path"], str(ws / "gitlab.com/team/core"))

            buf2 = io.StringIO()
            with redirect_stdout(buf2):
                rc2 = cli.main(["workspace", "scan", "--root", str(ws)])
            self.assertEqual(rc2, 0)
            self.assertEqual(json.loads(buf2.getvalue())["count"], 2)

            fake_client = LockerlessClient(base_url="https://lockerless.com", token="lk_svc_test", transport=FakeLockerlessTransport())
            buf3 = io.StringIO()
            with mock.patch("multigit.cli.build_lockerless_client", return_value=fake_client), mock.patch(
                "multigit.cli.list_repositories", return_value=repos_input
            ), redirect_stdout(buf3):
                rc3 = cli.main(["repos", "sync", "--provider", "github", "--root", str(ws), "--dry-run"])
            self.assertEqual(rc3, 0)
            self.assertEqual(json.loads(buf3.getvalue())["count"], 2)

    def test_workspace_clone_and_safe_migrate(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            ws = base / "repos"
            ws.mkdir()

            # 1. clone_coordinate: bare coordinate (SSH default + HTTPS override), explicit HTTPS/SSH, existing fetch, CLI
            cmds: list[list[str]] = []
            r_bare_ssh = clone_coordinate(
                ws,
                "github.com/multigit-com/www",
                dry_run=False,
                runner=lambda cmd, check=True: cmds.append(cmd),
            )
            self.assertEqual(r_bare_ssh["action"], "clone")
            self.assertEqual(cmds[-1], ["git", "clone", "git@github.com:multigit-com/www.git", str(ws / "github.com/multigit-com/www")])

            r_bare_https = clone_coordinate(
                ws,
                "github.com/multigit-com/www",
                use_ssh=False,
                dry_run=False,
                runner=lambda cmd, check=True: cmds.append(cmd),
            )
            self.assertEqual(r_bare_https["remote_url"], "https://github.com/multigit-com/www.git")

            r_explicit_https = clone_coordinate(
                ws,
                "https://gitlab.com/team/app.git",
                dry_run=True,
            )
            self.assertEqual(r_explicit_https["remote_url"], "https://gitlab.com/team/app.git")
            self.assertEqual(r_explicit_https["action"], "clone")

            r_explicit_ssh = clone_coordinate(
                ws,
                "git@gitea.local:ops/infra.git",
                dry_run=True,
            )
            self.assertEqual(r_explicit_ssh["remote_url"], "git@gitea.local:ops/infra.git")

            existing_git = ws / "github.com/multigit-com/www/.git"
            existing_git.mkdir(parents=True)
            r_fetch = clone_coordinate(ws, "github.com/multigit-com/www", dry_run=True)
            self.assertEqual(r_fetch["action"], "fetch")

            buf_clone = io.StringIO()
            with mock.patch("multigit.layout.subprocess.run", side_effect=lambda cmd, check=True: cmds.append(cmd)), redirect_stdout(buf_clone):
                rc_clone = cli.main(["workspace", "clone", "bitbucket.org/acme/portal", "--root", str(ws), "--https", "--dry-run"])
            self.assertEqual(rc_clone, 0)
            clone_out = json.loads(buf_clone.getvalue())
            self.assertEqual(clone_out["canonical_path"], "bitbucket.org/acme/portal")
            self.assertEqual(clone_out["remote_url"], "https://bitbucket.org/acme/portal.git")

            # 2. Safe legacy migration: ready vs active worktrees vs active leases vs released lease + org/only filter
            src_root = base / "legacy"
            dst_root = base / "canonical"

            def init_legacy(org: str, name: str, remote: str) -> Path:
                rp = src_root / org / name
                rp.mkdir(parents=True)
                subprocess.run(["git", "init", "-q", str(rp)], check=True)
                subprocess.run(["git", "-C", str(rp), "config", "user.email", "test@example.com"], check=True)
                subprocess.run(["git", "-C", str(rp), "config", "user.name", "Test"], check=True)
                subprocess.run(["git", "-C", str(rp), "remote", "add", "origin", remote], check=True)
                (rp / "README.md").write_text(f"# {name}\n", encoding="utf-8")
                subprocess.run(["git", "-C", str(rp), "add", "README.md"], check=True)
                subprocess.run(["git", "-C", str(rp), "commit", "-q", "-m", "init"], check=True)
                return rp

            ready_repo = init_legacy("orgA", "svc-ready", "git@github.com:orgA/svc-ready.git")
            released_leases = ready_repo / ".subactor" / "leases"
            released_leases.mkdir(parents=True)
            (released_leases / "ticket-001.json").write_text(json.dumps({"status": "released"}), encoding="utf-8")

            wt_repo = init_legacy("orgA", "svc-wt", "git@github.com:orgA/svc-wt.git")
            subprocess.run(["git", "-C", str(wt_repo), "worktree", "add", "-q", str(wt_repo / ".worktrees/t1"), "-b", "feat/t1"], check=True)

            lease_repo = init_legacy("orgA", "svc-leased", "git@github.com:orgA/svc-leased.git")
            active_leases = lease_repo / ".subactor" / "leases"
            active_leases.mkdir(parents=True)
            (active_leases / "ticket-002.json").write_text(json.dumps({"status": "active"}), encoding="utf-8")

            other_org_repo = init_legacy("orgB", "other-app", "https://gitlab.com/orgB/other-app.git")

            # Filtering by --org and --only
            filtered = plan_migrate_legacy(src_root, dst_root, org="orgA", only=["svc-ready", "orgB/other-app"])
            self.assertEqual([r["project"] for r in filtered], ["svc-ready"])

            # Dry-run apply=False does not move disk
            dry_mig = execute_migrate_legacy(src_root, dst_root, apply=False, org="orgA")
            by_proj = {r["project"]: r for r in dry_mig}
            self.assertEqual(by_proj["svc-ready"]["status"], "ready")
            self.assertEqual(by_proj["svc-wt"]["status"], "blocked_worktrees")
            self.assertEqual(by_proj["svc-leased"]["status"], "blocked_active_lease")
            self.assertFalse((dst_root / "github.com/orgA/svc-ready").exists())

            # Real execution moves only ready repo and symlinks legacy path
            buf_mig = io.StringIO()
            with redirect_stdout(buf_mig):
                rc_mig = cli.main(
                    [
                        "workspace",
                        "migrate",
                        "--from-root",
                        str(src_root),
                        "--to-root",
                        str(dst_root),
                        "--org",
                        "orgA",
                        "--apply",
                    ]
                )
            self.assertEqual(rc_mig, 0)
            mig_json = json.loads(buf_mig.getvalue())
            self.assertEqual(mig_json["migrated"], 1)
            self.assertEqual(mig_json["blocked"], 2)
            self.assertTrue((dst_root / "github.com/orgA/svc-ready/.git").is_dir())
            self.assertTrue(ready_repo.is_symlink())
            self.assertEqual(ready_repo.resolve(), (dst_root / "github.com/orgA/svc-ready").resolve())
            self.assertFalse(wt_repo.is_symlink())
            self.assertFalse(lease_repo.is_symlink())
            self.assertTrue(other_org_repo.is_dir())

    def test_workspace_status_exec_and_version(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp) / "ws"
            repo_clean = ws / "github.com" / "org1" / "clean-app"
            repo_dirty = ws / "gitlab.com" / "org2" / "dirty-app"
            for rp, remote in [
                (repo_clean, "git@github.com:org1/clean-app.git"),
                (repo_dirty, "git@gitlab.com:org2/dirty-app.git"),
            ]:
                rp.mkdir(parents=True)
                subprocess.run(["git", "init", "-q", str(rp)], check=True)
                subprocess.run(["git", "-C", str(rp), "config", "user.email", "test@example.com"], check=True)
                subprocess.run(["git", "-C", str(rp), "config", "user.name", "Test"], check=True)
                subprocess.run(["git", "-C", str(rp), "remote", "add", "origin", remote], check=True)
                (rp / "README.md").write_text("# app\n", encoding="utf-8")
                subprocess.run(["git", "-C", str(rp), "add", "README.md"], check=True)
                subprocess.run(["git", "-C", str(rp), "commit", "-q", "-m", "init"], check=True)

            # Make repo_dirty dirty
            (repo_dirty / "NOTES.md").write_text("wip\n", encoding="utf-8")

            st_all = workspace_status(ws)
            self.assertEqual(st_all["count"], 2)
            self.assertEqual(st_all["dirty"], 1)
            self.assertEqual(st_all["canonical"], 2)

            st_dirty = workspace_status(ws, dirty_only=True)
            self.assertEqual(st_dirty["count"], 1)
            self.assertEqual(st_dirty["repositories"][0]["project"], "dirty-app")
            self.assertEqual(st_dirty["repositories"][0]["changed_files"], 1)

            st_dom = workspace_status(ws, domain="github.com", org="org1")
            self.assertEqual([r["project"] for r in st_dom["repositories"]], ["clean-app"])

            with self.assertRaises(ValueError):
                workspace_exec(ws, [])

            ex_ok = workspace_exec(ws, [sys.executable, "-c", "import os; print(os.path.basename(os.getcwd()))"])
            self.assertEqual(ex_ok["count"], 2)
            self.assertEqual(ex_ok["succeeded"], 2)
            self.assertEqual(ex_ok["failed"], 0)

            ex_ff = workspace_exec(
                ws,
                [sys.executable, "-c", "import sys; sys.exit(3)"],
                fail_fast=True,
            )
            self.assertEqual(ex_ff["count"], 1)
            self.assertEqual(ex_ff["failed"], 1)

            buf_st = io.StringIO()
            with redirect_stdout(buf_st):
                rc_st = cli.main(["workspace", "status", "--root", str(ws), "--only", "dirty-app", "--dirty-only"])
            self.assertEqual(rc_st, 0)
            self.assertEqual(json.loads(buf_st.getvalue())["count"], 1)

            buf_ex = io.StringIO()
            with redirect_stdout(buf_ex):
                rc_ex = cli.main(["workspace", "exec", "--root", str(ws), "--domain", "github.com", "--", sys.executable, "-c", "print('ok')"])
            self.assertEqual(rc_ex, 0)
            self.assertEqual(json.loads(buf_ex.getvalue())["succeeded"], 1)

            buf_ver = io.StringIO()
            with redirect_stdout(buf_ver), self.assertRaises(SystemExit) as sys_exit:
                cli.main(["--version"])
            self.assertEqual(sys_exit.exception.code, 0)
            self.assertIn("multigit", buf_ver.getvalue())

    def test_workspace_fetch_pull_and_planfile_discovery(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            bare_clean = base / "remotes" / "clean.git"
            bare_dirty = base / "remotes" / "dirty.git"
            bare_leased = base / "remotes" / "leased.git"
            ws = base / "ws"
            ws.mkdir()

            def init_bare_with_clone(bare: Path, target: Path) -> None:
                bare.parent.mkdir(parents=True, exist_ok=True)
                subprocess.run(["git", "init", "--bare", "-q", "-b", "main", str(bare)], check=True)
                seed = base / "seed" / bare.stem
                seed.mkdir(parents=True)
                subprocess.run(["git", "init", "-q", "-b", "main", str(seed)], check=True)
                subprocess.run(["git", "-C", str(seed), "config", "user.email", "test@example.com"], check=True)
                subprocess.run(["git", "-C", str(seed), "config", "user.name", "Test"], check=True)
                (seed / "README.md").write_text("# base\n", encoding="utf-8")
                subprocess.run(["git", "-C", str(seed), "add", "README.md"], check=True)
                subprocess.run(["git", "-C", str(seed), "commit", "-q", "-m", "base"], check=True)
                subprocess.run(["git", "-C", str(seed), "remote", "add", "origin", str(bare)], check=True)
                subprocess.run(["git", "-C", str(seed), "push", "-q", "-u", "origin", "main"], check=True)
                target.parent.mkdir(parents=True, exist_ok=True)
                subprocess.run(["git", "clone", "-q", str(bare), str(target)], check=True)
                subprocess.run(["git", "-C", str(target), "config", "user.email", "test@example.com"], check=True)
                subprocess.run(["git", "-C", str(target), "config", "user.name", "Test"], check=True)

            clean_repo = ws / "github.com/orgA/clean-repo"
            dirty_repo = ws / "github.com/orgA/dirty-repo"
            leased_repo = ws / "github.com/orgA/leased-repo"
            init_bare_with_clone(bare_clean, clean_repo)
            init_bare_with_clone(bare_dirty, dirty_repo)
            init_bare_with_clone(bare_leased, leased_repo)

            # Local repo without origin
            no_origin = ws / "github.com/orgA/no-origin"
            no_origin.mkdir(parents=True)
            subprocess.run(["git", "init", "-q", "-b", "main", str(no_origin)], check=True)

            # Advance upstream for clean-repo via seed clone
            seed_clean = base / "seed" / bare_clean.stem
            (seed_clean / "UPSTREAM.md").write_text("v2\n", encoding="utf-8")
            subprocess.run(["git", "-C", str(seed_clean), "add", "UPSTREAM.md"], check=True)
            subprocess.run(["git", "-C", str(seed_clean), "commit", "-q", "-m", "v2"], check=True)
            subprocess.run(["git", "-C", str(seed_clean), "push", "-q", "origin", "main"], check=True)

            # Make dirty-repo dirty and leased-repo leased (with .subactor/ ignored so repo stays clean)
            (dirty_repo / "DIRTY.md").write_text("wip\n", encoding="utf-8")
            (leased_repo / ".gitignore").write_text(".subactor/\n", encoding="utf-8")
            subprocess.run(["git", "-C", str(leased_repo), "add", ".gitignore"], check=True)
            subprocess.run(["git", "-C", str(leased_repo), "commit", "-q", "-m", "ignore subactor"], check=True)
            (leased_repo / ".subactor" / "leases").mkdir(parents=True)
            (leased_repo / ".subactor" / "leases" / "ticket-9.json").write_text(
                json.dumps({"status": "active"}), encoding="utf-8"
            )
            (clean_repo / "onedev.planfile.yaml").write_text("integrations: {}\n", encoding="utf-8")
            (clean_repo / ".planfile").mkdir()
            (clean_repo / "project" / "ticket-001").mkdir(parents=True)
            (clean_repo / "project" / "TICKETS.md").write_text("# Tickets\n", encoding="utf-8")

            # Add Planfile config cleanly as untracked vs check status -> wait: keep clean-repo clean for pull test!
            # Remove untracked Planfile files temporarily, test fetch+pull, then test inspect_planfile_repos.
            import shutil

            (clean_repo / "onedev.planfile.yaml").unlink()
            shutil.rmtree(clean_repo / ".planfile")
            shutil.rmtree(clean_repo / "project")

            # 1. workspace_fetch dry_run & real fetch
            dry_f = workspace_fetch(ws, dry_run=True)
            by_rel_f = {r["relative_path"]: r for r in dry_f["results"]}
            self.assertEqual(by_rel_f["github.com/orgA/no-origin"]["status"], "skipped_no_origin")
            self.assertEqual(by_rel_f["github.com/orgA/clean-repo"]["status"], "planned")

            real_f = workspace_fetch(ws, dry_run=False)
            self.assertEqual(real_f["fetched"], 3)
            self.assertEqual(real_f["skipped"], 1)
            self.assertEqual(real_f["failed"], 0)

            # 2. workspace_pull fail-closed guards & real ff-only pull
            dry_p = workspace_pull(ws, dry_run=True)
            by_rel_p = {r["relative_path"]: r for r in dry_p["results"]}
            self.assertEqual(by_rel_p["github.com/orgA/clean-repo"]["status"], "planned")
            self.assertEqual(by_rel_p["github.com/orgA/dirty-repo"]["status"], "skipped_dirty")
            self.assertEqual(by_rel_p["github.com/orgA/leased-repo"]["status"], "blocked_active_lease")
            self.assertEqual(by_rel_p["github.com/orgA/no-origin"]["status"], "skipped_no_origin")

            real_p = workspace_pull(ws, dry_run=False)
            self.assertEqual(real_p["pulled"], 1)
            self.assertEqual(real_p["skipped"], 2)
            self.assertEqual(real_p["blocked"], 1)
            self.assertEqual(real_p["failed"], 0)
            self.assertTrue((clean_repo / "UPSTREAM.md").is_file())

            # 3. inspect_planfile_repos discovery
            (clean_repo / "onedev.planfile.yaml").write_text("integrations: {}\n", encoding="utf-8")
            (clean_repo / ".planfile").mkdir()
            (clean_repo / "project" / "ticket-001").mkdir(parents=True)
            (clean_repo / "project" / "TICKETS.md").write_text("# Tickets\n", encoding="utf-8")

            pf = inspect_planfile_repos(ws)
            self.assertEqual(pf["count"], 4)
            self.assertEqual(pf["planfile_enabled"], 1)
            pf_by_rel = {r["relative_path"]: r for r in pf["repositories"]}
            clean_pf = pf_by_rel["github.com/orgA/clean-repo"]
            self.assertTrue(clean_pf["planfile_enabled"])
            self.assertEqual(clean_pf["planfile_configs"], ["onedev.planfile.yaml"])
            self.assertTrue(clean_pf["has_planfile_dir"])
            self.assertEqual(clean_pf["tickets_index"], "project/TICKETS.md")
            self.assertEqual(clean_pf["ticket_dirs_count"], 1)
            self.assertFalse(pf_by_rel["github.com/orgA/dirty-repo"]["planfile_enabled"])

            # 4. CLI fetch & pull dispatch
            buf_f = io.StringIO()
            with redirect_stdout(buf_f):
                rc_f = cli.main(["workspace", "fetch", "--root", str(ws), "--only", "clean-repo", "--dry-run"])
            self.assertEqual(rc_f, 0)
            self.assertEqual(json.loads(buf_f.getvalue())["planned"], 1)

            buf_p = io.StringIO()
            with redirect_stdout(buf_p):
                rc_p = cli.main(["workspace", "pull", "--root", str(ws), "--only", "leased-repo"])
            self.assertEqual(rc_p, 0)
            self.assertEqual(json.loads(buf_p.getvalue())["blocked"], 1)


if __name__ == "__main__":
    unittest.main()
