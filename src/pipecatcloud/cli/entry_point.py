#
# Copyright (c) 2025, Daily
#
# SPDX-License-Identifier: BSD 2-Clause License
#

import codecs
import os
import sys

import click
import typer
from loguru import logger
from typer.core import TyperGroup

from pipecatcloud._utils.console_utils import OutputMode, console
from pipecatcloud.cli import MASCOT
from pipecatcloud.cli.commands import agent as _agent_commands  # noqa: F401  (registers them)
from pipecatcloud.cli.commands import project as _project_commands  # noqa: F401  (registers them)
from pipecatcloud.cli.commands.agent_profiles import agent_profiles_cli
from pipecatcloud.cli.commands.auth import auth_cli
from pipecatcloud.cli.commands.build import build_cli
from pipecatcloud.cli.commands.deploy import create_deploy_command
from pipecatcloud.cli.commands.docker import create_docker_command
from pipecatcloud.cli.commands.eval_suites import bundle_cli, suite_cli
from pipecatcloud.cli.commands.evals import eval_cli
from pipecatcloud.cli.commands.github import github_cli
from pipecatcloud.cli.commands.organizations import organization_cli
from pipecatcloud.cli.commands.project_group import AGENT_ALIAS_NAME, project_cli
from pipecatcloud.cli.commands.regions import regions_cli
from pipecatcloud.cli.commands.secrets import secrets_cli
from pipecatcloud.cli.commands.spend_limit import spend_limit_cli
from pipecatcloud.cli.commands.telephony import telephony_cli
from pipecatcloud.cli.config import config
from pipecatcloud.exception import ConfigFileError


def _replace_unencodable_stdout() -> None:
    """Print "?" for characters stdout's encoding can't hold, instead of crashing.

    On Windows, piped or redirected output (and Git Bash) uses the locale code page,
    usually cp1252. Output with characters it lacks (the sparkline in `agent status`,
    symbols in docker hints, text from the API) raised UnicodeEncodeError. stderr
    already uses errors="backslashreplace", so it needs nothing.
    """
    reconfigure = getattr(sys.stdout, "reconfigure", None)
    if reconfigure is None:
        return
    try:
        if codecs.lookup(sys.stdout.encoding).name == "utf-8":
            return
    except (LookupError, TypeError):
        pass
    try:
        reconfigure(errors="replace")
    except (ValueError, OSError):
        pass


class _CloudGroup(TyperGroup):
    """Fixes stdout before `pipecat cloud` parses its arguments, `--help` included.

    The Pipecat CLI imports this module on every `pipecat` run, so doing this at
    import time would change stdout for commands that aren't ours.
    """

    def parse_args(self, ctx: click.Context, args: list[str]) -> list[str]:
        _replace_unencodable_stdout()
        return super().parse_args(ctx, args)


logger.remove()
logger.add(sys.stderr, level=str(config.get("cli_log_level", "INFO")).upper())

# Typer's own traceback prints every frame's local variables on an uncaught error,
# secret values and tokens included. The settings that decide it are those of the
# outermost app, which is the Pipecat CLI's when this runs as its extension, so this
# is the one switch that holds either way: a plain traceback, which shows code only.
os.environ.setdefault("TYPER_STANDARD_TRACEBACK", "1")


def version_callback(value: bool):
    if value:
        from pipecatcloud.__version__ import version

        typer.echo(
            f"{MASCOT}Pipecat Cloud Client Version: {typer.style(version, fg=typer.colors.GREEN)}"
        )
        raise typer.Exit()


