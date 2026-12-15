#
# Copyright (c) 2025, Daily
#
# SPDX-License-Identifier: BSD 2-Clause License
#

import asyncio
import time
from pathlib import Path

import aiohttp
import typer
from loguru import logger
from rich.console import Group
from rich.panel import Panel
from rich.table import Table
from rich.text import Text

from pipecatcloud._utils.async_utils import synchronizer
from pipecatcloud._utils.auth_utils import requires_login
from pipecatcloud._utils.base_image import warn_latest_base_image
from pipecatcloud._utils.build_utils import (
    UPLOAD_BACKOFF_CAP,
    BuildStatus,
    UploadFailure,
    UploadResult,
    UploadTarget,
    UploadTimedOut,
    create_deterministic_tarball,
    describe_upload_failure,
    format_size,
    get_exclusions,
    poll_build_status,
    retry_after_seconds,
    upload_build_context,
)
from pipecatcloud._utils.console_utils import console
from pipecatcloud._utils.deploy_utils import (
    CONFIG_FILE_OPTION,
    BuildConfig,
    DeployConfigParams,
    GitSourceConfig,
    KrispVivaConfig,
    ResourcesConfig,
    ScalingParams,
    auth_settings_turned_off,
    follow_git_deploy,
    git_deploy_succeeded,
    interpret_deployment_status,
    parse_resources_option,
    report_git_deploy_result,
    sandbox_url,
    validate_git_source_combination,
    whatsapp_auth_unconfirmed,
    with_deploy_config,
)
from pipecatcloud._utils.github_utils import short_sha
from pipecatcloud._utils.log_utils import describe_api_error, describe_body, describe_exception
from pipecatcloud._utils.regions import (
    get_regions,
    region_error,
    validate_architecture_for_region,
)
from pipecatcloud.cli import PIPECAT_CLI_NAME
from pipecatcloud.cli.api import API
from pipecatcloud.cli.config import config
from pipecatcloud.constants import KRISP_VIVA_MODELS, Region

MAX_ALIVE_CHECKS = 120
ALIVE_CHECK_SLEEP = 5
# How many *consecutive* transient status-poll failures to tolerate before
# giving up. A single successful poll resets this budget, so this only trips on
# a sustained outage, not on isolated blips.
MAX_CONSECUTIVE_POLL_FAILURES = 5


def _poll_failure_is_transient(error: dict | None, no_response: bool = False) -> bool:
    """Decide whether a failed status poll should be retried rather than aborting.

    A status poll can fail in a few ways, and only some are worth retrying:

    - **No error payload** (``error is None``): the service object isn't visible
      yet, or the answer carried no body. Always transient.
    - **No response at all** (``no_response``, from ``API.no_response()``): the
      request never reached the API or its answer never came back (connection
      reset, timeout). Always transient. The error it carries describes the
      connection rather than anything the server said, so it has no code to
      classify below.
    - **5xx**: a server-side blip (e.g. the 502 from PCC-867). Transient.
    - **4xx or a non-numeric application code**: a real client/auth/config
      problem that won't clear on its own. Not transient — abort.
    """
    if not error or no_response:
        return True
    code = str(error.get("code", "")) if isinstance(error, dict) else ""
    if code.isdigit():
        return 500 <= int(code) <= 599
    return False


# ----- Cloud Build Flow


async def _upload_build_context(tarball: bytes, org: str, region: str | None) -> UploadResult:
    """Upload the build context, with a fresh upload URL for every attempt, and
    say what each attempt is doing and why one failed."""
    size = format_size(len(tarball))
    label = f"Uploading build context ({size})"

    with console.status("[dim]Requesting upload URL...[/dim]", spinner="dots") as status:

        async def get_target(attempt: int, attempts: int) -> UploadTarget | UploadFailure | None:
            nonlocal label
            status.update("[dim]Requesting upload URL...[/dim]")
            started = time.monotonic()
            # The failure is reported here, as an attempt or as the API's refusal.
            try:
                upload_data, error = await API.bubble_error().build_upload_url(
                    org=org, region=region
                )
            except aiohttp.ClientResponseError as e:
                # A refusal with an empty body (`{}`) leaves no error to hand back,
                # so it is raised instead. Its status decides, as for any other.
                upload_data, error = None, {"code": str(e.status)}
            failed = API.error_status
            # A header that can't be read is taken as a wait longer than the cap.
            retry_after = retry_after_seconds(API.error_retry_after) if failed == 429 else None
            if error and (
                API.no_response()
                or (failed or 0) >= 500
                # Asked to slow down, for no longer than the upload waits between attempts.
                or (failed == 429 and (retry_after is None or retry_after <= UPLOAD_BACKOFF_CAP))
            ):
                # Another attempt can get past this. Any other refusal would only repeat.
                return UploadFailure(
                    retryable=True,
                    elapsed=time.monotonic() - started,
                    status=failed,
                    url_request=True,
                    retry_after=retry_after,
                )
            if error or not upload_data:
                API.print_error()
                console.error("Failed to get upload URL")
                return None
            label = f"Uploading build context ({size})"
            if attempt > 1:
                label += f", attempt {attempt} of {attempts}"
            status.update(f"[dim]{label}...[/dim]")
            return UploadTarget(
                url=upload_data["uploadUrl"],
                fields=upload_data["uploadFields"],
                upload_id=upload_data["uploadId"],
            )

        def show_progress(sent: int, total: int | None) -> None:
            # Only on a terminal: outside rich mode, every new status is a line of its own.
            if console.rich_output and total:
                status.update(f"[dim]{label}... {sent * 100 // total}%[/dim]")

        def warn(attempt: int, attempts: int, failure: UploadFailure) -> None:
            again = " Retrying." if failure.retryable and attempt < attempts else ""
            console.print(
                f"[yellow]Upload attempt {attempt} of {attempts} failed after "
                f"{failure.elapsed:.0f}s: {describe_upload_failure(failure)}.{again}[/yellow]"
            )

        return await upload_build_context(
            tarball, get_target, on_failure=warn, on_progress=show_progress
        )


