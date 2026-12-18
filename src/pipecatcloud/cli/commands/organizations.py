#
# Copyright (c) 2025, Daily
#
# SPDX-License-Identifier: BSD 2-Clause License
#

import os
import sys

import questionary
import typer
from loguru import logger
from rich import box
from rich.markup import escape
from rich.table import Table

from pipecatcloud._utils.async_utils import synchronizer
from pipecatcloud._utils.auth_utils import (
    NO_ORGANIZATION_MESSAGE,
    requires_login,
    requires_token,
)
from pipecatcloud._utils.console_utils import console, stdin_is_interactive
from pipecatcloud._utils.log_utils import describe_exception
from pipecatcloud._utils.onboarding_utils import OrganizationRef
from pipecatcloud.cli import PIPECAT_CLI_NAME
from pipecatcloud.cli import config as cli_config
from pipecatcloud.cli.api import API
from pipecatcloud.cli.commands.auth import (
    NOT_STORED_SIGN_IN_CHANGED,
    _active_org_overridden,
    _fail,
    _org_env_override,
    _org_label,
    _sign_in_changed,
    _store_active_org,
    _store_for_sign_in,
)
from pipecatcloud.cli.commands.registry_keys import registry_keys_cli
from pipecatcloud.cli.config import (
    config,
    update_user_config,
    user_config_path,
)

organization_cli = typer.Typer(
    name="organizations", help="User organizations", no_args_is_help=True
)
keys_cli = typer.Typer(name="keys", help="API key management commands", no_args_is_help=True)
properties_cli = typer.Typer(
    name="properties", help="Organization property management", no_args_is_help=True
)
organization_cli.add_typer(keys_cli)
organization_cli.add_typer(registry_keys_cli)
organization_cli.add_typer(properties_cli)


# ---- Commands
@organization_cli.command(
    name="select",
    help="Select an organization to use. With PIPECAT_TOKEN set, the choice is not saved; "
    "the command shows how to set PIPECAT_ORG instead.",
)
@synchronizer.create_blocking
# Not `requires_login`: choosing needs no organization, and the one it would look
# up goes into PIPECAT_ORG for this process, where it would read as the user's.
@requires_token
async def select(organization: str = typer.Option(None, "--organization", "-o")):
    current_org = config.get("org")

    with console.status("[dim]Retrieve user organization data...[/dim]", spinner="dots"):
        org_list, error = await API.organizations()

        # The client has written the API's error, as a JSON object in json mode.
        if error:
            raise typer.Exit(1)

    if not org_list:
        _fail(NO_ORGANIZATION_MESSAGE, "no_organization")

    try:
        selected_org = None, None
        if not organization:
            console.require_interactive("--organization")
            # Prompt user to select organization
            value = await questionary.select(
                "Select default organization",
                choices=[
                    {
                        "name": f"{org['verboseName']} ({org['name']})",
                        "value": (org["name"], org["verboseName"]),
                        "checked": org["name"] == current_org,
                    }
                    for org in org_list
                ],
            ).ask_async()

            if not value:
                # The prompt has said it was cancelled.
                if console.json_output:
                    console.output_json(
                        {"error": {"error": "No organization was selected.", "reason": "cancelled"}}
                    )
                raise typer.Exit(1)

            selected_org = value[0], value[1]

        else:
            # Attempt to match passed org with results
            match = None
            for o in org_list:
                if o["name"] == organization:
                    match = o
            if not match:
                _fail(
                    f"No organization with ID [bold]'{escape(organization)}'[/bold].\n"
                    f"[dim]Run [bold]{PIPECAT_CLI_NAME} organizations list[/bold] "
                    f"to see available IDs.[/dim]",
                    "organization_not_found",
                )
            selected_org = match["name"], match["verboseName"]

        org = OrganizationRef(selected_org[0], selected_org[1] or None)
        # Not stored when the token came from PIPECAT_TOKEN: its account can be
        # another than the credentials file's sign-in. Nor when the file's
        # sign-in changed while the picker waited.
        not_stored = _store_active_org(org)
    except typer.Exit:
        raise
    except Exception as e:
        logger.debug(describe_exception(e))
        _fail("Unable to update user credentials. Please contact support.", "config_not_written")

    # A failure, unlike PIPECAT_TOKEN's case: commands chained after this one
    # would use the other sign-in's organization. Running it again chooses for it.
    if not_stored == NOT_STORED_SIGN_IN_CHANGED:
        _fail(
            _select_not_saved(org, not_stored),
            NOT_STORED_SIGN_IN_CHANGED,
            outside={
                "organization": org.to_json(),
                "active_organization_set": False,
                "pipecat_org_override": None,
            },
        )
    active_set = not_stored is None
    # Saved, but PIPECAT_ORG names another, which commands use while it is set.
    override = _org_env_override(org) if active_set else None
    if console.json_output:
        console.output_json(
            {
                "organization": org.to_json(),
                "active_organization_set": active_set,
                "pipecat_org_override": override,
            }
        )
        # The words go to stderr in json mode, beside the object's keys.
        if not_stored:
            console.print(_select_not_saved(org, not_stored))
        elif override:
            console.print(_active_org_overridden(org, override, _org_label(org)))
        return
    if not_stored:
        console.print(_select_not_saved(org, not_stored))
        return
    saved = (
        _active_org_overridden(org, override, _org_label(org))
        if override
        else (
            f"Current organization set to [bold green]{selected_org[1]} "
            f"[dim]({selected_org[0]})[/dim][/bold green]"
        )
    )
    console.success(f"{saved}\n[dim]Default organization updated in {user_config_path}[/dim]")


