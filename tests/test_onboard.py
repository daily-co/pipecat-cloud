#
# Copyright (c) 2025, Daily
#
# SPDX-License-Identifier: BSD 2-Clause License
#

"""Signing up from the CLI: `auth onboard`, `auth login` for an account with no
organization yet, and the `auth signup` alias.

The API is a real HTTP server on loopback (`PIPECAT_API_HOST`), so the client's
own request, status and error handling run as they do against Pipecat Cloud.
Only the browser sign-in itself (`_sign_in`) is replaced.
"""

import asyncio
import contextlib
import json as jsonlib
import os
import shlex
import socket
import sys
import threading
import tomllib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from typer.testing import CliRunner

# Import from source, not installed package
sys.path.insert(0, str(Path(__file__).parent.parent / "src"))

import pipecatcloud._utils.onboarding_utils as onboarding_utils
import pipecatcloud.cli.config as cli_config
from pipecatcloud._utils.onboarding_utils import (
    BillingStatus,
    billing_link,
    validate_org_name,
)
from pipecatcloud.api import _API
from pipecatcloud.cli.api import API
from pipecatcloud.cli.commands import auth
from pipecatcloud.cli.entry_point import entrypoint_cli_typer

runner = CliRunner()

# Where a token refresh is sent. The fake API here has no OAuth config to discover.
REFRESH_ENDPOINT = auth.RefreshEndpoint("https://auth.example.com/token", "c")

ORGS = "/v1/organizations"
USERS = "/v1/users"
ONBOARDING = "/v1/onboarding"

# An answer whose body never arrives in full: the headers promise more than is
# sent, then the connection closes. The client cannot tell whether the request
# was carried out.
TRUNCATE = "truncate"

READY = {
    "paymentMethodOnFile": True,
    "trialActive": False,
    "billingReady": True,
    "billingUrl": None,
}
NOT_READY = {
    "paymentMethodOnFile": False,
    "trialActive": False,
    "billingReady": False,
    "billingUrl": None,
}


def billing_path(org: str) -> str:
    return f"/v1/organizations/{org}/billing/status"


def redeem_path(org: str) -> str:
    return f"/v1/organizations/{org}/billing/redeem-trial-code"


def created(name: str, verbose_name: str = "Default Workspace") -> dict:
    """What the API answers when it creates an organization."""
    return {
        "user": {"id": "u1"},
        "organization": {"name": name, "verboseName": verbose_name},
        "dailyDomain": f"{name}-domain",
        "stripeCustomerId": "cus_123",
        "trialCodeApplied": False,
    }


def joined(name: str, verbose_name: str) -> dict:
    """What the API answers when it joins an invited account to organizations."""
    return {"user": {"id": "u1"}, "organization": {"name": name, "verboseName": verbose_name}}


def org_list(*orgs: tuple[str, str]) -> tuple[int, dict]:
    return 200, {"organizations": [{"name": n, "verboseName": v} for n, v in orgs]}


class _Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def do_GET(self):  # noqa: N802 - http.server's spelling
        self._answer()

    def do_POST(self):  # noqa: N802
        self._answer()

    def log_message(self, *_args):
        """Quiet: the tests assert on the CLI's output."""

    def _answer(self):
        server = self.server
        length = int(self.headers.get("Content-Length") or 0)
        body = self.rfile.read(length) if length else b""
        path = self.path.split("?", 1)[0]
        server.requests.append(  # type: ignore[attr-defined]
            {
                "method": self.command,
                "path": path,
                "json": jsonlib.loads(body) if body else None,
                "auth": self.headers.get("Authorization"),
            }
        )

        queue = server.routes.get((self.command, path))  # type: ignore[attr-defined]
        if not queue:
            answer = (404, {"error": "Not found", "code": "404"})
        elif len(queue) > 1:
            answer = queue.pop(0)
        else:
            answer = queue[0]

        if answer == TRUNCATE:
            partial = b'{"user": '
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(partial) + 32))
            self.end_headers()
            self.wfile.write(partial)
            self.wfile.flush()
            self.close_connection = True
            return

        status, payload = answer
        raw = jsonlib.dumps(payload).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)


class FakeAPI:
    def __init__(self, server: ThreadingHTTPServer):
        self.server = server

    def route(self, method: str, path: str, *answers) -> None:
        """Answer requests to the route with each answer in turn, the last for
        good: a (status, body) pair, or TRUNCATE."""
        self.server.routes[(method, path)] = list(answers)  # type: ignore[attr-defined]

    @property
    def requests(self) -> list[dict]:
        return self.server.requests  # type: ignore[attr-defined]

    def sent(self, method: str, path: str) -> list[dict]:
        return [r for r in self.requests if r["method"] == method and r["path"] == path]


@pytest.fixture
def api_server():
    server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    server.routes = {}  # type: ignore[attr-defined]
    server.requests = []  # type: ignore[attr-defined]
    # A short poll interval: shutdown() waits for the next poll, at every test's end.
    thread = threading.Thread(
        target=server.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True
    )
    thread.start()
    try:
        with patch.dict(os.environ, {"PIPECAT_API_HOST": f"http://127.0.0.1:{server.server_port}"}):
            yield FakeAPI(server)
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


@pytest.fixture
def config_file(tmp_path, monkeypatch):
    """A credentials file of the test's own, signed in with no active
    organization, so what a command stores can be read back."""
    path = tmp_path / "pipecatcloud.toml"
    path.write_text('token = "test-token"\n')
    path.chmod(0o600)
    monkeypatch.setattr(cli_config, "user_config_path", str(path))
    monkeypatch.setattr(cli_config, "user_config", cli_config._read_user_config())
    monkeypatch.setattr(API, "token", "test-token")
    monkeypatch.delenv("PIPECAT_ORG", raising=False)
    monkeypatch.delenv("PIPECAT_TOKEN", raising=False)
    return path


@pytest.fixture(autouse=True)
def _no_trial_code_retry_wait(monkeypatch):
    monkeypatch.setattr(onboarding_utils, "TRIAL_CODE_RETRY_DELAY_SECONDS", 0)


def write_config(path: Path, text: str, monkeypatch) -> None:
    """Replace the credentials file, and what the CLI has read of it."""
    path.write_text(text)
    monkeypatch.setattr(cli_config, "user_config", cli_config._read_user_config())


def stored(path: Path) -> dict:
    return tomllib.loads(path.read_text())


def interactive(answers: list[str | None]):
    """A terminal whose user gives each answer in turn to the prompts."""
    questionary = MagicMock()
    questionary.text.return_value.ask_async = AsyncMock(side_effect=answers)
    return (
        patch("pipecatcloud.cli.commands.auth.stdin_is_interactive", return_value=True),
        patch("pipecatcloud.cli.commands.auth.questionary", questionary),
    )


def invoke(*args: str, output: str = "plain"):
    return runner.invoke(entrypoint_cli_typer, ["--output", output, "auth", *args])


# ---- auth onboard ----


class TestOnboardCreates:
    def test_creates_the_named_organization_and_makes_it_active(self, api_server, config_file):
        api_server.route("GET", ORGS, org_list())
        api_server.route("POST", ONBOARDING, (200, created("my-workspace", "My Workspace")))
        api_server.route("GET", billing_path("my-workspace"), (200, READY))

        result = invoke("onboard", "--org-name", "my-workspace", "--display-name", "My Workspace")

        assert result.exit_code == 0, result.output
        assert api_server.sent("POST", ONBOARDING)[0]["json"] == {
            "name": "my-workspace",
            "verboseName": "My Workspace",
        }
        assert api_server.sent("POST", ONBOARDING)[0]["auth"] == "Bearer test-token"
        assert stored(config_file)["org"] == "my-workspace"
        assert "Created organization My Workspace (my-workspace)" in result.output
        assert "active organization" in result.output

    def test_without_a_name_outside_a_terminal_the_api_generates_one(self, api_server, config_file):
        api_server.route("GET", ORGS, org_list())
        api_server.route("POST", ONBOARDING, (200, created("brave-blue-otter-123")))
        api_server.route("GET", billing_path("brave-blue-otter-123"), (200, READY))

        result = invoke("onboard")

        assert result.exit_code == 0, result.output
        assert api_server.sent("POST", ONBOARDING)[0]["json"] == {}
        assert stored(config_file)["org"] == "brave-blue-otter-123"

    def test_lists_the_accounts_organizations_right_before_creating(self, api_server, config_file):
        api_server.route("GET", ORGS, org_list())
        api_server.route("POST", ONBOARDING, (200, created("my-workspace")))
        api_server.route("GET", billing_path("my-workspace"), (200, READY))

        invoke("onboard", "--org-name", "my-workspace")

        order = [(r["method"], r["path"]) for r in api_server.requests]
        assert order.index(("GET", ORGS)) < order.index(("POST", ONBOARDING))

    def test_a_new_account_the_api_has_no_record_of_yet_can_onboard(self, api_server, config_file):
        # The organization list refuses an account the API holds no user record
        # for; the user endpoint accepts its token, so it is a new account.
        api_server.route("GET", ORGS, (401, {"error": "Unauthorized", "code": "401"}))
        api_server.route("GET", USERS, (200, {"user": {"userId": "u1", "emails": []}}))
        api_server.route("POST", ONBOARDING, (200, created("my-workspace")))
        api_server.route("GET", billing_path("my-workspace"), (200, READY))

        result = invoke("onboard", "--org-name", "my-workspace")

        assert result.exit_code == 0, result.output
        assert len(api_server.sent("POST", ONBOARDING)) == 1

    def test_a_refused_token_does_not_onboard(self, api_server, config_file):
        api_server.route("GET", ORGS, (401, {"error": "Unauthorized", "code": "401"}))
        api_server.route("GET", USERS, (401, {"error": "Unauthorized", "code": "401"}))

        result = invoke("onboard", "--org-name", "my-workspace")

        assert result.exit_code == 1
        assert api_server.sent("POST", ONBOARDING) == []
        assert "auth login" in result.output


