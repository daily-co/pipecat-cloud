#
# Copyright (c) 2025, Daily
#
# SPDX-License-Identifier: BSD 2-Clause License
#

"""Telephony: the organization's phone numbers and the agents their calls reach.

A number reaches an agent through its dial-in configuration, which sends each
call to the agent's dial-in webhook. The API owns the rules: which numbers and
agents belong to the organization, which existing configuration a change may
replace, and which search filters combine. These commands send the request and
explain the answer.

Names that come from the command line or the API (agents, organizations, URLs)
are escaped before they reach the console, which would otherwise read their
brackets as markup.
"""

import re
import shlex
from typing import NoReturn

import questionary
import typer
from rich.markup import escape
from rich.table import Table

from pipecatcloud._utils import console_utils
from pipecatcloud._utils.async_utils import synchronizer
from pipecatcloud._utils.auth_utils import requires_login
from pipecatcloud._utils.console_utils import console
from pipecatcloud.api import TELEPHONY_NUMBERS_CAPABILITY
from pipecatcloud.cli import PIPECAT_CLI_NAME
from pipecatcloud.cli.api import API
from pipecatcloud.cli.config import config

# A plus, then the country code and number: 7 to 15 digits, the first not 0.
# The API takes the same shape.
_E164 = re.compile(r"\+[1-9][0-9]{6,14}")

# The API's error codes for these routes. A refusal from the routes themselves
# carries one; a 404 or 401 without one comes from in front of them (see `_fail`).
_CODE_PREFIX = "TELEPHONY-"
NUMBER_NOT_FOUND = "TELEPHONY-NUMBER-NOT-FOUND"
AGENT_NOT_FOUND = "TELEPHONY-AGENT-NOT-FOUND"
NO_BINDING = "TELEPHONY-NO-BINDING"
CUSTOM_WEBHOOK = "TELEPHONY-CUSTOM-WEBHOOK"
PIN_DIALIN = "TELEPHONY-PIN-DIALIN"
NUMBER_UNAVAILABLE = "TELEPHONY-NUMBER-UNAVAILABLE"
PURCHASE_UNCONFIRMED = "TELEPHONY-PURCHASE-UNCONFIRMED"
RATE_LIMITED = "TELEPHONY-RATE-LIMITED"

UNSUPPORTED = "This Pipecat Cloud API does not support telephony commands yet."

# The API names a field by its own key; the CLI's name for it is the flag, or
# the argument for the two that are positional.
_FIELD_ARGUMENTS = {"agent": "AGENT", "number": "NUMBER"}

_NUMBERS_CMD = f"{PIPECAT_CLI_NAME} telephony numbers"

telephony_cli = typer.Typer(
    name="telephony",
    help="Phone numbers that send calls to your agents",
    no_args_is_help=True,
)
numbers_cli = typer.Typer(
    name="numbers",
    help="Phone numbers: list, search, buy and release them, and bind them to agents\n\n"
    "--force skips the confirmation that bind, unbind, buy and release ask for, "
    "including for a change that removes or replaces a custom webhook URL or PIN "
    "dial-in configuration.",
    no_args_is_help=True,
)
telephony_cli.add_typer(numbers_cli)


def _phone_number(value: str | None) -> str | None:
    """Check a phone number argument. Typer's own wording for a bad value
    changes between releases, so the message is this CLI's."""
    if value is None:
        # Shell completion parses without the required arguments.
        return value
    value = value.strip()
    if not _E164.fullmatch(value):
        raise typer.BadParameter(
            f"{value!r} is not an E.164 phone number. Write it as a plus sign, the "
            "country code and the number, with no spaces, e.g. +15551234567."
        )
    return value


def _org_option():
    return typer.Option(
        None,
        "--organization",
        "-o",
        help="Organization to use (defaults to the active organization)",
    )


def _number_argument(help_text: str = "Phone number in E.164 format, e.g. +15551234567"):
    return typer.Argument(..., callback=_phone_number, help=help_text)


