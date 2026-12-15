"""Tests for `pipecat cloud telephony numbers` and its API client methods.

Pins what scripts and people rely on: the request each command sends (a
number's "+" goes in the path as %2B), one JSON object on stdout in JSON mode,
the API's typed refusals turned into the next step to take, a 404 without a
telephony code read as a server that lacks the routes, and no purchase, no
release, and no change that removes or replaces a custom webhook or PIN dial-in
without a confirmation or --force.
"""

import json
import re
import sys
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import aiohttp
import pytest
import typer
import typer.main
import yarl
from aiohttp.client_reqrep import ConnectionKey
from typer.testing import CliRunner

# Import from source, not installed package
sys.path.insert(0, str(Path(__file__).parent.parent / "src"))

from pipecatcloud._utils.console_utils import console
from pipecatcloud.api import _API, TELEPHONY_NUMBERS_CAPABILITY
from pipecatcloud.cli.commands.telephony import _phone_number
from pipecatcloud.cli.entry_point import entrypoint_cli_typer

runner = CliRunner()

NUMBER = "+15551234567"
ENCODED = "%2B15551234567"
UNSUPPORTED = "This Pipecat Cloud API does not support telephony commands yet."
ORG_NOT_FOUND = "Organization 'test-org' was not found, or you don't have access to it."

PHONE_NUMBERS = [
    {
        "id": "pn-agent",
        "number": "+15550000001",
        "createdAt": "2026-10-21T00:00:00.000Z",
        "dialin": {
            "configId": "cfg-1",
            "type": "pinless_dialin",
            "namePrefix": "Front desk",
            "binding": {"kind": "agent", "agent": "dialin", "agentExists": True},
        },
    },
    {
        "id": "pn-missing",
        "number": "+15550000002",
        "createdAt": "2026-10-21T00:00:00.000Z",
        "dialin": {
            "configId": "cfg-2",
            "type": "pinless_dialin",
            "binding": {"kind": "agent", "agent": "old-bot", "agentExists": False},
        },
    },
    {
        "id": "pn-webhook",
        "number": "+15550000003",
        "createdAt": "2026-10-21T00:00:00.000Z",
        "dialin": {
            "configId": "cfg-3",
            "type": "pinless_dialin",
            "binding": {"kind": "webhook", "url": "https://example.com/hook"},
        },
    },
    {
        "id": "pn-pin",
        "number": "+15550000004",
        "createdAt": "2026-10-21T00:00:00.000Z",
        "dialin": {"configId": "cfg-4", "type": "pin_dialin", "binding": {"kind": "pin"}},
    },
    # No name and no purchase date: Daily can omit both.
    {"id": "pn-none", "number": "+15550000005", "createdAt": None},
]

BOUND = {
    "id": "pn-1",
    "number": NUMBER,
    "createdAt": "2026-10-21T00:00:00.000Z",
    "dialin": {
        "configId": "cfg-1",
        "type": "pinless_dialin",
        "namePrefix": "(555) 123-4567",
        "binding": {"kind": "agent", "agent": "my-agent", "agentExists": True},
    },
}


def _refusal(code: str, message: str = "refused") -> dict:
    return {"error": message, "code": code}


@pytest.fixture
def api():
    """The commands' API client, with every request answered by the test."""
    mock_api = MagicMock()
    # The commands report errors themselves, so they call through bubble_error().
    mock_api.bubble_error.return_value = mock_api
    mock_api.error_status = None
    # A server with the telephony routes, unless a test says otherwise.
    mock_api.last_response_offers.return_value = True
    # Every request got an answer, unless a test says otherwise.
    mock_api.no_response.return_value = False
    mock_api.request_never_sent = False
    mock_api.error_retry_after_seconds.return_value = None
    with patch("pipecatcloud.cli.commands.telephony.API", mock_api):
        yield mock_api


def _fails(api, method: str, status: int, body: dict) -> None:
    setattr(api, method, AsyncMock(return_value=(None, body)))
    api.error_status = status


def run(*args: str, output: str = "json"):
    # JSON mode points the console singleton at this run's stderr. A test that
    # runs twice starts the second run from the console's defaults, as conftest
    # does between tests.
    console._explicit_output_mode = None
    console._file = None
    return runner.invoke(entrypoint_cli_typer, ["--output", output, "telephony", "numbers", *args])


# ---- API client ----


class TestTelephonyAPI:
    @pytest.fixture
    def client(self):
        return _API(token="test-token", is_cli=True)

    @pytest.mark.asyncio
    async def test_list_gets_the_phone_numbers(self, client):
        with patch.object(client, "_base_request", new_callable=AsyncMock) as request:
            request.return_value = {"data": [], "total": 0}
            data, error = await client.telephony_numbers(org="test-org")
        assert (data, error) == ({"data": [], "total": 0}, None)
        args, kwargs = request.call_args
        assert args[0] == "GET"
        assert args[1].endswith("/v1/organizations/test-org/telephony/phone-numbers")

    @pytest.mark.asyncio
    async def test_bind_puts_only_the_agent_by_default(self, client):
        with patch.object(client, "_base_request", new_callable=AsyncMock) as request:
            request.return_value = {"phoneNumber": BOUND, "result": "created"}
            await client.telephony_number_bind(org="test-org", number=NUMBER, agent="my-agent")
        args, kwargs = request.call_args
        assert args[0] == "PUT"
        assert args[1].endswith(
            f"/v1/organizations/test-org/telephony/phone-numbers/{ENCODED}/binding"
        )
        assert kwargs["json"] == {"agent": "my-agent"}

    @pytest.mark.asyncio
    async def test_bind_sends_name_prefix_and_force(self, client):
        with patch.object(client, "_base_request", new_callable=AsyncMock) as request:
            request.return_value = {}
            await client.telephony_number_bind(
                org="test-org", number=NUMBER, agent="my-agent", name_prefix="Desk", force=True
            )
        assert request.call_args.kwargs["json"] == {
            "agent": "my-agent",
            "namePrefix": "Desk",
            "force": True,
        }

    @pytest.mark.asyncio
    async def test_unbind_deletes_the_binding(self, client):
        with patch.object(client, "_base_request", new_callable=AsyncMock) as request:
            request.return_value = {"phoneNumber": {}}
            await client.telephony_number_unbind(org="test-org", number=NUMBER)
        args, kwargs = request.call_args
        assert args[0] == "DELETE"
        assert args[1].endswith(f"/telephony/phone-numbers/{ENCODED}/binding")
        assert kwargs["params"] == {"force": "false"}

    @pytest.mark.asyncio
    async def test_unbind_force_is_a_query_parameter(self, client):
        with patch.object(client, "_base_request", new_callable=AsyncMock) as request:
            request.return_value = {}
            await client.telephony_number_unbind(org="test-org", number=NUMBER, force=True)
        assert request.call_args.kwargs["params"] == {"force": "true"}

    @pytest.mark.asyncio
    async def test_search_sends_only_the_filters_given(self, client):
        with patch.object(client, "_base_request", new_callable=AsyncMock) as request:
            request.return_value = {"data": []}
            await client.telephony_available_numbers(
                org="test-org", region="CA", city="San Francisco", ends_with="1234"
            )
        args, kwargs = request.call_args
        assert args[0] == "GET"
        assert args[1].endswith("/v1/organizations/test-org/telephony/available-phone-numbers")
        assert kwargs["params"] == {"region": "CA", "city": "San Francisco", "endsWith": "1234"}

    @pytest.mark.asyncio
    async def test_search_names_every_filter_as_the_api_does(self, client):
        with patch.object(client, "_base_request", new_callable=AsyncMock) as request:
            request.return_value = {"data": []}
            await client.telephony_available_numbers(
                org="test-org",
                area_code="415",
                contains="555",
                starts_with="1415",
            )
        assert request.call_args.kwargs["params"] == {
            "areaCode": "415",
            "contains": "555",
            "startsWith": "1415",
        }

    @pytest.mark.asyncio
    async def test_search_without_filters_sends_no_query(self, client):
        with patch.object(client, "_base_request", new_callable=AsyncMock) as request:
            request.return_value = {"data": []}
            await client.telephony_available_numbers(org="test-org")
        assert request.call_args.kwargs["params"] is None

    @pytest.mark.asyncio
    async def test_buy_posts_the_number(self, client):
        with patch.object(client, "_base_request", new_callable=AsyncMock) as request:
            request.return_value = {"id": "pn-1", "number": NUMBER}
            data, _ = await client.telephony_number_buy(org="test-org", number=NUMBER)
        args, kwargs = request.call_args
        assert args[0] == "POST"
        assert args[1].endswith("/v1/organizations/test-org/telephony/phone-numbers")
        assert kwargs["json"] == {"number": NUMBER}
        assert data == {"id": "pn-1", "number": NUMBER}

    @pytest.mark.asyncio
    async def test_release_deletes_the_number(self, client):
        with patch.object(client, "_base_request", new_callable=AsyncMock) as request:
            request.return_value = {"id": "pn-1", "number": NUMBER}
            data, _ = await client.telephony_number_release(org="test-org", number=NUMBER)
        assert data == {"id": "pn-1", "number": NUMBER}
        args, _ = request.call_args
        assert args[0] == "DELETE"
        assert args[1].endswith(f"/v1/organizations/test-org/telephony/phone-numbers/{ENCODED}")

    @pytest.mark.asyncio
    async def test_plus_stays_encoded_on_the_wire(self, client):
        """aiohttp sends the URL through yarl, which must not turn %2B back
        into "+": a server could read a bare "+" in a path as a space."""
        with patch.object(client, "_base_request", new_callable=AsyncMock) as request:
            request.return_value = {}
            await client.telephony_number_bind(org="test-org", number=NUMBER, agent="a")
        assert f"/{ENCODED}/binding" in yarl.URL(request.call_args.args[1]).raw_path

    @pytest.mark.asyncio
    async def test_a_request_clears_the_last_capabilities(self, client):
        """A request that gets no answer must not borrow the capabilities of
        the one before it."""
        client.capabilities_header = TELEPHONY_NUMBERS_CAPABILITY
        with patch.object(client, "_base_request", new_callable=AsyncMock) as request:
            request.return_value = {}
            await client.telephony_numbers(org="test-org")
        assert client.capabilities_header is None
        assert not client.last_response_offers(TELEPHONY_NUMBERS_CAPABILITY)

    @pytest.mark.parametrize(
        ("header", "seconds"), [("30", 30), (" 5 ", 5), (None, None), ("soon", None)]
    )
    def test_error_retry_after_seconds(self, client, header, seconds):
        client.error_retry_after = header
        assert client.error_retry_after_seconds() == seconds

    @pytest.mark.parametrize(
        ("header", "offered"),
        [
            ("telephony-numbers", True),
            ("secrets-bulk-write, telephony-numbers", True),
            ("secrets-bulk-write", False),
            (None, False),
        ],
    )
    def test_last_response_offers_reads_the_header_list(self, client, header, offered):
        client.capabilities_header = header
        assert client.last_response_offers(TELEPHONY_NUMBERS_CAPABILITY) is offered