def _select_not_saved(org: OrganizationRef, reason: str) -> str:
    """Why the organization was not saved, and how to select it when the token
    came from PIPECAT_TOKEN, which takes PIPECAT_ORG: the variable comes ahead of
    the credentials file."""
    if reason == NOT_STORED_SIGN_IN_CHANGED:
        return _sign_in_changed(f"{_org_label(org)} was not saved as your active organization")
    return (
        f"{_org_label(org)} was not saved as your active organization, because the token "
        "came from PIPECAT_TOKEN. Set PIPECAT_ORG to select it:\n"
        f"  [bold]{escape(_set_variable_line('PIPECAT_ORG', org.name))}[/bold]"
    )


def _on_windows() -> bool:
    return sys.platform == "win32"


def _set_variable_line(name: str, value: str) -> str:
    """The line that sets an environment variable in the current shell:
    PowerShell's on Windows, a POSIX shell's elsewhere."""
    if _on_windows():
        return f'$env:{name} = "{value}"'
    return f"export {name}={value}"


@organization_cli.command(name="list", help="List organizations user is a member of.")
@synchronizer.create_blocking
@requires_login
async def list_organizations():
    current_org = config.get("org")

    with console.status("[dim]Retrieve user organization data...[/dim]", spinner="dots"):
        org_list, error = await API.organizations()

        if error:
            raise typer.Exit(1)

    if not org_list or not len(org_list):
        console.error(NO_ORGANIZATION_MESSAGE)
        raise typer.Exit(1)

    if console.json_output:
        console.output_json({"organizations": org_list})
        return

    if not console.rich_output:
        console.print_records(
            ["Organization Name", "Organization ID", "Active"],
            [
                (
                    org["verboseName"],
                    org["name"],
                    "active" if current_org and org["name"] == current_org else "",
                )
                for org in org_list
            ],
        )
        return

    table = Table(border_style="dim", box=box.SIMPLE, show_edge=True, show_lines=False)
    # `verboseName` is the display string; `name` is the unique slug used in
    # API paths, the k8s namespace, and `--organization`.
    table.add_column("Organization Name", style="white")
    table.add_column("Organization ID", style="white")
    # The active marker gets its own column so the ID cell holds nothing but
    # the value `--organization` accepts.
    table.add_column("Active", style="white")
    for org in org_list:
        active = bool(current_org and org["name"] == current_org)
        table.add_row(
            org["verboseName"],
            org["name"],
            "active" if active else "",
            style="cyan bold" if active else None,
        )

    console.success(table, title_extra=f"{len(org_list)} results")


# ---- API Token Commands ----


