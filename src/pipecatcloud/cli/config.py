#
# Copyright (c) 2025, Daily
#
# SPDX-License-Identifier: BSD 2-Clause License
#

import os
import stat
import sys
import tempfile
import time

import toml

from pipecatcloud.cli import PIPECAT_CREDENTIALS_PATH, PIPECAT_DEPLOY_CONFIG_PATH
from pipecatcloud.config import _SETTINGS, Config, _Setting
from pipecatcloud.exception import ConfigError

# ---- Constants

user_config_path: str = os.environ.get("PIPECAT_CONFIG_PATH") or os.path.expanduser(
    PIPECAT_CREDENTIALS_PATH
)
deploy_config_path: str = os.environ.get("PIPECAT_DEPLOY_CONFIG_PATH") or os.path.expanduser(
    PIPECAT_DEPLOY_CONFIG_PATH
)

# ---- Config TOML methods


def _read_user_config():
    config_data = {}
    config_problem = ""

    if os.path.exists(user_config_path):
        try:
            with open(user_config_path, encoding="utf-8") as f:
                config_data = toml.load(f)
        except toml.TomlDecodeError as exc:
            config_problem = f"Invalid TOML syntax in config file: {exc}"
        except PermissionError:
            config_problem = f"Permission denied when reading config file: {user_config_path}"
        except OSError as exc:
            config_problem = f"I/O error when reading config file: {exc}"
        except Exception as exc:
            config_problem = f"Error reading config file: {exc}"
        else:
            top_level_keys = {"token", "org", "refresh_token", "token_expires_at"}
            org_sections = {k: v for k, v in config_data.items() if k not in top_level_keys}

            if not all(isinstance(e, dict) for e in org_sections.values()):
                config_problem = "Pipecat Cloud config file is not valid TOML. Organization sections must be dictionaries. Please log out and log back in."

            # Repair credentials file if readable by group or others (Unix only).
            if os.name != "nt":
                file_mode = os.stat(user_config_path).st_mode
                if file_mode & (stat.S_IRWXG | stat.S_IRWXO):
                    try:
                        os.chmod(user_config_path, stat.S_IRUSR | stat.S_IWUSR)
                        print(
                            f"Warning: Credentials file '{user_config_path}' had overly "
                            f"permissive permissions ({stat.filemode(file_mode)}). "
                            f"Permissions have been repaired to 600.",
                            file=sys.stderr,
                        )
                    except OSError:
                        config_problem = (
                            f"Credentials file '{user_config_path}' has overly permissive "
                            f"permissions ({stat.filemode(file_mode)}) and could not be "
                            f"repaired. Your token may be compromised. Please run "
                            f"'chmod 600 {user_config_path}' or login again."
                        )
        if config_problem:
            raise ConfigError(f"{config_problem} Run `pipecat cloud auth login` to fix.")

    return config_data


user_config = _read_user_config()


def reload_user_config() -> None:
    """Read the credentials file again, for a command that ran long enough for
    another to change it (a browser sign-in waits up to ten minutes)."""
    global user_config
    user_config = _read_user_config()


# On Windows a file can't be replaced while another process has it open, and every
# CLI command reads the credentials file as it starts. Such a read takes moments.
REPLACE_ATTEMPTS = 20
REPLACE_RETRY_SECONDS = 0.05


def _replace(src: str, dst: str) -> None:
    for attempt in range(REPLACE_ATTEMPTS):
        try:
            os.replace(src, dst)
            return
        except PermissionError:
            if sys.platform != "win32" or attempt == REPLACE_ATTEMPTS - 1:
                raise
            time.sleep(REPLACE_RETRY_SECONDS)


def write_private_file(path: str, text: str) -> None:
    """Write a file only its owner can read, atomically: the credentials file,
    and the background login's state beside it."""
    dir_path = os.path.dirname(path)
    os.makedirs(dir_path, mode=0o700, exist_ok=True)

    # Atomic write: serialize to a temp file in the same directory, fsync,
    # then rename into place.  This prevents a crash mid-write from leaving
    # a truncated or empty credentials file (RFC 6749 §10.3).
    fd = None
    tmp_path = None
    try:
        fd, tmp_path = tempfile.mkstemp(dir=dir_path, prefix=".pipecatcloud_", suffix=".tmp")
        # mkstemp opens with 0o600 by default — restrictive from creation.
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            fd = None  # os.fdopen takes ownership of the fd
            f.write(text)
            f.flush()
            os.fsync(f.fileno())
        _replace(tmp_path, path)
        tmp_path = None  # rename succeeded, nothing to clean up
    finally:
        if fd is not None:
            os.close(fd)
        if tmp_path is not None:
            try:
                os.unlink(tmp_path)
            except OSError:
                pass