# ---- Phone number argument ----


class TestPhoneNumberArgument:
    @pytest.mark.parametrize("value", [NUMBER, "+442071234567", "+911234567890123"])
    def test_accepts_e164(self, value):
        assert _phone_number(value) == value

    def test_strips_surrounding_space(self):
        assert _phone_number(f" {NUMBER} ") == NUMBER

    @pytest.mark.parametrize(
        "value",
        [
            "15551234567",
            "+05551234567",
            "+1555",
            "+1 555 123 4567",
            "+1-555-123-4567",
            "+1234567890123456",
        ],
    )
    def test_rejects_anything_else_in_its_own_words(self, value):
        with pytest.raises(typer.BadParameter) as excinfo:
            _phone_number(value)
        assert "is not an E.164 phone number" in str(excinfo.value)
        assert "+15551234567" in str(excinfo.value)

    @pytest.mark.parametrize(
        "args",
        [
            ["bind", "5551234567", "my-agent"],
            ["unbind", "+1555"],
            ["buy", "15551234567", "--force"],
            ["release", "+1 555 123 4567", "--force"],
        ],
    )
    def test_commands_refuse_a_bad_number_before_any_request(self, api, args):
        for method in (
            "telephony_number_bind",
            "telephony_number_unbind",
            "telephony_number_buy",
            "telephony_number_release",
        ):
            setattr(api, method, AsyncMock(return_value=({}, None)))
        result = run(*args)
        # A usage error. Typer's own framing of it varies by release, so only
        # the exit code is pinned here; the wording is pinned above.
        assert result.exit_code == 2
        for method in (
            api.telephony_number_bind,
            api.telephony_number_unbind,
            api.telephony_number_buy,
            api.telephony_number_release,
        ):
            method.assert_not_awaited()


# ---- list ----


class TestList:
    def test_json_is_one_object_with_every_number(self, api):
        api.telephony_numbers = AsyncMock(
            return_value=({"data": PHONE_NUMBERS, "total": len(PHONE_NUMBERS)}, None)
        )
        result = run("list")
        assert result.exit_code == 0
        assert json.loads(result.stdout) == {"phoneNumbers": PHONE_NUMBERS, "total": 5}
        api.telephony_numbers.assert_awaited_once_with(org="test-org")

    def test_json_empty(self, api):
        api.telephony_numbers = AsyncMock(return_value=({"data": [], "total": 0}, None))
        result = run("list")
        assert result.exit_code == 0
        assert json.loads(result.stdout) == {"phoneNumbers": [], "total": 0}

    def test_organization_option(self, api):
        api.telephony_numbers = AsyncMock(return_value=({"data": [], "total": 0}, None))
        result = run("list", "-o", "other-org")
        assert result.exit_code == 0
        api.telephony_numbers.assert_awaited_once_with(org="other-org")

    def test_plain_rows_name_each_binding(self, api):
        api.telephony_numbers = AsyncMock(return_value=({"data": PHONE_NUMBERS, "total": 5}, None))
        result = run("list", output="plain")
        assert result.exit_code == 0
        # Plain output opens with the status line; the table follows it.
        lines = result.output.splitlines()
        lines = lines[lines.index("Number\tID\tBinding\tName prefix") + 1 :]
        assert lines == [
            "+15550000001\tpn-agent\tagent: dialin\tFront desk",
            "+15550000002\tpn-missing\tagent: old-bot (agent missing)\t",
            "+15550000003\tpn-webhook\twebhook: https://example.com/hook\t",
            "+15550000004\tpn-pin\tPIN dial-in\t",
            "+15550000005\tpn-none\tnone\t",
        ]

    def test_plain_shows_a_binding_kind_it_does_not_know(self, api):
        number = {
            "id": "pn-x",
            "number": "+15550000009",
            "dialin": {"configId": "c", "type": "pinless_dialin", "binding": {"kind": "sip"}},
        }
        api.telephony_numbers = AsyncMock(return_value=({"data": [number], "total": 1}, None))
        result = run("list", output="plain")
        assert result.output.splitlines()[-1] == "+15550000009\tpn-x\tsip\t"

    def test_rich_table(self, api):
        api.telephony_numbers = AsyncMock(return_value=({"data": PHONE_NUMBERS, "total": 5}, None))
        result = run("list", output="rich")
        assert result.exit_code == 0
        for text in ("+15550000001", "agent: dialin", "agent missing", "PIN dial-in", "none"):
            assert text in result.output

    def test_empty_says_so(self, api):
        api.telephony_numbers = AsyncMock(return_value=({"data": [], "total": 0}, None))
        result = run("list", output="plain")
        assert result.exit_code == 0
        assert "No phone numbers" in result.output
        assert "telephony numbers search" in result.output


# ---- Errors every command shares ----