def _org_flag(organization: str | None) -> str:
    """The `-o` a suggested command needs to reach the same organization as the
    one that suggests it. Empty when the active organization was used."""
    return f" -o {shlex.quote(organization)}" if organization else ""


def _field_name(field: str) -> str:
    if field in _FIELD_ARGUMENTS:
        return _FIELD_ARGUMENTS[field]
    return "--" + re.sub(r"(?<!^)(?=[A-Z])", "-", field).lower()


def _issue_lines(body: dict) -> list[str]:
    """One line per field the API refused, named as the CLI names it. The API
    writes these messages for people; its top-level message names no field."""
    err = body.get("err")
    issues = err.get("issues") if isinstance(err, dict) else None
    if not isinstance(issues, list):
        return []
    lines = []
    for issue in issues:
        if not isinstance(issue, dict):
            continue
        message = str(issue.get("message") or "")
        path = issue.get("path")
        fields = [p for p in path if isinstance(p, str)] if isinstance(path, list) else []
        lines.append(f"{_field_name(fields[-1])}: {message}" if fields else message)
    return lines


def _fail(
    error,
    org: str | None,
    messages: dict[str, str] | None = None,
    hints: dict[str, str] | None = None,
    no_answer: str | None = None,
) -> NoReturn:
    """Report a refused telephony request and exit 1.

    `messages` replaces the API's message for a code where the CLI can say
    more (it knows the number, agent and organization); `hints` adds the next
    step for a code; `no_answer` replaces the generic message when the request
    got no answer, or a gateway's, for a write that may have happened anyway.
    In JSON mode the error object goes to stdout, with the same message a
    person would read, and the rest to stderr.
    """
    body: dict = (
        dict(error) if isinstance(error, dict) else {"error": str(error) if error else None}
    )
    code = str(body.get("code") or "")
    hint = (hints or {}).get(code)
    issues = _issue_lines(body)
    # A server with these routes names the capability on every answer from
    # them, the organization check in front of them included. So a 404 without
    # a telephony code is an older server when the capability is missing, and
    # the organization check when it is present; so is a 401 that carries it,
    # since a 401 for a missing or bad login is answered before the routes.
    offers = API.last_response_offers(TELEPHONY_NUMBERS_CAPABILITY)
    untyped_404 = API.error_status == 404 and not code.startswith(_CODE_PREFIX)
    # Whether the message is the CLI's own account of what happened, shown as
    # an error, rather than the API's refusal shown as one.
    own_message = True
    unauthorized = False

    # A write may have been carried out when it got no answer, and when a
    # gateway in front of the API answered for it with a 502 or 504. The API's
    # own answers name the capability, so a 502 that does is the API's, and
    # its message stands: the API types the outcomes it couldn't confirm. A
    # 503 is left out: it usually means the request was turned away before
    # anything happened. A request that never left keeps the client's own
    # "could not reach" message, which names the failure: it cannot have been
    # carried out.
    unanswered = API.no_response() or (
        not offers and not code.startswith(_CODE_PREFIX) and API.error_status in (502, 504)
    )
    if no_answer and unanswered and not API.request_never_sent:
        body["error"] = no_answer
        hint = None
    elif untyped_404 and not offers:
        body["error"] = UNSUPPORTED
    elif (untyped_404 or code == "401") and offers:
        body["error"] = f"Organization '{org}' was not found, or you don't have access to it."
        hint = f"See your organizations with: {PIPECAT_CLI_NAME} organizations list"
    elif code == "401":
        unauthorized = True
    else:
        own_message = False
        if messages and code in messages:
            body["error"] = messages[code]
        if code == RATE_LIMITED:
            # The CLI never retries on its own; it says when a retry can work.
            wait = API.error_retry_after_seconds()
            if wait is None:
                hint = "Try again later."
            else:
                body["retryAfter"] = wait
                hint = f"Try again in {wait} second{'' if wait == 1 else 's'}."
    message = str(body.get("error") or "")

    if console.json_output:
        console.output_json({"error": body})

    # The message can carry text from the API, such as a webhook URL, which
    # must print as written rather than be read as console markup.
    if unauthorized:
        console.unauthorized()
    elif own_message:
        console.error(escape(message))
    else:
        text = "\n".join([message, *issues])
        console.api_error({**body, "error": escape(text)})
    if hint:
        console.print(escape(hint))
    raise typer.Exit(1)


