"""Steam ID64 validation, profile URL parsing, and public XML lookup."""

from __future__ import annotations

import re
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from urllib.parse import urlparse

import aiohttp

# Individual SteamID64 range: universe=1, type=1, instance=1, account_id in [1, 2^32 - 1].
STEAM_ID64_MIN = 76561197960265729
STEAM_ID64_MAX = 76561202255233023
_DIGITS_RE = re.compile(r"^[0-9]{17}$")
_VANITY_RE = re.compile(r"^[A-Za-z0-9_-]{2,64}$")
_DTD_DECL_RE = re.compile(rb"<!(?:DOCTYPE|ENTITY)\b", re.IGNORECASE)
_LOOKUP_TIMEOUT = aiohttp.ClientTimeout(total=5.0)
_MAX_XML_BYTES = 128 * 1024


class SteamInputError(ValueError):
    """Raised when a user supplies an unrecognised Steam ID or profile URL."""


@dataclass(frozen=True)
class ParsedSteamInput:
    steam_id: str | None = None
    vanity: str | None = None


@dataclass(frozen=True)
class ResolvedSteamAccount:
    steam_id: str
    persona_name: str | None = None


def is_valid_steam_id64(value: str) -> bool:
    if not _DIGITS_RE.fullmatch(value):
        return False
    num = int(value)
    return STEAM_ID64_MIN <= num <= STEAM_ID64_MAX


def parse_steam_input(raw: str) -> ParsedSteamInput:
    """Parse a 17-digit ASCII SteamID64, /profiles/<id> URL, or /id/<vanity> URL."""
    cleaned = raw.strip().strip("<>").strip()
    if not cleaned:
        raise SteamInputError(
            "Provide your 17-digit Steam ID64 or your Steam community profile URL."
        )

    if _DIGITS_RE.fullmatch(cleaned):
        if not is_valid_steam_id64(cleaned):
            raise SteamInputError(
                f"`{cleaned}` is not a valid individual Steam ID64 "
                f"(expected 17 digits between {STEAM_ID64_MIN} and {STEAM_ID64_MAX})."
            )
        return ParsedSteamInput(steam_id=cleaned)

    candidate = cleaned
    if candidate.startswith("steamcommunity.com/"):
        candidate = "https://" + candidate

    try:
        parsed = urlparse(candidate)
        port = parsed.port
    except ValueError as err:
        raise SteamInputError(
            "Expected a 17-digit Steam ID64 (like `76561198000000001`) or a "
            "`steamcommunity.com/profiles/...` or `steamcommunity.com/id/...` URL."
        ) from err

    host = (parsed.hostname or "").lower()
    if host not in ("steamcommunity.com", "www.steamcommunity.com") or port is not None:
        raise SteamInputError(
            "Expected a 17-digit Steam ID64 (like `76561198000000001`) or a "
            "`steamcommunity.com/profiles/...` or `steamcommunity.com/id/...` URL."
        )

    parts = [p for p in parsed.path.split("/") if p]
    if len(parts) >= 2 and parts[0] == "profiles":
        sid = parts[1]
        if not is_valid_steam_id64(sid):
            raise SteamInputError(
                "The profile ID in that URL is not a valid 17-digit individual Steam ID64."
            )
        return ParsedSteamInput(steam_id=sid)

    if len(parts) >= 2 and parts[0] == "id":
        vanity = parts[1]
        if not _VANITY_RE.fullmatch(vanity):
            raise SteamInputError("That Steam custom profile URL looks invalid.")
        return ParsedSteamInput(vanity=vanity)

    raise SteamInputError(
        "Unrecognised Steam profile URL. Paste your 17-digit Steam ID64 or a "
        "`steamcommunity.com/profiles/...` or `steamcommunity.com/id/...` link."
    )


def parse_steam_profile_xml(xml_text: str) -> ResolvedSteamAccount | None:
    """Extract steamID64 and persona name from Steam's public ?xml=1 profile response."""
    if _DTD_DECL_RE.search(xml_text.encode("utf-8", errors="ignore")):
        return None
    try:
        root = ET.fromstring(xml_text)
    except ET.ParseError:
        return None
    if root.tag != "profile":
        return None
    sid_elem = root.find("steamID64")
    if sid_elem is None or not sid_elem.text:
        return None
    sid = sid_elem.text.strip()
    if not is_valid_steam_id64(sid):
        return None
    name_elem = root.find("steamID")
    name = name_elem.text.strip() if name_elem is not None and name_elem.text else None
    return ResolvedSteamAccount(steam_id=sid, persona_name=name or None)


async def resolve_steam_account(
    raw: str, session: aiohttp.ClientSession
) -> ResolvedSteamAccount:
    """Resolve user input into a SteamID64 and optional persona name via Steam's XML feed."""
    parsed = parse_steam_input(raw)
    if parsed.steam_id is not None:
        url = f"https://steamcommunity.com/profiles/{parsed.steam_id}/?xml=1"
        account = await _fetch_xml(url, session)
        if account is not None and account.steam_id == parsed.steam_id:
            return account
        return ResolvedSteamAccount(steam_id=parsed.steam_id, persona_name=None)

    assert parsed.vanity is not None
    url = f"https://steamcommunity.com/id/{parsed.vanity}/?xml=1"
    account = await _fetch_xml(url, session)
    if account is None:
        raise SteamInputError(
            "Could not resolve that Steam custom URL right now. "
            "Paste your 17-digit Steam ID64 directly instead."
        )
    return account


async def _fetch_xml(
    url: str, session: aiohttp.ClientSession
) -> ResolvedSteamAccount | None:
    try:
        async with session.get(
            url,
            timeout=_LOOKUP_TIMEOUT,
            allow_redirects=False,
            headers={"User-Agent": "ROnergate/0.1"},
        ) as resp:
            if resp.status != 200:
                return None
            chunks = bytearray()
            while True:
                remaining = _MAX_XML_BYTES + 1 - len(chunks)
                piece = await resp.content.read(remaining)
                if not piece:
                    break
                chunks.extend(piece)
                if len(chunks) > _MAX_XML_BYTES:
                    return None
            if _DTD_DECL_RE.search(chunks):
                return None
            return parse_steam_profile_xml(chunks.decode("utf-8", errors="replace"))
    except (aiohttp.ClientError, TimeoutError):
        return None