class TestOnboardJoinsInvitation:
    def test_says_which_organizations_were_joined(self, api_server, config_file):
        api_server.route("GET", ORGS, org_list(), org_list(("acme", "Acme"), ("beta", "Beta")))
        api_server.route("POST", ONBOARDING, (200, joined("acme", "Acme")))
        api_server.route("GET", billing_path("acme"), (200, READY))

        result = invoke("onboard")

        assert result.exit_code == 0, result.output
        assert "Joined organization Acme (acme) through a pending invitation" in result.output
        assert "No new organization was created" in result.output
        assert "Also joined: Beta (beta)" in result.output
        assert stored(config_file)["org"] == "acme"

    def test_a_trial_code_is_not_redeemed_on_a_joined_organization(self, api_server, config_file):
        api_server.route("GET", ORGS, org_list(), org_list(("acme", "Acme")))
        api_server.route("POST", ONBOARDING, (200, joined("acme", "Acme")))
        api_server.route("GET", billing_path("acme"), (200, READY))

        result = invoke("onboard", "--org-name", "mine", "--trial-code", "TRIAL-1")

        assert result.exit_code == 0, result.output
        assert api_server.sent("POST", redeem_path("acme")) == []
        assert "Trial code not applied" in result.output
        assert "joined an existing organization" in result.output
        assert "the ID 'mine' was not used" in result.output

    def test_json_names_the_joined_organizations(self, api_server, config_file):
        api_server.route("GET", ORGS, org_list(), org_list(("beta", "Beta"), ("acme", "Acme")))
        api_server.route("POST", ONBOARDING, (200, joined("acme", "Acme")))
        api_server.route("GET", billing_path("acme"), (200, NOT_READY))

        result = invoke("onboard", "--trial-code", "TRIAL-1", output="json")

        assert result.exit_code == 0, result.output
        payload = jsonlib.loads(result.stdout)
        assert payload["outcome"] == "joined"
        assert payload["organization"] == {"name": "acme", "verbose_name": "Acme"}
        assert [o["name"] for o in payload["joined_organizations"]] == ["acme", "beta"]
        assert payload["trial_code"] == {
            "applied": False,
            "reason": "joined_existing_organization",
            "message": None,
        }

    def test_an_invitation_to_an_organization_that_is_gone_sets_up_nothing(
        self, api_server, config_file
    ):
        api_server.route("GET", ORGS, org_list())
        api_server.route("POST", ONBOARDING, (200, {"user": {"id": "u1"}, "organization": None}))

        result = invoke("onboard")

        assert result.exit_code == 1
        assert "no longer exists" in result.output
        assert "org" not in stored(config_file)

    @pytest.mark.parametrize(
        "answer",
        [
            {"outcome": "joined", "organization": None},
            {"user": {"id": "u1"}, "organization": None},
        ],
    )
    def test_a_null_organization_is_gone_whatever_the_list_shows(
        self, api_server, config_file, answer
    ):
        api_server.route("GET", ORGS, org_list(), org_list(("beta", "Beta")))
        api_server.route("POST", ONBOARDING, (200, answer))
        api_server.route("GET", billing_path("beta"), (200, READY))

        result = invoke("onboard", "--trial-code", "TRIAL-1")
        api_server.route("GET", ORGS, org_list(), org_list(("beta", "Beta")))
        json_result = invoke("onboard", "--trial-code", "TRIAL-1", output="json")

        assert result.exit_code == 1
        assert "no longer exists" in result.output
        assert "Joined organization" not in result.output
        assert "Your account belongs to: Beta (beta)" in result.output
        assert "organizations select" in result.output
        assert "org" not in stored(config_file)
        assert api_server.sent("GET", billing_path("beta")) == []
        error = jsonlib.loads(json_result.stdout)["error"]
        assert error["reason"] == "organization_unknown"
        assert error["organizations"] == [{"name": "beta", "verbose_name": "Beta"}]
        assert error["trial_code"]["reason"] == "joined_existing_organization"

    @pytest.mark.parametrize(
        "listed",
        [
            [org_list()],
            # A brand-new account's list: refused, while the user endpoint answers.
            [(401, {"error": "Unauthorized", "code": "401"})],
        ],
    )
    def test_an_empty_list_is_not_a_gone_invitation(self, api_server, config_file, listed):
        api_server.route("GET", ORGS, org_list(), *listed)
        api_server.route("GET", USERS, (200, {"user": {"userId": "u1", "emails": []}}))
        api_server.route("POST", ONBOARDING, (200, {"outcome": "joined"}))

        result = invoke("onboard", "--trial-code", "TRIAL-1")

        assert result.exit_code == 1
        assert "no longer exists" not in result.output
        assert "joined an organization through a pending invitation" in result.output
        assert "lists no organization yet" in result.output
        assert "organizations list in a minute" in result.output
        assert "The trial code was not redeemed" in result.output
        assert "org" not in stored(config_file)

    def test_a_null_organization_with_a_failed_lookup_is_still_gone(self, api_server, config_file):
        # The API answers a null organization only when none it invited to exists.
        api_server.route("GET", ORGS, org_list(), (500, {"error": "Internal error"}))
        api_server.route("POST", ONBOARDING, (200, {"user": {"id": "u1"}, "organization": None}))

        result = invoke("onboard")

        assert result.exit_code == 1
        assert "no longer exists" in result.output
        assert "org" not in stored(config_file)

    @pytest.mark.parametrize("listed", [org_list(), (500, {"error": "Internal error"})])
    def test_a_gone_invitations_trial_code_is_never_one_to_redeem_later(
        self, api_server, config_file, listed
    ):
        api_server.route("GET", ORGS, org_list(), listed)
        api_server.route("POST", ONBOARDING, (200, {"user": {"id": "u1"}, "organization": None}))

        result = invoke("onboard", "--trial-code", "TRIAL-1", output="json")

        assert result.exit_code == 1
        error = jsonlib.loads(result.stdout)["error"]
        assert "no longer exists" in error["error"]
        assert error["trial_code"]["reason"] == "joined_existing_organization"

    @pytest.mark.parametrize("answer", [{"outcome": "joined"}, {"outcome": "joined", "user": {}}])
    def test_a_failed_lookup_is_not_reported_as_a_deleted_organization(
        self, api_server, config_file, answer
    ):
        api_server.route("POST", ONBOARDING, (200, answer))

        api_server.route("GET", ORGS, org_list(), (500, {"error": "Internal error"}))
        result = invoke("onboard", "--trial-code", "TRIAL-1")
        api_server.route("GET", ORGS, org_list(), (500, {"error": "Internal error"}))
        json_result = invoke("onboard", "--trial-code", "TRIAL-1", output="json")

        assert result.exit_code == 1
        assert "joined an organization through a pending invitation" in result.output
        assert "could not be listed: Internal error" in result.output
        assert "organizations select" in result.output
        assert "no longer exists" not in result.output
        assert "The trial code was not redeemed" in result.output
        assert "org" not in stored(config_file)
        error = jsonlib.loads(json_result.stdout)["error"]
        assert error["reason"] == "organization_unknown"
        assert error["organizations"] is None
        assert error["trial_code"]["reason"] == "joined_existing_organization"

    def test_a_failed_lookup_still_uses_the_organization_the_answer_names(
        self, api_server, config_file
    ):
        api_server.route("GET", ORGS, org_list(), (500, {"error": "Internal error"}))
        api_server.route("POST", ONBOARDING, (200, joined("acme", "Acme")))
        api_server.route("GET", billing_path("acme"), (200, READY))

        result = invoke("onboard")

        assert result.exit_code == 0, result.output
        assert "Joined organization Acme (acme)" in result.output
        assert stored(config_file)["org"] == "acme"


class TestOnboardRefusesASecondOrganization:
    def test_an_account_with_an_organization_is_refused_without_creating(
        self, api_server, config_file
    ):
        api_server.route("GET", ORGS, org_list(("acme", "Acme")))

        result = invoke("onboard", "--org-name", "my-workspace")

        assert result.exit_code == 1
        assert api_server.sent("POST", ONBOARDING) == []
        assert "already belongs to an organization: Acme (acme)" in result.output

    def test_its_only_organization_becomes_active_when_none_is_stored(
        self, api_server, config_file
    ):
        # A rerun after a lost answer: the first run created the organization.
        api_server.route("GET", ORGS, org_list(("acme", "Acme")))

        result = invoke("onboard")

        assert result.exit_code == 1
        assert stored(config_file)["org"] == "acme"
        assert "Acme (acme) is now your active organization" in result.output

    def test_a_stored_active_organization_the_account_holds_is_left_alone(
        self, api_server, config_file, monkeypatch
    ):
        write_config(config_file, 'token = "test-token"\norg = "beta"\n', monkeypatch)
        api_server.route("GET", ORGS, org_list(("acme", "Acme"), ("beta", "Beta")))

        result = invoke("onboard")

        assert result.exit_code == 1
        assert stored(config_file)["org"] == "beta"
        assert "is now your active organization" not in result.output
        assert "organizations select" not in result.output

    def test_an_only_organization_with_another_id_than_asked_for_is_not_made_active(
        self, api_server, config_file
    ):
        # A rerun for 'mine' that finds only 'beta' leaves the active one alone.
        api_server.route("GET", ORGS, org_list(("beta", "Beta")))

        result = invoke("onboard", "--org-name", "mine")
        json_result = invoke("onboard", "--org-name", "mine", output="json")

        assert result.exit_code == 1
        assert api_server.sent("POST", ONBOARDING) == []
        assert "already belongs to an organization: Beta (beta)" in result.output
        assert "is now your active organization" not in result.output
        assert "organizations select" in result.output
        assert "org" not in stored(config_file)
        error = jsonlib.loads(json_result.stdout)["error"]
        assert error["active_organization"] is None
        assert error["active_organization_set"] is False

    def test_an_only_organization_with_the_id_asked_for_is_made_active(
        self, api_server, config_file
    ):
        api_server.route("GET", ORGS, org_list(("mine", "Mine")))

        result = invoke("onboard", "--org-name", "mine")

        assert result.exit_code == 1
        assert stored(config_file)["org"] == "mine"
        assert "Mine (mine) is now your active organization" in result.output

    def test_another_accounts_stored_organization_is_replaced_by_the_only_one(
        self, api_server, config_file, monkeypatch
    ):
        # A sign-in whose organization lookup failed left the previous account's
        # organization stored; the rerun after a lost answer replaces it.
        write_config(config_file, 'token = "test-token"\norg = "beta"\n', monkeypatch)
        api_server.route("GET", ORGS, org_list(("acme", "Acme")))

        result = invoke("onboard", output="json")

        assert result.exit_code == 1
        assert stored(config_file)["org"] == "acme"
        error = jsonlib.loads(result.stdout)["error"]
        assert error["active_organization"] == {"name": "acme", "verbose_name": "Acme"}
        assert error["active_organization_set"] is True
        assert "Acme (acme) is now your active organization" in error["error"]

    def test_with_several_organizations_another_accounts_stored_one_is_not_replaced(
        self, api_server, config_file, monkeypatch
    ):
        write_config(config_file, 'token = "test-token"\norg = "zeta"\n', monkeypatch)
        api_server.route("GET", ORGS, org_list(("acme", "Acme"), ("beta", "Beta")))

        result = invoke("onboard")

        assert result.exit_code == 1
        assert stored(config_file)["org"] == "zeta"
        assert "organizations select" in result.output

    def test_with_several_organizations_it_says_how_to_choose(self, api_server, config_file):
        api_server.route("GET", ORGS, org_list(("acme", "Acme"), ("beta", "Beta")))

        result = invoke("onboard")

        assert result.exit_code == 1
        assert "org" not in stored(config_file)
        assert "organizations select" in result.output

    def test_a_trial_code_is_reported_not_redeemed_with_the_billing_link(
        self, api_server, config_file
    ):
        api_server.route("GET", ORGS, org_list(("acme", "Acme")))

        result = invoke("onboard", "--trial-code", "TRIAL-1")

        assert result.exit_code == 1
        assert api_server.sent("POST", redeem_path("acme")) == []
        assert "The trial code was not redeemed" in result.output
        assert "https://pipecat.daily.co/acme/settings/billing" in result.output

    def test_json_error_names_the_organizations(self, api_server, config_file):
        api_server.route("GET", ORGS, org_list(("acme", "Acme")))

        result = invoke("onboard", "--trial-code", "TRIAL-1", output="json")

        assert result.exit_code == 1
        error = jsonlib.loads(result.stdout)["error"]
        assert error["reason"] == "has_organization"
        assert error["organizations"] == [{"name": "acme", "verbose_name": "Acme"}]
        assert error["active_organization"] == {"name": "acme", "verbose_name": "Acme"}
        assert error["active_organization_set"] is True
        assert error["trial_code"] == {
            "applied": False,
            "reason": "has_organization",
            "message": None,
        }
        assert error["billing_url"] == "https://pipecat.daily.co/acme/settings/billing"
        assert "[bold]" not in error["error"]

    def test_json_without_a_trial_code_or_a_new_active_organization(self, api_server, config_file):
        api_server.route("GET", ORGS, org_list(("acme", "Acme"), ("beta", "Beta")))

        result = invoke("onboard", output="json")

        error = jsonlib.loads(result.stdout)["error"]
        assert error["active_organization"] is None
        assert error["active_organization_set"] is False
        assert error["trial_code"] is None
        assert error["billing_url"] is None

    def test_a_personal_access_token_cannot_onboard(self, api_server, config_file, monkeypatch):
        monkeypatch.setattr(API, "token", "pcc_pat_0123456789abcdef")
        api_server.route("GET", ORGS, org_list())

        result = invoke("onboard")

        assert result.exit_code == 1
        assert api_server.sent("POST", ONBOARDING) == []
        assert "auth login" in result.output

    def test_without_a_sign_in_it_says_to_log_in(self, api_server, config_file, monkeypatch):
        monkeypatch.setattr(cli_config, "user_config", {})

        result = invoke("onboard")

        assert result.exit_code == 1
        assert "not logged in" in result.output
        assert api_server.requests == []


class TestOnboardNameValidation:
    @pytest.mark.parametrize(
        "name",
        ["My-Workspace", "ab", "-leading", "trailing-", "under_score", "x" * 64, "has space"],
    )
    def test_a_name_the_api_would_refuse_is_refused_before_any_request(
        self, api_server, config_file, name
    ):
        result = invoke("onboard", "--org-name", name)

        assert result.exit_code == 2
        assert api_server.requests == []

    @pytest.mark.parametrize(
        "name", ["My-Workspace", "ab", "-leading", "trailing-", "under_score", "x" * 64]
    )
    def test_the_problem_is_explained_in_the_clis_words(self, name):
        assert "lowercase letters, numbers and hyphens" in str(validate_org_name(name))

    @pytest.mark.parametrize("name", ["abc", "my-workspace", "a1b", "x" * 63, "0-0"])
    def test_names_the_api_allows(self, name):
        assert validate_org_name(name) is None

    def test_the_prompt_accepts_blank_and_refuses_a_bad_id(self):
        assert auth._validate_prompted_org_name("") is True
        assert auth._validate_prompted_org_name("ok-name") is True
        assert "lowercase" in str(auth._validate_prompted_org_name("Bad"))

    def test_an_id_the_api_refuses_is_reported_in_its_words(self, api_server, config_file):
        api_server.route("GET", ORGS, org_list())
        api_server.route(
            "POST",
            ONBOARDING,
            (400, {"error": "Organization already exists", "code": "PCC-1000"}),
        )

        result = invoke("onboard", "--org-name", "taken-name")

        assert result.exit_code == 1
        assert "Organization already exists" in result.output
        assert "org" not in stored(config_file)

    def test_json_reports_the_apis_error(self, api_server, config_file):
        api_server.route("GET", ORGS, org_list())
        api_server.route(
            "POST",
            ONBOARDING,
            (400, {"error": "Organization already exists", "code": "PCC-1000"}),
        )

        result = invoke("onboard", "--org-name", "taken-name", output="json")

        assert result.exit_code == 1
        assert jsonlib.loads(result.stdout) == {
            "error": {"error": "Organization already exists", "code": "PCC-1000"}
        }

    def test_an_answer_that_never_arrives_says_onboard_can_be_run_again(
        self, api_server, config_file
    ):
        api_server.route("GET", ORGS, org_list())
        api_server.route("POST", ONBOARDING, TRUNCATE)

        result = invoke("onboard", "--org-name", "my-workspace")

        assert result.exit_code == 1
        assert "may or may not" in result.output
        assert "auth onboard" in result.output