def _no_answer(action: str, organization: str | None) -> str:
    return (
        f"The {action} got no answer from Pipecat Cloud, so it may have gone through. "
        f"Check with {_NUMBERS_CMD} list{_org_flag(organization)} before you try again."
    )


def _number_messages(number: str, org: str | None) -> dict[str, str]:
    return {NUMBER_NOT_FOUND: f"Organization '{org}' has no phone number {number}."}


def _number_hints(organization: str | None) -> dict[str, str]:
    return {
        NUMBER_NOT_FOUND: "See the organization's numbers with: "
        f"{_NUMBERS_CMD} list{_org_flag(organization)}"
    }


async def _confirm(question: str) -> None:
    """Ask before a purchase or a release; --force skips the question. A
    script gets no question: JSON output, and input that is not a terminal,
    both need --force."""
    if console.json_output:
        console.error(
            "Confirmation required, and --output json does not prompt.\n"
            "Pass [bold]--force[/bold] to run non-interactively."
        )
        raise typer.Exit(2)
    console.require_interactive("--force")
    if not await questionary.confirm(question, default=False).ask_async():
        console.cancel()
        raise typer.Exit(1)


async def _confirm_override(error, questions: dict[str, str]) -> bool:
    """Ask whether to repeat a bind or unbind that the API refused because it
    would replace or remove a custom webhook URL or a PIN dial-in
    configuration, which these commands can't restore. `questions` holds the
    question for each refusal code that may be overridden.

    True: the user said yes, so repeat the request with force. False: report
    the refusal as it is, with its hint to pass --force. That is the answer for
    any other refusal, and wherever nobody can be asked: JSON output, and input
    that is not a terminal. A no cancels the command.
    """
    body = error if isinstance(error, dict) else {}
    question = questions.get(str(body.get("code") or ""))
    if question is None or console.json_output or not console_utils.stdin_is_interactive():
        return False
    # The API's message names what is there now; the question, what happens to it.
    message = str(body.get("error") or "")
    if message:
        console.print(f"[yellow]{escape(message)}[/yellow]")
    if not await questionary.confirm(question, default=False).ask_async():
        console.cancel()
        raise typer.Exit(1)
    return True


def _binding_text(phone_number: dict) -> str:
    """What a number's calls reach, in one cell."""
    dialin = phone_number.get("dialin")
    if not dialin:
        return "none"
    binding = dialin.get("binding") or {}
    kind = binding.get("kind")
    if kind == "agent":
        agent = binding.get("agent") or ""
        if binding.get("agentExists") is False:
            return f"agent: {agent} (agent missing)"
        return f"agent: {agent}"
    if kind == "webhook":
        return f"webhook: {binding.get('url') or ''}"
    if kind == "pin":
        return "PIN dial-in"
    # A kind this CLI does not know yet: name what the API sent rather than
    # filing it under one it does.
    return str(kind or dialin.get("type") or "unknown")


def _removed_text(phone_number: dict) -> str:
    """What a release removed with the number. A webhook goes unnamed: its URL
    can carry a token, and this line may be read in a CI log."""
    binding = (phone_number.get("dialin") or {}).get("binding") or {}
    kind = binding.get("kind")
    if kind == "agent":
        return f"Removed its binding to agent '{binding.get('agent') or ''}'."
    if kind == "webhook":
        return "Removed its binding to a custom webhook."
    if kind == "pin":
        return "Removed its PIN dial-in configuration."
    return "Removed its dial-in configuration."