def _write_user_config(new_config):
    write_private_file(user_config_path, toml.dumps(new_config))


def remove_user_config():
    try:
        os.remove(user_config_path)
    except FileNotFoundError:
        pass


def update_user_config(
    token: str | None = None,
    active_org: str | None = None,
    additional_data: dict | None = None,
    refresh_token: str | None = None,
    token_expires_at: float | None = None,
    clear_active_org: bool = False,
    org_section: str | None = None,
    only_for_token: str | None = None,
    or_refresh_token: str | None = None,
) -> bool:
    """Write the given values to the credentials file, and say whether they were.

    `clear_active_org` removes the active organization, for a sign-in whose
    account has none yet: an organization left from an earlier sign-in may
    belong to another account. Each organization's own section stays.

    `org_section` names the organization whose section takes `additional_data`
    when no `active_org` is given, leaving the active organization as it is.

    `only_for_token` writes nothing, and returns False, unless the file's token is
    that one: what goes beside a sign-in belongs to its account, and the file may
    hold another sign-in by now. It is checked in the same read of the file that
    the write starts from. `or_refresh_token` also accepts the file holding that
    refresh token: the same sign-in, its token refreshed since. Every sign-in
    stored replaces the refresh token, so another account's never holds it.
    """
    global user_config

    # Load the existing toml (if it exists)
    existing_config = _read_user_config()

    if only_for_token is not None and existing_config.get("token") != only_for_token:
        if not or_refresh_token or existing_config.get("refresh_token") != or_refresh_token:
            return False

    # Only update top level token if provided
    if token:
        existing_config["token"] = token

    if clear_active_org and not active_org:
        existing_config.pop("org", None)

    if refresh_token is not None:
        existing_config["refresh_token"] = refresh_token
    if token_expires_at is not None:
        existing_config["token_expires_at"] = token_expires_at

    if active_org:
        existing_config["org"] = active_org
        if active_org not in existing_config:
            existing_config[active_org] = {}
        if additional_data:
            existing_config[active_org].update(additional_data)
    elif org_section and additional_data:
        existing_config.setdefault(org_section, {}).update(additional_data)
    elif additional_data:
        raise ValueError("Attempt to store additional data without specifying organization")

    try:
        _write_user_config(existing_config)
        # Update in-memory config so subsequent reads (e.g. after token refresh)
        # see the new values without re-reading from disk
        user_config = existing_config
        return True
    except PermissionError:
        raise ConfigError(f"Permission denied when writing to {user_config_path}")
    except FileNotFoundError:
        raise ConfigError(f"Cannot create configuration directory for {user_config_path}")
    except OSError as e:
        raise ConfigError(f"IO error when writing configuration: {str(e)}")
    except Exception as e:
        raise ConfigError(f"Unexpected error updating configuration: {str(e)}")


# --- Config

_CLI_SETTINGS = {
    **_SETTINGS,
    "user_config_path": _Setting(user_config_path),
    "token": _Setting(),
    "org": _Setting(),
    "refresh_token": _Setting(),
    "token_expires_at": _Setting(),
    "default_public_key": _Setting(),
    "default_public_key_name": _Setting(),
    "cli_log_level": _Setting("INFO"),
    # Output mode (rich/plain/json); also settable via PIPECAT_OUTPUT
    "output": _Setting(),
}


class ConfigCLI(Config):
    def get(self, key, default=None, use_env=True):
        """Looks up a configuration value.

        Will check (in decreasing order of priority):
        1. Any environment variable of the form PIPECAT_FOO_BAR (when use_env is True)
        2. Settings in the user's .toml configuration file: its top level, then the
           section of the organization `profile_org` names
        3. The default value of the setting
        """
        name = self.profile_org(use_env)
        org_profile = user_config.get(name, {}) if user_config and name else {}
        if not isinstance(org_profile, dict):
            org_profile = {}

        s = _CLI_SETTINGS[key]
        env_var_key = "PIPECAT_" + key.upper()
        if use_env and env_var_key in os.environ:
            return s.transform(os.environ[env_var_key])
        # Obtain any top level config items from the user config
        elif user_config is not None and key in user_config:
            return s.transform(user_config[key])
        # Obtain any current org specific values
        elif org_profile is not None and key in org_profile:
            return s.transform(org_profile[key])
        elif s.default:
            return s.default
        else:
            return default

    def profile_org(self, use_env: bool = True) -> str | None:
        """The organization whose section of the credentials file `get` reads: the
        one commands use, PIPECAT_ORG ahead of the file's active organization. What
        a section keeps, such as a default API key, is for that organization alone."""
        if use_env and "PIPECAT_ORG" in os.environ:
            return os.environ["PIPECAT_ORG"] or None
        return user_config.get("org") if user_config else None


config = ConfigCLI(_CLI_SETTINGS)