def _upload_failed_message(upload: UploadResult) -> str:
    """What failed and what to do about it, for an upload that gave up."""
    failure = upload.failure
    cause = describe_upload_failure(failure) if failure else "unknown error"
    if failure is None or not failure.retryable:
        return (
            f"Could not upload the build context. Error: {cause}.\n\n"
            "Run the command again. If it fails the same way, contact support."
        )
    if failure.url_request and failure.status is not None:
        advice = (
            "Pipecat Cloud is busy or having trouble. Wait a minute, then run the command again."
        )
    elif failure.status is not None and failure.code != "RequestTimeout":
        advice = "The storage service returned errors. Wait a minute, then run the command again."
    else:
        advice = "Check your network connection and run the command again."
        if failure.phase == "sending" and not isinstance(failure.error, UploadTimedOut):
            # A connection closed part way through can be the upload being refused.
            advice += " If this keeps happening, contact support."
    return (
        f"Could not upload the build context after {upload.attempts} attempts. "
        f"Last error: {cause}.\n\n{advice}"
    )


async def _cloud_build_flow(
    build_config: BuildConfig,
    region: str | None,
    org: str,
    auto_yes: bool,
) -> str | None:
    """
    Execute the cloud build flow.

    Args:
        build_config: Build configuration (context_dir, dockerfile, excludes)
        region: Target region for the build
        org: Organization ID
        auto_yes: Skip prompts (for CI/CD)

    Returns:
        build_id on success, None on failure
    """
    # Resolve region - fetch org default if not explicitly specified
    if region:
        region_display = f"[green]{region}[/green]"
    else:
        props, error = await API.properties(org)
        if error:
            console.error("Failed to fetch organization properties")
            return None
        region = props["defaultRegion"]
        region_display = f"[green]{region}[/green] [dim](organization default)[/dim]"

    context_dir = Path(build_config.context_dir).resolve()
    dockerfile_path = context_dir / build_config.dockerfile

    # Check for Dockerfile
    if not dockerfile_path.exists():
        console.error(
            f"No Dockerfile found at [bold]{dockerfile_path}[/bold]\n\n"
            "A Dockerfile is required for cloud builds.\n\n"
            "See the quickstart project for a reference Dockerfile:\n"
            "  https://github.com/pipecat-ai/pipecat-quickstart"
        )
        return None

    warn_latest_base_image(dockerfile_path)

    # Show build summary and confirm in interactive mode
    if not auto_yes:
        console.print(
            Panel(
                f"[bold white]Organization:[/bold white] [green]{org}[/green]\n"
                f"[bold white]Region:[/bold white] {region_display}\n"
                f"[bold white]Dockerfile:[/bold white] [green]{build_config.dockerfile}[/green]\n"
                f"[bold white]Context:[/bold white] [green]{context_dir}[/green]",
                title="Cloud Build",
                title_align="left",
                border_style="cyan",
            )
        )
        console.require_interactive("--yes")
        if not typer.confirm("Proceed with cloud build?", default=True):
            console.cancel()
            return None

    # Create deterministic tarball
    console.print("[dim]Creating build context...[/dim]")
    try:
        exclusions = get_exclusions(context_dir, build_config.exclude_patterns)
        build_context = create_deterministic_tarball(
            context_dir=str(context_dir),
            exclusions=exclusions,
            dockerfile_path=build_config.dockerfile,
        )
    except FileNotFoundError as e:
        console.error(str(e))
        return None
    except ValueError as e:
        console.error(str(e))
        return None

    console.print(
        f"[dim]Build context: {build_context.file_count} files, "
        f"{format_size(len(build_context.tarball))} compressed, "
        f"hash={build_context.context_hash}[/dim]"
    )

    # Check cache
    console.print("[dim]Checking build cache...[/dim]")
    cached_builds, cache_error = await API.build_list(
        org=org,
        context_hash=build_context.context_hash,
        region=region,
        status=BuildStatus.SUCCESS,
        limit=1,
    )

    if cached_builds and cached_builds.get("builds"):
        cached_build = cached_builds["builds"][0]
        del build_context  # Free tarball memory, no upload needed
        console.success(
            f"[bold white]Build ID:[/bold white] {cached_build['id']}\n"
            f"[bold white]Created:[/bold white] {cached_build.get('createdAt', 'N/A')}\n\n"
            f"[dim]Using cached build - no upload needed[/dim]",
            title="Cached Build Found",
        )
        return cached_build["id"]

    console.print("[dim]No cached build found, starting new build...[/dim]")

    upload = await _upload_build_context(build_context.tarball, org, region)

    # Free tarball memory now that upload is done
    del build_context

    if upload.upload_id is None:
        if upload.failure is not None:
            if upload.failure.url_request:
                # The API's own error, rendered as for any other API call (and,
                # in JSON mode, as the JSON error object on stdout).
                API.print_error()
            console.error(_upload_failed_message(upload))
        return None

    console.print("[green]Upload complete[/green]")

    # Create build
    with console.status("[dim]Starting build...[/dim]", spinner="dots"):
        build_result, error = await API.build_create(
            org=org,
            upload_id=upload.upload_id,
            region=region,
            dockerfile_path=build_config.dockerfile,
        )

    if error or not build_result:
        console.error("Failed to start build")
        return None

    build_data = build_result.get("build", build_result)
    build_id = build_data.get("id")

    # Check if this was a cache hit on the server side
    if build_result.get("cached"):
        console.success(
            f"[bold white]Build ID:[/bold white] {build_id}\n\n"
            f"[dim]Server found matching cached build[/dim]",
            title="Using Cached Build",
        )
        return build_id

    console.print(f"[cyan]Build started: {build_id}[/cyan]")

    # Poll for completion
    last_status = None

    with console.status(
        "[dim]Building image (this may take a few minutes)...[/dim]", spinner="bouncingBar"
    ) as build_status:

        def status_callback(build):
            nonlocal last_status
            status = build.get("status", "unknown")
            if status != last_status:
                last_status = status
                build_status.update(f"[dim]Build status: {status}[/dim]")

        success, final_build = await poll_build_status(
            build_id=build_id,
            org=org,
            api_client=API,
            poll_interval=5.0,
            max_duration=600.0,
            status_callback=status_callback,
        )

    if success:
        duration = final_build.get("buildDurationSeconds")
        # Duration lives in the title; repeating it in the body rendered as a
        # dangling unitless "Duration: 99" in plain mode.
        duration_str = f" ({duration}s)" if duration else ""
        console.success(
            f"[bold white]Build ID:[/bold white] {build_id}",
            title=f"Build Complete{duration_str}",
        )
        return build_id
    else:
        error_msg = final_build.get("errorMessage", final_build.get("error", "Unknown error"))
        console.error(
            f"Build failed: {error_msg}\n\n"
            f"[dim]View logs with:[/dim] [bold]{PIPECAT_CLI_NAME} build logs {build_id}[/bold]"
        )
        return None


