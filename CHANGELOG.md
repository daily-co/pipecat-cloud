# Pipecat Cloud Changelog

All notable changes to **Pipecat Cloud** will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.0.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

<!-- towncrier release notes start -->

## [1.8.0] - 2026-12-09

### Added

- New `pipecat cloud telephony numbers` commands manage your organization's phone numbers: `list` shows each number and the agent or webhook its calls reach, `bind` connects a number to an agent and `unbind` disconnects it, and `search`, `buy` and `release` find, buy and release numbers. Releasing a number also removes its binding. `buy` and `release` ask for confirmation, and so do `bind` and `unbind` before they replace or remove a custom webhook URL or PIN dial-in configuration. `--force` skips the question.
  (PR [#236](https://github.com/daily-co/pipecat-cloud/pull/236))

- Every session argument type (`SessionArguments` and its `*SessionArguments` subclasses) has a keyword-only `agent_config` field: the agent configuration for the session as text, exactly as Pipecat Cloud delivered it, or `None` when the session has none. A bot reads it as `runner_args.agent_config`; pipecatcloud does not parse it.
  (PR [#238](https://github.com/daily-co/pipecat-cloud/pull/238))

### Changed

- ⚠️ `pipecat cloud auth whoami` no longer prints the organization's Daily API key. It shows the Daily domain instead, and prints the key only with `--show-daily-key`. Without the flag, `--output json` reports `dailyApiKey.apiKey` as `null`, and a new `dailyDomain` field carries the domain.
  (PR [#241](https://github.com/daily-co/pipecat-cloud/pull/241))

### Fixed

- `pipecat cloud project sessions --help` now says that the list shows the most recent sessions, including ended ones, and that `--id` shows one session's details. It described the list as active sessions only and `--id` as a filter.
  (PR [#240](https://github.com/daily-co/pipecat-cloud/pull/240))

## [1.7.0] - 2026-12-03

### Added

- `pcc-deploy.toml` accepts `whatsapp_auth` (`"none"` or `"token"`). With `"token"`, the agent's WhatsApp webhook requires your organization's public API key. The CLI warns when the API doesn't confirm the setting.
  (PR [#232](https://github.com/daily-co/pipecat-cloud/pull/232))

- Redeploying an agent that has `whatsapp_auth` or `websocket_auth` set to `"token"` from a `pcc-deploy.toml` without that key resets it to `"none"`, as before. The CLI now warns about this before you confirm the deploy.
  (PR [#232](https://github.com/daily-co/pipecat-cloud/pull/232))

- After a successful deploy, `pipecat cloud deploy` prints a link to the agent's Sandbox page in the dashboard, so you can talk to your agent in the browser right away. With `--json`, the result includes a `sandboxUrl` field (`null` if the deployment isn't ready).
  (PR [#233](https://github.com/daily-co/pipecat-cloud/pull/233))

### Changed

- The deploy success panel no longer suggests `pipecat cloud project start`, which starts a session with no client attached. It now points to the Sandbox. The public API key note appears only when your organization has no public key (it used to depend on a default key in your local config), and it now appears above the Sandbox link.
  (PR [#233](https://github.com/daily-co/pipecat-cloud/pull/233))

## [1.6.1] - 2026-11-17

### Changed

- `pipecat cloud deploy`, `docker build-push` and the `agent` commands that read `pcc-deploy.toml` now fail with an error when it is not valid TOML or not UTF-8. Before, they ignored the file and ran on defaults.
  (PR [#229](https://github.com/daily-co/pipecat-cloud/pull/229))

### Fixed

- `pipecat cloud` no longer crashes with `UnicodeEncodeError` when stdout's encoding is cp1252, as with piped or redirected output and Git Bash on Windows. Characters the output cannot show print as `?`, and the ᓚᘏᗢ mascot is left out.
  (PR [#229](https://github.com/daily-co/pipecat-cloud/pull/229))

- On Windows, `pcc-deploy.toml`, `.dockerignore`, `pipecat cloud secrets set --file` files and the credentials file are read as UTF-8 instead of the system code page, and `pipecat cloud docker` decodes Docker's output as UTF-8.
  (PR [#229](https://github.com/daily-co/pipecat-cloud/pull/229))

- `pipecat cloud deploy` cloud builds work on Windows. Files in subfolders were packed with backslash names, and a `--dockerfile` path in a subfolder was sent with backslashes, so the build could not find them.
  (PR [#229](https://github.com/daily-co/pipecat-cloud/pull/229))

## [1.6.0] - 2026-11-12

### Added

- `project` is the command group for everything you deploy and run. A project
  is an agent with environments; each environment is an agent of its own, and
  `--env` addresses one through its project.

  ```
  pipecat cloud project list
  pipecat cloud project status my-bot --env staging
  pipecat cloud project logs my-bot --env pr-7
  ```

  Every command that took an agent name takes `--env` as well: `status`,
  `logs`, `sessions`, `deployments`, `delete`, `start`, `stop`, `link`,
  `unlink` and `deploy`. A positional agent name still works, so
  `project status my-bot-pr-7` resolves the same preview.

- `project env` manages a project's environments.

  - `project env add <project> <name> --agent <agent>` links an existing agent
    as an environment. `project env remove` unlinks it, leaving it running as
    a project of its own. `project env list` lists them: `production`, which
    is the project's own agent, then the named environments and then the PR
    previews.
  - `--env production` is the project itself, which is the environment it
    doubles as, so it means the same as naming the project with no `--env`.
    `env promote` and `env remove` name an environment to act on, so they
    refuse `production` and say why.
  - `project env promote <project> <name>` deploys an environment's running
    build, or the image it was deployed from, onto the project. Code only: the
    project keeps its own secrets, scaling and profile. It confirms first, and
    `--force` skips the prompt.

- `project previews enable <project> --secret-set <set>` turns PR previews on,
  with `--bot-pull-requests` to include pull requests opened by bots.
  `project previews disable` turns them off and deletes the previews it has.
  `project previews status` shows the setting and the open previews.

- `project watch-paths set <project> <pattern>...` sets the glob patterns a
  change has to match to deploy, `clear` removes them, and `show` prints them. They are a
  project setting: its environments and previews follow the same list.

- `project list --all` includes environments and PR previews. Without it the
  listing is projects only, as the dashboard shows them. Both carry columns for
  a project's environment count and preview setting, and `--all` names each
  environment's project.

- `deploy`, when it runs a cloud build, and `docker build-push` warn when the
  Dockerfile builds `FROM dailyco/pipecat-base:latest`, or from
  `dailyco/pipecat-base` with no tag. That tag names no Python, runs Python
  3.12, and stops building on 2027-04-05. The warning names the line, and the
  tag that keeps the same Python: `dailyco/pipecat-base:latest-py3.12`.

### Changed

- `agent` is **deprecated**. It is the same group under its old name: every
  command goes on working and `agent list` goes on listing every agent, with a
  notice on stderr pointing at `project`. Use `project`, and `--env` to address
  an environment.
- `status` reports the project and environment of an agent that is one, its
  watch paths, and, for a project, whether PR previews are on and whether bot
  pull requests get them. For a PR preview it names the pull request.

### Removed

- `agent scale` is gone. It was never implemented: it printed "Not implemented"
  and exited. Set an agent's instance counts with `pipecat cloud deploy
  --min-agents/--max-agents`, or the `[scaling]` section of `pcc-deploy.toml`.

### Fixed

- A command no longer reports an operation as done when the CLI never managed
  to make the request. A mistake inside the client, such as a call made with a
  name the API method does not take, was handed back as an empty result, and
  every command reads an empty error as success: a build promotion printed
  "Promoted build ..." having sent no request at all. Such a failure now ends
  the command with a non-zero exit code.
- A command that cannot reach the API, or cannot read its answer, now says so
  and exits 1. A dropped connection, a host that does not resolve, a request
  that timed out and an answer that stops part way through were all read as an
  empty answer, which most commands reported as success. `secrets set`
  already said so, and still says whether a write it got no answer for may have
  been stored. `deploy` and `github connect` still treat it as a blip while
  they are waiting, and keep polling.

## [1.5.0] - 2026-11-05

### Added

- `secrets keys --region <region>` shows your organization's secret keys in a
  region: each key's fingerprint, state, created and retired times, and how
  many secrets it holds, as text or with `--output json`. The fingerprint is
  the one a security notice names and, in a self-hosted region, the one your
  cluster shows for the key. It never shows key material. Against a server
  that does not offer this yet, it says so and exits 1.

### Changed

- `secrets set` with several values now writes them in one request, which the
  server applies whole or not at all, so a large set takes one write in place
  of one per key. Against a server that does not take this yet, including one
  part way through an update, it writes one key at a time as before, and still
  says how far it got if one fails.
- `secrets set`, `secrets unset` and `secrets image-pull-secret` now wait and
  retry when the API answers a write with a 503 and a `Retry-After` of up to
  30 seconds, as a region can on its first secrets write. They retry up to 3 times, say they
  are waiting, and fail as before if the 503 persists. Other errors, and a 503
  without a usable `Retry-After`, are not retried. A `Retry-After` above 30
  seconds is not waited out; the error says how long the region asked for.
  A write that ends in a 503 may still have reached the region, unless the
  error says nothing was stored. Running the same command again settles it.

### Fixed

- `--region` is now checked against the regions of the organization given
  with `--organization`, not only the organization in your config file. This
  affects `secrets set`, `secrets list`, `secrets image-pull-secret`,
  `secrets reference`, `agent list` and `deploy`. A region that belongs only
  to the other organization, such as a self-hosted region, was refused as
  invalid.
- `secrets set` no longer reports success when a write gets no answer from the
  server, as when the connection drops. It says so and exits 1.

### Security

- Logs no longer contain secret values or other request data. With debug
  logging on (`PIPECAT_CLI_LOG_LEVEL=DEBUG` for the CLI, `PCC_LOG_LEVEL=DEBUG`
  for the Python package), `secrets set` wrote the values it was given to
  stderr, and every API request wrote its body and query there, including
  image pull credentials and session data. Requests now log their method,
  path and how much they carry. Tokens were not in these lines. If you ran
  with debug logging on and the output was kept, for example in CI logs,
  change the values it contains.
- An unexpected error in the CLI could print its local variables in the
  traceback, including secret values and your token. Tracebacks now show code
  only. To see them as before, set `TYPER_STANDARD_TRACEBACK` to an empty value.
- A failed build context upload now logs its status and S3 error code, not
  S3's error document, which can repeat signed upload details. This line is
  logged at the default level.
- `secrets set` no longer shows the first characters of each value when it asks
  you to confirm. It shows a fixed mask, the same for any value. Without
  `--skip` and without a terminal, as in CI, it printed those characters and
  then failed; it now fails first. If such output was kept, change the values
  it contains.
- The locked versions of `virtualenv`, `packaging`, `distlib`, `Pillow` and
  `setuptools` are upgraded for security fixes. These are the versions in
  `uv.lock`, used to develop and test this package. What it requires when you
  install it has not changed, so upgrade your own environment if it holds an
  older one.

## [1.4.0] - 2026-10-22

### Added

- `pipecat cloud github connect --existing` links a GitHub App installation
  that is already on GitHub to your Pipecat Cloud organization. Use it for
  an installation you installed or had an owner approve, while still a
  member of the GitHub organization it is on, or one on your personal
  account or a GitHub organization you own. That covers an install request
  an owner approved and an install made from GitHub, neither of which linked
  before. You authorize the App on GitHub, then confirm the installation to
  link on the Pipecat Cloud dashboard, and the CLI waits up to 14 minutes
  for it. `github status` and the `github connect` timeout message point to
  it.

### Changed

- Connecting an organization to GitHub now finishes on the Pipecat Cloud
  dashboard, where you may need to sign in as the same Pipecat Cloud user the
  CLI is logged in as. GitHub also asks you to authorize the App after you
  install it. This happens on the server side, so it applies to every CLI
  version. `pipecat cloud github connect` now says so, also with `--json`
  (on stderr), and waits up to 26 minutes for the connection instead of 15,
  to cover both steps. Older versions stop waiting after 15 minutes; the
  connection still completes, and `pipecat cloud github status` shows it.
- `pipecat cloud github connect` stops waiting as soon as Pipecat Cloud
  refuses the CLI's sign-in or its access to the organization, instead of
  waiting until it times out.
- The `aiohttp` minimum version is now `3.14.4`, the first release with fixes
  for several security advisories. The SDK makes its API requests with
  `aiohttp`, and `pipecat cloud auth login` uses it for the local server that
  receives the sign-in callback.

### Removed

- The `login_path` and `login_status_path` settings and their
  `PIPECAT_LOGIN_PATH` and `PIPECAT_LOGIN_STATUS_PATH` overrides. They
  pointed at the device-code sign-in that 0.4.1 replaced with OAuth and
  PKCE, and nothing has read them since, so setting them had no effect.
  Removing them is not a breaking change: the only difference is that they
  no longer appear in `--show-cli-config` output. Pipecat Cloud is retiring
  that sign-in, so a CLI older than 0.4.1 has to be upgraded to log in.
  `pipecat cloud auth login` is unchanged.

### Fixed

- `pipecat cloud github connect` says it could not reach Pipecat Cloud when
  no usable response comes back, such as on a dropped connection, instead
  of saying the API returned no URL.

## [1.3.0] - 2026-10-01

### Added

- `pipecat cloud agent sessions` now shows how each session ended. The
  Status column distinguishes sessions where the caller hung up while
  waiting for agent capacity ("Ended before agent start") and activation
  timeouts ("Timeout") from completed sessions. Previously both rendered
  as "Complete". The session detail view lists the session's lifecycle
  events, and a new `--end-state` option filters the list (e.g.
  `--end-state ended_before_agent_start`).
- `pipecat cloud organizations registry-keys list` has a Region column,
  naming the self-hosted region whose cluster holds a key. Those keys are
  managed by the region: its renewal rotates them and deleting the region
  revokes them, so an active one cannot be revoked on its own while the
  region exists. Expired ones, which each renewal leaves behind, can be.
- `pipecatcloud.agent.MOQSessionArguments`, the session arguments of a Media
  over QUIC (MoQ) session. Pipecat Cloud does not start MoQ sessions yet; the
  type ships ahead of that so agent images can be built against it. It
  subclasses pipecat-ai's `MOQRunnerArguments`,
  so a bot passes it to `create_transport` like any other session type, and
  the transport dials the relay at `relay_url`:

  ```python
  from pipecat.runner.utils import create_transport
  from pipecat.transports.moq.transport import MOQParams

  transport = await create_transport(
      runner_args,
      {"moq": lambda: MOQParams(audio_in_enabled=True, audio_out_enabled=True)},
  )
  ```

  `relay_url` carries the session's token, so it is left out of the
  arguments' `repr()`; keep it out of your own log lines too.

  It needs pipecat-ai 1.12.0 or newer, with the `moq` extra for the
  transport (`pip install "pipecat-ai[moq]>=1.12.0"`). With an older
  pipecat-ai the rest of `pipecatcloud.agent` imports as before and
  `MOQSessionArguments` is not defined, so check for it with
  `try: from pipecatcloud.agent import MOQSessionArguments` and
  `except ImportError`. It is also available as
  `pipecatcloud.MOQSessionArguments`, but not through
  `from pipecatcloud import *`, which keeps working on older pipecat-ai.

### Changed

- `pipecat cloud regions register` now gives `pce-acme-us-east` as its example
  region key, and its help says the key is a lowercase DNS label starting with
  `pce-`. The rule is Pipecat Cloud's and applies to every CLI version:
  self-hosted region keys must start with `pce-` (for Pipecat Enterprise),
  which keeps them apart from Daily-hosted regions, so `pce-us-east` can be
  yours while `us-east` stays a Daily-hosted region. Keys are unique within
  your organization rather than across Pipecat Cloud. A key without the prefix
  is refused with Pipecat Cloud's error, which the command prints before
  exiting 1.
- `pipecat cloud organizations registry-keys list` hides revoked and expired
  keys by default. They build up over time (each renewal of a region leaves
  its previous key behind), so pass `--all` to include them. The same filter
  applies to `--output json`, so a script looking up a revoked key by id needs
  `--all`; the JSON adds a `hidden` count, so a script can tell an
  organization with no keys from one whose keys are all revoked or expired.
- The yes/no Revoked column of `registry-keys list` is now a Status column
  (`active`, `expired` or `revoked`) in the same position, and Region is
  appended after it, so column positions are unchanged. The values in that
  column are not: a script comparing it to `yes` or `no` now matches nothing.
  Plain output carries no note about hidden keys, so pass `--all` if a script
  needs the full set.
- `pipecat cloud organizations registry-keys mint` prints a login command that
  names the registry of the environment you minted against, rather than always
  production's, and passes the key to `helm` on stdin:
  `printf '%s' '<key>' | helm registry login <registry> -u pcc --password-stdin`.
  The key no longer appears as a `-p` argument, where other users on the
  machine could read it from the process list. The command needs a POSIX
  shell. `--output json` adds a `registryHost` field; `helmLoginCommand` is
  now a shell pipeline, so scripts that run it without a shell should build
  the login from `key`, `registryHost` and `username` instead.
- The API no longer mints a registry key when a region is registered, so
  `pipecat cloud regions register --output json` no longer includes a
  `registry_key`, with this or any earlier CLI version. Mint a workstation key
  with `pipecat cloud organizations registry-keys mint`.
- `pipecat cloud spend-limit` now names the organization the numbers belong
  to. `show`, `set` and `clear` render an Organization row above the limit,
  the confirmation prompts on `set` name the org, and `--output json` adds an
  `organization` key to the payload (the API response does not carry one). A
  server-supplied `organization` field, should one appear, is left as-is.
  The empty payload is unchanged: when the organization has no spend-limit
  record, `show --output json` still emits `{}`, so consumers testing the
  result for emptiness keep working.

## [1.2.0] - 2026-08-27

### Added

- **GitHub integration**, at parity with the dashboard. Connect an
  organization with `pipecat cloud github connect`: it opens the GitHub App
  install page and waits while the install completes, so there is nothing to
  copy back into the terminal. `github status` reports the connected account
  and whether the App is suspended, `github disconnect` removes the
  installation and every repository link under it, and `github repos` /
  `github branches <owner/repo>` list what the App can see (`--query` runs the
  server-side branch search for repositories with more branches than the list
  returns).

- Agents can be built from a repository instead of an image. `pipecat cloud
  deploy --repo owner/repo --branch main` creates a GitHub-sourced agent,
  skipping the image build and push entirely, and follows the first deploy
  through its build; a `[git]` section in `pcc-deploy.toml` (`repo`, `branch`,
  `dockerfile_path`, `subdirectory`) does the same, with flags taking
  precedence. An existing agent's repository is changed with `pipecat cloud
  agent link <name> --repo owner/repo --branch main` (also `--dockerfile-path`,
  `--subdirectory` and `--no-auto-deploy`), and removed with `agent unlink`.
  Linking never changes what is running.

- `pipecat cloud agent deploy <name> --github` builds and deploys the linked
  branch's current HEAD without waiting for a push, printing the deploy intent
  and commit. `--wait` follows the deploy and reports one of four outcomes: it
  succeeded, it failed, a newer push superseded it (naming the newer commit),
  or it was still building when the wait ran out. Only an observed failure and
  a deploy that was never visible at all exit non-zero, so a green `--wait`
  means the deploy was observed and did not fail, never merely that the wait
  finished. In `--output json` the outcome is reported as `waitOutcome`.

- `pipecat cloud agent list` gains a GitHub column, and `agent status` reports
  the linked repository and branch, the Dockerfile path, whether pushes
  auto-deploy, the commit actually running, and the latest deploy attempt with
  its failure reason. A running commit that did not come from the current link
  (a freshly linked agent, or one whose repository or branch was re-pointed)
  says so and names where it did come from. `pipecat cloud build status` and
  `build list` show the repository, ref and commit a build came from.

- Architecture selection on deploy: `pipecat cloud deploy --architecture
  {amd64,arm64}` or an `architecture` key in `pcc-deploy.toml` (the flag
  wins). Omitted, the region's default applies — set it when your image is
  built for one architecture, so it schedules on matching nodes instead of
  failing at startup. The choice is validated against the target region's
  supported architectures before anything uploads, when the API advertises
  them. `pipecat cloud regions list` shows each region's supported and
  default architectures (Daily-hosted regions are arm64-only today), and
  `pipecat cloud agent status` shows the deployment's architecture.

- Region lifecycle commands for **self-hosted regions**. `pipecat cloud
  regions register <key>` registers or updates a region (an omit-preserves
  upsert: options you leave out keep their stored values), with a one-question
  display-name prompt so region pickers show a friendly name instead of the
  uppercased key. `regions show <key>` prints the full record, including the
  enrollment status and intermediate certificate expiry. `regions delete
  <key>` revokes a region, surfacing the server's refusal while live sessions
  or deployed services exist; that guard has no bypass, so delete the region's
  agents first, and `--yes` only skips the confirmation prompt.
  `regions enroll-token <key>` mints the one-time enrollment token and
  prints the ready-to-paste `kubectl create secret` command.

- New `pipecat cloud organizations registry-keys` command group for the
  pull-only registry credentials that fetch the region package chart:
  `mint` (the key is shown exactly once, with the matching
  `helm registry login` command), `list` (lifecycle metadata only, never key
  material), and `revoke`. With these plus `regions register` and
  `regions enroll-token`, a self-hosted region's control-plane setup needs no
  raw API calls.

- Explicit agent sizing for **enterprise (self-hosted) regions**. Deploys can
  now state resources directly instead of selecting an agent profile:
  `pipecat cloud deploy --resources cpu=2,memory=4Gi`, or a `[resources]`
  section in `pcc-deploy.toml` with `cpu` and `memory` keys. Explicit
  resources and `--profile` are mutually exclusive, and the API accepts
  explicit resources only for agents in self-hosted regions.

- `pipecat cloud agent status` now shows the agent's resolved resources
  (cpu/memory) from the deployment. For agents deployed with explicit
  resources rather than a profile, this is the sizing surface.

- New `pipecat cloud agent profiles` command group. `list` shows the platform
  catalog plus any profiles your organization has defined; `create`, `update`,
  `disable`, and `enable` manage organization-defined profiles for self-hosted
  regions. Profile edits apply to future deploys only: running agents keep the
  resources their deployment captured. Disabling is reversible: a disabled
  profile can't be selected for new deploys until re-enabled.

- New `pipecat cloud secrets reference <name> --region <region>` command for
  **self-hosted regions**. It registers an existing Kubernetes Secret from your
  workloads namespace as a secret set, so agents can use it by set name exactly
  as they use managed sets, and the Kubernetes Secret's name becomes the secret
  set name. The secret stays in your cluster: Pipecat Cloud records only its
  name, region, and readiness, never its values or keys, and you keep managing
  its contents with your own tooling such as `kubectl`. `--region` is required
  and must name a self-hosted region; cloud regions are rejected.

### Fixed

- `pipecat cloud deploy` no longer rejects a referenced secret set as "not
  found". The existence check read the set's array of key names and tested it
  for truthiness, but referenced sets carry no key names by design (Daily
  stores name, region and readiness, never the contents), so every healthy
  referenced set failed the check and no self-hosted deploy could use one. The
  check now fetches the set itself; readiness is still enforced server-side.

- `pipecat cloud secrets set` no longer treats an existing referenced secret
  set as nonexistent. It had the same key-names misread as the deploy guard,
  so it announced "Creating secret set" and then failed on the server's
  name-uniqueness check. It now refuses before asking for confirmation,
  pointing at the cluster as the place a referenced set's contents are
  managed.

- `pipecat cloud agent status` plain output (`--output plain`, or any piped
  invocation) now includes the Architecture and Resources rows. Both were
  rendered only in the rich table, so scripted output silently omitted the
  deployment's architecture and, for agents sized with explicit resources,
  their only visible sizing.

## [1.1.0] - 2026-08-05

### Added

- New global `--output {rich,plain,json}` option for every `pipecat cloud`
  command, also settable via the `PIPECAT_OUTPUT` environment variable or the
  `output` config key. Note the option is placed before the subcommand
  (`pipecat cloud --output json agent list`); in CI, setting `PIPECAT_OUTPUT`
  once avoids ordering concerns. `rich` is the interactive default; `plain` is
  line-oriented with no boxes and no truncation; `json` emits one
  machine-readable JSON object on stdout with all human output on stderr.
  When stdout is not a terminal the CLI now defaults to `plain`.

- Progress is now visible when output is piped or redirected. Long-running
  operations (deploy rollout polling, cloud builds) print each status
  transition as a timestamped line instead of rendering nothing outside a
  terminal. Cloud-build polling additionally reports build status changes.

- Listings (`agent list`, `agent sessions`, `agent deployments`,
  `secrets list`, `organizations list`, `organizations keys list`, `build
  list`, `regions list`, and friends) render as tab-separated rows with
  full, untruncated values in `plain` mode. Piped output previously fell
  back to an 80-column table that silently ellipsized IDs.

- `agent status` and `agent deployments` now show `Build: <build id>` for
  cloud-built deployments instead of `Image: N/A`. Cloud builds produce an
  image managed by Pipecat Cloud, so the build ID is the reference to use
  when checking which artifact a deployment is running.

### Changed

- **The CLI now exits non-zero on failure.** Previously every error path
  exited `0` — including failed deploys and running commands while logged
  out — so CI pipelines could not detect failures. Errors and user
  cancellations exit `1`; usage errors and refused non-interactive prompts
  exit `2`. Pipelines that depended on the old always-zero behavior will
  now correctly fail.

- Commands that would show a confirmation prompt now fail fast with exit
  code `2` when stdin is not a terminal, pointing at the bypass flag
  (`--yes`/`--force`/`--skip`), instead of hanging or misbehaving in CI.

- `organizations list` and `organizations keys create` label their
  organization columns **Organization Name** (the display name) and
  **Organization ID** (the identifier `--organization` takes), matching
  the dashboard. The values are unchanged, as is `--output json`, which
  emits the server's own field names. Scripts scraping the previous
  `Organization` / `Name` headers out of table output need updating. In
  `organizations list`, the active-organization marker moved to its own
  `Active` column, so the ID column holds nothing but the identifier.

- CLI messages call an organization an "organization" rather than a
  "namespace". The Kubernetes namespace an organization maps to is an
  implementation detail, so messages about missing agents, secret sets,
  or accounts now name the organization. `organizations select` reports
  an unmatched `--organization` value as an unknown organization ID and
  points at `organizations list`.

### Deprecated

- `spend-limit show --json` still works but is now an alias for the global
  `--output json` mode.

### Fixed

- `organizations keys create` no longer reports a new key as "Using as
  default in local config" when it was not stored as the default. The
  panel carries that note only when the key actually became the default.

## [1.0.1] - 2026-07-13

### Fixed

- `pipecat cloud deploy` now verifies the image pull secret passed via
  `--credentials` by looking it up in the secrets list, matching on both name
  and type. Previously the check misread an API error response as "secret
  exists", and a regular secret set with the same name also passed. A deploy
  referencing a missing image pull secret now aborts with a clear error
  instead of proceeding.

- Documentation links in CLI output now point to `docs.pipecat.ai` instead of
  the retired `docs.pipecat.daily.co` domain. API error panels link directly
  to the matching entry in the error codes reference, and the deploy and
  image pull secret prompts link to the image pull secrets guide.

## [1.0.0] - 2026-06-19

### Added

- New `pipecat cloud spend-limit` command group for managing the organization-level
  spend cap:
  - `pipecat cloud spend-limit show` prints the current limit, period spend, period
    boundaries, and blocked state. Pass `--json` for machine-readable output.
  - `pipecat cloud spend-limit set <amount>` sets a new limit. The amount is in
    dollars with at most two decimal places (e.g. `50` or `12.34`). The
    command prompts before setting the limit to `$0` or below current
    spend; pass `-y/--yes` to skip the prompt.
  - `pipecat cloud spend-limit clear` removes the limit, with the same confirmation
    behavior.

- Any CLI command that surfaces an HTTP 402 `SPEND_LIMIT_REACHED` error now
  renders a wrapped remediation message that explains how to unblock new
  sessions, instead of a generic API error panel.

### Changed

- **The agent `*SessionArguments` types are now thin subclasses of pipecat-ai's
  runner argument types** (`SessionArguments`, `PipecatSessionArguments`,
  `DailySessionArguments`, `WebSocketSessionArguments`, `SmallWebRTCSessionArguments`).
  Because each is a subclass of the matching `pipecat.runner.types.*RunnerArguments`,
  it interoperates with pipecat's runner machinery — `create_transport(args)` and
  `isinstance(args, DailyRunnerArguments)` both work — so a bot's `bot()` may type
  the argument as either the `*SessionArguments` type or the underlying
  `*RunnerArguments` type.

- **`pipecat-ai` is an optional dependency (`pipecatcloud[pipecat]`).** Only the
  agent session-argument types need it; the SDK (`Session`, the API client) and the
  CLI do not. The types are now lazily imported, so plain `import pipecatcloud`
  works without pipecat-ai installed. *Migration:* if you use the `*SessionArguments`
  types, install `uv add "pipecatcloud[pipecat]"` (or otherwise have pipecat-ai
  in your environment); accessing them without pipecat-ai raises a clear `ImportError`.
  This also removes the old standalone fallback `*RunnerArguments` definitions
  (deprecated since 0.2.1); `pipecatcloud.agent` now imports the real types from
  pipecat-ai.

### Fixed

- **`pipecatcloud` now exports `SmallWebRTCSessionArguments`** (the SmallWebRTC agent
  session type), not `SmallWebRTCRunnerArguments`. The `SmallWebRTCSessionArguments`
  dataclass existed but was unreachable from the top-level package, while a pipecat-ai
  runner base type was exported in its place — inconsistent with the other transports'
  `*SessionArguments` exports. `from pipecatcloud import SmallWebRTCRunnerArguments` no
  longer works (import it from `pipecat.runner.types` if you need the base type).

### Removed

- **The standalone CLI** (`pcc` / `pipecatcloud` console scripts and `python -m
  pipecatcloud`). Pipecat Cloud is no longer a directly-invocable CLI; its commands are
  exposed through the **Pipecat CLI** as `pipecat cloud ...` (the same commands that have
  been available there for some time). *Migration:* install the Pipecat CLI with
  `uv tool install pipecat-ai-cli` and replace `pcc <command>` with
  `pipecat cloud <command>` (e.g. `pcc auth login` → `pipecat cloud auth login`). The
  Python SDK (`pip install pipecatcloud`) is unchanged.

- **Legacy Krisp (the `--enable-krisp` flag and the `enable_krisp` config/API field).**
  The legacy Krisp model is no longer supported anywhere — use **Krisp VIVA**
  (`--krisp-viva-audio-filter`, or the `[krisp_viva]` section in `pcc-deploy.toml`).
  Removed the `--enable-krisp` CLI flag, the `enable_krisp` field on the deploy config,
  its `pcc-deploy.toml` key, and the `enableKrisp` API payload. A `pcc-deploy.toml` that
  still contains `enable_krisp` will now error with a message pointing to `[krisp_viva]` —
  remove it.

- **`pipecat cloud deploy --min-instances` / `--max-instances`** (deprecated
  since 0.4.x). Use `--min-agents` / `--max-agents`. The corresponding
  `min_instances` / `max_instances` fields were removed from `ScalingParams`.

- **Passing a Personal Access Token as a positional argument to `pipecat cloud auth use-pat`.**
  The command now always reads the token from a secure hidden prompt (tokens on the
  command line leak to shell history and process listings).

- **The deprecated `pipecat cloud organization keys delete` alias.** Use
  `pipecat cloud organization keys revoke`.

## [0.7.2] - 2026-05-29

### Fixed

- `pcc deploy` no longer crashes with `AttributeError: 'NoneType' object has
  no attribute 'get'` when a status poll hits a transient API error (e.g. a
  502 from a briefly-unavailable API pod). The poll loop now checks for the
  error before reading the status payload, and transient failures (5xx,
  network blips, a not-yet-visible service) are retried for up to 5
  consecutive attempts before giving up. A successful poll resets that
  budget, so an isolated blip no longer surfaces as a traceback or fails an
  otherwise-successful deploy. Non-transient errors (4xx, auth) still abort
  immediately.

## [0.7.1] - 2026-05-14

### Fixed

- The `pcc` CLI now imports cleanly under Python 3.14. Previously, two
  Typer command callbacks were defined with the names `list` and `set`,
  shadowing the builtins. Under PEP 649's lazy annotation evaluation in
  3.14, a separate command annotated `secrets: list[str]` then resolved
  `list` to the decorated `FunctionWithAio` object and failed with
  `TypeError: 'FunctionWithAio' object is not subscriptable` at import
  time, breaking every CLI entrypoint. The callbacks have been renamed
  (`create_set`, `list_sets`, `list_agents`, `list_organizations`); the
  user-facing command names (`pcc secrets set`, `pcc secrets list`,
  `pcc agent list`, `pcc organizations list`) are unchanged.

## [0.7.0] - 2026-05-07

### Added

- `pcc secrets list` now shows a `Status` column for each secret set
  (`ready`, `pending`, or `failed`). When a single set is requested
  (`pcc secrets list <name>`), the readiness status is shown in the panel
  title alongside the keys, and a follow-up message explains pending or
  failed states. Backed by a new `secrets_get` API client method that
  fetches a single secret set's full payload, including readiness fields.

### Changed

- `pcc agent status` and the `pcc deploy` polling output now show
  customer-friendly headlines for failed deployments when the API
  supplies them. An OOM-killed container reads "Out of memory" instead
  of "CrashLoopBackOff (OOMKilled, exit 137)"; an application crash
  reads "Application Error" with the captured traceback on the next
  line. Exit codes render as "exit code N" rather than "exit N" for
  clarity. Older API responses without the new field continue to render
  via the previous format.

## [0.6.0] - 2026-04-22

### Added

- `websocket_auth` config option in `pcc-deploy.toml` to control authentication
  mode for the generic WebSocket handler (`/ws/generic`). Valid values are
  `"none"` (no authentication required) and `"token"` (requires a session token
  obtained via `/start`). New services default to `"token"` if not specified.

- `--max-session-duration` flag on `pcc deploy` for configuring the
  per-service maximum session duration in seconds. Accepts values
  between 60 and 14400 (4 hours), defaulting to 7200 (2 hours) when
  unset. Also exposed in `pcc agent status` output and as
  `max_session_duration` in `pcc-deploy.toml`.

### Fixed

- `.dockerignore` patterns written with Docker's conventional trailing
  slash (e.g. `.venv/`, `node_modules/`) and leading `./` anchors
  (e.g. `./dist`) now match correctly in cloud builds. Previously the
  CLI compared patterns with `fnmatch`, which treats both forms as
  literal text, so these entries silently excluded nothing and large
  directories like `.venv/` could leak into the build context and
  trip the 500 MB limit.

## [0.5.0] - 2026-04-17

### Changed

- Minimum Python version bumped from 3.10 to 3.11, matching Pipecat 1.0's
  supported range (3.11-3.14). Users on Python 3.10 will continue to receive
  the previous release via pip/uv version resolution.

- The `pipecatcloud[pipecat]` optional dependency now requires `pipecat-ai>=1.0.0`
  (previously `>=0.0.79`).

- **`pcc deploy --force` now forces a new deployment** even if your
  configuration hasn't changed. Previously, `--force` only skipped the
  confirmation prompt. Use this when you want to pick up a new image
  behind the same tag (e.g. `:latest`) or restart your agent instances.
  `--yes` remains available for non-interactive/CI usage.

## [0.4.4] - 2026-04-10

### Added

- `pcc secrets image-pull-secret` now supports updating existing image pull
  secrets. Previously, updating required deleting and recreating the secret.
  The command prompts for confirmation before overwriting; use `--skip` to
  bypass the prompt in scripts.

### Changed

- `--show-cli-config` now redacts `token` and `refresh_token` values in output.
  A type prefix (e.g. `pcc_pat_****`) is shown for diagnostics. Users who need
  raw values can read the config file directly.

- `pcc auth use-pat` now reads the token from a secure hidden prompt instead of
  a positional argument. The positional form still works but emits a deprecation
  warning (tokens passed as arguments are visible in shell history and process
  listings).

- OAuth callback server now binds to `127.0.0.1` instead of `localhost` to
  prevent DNS rebinding attacks.

### Fixed

- `pcc auth logout` no longer claims "session revoked" when server-side
  revocation was not confirmed. It now accurately reports what succeeded.

- `pcc auth logout` no longer crashes if the credentials file is already absent.

- Fixed `organizations_current()` fallback returning the wrong data shape when
  no specific org is requested.

- OIDC discovery metadata is now validated before use: issuer must match
  expected value, endpoints must use HTTPS, and PKCE S256 support is verified
  when advertised.

- Credentials are now written atomically (write to temp file, fsync, rename)
  to prevent corruption from interrupted writes. File permissions are
  restrictive from creation.

## [0.4.3] - 2026-04-02

### Fixed

- Fixed CLI crash on Python 3.14 caused by deferred annotation evaluation
  (PEP 649). The `list[str]` type hint in the `secrets set` command failed
  when evaluated through the `synchronicity` wrapper, breaking all CLI
  commands on startup.

## [0.4.2] - 2026-04-02

### Added

- **Container health diagnostics in `agent status` and `deploy`**: When a
  deployment is failing, the CLI now shows the failure reason (e.g.,
  CrashLoopBackOff, OOMKilled, ImagePullBackOff), exit code, restart count,
  and the actual error output (e.g., Python tracebacks). This information
  appears under the revision line in both `pcc agent status` and during
  deploy monitoring.

### Changed

- All API requests now include a `User-Agent: PipecatCloudCLI/<version>` header,
  enabling server-side identification of CLI versions for debugging.

### Fixed

- **Default organization resolution for `PIPECAT_TOKEN` auth**: The CLI now
  automatically resolves the user's default organization from the API when
  a token is present but no org is configured locally. Previously,
  `PIPECAT_TOKEN` required the org to be in the config file or `PIPECAT_ORG`
  to be set as well.

## [0.4.1] - 2026-03-30

### Added

- **Personal Access Token (PAT) support**: Authenticate with the CLI using a
  PAT instead of interactive OAuth login. Set `PIPECAT_TOKEN=pcc_pat_...` as an
  environment variable, or run `pcc auth use-pat <token>` to store it to config.
  PATs work with all CLI commands and inherit the user's org memberships.

- `pcc auth use-pat` command: Validates a PAT against the API and stores it for
  persistent use without needing an environment variable.

- `pcc auth whoami` now shows the current auth method (PAT or OAuth).

### Changed

- **OAuth2 authentication**: `pcc auth login` now uses industry-standard
  OAuth2 Authorization Code + PKCE, replacing the custom device-code flow.
  Tokens auto-refresh transparently — no more "please run `pcc auth login`"
  interruptions.

- `pcc auth logout` now revokes tokens server-side. Previously, logout only
  deleted local credentials and the token remained valid until expiry.

- `pcc auth whoami` now displays the user's email address instead of the
  internal user ID.

### Fixed

- Credentials file with overly permissive permissions is now automatically
  repaired to 600 instead of issuing a suppressible warning. If repair fails,
  the CLI refuses to load the token.

## [0.4.0] - 2026-03-29

### Added

- **`--config-file` flag**: Specify an alternate deploy config file on any
  command that uses a config file (`deploy`, `agent sessions`, `agent start`,
  `agent stop`, `docker build-push`). Enables multi-environment workflows
  without renaming files or setting environment variables.

### Changed

- Renamed `--config` to `--show-cli-config` for clarity — it displays internal
  CLI state (credentials, active org), not deploy configuration.

### Removed

- Removed `--enable-managed-keys` CLI option from `deploy` command.

- Removed `enable_managed_keys` from `pcc-deploy.toml` configuration.

- Removed "Managed Keys" status display from `agent status` output.

### Fixed

- CLI no longer crashes on a malformed credentials file. It warns and allows
  `auth login` to run so the user can fix it.

## [0.3.1] - 2026-03-13

### Added

- Added `.github`, `.claude`, `pcc-deploy.toml`, `.ipynb_checkpoints`, and
  `.cache` to default cloud build context exclusions to reduce upload size and
  avoid including non-runtime files in container images.

### Changed

- Increased deploy polling timeout from 90 seconds to 10 minutes to support
  large deployments with big images, high replica counts, and cross-region pulls.

- Deploy polling now shows rich, multi-line status using API conditions and
  revision info instead of a static "Waiting for deployment to become ready..."
  message. The headline shows condition state (e.g. "Progressing · Available"),
  with per-revision detail lines showing phase, replica counts, and elapsed time
  for both current and previous deployments during rolling updates.

- Deploy timeout now differentiates exit behavior: services that are available
  and serving traffic show a soft warning instead of a hard error, with guidance
  to check status. Hard errors are reserved for services that are truly
  unavailable.

- `agent status` now shows per-revision details (phase, deployment ID, replica
  counts) in the health panel when the API provides revision info, replacing the
  binary "Health: Ready/Stopped" display.

## [0.3.0] - 2026-03-12

### Added

- **Cloud Builds**: Deploy agents without managing a container registry. Run
  `pcc deploy` without an `image` and the CLI will build your image in the cloud.
  - Deterministic content hashing for build caching (same files = skip rebuild)
  - `pcc deploy --build-id <id>` to reuse an existing build
  - `pcc deploy --yes` for non-interactive CI/CD usage
  - `[build]` section in `pcc-deploy.toml` for build configuration

- New `pcc build` command group for managing cloud builds:
  - `pcc build list` — list recent builds with status and region filtering
  - `pcc build status <id>` — get detailed status of a build
  - `pcc build logs <id>` — view build logs

### Changed

- The `image` field in `pcc deploy` is now optional when using cloud builds

- The CLI now uses `desiredDeploymentId` (with fallback to `activeDeploymentId`)
  and compares it against `reconciledDeploymentId` to determine deployment status.

### Fixed

- Fixed `deploy` command reporting success prematurely when updating an existing
  agent. The CLI now uses the new `reconciledDeploymentId` field from the API to
  verify the operator has actually processed the deployment before reporting
  readiness, preventing false "ready" status when the operator is slow to process
  the update.

## [0.2.20] - 2026-02-11

### Fixed

- Fixed `auth login --headless` to be fully non-interactive by using plain text
  output instead of Rich terminal widgets, enabling use in environments like
  Claude Code and CI/CD pipelines.

## [0.2.19] - 2026-01-27

### Added

- Added detailed session view with resource metrics. Use `pcc agent sessions <agent> --id <session-id>`
  to see CPU and memory usage with sparkline visualizations and percentile summaries.

## [0.2.18] - 2026-01-06

### Added

- Return the session ID when starting an agent session.

### Changed

- Improved `auth login` UX to display authentication code and URL before opening
  browser. Users now press Enter to open browser or 'q' to quit, ensuring the
  authentication code is visible before browser takes focus.

- Relaxed `synchronicity` version to ">=0.11,<1.0.0" for better compatibilty
  with other libraries.

## [0.2.17] - 2025-12-26

### Changed

- Improved the deployment readiness check to use the latest statuses available
  from the Pipecat Cloud backend.

## [0.2.16] - 2025-12-18

### Fixed

- Fixed an issue where deployments would appear to be ready right away. Now,
  the deployment readiness matches that of the service.

## [0.2.15] - 2025-12-09

### Changed

- Additional update for `auth login` authentication codes.

## [0.2.14] - 2025-12-09

### Added

- Added authentication code display during `auth login` for session
  verification.

## [0.2.13] - 2025-12-03

### Added

- Added `pcc organizations properties` commands for managing organization-level
  configuration:
  - `properties list` - Display current property values
  - `properties set <name> <value>` - Update a property value
  - `properties schema` - Show available properties with metadata and allowed
    values

- Added `pcc organizations default-region [region]` convenience command to get or
  set the organization's default region.

### Changed

- Region is now optional for `secrets set`, `secrets image-pull-secret`, and
  `deploy` commands. When `--region` is not specified, the API now uses the
  organization's configured default region instead of the CLI defaulting to
  `us-west`. The confirmation display shows the actual region that will be used
  (e.g., "us-west (organization default)").

- Removed deprecation warnings about region defaulting to `us-west`. The
  organization's default region is now the source of truth.

## [0.2.12] - 2025-11-26

### Added

- Added regional support for secrets and services/agents. Services and secrets
  must be in the same region. Available regions are fetched dynamically from
  the API and can be viewed with `pcc regions list`.

- Added `pcc regions list` command to display available regions with their
  display names (e.g., "US West (Oregon)", "Europe (Frankfurt)",
  "Asia Pacific (Mumbai)").

- Added `--region` / `-r` option to the `secrets set` command to specify the
  region when creating or updating secret sets.

- Added `--region` / `-r` filter option to the `secrets list` command to filter
  secret sets by region. The Region column is now displayed in the output
  table.

- Added `--region` / `-r` option to the `secrets image-pull-secret` command to
  specify the region for image pull secrets.

- Added `--region` / `-r` option to the `deploy` command to specify the region
  for service deployments. Region can also be configured via `pcc-deploy.toml`
  by adding the `region` attribute. The region is displayed in the deployment
  review panel.

- Added `--region` / `-r` filter option to the `agent list` command to filter
  agents by region. The Region column is now displayed in the output table.

- Added region validation that checks user-provided region codes against the
  live API region list, with helpful error messages showing available regions.

### Changed

- When the `--region` option is not specified for create/update operations
  (secrets, deployments), the CLI now defaults to `us-west` with a deprecation
  warning. Users are encouraged to explicitly specify the region as this
  default will be required in a future version.

- All error messages reference the Pipecat CLI (e.g. `pipecat cloud`) in place
  of `pipecatcloud` or `pcc`.

### Fixed

- Improved error handling when building a docker image on an x86 machine.

## [0.2.11] - 2025-11-12

### Added

- Added an option to retrieve logs by session ID using `--session-id` / `-s`
  with the `agent logs` command.

### Changed

- Bumped the `fastapi` dependency's upperbound to `<1.0.0`.

## [0.2.10] - 2025-10-25

### Removed

- The `init` command was removed. Use the `pipecat-ai-cli`'s `init` command to
  scaffold your project.

## [0.2.9] - 2025-10-24

### Added

- Added Krisp VIVA audio filtering support with the `--krisp-viva-audio-filter`
  option to the `deploy` command. Supports `tel` (telephone) and `pro` (professional)
  audio filter models. Can also be configured via `pcc-deploy.toml` by adding a
  `[krisp_viva]` section with `audio_filter = "tel"` or `audio_filter = "pro"`.

- `agent status` now displays the Krisp VIVA configuration state, showing whether
  it's enabled and which audio filter model is active.

## [0.2.8] - 2025-10-24

### Added

- Register pipecat cloud commands as `pipecat-cli` extensions.

## [0.2.7] - 2025-10-21

### Added

- Added a `stop` command to `pcc agent` that allows stopping an ongoing Pipecat
  Cloud session.

### Changed

- Fallback `RunnerArguments` now include a `body` field in the base class.

### Deprecated

- The `pcc init` command is now deprecated and will be removed in a future
  version. Use the [Pipecat CLI](https://github.com/pipecat-ai/pipecat-cli)
  instead.

## [0.2.6] - 2025-10-09

### Added

- Added an optional `--profile` option to the `deploy` command which selects between
  `agent-1x`, with 0.5 vCPUs / 1 GB RAM, and `agent-2x`, with 1 vCPU / 2 GB RAM. The
  default profile is `agent-1x`.

### Fixed

- Fixed an issue where the `agent status` CLI command would return incorrect
  values for Min and Max Agents.

## [0.2.5] - 2025-10-02

### Added

- Added a `body` parameter to the fallback type, `WebsocketRunnerArguments`.

- Added `SmallWebRTCSessionManager`, a Session Manager to simplify bot creation
  in Pipecat Cloud using `SmallWebRTCTransport`.
- Added a `SmallWebRTCSessionArguments` dataclass.

- `deploy` command now accepts a `--enable-managed-keys` flag which enables
  properly configured agents to use Daily's API keys for supported upstream
  services. This can also be enabled via `pcc-deploy.toml` by adding the
  `enable_managed_keys` attribute and a boolean value.

- `agent status` now reflects the state of the managed keys feature.

## [0.2.4] - 2025-08-26

### Added

- Added `docker build-push` command for building, tagging, and pushing Docker
  images. Automatically parses registry information from the `image` field in
  `pcc-deploy.toml` and supports both Docker Hub and custom registries. Includes
  real-time build output and helpful authentication error hints.

### Changed

- `pcc init` now points to https://github.com/pipecat-ai/pipecat-quickstart.

## [0.2.3] - 2025-08-19

### Fixed

- Fixed an issue where DailySessionArguments required positional args for
  `handle_sigint`, `handle_sigterm`, and `pipeline_idle_timeout_secs`.

## [0.2.2] - 2025-08-18

### Added

- Added `RunnerArguments` as a fallback type in the event that the Pipecat
  development runner is not imported.

### Changed

- Updated the `typer` dependency to support a range of versions in order to
  resolve conflicts with other packages. The new range supported is:
  `"typer>=0.15.3,<0.17.0"`.

- Relaxed the package requirements for `python-dotenv` and `uvicorn` to make it
  easier to work with Pipecat Cloud. The new supported versions are:
  - `"python-dotenv>=1.0.1,<2.0.0"`
  - `"uvicorn>=0.32.0,<1.0.0"`

- Updated all types to inherit from `RunnerArguments` to align the types with
  the Pipecat development runner types. This adds types:
  - `handle_sigint`
  - `handle_sigterm`
  - `pipeline_idle_timeout_secs`

### Fixed

- Fixed `ZeroDivisionError` in `agent sessions` command when calculating
  metrics for agents with zero sessions.

- Fixed `UnboundLocalError` in `agent sessions` command where
  `metric_renderables` was referenced before assignment due to earlier logic
  failures.

- `agent sessions` command previously threw `AttributeError` when no agent name
  was provided via command line or `pcc-deploy.toml`, it now exits gracefully
  with a clear error message.

## [0.2.1] - 2025-08-02

### Added

- Added a `pipecatcloud[pipecat]` extra for installing `pipecat-ai` dependency.

### Changed

- Session argument types now inherit from pipecat-ai runner types when available.
  `DailySessionArguments` and `WebSocketSessionArguments` now inherit from
  `pipecat.runner.types` when `pipecat-ai>=0.0.77` is installed to provide
  compatibility with the pipecat-ai development runner.

- Add clarifying information to the `pcc secrets image-pull-secret` setup.

- Modified the `aiohttp` minimum version to `3.11.12` and expanded `fastapi` to
  `>=0.115.6,<0.117.0` in order to align with `pipecat-ai`.

### Deprecated

- When `pipecat-ai` is not installed, session arguments fall back to standalone
  implementations. This fallback behavior is deprecated and will be removed in
  a future version. Install with `pip install pipecatcloud[pipecat]` for the
  preferred implementation.

## [0.2.0] - 2025-07-09

### Changed

- `deploy` command now requires valid image pull credentials (`--credentials`). Most repositories and use-cases require authorized image pulls, so this change aims to guide correct usage.
  - Deploying without credentials can be achieved with the `--no-credentials` / `-nc` or `--force` flags.
  - It is always recommend to provide a an image pull secret as part of your deployment.

## [0.1.8] - 2025-07-09

### Changed

- `deploy` command now shows a warning when image pull credentials are not provided.

### Added

- Add py.typed marker for static type checking support.

## [0.1.7] - 2025-06-12

### Added

- `agent sessions` command lists session history and various statistics (avg. start times, cold starts etc.)

### Fixed

- Bumped `typer` dependency to `0.15` to fix errors when using `--help` flag.

## [0.1.6] - 2025-04-25

### Changed

- `min-instances` and `max-instances` has been changed to reflect API terminology changes.

## [0.1.5] - 2025-04-09

### Added

- `deploy` command now accepts a `--enable-krisp / -krisp` which enables Krisp integration for your pipeline.

### Changed

- `start` command now takes agent name from `pcc-deploy.toml` where applicable
- API error handling now checks `response.ok` and properly checks for error codes for all non-ok responses

### Fixed

- REST and cURL requests now render errors correctly

## [0.1.4] - 2025-03-28

### Changed

- `deploy` now shows a confirmation when `min-instances` is greater than 0 to assert usage will be billed.

### Fixed

- `auth login` now accepts a `--headless` / `-h` flag to skip automatic browser opening during authentication. This is particularly useful for:
  - Systems running in headless environments
  - WSL installations where browser context may not match the terminal
  - CI/CD pipelines
  - Users who prefer to manually copy and paste the authentication URL

## [0.1.3] - 2025-03-13

### Fixed

- `deploy` now correctly handles error states returned by the API

- `deploy` checks revision status vs. general service ready status (when updating)

### Added

- `agent logs` now accepts a `--deployment_id` / `-d` argument for filtering
  by specific deployment ID

- `agent start` now accepts `--daily-properties` / `-p` for customizing Daily
  room settings when used with `--use-daily`.

- Added `daily_room_properties` to `SessionParams` in SDK for configuring Daily
  rooms when creating sessions.

- Added an export for the `PipecatSessionArguments` class.

### Fixed

- Fix an issue where custom `data` resulted in an agent not starting.

- Fixed an issue where the link returned by `pcc agent start` was not clickable
  in IDEs.

## [0.1.2] - 2025-03-12

### Added

- `agent.py` data classes for use in base images, providing guidance on params.

### Fixed

- Lookup issue when passing an image pull secret to the `deploy` command.

### Changed

- Change the of deploy checks from 30 to 18, reducing the overall time for a
  deployment.

- Added a `--format / -f` option for `agent logs`. Options are `TEXT` and
  `JSON`.

- Improved error messaging for `ConfigError` to improve debugging.

## [0.1.0] - 2025-03-05

- `pipecatcloud.toml` moved to `$HOME/.config/pipecatcloud/pipecatcloud.toml`.

### Added

- `pcc auth whoami` now shows the namespace Daily API key for convenience.

## [0.0.11] - 2025-03-04

### Changed

- `session.py` now returns the response body from the `start()` method.

### Fixed

- Fixed an issue in `session.py` where a bot wouldn't start due to malformed
  `data`.

## [0.0.10] - 2025-03-04

### Added

- `init` convenience command will now populate the working directory with files
  from the starter project.

- `agent log` allows for optional severity level filtering.

### Changed

- `agent status` and `deploy` no longer show superfluous data.

- `session.py` now correctly handles errors when starting agents.

- `secrets set` no longer prompts twice for confirmation if the secret set does
  not exist.

### Removed

- `errors.py` removed as redundant (error message and code returned via API).

- `agent_utils.py` removed as redundant (error message and code returned via
  API).

## [0.0.9] - 2025-02-27

### Added

- `agent status [agent-name]` now shows deployment info and scaling
  configuration.

- `agent sessions [agent-name]` lists active session count for an agent (will
  list session details in future).

- `agent start [agent-name] -D` now shows the Daily room URL (and token) to
  join in the terminal output.

### Changed

- Changed CLI command from `pipecat` to `pipecatcloud` or `pcc`.

- `agent delete` prompts the user for confirmation first.

- `agent start` now checks the target deployment first to ensure it exists and
  is in a healthy state.

- Changed the information order of `agent status` so the health badge is
  clearly visible in terminal.

- `agent deploy` now defaults to "Y" for the confirmation prompts.

### Fixed

- Fixed lint error with payload data in `agent start`.

- Fixed a bug where `pcc-deploy.toml` files were required to be present.

- `deploy` command now correctly passes the secret set to the deployment from
  the `pcc-deploy.toml` file.
