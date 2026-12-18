"""Tests for the organizations commands.

Covers the column labels shared with the dashboard, the API-key create
flow's default-key messaging, and where `select` keeps its choice.
"""

import json
import sys
import tomllib
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from typer.testing import CliRunner

# Import from source, not installed package
sys.path.insert(0, str(Path(__file__).parent.parent / "src"))

import pipecatcloud.cli.config as cli_config
from pipecatcloud.api import _API
from pipecatcloud.cli.api import API
from pipecatcloud.cli.commands import organizations
from pipecatcloud.cli.entry_point import entrypoint_cli_typer

runner = CliRunner()

ORG_LIST_PAYLOAD = [
    {"name": "gradientbang", "verboseName": "Gradient Bang"},
    {"name": "test-org", "verboseName": "Default Workspace"},
]

KEY_CREATE_ARGS = ["organizations", "keys", "create", "--name", "Pipecat Key"]


class TestOrganizationColumnLabels:
    """`verboseName` is "Organization Name" and `name` is "Organization ID",
    matching the dashboard."""

    def test_rich_list_labels_both_columns(self):
        with patch("pipecatcloud.cli.commands.organizations.API") as mock_api:
            mock_api.organizations = AsyncMock(return_value=(ORG_LIST_PAYLOAD, None))
            result = runner.invoke(
                entrypoint_cli_typer, ["--output", "rich", "organizations", "list"]
            )
        assert result.exit_code == 0
        assert "Organization Name" in result.output
        assert "Organization ID" in result.output

    def test_rich_id_cell_holds_only_the_identifier(self):
        # conftest pins the active org to "test-org". The active marker must
        # not end up inside the cell users copy into --organization.
        with patch("pipecatcloud.cli.commands.organizations.API") as mock_api:
            mock_api.organizations = AsyncMock(return_value=(ORG_LIST_PAYLOAD, None))
            result = runner.invoke(
                entrypoint_cli_typer, ["--output", "rich", "organizations", "list"]
            )
        assert result.exit_code == 0
        assert "test-org (active)" not in result.output
        assert "active" in result.output

    def test_plain_list_labels_both_columns(self):
        with patch("pipecatcloud.cli.commands.organizations.API") as mock_api:
            mock_api.organizations = AsyncMock(return_value=(ORG_LIST_PAYLOAD, None))
            result = runner.invoke(
                entrypoint_cli_typer, ["--output", "plain", "organizations", "list"]
            )
        assert result.exit_code == 0
        assert "Organization Name\tOrganization ID\tActive" in result.output

    def test_json_list_keeps_server_field_names(self):
        import json

        with patch("pipecatcloud.cli.commands.organizations.API") as mock_api:
            mock_api.organizations = AsyncMock(return_value=(ORG_LIST_PAYLOAD, None))
            result = runner.invoke(
                entrypoint_cli_typer, ["--output", "json", "organizations", "list"]
            )
        assert result.exit_code == 0
        assert json.loads(result.stdout) == {"organizations": ORG_LIST_PAYLOAD}


class TestApiKeyCreateDefaultMessaging:
    """The success panel's subtitle must agree with whether the key was
    actually stored as the local default."""

    def _create(self, extra_args=()):
        with (
            patch("pipecatcloud.cli.commands.organizations.API") as mock_api,
            patch("pipecatcloud.cli.commands.organizations.update_user_config") as mock_update,
        ):
            mock_api.api_key_create = AsyncMock(return_value=({"key": "pk_abc123"}, None))
            result = runner.invoke(
                entrypoint_cli_typer, ["--output", "rich", *KEY_CREATE_ARGS, *extra_args]
            )
        return result, mock_update

    def test_declined_default_is_not_reported_as_active(self):
        # Without --default and with a non-interactive stdin the key is not
        # stored, so the panel must not claim otherwise.
        result, mock_update = self._create()
        assert result.exit_code == 0
        assert "Bypassing using key as default" in result.output
        assert "Using as default in local config" not in result.output
        mock_update.assert_not_called()

    def test_default_flag_is_reported_as_active(self):
        result, mock_update = self._create(["--default"])
        assert result.exit_code == 0
        assert "Using as default in local config" in result.output
        mock_update.assert_called_once()


class TestAccountWithNoOrganization:
    """An account that belongs to no organization is an answer, not a failed
    request. `_organizations` used to signal it with a bare `raise`, which the
    API wrapper swallowed into (None, None); the wrapper no longer swallows, so
    the empty list is returned."""

    @pytest.mark.asyncio
    async def test_an_empty_answer_is_an_empty_list(self):
        api = _API(token="test-token", is_cli=True)
        with patch.object(api, "_base_request", new=AsyncMock(return_value={"organizations": []})):
            orgs, error = await api.organizations()

        assert (orgs, error) == ([], None)

    def test_the_command_says_there_are_none(self):
        api = _API(token="test-token", is_cli=True)
        with patch.object(api, "_base_request", new=AsyncMock(return_value={"organizations": []})):
            with patch("pipecatcloud.cli.commands.organizations.API", api):
                result = runner.invoke(
                    entrypoint_cli_typer, ["--output", "plain", "organizations", "list"]
                )

        assert result.exit_code == 1
        assert "no organization yet" in result.output
        assert "auth onboard" in result.output


SELECT_ARGS = ["organizations", "select", "--organization", "gradientbang"]


