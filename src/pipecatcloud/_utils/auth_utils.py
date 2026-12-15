#
# Copyright (c) 2025, Daily
#
# SPDX-License-Identifier: BSD 2-Clause License
#

import functools

import typer

from pipecatcloud._utils.console_utils import console
from pipecatcloud._utils.onboarding_utils import AccountLookupError, list_account_organizations
from pipecatcloud.cli import PIPECAT_CLI_NAME
from pipecatcloud.cli.config import config

# What to run when the signed-in account belongs to no organization yet.
ONBOARD_COMMAND = f"{PIPECAT_CLI_NAME} auth onboard"
NO_ORGANIZATION_MESSAGE = (
    f"Your account has no organization yet. Run `{ONBOARD_COMMAND}` to set one up."
)


async def _resolve_default_org() -> str:
    """The signed-in account's first organization, or exit saying why there is none.

    Read with the CLI's API client, which refreshes an expired sign-in first, and
    with its reading of a brand-new account (see `list_account_organizations`).
    """
    # Imported here: the client module reads the credentials when it loads.
    from pipecatcloud.cli.api import API

    try:
        organizations = await list_account_organizations(API)
    except AccountLookupError as e:
        if e.unauthorized:
            console.unauthorized()
        else:
            reason = f"the API answered {e.status}" if e.status else "the API could not be reached"
            console.error(
                f"Could not determine your organization: {reason}. "
                f"Set PIPECAT_ORG or run `{PIPECAT_CLI_NAME} auth login`.",
            )
        raise typer.Exit(1)
    if not organizations:
        console.error(NO_ORGANIZATION_MESSAGE)
        raise typer.Exit(1)
    return organizations[0].name


def _require_token() -> str:
    token = config.get("token")
    if token is None:
        console.error(
            f"You are not logged in. Please run `{PIPECAT_CLI_NAME} auth login` first.",
        )
        raise typer.Exit(1)
    return token


def requires_token(func):
    """Require stored credentials, with or without an active organization.

    For commands that act on the account rather than an organization, such as
    logging out or setting up the account's first organization.
    """

    @functools.wraps(func)
    async def wrapper(*args, **kwargs):
        _require_token()
        return await func(*args, **kwargs)

    return wrapper


def requires_login(func):
    @functools.wraps(func)
    async def wrapper(*args, **kwargs):
        _require_token()

        # When org is not set locally (e.g. PIPECAT_TOKEN without a config file,
        # or a sign-in to an account that has no organization yet), resolve the
        # user's default organization from the API.
        if config.get("org") is None:
            config.override_locally("org", await _resolve_default_org())

        return await func(*args, **kwargs)

    return wrapper
