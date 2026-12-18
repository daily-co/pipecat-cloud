"""Tests for the organizations commands.

Covers the column labels shared with the dashboard, the API-key create
flow's default-key messaging, and where `select` keeps its choice.
"""

import json
import sys
import tomllib
from pathlib import Path
from typing import cast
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
            # The default key is stored through the helper that checks the sign-in.
            patch("pipecatcloud.cli.commands.auth.update_user_config") as mock_update,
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
    # Set, then removed, so that PIPECAT_ORG is removed again at the end whatever
    # the test leaves in it: `requires_login` writes the organization it looks up there.
    monkeypatch.setenv("PIPECAT_ORG", "")
    monkeypatch.delenv("PIPECAT_ORG")
    monkeypatch.delenv("PIPECAT_TOKEN", raising=False)
    monkeypatch.delenv("PIPECAT_DEFAULT_PUBLIC_KEY", raising=False)
    return path


def write_config(path: Path, text: str, monkeypatch) -> None:
    """Replace the credentials file, and what the CLI has read of it."""
    path.write_text(text)
    monkeypatch.setattr(cli_config, "user_config", cli_config._read_user_config())


def client() -> MagicMock:
    """The client the organizations commands call, answered by the test (see
    `config_file`)."""
    return cast(MagicMock, organizations.API)


def explicit_token(monkeypatch, token: str = "env-token") -> None:
    """PIPECAT_TOKEN set, as the CLI reads it when it starts."""
    monkeypatch.setenv("PIPECAT_TOKEN", token)
    monkeypatch.setattr(API, "token", token)


def stored(path: Path) -> dict:
    return tomllib.loads(path.read_text())