class TestErrors:
    @pytest.mark.parametrize(
        "body",
        [
            # An older API's catch-all route, and a proxy's non-JSON 404 as
            # _base_request records it.
            {"error": "Not found", "code": "404"},
            {"error": "Not Found", "code": "404"},
        ],
    )
    def test_404_without_the_capability_is_an_older_server_json(self, api, body):
        _fails(api, "telephony_numbers", 404, body)
        api.last_response_offers.return_value = False
        result = run("list")
        assert result.exit_code == 1
        assert json.loads(result.stdout) == {"error": {"code": "404", "error": UNSUPPORTED}}
        api.last_response_offers.assert_called_with(TELEPHONY_NUMBERS_CAPABILITY)

    def test_404_without_the_capability_is_an_older_server_plain(self, api):
        _fails(api, "telephony_number_bind", 404, {"error": "Not found", "code": "404"})
        api.last_response_offers.return_value = False
        result = run("bind", NUMBER, "my-agent", output="plain")
        assert result.exit_code == 1
        assert UNSUPPORTED in result.output
        assert "organization" not in result.output.lower()

    def test_404_with_the_capability_is_the_organization_json(self, api):
        _fails(api, "telephony_numbers", 404, {"error": "Not found", "code": "404"})
        result = run("list")
        assert result.exit_code == 1
        assert json.loads(result.stdout) == {"error": {"code": "404", "error": ORG_NOT_FOUND}}

    def test_404_with_the_capability_is_the_organization_plain(self, api):
        _fails(api, "telephony_number_unbind", 404, {"error": "Not found", "code": "404"})
        result = run("unbind", NUMBER, "-o", "test-org", output="plain")
        assert result.exit_code == 1
        assert ORG_NOT_FOUND in result.output
        assert "organizations list" in result.output
        assert "does not support telephony" not in result.output

    def test_typed_404_ignores_the_capability(self, api):
        """A telephony code settles it, whatever the header says."""
        _fails(api, "telephony_number_unbind", 404, _refusal("TELEPHONY-NO-BINDING"))
        api.last_response_offers.return_value = False
        result = run("unbind", NUMBER, output="plain")
        assert result.exit_code == 1
        assert "has no dial-in configuration" in result.output
        assert "does not support telephony" not in result.output

    @pytest.mark.parametrize(
        ("method", "args", "status", "body"),
        [
            (
                "telephony_numbers",
                ["list"],
                502,
                {"error": "The phone number service did not answer.", "code": "502"},
            ),
            (
                "telephony_available_numbers",
                ["search", "--area-code", "415"],
                503,
                _refusal("TELEPHONY-SEARCH-UNAVAILABLE", "Number search is unavailable."),
            ),
            # Binding again is safe, so a gateway's answer stands.
            (
                "telephony_number_bind",
                ["bind", NUMBER, "my-agent"],
                504,
                {"error": "Gateway Timeout", "code": "504"},
            ),
            (
                "telephony_number_bind",
                ["bind", NUMBER, "my-agent"],
                409,
                _refusal(
                    "TELEPHONY-BINDING-CHANGED",
                    "The number's configuration changed while we were updating it; "
                    "run the command again.",
                ),
            ),
        ],
    )
    def test_other_errors_pass_through_unchanged(self, api, method, args, status, body):
        _fails(api, method, status, body)
        result = run(*args)
        assert result.exit_code == 1
        assert json.loads(result.stdout) == {"error": body}
        result = run(*args, output="plain")
        assert body["error"] in result.output

    def test_unauthorized(self, api):
        """A 401 without the capability comes from the login check in front of
        every organization route: the token is missing or bad."""
        _fails(api, "telephony_numbers", 401, {"error": "Unauthorized", "code": "401"})
        api.last_response_offers.return_value = False
        result = run("list", output="plain")
        assert result.exit_code == 1
        assert "auth login" in result.output

    def test_401_with_the_capability_is_the_organization(self, api):
        """A signed-in user outside the organization: logging in again would
        not help."""
        _fails(api, "telephony_numbers", 401, {"error": "Unauthorized", "code": "401"})
        result = run("list", output="plain")
        assert result.exit_code == 1
        assert ORG_NOT_FOUND in result.output
        assert "organizations list" in result.output
        assert "auth login" not in result.output
        result = run("list")
        assert json.loads(result.stdout) == {"error": {"code": "401", "error": ORG_NOT_FOUND}}

    def test_field_issues_name_the_flag(self, api):
        body = {
            "error": "Invalid parameters",
            "code": "400",
            "err": {
                "issues": [
                    {"path": ["areaCode"], "message": "Expected a 3-digit area code"},
                    {"path": ["startsWith"], "message": "Expected 3 to 7 digits"},
                ],
                "name": "ZodError",
            },
        }
        _fails(api, "telephony_available_numbers", 400, body)
        result = run("search", "--area-code", "41", "--starts-with", "12", output="plain")
        assert result.exit_code == 1
        assert "--area-code: Expected a 3-digit area code" in result.output
        assert "--starts-with: Expected 3 to 7 digits" in result.output
        # Scripts get the API's body as it is.
        result = run("search", "--area-code", "41", "--starts-with", "12")
        assert json.loads(result.stdout) == {"error": body}

    def test_field_issues_name_arguments_and_options_of_bind(self, api):
        body = {
            "error": "Invalid parameters",
            "code": "400",
            "err": {
                "issues": [
                    {"path": ["agent"], "message": "Expected an agent name"},
                    {"path": ["namePrefix"], "message": "Too small"},
                    {"path": [], "message": "Something about the whole body"},
                ]
            },
        }
        _fails(api, "telephony_number_bind", 400, body)
        result = run("bind", NUMBER, "My_Agent", "--name-prefix", " ", output="plain")
        assert "AGENT: Expected an agent name" in result.output
        assert "--name-prefix: Too small" in result.output
        assert "Something about the whole body" in result.output

    def test_no_payment_method_is_shown_as_every_command_shows_it(self, api):
        """400 PCC-1004 reads as it does on a session start: the API's message,
        its code, and the error-codes docs link."""
        message = (
            "Billing credentials not set. Please set billing credentials via the "
            "Pipecat Cloud dashboard."
        )
        _fails(api, "telephony_numbers", 400, _refusal("PCC-1004", message))
        result = run("list", output="plain")
        assert result.exit_code == 1
        assert message in result.output
        assert "PCC-1004" in result.output
        assert "error-codes#pcc-1004" in result.output

    def test_markup_in_an_api_message_prints_as_written(self, api):
        """A closing tag in text from the API must not reach the console as
        markup: rich raises on it, and the user gets a traceback."""
        message = f"{NUMBER} is bound to the custom webhook https://example.com/[/a]/hook."
        for output in ("plain", "rich"):
            _fails(api, "telephony_number_bind", 409, _refusal("TELEPHONY-CUSTOM-WEBHOOK", message))
            result = run("bind", NUMBER, "my-agent", output=output)
            assert result.exit_code == 1, result.output
            assert "[/a]" in result.output

    @pytest.mark.parametrize(
        ("method", "args"),
        [
            ("telephony_numbers", ["list"]),
            ("telephony_number_bind", ["bind", NUMBER, "my-agent"]),
            ("telephony_number_unbind", ["unbind", NUMBER]),
            ("telephony_number_release", ["release", NUMBER, "--force"]),
        ],
    )
    def test_not_configured(self, api, method, args):
        """Every command the API refuses while its public URL is unset shows
        the refusal the same way: the API's message, its code and the docs link."""
        message = "Binding phone numbers to agents isn't available on this server."
        body = _refusal("TELEPHONY-NOT-CONFIGURED", message)
        _fails(api, method, 503, body)
        result = run(*args, output="plain")
        assert result.exit_code == 1
        assert message in result.output
        assert "TELEPHONY-NOT-CONFIGURED" in result.output
        assert "error-codes#telephony-not-configured" in result.output
        assert "may have gone through" not in result.output
        result = run(*args)
        assert result.exit_code == 1
        assert json.loads(result.stdout) == {"error": body}