@keys_cli.command(name="list", help="List API keys for an organization.")
@synchronizer.create_blocking
@requires_login
async def keys(
    organization: str = typer.Option(
        None,
        "--organization",
        "-o",
        help="Organization to list API keys for",
    ),
):
    org = organization or config.get("org")

    with console.status(
        f"[dim]Fetching API keys for organization: [bold]'{org}'[/bold][/dim]", spinner="dots"
    ):
        data, error = await API.api_keys(org)

        if error:
            raise typer.Exit(1)

        if len(data["public"]) == 0:
            console.error(
                f"[bold]No API keys found.[/bold]\n"
                f"[dim]Create a new API key with the "
                f"[bold]{PIPECAT_CLI_NAME} organizations keys create[/bold] command.[/dim]"
            )
            raise typer.Exit(1)

        if console.json_output:
            console.output_json(data)
            return

        if not console.rich_output:
            console.print_records(
                ["Name", "Key", "Created At", "Status"],
                [
                    (
                        key["metadata"]["name"],
                        key["key"],
                        key["createdAt"],
                        "Revoked" if key["revoked"] else "Active",
                    )
                    for key in data["public"]
                ],
                title=f"API keys for organization: {org}",
            )
            return

        table = Table(
            show_header=True,
            show_lines=True,
            border_style="dim",
            box=box.SIMPLE,
        )
        table.add_column("Name")
        table.add_column("Key")
        table.add_column("Created At")
        table.add_column("Status")

        for key in data["public"]:
            table.add_row(
                key["metadata"]["name"],
                key["key"],
                key["createdAt"],
                "Revoked" if key["revoked"] else "Active",
                style="red" if key["revoked"] else None,
            )

        console.success(table, title_extra=f"API keys for organization: {org}")


@keys_cli.command(name="create", help="Create an API key for an organization.")
@synchronizer.create_blocking
@requires_login
async def create_key(
    api_key_name: str = typer.Option(
        None,
        "--name",
        "-n",
        help="Human readable name for new API key",
    ),
    organization: str = typer.Option(
        None,
        "--organization",
        "-o",
        help="Organization to create API key for",
    ),
    default: bool = typer.Option(
        False,
        "--default",
        "-d",
        help="Set the newly created key as the active / default key in local config. With "
        "PIPECAT_TOKEN set, shows how to set PIPECAT_DEFAULT_PUBLIC_KEY instead",
    ),
):
    org = organization or config.get("org")

    if not api_key_name:
        console.require_interactive("--name")
        api_key_name = await questionary.text(
            "Enter human readable name for API key e.g. 'Pipecat Key'"
        ).ask_async()

    if not api_key_name or api_key_name == "":
        console.error("You must enter a name for the API key")
        raise typer.Exit(1)

    data = None

    with console.status(
        f"[dim]Creating API key with name: [bold]'{api_key_name}'[/bold][/dim]", spinner="dots"
    ):
        data, error = await API.api_key_create(api_key_name, org)
        if error:
            raise typer.Exit(1)

    if not data or "key" not in data:
        console.error("Invalid response from server. Please contact support.")
        raise typer.Exit(1)

    # Determine as to whether we should make this key the active default.
    # Non-interactively (key already created at this point, so failing here
    # would be worse than proceeding) fall back to the prompt's default: no.
    make_active = default
    if not default and stdin_is_interactive():
        make_active = await questionary.confirm(
            "Would you like to make this key the default key in your local configuration?",
            default=False,
        ).ask_async()

    # Asked for, but not stored: the token came from PIPECAT_TOKEN, or the
    # credentials file's sign-in changed while the command ran. The key exists
    # by then, so the command still succeeds.
    not_stored = None
    if make_active:
        reason = _store_default_key(org, data["key"], api_key_name)
        if reason:
            not_stored = _default_key_not_saved(api_key_name, data["key"], org, reason)
    else:
        console.print("[dim]Bypassing using key as default")
    stored = bool(make_active) and not_stored is None

    if console.json_output:
        # The API's key, and whether it is now the default in the local config.
        console.output_json({**data, "default_key_set": stored})
        if not_stored:
            console.print(not_stored)
        return

    if not console.rich_output:
        console.print_records(
            ["Name", "Key", "Organization ID"],
            [(api_key_name, data["key"], org)],
        )
        if not_stored:
            console.print(not_stored)
        return

    table = Table(
        show_header=True,
        show_lines=True,
        border_style="dim",
        box=box.SIMPLE,
    )
    table.add_column("Name")
    table.add_column("Key")
    table.add_column("Organization ID")

    table.add_row(
        api_key_name,
        data["key"],
        org,
    )

    console.success(
        table,
        subtitle="Using as default in local config" if stored else None,
    )
    if not_stored:
        console.print(not_stored)


