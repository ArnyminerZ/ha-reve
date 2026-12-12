"""Tests for the multi-key rotation."""

from unittest.mock import patch

import pytest

from custom_components.reve.api import (
    ReveApi,
    ReveAuthError,
    ReveRateLimitError,
    parse_api_keys,
)
from custom_components.reve.const import entry_api_keys, min_interval_minutes


def test_parse_api_keys() -> None:
    assert parse_api_keys("a\n b,c;a\n\n") == ["a", "b", "c"]


def test_entry_api_keys_legacy() -> None:
    assert entry_api_keys({"api_key": "x"}) == ["x"]
    assert entry_api_keys({"api_keys": ["x", "y"]}) == ["x", "y"]


def test_quota_scales_with_keys() -> None:
    assert min_interval_minutes("standard", 1, 4) < min_interval_minutes("standard", 1, 1)


async def test_keys_used_in_turns() -> None:
    api = ReveApi(None, ["a", "b", "c"])
    used = []

    async def fake(key, path, params=None):
        used.append(key)
        return {}

    with patch.object(api, "_get_with_key", fake):
        for _ in range(4):
            await api._get("/x")
    assert used == ["a", "b", "c", "a"]


async def test_each_url_rotates_on_its_own() -> None:
    """Two chargers and two keys: a charger must not get the same key on every cycle."""
    api = ReveApi(None, ["a", "b"])
    used: dict[str, list[str]] = {"/evses/1/status": [], "/evses/2/status": []}

    async def fake(key, path, params=None):
        used[path].append(key)
        return {}

    with patch.object(api, "_get_with_key", fake):
        for _ in range(4):  # four polling cycles over both chargers
            for path in used:
                await api._get(path)
    assert used["/evses/1/status"] == ["a", "b", "a", "b"]
    assert used["/evses/2/status"] == ["a", "b", "a", "b"]


async def test_rate_limited_key_is_skipped_and_rejected_key_dropped() -> None:
    api = ReveApi(None, ["a", "b", "c"])
    used = []

    async def fake(key, path, params=None):
        used.append(key)
        if key == "a":
            raise ReveRateLimitError(120)
        if key == "b":
            raise ReveAuthError
        return {}

    with patch.object(api, "_get_with_key", fake):
        await api._get("/x")
        assert used == ["a", "b", "c"]
        used.clear()
        await api._get("/x")
        assert used == ["c"]


async def test_all_rejected_raises_auth() -> None:
    api = ReveApi(None, ["a"])

    async def fake(key, path, params=None):
        raise ReveAuthError

    with patch.object(api, "_get_with_key", fake):
        with pytest.raises(ReveAuthError):
            await api._get("/x")