class TestRealClient:
    """Through the real client: bubble_error keeps the default error report
    from printing a second JSON object, and the status it records is the one
    the commands read."""

    @staticmethod
    def _client_answering(
        status: int,
        body: dict,
        capabilities: str | None = None,
        retry_after: str | None = None,
    ) -> _API:
        client = _API(token="test-token", is_cli=True)
        client.telephony_numbers_calls = 0  # type: ignore[attr-defined]

        async def refuse(method, url, **kwargs):
            # As _base_request records a refusal: the headers, the status, the body.
            client.telephony_numbers_calls += 1  # type: ignore[attr-defined]
            client.capabilities_header = capabilities
            client.error_status = status
            client.error_retry_after = retry_after
            client.error = body
            raise RuntimeError(f"HTTP {status}")

        client._base_request = refuse  # type: ignore[method-assign]
        return client

    @staticmethod
    def _client_without_answer(
        error: BaseException | None = None, reading_the_answer: bool = True
    ) -> _API:
        client = _API(token="test-token", is_cli=True)
        failure = error or TimeoutError()

        async def lose(method, url, **kwargs):
            # As _base_request records a request that got no answer: by default
            # one whose answer stopped part way through.
            client._record_unread_answer(failure, reading_the_answer=reading_the_answer)
            raise failure

        client._base_request = lose  # type: ignore[method-assign]
        return client

    @pytest.mark.parametrize(
        ("args", "action"),
        [(["buy", NUMBER, "--force"], "purchase"), (["release", NUMBER, "--force"], "release")],
    )
    def test_a_write_with_no_answer_may_have_happened(self, args, action):
        with patch("pipecatcloud.cli.commands.telephony.API", self._client_without_answer()):
            result = run(*args)
        assert result.exit_code == 1
        assert json.loads(result.stdout) == {
            "error": {
                "error": f"The {action} got no answer from Pipecat Cloud, so it may have gone "
                "through. Check with pipecat cloud telephony numbers list before you try again."
            }
        }

    def test_a_timeout_after_sending_may_have_happened(self):
        """A request timed out after it was sent, before any answer began."""
        client = self._client_without_answer(TimeoutError(), reading_the_answer=False)
        with patch("pipecatcloud.cli.commands.telephony.API", client):
            result = run("buy", NUMBER, "--force", output="plain")
        assert result.exit_code == 1
        assert "may have gone through" in result.output

    @pytest.mark.parametrize(
        "error",
        [
            aiohttp.ClientConnectorError(
                ConnectionKey("127.0.0.1", 1, False, True, None, None, None),
                ConnectionRefusedError(61, "Connection refused"),
            ),
            aiohttp.ConnectionTimeoutError(),
            aiohttp.InvalidURL("not a url"),
        ],
    )
    def test_a_request_that_never_left_says_so(self, error):
        """The purchase cannot have happened, so the client's own message
        stands: it names the failure."""
        client = self._client_without_answer(error, reading_the_answer=False)
        with patch("pipecatcloud.cli.commands.telephony.API", client):
            result = run("buy", NUMBER, "--force")
        assert result.exit_code == 1
        message = json.loads(result.stdout)["error"]["error"]
        assert message.startswith("Could not reach the Pipecat Cloud API")
        assert "may have gone through" not in message

    def test_closed_port_buy_says_could_not_reach(self, unused_tcp_port):
        """Through the real request code, against a port nothing listens on."""
        client = _API(token="test-token", is_cli=True)
        with (
            patch.dict("os.environ", {"PIPECAT_API_HOST": f"http://127.0.0.1:{unused_tcp_port}"}),
            patch("pipecatcloud.cli.commands.telephony.API", client),
        ):
            result = run("buy", NUMBER, "--force", output="plain")
        assert result.exit_code == 1
        assert re.search(
            r"Could not reach the Pipecat Cloud API "
            r"\(ClientConnectorError \((?:[A-Z][A-Z0-9_]+|errno -?\d+)\)\)",
            result.output,
        )
        assert "may have gone through" not in result.output
        assert client.request_never_sent

    def test_no_answer_points_at_the_same_organization(self):
        with patch("pipecatcloud.cli.commands.telephony.API", self._client_without_answer()):
            result = run("buy", NUMBER, "--force", "-o", "other-org", output="plain")
        assert result.exit_code == 1
        assert "may have gone through" in result.output
        assert "telephony numbers list -o other-org" in result.output

    def test_bind_with_no_answer_keeps_the_generic_message(self):
        """Binding again is safe, so the usual "try again" stands."""
        with patch("pipecatcloud.cli.commands.telephony.API", self._client_without_answer()):
            result = run("bind", NUMBER, "my-agent")
        assert result.exit_code == 1
        message = json.loads(result.stdout)["error"]["error"]
        assert message.startswith("Could not read the answer from the Pipecat Cloud API")

    def test_a_gateway_502_on_a_release_may_have_happened(self):
        """A proxy's 502 carries a status, so the client did get an answer, but
        not the API's: the release may have gone through behind it."""
        client = self._client_answering(502, {"error": "Bad Gateway", "code": "502"})
        with patch("pipecatcloud.cli.commands.telephony.API", client):
            result = run("release", NUMBER, "--force", output="plain")
        assert result.exit_code == 1
        assert "The release got no answer from Pipecat Cloud, so it may have gone through." in (
            result.output
        )
        assert "Bad Gateway" not in result.output

    def test_a_bad_token_401_says_to_log_in(self):
        """The login check runs in front of the telephony routes, so a missing,
        bad or revoked token's 401 carries no capability header."""
        client = self._client_answering(401, {"error": "Unauthorized", "code": "401"})
        with patch("pipecatcloud.cli.commands.telephony.API", client):
            result = run("list", output="plain")
        assert result.exit_code == 1
        assert "auth login" in result.output
        assert ORG_NOT_FOUND not in result.output

    def test_a_membership_401_names_the_organization(self):
        """Only the organization check's 401, inside the telephony routes,
        carries the capability header."""
        client = self._client_answering(
            401, {"error": "Unauthorized", "code": "401"}, capabilities=TELEPHONY_NUMBERS_CAPABILITY
        )
        with patch("pipecatcloud.cli.commands.telephony.API", client):
            result = run("list", output="plain")
        assert result.exit_code == 1
        assert ORG_NOT_FOUND in result.output
        assert "auth login" not in result.output

    def test_rate_limited_says_when_to_try_again(self):
        body = _refusal(
            "TELEPHONY-RATE-LIMITED", "Too many phone number requests for this organization."
        )
        client = self._client_answering(
            429, body, capabilities=TELEPHONY_NUMBERS_CAPABILITY, retry_after="30"
        )
        with patch("pipecatcloud.cli.commands.telephony.API", client):
            result = run("list", output="plain")
        assert result.exit_code == 1
        assert body["error"] in result.output
        assert "Try again in 30 seconds." in result.output
        # One request: the CLI does not retry on its own.
        assert client.telephony_numbers_calls == 1  # type: ignore[attr-defined]
        with patch("pipecatcloud.cli.commands.telephony.API", client):
            result = run("list")
        assert json.loads(result.stdout) == {"error": {**body, "retryAfter": 30}}

    def test_older_server_emits_exactly_one_error_object(self):
        client = self._client_answering(404, {"error": "Not found", "code": "404"})
        with patch("pipecatcloud.cli.commands.telephony.API", client):
            result = run("list")
        assert result.exit_code == 1
        assert json.loads(result.stdout) == {"error": {"code": "404", "error": UNSUPPORTED}}

    def test_unknown_organization_on_a_server_with_the_routes(self):
        client = self._client_answering(
            404, {"error": "Not found", "code": "404"}, capabilities=TELEPHONY_NUMBERS_CAPABILITY
        )
        with patch("pipecatcloud.cli.commands.telephony.API", client):
            result = run("list")
        assert result.exit_code == 1
        assert json.loads(result.stdout) == {"error": {"code": "404", "error": ORG_NOT_FOUND}}

    def test_typed_404_is_not_an_older_server(self):
        body = _refusal("TELEPHONY-NUMBER-NOT-FOUND")
        client = self._client_answering(404, body, capabilities=TELEPHONY_NUMBERS_CAPABILITY)
        with patch("pipecatcloud.cli.commands.telephony.API", client):
            result = run("release", NUMBER, "--force")
        assert result.exit_code == 1
        assert json.loads(result.stdout) == {
            "error": {
                "code": "TELEPHONY-NUMBER-NOT-FOUND",
                "error": f"Organization 'test-org' has no phone number {NUMBER}.",
            }
        }


# ---- bind ----