def _store_default_key(org: str | None, key: str, name: str) -> str | None:
    """Store the key as the organization's default, which also makes it the active
    organization. Returns None once stored, or why it wasn't.

    Only for the sign-in stored in the credentials file (see `_store_for_sign_in`).
    With a token given as PIPECAT_TOKEN, `org` can be another account's, and the
    file's sign-in would later be sent with it, which the API refuses. That
    token's default key lives in PIPECAT_DEFAULT_PUBLIC_KEY, beside PIPECAT_TOKEN
    and PIPECAT_ORG.
    """
    return _store_for_sign_in(
        active_org=org,
        additional_data={"default_public_key": key, "default_public_key_name": name},
    )


def _default_key_not_saved(name: str, key: str, org: str | None, reason: str) -> str:
    """Why the key was not saved as the default, and how to use it when the token
    came from PIPECAT_TOKEN. A session started with the key runs in the key's
    organization, so PIPECAT_ORG is set to it too unless it names it already:
    other commands would act on another organization than the sessions."""
    what = f"API key [bold]'{escape(name)}'[/bold] was not saved as your default"
    if reason == NOT_STORED_SIGN_IN_CHANGED:
        return _sign_in_changed(what)
    if org and os.environ.get("PIPECAT_ORG") != org:
        ask = "Set PIPECAT_DEFAULT_PUBLIC_KEY to use it, and PIPECAT_ORG to its organization:"
        lines = [_set_variable_line("PIPECAT_ORG", org)]
    else:
        ask = "Set PIPECAT_DEFAULT_PUBLIC_KEY to use it:"
        lines = []
    lines.append(_set_variable_line("PIPECAT_DEFAULT_PUBLIC_KEY", key))
    commands = "".join(f"\n  [bold]{escape(line)}[/bold]" for line in lines)
    return f"{what}, because the token came from PIPECAT_TOKEN. {ask}{commands}"


def _default_key_section_holding(key: str) -> str | None:
    """The organization whose section of the credentials file holds `key` as the
    default that commands read, if one does."""
    name = config.profile_org()
    section = cli_config.user_config.get(name) if name else None
    if isinstance(section, dict) and section.get("default_public_key") == key:
        return name
    return None


async def _revoke_key_flow(organization: str | None) -> None:
    """Shared implementation for the ``revoke`` command and its ``delete`` alias.

    Prompts the user to pick an active API key, clears it from local config if
    it was the default, and asks the server to revoke it.
    """
    org = organization or config.get("org")

    with console.status(
        f"[dim]Fetching API keys for organization: [bold]'{org}'[/bold][/dim]", spinner="dots"
    ):
        data, error = await API.api_keys(org)

        if error:
            raise typer.Exit(1)

        if len(data["public"]) == 0:
            console.error(
                f"[bold]No API keys found.[/bold]\n"
                f"[dim]Create a new API key with the "
                f"[bold]{PIPECAT_CLI_NAME} organizations keys create[/bold] command.[/dim]"
            )
            raise typer.Exit(1)

    # Only offer keys that are not already revoked — revoking a revoked key
    # is a no-op on the server and confuses the interactive flow.
    active_keys = [k for k in data["public"] if not k.get("revoked")]

    if not active_keys:
        console.error(
            "[bold]No active API keys to revoke.[/bold]\n"
            "[dim]All keys in this organization are already revoked.[/dim]"
        )
        raise typer.Exit(1)

    # Prompt user to revoke a key
    console.require_interactive(None)
    key = await questionary.select(
        "Select API key to revoke",
        choices=[
            {"name": key["metadata"]["name"], "value": (key["id"], key["key"])}
            for key in active_keys
        ],
    ).ask_async()

    if not key:
        raise typer.Exit(1)

    key_is_default = config.get("default_public_key") == key[1]

    if key_is_default:
        proceed = await questionary.confirm(
            "This key is currently set as the default in your local config. Are you sure you want to proceed?"
        ).ask_async()
        if not proceed:
            console.cancel()
            raise typer.Exit(1)

    # Removed from the section that holds it, whatever the token: a revoked key is
    # no one's default. The active organization stays as it is, so no other
    # account's organization becomes the credentials file's.
    section = _default_key_section_holding(key[1])
    if section:
        try:
            update_user_config(
                org_section=section,
                additional_data={"default_public_key_name": None, "default_public_key": None},
            )
        except Exception:
            console.error("Unable to remove default key from local user config")
            raise typer.Exit(1)

    with console.status(f"[dim]Revoking API key with ID {key[0]}...[/dim]", spinner="dots"):
        data, error = await API.api_key_revoke(key[0], org)

        if error:
            raise typer.Exit(1)

    console.success(f"API key with ID: [bold]'{key[0]}'[/bold] revoked successfully.")
    if os.environ.get("PIPECAT_DEFAULT_PUBLIC_KEY") == key[1]:
        console.print(
            "PIPECAT_DEFAULT_PUBLIC_KEY still holds the revoked key. Unset it, or set it to "
            "another key."
        )