def _print_rows(headers: list[str], rows: list[tuple]) -> None:
    if not console.rich_output:
        console.print_records(headers, rows)
        return
    table = Table(show_header=True, header_style="bold")
    for header in headers:
        table.add_column(header)
    for row in rows:
        table.add_row(*(escape(str(cell)) for cell in row))
    console.print(table)


@numbers_cli.command(
    name="list",
    help="List the organization's phone numbers and the agent or webhook each one's calls reach.",
)
@synchronizer.create_blocking
@requires_login
async def list_numbers(organization: str = _org_option()):
    org = organization or config.get("org")

    with console.status("[dim]Fetching phone numbers...[/dim]", spinner="dots"):
        data, error = await API.bubble_error().telephony_numbers(org=org)
    if error:
        _fail(error, org)

    numbers = (data or {}).get("data") or []
    if console.json_output:
        console.output_json(
            {"phoneNumbers": numbers, "total": (data or {}).get("total", len(numbers))}
        )
        return
    if not numbers:
        console.print("[yellow]No phone numbers[/yellow]")
        console.print(
            escape(
                f"Find one to buy with: {_NUMBERS_CMD} search --area-code <area code>"
                f"{_org_flag(organization)}"
            )
        )
        return

    rows = [
        (
            str(n.get("number") or ""),
            str(n.get("id") or ""),
            _binding_text(n),
            str((n.get("dialin") or {}).get("namePrefix") or ""),
        )
        for n in numbers
    ]
    _print_rows(["Number", "ID", "Binding", "Name prefix"], rows)


@numbers_cli.command(
    name="bind",
    help="Bind a phone number to an agent, so calls to the number start a session "
    "with the agent. A number bound to another agent is rebound. Replacing a custom "
    "webhook URL asks for confirmation unless --force is passed. A number with PIN "
    "dial-in must be unbound first.",
)
@synchronizer.create_blocking
@requires_login
async def bind_number(
    number: str = _number_argument(),
    agent: str = typer.Argument(..., help="Name of the agent that answers the calls"),
    name_prefix: str = typer.Option(
        None,
        "--name-prefix",
        help="Friendly name for the number's dial-in configuration. A new binding "
        "defaults to the formatted number; a rebind keeps the current name unless "
        "this is set.",
    ),
    force: bool = typer.Option(
        False,
        "--force",
        "-f",
        help="Bind without asking for confirmation, even to replace a custom webhook URL",
    ),
    organization: str = _org_option(),
):
    org = organization or config.get("org")
    org_flag = _org_flag(organization)

    async def bind(force: bool):
        with console.status(
            f"[dim]Binding {number} to agent '{escape(agent)}'...[/dim]", spinner="dots"
        ):
            return await API.bubble_error().telephony_number_bind(
                org=org, number=number, agent=agent, name_prefix=name_prefix, force=force
            )

    data, error = await bind(force)
    # PIN dial-in is not offered: binding can't replace it, so the refusal's
    # hint, to unbind first, stands.
    if (
        error
        and not force
        and await _confirm_override(
            error,
            {
                CUSTOM_WEBHOOK: f"Replace the custom webhook with agent '{agent}'? "
                "The CLI can't restore the webhook URL."
            },
        )
    ):
        data, error = await bind(True)
    if error:
        _fail(
            error,
            org,
            messages={
                **_number_messages(number, org),
                AGENT_NOT_FOUND: f"Agent '{agent}' does not exist in organization '{org}'.",
            },
            hints={
                **_number_hints(organization),
                AGENT_NOT_FOUND: "See the organization's agents with: "
                f"{PIPECAT_CLI_NAME} project list --all{org_flag}",
                CUSTOM_WEBHOOK: f"Pass --force to replace it with agent '{agent}'.",
                PIN_DIALIN: "Remove the PIN dial-in configuration first with: "
                f"{_NUMBERS_CMD} unbind {number} --force{org_flag}",
            },
        )

    data = data or {}
    if console.json_output:
        console.output_json(data)
        return

    result = data.get("result")
    if result == "unchanged":
        console.success(f"{number} is already bound to agent '{escape(agent)}'. Nothing changed.")
    elif result == "updated":
        console.success(f"Rebound {number} to agent '{escape(agent)}'.")
    else:
        console.success(f"Bound {number} to agent '{escape(agent)}'.")