class TestBind:
    def test_json_is_the_api_answer(self, api):
        answer = {"phoneNumber": BOUND, "result": "created"}
        api.telephony_number_bind = AsyncMock(return_value=(answer, None))
        result = run("bind", NUMBER, "my-agent")
        assert result.exit_code == 0
        assert json.loads(result.stdout) == answer
        api.telephony_number_bind.assert_awaited_once_with(
            org="test-org", number=NUMBER, agent="my-agent", name_prefix=None, force=False
        )

    def test_name_prefix_force_and_organization_reach_the_api(self, api):
        api.telephony_number_bind = AsyncMock(
            return_value=({"phoneNumber": BOUND, "result": "updated"}, None)
        )
        result = run(
            "bind", NUMBER, "my-agent", "--name-prefix", "Desk", "--force", "-o", "other-org"
        )
        assert result.exit_code == 0
        api.telephony_number_bind.assert_awaited_once_with(
            org="other-org", number=NUMBER, agent="my-agent", name_prefix="Desk", force=True
        )

    @pytest.mark.parametrize(
        ("outcome", "message"),
        [
            ("created", f"Bound {NUMBER} to agent 'my-agent'."),
            ("updated", f"Rebound {NUMBER} to agent 'my-agent'."),
            ("unchanged", f"{NUMBER} is already bound to agent 'my-agent'. Nothing changed."),
        ],
    )
    def test_plain_says_what_happened(self, api, outcome, message):
        api.telephony_number_bind = AsyncMock(
            return_value=({"phoneNumber": BOUND, "result": outcome}, None)
        )
        result = run("bind", NUMBER, "my-agent", output="plain")
        assert result.exit_code == 0
        assert message in result.output

    def test_rich(self, api):
        api.telephony_number_bind = AsyncMock(
            return_value=({"phoneNumber": BOUND, "result": "created"}, None)
        )
        result = run("bind", NUMBER, "my-agent", output="rich")
        assert result.exit_code == 0
        assert "Bound +15551234567" in result.output

    def test_custom_webhook_names_force(self, api):
        message = f"{NUMBER} is bound to the custom webhook https://example.com/hook."
        _fails(api, "telephony_number_bind", 409, _refusal("TELEPHONY-CUSTOM-WEBHOOK", message))
        result = run("bind", NUMBER, "my-agent", output="plain")
        assert result.exit_code == 1
        # The API's message says what would be replaced; the CLI adds how.
        assert "https://example.com/hook" in result.output
        assert "Pass --force to replace it with agent 'my-agent'." in result.output

    @pytest.mark.parametrize("command", ["bind", "unbind"])
    def test_agent_url_on_another_host_needs_force(self, api, command):
        """An agent URL on another host is a webhook to the API, so the same
        409 and the same --force hint apply."""
        url = "https://api.old.example/v1/public/webhooks/test-org/my-agent/dialin"
        message = f"{NUMBER} is bound to a custom webhook ({url})."
        method = f"telephony_number_{command}"
        _fails(api, method, 409, _refusal("TELEPHONY-CUSTOM-WEBHOOK", message))
        args = ["bind", NUMBER, "my-agent"] if command == "bind" else ["unbind", NUMBER]
        result = run(*args, output="plain")
        assert result.exit_code == 1
        assert url in result.output
        hint = (
            "Pass --force to replace it with agent 'my-agent'."
            if command == "bind"
            else "Pass --force to remove it."
        )
        assert hint in result.output

    @pytest.mark.parametrize(
        ("seconds", "hint"),
        [
            (1, "Try again in 1 second."),
            (45, "Try again in 45 seconds."),
            (None, "Try again later."),
        ],
    )
    def test_rate_limited_on_any_command(self, api, seconds, hint):
        _fails(
            api,
            "telephony_number_bind",
            429,
            _refusal(
                "TELEPHONY-RATE-LIMITED", "Too many phone number requests for this organization."
            ),
        )
        api.error_retry_after_seconds.return_value = seconds
        result = run("bind", NUMBER, "my-agent", output="plain")
        assert result.exit_code == 1
        assert hint in result.output
        api.telephony_number_bind.assert_awaited_once()

    def test_custom_webhook_json_keeps_the_api_error(self, api):
        body = _refusal("TELEPHONY-CUSTOM-WEBHOOK", "bound to https://example.com/hook")
        _fails(api, "telephony_number_bind", 409, body)
        result = run("bind", NUMBER, "my-agent")
        assert result.exit_code == 1
        assert json.loads(result.stdout) == {"error": body}

    def test_pin_dialin_says_to_unbind_first(self, api):
        _fails(api, "telephony_number_bind", 409, _refusal("TELEPHONY-PIN-DIALIN"))
        result = run("bind", NUMBER, "my-agent", output="plain")
        assert result.exit_code == 1
        assert f"telephony numbers unbind {NUMBER} --force" in result.output

    def test_agent_not_found(self, api):
        _fails(api, "telephony_number_bind", 404, _refusal("TELEPHONY-AGENT-NOT-FOUND"))
        result = run("bind", NUMBER, "my-agent")
        assert result.exit_code == 1
        assert json.loads(result.stdout) == {
            "error": {
                "code": "TELEPHONY-AGENT-NOT-FOUND",
                "error": "Agent 'my-agent' does not exist in organization 'test-org'.",
            }
        }

    def test_agent_not_found_plain_points_at_the_agent_list(self, api):
        _fails(api, "telephony_number_bind", 404, _refusal("TELEPHONY-AGENT-NOT-FOUND"))
        result = run("bind", NUMBER, "my-agent", output="plain")
        assert "Agent 'my-agent' does not exist in organization 'test-org'." in result.output
        assert "project list --all" in result.output

    @pytest.mark.parametrize("output", ["plain", "rich"])
    def test_names_with_markup_print_as_written(self, api, output):
        """An agent or organization name is the user's text: a closing tag in
        it must print, not crash the console before the request."""
        api.telephony_number_bind = AsyncMock(
            return_value=({"phoneNumber": BOUND, "result": "created"}, None)
        )
        result = run("bind", NUMBER, "ag[/x]", output=output)
        assert result.exit_code == 0, result.output
        assert "ag[/x]" in result.output
        api.telephony_number_unbind = AsyncMock(return_value=({"phoneNumber": {}}, None))
        result = run("unbind", NUMBER, "-o", "org[/b]", output=output)
        assert result.exit_code == 0, result.output
        assert "org[/b]" in result.output

    def test_hints_keep_the_organization(self, api):
        _fails(api, "telephony_number_bind", 409, _refusal("TELEPHONY-PIN-DIALIN"))
        result = run("bind", NUMBER, "my-agent", "-o", "other-org", output="plain")
        assert f"telephony numbers unbind {NUMBER} --force -o other-org" in result.output
        _fails(api, "telephony_number_bind", 404, _refusal("TELEPHONY-AGENT-NOT-FOUND"))
        result = run("bind", NUMBER, "my-agent", "-o", "other-org", output="plain")
        assert "project list --all -o other-org" in result.output
        assert "Agent 'my-agent' does not exist in organization 'other-org'." in result.output

    def test_number_not_found(self, api):
        _fails(api, "telephony_number_bind", 404, _refusal("TELEPHONY-NUMBER-NOT-FOUND"))
        result = run("bind", NUMBER, "my-agent", output="plain")
        assert result.exit_code == 1
        assert f"Organization 'test-org' has no phone number {NUMBER}." in result.output
        assert "telephony numbers list" in result.output


# ---- unbind ----


class TestUnbind:
    def test_json_is_the_api_answer(self, api):
        answer = {"phoneNumber": {**BOUND, "dialin": None}}
        api.telephony_number_unbind = AsyncMock(return_value=(answer, None))
        result = run("unbind", NUMBER)
        assert result.exit_code == 0
        assert json.loads(result.stdout) == answer
        api.telephony_number_unbind.assert_awaited_once_with(
            org="test-org", number=NUMBER, force=False
        )

    def test_force_reaches_the_api(self, api):
        api.telephony_number_unbind = AsyncMock(return_value=({"phoneNumber": {}}, None))
        result = run("unbind", NUMBER, "--force")
        assert result.exit_code == 0
        api.telephony_number_unbind.assert_awaited_once_with(
            org="test-org", number=NUMBER, force=True
        )

    def test_plain(self, api):
        api.telephony_number_unbind = AsyncMock(return_value=({"phoneNumber": {}}, None))
        result = run("unbind", NUMBER, output="plain")
        assert result.exit_code == 0
        assert f"Unbound {NUMBER}. The number stays in organization 'test-org'." in result.output

    def test_no_binding(self, api):
        _fails(api, "telephony_number_unbind", 404, _refusal("TELEPHONY-NO-BINDING"))
        result = run("unbind", NUMBER)
        assert result.exit_code == 1
        assert json.loads(result.stdout)["error"] == {
            "code": "TELEPHONY-NO-BINDING",
            "error": f"{NUMBER} has no dial-in configuration, so there is nothing to unbind.",
        }

    @pytest.mark.parametrize("code", ["TELEPHONY-CUSTOM-WEBHOOK", "TELEPHONY-PIN-DIALIN"])
    def test_other_configurations_need_force(self, api, code):
        _fails(api, "telephony_number_unbind", 409, _refusal(code, "not an agent binding"))
        result = run("unbind", NUMBER, output="plain")
        assert result.exit_code == 1
        assert "not an agent binding" in result.output
        assert "Pass --force to remove it." in result.output


# ---- search ----