@keys_cli.command(name="revoke", help="Revoke an API key for an organization.")
@synchronizer.create_blocking
@requires_login
async def revoke_key(
    organization: str = typer.Option(
        None,
        "--organization",
        "-o",
        help="Organization the API key belongs to",
    ),
):
    await _revoke_key_flow(organization)


@keys_cli.command(
    name="use",
    help="Set default API key for an organization in local config. With PIPECAT_TOKEN set, "
    "shows how to set PIPECAT_DEFAULT_PUBLIC_KEY instead.",
)
@synchronizer.create_blocking
@requires_login
async def use_key(
    organization: str = typer.Option(
        None,
        "--organization",
        "-o",
        help="Organization to get tokens for",
    ),
):
    org = organization or config.get("org")

    with console.status(
        f"[dim]Fetching API keys for organization: [bold]'{org}'[/bold][/dim]", spinner="dots"
    ):
        data, error = await API.api_keys(org)

        if error:
            raise typer.Exit(1)

    if len(data["public"]) == 0:
        console.print(
            f"[bold]No API keys found.[/bold]\n"
            f"[dim]Create a new API key with the "
            f"[bold]{PIPECAT_CLI_NAME} organizations keys create[/bold] command.[/dim]"
        )
        raise typer.Exit(1)

    # Prompt user to use a key
    console.require_interactive(None)
    key = await questionary.select(
        "Select API key to use",
        choices=[
            {"name": key["metadata"]["name"], "value": (key["key"], key["metadata"]["name"])}
            for key in data["public"]
        ],
    ).ask_async()

    if not key:
        raise typer.Exit(1)

    try:
        reason = _store_default_key(org, key[0], key[1])
    except Exception as e:
        logger.debug(describe_exception(e))
        console.error("Unable to set default key in local config. Please contact support.")
        raise typer.Exit(1)
    # A failure, as for `select`: commands chained after this one would start
    # sessions with the other sign-in's default key.
    if reason == NOT_STORED_SIGN_IN_CHANGED:
        _fail(_default_key_not_saved(key[1], key[0], org, reason), reason)
    if reason:
        console.print(_default_key_not_saved(key[1], key[0], org, reason))
    else:
        console.success(f"API key with name: [bold]'{key[1]}'[/bold] set as default.")


# ---- Properties Commands ----


@properties_cli.command(name="list", help="List current organization property values.")
@synchronizer.create_blocking
@requires_login
async def properties_list(
    organization: str = typer.Option(
        None,
        "--organization",
        "-o",
        help="Organization to list properties for",
    ),
):
    org = organization or config.get("org")

    with console.status(
        f"[dim]Fetching properties for organization: [bold]'{org}'[/bold][/dim]", spinner="dots"
    ):
        data, error = await API.properties(org)

        if error:
            raise typer.Exit(1)

    # Before the empty-result return: an empty set must still emit a
    # well-formed JSON payload rather than zero bytes on stdout.
    if console.json_output:
        console.output_json(data or {})
        return

    if not data:
        console.print("[dim]No properties configured.[/dim]")
        return

    if not console.rich_output:
        console.print_records(
            ["Property", "Value"],
            [(prop_name, prop_value) for prop_name, prop_value in data.items()],
            title=f"Properties for organization: {org}",
        )
        return

    table = Table(
        show_header=True,
        show_lines=False,
        border_style="dim",
        box=box.SIMPLE,
    )
    table.add_column("Property", style="cyan")
    table.add_column("Value", style="white")

    for prop_name, prop_value in data.items():
        table.add_row(prop_name, str(prop_value))

    console.success(table, title_extra=f"Properties for organization: {org}")