@numbers_cli.command(
    name="unbind",
    help="Remove a phone number's dial-in configuration, so its calls no longer reach "
    "an agent. The number stays in the organization. Removing a custom webhook URL or "
    "PIN dial-in configuration asks for confirmation unless --force is passed.",
)
@synchronizer.create_blocking
@requires_login
async def unbind_number(
    number: str = _number_argument(),
    force: bool = typer.Option(
        False,
        "--force",
        "-f",
        help="Unbind without asking for confirmation, even to remove a custom webhook URL "
        "or PIN dial-in configuration",
    ),
    organization: str = _org_option(),
):
    org = organization or config.get("org")

    async def unbind(force: bool):
        with console.status(f"[dim]Unbinding {number}...[/dim]", spinner="dots"):
            return await API.bubble_error().telephony_number_unbind(
                org=org, number=number, force=force
            )

    data, error = await unbind(force)
    if (
        error
        and not force
        and await _confirm_override(
            error,
            {
                CUSTOM_WEBHOOK: "Remove the custom webhook? The CLI can't restore the webhook URL.",
                PIN_DIALIN: "Remove the PIN dial-in configuration? The CLI can't restore it.",
            },
        )
    ):
        data, error = await unbind(True)
    if error:
        _fail(
            error,
            org,
            messages={
                **_number_messages(number, org),
                NO_BINDING: f"{number} has no dial-in configuration, so there is nothing to "
                "unbind.",
            },
            hints={
                **_number_hints(organization),
                CUSTOM_WEBHOOK: "Pass --force to remove it.",
                PIN_DIALIN: "Pass --force to remove it.",
            },
        )

    if console.json_output:
        console.output_json(data or {})
        return
    console.success(f"Unbound {number}. The number stays in organization '{escape(str(org))}'.")


@numbers_cli.command(
    name="search",
    help="Search the phone numbers available to buy. With no filter, it lists a sample "
    "of them. Filter by --area-code or --region (not both), by one digit pattern "
    "(--contains, --starts-with or --ends-with), or by a pattern with either. A region "
    "search can also name a --city, but then takes no pattern.",
)
@synchronizer.create_blocking
@requires_login
async def search_numbers(
    area_code: str = typer.Option(
        None, "--area-code", help="Three-digit area code, e.g. 415. Not with --region."
    ),
    region: str = typer.Option(
        None,
        "--region",
        help="Two-letter state or province code, e.g. CA (either case). Not with --area-code.",
    ),
    city: str = typer.Option(
        None,
        "--city",
        help="City, e.g. 'San Francisco'. Needs --region. Not with a digit pattern.",
    ),
    contains: str = typer.Option(
        None,
        "--contains",
        help="3 to 7 digits the number contains. Not with --starts-with, --ends-with or --city.",
    ),
    starts_with: str = typer.Option(
        None,
        "--starts-with",
        help="3 to 7 digits the number starts with. Not with --contains, --ends-with or --city.",
    ),
    ends_with: str = typer.Option(
        None,
        "--ends-with",
        help="3 to 7 digits the number ends with. Not with --contains, --starts-with or --city.",
    ),
    organization: str = _org_option(),
):
    org = organization or config.get("org")

    with console.status("[dim]Searching available phone numbers...[/dim]", spinner="dots"):
        data, error = await API.bubble_error().telephony_available_numbers(
            org=org,
            area_code=area_code,
            region=region,
            city=city,
            contains=contains,
            starts_with=starts_with,
            ends_with=ends_with,
        )
    if error:
        _fail(error, org)

    available = (data or {}).get("data") or []
    if console.json_output:
        console.output_json({"availablePhoneNumbers": available})
        return
    if not available:
        console.print("[yellow]No available phone numbers match[/yellow]")
        return
    rows = [(str(n.get("number") or ""), str(n.get("region") or "")) for n in available]
    _print_rows(["Number", "Region"], rows)
    if console.rich_output:
        # Plain output is read by scripts, so it stays the rows alone.
        console.print(escape(f"Buy one with: {_NUMBERS_CMD} buy <number>{_org_flag(organization)}"))