# ----- Command


async def _org_has_public_key(org: str) -> bool | None:
    """Whether the organization has an active public API key, or None if that can't be told.

    The API lists revoked keys alongside active ones, so those don't count. The Sandbox needs
    an active public key. This is a hint after a successful deploy, so a failed lookup is not
    an error: bubble_error keeps the client from printing one.
    """
    try:
        data, error = await API.bubble_error().api_keys(org=org)
    except Exception as e:
        # bubble_error only quiets an error the API answered with. A failure on our side of
        # the request (a token refresh that can't write the config file, say) still raises,
        # and it must not turn a deploy that already landed into a failed command.
        logger.debug(f"Public API key lookup failed: {describe_exception(e)}")
        return None
    if error or not isinstance(data, dict):
        return None
    return any(not key.get("revoked") for key in data.get("public") or [])


async def _sandbox_hint(org: str, sandbox_link: str) -> str:
    """The Sandbox link for a deployed agent, led by a note if the org has no public key."""
    key_note = ""
    if await _org_has_public_key(org) is False:
        key_note = (
            "[yellow]The Sandbox needs a public API key. Create one:[/yellow]\n"
            f"[bold yellow]`{PIPECAT_CLI_NAME} organizations keys create`[/bold yellow]\n\n"
        )
    return (
        f"{key_note}"
        f"[white]Talk to your agent in the Sandbox:\n[/white]"
        f"[link={sandbox_link}]{sandbox_link}[/link]"
    )


async def _report_git_first_deploy(params: DeployConfigParams, org: str) -> None:
    """Follow the first deploy of a newly created git-sourced agent.

    The create call returns as soon as the agent and its binding exist, so
    everything the user cares about — the build, then the rollout — happens
    afterwards and is only visible through the deploy attempt.
    """
    console.print(
        f"[bold cyan]Created[/bold cyan] agent '{params.agent_name}' from "
        f"{params.git.repo}@{params.git.branch}"
    )

    # No commit to match on: this is the agent's first attempt, so whatever
    # attempt exists is the one that was just queued, and nothing can have
    # superseded it.
    result = await follow_git_deploy(agent_name=params.agent_name or "", org=org, commit_sha="")
    report_git_deploy_result(result, params.agent_name or "", first_deploy=True)

    # Only a first deploy that finished and succeeded: a failed, superseded or still
    # building one exits or reports above, and has nothing to try yet.
    if git_deploy_succeeded(result):
        sandbox_link = sandbox_url(config.get("dashboard_host"), org, params.agent_name or "")
        console.print(f"\n{await _sandbox_hint(org, sandbox_link)}")