class TestOnboardInteractive:
    def test_asks_for_the_id_and_the_name(self, api_server, config_file):
        api_server.route("GET", ORGS, org_list())
        api_server.route("POST", ONBOARDING, (200, created("my-workspace", "My Workspace")))
        api_server.route("GET", billing_path("my-workspace"), (200, READY))

        tty, prompts = interactive(["my-workspace", "My Workspace"])
        with tty, prompts:
            result = invoke("onboard")

        assert result.exit_code == 0, result.output
        assert api_server.sent("POST", ONBOARDING)[0]["json"] == {
            "name": "my-workspace",
            "verboseName": "My Workspace",
        }
        # Checked before asking, and again right before creating.
        assert len(api_server.sent("GET", ORGS)) == 2

    def test_a_blank_id_lets_the_api_generate_one(self, api_server, config_file):
        api_server.route("GET", ORGS, org_list())
        api_server.route("POST", ONBOARDING, (200, created("brave-blue-otter-123")))
        api_server.route("GET", billing_path("brave-blue-otter-123"), (200, READY))

        tty, prompts = interactive(["", ""])
        with tty, prompts:
            result = invoke("onboard")

        assert result.exit_code == 0, result.output
        assert api_server.sent("POST", ONBOARDING)[0]["json"] == {}

    def test_an_id_the_api_refuses_is_asked_for_again(self, api_server, config_file):
        api_server.route("GET", ORGS, org_list())
        api_server.route(
            "POST",
            ONBOARDING,
            (400, {"error": "Organization already exists", "code": "PCC-1000"}),
            (200, created("second-try", "Mine")),
        )
        api_server.route("GET", billing_path("second-try"), (200, READY))

        tty, prompts = interactive(["taken", "Mine", "second-try"])
        with tty, prompts:
            result = invoke("onboard")

        assert result.exit_code == 0, result.output
        bodies = [r["json"] for r in api_server.sent("POST", ONBOARDING)]
        assert bodies == [
            {"name": "taken", "verboseName": "Mine"},
            {"name": "second-try", "verboseName": "Mine"},
        ]
        assert "Organization already exists" in result.output

    def test_with_org_name_it_does_not_ask(self, api_server, config_file):
        api_server.route("GET", ORGS, org_list())
        api_server.route("POST", ONBOARDING, (200, created("my-workspace")))
        api_server.route("GET", billing_path("my-workspace"), (200, READY))

        tty, prompts = interactive([])
        with tty, prompts:
            result = invoke("onboard", "--org-name", "my-workspace")

        assert result.exit_code == 0, result.output

    def test_cancelling_the_prompt_sets_up_nothing(self, api_server, config_file):
        api_server.route("GET", ORGS, org_list())

        tty, prompts = interactive([None])
        with tty, prompts:
            result = invoke("onboard")

        assert result.exit_code == 1
        assert api_server.sent("POST", ONBOARDING) == []
        assert "auth onboard" in result.output

    def test_json_mode_never_asks(self, api_server, config_file):
        api_server.route("GET", ORGS, org_list())
        api_server.route("POST", ONBOARDING, (200, created("brave-blue-otter-123")))
        api_server.route("GET", billing_path("brave-blue-otter-123"), (200, READY))

        tty, prompts = interactive([])
        with tty, prompts:
            result = invoke("onboard", output="json")

        assert result.exit_code == 0, result.output
        assert api_server.sent("POST", ONBOARDING)[0]["json"] == {}


class TestOnboardTrialCode:
    def _onboard(self, api_server, redeem_answer, output="plain"):
        api_server.route("GET", ORGS, org_list())
        api_server.route("POST", ONBOARDING, (200, created("my-workspace")))
        api_server.route("POST", redeem_path("my-workspace"), redeem_answer)
        api_server.route("GET", billing_path("my-workspace"), (200, READY))
        return invoke(
            "onboard", "--org-name", "my-workspace", "--trial-code", " TRIAL-1 ", output=output
        )

    def test_is_redeemed_after_the_organization_is_created(self, api_server, config_file):
        result = self._onboard(api_server, (200, {"trialCodeApplied": True}))

        assert result.exit_code == 0, result.output
        # Never part of the onboarding request itself.
        assert "trialCode" not in api_server.sent("POST", ONBOARDING)[0]["json"]
        assert api_server.sent("POST", redeem_path("my-workspace"))[0]["json"] == {
            "code": "TRIAL-1"
        }
        assert "Trial code applied" in result.output

    @pytest.mark.parametrize(
        "answer, reason, words",
        [
            (
                (409, {"error": "active", "code": "PCC-409", "reason": "already_redeemed"}),
                "already_redeemed",
                "already has an active trial",
            ),
            (
                (409, {"error": "used", "code": "PCC-409", "reason": "already_used"}),
                "already_used",
                "already used this code",
            ),
            ((400, {"error": "Trial code could not be redeemed."}), "invalid", "not valid"),
            # Not about the code: no such organization, or not a member of it.
            ((404, {"error": "Not found"}), "error", "request failed: Not found"),
            ((401, {"error": "Unauthorized"}), "error", "request failed: Unauthorized"),
            ((500, {"error": "Internal error"}), "error", "request failed: Internal error"),
        ],
    )
    def test_each_refusal_is_reported(self, api_server, config_file, answer, reason, words):
        result = self._onboard(api_server, answer)
        assert result.exit_code == 0, result.output
        assert "Trial code not applied" in result.output
        assert words in result.output
        # The organization was created either way.
        assert stored(config_file)["org"] == "my-workspace"

        api_server.requests.clear()
        json_result = self._onboard(api_server, answer, output="json")
        trial = jsonlib.loads(json_result.stdout)["trial_code"]
        assert trial["applied"] is False
        assert trial["reason"] == reason

    def test_an_empty_code_is_refused_before_any_request(self, api_server, config_file):
        result = invoke("onboard", "--org-name", "my-workspace", "--trial-code", "  ")

        assert result.exit_code == 2
        assert api_server.requests == []


class TestOnboardBilling:
    def _onboard(self, api_server, billing_answer, output="plain"):
        api_server.route("GET", ORGS, org_list())
        api_server.route("POST", ONBOARDING, (200, created("my-workspace")))
        if billing_answer is not None:
            api_server.route("GET", billing_path("my-workspace"), billing_answer)
        return invoke("onboard", "--org-name", "my-workspace", output=output)

    def test_ready(self, api_server, config_file):
        result = self._onboard(api_server, (200, READY))

        assert result.exit_code == 0, result.output
        assert "Billing is set up (a card on file)" in result.output

    def test_ready_on_a_trial(self, api_server, config_file):
        trial = {**READY, "paymentMethodOnFile": False, "trialActive": True}
        result = self._onboard(api_server, (200, trial))

        assert "Billing is set up (an active trial)" in result.output

    def test_not_ready_says_to_add_a_card_or_trial_and_links_billing(self, api_server, config_file):
        result = self._onboard(api_server, (200, NOT_READY))

        assert result.exit_code == 0, result.output
        assert "Billing is not set up yet" in result.output
        assert "Add a card or redeem a trial code before starting sessions" in result.output
        # Not every session is billing-gated (a WebSocket start is not), so the
        # message never says that sessions fail.
        assert "fail" not in result.output
        assert "https://pipecat.daily.co/my-workspace/settings/billing" in result.output

    def test_not_ready_uses_the_apis_billing_link(self, api_server, config_file):
        url = "https://dashboard.example.com/my-workspace/settings/billing"
        result = self._onboard(api_server, (200, {**NOT_READY, "billingUrl": url}))

        assert url in result.output

    @pytest.mark.parametrize(
        "answer",
        [
            None,  # an API without the route: 404
            (401, {"error": "Unauthorized", "code": "401"}),  # e.g. an org API key
            (404, {"error": "Organization not found"}),
            (502, {"error": "Stripe unavailable"}),
            (500, {"error": "Internal error"}),
            (200, {"unexpected": True}),
            # A refusal whose body says nothing is still a refusal.
            (404, {}),
            (500, None),
        ],
    )
    def test_unknown_readiness_never_fails_the_command(self, api_server, config_file, answer):
        result = self._onboard(api_server, answer)

        assert result.exception is None or isinstance(result.exception, SystemExit)
        assert result.exit_code == 0, result.output
        assert "Could not check whether billing is set up" in result.output
        assert "https://pipecat.daily.co/my-workspace/settings/billing" in result.output

    def test_the_dashboard_link_follows_the_configured_host(self, api_server, config_file):
        with patch.dict(os.environ, {"PIPECAT_DASHBOARD_HOST": "https://dash.example.com/"}):
            result = self._onboard(api_server, None)

        assert "https://dash.example.com/my-workspace/settings/billing" in result.output


class TestOnboardJson:
    def test_one_object_on_stdout(self, api_server, config_file):
        api_server.route("GET", ORGS, org_list())
        api_server.route("POST", ONBOARDING, (200, created("my-workspace", "My Workspace")))
        api_server.route("POST", redeem_path("my-workspace"), (200, {"trialCodeApplied": True}))
        api_server.route(
            "GET",
            billing_path("my-workspace"),
            (200, {**NOT_READY, "trialActive": True, "billingReady": True}),
        )

        result = invoke(
            "onboard",
            "--org-name",
            "my-workspace",
            "--display-name",
            "My Workspace",
            "--trial-code",
            "TRIAL-1",
            output="json",
        )

        assert result.exit_code == 0, result.output
        assert jsonlib.loads(result.stdout) == {
            "outcome": "created",
            "organization": {"name": "my-workspace", "verbose_name": "My Workspace"},
            "active_organization_set": True,
            "pipecat_org_override": None,
            "joined_organizations": [],
            "other_organizations": [],
            "trial_code": {"applied": True, "reason": None, "message": None},
            "billing": {
                "payment_method_on_file": False,
                "trial_active": True,
                "billing_ready": True,
            },
            "billing_url": "https://pipecat.daily.co/my-workspace/settings/billing",
        }

    def test_unknown_billing_is_null_with_a_link(self, api_server, config_file):
        api_server.route("GET", ORGS, org_list())
        api_server.route("POST", ONBOARDING, (200, created("my-workspace")))

        result = invoke("onboard", "--org-name", "my-workspace", output="json")

        payload = jsonlib.loads(result.stdout)
        assert payload["billing"] is None
        assert payload["trial_code"] is None
        assert payload["billing_url"] == "https://pipecat.daily.co/my-workspace/settings/billing"


class TestBillingLink:
    def test_prefers_the_apis_link(self):
        status = BillingStatus(False, False, False, billing_url="https://x.example/b")
        assert billing_link("acme", status, "https://pipecat.daily.co") == "https://x.example/b"

    def test_falls_back_to_the_dashboard(self):
        assert billing_link("acme", None, None) == "https://pipecat.daily.co/acme/settings/billing"


# ---- auth login / signup ----


TOKENS = {"access_token": "new-token", "refresh_token": "new-refresh", "expires_in": 3600}


def sign_in():
    return patch(
        "pipecatcloud.cli.commands.auth._sign_in", new=AsyncMock(return_value=dict(TOKENS))
    )


class TestLoginWithoutOrganization:
    def test_outside_a_terminal_it_stores_the_sign_in_and_says_what_to_run(
        self, api_server, config_file, monkeypatch
    ):
        write_config(config_file, 'token = "old-token"\norg = "someone-elses-org"\n', monkeypatch)
        api_server.route("GET", ORGS, org_list())

        with sign_in():
            result = invoke("login")

        assert result.exit_code == 0, result.output
        saved = stored(config_file)
        assert saved["token"] == "new-token"
        assert saved["refresh_token"] == "new-refresh"
        assert "org" not in saved
        assert "auth onboard --org-name <org-id>" in result.output
        assert api_server.sent("POST", ONBOARDING) == []
        # The organization list was read with the new sign-in.
        assert api_server.sent("GET", ORGS)[0]["auth"] == "Bearer new-token"

    def test_json(self, api_server, config_file):
        api_server.route("GET", ORGS, org_list())

        with sign_in():
            result = invoke("login", output="json")

        assert result.exit_code == 0, result.output
        assert jsonlib.loads(result.stdout) == {
            "signed_in": True,
            "organization": None,
            "next_command": "pipecat cloud auth onboard --org-name <org-id>",
            "token_source": "stored",
            "pipecat_org_override": None,
        }

    def test_a_new_account_the_api_has_no_record_of_yet_has_no_organization(
        self, api_server, config_file
    ):
        api_server.route("GET", ORGS, (401, {"error": "Unauthorized", "code": "401"}))
        api_server.route("GET", USERS, (200, {"user": {"userId": "u1", "emails": []}}))

        with sign_in():
            result = invoke("login", output="json")

        assert result.exit_code == 0, result.output
        assert jsonlib.loads(result.stdout)["organization"] is None
        assert stored(config_file)["token"] == "new-token"

    def test_at_a_terminal_it_sets_up_the_organization(self, api_server, config_file):
        api_server.route("GET", ORGS, org_list())
        api_server.route("POST", ONBOARDING, (200, created("my-workspace", "Mine")))
        api_server.route("GET", billing_path("my-workspace"), (200, NOT_READY))

        tty, prompts = interactive(["my-workspace", "Mine"])
        with sign_in(), tty, prompts:
            result = invoke("login")

        assert result.exit_code == 0, result.output
        assert "Signed in" in result.output
        assert "Created organization Mine (my-workspace)" in result.output
        assert "Billing is not set up yet" in result.output
        saved = stored(config_file)
        assert saved["token"] == "new-token"
        assert saved["org"] == "my-workspace"
        assert api_server.sent("POST", ONBOARDING)[0]["auth"] == "Bearer new-token"

    def test_a_failed_organization_list_keeps_the_sign_in(
        self, api_server, config_file, monkeypatch
    ):
        write_config(config_file, 'token = "old-token"\norg = "someone-elses-org"\n', monkeypatch)
        api_server.route("GET", ORGS, (500, {"error": "Internal error"}))

        with sign_in():
            result = invoke("login")

        assert result.exit_code == 1
        assert "Signed in, but could not read your account's organizations" in result.output
        assert "auth login" in result.output
        saved = stored(config_file)
        assert saved["token"] == "new-token"
        # Unchanged: only a list that was read changes it.
        assert saved["org"] == "someone-elses-org"

    def test_a_failed_re_login_leaves_the_next_command_on_the_same_organization(
        self, api_server, config_file, monkeypatch
    ):
        write_config(config_file, 'token = "old-token"\norg = "beta"\n', monkeypatch)
        api_server.route(
            "GET",
            ORGS,
            (502, {"error": "Bad gateway"}),
            org_list(("acme", "Acme"), ("beta", "Beta")),
        )
        api_server.route("GET", "/v1/organizations/beta/secrets", (200, {"sets": []}))

        with sign_in():
            login = invoke("login")
        runner.invoke(entrypoint_cli_typer, ["--output", "plain", "secrets", "list"])

        assert login.exit_code == 1
        secrets = [r["path"] for r in api_server.requests if r["path"].endswith("/secrets")]
        assert secrets == ["/v1/organizations/beta/secrets"]

    def test_json_lookup_failure_says_the_sign_in_is_stored(self, api_server, config_file):
        api_server.route("GET", ORGS, (500, {"error": "Internal error"}))

        with sign_in():
            result = invoke("login", output="json")

        assert result.exit_code == 1
        payload = jsonlib.loads(result.stdout)
        assert payload["signed_in"] is True
        assert payload["error"]["reason"] == "organizations_unavailable"

    def test_a_token_answer_without_a_refresh_token_drops_the_old_one(
        self, api_server, config_file, monkeypatch
    ):
        write_config(config_file, 'token = "old"\nrefresh_token = "old-refresh"\n', monkeypatch)
        api_server.route("GET", ORGS, org_list(("acme", "Acme")))

        with patch(
            "pipecatcloud.cli.commands.auth._sign_in",
            new=AsyncMock(return_value={"access_token": "new-token", "expires_in": 3600}),
        ):
            result = invoke("login")

        assert result.exit_code == 0, result.output
        assert stored(config_file)["refresh_token"] == ""

    def test_cancelling_the_prompt_keeps_the_sign_in(self, api_server, config_file):
        api_server.route("GET", ORGS, org_list())

        tty, prompts = interactive([None])
        with sign_in(), tty, prompts:
            result = invoke("login")

        assert result.exit_code == 1
        assert api_server.sent("POST", ONBOARDING) == []
        assert "auth onboard" in result.output
        saved = stored(config_file)
        assert saved["token"] == "new-token"
        assert "org" not in saved


