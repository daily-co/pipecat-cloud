<h1><div align="center">
 <img alt="pipecat cloud" width="500px" height="auto" src="https://raw.githubusercontent.com/daily-co/pipecat-cloud/main/pipecat-cloud.png">
</div></h1>

[![Docs](https://img.shields.io/badge/documentation-blue)](https://docs.pipecat.ai/pipecat-cloud)
[![PyPI](https://img.shields.io/pypi/v/pipecatcloud)](https://pypi.org/project/pipecatcloud)

# Pipecat Cloud

Python module and CLI for interacting with [Pipecat Cloud](https://pipecat.daily.co).

### Requirements

- Python 3.11+
- Docker and a Docker repository (e.g. Docker Hub)
- Active [Pipecat Cloud](https://pipecat.daily.co)
  account

### Documentation

Documentation for Pipecat Cloud is available [here](https://docs.pipecat.ai/pipecat-cloud).

### Installation

The Pipecat Cloud CLI ships as part of the [Pipecat CLI](https://github.com/pipecat-ai/pipecat-cli) — its commands are available under `pipecat cloud`. Install the Pipecat CLI:

```shell
uv tool install pipecat-ai-cli
```

```shell
pipecat cloud --help
pipecat cloud auth login
```

! All CLI commands have a `--help` flag that will display the command usage and options.

To use Pipecat Cloud programmatically (without the CLI), install the package directly with `uv add pipecatcloud` and see [Usage in Python scripts](#usage-in-python-scripts).

## Usage

1. Sign up, or sign in to an existing account: `pipecat cloud auth signup` (the same command as `pipecat cloud auth login`). The browser page it opens offers both. From a coding agent or a script, add `--no-wait`; see [Signing in from a coding agent or a script](#signing-in-from-a-coding-agent-or-a-script).

2. Set up a new account's organization. At a terminal, `auth signup` asks for its ID and name right after you sign in. Elsewhere, run `pipecat cloud auth onboard --org-name <org-id>` after signing in (leave out `--org-name` to generate an ID); add `--trial-code <code>` to redeem a trial code in the same step. An account invited to an organization joins it instead.

3. Before starting sessions, add a card or redeem a trial code on the organization's billing page. Setting up the organization tells you whether it needs one and links to that page.

3. Generate secrets `pipecat cloud secrets set`

4. Build and deploy your agent `pipecat cloud deploy`

### Signing in from a coding agent or a script

`pipecat cloud auth login` waits up to 10 minutes for you to finish in the browser, which is longer than a coding agent or a script can hold a command open. `pipecat cloud auth login --no-wait` (or `auth signup --no-wait`) starts the same browser sign-in, prints its link, and returns at once. A background process finishes the sign-in when you do, and stores it as `auth login` would. Starting another login, using a Personal Access Token, or running `pipecat cloud auth logout` stops a login that is still waiting, whether or not you were signed in before.

Don't share the sign-in link. Whoever finishes signing in with it signs this computer in to their account. When the sign-in finishes, the browser page names the organization this computer is now signed in to.

`pipecat cloud auth status` then says what is left:

- whether a login is still starting, waiting (with its link), succeeded, failed (and why) or expired;
- whether you are signed in, and whether with a browser sign-in or a Personal Access Token. A token in `PIPECAT_TOKEN` is used ahead of a stored sign-in, and the status says when one is set;
- your organization, or that the account has none yet;
- whether billing is set up (a card on file or an active trial), and the billing page's link;
- the command to run next, if any: another login, or `auth onboard` for an account with no organization.

With `--output json` before `auth`, both print one JSON object:

```shell
pipecat cloud --output json auth login --no-wait
pipecat cloud --output json auth status
```

`auth status` exits 0 for every state it can report, so read the answer from its output. It exits 1 only when it can't read the background login's state. `billing` is `null` when it could not be checked, which does not mean billing is missing.

### Seeing your secret keys

`pipecat cloud secrets keys --region <region>` shows your organization's secret keys in a region: each key's fingerprint, state, created and retired times, and how many secrets it holds. The fingerprint is the one a security notice names and, in a self-hosted region, the one your cluster shows for the key, so you can compare them. Add `--output json` before `secrets` for a single JSON document. Key material is never shown.

### Usage in Python scripts

If want to programmatically start an agent within a Python script, you can use the `pipecatcloud.session` module.

```python
from pipecatcloud.session import Session
from pipecatcloud.exception import AgentStartError
import asyncio

async def main():
    session = Session(
        agent_name="your-agent-name",
        api_key="pk_...",
    )

    try:
        await session.start()
    except AgentStartError as e:
        print(e)
    except Exception as e:
        raise (e)

if __name__ == "__main__":
    asyncio.run(main())
```

## Troubleshooting

### SSL certificate errors on macOS

If `pipecat cloud auth login` fails with an SSL certificate verification error, your Python
installation may not have access to the macOS system certificate store. This is
common with Python installed via pyenv, conda, or the python.org installer.

To diagnose:

```python
import ssl, sys, os
print(ssl.get_default_verify_paths())
print(os.path.realpath(sys.executable))
```

To fix, install `certifi` and point Python to its certificates:

```shell
pip install certifi
export SSL_CERT_FILE=$(python -c "import certifi; print(certifi.where())")
```

For the python.org installer, you can also run the bundled
`Install Certificates.command` script found in `/Applications/Python X.Y/`.

## 🛠️ Contributing

### Setup Steps

1. Clone the repository and navigate to it:

   ```bash
   git clone https://github.com/daily-co/pipecat-cloud.git
   cd pipecat-cloud
   ```

2. Install development and testing dependencies:

   ```bash
   uv sync --group dev
   ```

3. Install the git pre-commit hooks:

   ```bash
   uv run pre-commit install
   ```

### Running tests

To run all tests, from the root directory:

```bash
uv run pytest
```

Run a specific test suite:

```bash
uv run pytest tests/test_name.py
```