def show_config_callback(value: bool):
    if value:
        from rich.pretty import pprint

        from pipecatcloud._utils.deploy_utils import load_deploy_config_file
        from pipecatcloud.cli.config import deploy_config_path

        config_dict = config.to_dict()

        # Redact credential values — users who need raw values can read the
        # config file directly (~/.config/pipecatcloud/pipecatcloud.toml).
        for key in ("token", "refresh_token"):
            if config_dict.get(key):
                val = str(config_dict[key])
                # Show token type prefix (e.g. "pcc_pat_****") for diagnostics
                prefix = val[:8] if len(val) > 12 else ""
                config_dict[key] = f"{prefix}****"

        pprint(config_dict)

        # Check for deploy config
        try:
            deploy_config = load_deploy_config_file()
            if deploy_config:
                console.print(f"Deploy config [dim]({deploy_config_path})[/dim]:")
                console.print_json(data=deploy_config.to_dict())
        except ConfigFileError as e:
            console.error(
                f"Malformed {deploy_config_path} - Please correct errors and try again.\n\n{e}"
            )

        raise typer.Exit()


entrypoint_cli_typer = typer.Typer(
    cls=_CloudGroup,
    no_args_is_help=True,
    add_completion=False,
    rich_markup_mode="markdown",
    short_help="Deploy and manage bots on Pipecat Cloud",
    help=f"{MASCOT}Pipecat Cloud CLI. See website at https://pipecat.daily.co",
)


@entrypoint_cli_typer.callback()
def cli(
    ctx: typer.Context,
    _version: bool = typer.Option(None, "--version", callback=version_callback, help="CLI version"),
    _show_cli_config: bool = typer.Option(
        None,
        "--show-cli-config",
        callback=show_config_callback,
        help="Show CLI internal configuration (credentials redacted)",
    ),
    output: OutputMode | None = typer.Option(
        None,
        "--output",
        help="Output mode: rich (interactive), plain (line-oriented, no boxes or "
        "truncation), json (machine-readable on stdout). Defaults to rich on a "
        "terminal and plain otherwise; can also be set via PIPECAT_OUTPUT. "
        "Place before the subcommand: pipecat cloud --output json project list.",
    ),
):
    # Resolution order: --output flag > PIPECAT_OUTPUT env / config file >
    # auto-detect (rich on a terminal, plain when piped).
    resolved = output or config.get("output")
    if resolved is not None:
        try:
            console.set_output_mode(OutputMode(resolved))
        except ValueError:
            valid = ", ".join(m.value for m in OutputMode)
            console.error(f"Invalid output mode '{resolved}'. Valid modes are: {valid}")
            raise typer.Exit(2) from None


create_deploy_command(entrypoint_cli_typer)
create_docker_command(entrypoint_cli_typer)
entrypoint_cli_typer.add_typer(auth_cli, rich_help_panel="Commands")
entrypoint_cli_typer.add_typer(build_cli, rich_help_panel="Commands")
eval_cli.add_typer(suite_cli)
eval_cli.add_typer(bundle_cli)
entrypoint_cli_typer.add_typer(eval_cli, rich_help_panel="Commands")
entrypoint_cli_typer.add_typer(github_cli, rich_help_panel="Commands")
entrypoint_cli_typer.add_typer(organization_cli, rich_help_panel="Commands")
entrypoint_cli_typer.add_typer(regions_cli, rich_help_panel="Commands")
entrypoint_cli_typer.add_typer(secrets_cli, rich_help_panel="Commands")
entrypoint_cli_typer.add_typer(spend_limit_cli, rich_help_panel="Commands")
entrypoint_cli_typer.add_typer(telephony_cli, rich_help_panel="Commands")
# Profiles nest under the group — `pipecat cloud project profiles <cmd>` —
# matching how the feature is spoken about (settled in #187 review before
# customers could script the flat form).
project_cli.add_typer(agent_profiles_cli)
entrypoint_cli_typer.add_typer(project_cli, rich_help_panel="Commands")
# The same group under its old name. `agent` goes on working, prints a
# deprecation notice (project_group.project_group), and is left out of help so
# it isn't offered to anyone new.
entrypoint_cli_typer.add_typer(
    project_cli,
    name=AGENT_ALIAS_NAME,
    hidden=True,
    help="Deprecated. Use 'project'; an environment is addressed with --env.",
)