@numbers_cli.command(
    name="buy",
    help="Buy a phone number for the organization; search finds the available ones. "
    "Phone numbers are billed monthly to the organization, and a number can't be "
    "released for 14 days after it is bought. Asks for "
    "confirmation unless --force is passed.",
)
@synchronizer.create_blocking
@requires_login
async def buy_number(
    number: str = _number_argument("Phone number to buy, in E.164 format, e.g. +15551234567"),
    force: bool = typer.Option(False, "--force", "-f", help="Buy without asking for confirmation"),
    organization: str = _org_option(),
):
    org = organization or config.get("org")
    org_flag = _org_flag(organization)

    if not force:
        await _confirm(
            f"Buy {number} for organization '{org}'? "
            "Phone numbers are billed monthly to the organization, and a number "
            "can't be released for 14 days after it is bought."
        )

    with console.status(f"[dim]Buying {number}...[/dim]", spinner="dots"):
        data, error = await API.bubble_error().telephony_number_buy(org=org, number=number)
    if error:
        _fail(
            error,
            org,
            hints={
                NUMBER_UNAVAILABLE: "Find an available number with: "
                f"{_NUMBERS_CMD} search --area-code <area code>{org_flag}",
                # The API's message already says the purchase may have gone
                # through; the hint is where to look. Buying the same number
                # again is safe, so no other number is suggested.
                PURCHASE_UNCONFIRMED: "See the organization's numbers with: "
                f"{_NUMBERS_CMD} list{org_flag}",
            },
            no_answer=_no_answer("purchase", organization),
        )

    data = data or {}
    if console.json_output:
        console.output_json(data)
        return
    bought = data.get("number") or number
    if data.get("alreadyOwned"):
        console.success(
            f"Organization '{escape(str(org))}' already owns {escape(str(bought))}, "
            "so nothing was bought."
        )
        return
    console.success(f"Bought {escape(str(bought))} for organization '{escape(str(org))}'.")
    console.print(
        escape(f"Bind it to an agent with: {_NUMBERS_CMD} bind {bought} <agent>{org_flag}")
    )


@numbers_cli.command(
    name="release",
    help="Release one of the organization's phone numbers. Its binding, if it has one, "
    "is removed with it. A number bought in the last 14 days can't be released yet. "
    "Asks for confirmation unless --force is passed.",
)
@synchronizer.create_blocking
@requires_login
async def release_number(
    number: str = _number_argument(),
    force: bool = typer.Option(
        False, "--force", "-f", help="Release without asking for confirmation"
    ),
    organization: str = _org_option(),
):
    org = organization or config.get("org")

    if not force:
        await _confirm(
            f"Release {number} from organization '{org}'? Its binding, if it has one "
            "(an agent, a custom webhook or PIN dial-in), is removed with it. You may "
            "not be able to buy the number back."
        )

    with console.status(f"[dim]Releasing {number}...[/dim]", spinner="dots"):
        data, error = await API.bubble_error().telephony_number_release(org=org, number=number)
    if error:
        _fail(
            error,
            org,
            messages=_number_messages(number, org),
            hints=_number_hints(organization),
            no_answer=_no_answer("release", organization),
        )

    data = data or {}
    if console.json_output:
        console.output_json(data)
        return
    released = data.get("number") or number
    console.success(f"Released {escape(str(released))} from organization '{escape(str(org))}'.")
    if data.get("dialInConfigRemains"):
        # The API's message says how to remove what is left.
        remains = str(data.get("message") or "") or (
            "The number's dial-in configuration couldn't be removed."
        )
        console.print(f"[yellow]Warning: {escape(remains)}[/yellow]")
    elif data.get("dialin"):
        console.print(escape(_removed_text(data)))