class TestSearch:
    AVAILABLE = [
        {"number": "+14155550100", "region": "CA"},
        {"number": "+14155550101", "region": "CA"},
    ]

    def test_json(self, api):
        api.telephony_available_numbers = AsyncMock(return_value=({"data": self.AVAILABLE}, None))
        result = run("search", "--region", "CA", "--city", "San Francisco")
        assert result.exit_code == 0
        assert json.loads(result.stdout) == {"availablePhoneNumbers": self.AVAILABLE}
        api.telephony_available_numbers.assert_awaited_once_with(
            org="test-org",
            area_code=None,
            region="CA",
            city="San Francisco",
            contains=None,
            starts_with=None,
            ends_with=None,
        )

    def test_every_filter_reaches_the_api(self, api):
        api.telephony_available_numbers = AsyncMock(return_value=({"data": []}, None))
        result = run(
            "search",
            "--area-code",
            "415",
            "--contains",
            "555",
            "--starts-with",
            "1415",
            "--ends-with",
            "0100",
        )
        # The API judges which filters combine; the CLI sends what it was given.
        assert result.exit_code == 0
        api.telephony_available_numbers.assert_awaited_once_with(
            org="test-org",
            area_code="415",
            region=None,
            city=None,
            contains="555",
            starts_with="1415",
            ends_with="0100",
        )

    def test_no_filter_is_a_search(self, api):
        """The API answers a search with no filter with a sample of numbers."""
        api.telephony_available_numbers = AsyncMock(return_value=({"data": self.AVAILABLE}, None))
        result = run("search")
        assert result.exit_code == 0
        assert json.loads(result.stdout) == {"availablePhoneNumbers": self.AVAILABLE}
        api.telephony_available_numbers.assert_awaited_once_with(
            org="test-org",
            area_code=None,
            region=None,
            city=None,
            contains=None,
            starts_with=None,
            ends_with=None,
        )

    def test_json_empty(self, api):
        api.telephony_available_numbers = AsyncMock(return_value=({"data": []}, None))
        result = run("search", "--area-code", "415")
        assert result.exit_code == 0
        assert json.loads(result.stdout) == {"availablePhoneNumbers": []}

    def test_plain_is_the_rows_alone(self, api):
        api.telephony_available_numbers = AsyncMock(return_value=({"data": self.AVAILABLE}, None))
        result = run("search", "--area-code", "415", output="plain")
        assert result.exit_code == 0
        lines = result.output.splitlines()
        assert lines[lines.index("Number\tRegion") :] == [
            "Number\tRegion",
            "+14155550100\tCA",
            "+14155550101\tCA",
        ]

    def test_rich_points_at_buy(self, api):
        api.telephony_available_numbers = AsyncMock(return_value=({"data": self.AVAILABLE}, None))
        result = run("search", "--area-code", "415", output="rich")
        assert result.exit_code == 0
        assert "+14155550100" in result.output
        assert "telephony numbers buy" in result.output

    def test_a_number_without_a_region(self, api):
        available = [{"number": "+14155550100", "region": None}]
        api.telephony_available_numbers = AsyncMock(return_value=({"data": available}, None))
        result = run("search", "--area-code", "415")
        assert json.loads(result.stdout) == {"availablePhoneNumbers": available}
        result = run("search", "--area-code", "415", output="plain")
        assert result.output.splitlines()[-1] == "+14155550100\t"
        result = run("search", "--area-code", "415", output="rich")
        assert result.exit_code == 0
        assert "+14155550100" in result.output

    def test_empty_plain(self, api):
        api.telephony_available_numbers = AsyncMock(return_value=({"data": []}, None))
        result = run("search", "--area-code", "415", output="plain")
        assert "No available phone numbers match" in result.output

    def test_rejected_filters(self, api):
        body = {"error": "--city needs --region.", "code": "400"}
        _fails(api, "telephony_available_numbers", 400, body)
        result = run("search", "--city", "Austin")
        assert result.exit_code == 1
        assert json.loads(result.stdout) == {"error": body}


# ---- buy and release ----


@pytest.fixture
def interactive():
    with patch("pipecatcloud._utils.console_utils.stdin_is_interactive", return_value=True):
        yield


@pytest.fixture
def questionary_answer():
    """Answer the confirmation with the value the test sets."""
    with patch("pipecatcloud.cli.commands.telephony.questionary") as mock_questionary:
        mock_questionary.confirm.return_value.ask_async = AsyncMock(return_value=True)
        yield mock_questionary


class TestBuy:
    def test_force_buys_without_asking(self, api, questionary_answer):
        api.telephony_number_buy = AsyncMock(return_value=({"id": "pn-1", "number": NUMBER}, None))
        result = run("buy", NUMBER, "--force")
        assert result.exit_code == 0
        assert json.loads(result.stdout) == {"id": "pn-1", "number": NUMBER}
        api.telephony_number_buy.assert_awaited_once_with(org="test-org", number=NUMBER)
        questionary_answer.confirm.assert_not_called()

    def test_json_without_force_refuses(self, api, interactive, questionary_answer):
        """JSON output is a script's mode: no question, even on a terminal."""
        api.telephony_number_buy = AsyncMock()
        result = run("buy", NUMBER)
        assert result.exit_code == 2
        assert result.stdout == ""
        api.telephony_number_buy.assert_not_awaited()
        questionary_answer.confirm.assert_not_called()

    def test_without_a_terminal_refuses(self, api, questionary_answer):
        api.telephony_number_buy = AsyncMock()
        with patch("pipecatcloud._utils.console_utils.stdin_is_interactive", return_value=False):
            result = run("buy", NUMBER, output="plain")
        assert result.exit_code == 2
        assert "--force" in result.output
        api.telephony_number_buy.assert_not_awaited()
        questionary_answer.confirm.assert_not_called()

    def test_confirmed(self, api, interactive, questionary_answer):
        api.telephony_number_buy = AsyncMock(return_value=({"id": "pn-1", "number": NUMBER}, None))
        result = run("buy", NUMBER, output="plain")
        assert result.exit_code == 0
        question = questionary_answer.confirm.call_args.args[0]
        assert NUMBER in question and "test-org" in question and "14 days" in question
        assert "billed monthly to the organization" in question
        assert f"Bought {NUMBER} for organization 'test-org'." in result.output
        assert f"telephony numbers bind {NUMBER} <agent>" in result.output

    def test_declined(self, api, interactive, questionary_answer):
        questionary_answer.confirm.return_value.ask_async = AsyncMock(return_value=False)
        api.telephony_number_buy = AsyncMock()
        result = run("buy", NUMBER, output="plain")
        assert result.exit_code == 1
        api.telephony_number_buy.assert_not_awaited()

    def test_already_owned(self, api):
        answer = {"id": "pn-1", "number": NUMBER, "alreadyOwned": True}
        api.telephony_number_buy = AsyncMock(return_value=(answer, None))
        result = run("buy", NUMBER, "--force")
        assert result.exit_code == 0
        assert json.loads(result.stdout) == answer
        result = run("buy", NUMBER, "--force", output="plain")
        assert result.exit_code == 0
        assert f"Organization 'test-org' already owns {NUMBER}, so nothing was bought." in (
            result.output
        )
        assert "Bought" not in result.output

    @pytest.mark.parametrize(("status", "retry_after"), [(502, None), (429, 30)])
    def test_purchase_unconfirmed(self, api, status, retry_after):
        message = "Daily didn't confirm the purchase, and it may have gone through. Check the organization's phone numbers before buying another; buying this same number again won't buy it twice."
        _fails(
            api, "telephony_number_buy", status, _refusal("TELEPHONY-PURCHASE-UNCONFIRMED", message)
        )
        api.error_retry_after_seconds.return_value = retry_after
        result = run("buy", NUMBER, "--force", "-o", "other-org", output="plain")
        assert result.exit_code == 1
        assert message in result.output
        assert "telephony numbers list -o other-org" in result.output
        # The API's message says it once; the CLI adds no second warning and
        # suggests no other number.
        assert result.output.count("may have gone through") == 1
        assert "search" not in result.output
        result = run("buy", NUMBER, "--force")
        assert json.loads(result.stdout)["error"]["code"] == "TELEPHONY-PURCHASE-UNCONFIRMED"

    def test_unavailable(self, api):
        body = _refusal("TELEPHONY-NUMBER-UNAVAILABLE", "That number is no longer available.")
        _fails(api, "telephony_number_buy", 409, body)
        result = run("buy", NUMBER, "--force")
        assert result.exit_code == 1
        assert json.loads(result.stdout) == {"error": body}
        result = run("buy", NUMBER, "--force", "-o", "other-org", output="plain")
        assert "That number is no longer available." in result.output
        assert "telephony numbers search --area-code <area code> -o other-org" in result.output

    def test_suspended_organization(self, api):
        """403 PCC-1007 reads as it does on agent create: the API's message and code."""
        body = _refusal("PCC-1007", "Account suspended, contact support")
        _fails(api, "telephony_number_buy", 403, body)
        result = run("buy", NUMBER, "--force", output="plain")
        assert result.exit_code == 1
        assert "Account suspended, contact support" in result.output
        assert "PCC-1007" in result.output

    def test_no_answer_from_a_mocked_client(self, api):
        _fails(api, "telephony_number_buy", 0, {"error": "Could not reach the Pipecat Cloud API"})
        api.error_status = None
        api.no_response.return_value = True
        result = run("buy", NUMBER, "--force", output="plain")
        assert result.exit_code == 1
        assert "may have gone through" in result.output
        assert "Could not reach" not in result.output

    def test_hint_keeps_the_organization(self, api):
        api.telephony_number_buy = AsyncMock(return_value=({"id": "pn-1", "number": NUMBER}, None))
        result = run("buy", NUMBER, "--force", "-o", "other-org", output="plain")
        assert f"telephony numbers bind {NUMBER} <agent> -o other-org" in result.output
        result = run("buy", NUMBER, "--force", output="plain")
        assert f"telephony numbers bind {NUMBER} <agent>\n" in result.output


WRITES = [
    (["buy", NUMBER, "--force"], "telephony_number_buy", "purchase"),
    (["release", NUMBER, "--force"], "telephony_number_release", "release"),
]


