"""A git-sourced first deploy shows the Sandbox link only once it has succeeded."""

from unittest.mock import AsyncMock, MagicMock, patch

import pytest
import typer

from pipecatcloud._utils.deploy_utils import (
    DeployConfigParams,
    GitDeployResult,
    GitDeployWait,
    GitSourceConfig,
)
from pipecatcloud.cli.commands.deploy import _report_git_first_deploy


def params() -> DeployConfigParams:
    return DeployConfigParams(
        agent_name="my-agent",
        git=GitSourceConfig(repo="acme/bot", branch="main"),
    )


def printed(console: MagicMock) -> str:
    return "\n".join(str(call.args[0]) for call in console.print.call_args_list if call.args)


async def run(result: GitDeployResult, has_key: bool | None = True) -> MagicMock:
    console = MagicMock()
    with (
        patch("pipecatcloud.cli.commands.deploy.console", console),
        patch(
            "pipecatcloud.cli.commands.deploy.follow_git_deploy",
            AsyncMock(return_value=result),
        ),
        patch("pipecatcloud.cli.commands.deploy.report_git_deploy_result"),
        patch(
            "pipecatcloud.cli.commands.deploy._org_has_public_key",
            AsyncMock(return_value=has_key),
        ),
    ):
        await _report_git_first_deploy(params(), "my-org")
    return console


@pytest.mark.asyncio
async def test_succeeded_first_deploy_prints_the_sandbox_link():
    result = GitDeployResult(GitDeployWait.TERMINAL, deploy={"status": "succeeded"})

    out = printed(await run(result))

    assert "/my-org/agents/my-agent/sandbox" in out
    assert "needs a public API key" not in out


@pytest.mark.asyncio
async def test_succeeded_first_deploy_without_a_key_leads_with_the_note():
    result = GitDeployResult(GitDeployWait.TERMINAL, deploy={"status": "succeeded"})

    out = printed(await run(result, has_key=False))

    assert out.index("needs a public API key") < out.index("/sandbox")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "result",
    [
        GitDeployResult(GitDeployWait.TERMINAL, deploy={"status": "failed"}),
        GitDeployResult(GitDeployWait.IN_FLIGHT, deploy={"status": "building"}),
        GitDeployResult(GitDeployWait.SUPERSEDED, superseded_by="abc1234"),
        GitDeployResult(GitDeployWait.UNOBSERVED),
    ],
)
async def test_no_link_unless_the_deploy_succeeded(result):
    assert "/sandbox" not in printed(await run(result))


@pytest.mark.asyncio
async def test_a_failed_deploy_exits_before_any_link():
    console = MagicMock()
    result = GitDeployResult(GitDeployWait.TERMINAL, deploy={"status": "failed", "reason": "x"})
    with (
        patch("pipecatcloud.cli.commands.deploy.console", console),
        patch(
            "pipecatcloud.cli.commands.deploy.follow_git_deploy",
            AsyncMock(return_value=result),
        ),
        patch("pipecatcloud._utils.console_utils.console", MagicMock()),
    ):
        with pytest.raises(typer.Exit):
            await _report_git_first_deploy(params(), "my-org")

    assert "/sandbox" not in printed(console)
