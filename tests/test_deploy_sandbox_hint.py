"""The public-key hint shown after a deploy: only a confirmed absence of active keys triggers it."""

from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from pipecatcloud.cli.commands.deploy import _org_has_public_key


def fake_api(result):
    api = MagicMock()
    api.bubble_error.return_value.api_keys = AsyncMock(return_value=result)
    return api


@pytest.mark.asyncio
async def test_org_with_public_key():
    api = fake_api(({"public": [{"id": "k1"}], "private": []}, None))
    with patch("pipecatcloud.cli.commands.deploy.API", api):
        assert await _org_has_public_key("org") is True


@pytest.mark.asyncio
async def test_revoked_public_keys_do_not_count():
    api = fake_api(({"public": [{"id": "k1", "revoked": True}], "private": []}, None))
    with patch("pipecatcloud.cli.commands.deploy.API", api):
        assert await _org_has_public_key("org") is False


@pytest.mark.asyncio
async def test_one_active_key_among_revoked_ones_counts():
    api = fake_api(
        ({"public": [{"id": "k1", "revoked": True}, {"id": "k2", "revoked": False}]}, None)
    )
    with patch("pipecatcloud.cli.commands.deploy.API", api):
        assert await _org_has_public_key("org") is True


@pytest.mark.asyncio
async def test_org_without_public_key():
    api = fake_api(({"public": [], "private": [{"id": "p1"}]}, None))
    with patch("pipecatcloud.cli.commands.deploy.API", api):
        assert await _org_has_public_key("org") is False


@pytest.mark.asyncio
async def test_lookup_error_is_unknown_not_missing():
    api = fake_api((None, {"code": "500"}))
    with patch("pipecatcloud.cli.commands.deploy.API", api):
        assert await _org_has_public_key("org") is None


@pytest.mark.asyncio
async def test_lookup_uses_bubble_error_so_failures_print_nothing():
    api = fake_api(({"public": []}, None))
    with patch("pipecatcloud.cli.commands.deploy.API", api):
        await _org_has_public_key("org")
    api.bubble_error.assert_called_once()


@pytest.mark.asyncio
async def test_exception_from_the_lookup_is_unknown_not_a_failed_deploy():
    api = MagicMock()
    api.bubble_error.return_value.api_keys = AsyncMock(side_effect=OSError("config not writable"))
    with patch("pipecatcloud.cli.commands.deploy.API", api):
        assert await _org_has_public_key("org") is None