@pytest.mark.parametrize(("args", "method", "action"), WRITES)
@pytest.mark.parametrize(
    ("status", "body"),
    [
        (502, {"error": "Bad Gateway", "code": "502"}),
        (504, {"error": "Gateway Timeout", "code": "504"}),
    ],
)
def test_a_gateway_502_or_504_on_a_write_may_have_happened(api, args, method, action, status, body):
    """A gateway answered, not the API, so the write may have gone through. A
    gateway's answer doesn't name the capability."""
    _fails(api, method, status, body)
    api.last_response_offers.return_value = False
    result = run(*args, "-o", "other-org")
    assert result.exit_code == 1
    assert json.loads(result.stdout) == {
        "error": {
            "code": str(status),
            "error": f"The {action} got no answer from Pipecat Cloud, so it may have gone "
            "through. Check with pipecat cloud telephony numbers list -o other-org before "
            "you try again.",
        }
    }
    result = run(*args, output="plain")
    assert result.exit_code == 1
    assert "may have gone through" in result.output
    assert body["error"] not in result.output


@pytest.mark.parametrize(("args", "method", "action"), WRITES)
def test_the_apis_own_502_on_a_write_is_shown_as_sent(api, args, method, action):
    """The API's own 502 names the capability, and its message stands: the
    API types the outcomes it couldn't confirm, and an untyped 502 can come
    before anything was attempted."""
    body = {"error": "The organization's Daily account couldn't be reached.", "code": "502"}
    _fails(api, method, 502, body)
    result = run(*args)
    assert result.exit_code == 1
    assert json.loads(result.stdout) == {"error": body}
    result = run(*args, output="plain")
    assert body["error"] in result.output
    assert "may have gone through" not in result.output


@pytest.mark.parametrize(("args", "method", "action"), WRITES)
def test_a_503_on_a_write_is_shown_as_sent(api, args, method, action):
    """A 503 usually means the request was turned away before anything happened."""
    body = {"error": "Service Unavailable", "code": "503"}
    _fails(api, method, 503, body)
    result = run(*args)
    assert result.exit_code == 1
    assert json.loads(result.stdout) == {"error": body}
    result = run(*args, output="plain")
    assert "Service Unavailable" in result.output
    assert "may have gone through" not in result.output


class TestRelease:
    def test_force_releases_without_asking(self, api, questionary_answer):
        api.telephony_number_release = AsyncMock(
            return_value=({"id": "pn-1", "number": NUMBER}, None)
        )
        result = run("release", NUMBER, "--force")
        assert result.exit_code == 0
        assert json.loads(result.stdout) == {"id": "pn-1", "number": NUMBER}
        api.telephony_number_release.assert_awaited_once_with(org="test-org", number=NUMBER)
        questionary_answer.confirm.assert_not_called()

    def test_json_without_force_refuses(self, api, interactive, questionary_answer):
        api.telephony_number_release = AsyncMock()
        result = run("release", NUMBER)
        assert result.exit_code == 2
        assert result.stdout == ""
        api.telephony_number_release.assert_not_awaited()
        questionary_answer.confirm.assert_not_called()

    def test_without_a_terminal_refuses(self, api, questionary_answer):
        api.telephony_number_release = AsyncMock()
        with patch("pipecatcloud._utils.console_utils.stdin_is_interactive", return_value=False):
            result = run("release", NUMBER, output="plain")
        assert result.exit_code == 2
        api.telephony_number_release.assert_not_awaited()

    def test_confirmed(self, api, interactive, questionary_answer):
        api.telephony_number_release = AsyncMock(
            return_value=({"id": "pn-1", "number": NUMBER}, None)
        )
        result = run("release", NUMBER, output="rich")
        assert result.exit_code == 0
        assert questionary_answer.confirm.call_args.args[0] == (
            f"Release {NUMBER} from organization 'test-org'? Its binding, if it has one "
            "(an agent, a custom webhook or PIN dial-in), is removed with it. You may not be "
            "able to buy the number back."
        )
        assert "Released" in result.output
        api.telephony_number_release.assert_awaited_once_with(org="test-org", number=NUMBER)

    def test_declined(self, api, interactive, questionary_answer):
        questionary_answer.confirm.return_value.ask_async = AsyncMock(return_value=False)
        api.telephony_number_release = AsyncMock()
        result = run("release", NUMBER, output="plain")
        assert result.exit_code == 1
        api.telephony_number_release.assert_not_awaited()

    def test_too_soon(self, api):
        message = (
            "This phone number was purchased on 2026-12-01 and can't be released until "
            "14 days after its purchase (2026-12-15 UTC)."
        )
        _fails(
            api, "telephony_number_release", 409, _refusal("TELEPHONY-RELEASE-TOO-SOON", message)
        )
        result = run("release", NUMBER, "--force", output="plain")
        assert result.exit_code == 1
        assert message in result.output

    @pytest.mark.parametrize(
        ("dialin", "line"),
        [
            (PHONE_NUMBERS[0]["dialin"], "Removed its binding to agent 'dialin'."),
            (PHONE_NUMBERS[1]["dialin"], "Removed its binding to agent 'old-bot'."),
            (PHONE_NUMBERS[2]["dialin"], "Removed its binding to a custom webhook."),
            (PHONE_NUMBERS[3]["dialin"], "Removed its PIN dial-in configuration."),
            (
                {"configId": "cfg-9", "type": "pinless_dialin", "binding": {"kind": "sip"}},
                "Removed its dial-in configuration.",
            ),
        ],
    )
    def test_names_the_binding_it_removed(self, api, dialin, line):
        answer = {"id": "pn-1", "number": NUMBER, "dialin": dialin, "dialInConfigRemains": False}
        api.telephony_number_release = AsyncMock(return_value=(answer, None))
        result = run("release", NUMBER, "--force", output="plain")
        assert result.exit_code == 0
        assert f"Released {NUMBER} from organization 'test-org'." in result.output
        assert line in result.output
        # A webhook URL can carry a token; the line names the kind alone.
        assert "example.com" not in result.output
        assert "Warning" not in result.output
        result = run("release", NUMBER, "--force")
        assert json.loads(result.stdout) == answer

    def test_without_a_binding_names_none(self, api):
        answer = {"id": "pn-1", "number": NUMBER, "dialin": None, "dialInConfigRemains": False}
        api.telephony_number_release = AsyncMock(return_value=(answer, None))
        result = run("release", NUMBER, "--force", output="plain")
        assert result.exit_code == 0
        assert f"Released {NUMBER} from organization 'test-org'." in result.output
        assert "Removed" not in result.output
        assert "Warning" not in result.output

    def test_a_configuration_left_behind_is_a_warning(self, api):
        message = (
            "The number was released, but its dial-in configuration couldn't be removed. "
            "Remove it with Daily's API."
        )
        answer = {
            "id": "pn-1",
            "number": NUMBER,
            "dialin": PHONE_NUMBERS[2]["dialin"],
            "dialInConfigRemains": True,
            "message": message,
        }
        api.telephony_number_release = AsyncMock(return_value=(answer, None))
        for output in ("plain", "rich"):
            result = run("release", NUMBER, "--force", output=output)
            assert result.exit_code == 0, result.output
            assert "Released" in result.output
            assert f"Warning: {message}" in " ".join(result.output.split())
            assert "Removed" not in result.output
        # Scripts get the body as the API sent it.
        result = run("release", NUMBER, "--force")
        assert result.exit_code == 0
        assert json.loads(result.stdout) == answer

    def test_a_configuration_left_behind_without_a_message(self, api):
        answer = {"id": "pn-1", "number": NUMBER, "dialin": None, "dialInConfigRemains": True}
        api.telephony_number_release = AsyncMock(return_value=(answer, None))
        result = run("release", NUMBER, "--force", output="plain")
        assert result.exit_code == 0
        assert "Warning: The number's dial-in configuration couldn't be removed." in (result.output)

    def test_markup_in_the_warning_prints_as_written(self, api):
        answer = {"id": "pn-1", "number": NUMBER, "dialInConfigRemains": True, "message": "x [/a]"}
        api.telephony_number_release = AsyncMock(return_value=(answer, None))
        result = run("release", NUMBER, "--force", output="rich")
        assert result.exit_code == 0, result.output
        assert "x [/a]" in result.output

    def test_number_not_found(self, api):
        _fails(api, "telephony_number_release", 404, _refusal("TELEPHONY-NUMBER-NOT-FOUND"))
        result = run("release", NUMBER, "--force", output="plain")
        assert result.exit_code == 1
        assert f"Organization 'test-org' has no phone number {NUMBER}." in result.output
        assert "telephony numbers list\n" in result.output
        result = run("release", NUMBER, "--force", "-o", "test-org", output="plain")
        assert "telephony numbers list -o test-org" in result.output


# ---- bind and unbind over a custom webhook or PIN dial-in ----

WEBHOOK_ON_BIND = (
    "This phone number sends its calls to a custom webhook (https://example.com). "
    "Bind with force to replace it."
)
WEBHOOK_ON_UNBIND = (
    "This phone number sends its calls to a custom webhook (https://example.com). "
    "Unbind with force to remove it."
)
PIN_ON_UNBIND = "This phone number is set up for PIN dial-in. Unbind with force to remove it."