def picker(answer, confirm: bool = True, meanwhile=None):
    """A terminal whose user picks `answer` from what is offered, and answers
    `confirm` to a question. `meanwhile` runs while the user picks."""

    def pick(*_args, **_kwargs):
        if meanwhile:
            meanwhile()
        return answer

    questionary = MagicMock()
    questionary.select.return_value.ask_async = AsyncMock(side_effect=pick)
    questionary.confirm.return_value.ask_async = AsyncMock(return_value=confirm)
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
            "pipecat_org_override": None,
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

    @pytest.fixture(autouse=True)
    def _posix_shell(self, monkeypatch):
        # These check the POSIX line; the PowerShell one has its own test.
        monkeypatch.setattr(organizations, "_on_windows", lambda: False)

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

    def test_not_saving_is_not_reported_as_a_success(self, config_file, monkeypatch):
        explicit_token(monkeypatch)

        result = runner.invoke(entrypoint_cli_typer, ["--output", "plain", *SELECT_ARGS])

        assert result.exit_code == 0, result.output
        assert "was not saved as your active organization" in result.output
        assert "Success" not in result.output

    def test_json_says_it_was_not_set(self, config_file, monkeypatch):
        explicit_token(monkeypatch)

        result = runner.invoke(entrypoint_cli_typer, ["--output", "json", *SELECT_ARGS])

        assert result.exit_code == 0, result.output
        assert json.loads(result.stdout) == {
            "organization": {"name": "gradientbang", "verbose_name": "Gradient Bang"},
            "active_organization_set": False,
            "pipecat_org_override": None,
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


class TestSelectWithPipecatOrgSet:
    """With PIPECAT_ORG set alone, the choice is saved for the stored sign-in, but
    commands in this shell use PIPECAT_ORG's organization while it is set."""

    def test_says_commands_use_pipecat_org(self, config_file, monkeypatch):
        monkeypatch.setenv("PIPECAT_ORG", "file-org")

        result = runner.invoke(entrypoint_cli_typer, ["--output", "plain", *SELECT_ARGS])

        assert result.exit_code == 0, result.output
        assert stored(config_file)["org"] == "gradientbang"
        assert (
            "Gradient Bang (gradientbang) was saved as your active organization, but "
            "PIPECAT_ORG is set to 'file-org'"
        ) in result.output
        assert "Current organization set to" not in result.output

    def test_json(self, config_file, monkeypatch):
        monkeypatch.setenv("PIPECAT_ORG", "file-org")

        result = runner.invoke(entrypoint_cli_typer, ["--output", "json", *SELECT_ARGS])

        assert result.exit_code == 0, result.output
        payload = json.loads(result.stdout)
        assert (payload["active_organization_set"], payload["pipecat_org_override"]) == (
            True,
            "file-org",
        )
        assert "PIPECAT_ORG is set to 'file-org'" in result.stderr

    def test_pipecat_org_naming_the_choice_says_nothing_more(self, config_file, monkeypatch):
        monkeypatch.setenv("PIPECAT_ORG", "gradientbang")

        result = runner.invoke(entrypoint_cli_typer, ["--output", "plain", *SELECT_ARGS])

        assert result.exit_code == 0, result.output
        assert "Current organization set to Gradient Bang (gradientbang)" in result.output
        assert "PIPECAT_ORG" not in result.output

    def test_without_an_active_organization_none_is_looked_up_or_reported(
        self, config_file, monkeypatch
    ):
        # Looking one up would put it in PIPECAT_ORG for this process, where it
        # would read as the user's own.
        write_config(config_file, 'token = "file-token"\n', monkeypatch)
        lookup = AsyncMock(return_value="test-org")
        monkeypatch.setattr("pipecatcloud._utils.auth_utils._resolve_default_org", lookup)

        result = runner.invoke(entrypoint_cli_typer, ["--output", "plain", *SELECT_ARGS])

        assert result.exit_code == 0, result.output
        lookup.assert_not_awaited()
        assert stored(config_file)["org"] == "gradientbang"
        assert "PIPECAT_ORG" not in result.output

    def test_an_account_without_organizations_says_so(self, config_file):
        client().organizations = AsyncMock(return_value=([], None))

        result = runner.invoke(entrypoint_cli_typer, ["--output", "plain", *SELECT_ARGS])

        assert result.exit_code == 1
        assert "no organization yet" in result.output
        assert stored(config_file)["org"] == "file-org"


TOKEN_ORG_KEY = {
    "id": "k1",
    "key": "pk_tok",
    "metadata": {"name": "Tok Key"},
    "revoked": False,
    "createdAt": "2026-12-18T00:00:00Z",
}


def keys_args(command: str, output: str = "plain") -> list[str]:
    return ["--output", output, "organizations", "keys", command, "--organization", "tok-org"]


class TestDefaultKeyWithAnExplicitToken:
    """With PIPECAT_TOKEN set, `--organization` can be an organization of another
    account than the credentials file's sign-in. A default key is not stored
    there, which would make that organization the file's active one: the
    commands say how to set PIPECAT_DEFAULT_PUBLIC_KEY, read ahead of the file."""

    @pytest.fixture(autouse=True)
    def _posix_shell(self, monkeypatch):
        # These check the POSIX line; the PowerShell one has its own test.
        monkeypatch.setattr(organizations, "_on_windows", lambda: False)

    @pytest.fixture(autouse=True)
    def _env_token(self, config_file, monkeypatch):
        explicit_token(monkeypatch)
        client().api_keys = AsyncMock(return_value=({"public": [TOKEN_ORG_KEY]}, None))
        client().api_key_create = AsyncMock(return_value=({"key": "pk_new"}, None))
        client().api_key_revoke = AsyncMock(return_value=({}, None))

    def test_use_stores_nothing_and_shows_the_line_to_set(self, config_file):
        tty, prompt = picker(("pk_tok", "Tok Key"))

        with tty, prompt:
            result = runner.invoke(entrypoint_cli_typer, keys_args("use"))

        assert result.exit_code == 0, result.output
        assert stored(config_file) == {"token": "file-token", "org": "file-org"}
        assert "API key 'Tok Key' was not saved as your default" in result.output
        assert result.output.rstrip().endswith("export PIPECAT_DEFAULT_PUBLIC_KEY=pk_tok")

    def test_use_is_not_reported_as_a_success(self, config_file):
        tty, prompt = picker(("pk_tok", "Tok Key"))

        with tty, prompt:
            result = runner.invoke(entrypoint_cli_typer, keys_args("use"))

        assert result.exit_code == 0, result.output
        assert "Success" not in result.output

    def test_the_keys_organization_is_set_beside_it(self, config_file):
        # A session started with the key runs in the key's organization; other
        # commands would use another one without PIPECAT_ORG.
        tty, prompt = picker(("pk_tok", "Tok Key"))

        with tty, prompt:
            result = runner.invoke(entrypoint_cli_typer, keys_args("use"))

        assert result.exit_code == 0, result.output
        assert result.output.splitlines()[-2:] == [
            "  export PIPECAT_ORG=tok-org",
            "  export PIPECAT_DEFAULT_PUBLIC_KEY=pk_tok",
        ]

    def test_pipecat_org_naming_another_organization_is_set_to_the_keys(
        self, config_file, monkeypatch
    ):
        monkeypatch.setenv("PIPECAT_ORG", "other-org")

        result = runner.invoke(
            entrypoint_cli_typer, [*keys_args("create"), "--name", "New", "--default"]
        )

        assert result.exit_code == 0, result.output
        assert "export PIPECAT_ORG=tok-org" in result.output
        assert result.output.rstrip().endswith("export PIPECAT_DEFAULT_PUBLIC_KEY=pk_new")

    def test_pipecat_org_naming_the_keys_organization_needs_no_line(self, config_file, monkeypatch):
        monkeypatch.setenv("PIPECAT_ORG", "tok-org")
        tty, prompt = picker(("pk_tok", "Tok Key"))

        with tty, prompt:
            result = runner.invoke(entrypoint_cli_typer, keys_args("use"))

        assert result.exit_code == 0, result.output
        assert "export PIPECAT_ORG" not in result.output
        assert result.output.rstrip().endswith("export PIPECAT_DEFAULT_PUBLIC_KEY=pk_tok")

    def test_create_with_default_stores_nothing_and_shows_the_line_to_set(self, config_file):
        result = runner.invoke(
            entrypoint_cli_typer, [*keys_args("create"), "--name", "New", "--default"]
        )

        assert result.exit_code == 0, result.output
        assert stored(config_file) == {"token": "file-token", "org": "file-org"}
        assert "export PIPECAT_DEFAULT_PUBLIC_KEY=pk_new" in result.output
        assert "Using as default in local config" not in result.output

    def test_create_json_says_the_default_was_not_set_and_the_words_go_to_stderr(self, config_file):
        result = runner.invoke(
            entrypoint_cli_typer,
            [*keys_args("create", output="json"), "--name", "New", "--default"],
        )

        assert result.exit_code == 0, result.output
        assert json.loads(result.stdout) == {"key": "pk_new", "default_key_set": False}
        assert "export PIPECAT_DEFAULT_PUBLIC_KEY=pk_new" in result.stderr
        assert stored(config_file)["org"] == "file-org"

    def test_revoking_the_default_in_the_variable_stores_nothing_and_says_to_unset_it(
        self, config_file, monkeypatch
    ):
        monkeypatch.setenv("PIPECAT_DEFAULT_PUBLIC_KEY", "pk_tok")
        tty, prompt = picker(("k1", "pk_tok"))

        with tty, prompt:
            result = runner.invoke(entrypoint_cli_typer, keys_args("revoke"))

        assert result.exit_code == 0, result.output
        client().api_key_revoke.assert_awaited_once_with("k1", "tok-org")
        assert stored(config_file) == {"token": "file-token", "org": "file-org"}
        assert "PIPECAT_DEFAULT_PUBLIC_KEY still holds the revoked key" in result.output


class TestDefaultKeyWithTheStoredSignIn:
    @pytest.fixture(autouse=True)
    def _keys(self, config_file):
        client().api_keys = AsyncMock(return_value=({"public": [TOKEN_ORG_KEY]}, None))
        client().api_key_create = AsyncMock(return_value=({"key": "pk_new"}, None))
        client().api_key_revoke = AsyncMock(return_value=({}, None))

    def test_create_json_says_the_default_was_set(self, config_file):
        result = runner.invoke(
            entrypoint_cli_typer,
            [*keys_args("create", output="json"), "--name", "New", "--default"],
        )

        assert result.exit_code == 0, result.output
        assert json.loads(result.stdout) == {"key": "pk_new", "default_key_set": True}
        assert stored(config_file)["tok-org"]["default_public_key"] == "pk_new"

    def test_create_json_without_default_says_it_was_not_set(self, config_file):
        result = runner.invoke(
            entrypoint_cli_typer, [*keys_args("create", output="json"), "--name", "New"]
        )

        assert result.exit_code == 0, result.output
        assert json.loads(result.stdout) == {"key": "pk_new", "default_key_set": False}

    def _active_organizations_default(self, config_file, monkeypatch) -> None:
        write_config(
            config_file,
            'token = "file-token"\norg = "tok-org"\n\n'
            '[tok-org]\ndefault_public_key = "pk_tok"\ndefault_public_key_name = "Tok Key"\n',
            monkeypatch,
        )

    def test_revoking_the_active_organizations_default_clears_it(self, config_file, monkeypatch):
        # No variable set: the common path.
        self._active_organizations_default(config_file, monkeypatch)
        tty, prompt = picker(("k1", "pk_tok"))

        with tty, prompt:
            result = runner.invoke(entrypoint_cli_typer, keys_args("revoke"))

        assert result.exit_code == 0, result.output
        client().api_key_revoke.assert_awaited_once_with("k1", "tok-org")
        saved = stored(config_file)
        assert saved["org"] == "tok-org"
        assert saved["tok-org"] == {}
        assert "PIPECAT_DEFAULT_PUBLIC_KEY" not in result.output

    def test_answering_no_for_the_default_revokes_nothing(self, config_file, monkeypatch):
        self._active_organizations_default(config_file, monkeypatch)
        before = config_file.read_text()
        tty, prompt = picker(("k1", "pk_tok"), confirm=False)

        with tty, prompt:
            result = runner.invoke(entrypoint_cli_typer, keys_args("revoke"))

        assert result.exit_code == 1
        client().api_key_revoke.assert_not_awaited()
        assert config_file.read_text() == before
        assert "Cancelled" in result.output

    def test_use_stores_the_key_as_before(self, config_file):
        tty, prompt = picker(("pk_tok", "Tok Key"))

        with tty, prompt:
            result = runner.invoke(entrypoint_cli_typer, keys_args("use"))

        assert result.exit_code == 0, result.output
        saved = stored(config_file)
        assert saved["org"] == "tok-org"
        assert saved["tok-org"] == {
            "default_public_key": "pk_tok",
            "default_public_key_name": "Tok Key",
        }
        assert "set as default" in result.output

    def test_revoking_the_default_clears_it_and_leaves_the_active_organization(
        self, config_file, monkeypatch
    ):
        # PIPECAT_ORG names the organization whose key is revoked; the file's
        # active organization stays its own.
        write_config(
            config_file,
            'token = "file-token"\norg = "file-org"\n\n'
            '[tok-org]\ndefault_public_key = "pk_tok"\ndefault_public_key_name = "Tok Key"\n',
            monkeypatch,
        )
        monkeypatch.setenv("PIPECAT_ORG", "tok-org")
        tty, prompt = picker(("k1", "pk_tok"))

        with tty, prompt:
            result = runner.invoke(entrypoint_cli_typer, keys_args("revoke"))

        assert result.exit_code == 0, result.output
        saved = stored(config_file)
        assert saved["org"] == "file-org"
        assert "default_public_key" not in saved["tok-org"]


class TestTheDefaultKeyIsTheOrganizationsInUse:
    """A default key is kept in its organization's section of the credentials
    file, and read for the organization commands use: PIPECAT_ORG's, else the
    file's active one."""

    @pytest.fixture(autouse=True)
    def _two_sections(self, config_file, monkeypatch):
        write_config(
            config_file,
            'token = "file-token"\norg = "file-org"\n\n'
            '[file-org]\ndefault_public_key = "pk_file"\n\n'
            '[tok-org]\ndefault_public_key = "pk_tok"\n',
            monkeypatch,
        )

    def test_the_active_organizations_key(self):
        assert cli_config.config.get("default_public_key") == "pk_file"

    def test_pipecat_orgs_key(self, monkeypatch):
        monkeypatch.setenv("PIPECAT_ORG", "tok-org")

        assert cli_config.config.get("default_public_key") == "pk_tok"

    def test_none_for_an_organization_without_one(self, monkeypatch):
        monkeypatch.setenv("PIPECAT_ORG", "acme")

        assert cli_config.config.get("default_public_key") is None

    def test_the_variable_comes_first(self, monkeypatch):
        monkeypatch.setenv("PIPECAT_ORG", "tok-org")
        monkeypatch.setenv("PIPECAT_DEFAULT_PUBLIC_KEY", "pk_env")

        assert cli_config.config.get("default_public_key") == "pk_env"


OTHER_SIGN_IN = 'token = "other-token"\norg = "other-org"\n'


CHANGED = "the stored sign-in changed while this command ran"


class TestASignInStoredWhileTheCommandRan:
    """The credentials file's sign-in can change while a command waits at its
    picker: a login finishing in the background, or `auth login` or `auth logout`
    in another shell. What the command chose belongs to the account it started
    with, and is not written beside another sign-in. `select` and `keys use`
    fail, so that commands chained after them don't go ahead."""

    @pytest.fixture(autouse=True)
    def _keys(self, config_file):
        client().api_keys = AsyncMock(return_value=({"public": [TOKEN_ORG_KEY]}, None))

    def _another_sign_in(self, config_file):
        return lambda: config_file.write_text(OTHER_SIGN_IN)

    def _select(self, output: str = "plain", meanwhile=None):
        tty, prompt = picker(("gradientbang", "Gradient Bang"), meanwhile=meanwhile)
        with tty, prompt:
            return runner.invoke(
                entrypoint_cli_typer, ["--output", output, "organizations", "select"]
            )

    def test_select_writes_nothing_and_fails(self, config_file):
        result = self._select(meanwhile=self._another_sign_in(config_file))

        assert result.exit_code == 1
        assert config_file.read_text() == OTHER_SIGN_IN
        assert CHANGED in result.output
        assert "PIPECAT_TOKEN" not in result.output

    def test_select_json_is_one_error_object(self, config_file):
        result = self._select("json", meanwhile=self._another_sign_in(config_file))

        assert result.exit_code == 1
        payload = json.loads(result.stdout)
        assert payload["error"]["reason"] == "sign_in_changed"
        assert CHANGED in payload["error"]["error"]
        assert (payload["organization"]["name"], payload["active_organization_set"]) == (
            "gradientbang",
            False,
        )
        assert config_file.read_text() == OTHER_SIGN_IN

    def test_a_sign_in_removed_meanwhile_is_not_called_another(self, config_file):
        # `auth logout` in another shell: no sign-in was stored, and none is written.
        result = self._select(meanwhile=config_file.unlink)

        assert result.exit_code == 1
        assert not config_file.exists()
        assert CHANGED in result.output
        assert "another sign-in" not in result.output

    def test_keys_use_writes_nothing_and_fails(self, config_file):
        tty, prompt = picker(("pk_tok", "Tok Key"), meanwhile=self._another_sign_in(config_file))

        with tty, prompt:
            result = runner.invoke(entrypoint_cli_typer, keys_args("use"))
            json_result = runner.invoke(entrypoint_cli_typer, keys_args("use", output="json"))

        assert result.exit_code == 1
        assert config_file.read_text() == OTHER_SIGN_IN
        assert "API key 'Tok Key' was not saved as your default" in result.output
        assert CHANGED in result.output
        assert "PIPECAT_DEFAULT_PUBLIC_KEY" not in result.output
        assert json_result.exit_code == 1
        assert json.loads(json_result.stdout)["error"]["reason"] == "sign_in_changed"

    def test_keys_create_json_says_the_default_was_not_set(self, config_file):
        # The key exists by then: the command reports it, and succeeds.
        def create(*_args, **_kwargs):
            config_file.write_text(OTHER_SIGN_IN)
            return {"key": "pk_new"}, None

        client().api_key_create = AsyncMock(side_effect=create)

        result = runner.invoke(
            entrypoint_cli_typer,
            [*keys_args("create", output="json"), "--name", "New", "--default"],
        )

        assert result.exit_code == 0, result.output
        assert json.loads(result.stdout) == {"key": "pk_new", "default_key_set": False}
        assert config_file.read_text() == OTHER_SIGN_IN

    def test_the_stored_token_given_as_the_variable_is_still_checked(
        self, config_file, monkeypatch
    ):
        explicit_token(monkeypatch, "file-token")

        result = self._select(meanwhile=self._another_sign_in(config_file))

        assert result.exit_code == 1
        assert config_file.read_text() == OTHER_SIGN_IN
        assert CHANGED in result.output

    def test_the_same_sign_in_is_written_as_before(self, config_file):
        result = self._select()

        assert result.exit_code == 0, result.output
        saved = stored(config_file)
        assert (saved["token"], saved["org"]) == ("file-token", "gradientbang")


class TestASignInRefreshedWhileTheCommandRan:
    """Another command can refresh the stored browser sign-in while this one
    waits: the file then holds a new token with the same refresh token. That is
    still the sign-in the command started with."""

    @pytest.fixture(autouse=True)
    def _browser_sign_in(self, config_file, monkeypatch):
        write_config(
            config_file,
            'token = "file-token"\nrefresh_token = "file-refresh"\norg = "file-org"\n',
            monkeypatch,
        )
        client().api_keys = AsyncMock(return_value=({"public": [TOKEN_ORG_KEY]}, None))

    def _meanwhile(self, config_file, text: str):
        return lambda: config_file.write_text(text)

    def test_select_still_saves(self, config_file):
        refreshed = 'token = "refreshed-token"\nrefresh_token = "file-refresh"\norg = "file-org"\n'
        tty, prompt = picker(
            ("gradientbang", "Gradient Bang"), meanwhile=self._meanwhile(config_file, refreshed)
        )

        with tty, prompt:
            result = runner.invoke(
                entrypoint_cli_typer, ["--output", "plain", "organizations", "select"]
            )

        assert result.exit_code == 0, result.output
        saved = stored(config_file)
        assert (saved["token"], saved["refresh_token"], saved["org"]) == (
            "refreshed-token",
            "file-refresh",
            "gradientbang",
        )

    def test_keys_use_still_saves(self, config_file):
        refreshed = 'token = "refreshed-token"\nrefresh_token = "file-refresh"\norg = "file-org"\n'
        tty, prompt = picker(
            ("pk_tok", "Tok Key"), meanwhile=self._meanwhile(config_file, refreshed)
        )

        with tty, prompt:
            result = runner.invoke(entrypoint_cli_typer, keys_args("use"))

        assert result.exit_code == 0, result.output
        saved = stored(config_file)
        assert (saved["token"], saved["org"]) == ("refreshed-token", "tok-org")
        assert saved["tok-org"]["default_public_key"] == "pk_tok"

    def test_another_accounts_sign_in_is_still_refused(self, config_file):
        other = 'token = "other-token"\nrefresh_token = "other-refresh"\norg = "other-org"\n'
        tty, prompt = picker(
            ("gradientbang", "Gradient Bang"), meanwhile=self._meanwhile(config_file, other)
        )

        with tty, prompt:
            result = runner.invoke(
                entrypoint_cli_typer, ["--output", "plain", "organizations", "select"]
            )

        assert result.exit_code == 1
        assert config_file.read_text() == other
        assert CHANGED in result.output

    def test_a_sign_in_without_a_refresh_token_is_refused(self, config_file, monkeypatch):
        # A Personal Access Token stored in its place clears the refresh token.
        pat = 'token = "pcc_pat_other"\nrefresh_token = ""\norg = "other-org"\n'
        tty, prompt = picker(
            ("gradientbang", "Gradient Bang"), meanwhile=self._meanwhile(config_file, pat)
        )

        with tty, prompt:
            result = runner.invoke(
                entrypoint_cli_typer, ["--output", "plain", "organizations", "select"]
            )

        assert result.exit_code == 1
        assert config_file.read_text() == pat


class TestWritingOnlyForASignIn:
    def test_another_token_in_the_file_writes_nothing(self, config_file):
        config_file.write_text(OTHER_SIGN_IN)

        written = cli_config.update_user_config(active_org="acme", only_for_token="file-token")

        assert written is False
        assert config_file.read_text() == OTHER_SIGN_IN

    def test_the_token_in_the_file_writes(self, config_file):
        written = cli_config.update_user_config(active_org="acme", only_for_token="file-token")

        assert written is True
        assert stored(config_file) == {"token": "file-token", "org": "acme", "acme": {}}


class TestSelectJsonFailures:
    """`select --output json` writes one JSON error object on each failure."""

    def _error(self, result) -> dict:
        assert result.exit_code == 1
        return json.loads(result.stdout)["error"]

    def test_an_account_without_organizations(self, config_file):
        client().organizations = AsyncMock(return_value=([], None))

        result = runner.invoke(entrypoint_cli_typer, ["--output", "json", *SELECT_ARGS])

        error = self._error(result)
        assert error["reason"] == "no_organization"
        assert "no organization yet" in error["error"]

    def test_an_unknown_organization(self, config_file):
        result = runner.invoke(
            entrypoint_cli_typer,
            ["--output", "json", "organizations", "select", "--organization", "nope"],
        )

        error = self._error(result)
        assert error["reason"] == "organization_not_found"
        assert error["error"].startswith("No organization with ID 'nope'.")
        assert stored(config_file)["org"] == "file-org"

    def test_a_cancelled_picker(self, config_file):
        tty, prompt = picker(None)

        with tty, prompt:
            result = runner.invoke(
                entrypoint_cli_typer, ["--output", "json", "organizations", "select"]
            )

        assert self._error(result)["reason"] == "cancelled"
        assert stored(config_file)["org"] == "file-org"

    def test_an_api_error_is_the_clients_object(self, config_file, monkeypatch):
        api = _API(token="file-token", is_cli=True)

        async def refused():
            api.error = {"error": "Service unavailable", "code": "503"}
            raise RuntimeError("refused")

        monkeypatch.setattr(api, "_organizations", refused)
        monkeypatch.setattr(organizations, "API", api)

        result = runner.invoke(entrypoint_cli_typer, ["--output", "json", *SELECT_ARGS])

        assert self._error(result) == {"error": "Service unavailable", "code": "503"}