class TestLoginWithOrganization:
    def test_keeps_the_active_organization_when_the_account_has_it(
        self, api_server, config_file, monkeypatch
    ):
        write_config(config_file, 'token = "old-token"\norg = "beta"\n', monkeypatch)
        api_server.route("GET", ORGS, org_list(("acme", "Acme"), ("beta", "Beta")))

        with sign_in():
            result = invoke("login", output="json")

        assert result.exit_code == 0, result.output
        assert jsonlib.loads(result.stdout) == {
            "signed_in": True,
            "organization": {"name": "beta", "verbose_name": "Beta"},
            "next_command": None,
            "token_source": "stored",
            "pipecat_org_override": None,
        }
        assert stored(config_file)["org"] == "beta"

    def test_otherwise_the_first(self, api_server, config_file, monkeypatch):
        write_config(config_file, 'token = "old-token"\norg = "gone"\n', monkeypatch)
        api_server.route("GET", ORGS, org_list(("acme", "Acme"), ("beta", "Beta")))

        with sign_in():
            result = invoke("login")

        assert result.exit_code == 0, result.output
        assert "Active organization: Acme (acme)" in result.output
        assert stored(config_file)["org"] == "acme"
        assert api_server.sent("POST", ONBOARDING) == []

    def test_pipecat_org_naming_another_is_said_to_win(self, api_server, config_file, monkeypatch):
        # The sign-in and its organization are stored, but commands in this shell
        # use PIPECAT_ORG's while it is set.
        monkeypatch.setenv("PIPECAT_ORG", "elsewhere")
        api_server.route("GET", ORGS, org_list(("acme", "Acme")))

        with sign_in():
            plain = invoke("login")
            json_result = invoke("login", output="json")

        assert plain.exit_code == 0, plain.output
        assert stored(config_file)["org"] == "acme"
        assert (
            "Acme (acme) was saved as your active organization, but PIPECAT_ORG is set to "
            "'elsewhere'"
        ) in plain.output
        assert "Active organization:" not in plain.output
        assert jsonlib.loads(json_result.stdout)["pipecat_org_override"] == "elsewhere"
        assert "PIPECAT_ORG is set to 'elsewhere'" in json_result.stderr

    def test_pipecat_org_naming_the_organization_stored_says_nothing_more(
        self, api_server, config_file, monkeypatch
    ):
        monkeypatch.setenv("PIPECAT_ORG", "beta")
        api_server.route("GET", ORGS, org_list(("acme", "Acme"), ("beta", "Beta")))

        with sign_in():
            result = invoke("login")

        assert result.exit_code == 0, result.output
        assert "Active organization: Beta (beta)" in result.output
        assert "PIPECAT_ORG" not in result.output

    def test_says_nothing_of_pipecat_token_when_it_is_not_set(self, api_server, config_file):
        api_server.route("GET", ORGS, org_list(("acme", "Acme")))

        with sign_in():
            result = invoke("login")

        assert result.exit_code == 0, result.output
        assert "PIPECAT_TOKEN" not in result.output


ENV_TOKEN_NOTE = (
    "PIPECAT_TOKEN is set, so commands in this shell keep using it, not this sign-in, "
    "until you unset it."
)


class TestLoginWithAnExplicitToken:
    """With PIPECAT_TOKEN set, `auth login` stores its sign-in all the same, for
    once the variable is unset; until then commands in this shell keep using the
    variable, so login says so, and its JSON names where the token comes from."""

    @pytest.fixture(autouse=True)
    def _env_token(self, config_file, monkeypatch):
        write_config(config_file, 'token = "file-token"\norg = "file-org"\n', monkeypatch)
        monkeypatch.setenv("PIPECAT_TOKEN", "env-token")
        monkeypatch.setattr(API, "token", "env-token")

    def test_stores_the_sign_in_and_says_the_variable_is_still_used(self, api_server, config_file):
        api_server.route("GET", ORGS, org_list(("acme", "Acme")))

        with sign_in():
            result = invoke("login")

        assert result.exit_code == 0, result.output
        saved = stored(config_file)
        assert (saved["token"], saved["org"]) == ("new-token", "acme")
        assert "Active organization: Acme (acme)" in result.output
        assert ENV_TOKEN_NOTE in result.output
        assert "PIPECAT_ORG" not in result.output

    def test_json_is_one_object_and_the_words_go_to_stderr(self, api_server, config_file):
        api_server.route("GET", ORGS, org_list(("acme", "Acme")))

        with sign_in():
            result = invoke("login", output="json")

        assert result.exit_code == 0, result.output
        assert jsonlib.loads(result.stdout) == {
            "signed_in": True,
            "organization": {"name": "acme", "verbose_name": "Acme"},
            "next_command": None,
            "token_source": "environment",
            "pipecat_org_override": None,
        }
        assert ENV_TOKEN_NOTE in result.stderr
        assert stored(config_file)["token"] == "new-token"

    def test_pipecat_org_beside_it_is_to_be_unset_too(self, api_server, config_file, monkeypatch):
        # It would come ahead of the organization stored with the new sign-in.
        monkeypatch.setenv("PIPECAT_ORG", "env-org")
        api_server.route("GET", ORGS, org_list(("acme", "Acme")))

        with sign_in():
            result = invoke("login")

        assert result.exit_code == 0, result.output
        assert stored(config_file)["org"] == "acme"
        assert ENV_TOKEN_NOTE in result.output
        assert "Unset PIPECAT_ORG too" in result.output

    def test_pipecat_org_naming_the_stored_organization_can_stay(
        self, api_server, config_file, monkeypatch
    ):
        monkeypatch.setenv("PIPECAT_ORG", "acme")
        api_server.route("GET", ORGS, org_list(("acme", "Acme")))

        with sign_in():
            result = invoke("login")

        assert result.exit_code == 0, result.output
        assert ENV_TOKEN_NOTE in result.output
        assert "Unset PIPECAT_ORG too" not in result.output

    def test_an_empty_variable_is_the_environment_too(self, api_server, config_file, monkeypatch):
        # Read ahead of the credentials file even when empty.
        monkeypatch.setenv("PIPECAT_TOKEN", "")
        api_server.route("GET", ORGS, org_list(("acme", "Acme")))

        with sign_in():
            result = invoke("login", output="json")

        assert result.exit_code == 0, result.output
        assert jsonlib.loads(result.stdout)["token_source"] == "environment"
        assert ENV_TOKEN_NOTE in result.stderr

    def test_the_variable_holding_the_new_sign_ins_token_is_the_stored_one(
        self, api_server, config_file, monkeypatch
    ):
        monkeypatch.setenv("PIPECAT_TOKEN", "new-token")
        api_server.route("GET", ORGS, org_list(("acme", "Acme")))

        with sign_in():
            result = invoke("login", output="json")

        assert result.exit_code == 0, result.output
        assert jsonlib.loads(result.stdout)["token_source"] == "stored"
        assert "PIPECAT_TOKEN" not in result.stderr

    def test_an_account_without_an_organization(self, api_server, config_file):
        api_server.route("GET", ORGS, org_list())

        with sign_in():
            plain = invoke("login")
            json_result = invoke("login", output="json")

        assert plain.exit_code == 0, plain.output
        assert "auth onboard --org-name <org-id>" in plain.output
        assert ENV_TOKEN_NOTE in plain.output
        payload = jsonlib.loads(json_result.stdout)
        assert (payload["organization"], payload["token_source"]) == (None, "environment")
        assert ENV_TOKEN_NOTE in json_result.stderr

    def test_an_organization_set_up_at_the_terminal(self, api_server, config_file):
        api_server.route("GET", ORGS, org_list())
        api_server.route("POST", ONBOARDING, (200, created("my-workspace", "Mine")))
        api_server.route("GET", billing_path("my-workspace"), (200, READY))

        tty, prompts = interactive(["my-workspace", "Mine"])
        with sign_in(), tty, prompts:
            result = invoke("login")

        assert result.exit_code == 0, result.output
        assert ENV_TOKEN_NOTE in result.output
        assert stored(config_file)["org"] == "my-workspace"

    def test_a_failed_organization_list_says_so_too(self, api_server, config_file):
        api_server.route("GET", ORGS, (500, {"error": "Internal error"}))

        with sign_in():
            result = invoke("login", output="json")

        assert result.exit_code == 1
        payload = jsonlib.loads(result.stdout)
        assert (payload["signed_in"], payload["token_source"]) == (True, "environment")
        assert ENV_TOKEN_NOTE in payload["error"]["error"]
        assert stored(config_file)["token"] == "new-token"


class TestSignupAlias:
    def test_signup_runs_login(self, api_server, config_file):
        api_server.route("GET", ORGS, org_list(("acme", "Acme")))

        with sign_in() as signed_in:
            result = invoke("signup")

        assert result.exit_code == 0, result.output
        signed_in.assert_awaited_once()
        assert stored(config_file)["token"] == "new-token"

    def test_signup_is_listed_in_help(self):
        result = runner.invoke(entrypoint_cli_typer, ["auth", "--help"])

        assert result.exit_code == 0
        assert "signup" in result.output
        assert "Sign up or sign in" in result.output
        assert "onboard" in result.output


class TestLoginWait:
    def test_waits_ten_minutes(self):
        assert auth.LOGIN_TIMEOUT_SECONDS == 600

    def _sign_in_without_answer(self, monkeypatch, result_after: float | None):
        async def start_callback_server(**_kwargs):
            future = asyncio.get_running_loop().create_future()
            if result_after is not None:
                asyncio.get_running_loop().call_later(
                    result_after, future.set_result, (None, None, "access_denied")
                )
            runner_ = MagicMock()
            runner_.cleanup = AsyncMock()
            return runner_, 8400, future

        oidc = {
            "authorization_endpoint": "https://auth.example.com/authorize",
            "token_endpoint": "https://auth.example.com/token",
        }
        oauth = {"issuer": "https://auth.example.com", "client_id": "c", "scopes": "openid"}
        monkeypatch.setattr(auth, "_fetch_oauth_config", AsyncMock(return_value=oauth))
        monkeypatch.setattr(auth, "_fetch_oidc_discovery", AsyncMock(return_value=oidc))
        monkeypatch.setattr(auth, "_start_callback_server", start_callback_server)
        monkeypatch.setattr(auth, "_open_url", lambda _url: True)
        return invoke("login")

    def test_says_how_long_it_waits(self, monkeypatch, config_file):
        result = self._sign_in_without_answer(monkeypatch, result_after=0)

        assert result.exit_code == 1
        assert "Waiting up to 10 minutes" in result.output

    def test_gives_up_after_the_wait(self, monkeypatch, config_file):
        monkeypatch.setattr(auth, "LOGIN_TIMEOUT_SECONDS", 0.05)

        result = self._sign_in_without_answer(monkeypatch, result_after=None)

        assert result.exit_code == 1
        assert "timed out" in result.output


# ---- Other commands with a sign-in and no organization ----