@pytest.fixture
def config_file(tmp_path, monkeypatch):
    """A credentials file of the test's own, signed in to its own account, so
    what `select` stores can be read back."""
    path = tmp_path / "pipecatcloud.toml"
    path.write_text('token = "file-token"\norg = "file-org"\n')
    path.chmod(0o600)
    monkeypatch.setattr(cli_config, "user_config_path", str(path))
    monkeypatch.setattr(cli_config, "user_config", cli_config._read_user_config())
    # The client that decides whether the token is the stored sign-in is the
    # CLI's own; only the command's organization list is answered here.
    monkeypatch.setattr(API, "token", "file-token")
    listing = MagicMock()
    listing.organizations = AsyncMock(return_value=(ORG_LIST_PAYLOAD, None))
    monkeypatch.setattr(organizations, "API", listing)
    monkeypatch.delenv("PIPECAT_ORG", raising=False)
    monkeypatch.delenv("PIPECAT_TOKEN", raising=False)
    return path


def explicit_token(monkeypatch, token: str = "env-token") -> None:
    """PIPECAT_TOKEN set, as the CLI reads it when it starts."""
    monkeypatch.setenv("PIPECAT_TOKEN", token)
    monkeypatch.setattr(API, "token", token)


def stored(path: Path) -> dict:
    return tomllib.loads(path.read_text())


def picker(answer):
    """A terminal whose user picks `answer` from the organizations offered."""
    questionary = MagicMock()
    questionary.select.return_value.ask_async = AsyncMock(return_value=answer)
    return (
        patch("pipecatcloud._utils.console_utils.stdin_is_interactive", return_value=True),
        patch("pipecatcloud.cli.commands.organizations.questionary", questionary),
    )


class TestSelectWithTheStoredSignIn:
    def test_the_choice_is_stored(self, config_file):
        result = runner.invoke(entrypoint_cli_typer, ["--output", "plain", *SELECT_ARGS])

        assert result.exit_code == 0, result.output
        assert stored(config_file)["org"] == "gradientbang"
        assert "Current organization set to Gradient Bang (gradientbang)" in result.output
        assert "PIPECAT_ORG" not in result.output

    def test_json(self, config_file):
        result = runner.invoke(entrypoint_cli_typer, ["--output", "json", *SELECT_ARGS])

        assert result.exit_code == 0, result.output
        assert json.loads(result.stdout) == {
            "organization": {"name": "gradientbang", "verbose_name": "Gradient Bang"},
            "active_organization_set": True,
        }
        assert stored(config_file)["org"] == "gradientbang"

    def test_the_stored_token_given_as_the_variable_is_the_stored_sign_in(
        self, config_file, monkeypatch
    ):
        explicit_token(monkeypatch, "file-token")

        result = runner.invoke(entrypoint_cli_typer, ["--output", "plain", *SELECT_ARGS])

        assert result.exit_code == 0, result.output
        assert stored(config_file)["org"] == "gradientbang"


class TestSelectWithAnExplicitToken:
    """With PIPECAT_TOKEN set, the organizations offered are that token's
    account's, which can be another account than the credentials file's sign-in.
    The choice is not stored there: a later command without the variable would
    send the file's token for it, and the API would refuse it."""

    def test_a_named_organization_is_not_stored(self, config_file, monkeypatch):
        explicit_token(monkeypatch)

        result = runner.invoke(entrypoint_cli_typer, ["--output", "plain", *SELECT_ARGS])

        assert result.exit_code == 0, result.output
        assert stored(config_file) == {"token": "file-token", "org": "file-org"}
        assert "was not saved as your active organization" in result.output
        assert "export PIPECAT_ORG=gradientbang" in result.output.splitlines()[-1]
        assert "Current organization set to" not in result.output

    def test_a_picked_organization_is_not_stored(self, config_file, monkeypatch):
        explicit_token(monkeypatch)
        tty, prompt = picker(("gradientbang", "Gradient Bang"))

        with tty, prompt:
            result = runner.invoke(
                entrypoint_cli_typer, ["--output", "plain", "organizations", "select"]
            )

        assert result.exit_code == 0, result.output
        assert stored(config_file)["org"] == "file-org"
        assert "export PIPECAT_ORG=gradientbang" in result.output

    def test_json_says_it_was_not_set(self, config_file, monkeypatch):
        explicit_token(monkeypatch)

        result = runner.invoke(entrypoint_cli_typer, ["--output", "json", *SELECT_ARGS])

        assert result.exit_code == 0, result.output
        assert json.loads(result.stdout) == {
            "organization": {"name": "gradientbang", "verbose_name": "Gradient Bang"},
            "active_organization_set": False,
        }
        assert "export PIPECAT_ORG=gradientbang" in result.stderr
        assert stored(config_file)["org"] == "file-org"

    def test_an_unknown_organization_is_still_refused(self, config_file, monkeypatch):
        explicit_token(monkeypatch)

        result = runner.invoke(
            entrypoint_cli_typer,
            ["--output", "plain", "organizations", "select", "--organization", "nope"],
        )

        assert result.exit_code == 1
        assert "No organization with ID 'nope'" in result.output
        assert stored(config_file)["org"] == "file-org"


class TestTheLineThatSetsAVariable:
    def test_a_posix_shell(self, monkeypatch):
        monkeypatch.setattr(sys, "platform", "darwin")

        assert organizations._set_variable_line("PIPECAT_ORG", "acme") == (
            "export PIPECAT_ORG=acme"
        )

    def test_powershell_on_windows(self, monkeypatch):
        monkeypatch.setattr(sys, "platform", "win32")

        assert organizations._set_variable_line("PIPECAT_ORG", "acme") == (
            '$env:PIPECAT_ORG = "acme"'
        )