async def _deploy(params: DeployConfigParams, org, force: bool = False):
    existing_agent = False

    # Check for an existing deployment with this agent name
    with console.status(
        "[dim]Checking for existing agent deployment...[/dim]", spinner="dots"
    ) as live:
        data, error = await API.agent(agent_name=params.agent_name, org=org, live=live)

        if error:
            live.stop()
            raise typer.Exit(1)

        if data:
            existing_agent = True

            # `git` is accepted on create only — the update path ignores it —
            # so re-pointing here would look like it worked and change nothing.
            # Send the caller to the command that does bind a repo.
            if params.git.is_set():
                live.stop()
                current = data.get("git")
                console.error(
                    f"Agent '{params.agent_name}' already exists, and a GitHub source can "
                    "only be set when an agent is created.\n"
                    + (
                        f"[dim]It is currently linked to {current['repoFullName']}@"
                        f"{current['branch']}.[/dim]\n"
                        if current
                        else ""
                    )
                    + f"[dim]Change its link with [bold]{PIPECAT_CLI_NAME} project link "
                    f"{params.agent_name} --repo {params.git.repo} --branch "
                    f"{params.git.branch}[/bold], then deploy it with [bold]"
                    f"{PIPECAT_CLI_NAME} project deploy {params.agent_name} --github[/bold].[/dim]"
                )
                raise typer.Exit(1)

            # Said before the confirmation, so the deploy can still be called off.
            turned_off = auth_settings_turned_off(params, data)
            if turned_off:
                live.stop()
                for key in turned_off:
                    console.print(
                        f"[yellow]Warning: agent '{params.agent_name}' has {key} = \"token\", "
                        f"and pcc-deploy.toml does not set {key}, so this deploy resets it to "
                        f'"none". To keep it, add {key} = "token" to pcc-deploy.toml.[/yellow]'
                    )

            if not force:
                live.stop()
                console.require_interactive("--yes")
                if not typer.confirm(
                    f"Deployment for agent '{params.agent_name}' exists. Do you want to update it? Note: this will not interrupt any active sessions",
                    default=True,
                ):
                    console.cancel()
                    raise typer.Exit(1)

    # Start the deployment process
    with console.status("[dim]Preparing deployment...", spinner="dots") as live:
        """
        # 1. Check that provided secret set exists
        """
        if params.secret_set:
            live.update(f"[dim]Verifying secret set {params.secret_set} exists...[/dim]")
            # Fetch the set itself rather than its key names. Referenced sets
            # (self-hosted regions) deliberately carry no key-name rows, so an
            # empty key list means "contents are invisible by design", not
            # "missing". Readiness stays a server-side deploy gate.
            secret_set_data, error = await API.secrets_get(
                secret_set=params.secret_set, org=org, live=live
            )

            if error:
                raise typer.Exit(1)

            if not secret_set_data:
                live.stop()
                console.error(
                    f"Secret set [bold]'{params.secret_set}'[/bold] not found in organization [bold]'{org}'[/bold]"
                )
                raise typer.Exit(1)

        """
        # 2. Check that provided image pull secret exists
        """
        if params.image_credentials:
            live.update(
                f"[dim]Verifying image pull secret {params.image_credentials} exists...[/dim]"
            )
            sets, error = await API.secrets_list(org=org, live=live)

            if error:
                raise typer.Exit(1)

            # Image pull secrets are globally unique by name (region is validated
            # server-side at deploy), so match on name + type without region filter.
            creds_exist = any(
                s.get("name") == params.image_credentials and s.get("type") == "imagePullSecret"
                for s in (sets or [])
            )

            if not creds_exist:
                live.stop()
                console.error(
                    f"Image pull secret with name [bold]'{params.image_credentials}'[/bold] not found in organization [bold]'{org}'[/bold]"
                )
                raise typer.Exit(1)

        live.update(
            f"[dim]{'Updating' if existing_agent else 'Pushing'} agent manifest for[/dim] [cyan]'{params.agent_name}'[/cyan]"
        )

        result, error = await API.deploy(
            deploy_config=params, update=existing_agent, org=org, live=live
        )

        if error:
            raise typer.Exit(1)

        if not existing_agent and not result:
            live.stop()
            console.error("A problem occured during deployment. Please contact support.")
            raise typer.Exit(1)

        # Close the live display before starting the new polling phase
        live.stop()

        # Surface API warning (e.g. when identical config was deployed without --force)
        if result and result.get("warning"):
            console.print(f"[yellow]Warning: {result['warning']}[/yellow]")

        # An API that predates WhatsApp auth drops the field without an error,
        # so the deploy succeeds with the webhook left open. Say so; the deploy
        # itself went through, so this is a warning and not a failure.
        if whatsapp_auth_unconfirmed(params.whatsapp_auth, result):
            console.print(
                '[yellow]Warning: the API did not confirm whatsapp_auth = "token" for this '
                "agent. An API without this setting ignores it, and the agent's WhatsApp "
                "webhook then accepts requests without your public API key.[/yellow]"
            )

    # A git-sourced create has no deployment to wait on yet: the API enqueues
    # the first deploy and the worker builds the repo before anything is
    # scheduled. Follow that attempt instead of the readiness poll below, which
    # would time out long before a cold build finishes.
    if params.git.is_set():
        await _report_git_first_deploy(params, org)
        return

    """
    # 3. Poll status until healthy
    """
    active_deployment_id = None
    is_ready = False
    last_status = None
    checks_performed = 0
    consecutive_failures = 0

    console.print(
        f"[bold cyan]{'Updating' if existing_agent else 'Pushing'}[/bold cyan] deployment for agent '{params.agent_name}'"
    )

    # Create a simple spinner for the polling phase
    deployment_status_message = "[dim]Waiting for deployment to become ready...[/dim]"
    with console.status(deployment_status_message, spinner="bouncingBar") as status:
        try:
            while checks_performed < MAX_ALIVE_CHECKS:
                logger.debug("Polling for deployment status")

                # Get deployment status
                agent_status, error = await API.agent(
                    agent_name=params.agent_name, org=org, live=None
                )

                logger.debug(f"Deployment status: {describe_body(agent_status)}")

                # A failed poll returns (None, error). Handle that here, *before*
                # touching agent_status, so a transient blip can't crash the
                # deploy with an AttributeError on None. Transient failures (5xx,
                # network, not-yet-visible service) are retried up to a small
                # consecutive cap; non-transient ones (4xx/auth) abort right away.
                if error or agent_status is None:
                    if _poll_failure_is_transient(error, API.no_response()):
                        consecutive_failures += 1
                        if consecutive_failures <= MAX_CONSECUTIVE_POLL_FAILURES:
                            logger.debug(
                                "Transient status-poll failure "
                                f"({consecutive_failures}/{MAX_CONSECUTIVE_POLL_FAILURES}): "
                                f"{describe_api_error(error)}"
                            )
                            status.update(
                                "[dim]Waiting for deployment status "
                                "(retrying after a transient API error)...[/dim]"
                            )
                            await asyncio.sleep(ALIVE_CHECK_SLEEP)
                            checks_performed += 1
                            continue
                        # Sustained failures — the deploy itself may well have
                        # succeeded, so point the user at `agent status` rather
                        # than implying it failed.
                        status.stop()
                        console.error(
                            "Error checking deployment status: the API returned a "
                            f"transient error {MAX_CONSECUTIVE_POLL_FAILURES} times in a row.\n"
                            "Your deployment may still be in progress. Check it with "
                            f"`{PIPECAT_CLI_NAME} project status {params.agent_name}`"
                        )
                        raise typer.Exit(1)
                    # Non-transient error (4xx, auth, etc.) — abort immediately.
                    status.stop()
                    console.error("Error checking deployment status")
                    raise typer.Exit(1)

                # Successful poll — reset the transient-failure budget.
                consecutive_failures = 0

                # Look for any error messages in the agent status
                # Exit out of the polling loop if we find an error
                status_errors = agent_status.get("errors", [])
                if status_errors and len(status_errors) > 0:
                    status.stop()
                    # Pluck the first error message
                    error_message = status_errors[0]
                    if "code" in error_message and "message" in error_message:
                        console.api_error(error_message, "Agent deployment failed")
                    else:
                        console.error(f"Deployment failed with an unknown error: {status_errors}")
                    raise typer.Exit(1)

                # Capture the deployment ID for display
                desired_deployment_id = agent_status.get(
                    "desiredDeploymentId", agent_status.get("activeDeploymentId")
                )
                if desired_deployment_id and not active_deployment_id:
                    active_deployment_id = desired_deployment_id

                # Interpret status using conditions, availability, and revision info
                last_status = interpret_deployment_status(
                    agent_status, desired_deployment_id=desired_deployment_id
                )

                logger.debug(
                    f"Interpreted phase: {last_status.phase}, available: {last_status.is_available}"
                )

                if last_status.is_ready:
                    is_ready = True
                    break

                # Update spinner with current status message
                status.update(last_status.status_message)

                # Wait before checking again
                await asyncio.sleep(ALIVE_CHECK_SLEEP)
                checks_performed += 1

        except KeyboardInterrupt:
            status.stop()
            console.print(
                "\n[yellow]Deployment monitoring interrupted. The deployment may still be in progress.[/yellow]"
            )
            raise typer.Exit(1)

    sandbox_link = sandbox_url(config.get("dashboard_host"), org, params.agent_name or "")

    if console.json_output:
        console.output_json(
            {
                "agentName": params.agent_name,
                "deploymentId": active_deployment_id,
                "ready": is_ready,
                "available": bool(last_status and last_status.is_available),
                "sandboxUrl": sandbox_link if is_ready else None,
            }
        )

    if is_ready:
        console.success(
            f"Agent deployment [bold]'{params.agent_name}'[/bold] is ready\n\n"
            f"{await _sandbox_hint(org, sandbox_link)}",
            title_extra=f"{'Update' if existing_agent else 'Deployment'} complete",
        )
    elif last_status and last_status.is_available:
        # Timed out but service is available — soft warning, not a hard error
        timeout_seconds = MAX_ALIVE_CHECKS * ALIVE_CHECK_SLEEP
        console.print(
            Panel(
                f"Service is available and serving traffic, but the new deployment hasn't fully rolled out after {timeout_seconds}s.\n"
                f"This is normal for deployments with large images or high replica counts.\n\n"
                f"[bold]Check status:[/bold]  `{PIPECAT_CLI_NAME} project status {params.agent_name}`\n"
                f"[bold]View logs:[/bold]    `{PIPECAT_CLI_NAME} project logs {params.agent_name}`",
                title="Deployment still in progress",
                title_align="left",
                border_style="yellow",
            )
        )
    elif last_status and last_status.degraded_reason:
        # Timed out with degraded status
        console.print(
            Panel(
                f"Deployment is degraded: {last_status.degraded_reason}\n\n"
                f"[bold]Check status:[/bold]  `{PIPECAT_CLI_NAME} project status {params.agent_name}`\n"
                f"[bold]View logs:[/bold]    `{PIPECAT_CLI_NAME} project logs {params.agent_name}`",
                title="Deployment degraded",
                title_align="left",
                border_style="red",
            )
        )
        raise typer.Exit(1)
    else:
        timeout_seconds = MAX_ALIVE_CHECKS * ALIVE_CHECK_SLEEP
        console.error(
            f"Deployment did not become available within {timeout_seconds} seconds.\n"
            f"Please check logs with `{PIPECAT_CLI_NAME} project logs {params.agent_name}`"
        )
        raise typer.Exit(1)


