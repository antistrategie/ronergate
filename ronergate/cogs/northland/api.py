"""Async HTTP client for Northland lobby's scoped /api/v1 endpoints."""

from __future__ import annotations

from dataclasses import dataclass
from urllib.parse import urlparse

import aiohttp

_REQUEST_TIMEOUT = aiohttp.ClientTimeout(total=10.0)
MAX_BATCH_SIZE = 100
_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "::1", "localhost"})


def _is_strict_int(value: object) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def validate_base_url(base_url: str) -> str:
    cleaned = base_url.strip().rstrip("/")
    parsed = urlparse(cleaned)
    host = (parsed.hostname or "").lower()
    if parsed.scheme == "https" and host:
        return cleaned
    if parsed.scheme == "http" and host in _LOOPBACK_HOSTS:
        return cleaned
    raise ValueError(
        "NORTHLAND_API_URL must use https:// (plain http:// is allowed only on loopback)."
    )


class NorthlandApiError(RuntimeError):
    """Raised when the Northland lobby API rejects or fails a request.

    public_message is always safe for Discord replies and never includes raw remote bodies.
    """

    def __init__(
        self,
        public_message: str,
        *,
        status: int | None = None,
        reason: str = "request_failed",
    ):
        super().__init__(public_message)
        self.public_message = public_message
        self.status = status
        self.reason = reason

    @property
    def is_definite_refusal(self) -> bool:
        """True when the lobby explicitly refused the request (4xx) without mutating state."""
        return self.status is not None and 400 <= self.status < 500


@dataclass(frozen=True)
class AllowlistBatchResult:
    added: int
    ids: tuple[str, ...]


@dataclass(frozen=True)
class RegionStatus:
    name: str | None
    agents: int
    battles: int
    capacity: int


@dataclass(frozen=True)
class LobbyStatus:
    players_online: int
    maintenance: bool
    allowlist: bool
    battles: int
    regions: tuple[RegionStatus, ...]