class TestSignedInWithoutOrganization:
    def test_a_command_that_needs_an_organization_points_at_onboard(self, api_server, config_file):
        api_server.route("GET", ORGS, org_list())

        result = runner.invoke(entrypoint_cli_typer, ["--output", "plain", "secrets", "list"])

        assert result.exit_code == 1
        assert "no organization yet" in result.output
        assert "auth onboard" in result.output

    def test_logout_works_without_an_organization(self, api_server, config_file):
        result = invoke("logout")

        assert result.exit_code == 0, result.output
        assert not config_file.exists()

    @pytest.mark.asyncio
    async def test_use_pat_points_at_onboard(self):
        import typer

        with (
            patch(
                "pipecatcloud.cli.commands.auth._get_account_org",
                new=AsyncMock(return_value=(None, None)),
            ),
            patch("pipecatcloud.cli.commands.auth.update_user_config") as update,
            patch("pipecatcloud.cli.commands.auth.console") as console,
        ):
            with pytest.raises(typer.Exit):
                await auth._use_pat_impl("pcc_pat_0123456789abcdef")

        update.assert_not_called()
        assert "auth onboard" in str(console.error.call_args)


class TestClearActiveOrg:
    def test_removes_the_active_organization_and_keeps_its_section(self, config_file):
        config_file.write_text('token = "t"\norg = "acme"\n\n[acme]\ndefault_public_key = "pk"\n')

        cli_config.update_user_config(token="new", clear_active_org=True)

        saved = stored(config_file)
        assert saved["token"] == "new"
        assert "org" not in saved
        assert saved["acme"] == {"default_public_key": "pk"}


# ---- Retries, lost answers and other failures ----


@contextlib.contextmanager
def refused_port():
    """A loopback port that refuses connections, held until the block ends so
    nothing else can take it and start listening.

    The socket holding it is bound and never listens. It is connected out to a
    throwaway listener, which keeps the port in use: a socket that is only bound
    is refused at once on Linux, but on macOS the connection attempt hangs until
    it times out (about 8 seconds). A connected one is refused at once on both.
    """
    with socket.socket() as listener, socket.socket() as holder:
        listener.bind(("127.0.0.1", 0))
        listener.listen(1)
        holder.bind(("127.0.0.1", 0))
        holder.connect(listener.getsockname())
        yield holder.getsockname()[1]


class TestOnboardListsBeforeEveryRequest:
    def test_the_retry_after_a_refused_id_is_listed_first(self, api_server, config_file):
        api_server.route("GET", ORGS, org_list())
        api_server.route(
            "POST",
            ONBOARDING,
            (400, {"error": "Organization already exists", "code": "PCC-1000"}),
            (200, created("second-try")),
        )
        api_server.route("GET", billing_path("second-try"), (200, READY))

        tty, prompts = interactive(["taken", "", "second-try"])
        with tty, prompts:
            result = invoke("onboard")

        assert result.exit_code == 0, result.output
        order = [(r["method"], r["path"]) for r in api_server.requests]
        posts = [i for i, request in enumerate(order) if request == ("POST", ONBOARDING)]
        assert len(posts) == 2
        assert ("GET", ORGS) in order[posts[0] + 1 : posts[1]]
        assert order[posts[1] - 1] == ("GET", ORGS)

    def test_the_retry_stops_when_an_organization_appeared_meanwhile(self, api_server, config_file):
        # Set up in the dashboard while the prompt waited.
        api_server.route("GET", ORGS, org_list(), org_list(), org_list(("acme", "Acme")))
        api_server.route(
            "POST",
            ONBOARDING,
            (400, {"error": "Organization already exists", "code": "PCC-1000"}),
            (200, created("second-try")),
        )

        tty, prompts = interactive(["taken", "", "second-try"])
        with tty, prompts:
            result = invoke("onboard")

        assert result.exit_code == 1
        assert len(api_server.sent("POST", ONBOARDING)) == 1
        assert "already belongs to an organization" in result.output


class TestOnboardLostAnswer:
    def test_a_rerun_makes_the_created_organization_active_and_reports_the_trial_code(
        self, api_server, config_file
    ):
        api_server.route("GET", ORGS, org_list(), org_list(("my-workspace", "Default Workspace")))
        api_server.route("POST", ONBOARDING, TRUNCATE)

        first = invoke("onboard", "--org-name", "my-workspace", "--trial-code", "T1", output="json")
        second = invoke(
            "onboard", "--org-name", "my-workspace", "--trial-code", "T1", output="json"
        )

        assert first.exit_code == 1
        assert jsonlib.loads(first.stdout)["error"]["reason"] == "no_response"
        assert second.exit_code == 1
        error = jsonlib.loads(second.stdout)["error"]
        assert error["reason"] == "has_organization"
        assert error["active_organization"]["name"] == "my-workspace"
        assert error["active_organization_set"] is True
        assert error["trial_code"]["applied"] is False
        assert error["billing_url"] == "https://pipecat.daily.co/my-workspace/settings/billing"
        assert stored(config_file)["org"] == "my-workspace"
        assert len(api_server.sent("POST", ONBOARDING)) == 1
        assert api_server.sent("POST", redeem_path("my-workspace")) == []

    @pytest.mark.parametrize("status", [502, 503, 504])
    def test_a_gateway_error_may_have_created_one(self, api_server, config_file, status):
        api_server.route("GET", ORGS, org_list())
        api_server.route("POST", ONBOARDING, (status, {"message": "Gateway"}))

        result = invoke("onboard", "--org-name", "my-workspace")
        json_result = invoke("onboard", "--org-name", "my-workspace", output="json")

        assert result.exit_code == 1
        assert "may or may not" in result.output
        assert "Check first with pipecat cloud organizations list" in result.output
        assert "If 'my-workspace' is listed" in result.output
        assert "organizations select" in result.output
        assert "run the same command again" in result.output
        assert "auth onboard --org-name my-workspace" in result.output
        assert "active one" not in result.output
        error = jsonlib.loads(json_result.stdout)["error"]
        assert error["reason"] == "no_response"
        assert error["status"] == status
        assert error["retry_command"] == "pipecat cloud auth onboard --org-name my-workspace"

    def test_the_rerun_command_keeps_the_options_and_hides_the_trial_code(
        self, api_server, config_file
    ):
        api_server.route("GET", ORGS, org_list())
        api_server.route("POST", ONBOARDING, (502, {"message": "Gateway"}))
        args = [
            "onboard",
            "--org-name",
            "my-workspace",
            "--display-name",
            "My Team's",
            "--trial-code",
            "SECRET-123",
        ]

        result = invoke(*args)
        json_result = invoke(*args, output="json")

        assert result.exit_code == 1
        assert "SECRET-123" not in result.output
        assert "--trial-code <trial-code>" in result.output
        # A listed organization shows membership, not that this request created it.
        assert "If 'my-workspace' is listed, your account belongs to it" in result.output
        assert "set it up" not in result.output
        assert "The trial code was not redeemed" in result.output
        assert "applies only to an organization this request created" in result.output
        assert "If you know it created 'my-workspace'" in result.output
        assert "If the organization is listed, redeem" not in result.output
        assert "https://pipecat.daily.co/my-workspace/settings/billing" in result.output
        assert "SECRET-123" not in json_result.stdout + json_result.stderr
        command = jsonlib.loads(json_result.stdout)["error"]["retry_command"]
        if os.name == "nt":
            assert command.endswith("--display-name 'My Team''s' --trial-code <trial-code>")
        else:
            assert shlex.split(command) == [
                "pipecat",
                "cloud",
                "auth",
                "onboard",
                "--org-name",
                "my-workspace",
                "--display-name",
                "My Team's",
                "--trial-code",
                "<trial-code>",
            ]

    def test_on_windows_the_command_is_quoted_for_powershell(
        self, api_server, config_file, monkeypatch
    ):
        # In double quotes PowerShell would expand $team; single quotes keep it.
        monkeypatch.setattr(auth, "_on_windows", lambda: True)
        api_server.route("GET", ORGS, org_list())
        api_server.route("POST", ONBOARDING, (502, {"message": "Gateway"}))

        result = invoke(
            "onboard",
            "--org-name",
            "my-workspace",
            "--display-name",
            "Research & QA $team",
            "--trial-code",
            "SECRET-123",
            output="json",
        )

        assert "SECRET-123" not in result.stdout + result.stderr
        error = jsonlib.loads(result.stdout)["error"]
        assert error["retry_command"] == (
            "pipecat cloud auth onboard --org-name my-workspace "
            "--display-name 'Research & QA $team' --trial-code <trial-code>"
        )
        assert error["retry_command"] in error["error"]

    def test_elsewhere_a_dollar_sign_survives_the_shell(self, api_server, config_file, monkeypatch):
        monkeypatch.setattr(auth, "_on_windows", lambda: False)
        api_server.route("GET", ORGS, org_list())
        api_server.route("POST", ONBOARDING, (502, {"message": "Gateway"}))

        result = invoke("onboard", "--display-name", "Research & QA $team", output="json")

        command = jsonlib.loads(result.stdout)["error"]["retry_command"]
        assert shlex.split(command)[-2:] == ["--display-name", "Research & QA $team"]

    @pytest.mark.parametrize(
        "value, quoted",
        [
            ("my-workspace", "my-workspace"),
            ("Mine", "Mine"),
            ("Research & QA $team", "'Research & QA $team'"),
            ("My Team's", "'My Team''s'"),
            ("My Team\u2019s", "'My Team\u2019\u2019s'"),
            ("a`b", "'a`b'"),
            ("-x", "'-x'"),
            ("@splat", "'@splat'"),
            ("", "''"),
        ],
    )
    def test_powershell_quoting(self, value, quoted):
        assert auth._powershell_quote(value) == quoted

    def test_a_generated_id_is_looked_for_then_rerun_without_one(self, api_server, config_file):
        api_server.route("GET", ORGS, org_list())
        api_server.route("POST", ONBOARDING, (502, {"message": "Gateway"}))

        result = invoke("onboard", "--display-name", "Mine", output="json")

        error = jsonlib.loads(result.stdout)["error"]
        assert "If an organization is listed, your account belongs to it" in error["error"]
        assert "If no organization is listed, run the same command again" in error["error"]
        assert error["retry_command"] == "pipecat cloud auth onboard --display-name Mine"

    def test_pipecat_org_is_said_to_win_over_a_selection(
        self, api_server, config_file, monkeypatch
    ):
        monkeypatch.setenv("PIPECAT_ORG", "other-org")
        api_server.route("GET", ORGS, org_list())
        api_server.route("POST", ONBOARDING, (502, {"message": "Gateway"}))

        result = invoke("onboard", "--org-name", "my-workspace")

        assert result.exit_code == 1
        assert "PIPECAT_ORG is set to 'other-org'" in result.output
        assert "active one" not in result.output

    def test_an_error_the_api_answered_is_reported_as_it_is(self, api_server, config_file):
        api_server.route("GET", ORGS, org_list())
        api_server.route("POST", ONBOARDING, (500, {"error": "Internal error", "code": "500"}))

        result = invoke("onboard", "--org-name", "my-workspace")

        assert result.exit_code == 1
        assert "Internal error" in result.output
        assert "may or may not" not in result.output

    def test_a_request_that_never_went_out_did_not_create_one(self, api_server, config_file):
        api_server.route("GET", ORGS, org_list())
        original = _API.construct_api_url

        with refused_port() as port:
            refused = f"http://127.0.0.1:{port}/v1/onboarding"

            def construct_api_url(path: str) -> str:
                return refused if path == "onboarding_path" else original(path)

            with patch.object(_API, "construct_api_url", staticmethod(construct_api_url)):
                result = invoke("onboard", "--org-name", "my-workspace")

        assert result.exit_code == 1
        assert "Could not reach the Pipecat Cloud API" in result.output
        assert "may or may not" not in result.output


