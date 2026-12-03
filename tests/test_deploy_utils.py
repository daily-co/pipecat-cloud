"""Loading ``pcc-deploy.toml``: a missing file is no config, an unreadable one is an error."""

from pathlib import Path
from unittest.mock import patch

import pytest

from pipecatcloud._utils.deploy_utils import load_deploy_config_file, sandbox_url
from pipecatcloud.exception import ConfigFileError


def load(path: Path):
    with patch("pipecatcloud.cli.config.deploy_config_path", str(path)):
        return load_deploy_config_file()


def test_missing_file_is_no_config(tmp_path: Path):
    assert load(tmp_path / "pcc-deploy.toml") is None


def test_utf8_file_with_non_ascii_loads(tmp_path: Path):
    path = tmp_path / "pcc-deploy.toml"
    path.write_text('# Café bot\nagent_name = "cafe-bot"\n', encoding="utf-8")

    config = load(path)

    assert config is not None
    assert config.agent_name == "cafe-bot"


def test_non_utf8_file_is_an_error(tmp_path: Path):
    # Saved in the Windows code page: "é" is the single byte 0xe9.
    path = tmp_path / "pcc-deploy.toml"
    path.write_bytes('# Café bot\nagent_name = "cafe-bot"\n'.encode("cp1252"))

    with pytest.raises(ConfigFileError, match="not valid UTF-8"):
        load(path)


def test_malformed_toml_is_an_error(tmp_path: Path):
    path = tmp_path / "pcc-deploy.toml"
    path.write_text('agent_name = "unterminated\n', encoding="utf-8")

    with pytest.raises(ConfigFileError, match="not valid TOML"):
        load(path)


class TestSandboxUrl:
    def test_builds_url_from_host_org_and_agent(self):
        assert (
            sandbox_url("https://pipecat.daily.co", "my-org", "my-agent")
            == "https://pipecat.daily.co/my-org/agents/my-agent/sandbox"
        )

    def test_trailing_slash_on_host_is_dropped(self):
        assert (
            sandbox_url("https://example.com/", "o", "a")
            == "https://example.com/o/agents/a/sandbox"
        )

    @pytest.mark.parametrize("host", [None, ""])
    def test_unset_host_uses_default(self, host):
        assert sandbox_url(host, "o", "a") == "https://pipecat.daily.co/o/agents/a/sandbox"

    def test_path_segments_are_encoded(self):
        assert sandbox_url("https://h", "o/x", "a b") == "https://h/o%2Fx/agents/a%20b/sandbox"