def create_deploy_command(app: typer.Typer):
    @app.command(name="deploy", help="Deploy agent to Pipecat Cloud")
    @synchronizer.create_blocking
    @requires_login
    @with_deploy_config
    async def deploy(
        deploy_config=typer.Option(None, hidden=True),
        config_file: str | None = CONFIG_FILE_OPTION,
        agent_name: str = typer.Argument(
            None, help="Name of the agent to deploy e.g. 'my-agent'", show_default=False
        ),
        image: str = typer.Argument(
            None, help="Docker image location e.g. 'my-image:latest'", show_default=False
        ),
        credentials: str = typer.Option(
            None,
            "--credentials",
            "-c",
            help="Image pull secret to use for deployment",
            rich_help_panel="Deployment Configuration",
            show_default=False,
        ),
        min_agents: int = typer.Option(
            None,
            "--min-agents",
            "-min",
            help="Minimum number of agents to keep warm",
            rich_help_panel="Deployment Configuration",
            min=0,
        ),
        max_agents: int = typer.Option(
            None,
            "--max-agents",
            "-max",
            help="Maximum number of allowed agents (default cap 50, contact support to raise)",
            rich_help_panel="Deployment Configuration",
            min=1,
        ),
        secret_set: str = typer.Option(
            None,
            "--secrets",
            "-s",
            help="Secret set to use for deployment",
            rich_help_panel="Deployment Configuration",
        ),
        organization: str = typer.Option(
            None,
            "--organization",
            "-o",
            help="Organization to deploy to",
            rich_help_panel="Deployment Configuration",
        ),
        krisp_viva_audio_filter: str = typer.Option(
            None,
            "--krisp-viva-audio-filter",
            help=f"Enable Krisp VIVA with audio filter model ({' or '.join(KRISP_VIVA_MODELS)})",
            rich_help_panel="Deployment Configuration",
        ),
        profile: str = typer.Option(
            None,
            "--profile",
            "-p",
            help="Agent profile to use for deployment",
            rich_help_panel="Deployment Configuration",
        ),
        resources: str = typer.Option(
            None,
            "--resources",
            help=(
                "Explicit sizing for enterprise (self-hosted) regions, as "
                "cpu=<quantity>,memory=<quantity> (e.g. cpu=2,memory=4Gi). "
                "Mutually exclusive with --profile."
            ),
            rich_help_panel="Deployment Configuration",
        ),
        region: Region | None = typer.Option(
            None,
            "--region",
            "-r",
            help="Region for service deployment",
            rich_help_panel="Deployment Configuration",
        ),
        architecture: str = typer.Option(
            None,
            "--architecture",
            help=(
                "CPU architecture the agent image requires (amd64 or arm64). "
                "Omitted, the region's default applies. Regions support "
                "specific architectures — see 'regions list'. Must match how "
                "the image was built."
            ),
            rich_help_panel="Deployment Configuration",
        ),
        max_session_duration: int | None = typer.Option(
            None,
            "--max-session-duration",
            help="Maximum session duration in seconds (60-14400, default 7200). Sessions are terminated when this limit is reached.",
            rich_help_panel="Deployment Configuration",
            min=60,
            max=14400,
        ),
        force: bool = typer.Option(
            False,
            "--force",
            "-f",
            help="Force a new deployment even if config hasn't changed",
            rich_help_panel="Additional Options",
        ),
        yes: bool = typer.Option(
            False,
            "--yes",
            "-y",
            help="Automatic yes to all prompts (for CI/CD automation)",
            rich_help_panel="Additional Options",
        ),
        no_credentials: bool = typer.Option(
            False,
            "--no-credentials",
            "-nc",
            help="Deployment will not require an image pull secret",
            rich_help_panel="Additional Options",
        ),
        build_dir: str = typer.Option(
            None,
            "--build-dir",
            "-d",
            help="Build context directory (for cloud builds)",
            rich_help_panel="Cloud Build Options",
        ),
        dockerfile: str = typer.Option(
            None,
            "--dockerfile",
            help="Path to Dockerfile (for cloud builds)",
            rich_help_panel="Cloud Build Options",
        ),
        build_id: str = typer.Option(
            None,
            "--build-id",
            "-b",
            help="Use an existing cloud build ID",
            rich_help_panel="Cloud Build Options",
        ),
        repo: str = typer.Option(
            None,
            "--repo",
            help="Create the agent from a GitHub repository, as 'owner/repo'",
            rich_help_panel="GitHub Source",
        ),
        branch: str = typer.Option(
            None,
            "--branch",
            help="Branch to build and deploy from",
            rich_help_panel="GitHub Source",
        ),
        git_dockerfile_path: str = typer.Option(
            None,
            "--dockerfile-path",
            help="Path to the Dockerfile within the repository (default: Dockerfile)",
            rich_help_panel="GitHub Source",
        ),
        subdirectory: str = typer.Option(
            None,
            "--subdirectory",
            help="Build context subdirectory within the repository",
            rich_help_panel="GitHub Source",
        ),
    ):
        org = organization or config.get("org")

        # Combine automation flags
        auto_yes = yes or force

        # Compose deployment config from CLI options and config file (if provided)
        # Order of precedence:
        #   1. Arguments provided to the CLI deploy command
        #   2. Values from the config toml file
        #   3. CLI command defaults

        partial_config = deploy_config or DeployConfigParams()

        # Override any local config values from passed CLI arguments
        partial_config.agent_name = agent_name or partial_config.agent_name
        partial_config.image = image or partial_config.image
        partial_config.image_credentials = credentials or partial_config.image_credentials
        partial_config.secret_set = secret_set or partial_config.secret_set
        partial_config.scaling = ScalingParams(
            min_agents=min_agents if min_agents is not None else partial_config.scaling.min_agents,
            max_agents=max_agents if max_agents is not None else partial_config.scaling.max_agents,
        )
        # Sizing precedence: --profile and --resources are mutually exclusive,
        # and an explicit CLI flag beats the toml's *other* sizing source in
        # both directions (symmetry per #187 review) — --resources clears a
        # toml agent_profile, --profile clears a toml [resources].
        partial_config.agent_profile = profile or partial_config.agent_profile
        if profile is not None and resources is None:
            partial_config.resources = ResourcesConfig()
        if resources is not None:
            try:
                partial_config.resources = parse_resources_option(resources)
            except ValueError as e:
                console.error(str(e))
                raise typer.Exit(1)
            if profile is None:
                partial_config.agent_profile = None
        if partial_config.agent_profile is not None and partial_config.resources.is_set():
            console.error(
                "Cannot specify both an agent profile and explicit resources. "
                "Use --profile or --resources, not both."
            )
            raise typer.Exit(1)
        partial_config.force_redeploy = force
        partial_config.max_session_duration = (
            max_session_duration
            if max_session_duration is not None
            else partial_config.max_session_duration
        )

        # GitHub source (PCC-933): flags beat the toml [git] section, field by
        # field, the same way every other option here does.
        toml_git = partial_config.git
        try:
            partial_config.git = GitSourceConfig(
                repo=repo or toml_git.repo,
                branch=branch or toml_git.branch,
                dockerfile_path=git_dockerfile_path or toml_git.dockerfile_path,
                subdirectory=subdirectory or toml_git.subdirectory,
            )
        except ValueError as e:
            console.error(str(e))
            raise typer.Exit(1) from None

        using_git_source = partial_config.git.is_set()

        git_conflict = validate_git_source_combination(partial_config)
        if git_conflict:
            console.error(git_conflict)
            raise typer.Exit(1)

        # Override build config from CLI args
        if build_dir:
            partial_config.build_config.context_dir = build_dir
        if dockerfile:
            partial_config.build_config.dockerfile = dockerfile
        if build_id:
            partial_config.build_id = build_id

        # Handle region - if not specified, API will use org's default region
        deploy_region = region or partial_config.region
        partial_config.region = deploy_region  # Can be None, API will use org default

        # Validate region if explicitly provided
        if deploy_region and (region_message := await region_error(deploy_region, org=org)):
            console.error(region_message)
            raise typer.Exit(1)

        # Architecture (PCC-1105): flag beats toml; vocabulary is exactly
        # kubernetes.io/arch. Pre-validate against the region's capability
        # when the regions payload carries it — a deploy-time error here
        # beats an exec-format crashloop; older APIs defer to the server's
        # own 400, which names the supported list.
        partial_config.architecture = architecture or partial_config.architecture
        if partial_config.architecture is not None:
            if partial_config.architecture not in ("amd64", "arm64"):
                console.error(
                    f"Invalid architecture '{partial_config.architecture}'. "
                    "Valid values are: amd64, arm64"
                )
                raise typer.Exit(1)
            if deploy_region:
                arch_error = validate_architecture_for_region(
                    partial_config.architecture, deploy_region, await get_regions(org=org)
                )
                if arch_error:
                    console.error(arch_error)
                    raise typer.Exit(1)

        # Handle Krisp VIVA configuration
        if krisp_viva_audio_filter is not None:
            partial_config.krisp_viva = KrispVivaConfig(audio_filter=krisp_viva_audio_filter)

        # Assert agent name is provided
        if not partial_config.agent_name:
            console.error("Agent name is required")
            raise typer.Exit(1)

        # Track if we're using cloud build (either from --build-id or interactive build)
        using_cloud_build = bool(partial_config.build_id)

        # Handle image: if not provided, offer cloud build. A git-sourced agent
        # skips this entirely — the deploy worker builds the repo, so there is
        # no image for the caller to supply or for us to build locally.
        if not using_git_source and not partial_config.image and not partial_config.build_id:
            if auto_yes:
                # CI/CD mode: automatically use cloud build
                console.print("[cyan]No image specified, using Pipecat Cloud Build...[/cyan]")
                should_build = True
            else:
                # Interactive mode: offer choice
                console.print(
                    Panel(
                        "Pipecat Cloud can build your image automatically.\n\n"
                        "You can also provide a pre-built image with [bold]--image[/bold] or\n"
                        "an existing build with [bold]--build-id[/bold] in pcc-deploy.toml.",
                        title="[yellow]Image Required[/yellow]",
                        title_align="left",
                        border_style="yellow",
                    )
                )
                console.require_interactive("--yes")
                should_build = typer.confirm(
                    "Would you like to build with Pipecat Cloud?",
                    default=True,
                )

            if should_build:
                build_id = await _cloud_build_flow(
                    build_config=partial_config.build_config,
                    region=deploy_region,
                    org=org,
                    auto_yes=auto_yes,
                )

                if not build_id:
                    raise typer.Exit(1)

                partial_config.build_id = build_id
                using_cloud_build = True
            else:
                console.cancel()
                raise typer.Exit(1)

        # Assert credentials are provided if not using --no-credentials / force flag
        # Skip this check for cloud builds (they use managed credentials)
        if (
            not using_cloud_build
            and not using_git_source
            and not no_credentials
            and not partial_config.image_credentials
            and not auto_yes
        ):
            console.error(
                "Deployments require an image pull secret [bold](--credentials)[/bold] to securely pull images from private repositories."
                "\nPlease provide an image pull secret name or use [bold][--no-credentials][/bold] to deploy without one.",
                subtitle="Learn more: https://docs.pipecat.ai/pipecat-cloud/fundamentals/secrets#image-pull-secrets",
                title_extra="Attempt to deploy without repository credentials",
            )
            raise typer.Exit(1)

        max_agents_display = (
            str(partial_config.scaling.max_agents)
            if partial_config.scaling.max_agents
            else "[dim]Use existing or default[/dim]"
        )

        # Resolve region display - fetch org default if not explicitly specified
        if partial_config.region:
            region_display = f"[green]{partial_config.region}[/green]"
        else:
            # Fetch org's default region to show user what will be used
            props, error = await API.properties(org)
            if error:
                raise typer.Exit(1)
            region_display = (
                f"[green]{props['defaultRegion']}[/green] [dim](organization default)[/dim]"
            )

        # Build the image/build display line
        if using_git_source:
            image_display = (
                f"[bold white]GitHub:[/bold white] [green]{partial_config.git.repo}"
                f"@{partial_config.git.branch}[/green]"
            )
        elif using_cloud_build:
            image_display = (
                f"[bold white]Cloud Build:[/bold white] [green]{partial_config.build_id}[/green]"
            )
        else:
            image_display = f"[bold white]Image:[/bold white] [green]{partial_config.image}[/green]"

        # Build content items
        content_items = [
            f"[bold white]Agent name:[/bold white] [green]{partial_config.agent_name}[/green]",
            image_display,
            f"[bold white]Organization:[/bold white] [green]{org}[/green]",
            f"[bold white]Region:[/bold white] {region_display}",
            f"[bold white]Secret set:[/bold white] {'[dim]None[/dim]' if not partial_config.secret_set else '[green] ' + partial_config.secret_set + '[/green]'}",
        ]

        if using_git_source:
            content_items.append(
                "[bold white]Dockerfile path:[/bold white] [green]"
                f"{partial_config.git.dockerfile_path or 'Dockerfile'}[/green]"
            )
            if partial_config.git.subdirectory:
                content_items.append(
                    "[bold white]Subdirectory:[/bold white] "
                    f"[green]{partial_config.git.subdirectory}[/green]"
                )

        # Only show image pull secret for non-cloud builds
        if not using_cloud_build and not using_git_source:
            content_items.append(
                f"[bold white]Image pull secret:[/bold white] {'[dim]None[/dim]' if not partial_config.image_credentials else '[green]' + partial_config.image_credentials + '[/green]'}"
            )

        content_items.extend(
            [
                f"[bold white]Agent profile:[/bold white] {'[dim]None[/dim]' if not partial_config.agent_profile else '[green]' + partial_config.agent_profile + '[/green]'}",
                f"[bold white]Resources:[/bold white] {'[green]cpu=' + str(partial_config.resources.cpu) + ', memory=' + str(partial_config.resources.memory) + '[/green]' if partial_config.resources.is_set() else '[dim]None[/dim]'}",
                f"[bold white]Krisp VIVA:[/bold white] {'[dim]Disabled[/dim]' if not partial_config.krisp_viva.audio_filter else '[green]Enabled (' + partial_config.krisp_viva.audio_filter + ')[/green]'}",
            ]
        )

        if partial_config.websocket_auth:
            content_items.append(
                f"[bold white]WebSocket auth:[/bold white] [green]{partial_config.websocket_auth}[/green]"
            )

        if partial_config.whatsapp_auth:
            content_items.append(
                f"[bold white]WhatsApp auth:[/bold white] [green]{partial_config.whatsapp_auth}[/green]"
            )

        content_items.extend(
            [
                f"[bold white]Max session duration:[/bold white] {'[dim]Default[/dim]' if partial_config.max_session_duration is None else '[green]' + str(partial_config.max_session_duration) + 's[/green]'}",
                "\n[dim]Scaling configuration:[/dim]",
            ]
        )

        cost_note = (
            f"Note: Usage costs will apply for {partial_config.scaling.min_agents} reserved agent(s). Please see: https://www.daily.co/pricing/pipecat-cloud/"
            if partial_config.scaling.min_agents
            else "Note: Deploying with 0 minimum agents may result in cold starts"
        )

        if not console.rich_output:
            console.print("Review deployment:")
            for item in content_items:
                console.print(item)
            console.print(f"Min agents: {partial_config.scaling.min_agents}")
            console.print(f"Max agents: {max_agents_display}")
            console.print(cost_note)
        else:
            table = Table(show_header=False, border_style="dim", show_edge=True, show_lines=True)
            table.add_column("Property", style="cyan")
            table.add_column("Value", style="green")
            table.add_row("Min agents", str(partial_config.scaling.min_agents))
            table.add_row("Max agents", max_agents_display)

            content = Group(*content_items, table, Text(cost_note, style="red"))
            console.print(
                Panel(content, title="Review deployment", title_align="left", border_style="yellow")
            )

        if not auto_yes:
            console.require_interactive("--yes")
            if not typer.confirm("\nDo you want to proceed with deployment?", default=True):
                console.cancel()
                raise typer.Abort()

        # Deploy method posts the deployment config to the API
        # and polls the deployment status until it's ready
        await _deploy(partial_config, org, auto_yes)

    return deploy