class TestOnboardOtherAnswers:
    def test_a_created_answer_without_the_organization_falls_back_to_the_list(
        self, api_server, config_file
    ):
        answer = created("my-workspace")
        del answer["organization"]
        api_server.route("GET", ORGS, org_list(), org_list(("my-workspace", "Mine")))
        api_server.route("POST", ONBOARDING, (200, answer))
        api_server.route("GET", billing_path("my-workspace"), (200, READY))

        result = invoke("onboard", "--org-name", "my-workspace", output="json")

        assert result.exit_code == 0, result.output
        payload = jsonlib.loads(result.stdout)
        assert payload["outcome"] == "created"
        assert payload["organization"] == {"name": "my-workspace", "verbose_name": "Mine"}
        assert stored(config_file)["org"] == "my-workspace"

    def test_the_requested_id_is_found_in_the_list_and_gets_the_trial_code(
        self, api_server, config_file
    ):
        # An organization that appeared between the check and the request is
        # listed first; the trial code still goes to the one this run created.
        api_server.route("GET", ORGS, org_list(), org_list(("acme", "Acme"), ("mine", "Mine")))
        api_server.route("POST", ONBOARDING, (200, {"outcome": "created"}))
        api_server.route("POST", redeem_path("mine"), (200, {"trialCodeApplied": True}))
        api_server.route("GET", billing_path("mine"), (200, READY))

        result = invoke("onboard", "--org-name", "mine", "--trial-code", "TRIAL-1")

        assert result.exit_code == 0, result.output
        assert "Created organization Mine (mine)" in result.output
        assert len(api_server.sent("POST", redeem_path("mine"))) == 1
        assert api_server.sent("POST", redeem_path("acme")) == []
        assert stored(config_file)["org"] == "mine"

    def test_a_generated_id_is_never_taken_from_the_list(self, api_server, config_file):
        # The only organization listed may be a membership that appeared since
        # the check, with the new organization not listed yet.
        api_server.route("GET", ORGS, org_list(), org_list(("acme", "Acme")))
        api_server.route("POST", ONBOARDING, (200, {"outcome": "created"}))
        api_server.route("POST", redeem_path("acme"), (200, {"trialCodeApplied": True}))
        api_server.route("GET", billing_path("acme"), (200, READY))

        result = invoke("onboard", "--trial-code", "TRIAL-1")
        api_server.route("GET", ORGS, org_list(), org_list(("acme", "Acme")))
        json_result = invoke("onboard", "--trial-code", "TRIAL-1", output="json")

        assert result.exit_code == 1
        assert "do not show which one it is: Acme (acme)" in result.output
        assert "organizations select" in result.output
        assert "The trial code was not redeemed" in result.output
        assert api_server.sent("POST", redeem_path("acme")) == []
        assert api_server.sent("GET", billing_path("acme")) == []
        assert "org" not in stored(config_file)
        error = jsonlib.loads(json_result.stdout)["error"]
        assert error["reason"] == "organization_unknown"
        assert error["organizations"] == [{"name": "acme", "verbose_name": "Acme"}]

    def test_a_sent_id_not_listed_is_not_a_choice_among_the_others(self, api_server, config_file):
        # Every organization listed is another than the one created.
        api_server.route("GET", ORGS, org_list(), org_list(("acme", "Acme")))
        api_server.route("POST", ONBOARDING, (200, {"outcome": "created"}))

        result = invoke("onboard", "--org-name", "mine", "--trial-code", "TRIAL-1")

        assert result.exit_code == 1
        assert "'mine' is not listed yet" in result.output
        assert "organizations list in a minute" in result.output
        assert "organizations select" not in result.output
        assert "Acme (acme)" not in result.output
        assert "The trial code was not redeemed" in result.output
        assert api_server.sent("POST", redeem_path("acme")) == []
        assert "org" not in stored(config_file)

    def test_an_organization_that_cannot_be_identified_is_not_used(self, api_server, config_file):
        # A generated ID, and more than one organization to choose from.
        api_server.route(
            "GET", ORGS, org_list(), org_list(("acme", "Acme"), ("brave-otter-1", "Default"))
        )
        api_server.route("POST", ONBOARDING, (200, {"outcome": "created"}))

        result = invoke("onboard", "--trial-code", "TRIAL-1")

        assert result.exit_code == 1
        assert "Your organization was set up, but the answer did not name it" in result.output
        assert "organizations select" in result.output
        assert "The trial code was not redeemed" in result.output
        assert [r for r in api_server.requests if r["path"].endswith("/redeem-trial-code")] == []
        assert "org" not in stored(config_file)

    def test_json_lists_the_organizations_to_choose_from(self, api_server, config_file):
        api_server.route(
            "GET", ORGS, org_list(), org_list(("acme", "Acme"), ("brave-otter-1", "Default"))
        )
        api_server.route("POST", ONBOARDING, (200, {"outcome": "created"}))

        result = invoke("onboard", output="json")

        assert result.exit_code == 1
        error = jsonlib.loads(result.stdout)["error"]
        assert error["reason"] == "organization_unknown"
        assert error["organizations"] == [
            {"name": "acme", "verbose_name": "Acme"},
            {"name": "brave-otter-1", "verbose_name": "Default"},
        ]

    def test_an_organization_not_listed_yet_says_to_check_again(self, api_server, config_file):
        api_server.route("GET", ORGS, org_list())
        api_server.route("POST", ONBOARDING, (200, {"outcome": "created"}))

        result = invoke("onboard", "--trial-code", "TRIAL-1")
        json_result = invoke("onboard", "--trial-code", "TRIAL-1", output="json")

        assert result.exit_code == 1
        assert "your account lists no organization yet" in result.output
        assert "organizations list in a minute" in result.output
        assert "organizations select" not in result.output
        assert "do not show which one" not in result.output
        assert "The trial code was not redeemed" in result.output
        assert "org" not in stored(config_file)
        error = jsonlib.loads(json_result.stdout)["error"]
        assert error["organizations"] == []
        assert error["trial_code"]["reason"] == "organization_unknown"

    def test_an_unnamed_organization_and_a_failed_lookup_say_so(self, api_server, config_file):
        api_server.route("GET", ORGS, org_list(), (500, {"error": "Internal error"}))
        api_server.route("POST", ONBOARDING, (200, {"outcome": "created"}))

        result = invoke("onboard", "--org-name", "mine", "--trial-code", "TRIAL-1", output="json")

        assert result.exit_code == 1
        error = jsonlib.loads(result.stdout)["error"]
        assert error["reason"] == "organization_unknown"
        assert error["organizations"] is None
        assert error["trial_code"] == {
            "applied": False,
            "reason": "organization_unknown",
            "message": None,
        }
        assert "could not be listed: Internal error" in error["error"]
        assert api_server.sent("POST", redeem_path("mine")) == []
        assert "org" not in stored(config_file)

    def test_a_join_says_the_display_name_was_not_used(self, api_server, config_file):
        api_server.route("GET", ORGS, org_list(), org_list(("acme", "Acme")))
        api_server.route("POST", ONBOARDING, (200, joined("acme", "Acme")))
        api_server.route("GET", billing_path("acme"), (200, READY))

        result = invoke("onboard", "--org-name", "mine", "--display-name", "My Team")
        api_server.route("GET", ORGS, org_list(), org_list(("acme", "Acme")))
        name_only = invoke("onboard", "--display-name", "My Team")

        assert "the ID 'mine' and the name 'My Team' were not used" in result.output
        assert "so the name 'My Team' was not used" in name_only.output

    def test_json_mode_with_a_refused_token_writes_one_object(self, api_server, config_file):
        api_server.route("GET", ORGS, (401, {"error": "Unauthorized", "code": "401"}))
        api_server.route("GET", USERS, (401, {"error": "Unauthorized", "code": "401"}))

        result = invoke("onboard", output="json")

        assert result.exit_code == 1
        assert jsonlib.loads(result.stdout) == {"error": {"error": "Unauthorized", "code": "401"}}
        assert api_server.sent("POST", ONBOARDING) == []


class TestTrialCodeRetry:
    def _onboard(self, api_server, *redeem_answers, output="json"):
        api_server.route("GET", ORGS, org_list())
        api_server.route("POST", ONBOARDING, (200, created("my-workspace")))
        api_server.route("POST", redeem_path("my-workspace"), *redeem_answers)
        api_server.route("GET", billing_path("my-workspace"), (200, READY))
        return invoke("onboard", "--org-name", "my-workspace", "--trial-code", "T1", output=output)

    @pytest.mark.parametrize("status", [404, 401])
    def test_a_new_organization_not_found_yet_is_asked_again(self, api_server, config_file, status):
        result = self._onboard(
            api_server, (status, {"error": "Not yet"}), (200, {"trialCodeApplied": True})
        )

        assert jsonlib.loads(result.stdout)["trial_code"]["applied"] is True
        assert len(api_server.sent("POST", redeem_path("my-workspace"))) == 2

    def test_asked_once_more_only_then_sent_to_the_billing_page(self, api_server, config_file):
        # Plain first: json mode points the console at this invocation's stderr.
        plain = self._onboard(api_server, (404, {"error": "Not found"}), output="plain")
        assert "redeem the code on the billing page" in plain.output
        assert "https://pipecat.daily.co/my-workspace/settings/billing" in plain.output
        assert len(api_server.sent("POST", redeem_path("my-workspace"))) == 2

        api_server.requests.clear()
        result = self._onboard(api_server, (404, {"error": "Not found"}))
        trial = jsonlib.loads(result.stdout)["trial_code"]
        assert trial["applied"] is False
        assert trial["reason"] == "error"
        assert len(api_server.sent("POST", redeem_path("my-workspace"))) == 2

    def test_a_bad_code_is_not_asked_again(self, api_server, config_file):
        result = self._onboard(api_server, (400, {"error": "Trial code could not be redeemed."}))

        assert jsonlib.loads(result.stdout)["trial_code"]["reason"] == "invalid"
        assert len(api_server.sent("POST", redeem_path("my-workspace"))) == 1


class TestRequiresLoginResolvesTheOrganization:
    def test_a_new_account_the_api_has_no_record_of_yet_points_at_onboard(
        self, api_server, config_file
    ):
        api_server.route("GET", ORGS, (401, {"error": "Unauthorized", "code": "401"}))
        api_server.route("GET", USERS, (200, {"user": {"userId": "u1", "emails": []}}))

        result = runner.invoke(entrypoint_cli_typer, ["--output", "plain", "secrets", "list"])

        assert result.exit_code == 1
        assert "no organization yet" in result.output
        assert "auth onboard" in result.output

    def test_a_refused_token_says_to_log_in_again(self, api_server, config_file):
        api_server.route("GET", ORGS, (401, {"error": "Unauthorized", "code": "401"}))
        api_server.route("GET", USERS, (401, {"error": "Unauthorized", "code": "401"}))

        result = runner.invoke(entrypoint_cli_typer, ["--output", "plain", "secrets", "list"])

        assert result.exit_code == 1
        assert "auth login" in result.output

    def test_an_expired_sign_in_is_refreshed_before_the_lookup(
        self, api_server, config_file, monkeypatch
    ):
        write_config(
            config_file,
            'token = "test-token"\nrefresh_token = "r1"\ntoken_expires_at = 1.0\n',
            monkeypatch,
        )
        api_server.route("GET", ORGS, org_list(("acme", "Acme")))
        api_server.route("GET", "/v1/organizations/acme/secrets", (200, {"sets": []}))
        refreshed = {"access_token": "fresh-token", "refresh_token": "r2", "expires_in": 3600}

        with (
            patch(
                "pipecatcloud.cli.commands.auth.discover_refresh_endpoint",
                new=AsyncMock(return_value=REFRESH_ENDPOINT),
            ),
            patch(
                "pipecatcloud.cli.commands.auth.refresh_access_token",
                new=AsyncMock(return_value=refreshed),
            ),
        ):
            result = runner.invoke(entrypoint_cli_typer, ["--output", "plain", "secrets", "list"])

        assert api_server.sent("GET", ORGS)[0]["auth"] == "Bearer fresh-token", result.output
        assert api_server.sent("GET", "/v1/organizations/acme/secrets")


class TestAnExplicitTokenIsNeverRefreshed:
    """A token given as PIPECAT_TOKEN is used as given. The credentials file's
    expiry and refresh token belong to the sign-in stored there, which can be
    another account's: refreshing would run the command as that account."""

    def _file_session_expired(self, config_file, monkeypatch):
        write_config(
            config_file,
            'token = "file-token"\nrefresh_token = "file-refresh"\ntoken_expires_at = 1.0\n',
            monkeypatch,
        )
        monkeypatch.setenv("PIPECAT_TOKEN", "env-token")
        monkeypatch.setattr(API, "token", "env-token")
        refreshed = {"access_token": "file-account-token", "expires_in": 3600}
        return patch(
            "pipecatcloud.cli.commands.auth.refresh_access_token",
            new=AsyncMock(return_value=refreshed),
        )

    def test_the_default_organization_is_looked_up_with_the_explicit_token(
        self, api_server, config_file, monkeypatch
    ):
        api_server.route("GET", ORGS, org_list())

        with self._file_session_expired(config_file, monkeypatch) as refresh:
            result = runner.invoke(entrypoint_cli_typer, ["--output", "plain", "secrets", "list"])

        assert result.exit_code == 1
        assert "no organization yet" in result.output
        refresh.assert_not_awaited()
        assert {r["auth"] for r in api_server.requests} == {"Bearer env-token"}
        assert stored(config_file)["token"] == "file-token"

    def test_onboard_runs_with_the_explicit_token(self, api_server, config_file, monkeypatch):
        api_server.route("GET", ORGS, org_list())
        api_server.route("POST", ONBOARDING, (200, created("my-workspace")))
        api_server.route("GET", billing_path("my-workspace"), (200, READY))

        with self._file_session_expired(config_file, monkeypatch) as refresh:
            result = invoke("onboard", "--org-name", "my-workspace")

        assert result.exit_code == 0, result.output
        refresh.assert_not_awaited()
        assert {r["auth"] for r in api_server.requests} == {"Bearer env-token"}

    def test_the_stored_sign_in_is_still_refreshed(self, api_server, config_file, monkeypatch):
        write_config(
            config_file,
            'token = "test-token"\nrefresh_token = "r1"\ntoken_expires_at = 1.0\n',
            monkeypatch,
        )
        api_server.route("GET", ORGS, org_list())
        refreshed = {"access_token": "fresh-token", "refresh_token": "r2", "expires_in": 3600}

        with (
            patch(
                "pipecatcloud.cli.commands.auth.discover_refresh_endpoint",
                new=AsyncMock(return_value=REFRESH_ENDPOINT),
            ),
            patch(
                "pipecatcloud.cli.commands.auth.refresh_access_token",
                new=AsyncMock(return_value=refreshed),
            ) as refresh,
        ):
            runner.invoke(entrypoint_cli_typer, ["--output", "plain", "secrets", "list"])

        refresh.assert_awaited_once()
        assert api_server.sent("GET", ORGS)[0]["auth"] == "Bearer fresh-token"