@properties_cli.command(name="schema", help="Show available properties with metadata.")
@synchronizer.create_blocking
@requires_login
async def properties_schema(
    organization: str = typer.Option(
        None,
        "--organization",
        "-o",
        help="Organization to show properties schema for",
    ),
):
    org = organization or config.get("org")

    with console.status(
        f"[dim]Fetching properties schema for organization: [bold]'{org}'[/bold][/dim]",
        spinner="dots",
    ):
        data, error = await API.properties_schema(org)

        if error:
            raise typer.Exit(1)

    # Before the empty-result return: an empty set must still emit a
    # well-formed JSON payload rather than zero bytes on stdout.
    if console.json_output:
        console.output_json(data or {})
        return

    if not data:
        console.print("[dim]No properties available.[/dim]")
        return

    if not console.rich_output:
        console.print_records(
            ["Property", "Type", "Current Value", "Default", "Description"],
            [
                (
                    prop_name,
                    prop_info.get("type", ""),
                    prop_info.get("currentValue", ""),
                    prop_info.get("default", ""),
                    prop_info.get("description", ""),
                )
                for prop_name, prop_info in data.items()
            ],
            title=f"Properties schema for organization: {org}",
        )
        return

    table = Table(
        show_header=True,
        show_lines=True,
        border_style="dim",
        box=box.SIMPLE,
    )
    table.add_column("Property", style="cyan")
    table.add_column("Type")
    table.add_column("Current Value", style="green")
    table.add_column("Default")
    table.add_column("Description")

    for prop_name, prop_info in data.items():
        current = prop_info.get("currentValue", "")
        default = prop_info.get("default", "")
        available = prop_info.get("availableValues")

        # Show available values in description if present
        description = prop_info.get("description", "")
        if available:
            description += f"\n[dim]Available: {', '.join(str(v) for v in available)}[/dim]"

        table.add_row(
            prop_name,
            prop_info.get("type", ""),
            str(current) if current is not None else "[dim]not set[/dim]",
            str(default) if default is not None else "",
            description,
        )

    console.success(table, title_extra=f"Properties schema for organization: {org}")


@properties_cli.command(name="set", help="Update an organization property.")
@synchronizer.create_blocking
@requires_login
async def properties_set(
    property_name: str = typer.Argument(..., help="Name of the property to set"),
    value: str = typer.Argument(..., help="Value to set"),
    organization: str = typer.Option(
        None,
        "--organization",
        "-o",
        help="Organization to update property for",
    ),
):
    org = organization or config.get("org")

    with console.status(
        f"[dim]Updating property [bold]'{property_name}'[/bold] for organization: [bold]'{org}'[/bold][/dim]",
        spinner="dots",
    ):
        data, error = await API.properties_update(org, {property_name: value})

        if error:
            raise typer.Exit(1)

    if not data:
        console.error("Failed to update property.")
        raise typer.Exit(1)

    new_value = data.get(property_name, value)
    console.success(
        f"Property [bold cyan]{property_name}[/bold cyan] set to [bold green]{new_value}[/bold green]"
    )


# ---- Convenience Commands ----


@organization_cli.command(
    name="default-region", help="Get or set the default region for an organization."
)
@synchronizer.create_blocking
@requires_login
async def default_region(
    region: str = typer.Argument(None, help="Region to set as default (omit to show current)"),
    organization: str = typer.Option(
        None,
        "--organization",
        "-o",
        help="Organization to configure",
    ),
):
    org = organization or config.get("org")

    if region:
        # Set the default region
        with console.status(
            f"[dim]Setting default region to [bold]'{region}'[/bold] for organization: [bold]'{org}'[/bold][/dim]",
            spinner="dots",
        ):
            data, error = await API.properties_update(org, {"defaultRegion": region})

            if error:
                raise typer.Exit(1)

        if not data:
            console.error("Failed to update default region.")
            raise typer.Exit(1)

        console.success(
            f"Default region set to [bold green]{data.get('defaultRegion', region)}[/bold green]"
        )
    else:
        # Show the current default region
        with console.status(
            f"[dim]Fetching default region for organization: [bold]'{org}'[/bold][/dim]",
            spinner="dots",
        ):
            data, error = await API.properties_schema(org)

            if error:
                raise typer.Exit(1)

        if not data or "defaultRegion" not in data:
            console.print("[dim]No default region configured.[/dim]")
            return

        prop = data["defaultRegion"]
        current = prop.get("currentValue", prop.get("default", "not set"))
        available = prop.get("availableValues", [])

        console.print(f"Default region: [bold green]{current}[/bold green]")
        if available:
            console.print(f"[dim]Available regions: {', '.join(available)}[/dim]")
