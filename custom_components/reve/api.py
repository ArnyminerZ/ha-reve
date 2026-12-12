"""Minimal async client for the Mapa Reve external API."""

from __future__ import annotations

import re
import time
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from aiohttp import ClientError, ClientSession
from homeassistant.util import dt as dt_util
from yarl import URL

from .const import API_BASE_URL


class ReveError(Exception):
    """Base error."""


class ReveConnectionError(ReveError):
    """The API could not be reached."""


class ReveAuthError(ReveError):
    """The API key was rejected."""


class ReveNotFoundError(ReveError):
    """The requested resource does not exist."""


class ReveRateLimitError(ReveError):
    """The hourly quota was exceeded (HTTP 429)."""

    def __init__(self, retry_after: int | None = None) -> None:
        super().__init__("Rate limit exceeded")
        self.retry_after = retry_after


@dataclass(frozen=True, slots=True)
class ReveStatus:
    """Live status of an EVSE."""

    status: str
    last_updated: datetime | None


def parse_api_keys(raw: str | list[str] | None) -> list[str]:
    """Split user input (one key per line, or separated by commas/spaces) into unique keys."""
    if not raw:
        return []
    parts = re.split(r"[\s,;]+", raw) if isinstance(raw, str) else [k.strip() for k in raw]
    return list(dict.fromkeys(k for k in parts if k))


DEFAULT_COOLDOWN = 60  # seconds a rate-limited key rests when the API gives no Retry-After


class ReveApi:
    """Client for www.mapareve.es.

    Several API keys can be given: requests are spread over them in turns, so
    every key only spends a share of its own quota. A key that gets rate limited
    rests for a while and the others carry on; a rejected key is skipped.
    """

    def __init__(self, session: ClientSession, api_keys: str | list[str]) -> None:
        self._session = session
        self._api_keys = parse_api_keys(api_keys)
        if not self._api_keys:
            raise ValueError("At least one API key is required")
        self._next = 0
        self._resting_until: dict[str, float] = {}
        self._rejected: set[str] = set()

    @property
    def key_count(self) -> int:
        return len(self._api_keys)

    def _candidates(self) -> list[str]:
        """Usable keys in turn order (rested ones first), advancing the rotation."""
        n = len(self._api_keys)
        order = [self._api_keys[(self._next + i) % n] for i in range(n)]
        self._next = (self._next + 1) % n
        now = time.monotonic()
        usable = [k for k in order if k not in self._rejected]
        ready = [k for k in usable if self._resting_until.get(k, 0) <= now]
        return ready or usable

    async def _get(self, path: str, params: dict[str, Any] | None = None) -> Any:
        candidates = self._candidates()
        limited: ReveRateLimitError | None = None
        for key in candidates:
            try:
                return await self._get_with_key(key, path, params)
            except ReveAuthError:
                self._rejected.add(key)
            except ReveRateLimitError as err:
                self._resting_until[key] = time.monotonic() + (err.retry_after or DEFAULT_COOLDOWN)
                limited = err
        if limited is not None:
            raise limited
        raise ReveAuthError

    async def _get_with_key(
        self, key: str, path: str, params: dict[str, Any] | None = None
    ) -> Any:
        # Keep "*" unescaped: EVSE ids look like ES*IBD*E142206*1 and the
        # per-URL rate limit is applied on the canonical URL.
        url = URL(f"{API_BASE_URL}{path}", encoded=True)
        if params:
            url = url.with_query(params)
        try:
            async with self._session.get(
                url, headers={"x-api-key": key}, timeout=30
            ) as resp:
                if resp.status in (401, 403):
                    raise ReveAuthError
                if resp.status == 404:
                    raise ReveNotFoundError
                if resp.status == 429:
                    retry = resp.headers.get("Retry-After", "")
                    raise ReveRateLimitError(int(retry) if retry.isdigit() else None)
                if resp.status >= 400:
                    raise ReveError(f"Unexpected HTTP {resp.status}")
                return await resp.json(content_type=None)
        except ClientError as err:
            raise ReveConnectionError(str(err)) from err
        except TimeoutError as err:
            raise ReveConnectionError("Timeout") from err

    async def validate(self) -> None:
        """Check that the API key works (cheap call on its own URL)."""
        await self._get("/cpos", {"limit": 1})

    async def get_evse(self, evse_id: str) -> dict[str, Any]:
        """Return the static description of an EVSE."""
        data = await self._get(f"/evses/{evse_id}")
        if isinstance(data, list):
            if not data:
                raise ReveNotFoundError
            data = data[0]
        return data

    async def get_locations(
        self, party_id: str, page: int, limit: int = 100
    ) -> list[dict[str, Any]]:
        """Return one page of locations (with their EVSEs) of a CPO."""
        data = await self._get("/locations", {"party_id": party_id, "page": page, "limit": limit})
        return data if isinstance(data, list) else []

    async def get_status(self, evse_id: str) -> ReveStatus:
        """Return the live status of an EVSE."""
        data = await self._get(f"/evses/{evse_id}/status")
        if isinstance(data, list):
            if not data:
                raise ReveNotFoundError
            data = data[0]
        return ReveStatus(
            status=str(data.get("status", "UNKNOWN")).upper(),
            last_updated=dt_util.parse_datetime(data.get("last_status_updated") or ""),
        )