class TestAnUnreadableOrganizationListIsNotAnEmptyOne:
    @pytest.mark.parametrize(
        "answer",
        [
            {},
            {"organizations": None},
            {"organizations": "acme"},
            {"organizations": [{"verboseName": "Acme"}]},
            {"organizations": [{"name": "acme", "verboseName": "Acme"}, {"name": ""}]},
        ],
    )
    def test_login_keeps_the_active_organization(
        self, api_server, config_file, monkeypatch, answer
    ):
        write_config(config_file, 'token = "old-token"\norg = "beta"\n', monkeypatch)
        api_server.route("GET", ORGS, (200, answer))

        with sign_in():
            result = invoke("login")

        assert result.exit_code == 1
        assert "could not read your account's organizations" in result.output
        assert stored(config_file)["org"] == "beta"
        assert api_server.sent("POST", ONBOARDING) == []

    @pytest.mark.parametrize(
        "answer", [{}, {"organizations": "acme"}, {"organizations": [{"verboseName": "Acme"}]}]
    )
    def test_onboard_does_not_create(self, api_server, config_file, answer):
        api_server.route("GET", ORGS, (200, answer))

        result = invoke("onboard", "--org-name", "my-workspace", output="json")

        assert result.exit_code == 1
        assert jsonlib.loads(result.stdout)["error"]["reason"] == "organizations_unavailable"
        assert api_server.sent("POST", ONBOARDING) == []

    def test_a_command_does_not_pick_an_organization(self, api_server, config_file):
        api_server.route("GET", ORGS, (200, {}))

        result = runner.invoke(entrypoint_cli_typer, ["--output", "plain", "secrets", "list"])

        assert result.exit_code == 1
        assert "Could not determine your organization" in result.output

    def test_an_explicit_empty_list_is_an_account_with_none(self, api_server, config_file):
        api_server.route("GET", ORGS, (200, {"organizations": []}))

        with sign_in():
            result = invoke("login", output="json")

        assert result.exit_code == 0, result.output
        assert jsonlib.loads(result.stdout)["organization"] is None


class TestAnUnrecognizedOnboardingAnswer:
    """An answer that says neither "created" nor "joined" is reported by what the
    account has afterwards, without saying how it got it."""

    @pytest.mark.parametrize("answer", [{}, "ok"])
    def test_reports_the_organization_found_and_redeems_no_trial_code(
        self, api_server, config_file, answer
    ):
        api_server.route("GET", ORGS, org_list(), org_list(("my-workspace", "Mine")))
        api_server.route("POST", ONBOARDING, (200, answer))
        api_server.route("GET", billing_path("my-workspace"), (200, NOT_READY))

        result = invoke("onboard", "--org-name", "my-workspace", "--trial-code", "T1")

        assert result.exit_code == 0, result.output
        assert "Your account now belongs to Mine (my-workspace)" in result.output
        assert "could not be read" in result.output
        assert "Joined" not in result.output
        assert "Created" not in result.output
        assert "Trial code not applied" in result.output
        assert "https://pipecat.daily.co/my-workspace/settings/billing" in result.output
        assert api_server.sent("POST", redeem_path("my-workspace")) == []
        assert stored(config_file)["org"] == "my-workspace"

    def test_json(self, api_server, config_file):
        api_server.route(
            "GET", ORGS, org_list(), org_list(("acme", "Acme"), ("my-workspace", "Mine"))
        )
        api_server.route("POST", ONBOARDING, (200, {}))

        result = invoke(
            "onboard", "--org-name", "my-workspace", "--trial-code", "T1", output="json"
        )

        assert result.exit_code == 0, result.output
        payload = jsonlib.loads(result.stdout)
        assert payload["outcome"] == "unknown"
        assert payload["organization"] == {"name": "my-workspace", "verbose_name": "Mine"}
        assert payload["joined_organizations"] == []
        assert payload["other_organizations"] == [{"name": "acme", "verbose_name": "Acme"}]
        assert payload["trial_code"] == {
            "applied": False,
            "reason": "outcome_unknown",
            "message": None,
        }
        assert payload["billing_url"] == "https://pipecat.daily.co/my-workspace/settings/billing"

    @pytest.mark.parametrize(
        "args", [["--org-name", "my-workspace"], []], ids=["sent-id-not-listed", "generated-id"]
    )
    def test_another_listed_organization_is_not_taken_for_it(self, api_server, config_file, args):
        # Acme may be a membership that appeared meanwhile: nothing is stored,
        # and the trial code is not pointed at its billing page.
        api_server.route("POST", ONBOARDING, (200, {}))
        api_server.route("GET", billing_path("acme"), (200, NOT_READY))

        api_server.route("GET", ORGS, org_list(), org_list(("acme", "Acme")))
        result = invoke("onboard", *args, "--trial-code", "T1")
        api_server.route("GET", ORGS, org_list(), org_list(("acme", "Acme")))
        json_result = invoke("onboard", *args, "--trial-code", "T1", output="json")

        assert result.exit_code == 1
        assert "is not known" in result.output
        assert "Your account belongs to: Acme (acme)" in result.output
        assert "organizations select" in result.output
        assert "now your active organization" not in result.output
        assert "The trial code was not redeemed" in result.output
        assert "/acme/settings/billing" not in result.output
        assert "org" not in stored(config_file)
        assert api_server.sent("GET", billing_path("acme")) == []
        assert api_server.sent("POST", redeem_path("acme")) == []
        error = jsonlib.loads(json_result.stdout)["error"]
        assert error["reason"] == "outcome_unknown"
        assert error["organizations"] == [{"name": "acme", "verbose_name": "Acme"}]
        assert error["trial_code"] == {
            "applied": False,
            "reason": "outcome_unknown",
            "message": None,
        }

    def test_a_failed_lookup_is_reported_as_such(self, api_server, config_file):
        api_server.route("GET", ORGS, org_list(), (500, {"error": "Internal error"}))
        api_server.route("POST", ONBOARDING, (200, {}))

        result = invoke("onboard", "--org-name", "my-workspace")

        assert result.exit_code == 1
        assert "your organizations could not be listed: Internal error" in result.output
        assert "invitation" not in result.output
        assert "org" not in stored(config_file)

    def test_no_organization_found_says_to_run_it_again(self, api_server, config_file):
        api_server.route("GET", ORGS, org_list())
        api_server.route("POST", ONBOARDING, (200, {}))

        result = invoke("onboard", "--org-name", "my-workspace", output="json")

        assert result.exit_code == 1
        error = jsonlib.loads(result.stdout)["error"]
        assert error["reason"] == "outcome_unknown"
        assert "Check first with pipecat cloud organizations list" in error["error"]
        assert "run the same command again" in error["error"]
        assert error["retry_command"] == "pipecat cloud auth onboard --org-name my-workspace"
        assert "invitation" not in error["error"]


class TestARefusalWithAnEmptyBody:
    """A refusal whose body says nothing is reported as the API's error, never
    raised out of the command as a traceback."""

    def test_the_onboarding_request_is_reported_and_not_raised(self, api_server, config_file):
        api_server.route("GET", ORGS, org_list())
        api_server.route("POST", ONBOARDING, (409, {}))

        result = invoke("onboard", "--org-name", "my-workspace", output="json")

        assert isinstance(result.exception, SystemExit), result.exception
        assert result.exit_code == 1
        assert jsonlib.loads(result.stdout) == {"error": {"error": "Conflict", "code": "409"}}
        assert "org" not in stored(config_file)

    def test_billing_status_is_unknown_after_the_organization_is_stored(
        self, api_server, config_file
    ):
        api_server.route("GET", ORGS, org_list())
        api_server.route("POST", ONBOARDING, (200, created("my-workspace")))
        api_server.route("GET", billing_path("my-workspace"), (404, {}))

        result = invoke("onboard", "--org-name", "my-workspace", output="json")

        assert result.exit_code == 0, result.output
        payload = jsonlib.loads(result.stdout)
        assert payload["outcome"] == "created"
        assert payload["billing"] is None
        assert payload["billing_url"] == "https://pipecat.daily.co/my-workspace/settings/billing"
        assert stored(config_file)["org"] == "my-workspace"


class TestAnExplicitTokenDoesNotStoreItsOrganization:
    """With PIPECAT_TOKEN set, onboarding runs as that token's account, which
    can be another account than the credentials file's. Its organization is not
    stored in the file: a later command without the variable would send the
    file's token for it, and the API would refuse it."""

    def _env_token(self, config_file, monkeypatch, file_text='token = "file-token"\n'):
        write_config(config_file, file_text, monkeypatch)
        monkeypatch.setenv("PIPECAT_TOKEN", "env-token")
        monkeypatch.setattr(API, "token", "env-token")

    def test_a_created_organization_is_not_stored(self, api_server, config_file, monkeypatch):
        self._env_token(config_file, monkeypatch)
        api_server.route("GET", ORGS, org_list())
        api_server.route("POST", ONBOARDING, (200, created("my-workspace", "Mine")))
        api_server.route("GET", billing_path("my-workspace"), (200, READY))

        result = invoke("onboard", "--org-name", "my-workspace")

        assert result.exit_code == 0, result.output
        assert "org" not in stored(config_file)
        assert stored(config_file)["token"] == "file-token"
        assert "Created organization Mine (my-workspace)" in result.output
        assert "It is now your active organization" not in result.output
        assert "not saved as your active organization" in result.output
        assert "PIPECAT_ORG=my-workspace" in result.output

    def test_the_files_own_organization_is_left_alone(self, api_server, config_file, monkeypatch):
        self._env_token(config_file, monkeypatch, 'token = "file-token"\norg = "file-org"\n')
        api_server.route("GET", ORGS, org_list())
        api_server.route("POST", ONBOARDING, (200, joined("acme", "Acme")))
        api_server.route("GET", billing_path("acme"), (200, READY))

        result = invoke("onboard")

        assert result.exit_code == 0, result.output
        assert stored(config_file)["org"] == "file-org"
        assert "Joined organization Acme (acme)" in result.output
        assert "PIPECAT_ORG=acme" in result.output

    def test_with_several_organizations_it_says_to_set_pipecat_org(
        self, api_server, config_file, monkeypatch
    ):
        self._env_token(config_file, monkeypatch)
        api_server.route("GET", ORGS, org_list(("acme", "Acme"), ("beta", "Beta")))

        result = invoke("onboard")

        assert result.exit_code == 1
        assert "org" not in stored(config_file)
        assert "set PIPECAT_ORG" in result.output
        assert "organizations select" not in result.output

    def test_json_says_it_was_not_set(self, api_server, config_file, monkeypatch):
        self._env_token(config_file, monkeypatch)
        api_server.route("GET", ORGS, org_list())
        api_server.route("POST", ONBOARDING, (200, created("my-workspace")))
        api_server.route("GET", billing_path("my-workspace"), (200, READY))

        result = invoke("onboard", "--org-name", "my-workspace", output="json")

        assert result.exit_code == 0, result.output
        payload = jsonlib.loads(result.stdout)
        assert payload["organization"]["name"] == "my-workspace"
        assert payload["active_organization_set"] is False
        assert "PIPECAT_ORG=my-workspace" in result.stderr
        assert "org" not in stored(config_file)

    def test_an_unrecognized_answer_is_not_stored(self, api_server, config_file, monkeypatch):
        self._env_token(config_file, monkeypatch)
        api_server.route("GET", ORGS, org_list(), org_list(("my-workspace", "Mine")))
        api_server.route("POST", ONBOARDING, (200, {}))
        api_server.route("GET", billing_path("my-workspace"), (200, READY))

        result = invoke("onboard", "--org-name", "my-workspace")

        assert result.exit_code == 0, result.output
        assert "org" not in stored(config_file)
        assert "PIPECAT_ORG=my-workspace" in result.output

    def test_a_rerun_does_not_store_the_only_organization(
        self, api_server, config_file, monkeypatch
    ):
        self._env_token(config_file, monkeypatch)
        api_server.route("GET", ORGS, org_list(("acme", "Acme")))

        result = invoke("onboard", output="json")

        assert result.exit_code == 1
        assert "org" not in stored(config_file)
        error = jsonlib.loads(result.stdout)["error"]
        assert error["reason"] == "has_organization"
        assert error["active_organization_set"] is False
        assert "PIPECAT_ORG=acme" in error["error"]

    def test_a_lost_answer_does_not_promise_to_store_the_organization(
        self, api_server, config_file, monkeypatch
    ):
        self._env_token(config_file, monkeypatch)
        api_server.route("GET", ORGS, org_list())
        api_server.route("POST", ONBOARDING, (502, {"message": "Gateway"}))

        result = invoke("onboard", "--org-name", "my-workspace")

        assert result.exit_code == 1
        assert "may or may not" in result.output
        assert "active one" not in result.output
        assert "set PIPECAT_ORG to choose it" in result.output
        assert "organizations select" not in result.output
        assert "run the same command again" in result.output

    def test_an_unreadable_answer_does_not_promise_to_store_the_organization(
        self, api_server, config_file, monkeypatch
    ):
        self._env_token(config_file, monkeypatch)
        api_server.route("GET", ORGS, org_list(), (500, {"error": "Internal error"}))
        api_server.route("POST", ONBOARDING, (200, {}))

        result = invoke("onboard", "--org-name", "my-workspace", output="json")

        assert result.exit_code == 1
        error = jsonlib.loads(result.stdout)["error"]
        assert error["reason"] == "outcome_unknown"
        assert "active one" not in error["error"]
        assert "set PIPECAT_ORG to choose it" in error["error"]
        assert "organizations select" not in error["error"]

    def test_a_rerun_names_the_only_organization_over_the_files_own(
        self, api_server, config_file, monkeypatch
    ):
        # The file's organization belongs to the file's sign-in, not the token's
        # account: the rerun says how to select the account's only one, and
        # leaves the file alone.
        self._env_token(config_file, monkeypatch, 'token = "file-token"\norg = "file-org"\n')
        api_server.route("GET", ORGS, org_list(("acme", "Acme")))

        result = invoke("onboard")

        assert result.exit_code == 1
        assert stored(config_file)["org"] == "file-org"
        assert "PIPECAT_ORG=acme" in result.output

    def test_the_stored_token_given_as_the_variable_is_the_stored_sign_in(
        self, api_server, config_file, monkeypatch
    ):
        self._env_token(config_file, monkeypatch, 'token = "env-token"\n')
        api_server.route("GET", ORGS, org_list())
        api_server.route("POST", ONBOARDING, (200, created("my-workspace")))
        api_server.route("GET", billing_path("my-workspace"), (200, READY))

        result = invoke("onboard", "--org-name", "my-workspace")

        assert result.exit_code == 0, result.output
        assert stored(config_file)["org"] == "my-workspace"
        assert "It is now your active organization" in result.output

    def test_login_stores_the_organization_it_sets_up(self, api_server, config_file, monkeypatch):
        # Login stores its own sign-in first, so the organization belongs to it
        # whatever PIPECAT_TOKEN holds.
        self._env_token(config_file, monkeypatch)
        api_server.route("GET", ORGS, org_list())
        api_server.route("POST", ONBOARDING, (200, created("my-workspace", "Mine")))
        api_server.route("GET", billing_path("my-workspace"), (200, READY))

        tty, prompts = interactive(["my-workspace", "Mine"])
        with sign_in(), tty, prompts:
            result = invoke("login")

        assert result.exit_code == 0, result.output
        saved = stored(config_file)
        assert saved["token"] == "new-token"
        assert saved["org"] == "my-workspace"