PROTECTED = [
    pytest.param(
        "bind",
        "TELEPHONY-CUSTOM-WEBHOOK",
        WEBHOOK_ON_BIND,
        "Replace the custom webhook with agent 'my-agent'? The CLI can't restore the webhook URL.",
        "Pass --force to replace it with agent 'my-agent'.",
        id="bind-webhook",
    ),
    pytest.param(
        "unbind",
        "TELEPHONY-CUSTOM-WEBHOOK",
        WEBHOOK_ON_UNBIND,
        "Remove the custom webhook? The CLI can't restore the webhook URL.",
        "Pass --force to remove it.",
        id="unbind-webhook",
    ),
    pytest.param(
        "unbind",
        "TELEPHONY-PIN-DIALIN",
        PIN_ON_UNBIND,
        "Remove the PIN dial-in configuration? The CLI can't restore it.",
        "Pass --force to remove it.",
        id="unbind-pin",
    ),
]


def _protected_command(command: str) -> tuple[list[str], str, dict, str]:
    """The command's arguments, its client method, its answer and what it
    prints on success."""
    if command == "bind":
        return (
            ["bind", NUMBER, "my-agent"],
            "telephony_number_bind",
            {"phoneNumber": BOUND, "result": "updated"},
            f"Rebound {NUMBER} to agent 'my-agent'.",
        )
    return (
        ["unbind", NUMBER],
        "telephony_number_unbind",
        {"phoneNumber": {**BOUND, "dialin": None}},
        f"Unbound {NUMBER}.",
    )


def _refuse_then(api, method: str, refusal: dict, *answers) -> AsyncMock:
    mock = AsyncMock(side_effect=[(None, refusal), *answers])
    setattr(api, method, mock)
    api.error_status = 409
    return mock


@pytest.mark.parametrize(("command", "code", "message", "question", "hint"), PROTECTED)
class TestProtectedBinding:
    """A change that removes or replaces a custom webhook URL or PIN dial-in
    configuration, which these commands can't restore, asks first; --force
    skips the question, as it does on buy and release."""

    def test_asks_then_repeats_with_force(
        self, api, interactive, questionary_answer, command, code, message, question, hint
    ):
        args, method, answer, done = _protected_command(command)
        mock = _refuse_then(api, method, _refusal(code, message), (answer, None))
        result = run(*args, output="plain")
        assert result.exit_code == 0, result.output
        # The API's message says what is there; the question, what happens to it.
        assert message in result.output
        assert questionary_answer.confirm.call_args.args[0] == question
        assert questionary_answer.confirm.call_args.kwargs == {"default": False}
        assert [call.kwargs["force"] for call in mock.await_args_list] == [False, True]
        assert done in result.output
        assert hint not in result.output

    def test_declined_cancels(
        self, api, interactive, questionary_answer, command, code, message, question, hint
    ):
        questionary_answer.confirm.return_value.ask_async = AsyncMock(return_value=False)
        args, method, answer, _ = _protected_command(command)
        mock = _refuse_then(api, method, _refusal(code, message), (answer, None))
        result = run(*args, output="plain")
        assert result.exit_code == 1
        assert "Cancelled by user" in result.output
        mock.assert_awaited_once()

    def test_without_a_terminal_keeps_the_refusal(
        self, api, questionary_answer, command, code, message, question, hint
    ):
        args, method, answer, _ = _protected_command(command)
        mock = _refuse_then(api, method, _refusal(code, message), (answer, None))
        with patch("pipecatcloud._utils.console_utils.stdin_is_interactive", return_value=False):
            result = run(*args, output="plain")
        assert result.exit_code == 1
        assert message in result.output
        assert hint in result.output
        mock.assert_awaited_once()
        questionary_answer.confirm.assert_not_called()

    def test_json_keeps_the_refusal(
        self, api, interactive, questionary_answer, command, code, message, question, hint
    ):
        """JSON output is a script's mode: no question, even on a terminal."""
        args, method, answer, _ = _protected_command(command)
        refusal = _refusal(code, message)
        mock = _refuse_then(api, method, refusal, (answer, None))
        result = run(*args)
        assert result.exit_code == 1
        assert json.loads(result.stdout) == {"error": refusal}
        mock.assert_awaited_once()
        questionary_answer.confirm.assert_not_called()

    def test_force_does_not_ask(
        self, api, interactive, questionary_answer, command, code, message, question, hint
    ):
        args, method, answer, done = _protected_command(command)
        mock = AsyncMock(return_value=(answer, None))
        setattr(api, method, mock)
        result = run(*args, "--force", output="plain")
        assert result.exit_code == 0
        assert done in result.output
        assert [call.kwargs["force"] for call in mock.await_args_list] == [True]
        questionary_answer.confirm.assert_not_called()


def test_a_refused_repeat_is_reported(api, interactive, questionary_answer):
    """The repeat with force is made once; a refusal of it is shown as any other."""
    changed = "This phone number's dial-in configuration changed during the request. Try again."
    mock = _refuse_then(
        api,
        "telephony_number_unbind",
        _refusal("TELEPHONY-CUSTOM-WEBHOOK", WEBHOOK_ON_UNBIND),
        (None, _refusal("TELEPHONY-BINDING-CHANGED", changed)),
    )
    result = run("unbind", NUMBER, output="plain")
    assert result.exit_code == 1
    assert changed in result.output
    assert mock.await_count == 2


def test_the_repeat_is_made_once(api, interactive, questionary_answer):
    """A forced repeat refused the same way is reported, not asked about again."""
    refusal = _refusal("TELEPHONY-CUSTOM-WEBHOOK", WEBHOOK_ON_UNBIND)
    mock = _refuse_then(api, "telephony_number_unbind", refusal, (None, refusal), (None, refusal))
    result = run("unbind", NUMBER, output="plain")
    assert result.exit_code == 1
    questionary_answer.confirm.assert_called_once()
    assert mock.await_count == 2


def test_bind_does_not_offer_to_replace_pin_dialin(api, interactive, questionary_answer):
    """Binding can't replace PIN dial-in even with force, so it is not asked."""
    message = (
        "This phone number is set up for PIN dial-in, which binding would replace. "
        "Unbind it with force first, then bind it."
    )
    _fails(api, "telephony_number_bind", 409, _refusal("TELEPHONY-PIN-DIALIN", message))
    result = run("bind", NUMBER, "my-agent", output="plain")
    assert result.exit_code == 1
    assert f"telephony numbers unbind {NUMBER} --force" in result.output
    api.telephony_number_bind.assert_awaited_once()
    questionary_answer.confirm.assert_not_called()


@pytest.mark.parametrize(
    ("method", "args", "code"),
    [
        ("telephony_number_unbind", ["unbind", NUMBER], "TELEPHONY-NO-BINDING"),
        ("telephony_number_bind", ["bind", NUMBER, "my-agent"], "TELEPHONY-BINDING-CHANGED"),
    ],
)
def test_other_refusals_are_not_asked_about(
    api, interactive, questionary_answer, method, args, code
):
    _fails(api, method, 409, _refusal(code))
    result = run(*args, output="plain")
    assert result.exit_code == 1
    getattr(api, method).assert_awaited_once()
    questionary_answer.confirm.assert_not_called()


@pytest.mark.parametrize("output", ["plain", "rich"])
def test_the_message_before_the_question_prints_as_written(
    api, interactive, questionary_answer, output
):
    message = "This phone number sends its calls to a custom webhook (https://ex[/a]mple.com)."
    _refuse_then(
        api,
        "telephony_number_bind",
        _refusal("TELEPHONY-CUSTOM-WEBHOOK", message),
        ({"phoneNumber": BOUND, "result": "updated"}, None),
    )
    result = run("bind", NUMBER, "my-agent", output=output)
    assert result.exit_code == 0, result.output
    assert "ex[/a]mple.com" in result.output


def test_group_help_says_what_force_means():
    root = typer.main.get_command(entrypoint_cli_typer)
    numbers = root.commands["telephony"].commands["numbers"]  # type: ignore[attr-defined]
    assert (
        "--force skips the confirmation that bind, unbind, buy and release ask for, including "
        "for a change that removes or replaces a custom webhook URL or PIN dial-in configuration."
    ) in (numbers.help or "")


def test_buy_help_says_numbers_are_billed_monthly():
    root = typer.main.get_command(entrypoint_cli_typer)
    numbers = root.commands["telephony"].commands["numbers"]  # type: ignore[attr-defined]
    assert "billed monthly to the organization" in (numbers.commands["buy"].help or "")


def test_registered_under_telephony_numbers():
    root = typer.main.get_command(entrypoint_cli_typer)
    numbers = root.commands["telephony"].commands["numbers"]  # type: ignore[attr-defined]
    assert set(numbers.commands) == {"list", "bind", "unbind", "search", "buy", "release"}