class NorthlandApiClient:
    def __init__(self, base_url: str, token: str, session: aiohttp.ClientSession):
        self._base = validate_base_url(base_url)
        self._token = token
        self._session = session

    def _headers(self) -> dict[str, str]:
        return {
            "Authorization": f"Bearer {self._token}",
            "User-Agent": "ROnergate/0.1",
        }

    async def add_allowlist_batch(self, steam_ids: list[str]) -> AllowlistBatchResult:
        """Send one batch (1..100 IDs) to POST /api/v1/allowlist and verify acknowledgement."""
        if not steam_ids:
            return AllowlistBatchResult(added=0, ids=())
        if len(steam_ids) > MAX_BATCH_SIZE:
            raise ValueError(f"Batch exceeds {MAX_BATCH_SIZE} IDs")

        url = f"{self._base}/api/v1/allowlist"
        try:
            async with self._session.post(
                url,
                json={"ids": steam_ids},
                headers=self._headers(),
                timeout=_REQUEST_TIMEOUT,
                allow_redirects=False,
            ) as resp:
                if resp.status != 200:
                    raise NorthlandApiError(
                        f"Northland lobby API returned HTTP {resp.status}.",
                        status=resp.status,
                        reason=f"http_{resp.status}",
                    )
                payload = await resp.json()
        except NorthlandApiError:
            raise
        except TimeoutError as err:
            raise NorthlandApiError(
                "Timed out waiting for the Northland lobby API.",
                status=None,
                reason="timeout",
            ) from err
        except (aiohttp.ClientError, ValueError) as err:
            raise NorthlandApiError(
                "Could not reach the Northland lobby API.",
                status=None,
                reason="transport_or_json_error",
            ) from err

        if not isinstance(payload, dict):
            raise NorthlandApiError(
                "Northland lobby API returned an unexpected response.",
                status=None,
                reason="invalid_response",
            )
        added = payload.get("added")
        ids_raw = payload.get("ids")
        if (
            not _is_strict_int(added)
            or added < 0
            or not isinstance(ids_raw, list)
            or not all(isinstance(item, str) for item in ids_raw)
        ):
            raise NorthlandApiError(
                "Northland lobby API returned an unexpected allowlist response.",
                status=None,
                reason="invalid_response",
            )
        returned = tuple(ids_raw)
        returned_set = set(returned)
        if not set(steam_ids).issubset(returned_set):
            raise NorthlandApiError(
                "Northland lobby API did not acknowledge every requested Steam ID.",
                status=None,
                reason="incomplete_ack",
            )
        return AllowlistBatchResult(added=int(added), ids=returned)

    async def add_allowlist(self, steam_ids: list[str]) -> list[str]:
        """Add one or more Steam ID64s to the lobby allowlist in batches of at most 100."""
        acknowledged: list[str] = []
        for start in range(0, len(steam_ids), MAX_BATCH_SIZE):
            chunk = steam_ids[start : start + MAX_BATCH_SIZE]
            res = await self.add_allowlist_batch(chunk)
            acknowledged.extend(res.ids)
        return acknowledged

    async def get_status(self) -> LobbyStatus:
        """Fetch aggregate lobby status from GET /api/v1/status."""
        url = f"{self._base}/api/v1/status"
        try:
            async with self._session.get(
                url,
                headers=self._headers(),
                timeout=_REQUEST_TIMEOUT,
                allow_redirects=False,
            ) as resp:
                if resp.status != 200:
                    raise NorthlandApiError(
                        f"Northland lobby API returned HTTP {resp.status}.",
                        status=resp.status,
                        reason=f"http_{resp.status}",
                    )
                payload = await resp.json()
        except NorthlandApiError:
            raise
        except TimeoutError as err:
            raise NorthlandApiError(
                "Timed out waiting for the Northland lobby API.",
                status=None,
                reason="timeout",
            ) from err
        except (aiohttp.ClientError, ValueError) as err:
            raise NorthlandApiError(
                "Could not reach the Northland lobby API.",
                status=None,
                reason="transport_or_json_error",
            ) from err

        return _parse_status_payload(payload)


def _parse_status_payload(payload: object) -> LobbyStatus:
    if not isinstance(payload, dict):
        raise NorthlandApiError(
            "Northland lobby API returned an unexpected status response.",
            status=None,
            reason="invalid_response",
        )
    players = payload.get("playersOnline")
    maintenance = payload.get("maintenance")
    allowlist = payload.get("allowlist")
    battles = payload.get("battles")
    raw_regions = payload.get("regions")
    if (
        not _is_strict_int(players)
        or not isinstance(maintenance, bool)
        or not isinstance(allowlist, bool)
        or not _is_strict_int(battles)
        or not isinstance(raw_regions, list)
    ):
        raise NorthlandApiError(
            "Northland lobby API returned an unexpected status response.",
            status=None,
            reason="invalid_response",
        )

    regions: list[RegionStatus] = []
    for item in raw_regions:
        if not isinstance(item, dict):
            raise NorthlandApiError(
                "Northland lobby API returned an unexpected region entry.",
                status=None,
                reason="invalid_response",
            )
        name = item.get("name")
        agents = item.get("agents")
        r_battles = item.get("battles")
        capacity = item.get("capacity")
        if (
            (name is not None and not isinstance(name, str))
            or not _is_strict_int(agents)
            or not _is_strict_int(r_battles)
            or not _is_strict_int(capacity)
        ):
            raise NorthlandApiError(
                "Northland lobby API returned an unexpected region entry.",
                status=None,
                reason="invalid_response",
            )
        regions.append(
            RegionStatus(
                name=name,
                agents=int(agents),
                battles=int(r_battles),
                capacity=int(capacity),
            )
        )

    return LobbyStatus(
        players_online=int(players),
        maintenance=maintenance,
        allowlist=allowlist,
        battles=int(battles),
        regions=tuple(regions),
    )