class TestAnExplicitOnboardingOutcome:
    """The answer's `outcome` says whether an organization was created or the
    account joined invited ones. It wins over the answer's shape; a value this
    client does not know says neither, and an answer without it is read by shape."""

    @pytest.mark.parametrize(
        "answer, expected",
        [
            ({**created("acme"), "outcome": "created"}, "created"),
            ({**joined("acme", "Acme"), "outcome": "created"}, "created"),
            ({"outcome": "created"}, "created"),
            ({**joined("acme", "Acme"), "outcome": "joined"}, "joined"),
            ({**created("acme"), "outcome": "joined"}, "joined"),
            ({"outcome": "joined"}, "joined"),
        ],
    )
    def test_an_explicit_outcome_wins(self, answer, expected):
        assert onboarding_utils.onboarding_answer_outcome(answer) == expected

    @pytest.mark.parametrize(
        "answer, expected",
        [
            ({**created("acme"), "outcome": "merged"}, None),
            ({**joined("acme", "Acme"), "outcome": "merged"}, None),
            ({**created("acme"), "outcome": ["joined"]}, None),
            ({**created("acme"), "outcome": "Joined"}, None),
            ({"user": {"id": "u1"}, "outcome": "merged"}, None),
        ],
    )
    def test_an_unrecognized_outcome_says_neither(self, answer, expected):
        assert onboarding_utils.onboarding_answer_outcome(answer) == expected

    def test_a_null_outcome_is_read_by_shape(self):
        answer = {**joined("acme", "Acme"), "outcome": None}
        assert onboarding_utils.onboarding_answer_outcome(answer) == "joined"

    def test_an_unrecognized_outcome_redeems_no_trial_code(self, api_server, config_file):
        api_server.route("GET", ORGS, org_list(), org_list(("acme", "Acme")))
        api_server.route(
            "POST", ONBOARDING, (200, {**created("acme", "Acme"), "outcome": "existing"})
        )
        api_server.route("GET", billing_path("acme"), (200, READY))

        result = invoke("onboard", "--org-name", "acme", "--trial-code", "TRIAL-1")

        assert result.exit_code == 0, result.output
        assert "Created" not in result.output
        assert api_server.sent("POST", redeem_path("acme")) == []

    @pytest.mark.parametrize(
        "answer, expected",
        [
            (created("acme"), "created"),
            (joined("acme", "Acme"), "joined"),
            ({}, None),
            ("ok", None),
        ],
    )
    def test_an_absent_outcome_falls_back_to_the_shape(self, answer, expected):
        assert onboarding_utils.onboarding_answer_outcome(answer) == expected

    def test_joined_on_a_created_shape_redeems_no_trial_code(self, api_server, config_file):
        api_server.route("GET", ORGS, org_list(), org_list(("acme", "Acme")))
        api_server.route(
            "POST", ONBOARDING, (200, {**created("acme", "Acme"), "outcome": "joined"})
        )
        api_server.route("GET", billing_path("acme"), (200, READY))

        result = invoke("onboard", "--org-name", "mine", "--trial-code", "TRIAL-1")

        assert result.exit_code == 0, result.output
        assert "Joined organization Acme (acme) through a pending invitation" in result.output
        assert "Created" not in result.output
        assert api_server.sent("POST", redeem_path("acme")) == []
        assert "joined an existing organization" in result.output
        assert stored(config_file)["org"] == "acme"

    def test_created_on_a_joined_shape_redeems_the_trial_code(self, api_server, config_file):
        api_server.route("GET", ORGS, org_list())
        api_server.route(
            "POST", ONBOARDING, (200, {**joined("my-workspace", "Mine"), "outcome": "created"})
        )
        api_server.route("POST", redeem_path("my-workspace"), (200, {"trialCodeApplied": True}))
        api_server.route("GET", billing_path("my-workspace"), (200, READY))

        result = invoke("onboard", "--org-name", "my-workspace", "--trial-code", "TRIAL-1")

        assert result.exit_code == 0, result.output
        assert "Created organization Mine (my-workspace)" in result.output
        assert len(api_server.sent("POST", redeem_path("my-workspace"))) == 1
        assert "Trial code applied" in result.output


class TestPipecatOrgNamingAnotherOrganization:
    """Commands use PIPECAT_ORG before the credentials file's active
    organization, so while it names another one, onboarding says so rather than
    calling the new organization active."""

    def test_the_new_organization_is_stored_and_the_override_named(
        self, api_server, config_file, monkeypatch
    ):
        monkeypatch.setenv("PIPECAT_ORG", "other-org")
        api_server.route("GET", ORGS, org_list())
        api_server.route("POST", ONBOARDING, (200, created("my-workspace", "Mine")))
        api_server.route("GET", billing_path("my-workspace"), (200, READY))

        result = invoke("onboard", "--org-name", "my-workspace")

        assert result.exit_code == 0, result.output
        assert stored(config_file)["org"] == "my-workspace"
        assert "It is now your active organization" not in result.output
        assert "PIPECAT_ORG is set to 'other-org'" in result.output
        assert "PIPECAT_ORG=my-workspace" in result.output

    def test_json_keeps_one_object_on_stdout(self, api_server, config_file, monkeypatch):
        monkeypatch.setenv("PIPECAT_ORG", "other-org")
        api_server.route("GET", ORGS, org_list())
        api_server.route("POST", ONBOARDING, (200, created("my-workspace", "Mine")))
        api_server.route("GET", billing_path("my-workspace"), (200, READY))

        result = invoke("onboard", "--org-name", "my-workspace", output="json")

        assert result.exit_code == 0, result.output
        payload = jsonlib.loads(result.stdout)
        assert payload["active_organization_set"] is True
        assert payload["pipecat_org_override"] == "other-org"
        assert "PIPECAT_ORG is set to 'other-org'" in result.stderr

    def test_naming_the_new_organization_is_no_override(self, api_server, config_file, monkeypatch):
        monkeypatch.setenv("PIPECAT_ORG", "my-workspace")
        api_server.route("GET", ORGS, org_list())
        api_server.route("POST", ONBOARDING, (200, created("my-workspace", "Mine")))
        api_server.route("GET", billing_path("my-workspace"), (200, READY))

        result = invoke("onboard", "--org-name", "my-workspace", output="json")

        assert result.exit_code == 0, result.output
        assert jsonlib.loads(result.stdout)["pipecat_org_override"] is None
        assert "PIPECAT_ORG is set" not in result.stderr

    def test_a_rerun_that_makes_the_only_organization_active_names_the_override(
        self, api_server, config_file, monkeypatch
    ):
        monkeypatch.setenv("PIPECAT_ORG", "other-org")
        api_server.route("GET", ORGS, org_list(("acme", "Acme")))

        result = invoke("onboard", output="json")

        assert result.exit_code == 1
        assert stored(config_file)["org"] == "acme"
        error = jsonlib.loads(result.stdout)["error"]
        assert error["active_organization_set"] is True
        assert error["pipecat_org_override"] == "other-org"
        assert "is now your active organization" not in error["error"]
        assert "PIPECAT_ORG is set to 'other-org'" in error["error"]

    def test_a_rerun_reports_the_organization_pipecat_org_names(
        self, api_server, config_file, monkeypatch
    ):
        # The file names none of the account's organizations; commands use the
        # one PIPECAT_ORG names, so that one is reported, not a choice to make.
        monkeypatch.setenv("PIPECAT_ORG", "acme")
        api_server.route("GET", ORGS, org_list(("acme", "Acme"), ("beta", "Beta")))

        result = invoke("onboard", "--trial-code", "TRIAL-1", output="json")

        assert result.exit_code == 1
        assert "org" not in stored(config_file)
        error = jsonlib.loads(result.stdout)["error"]
        assert error["active_organization"] == {"name": "acme", "verbose_name": "Acme"}
        assert error["active_organization_set"] is False
        assert error["pipecat_org_override"] is None
        assert error["billing_url"] == "https://pipecat.daily.co/acme/settings/billing"
        assert "organizations select" not in error["error"]

    def test_a_rerun_replaces_another_accounts_file_organization_whatever_pipecat_org_says(
        self, api_server, config_file, monkeypatch
    ):
        # The file is what the rerun may change, so it is the file's organization
        # that is checked against the account's, not PIPECAT_ORG's.
        write_config(config_file, 'token = "test-token"\norg = "beta"\n', monkeypatch)
        monkeypatch.setenv("PIPECAT_ORG", "acme")
        api_server.route("GET", ORGS, org_list(("acme", "Acme")))

        result = invoke("onboard")

        assert result.exit_code == 1
        assert stored(config_file)["org"] == "acme"
        assert "Acme (acme) is now your active organization" in result.output

    def test_an_unrecognized_answer_names_the_override(self, api_server, config_file, monkeypatch):
        monkeypatch.setenv("PIPECAT_ORG", "other-org")
        api_server.route("GET", ORGS, org_list(), org_list(("my-workspace", "Mine")))
        api_server.route("POST", ONBOARDING, (200, {}))
        api_server.route("GET", billing_path("my-workspace"), (200, READY))

        result = invoke("onboard", "--org-name", "my-workspace", output="json")

        assert result.exit_code == 0, result.output
        payload = jsonlib.loads(result.stdout)
        assert payload["outcome"] == "unknown"
        assert payload["pipecat_org_override"] == "other-org"
        assert stored(config_file)["org"] == "my-workspace"
        assert "PIPECAT_ORG is set to 'other-org'" in result.stderr


class TestASignInStoredWhileOnboarding:
    """The credentials file can take another sign-in while onboarding waits for
    answers. The organization set up belongs to the account onboarding started
    with, and is not stored beside the new sign-in."""

    OTHER_SIGN_IN = 'token = "other-token"\norg = "other-org"\n'

    def _answers_while_another_signs_in(self, config_file, answers: list[str]):
        pending = iter(answers)

        def answer(*_args, **_kwargs):
            config_file.write_text(self.OTHER_SIGN_IN)
            return next(pending)

        questionary = MagicMock()
        questionary.text.return_value.ask_async = AsyncMock(side_effect=answer)
        return (
            patch("pipecatcloud.cli.commands.auth.stdin_is_interactive", return_value=True),
            patch("pipecatcloud.cli.commands.auth.questionary", questionary),
        )

    def test_the_organization_is_not_stored_and_it_says_why(self, api_server, config_file):
        api_server.route("GET", ORGS, org_list())
        api_server.route("POST", ONBOARDING, (200, created("my-workspace", "Mine")))
        api_server.route("GET", billing_path("my-workspace"), (200, READY))

        tty, prompts = self._answers_while_another_signs_in(config_file, ["my-workspace", "Mine"])
        with tty, prompts:
            result = invoke("onboard")

        assert result.exit_code == 0, result.output
        assert config_file.read_text() == self.OTHER_SIGN_IN
        assert "Created organization Mine (my-workspace)" in result.output
        assert "the stored sign-in changed while this command ran" in result.output
        assert "PIPECAT_TOKEN" not in result.output

    def test_json_says_it_was_not_set(self, api_server, config_file, monkeypatch):
        api_server.route("GET", ORGS, org_list())
        api_server.route("POST", ONBOARDING, (200, created("my-workspace", "Mine")))
        api_server.route("GET", billing_path("my-workspace"), (200, READY))
        # Stored while the organization is set up: json mode asks nothing.
        set_up = API._onboarding

        async def onboarding(*args, **kwargs):
            answer = await set_up(*args, **kwargs)
            config_file.write_text(self.OTHER_SIGN_IN)
            return answer

        monkeypatch.setattr(API, "_onboarding", onboarding)

        result = invoke("onboard", "--org-name", "my-workspace", output="json")

        assert result.exit_code == 0, result.output
        payload = jsonlib.loads(result.stdout)
        assert (payload["active_organization_set"], payload["pipecat_org_override"]) == (
            False,
            None,
        )
        assert "the stored sign-in changed while this command ran" in result.stderr
        assert config_file.read_text() == self.OTHER_SIGN_IN
