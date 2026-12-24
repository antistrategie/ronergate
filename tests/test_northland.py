"""Unit, concurrency, and reconciliation tests for the Northland allowlist cog."""

from __future__ import annotations

import asyncio
import logging
import os
import sqlite3
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock

import aiohttp
import discord
import pytest

from ronergate.cogs.northland import store
from ronergate.cogs.northland.api import (
    AllowlistBatchResult,
    LobbyStatus,
    NorthlandApiClient,
    NorthlandApiError,
    RegionStatus,
)
from ronergate.cogs.northland.steam import (
    _MAX_XML_BYTES,
    STEAM_ID64_MAX,
    STEAM_ID64_MIN,
    ResolvedSteamAccount,
    SteamInputError,
    is_valid_steam_id64,
    parse_steam_input,
    parse_steam_profile_xml,
    resolve_steam_account,
)
from ronergate.db import Database


def _fresh_db(tmp_path: Path) -> Database:
    db = Database(str(tmp_path / "bot.sqlite"))
    cogs_dir = Path(__file__).resolve().parent.parent / "ronergate" / "cogs"
    db.bootstrap(cogs_dir)
    return db


def _load_cog_module():
    os.environ.setdefault("OWNER_GUILD_ID", "123456789012345678")
    from ronergate.cogs.northland import cog as cog_mod

    return cog_mod


# --- Steam input parsing, bounds, ASCII digits, and XML streaming ---


def test_parse_steam_input_variants_and_exact_bounds() -> None:
    sid = "76561198000000001"
    assert is_valid_steam_id64(sid)
    assert is_valid_steam_id64(str(STEAM_ID64_MIN))
    assert is_valid_steam_id64(str(STEAM_ID64_MAX))
    assert not is_valid_steam_id64(str(STEAM_ID64_MIN - 1))
    assert not is_valid_steam_id64(str(STEAM_ID64_MAX + 1))

    assert parse_steam_input(sid).steam_id == sid
    assert parse_steam_input(str(STEAM_ID64_MIN)).steam_id == str(STEAM_ID64_MIN)
    assert parse_steam_input(str(STEAM_ID64_MAX)).steam_id == str(STEAM_ID64_MAX)
    assert parse_steam_input(f"  <{sid}>  ").steam_id == sid
    assert parse_steam_input(f"https://steamcommunity.com/profiles/{sid}/").steam_id == sid
    assert parse_steam_input(f"steamcommunity.com/profiles/{sid}/games").steam_id == sid
    assert parse_steam_input("https://steamcommunity.com/id/beanpuppy/").vanity == "beanpuppy"
    assert parse_steam_input("steamcommunity.com/id/bean_puppy-1").vanity == "bean_puppy-1"


@pytest.mark.parametrize(
    "bad",
    [
        "",
        "12345",
        "10000000000000001",
        str(STEAM_ID64_MIN - 1),
        str(STEAM_ID64_MAX + 1),
        "٧٦٥٦١١٩٨٠٠٠٠٠٠٠٠١",
        "https://[::1",
        "https://steamcommunity.com:notaport/profiles/76561198000000001",
        "https://example.com/profiles/76561198000000001",
        "https://steamcommunity.com/profiles/notdigits",
        "https://steamcommunity.com/groups/northland",
        "https://steamcommunity.com/id/a",
    ],
)
def test_parse_steam_input_rejects_invalid(bad: str) -> None:
    with pytest.raises(SteamInputError):
        parse_steam_input(bad)


def test_parse_steam_input_does_not_echo_huge_invalid_profile_segment() -> None:
    marker = "UNTRUSTED_" + "X" * 200
    with pytest.raises(SteamInputError) as exc:
        parse_steam_input(f"https://steamcommunity.com/profiles/{marker}")
    assert marker not in str(exc.value)


def test_parse_steam_profile_xml_and_dtd_rejection() -> None:
    xml = """<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
    <profile>
        <steamID64>76561198000000001</steamID64>
        <steamID><![CDATA[beanpuppy]]></steamID>
    </profile>"""
    resolved = parse_steam_profile_xml(xml)
    assert resolved is not None
    assert resolved.steam_id == "76561198000000001"
    assert resolved.persona_name == "beanpuppy"
    assert parse_steam_profile_xml("<response><error>not found</error></response>") is None
    assert parse_steam_profile_xml("not xml") is None

    dtd = """<!DOCTYPE foo [<!ENTITY x "y">]>
    <profile><steamID64>76561198000000001</steamID64><steamID>a</steamID></profile>"""
    assert parse_steam_profile_xml(dtd) is None


class _FakeStreamContent:
    def __init__(self, chunks: list[bytes]):
        self._buf = list(chunks)

    async def read(self, n: int = -1) -> bytes:
        if not self._buf:
            return b""
        head = self._buf[0]
        if n < 0 or len(head) <= n:
            return self._buf.pop(0)
        self._buf[0] = head[n:]
        return head[:n]


class _FakeXmlResponse:
    def __init__(self, status: int, chunks: list[bytes]):
        self.status = status
        self.content = _FakeStreamContent(chunks)

    async def __aenter__(self) -> _FakeXmlResponse:
        return self

    async def __aexit__(self, *args: object) -> None:
        return None


class _FakeXmlSession:
    def __init__(self, responses: list[_FakeXmlResponse]):
        self._responses = list(responses)
        self.calls: list[tuple[str, dict[str, Any]]] = []

    def get(self, url: str, **kwargs: Any) -> _FakeXmlResponse:
        self.calls.append((url, kwargs))
        return self._responses.pop(0)


def test_resolve_steam_account_reads_split_stream_and_enforces_byte_cap() -> None:
    xml_bytes = (
        b'<?xml version="1.0" encoding="UTF-8"?>'
        b"<profile><steamID64>76561198000000001</steamID64>"
        b"<steamID><![CDATA[SplitUser]]></steamID></profile>"
    )
    split = [xml_bytes[:30], xml_bytes[30:75], xml_bytes[75:]]
    exact_pad = b" " * (_MAX_XML_BYTES - len(xml_bytes))
    exact_chunks = [xml_bytes, exact_pad[:64000], exact_pad[64000:]]
    over_chunks = [xml_bytes, b" " * (_MAX_XML_BYTES - len(xml_bytes) + 1)]
    bad_xml = [b"<broken"]

    session = _FakeXmlSession(
        [
            _FakeXmlResponse(200, split),
            _FakeXmlResponse(200, exact_chunks),
            _FakeXmlResponse(200, over_chunks),
            _FakeXmlResponse(200, over_chunks),
            _FakeXmlResponse(200, bad_xml),
        ]
    )

    async def run() -> None:
        acc = await resolve_steam_account("https://steamcommunity.com/id/splituser", session)  # type: ignore[arg-type]
        assert acc == ResolvedSteamAccount("76561198000000001", "SplitUser")
        assert session.calls[0][1]["allow_redirects"] is False

        acc_exact = await resolve_steam_account("76561198000000001", session)  # type: ignore[arg-type]
        assert acc_exact.persona_name == "SplitUser"

        with pytest.raises(SteamInputError):
            await resolve_steam_account("https://steamcommunity.com/id/toobig", session)  # type: ignore[arg-type]

        acc_over = await resolve_steam_account("76561198000000001", session)  # type: ignore[arg-type]
        assert acc_over == ResolvedSteamAccount("76561198000000001", None)

        acc_bad = await resolve_steam_account("76561198000000001", session)  # type: ignore[arg-type]
        assert acc_bad == ResolvedSteamAccount("76561198000000001", None)

    asyncio.run(run())


# --- API client strict validation and sanitised errors ---


class _FakeApiResponse:
    def __init__(
        self,
        status: int,
        json_body: Any = None,
        text_body: str = "",
        json_error: Exception | None = None,
    ):
        self.status = status
        self._json = json_body
        self._text = text_body
        self._json_error = json_error

    async def __aenter__(self) -> _FakeApiResponse:
        return self

    async def __aexit__(self, *args: object) -> None:
        return None

    async def json(self) -> Any:
        if self._json_error is not None:
            raise self._json_error
        return self._json

    async def text(self) -> str:
        return self._text


class _FakeApiSession:
    def __init__(self, responses: list[_FakeApiResponse | Exception]):
        self._responses = list(responses)
        self.calls: list[tuple[str, str, dict[str, Any]]] = []

    def post(self, url: str, **kwargs: Any) -> _FakeApiResponse:
        self.calls.append(("POST", url, kwargs))
        item = self._responses.pop(0)
        if isinstance(item, Exception):
            raise item
        return item

    def get(self, url: str, **kwargs: Any) -> _FakeApiResponse:
        self.calls.append(("GET", url, kwargs))
        item = self._responses.pop(0)
        if isinstance(item, Exception):
            raise item
        return item


def test_api_client_enforces_https_validates_payloads_and_hides_remote_bodies() -> None:
    fake_empty = _FakeApiSession([])
    with pytest.raises(ValueError, match="https://"):
        NorthlandApiClient("http://play.northland.gg", "tok", fake_empty)  # type: ignore[arg-type]
    NorthlandApiClient("http://127.0.0.1:5080", "tok", fake_empty)  # type: ignore[arg-type]

    secret_marker = "SECRET_MARKER_DO_NOT_LEAK_987654"
    ids = [f"76561198000000{i:03d}" for i in range(105)]
    fake = _FakeApiSession(
        [
            _FakeApiResponse(200, {"added": 100, "ids": ids[:100]}),
            _FakeApiResponse(200, {"added": 5, "ids": ids[100:]}),
            _FakeApiResponse(
                200,
                {
                    "playersOnline": 7,
                    "maintenance": False,
                    "allowlist": True,
                    "battles": 2,
                    "regions": [
                        {"name": "default", "agents": 1, "battles": 0, "capacity": 4},
                        {"name": "syd", "agents": 1, "battles": 2, "capacity": 12},
                        {"name": None, "agents": 1, "battles": 0, "capacity": 2},
                    ],
                },
            ),
            _FakeApiResponse(200, {}),
            _FakeApiResponse(200, {"added": 1, "ids": [ids[0]]}),
            _FakeApiResponse(
                200,
                {
                    "playersOnline": 1,
                    "maintenance": "false",
                    "allowlist": True,
                    "battles": 0,
                    "regions": [],
                },
            ),
            _FakeApiResponse(403, text_body=secret_marker),
            aiohttp.ClientConnectionError(secret_marker),
        ]
    )
    client = NorthlandApiClient("https://play.northland.gg/", "tok-123", fake)  # type: ignore[arg-type]

    added = asyncio.run(client.add_allowlist(ids))
    assert added == ids
    assert len(fake.calls) == 2
    assert fake.calls[0][2]["allow_redirects"] is False
    assert fake.calls[0][2]["headers"]["Authorization"] == "Bearer tok-123"

    status = asyncio.run(client.get_status())
    assert status.players_online == 7
    assert status.battles == 2
    assert [r.name for r in status.regions] == ["default", "syd", None]

    with pytest.raises(NorthlandApiError) as empty_err:
        asyncio.run(client.add_allowlist_batch([ids[0]]))
    assert not empty_err.value.is_definite_refusal

    with pytest.raises(NorthlandApiError) as missing_err:
        asyncio.run(client.add_allowlist_batch([ids[0], ids[1]]))
    assert missing_err.value.reason == "incomplete_ack"

    with pytest.raises(NorthlandApiError):
        asyncio.run(client.get_status())

    with pytest.raises(NorthlandApiError) as err_403:
        asyncio.run(client.get_status())
    assert err_403.value.status == 403
    assert err_403.value.is_definite_refusal
    assert secret_marker not in str(err_403.value)
    assert secret_marker not in err_403.value.public_message

    with pytest.raises(NorthlandApiError) as err_net:
        asyncio.run(client.get_status())
    assert err_net.value.status is None
    assert not err_net.value.is_definite_refusal
    assert secret_marker not in str(err_net.value)


# --- Store reservation, WAL BEGIN IMMEDIATE proof, and recovery ---


def test_write_transaction_acquires_immediate_lock_and_restores_busy_timeout(
    tmp_path: Path,
) -> None:
    """Proves write_transaction acquires a RESERVED lock upfront (unlike deferred BEGIN)."""
    db_path = str(tmp_path / "shared.sqlite")
    cogs_dir = Path(__file__).resolve().parent.parent / "ronergate" / "cogs"
    db1 = Database(db_path)
    db2 = Database(db_path)
    try:
        db1.bootstrap(cogs_dir)
        db2.bootstrap(cogs_dir)
        default_timeout = int(db1.conn.execute("PRAGMA busy_timeout").fetchone()[0])

        # Control: deferred BEGIN hits SQLITE_BUSY_SNAPSHOT when db2 writes between read & write.
        db1.conn.execute("BEGIN")
        db1.conn.execute("SELECT * FROM northland_allowlist").fetchall()
        with db2.transaction() as c2:
            c2.execute(
                "INSERT INTO girldle_config (guild_id, channel_id, private, approved, name) "
                "VALUES ('999', '888', 0, 1, 'Antistrategie')"
            )
        with pytest.raises(sqlite3.OperationalError, match="locked"):
            db1.conn.execute(
                "INSERT INTO northland_allowlist "
                "(discord_user_id, steam_id, linked_at, status) "
                "VALUES ('1', '76561198000000001', '2026-01-01T00:00:00Z', 'confirmed')"
            )
        db1.conn.execute("ROLLBACK")

        # write_transaction holds the RESERVED lock upfront so db2 cannot sneak a commit in
        # between db1's read and write, and restores Girldle's default busy_timeout afterward.
        with db1.write_transaction(busy_timeout_ms=50) as c1:
            assert int(c1.execute("PRAGMA busy_timeout").fetchone()[0]) == 50
            c1.execute("SELECT * FROM northland_allowlist").fetchall()
            db2.conn.execute("PRAGMA busy_timeout = 10")
            with pytest.raises(sqlite3.OperationalError):
                db2.conn.execute("BEGIN IMMEDIATE")
            c1.execute(
                "INSERT INTO northland_allowlist "
                "(discord_user_id, steam_id, linked_at, status) "
                "VALUES ('1', '76561198000000001', '2026-01-01T00:00:00Z', 'confirmed')"
            )
        assert int(db1.conn.execute("PRAGMA busy_timeout").fetchone()[0]) == default_timeout
        assert store.get_by_discord_user(db1, "1") is not None
    finally:
        db1.close()
        db2.close()


def test_store_reservation_lifecycle_and_admin_set_resets_linked_at_and_persona(
    tmp_path: Path,
) -> None:
    db = _fresh_db(tmp_path)
    try:
        sid1 = "76561198000000001"
        sid2 = "76561198000000002"

        op1 = store.begin_self_link(db, "100", sid1, "Alice")
        with pytest.raises(store.LinkConflictError):
            store.begin_self_link(db, "100", sid2, "Alt")
        with pytest.raises(store.LinkConflictError):
            store.begin_self_link(db, "200", sid1, "Thief")

        link1 = store.complete_op(db, op1)
        assert link1 is not None and link1.status == "confirmed"

        with db.write_transaction() as conn:
            conn.execute(
                "UPDATE northland_allowlist SET linked_at = '2025-01-01T00:00:00Z' "
                "WHERE discord_user_id = '100'"
            )

        # Override with pending_name=None must NOT inherit old Steam ID's persona name.
        op_override = store.begin_admin_set(db, "100", sid2, None)
        mid = store.get_by_discord_user(db, "100")
        assert mid is not None
        assert mid.steam_id == sid1
        assert mid.pending_steam_id == sid2

        # Abort on fresh 4xx leaves sid1 intact.
        assert store.abort_op(db, op_override) is True
        restored = store.get_by_discord_user(db, "100")
        assert restored is not None
        assert restored.steam_id == sid1
        assert restored.pending_steam_id is None

        # Applying override via sync also drops old persona when pending_name is None.
        op_override2 = store.begin_admin_set(db, "100", sid2, None)
        store.mark_op_uncertain(db, op_override2)
        seen: set[str] = set()
        sync_ops, _ = store.begin_sync_batch(db, seen, 100, active_op_ids=set())
        assert len(sync_ops) == 1 and sync_ops[0].steam_id == sid2
        applied, skipped = store.complete_sync_batch(db, sync_ops)
        assert (applied, skipped) == (1, 0)
        updated = store.get_by_discord_user(db, "100")
        assert updated is not None
        assert updated.steam_id == sid2
        assert updated.steam_name is None
        assert updated.linked_at != "2025-01-01T00:00:00Z"
        assert store.get_by_steam_id(db, sid1) is None
    finally:
        db.close()


# --- Cog & ConfirmView concurrency, UI hygiene, partial sync, and pagination ---


class _FakeUser:
    def __init__(self, user_id: int):
        self.id = user_id
        self.mention = f"<@{user_id}>"


class _FakeResponseObj:
    def __init__(self):
        self.deferred = False
        self.ephemeral = False
        self.sent: list[tuple[str, dict[str, Any]]] = []
        self.edited: list[tuple[str, dict[str, Any]]] = []

    async def defer(self, *, ephemeral: bool = False) -> None:
        self.deferred = True
        self.ephemeral = ephemeral

    async def send_message(self, content: str, **kwargs: Any) -> None:
        self.sent.append((content, kwargs))

    async def edit_message(self, *, content: str, **kwargs: Any) -> None:
        self.edited.append((content, kwargs))


class _FakeFollowup:
    def __init__(self):
        self.sent: list[tuple[str, dict[str, Any]]] = []
        self.message = AsyncMock()

    async def send(self, content: str, **kwargs: Any) -> Any:
        self.sent.append((content, kwargs))
        return self.message


class _FakeInteraction:
    def __init__(self, user_id: int):
        self.user = _FakeUser(user_id)
        self.response = _FakeResponseObj()
        self.followup = _FakeFollowup()
        self.edits: list[tuple[str, dict[str, Any]]] = []

    async def edit_original_response(self, *, content: str, **kwargs: Any) -> None:
        self.edits.append((content, kwargs))


class _FakeBot:
    def __init__(self, db: Database, owners: set[int] | None = None):
        self.db = db
        self._owners = owners or {1}

    async def is_owner(self, user: Any) -> bool:
        return user.id in self._owners

    def get_channel(self, _cid: int) -> None:
        return None


def _make_cog(tmp_path: Path, api: Any, owners: set[int] | None = None):
    cog_mod = _load_cog_module()
    os.environ["NORTHLAND_API_URL"] = "https://play.northland.gg"
    os.environ["NORTHLAND_API_TOKEN"] = "secret-token-value"
    os.environ.pop("NORTHLAND_LOG_CHANNEL_ID", None)
    db = _fresh_db(tmp_path)
    bot = _FakeBot(db, owners=owners)
    cog = cog_mod.NorthlandCog(bot)  # type: ignore[arg-type]
    cog._api = api
    cog._http = AsyncMock(closed=False)
    return cog_mod, cog, db


def test_cog_validates_api_url_eagerly_at_load(tmp_path: Path) -> None:
    cog_mod = _load_cog_module()
    os.environ["NORTHLAND_API_URL"] = "http://play.northland.gg"
    os.environ["NORTHLAND_API_TOKEN"] = "tok"
    db = _fresh_db(tmp_path)
    try:
        with pytest.raises(ValueError, match="https://"):
            cog_mod.NorthlandCog(_FakeBot(db))  # type: ignore[arg-type]
    finally:
        os.environ["NORTHLAND_API_URL"] = "https://play.northland.gg"
        db.close()


def test_concurrent_confirm_views_never_post_two_distinct_ids(tmp_path: Path) -> None:
    """Concurrent confirm views for one user or shared Steam ID issue at most one POST."""
    started = asyncio.Event()
    release = asyncio.Event()
    posted: list[list[str]] = []

    class _BarrierApi:
        async def add_allowlist_batch(self, ids: list[str]) -> AllowlistBatchResult:
            posted.append(list(ids))
            started.set()
            await release.wait()
            return AllowlistBatchResult(added=len(ids), ids=tuple(ids))

    cog_mod, cog, db = _make_cog(tmp_path, _BarrierApi())

    async def run() -> None:
        sid1 = "76561198000000001"
        sid2 = "76561198000000002"
        sid3 = "76561198000000003"

        v1 = cog_mod._ConfirmJoinView(cog, 100, ResolvedSteamAccount(sid1, "One"))
        v2 = cog_mod._ConfirmJoinView(cog, 100, ResolvedSteamAccount(sid2, "Two"))
        i1 = _FakeInteraction(100)
        i2 = _FakeInteraction(100)
        t1 = asyncio.create_task(v1.confirm_btn.callback(i1))  # type: ignore[arg-type]
        await started.wait()
        # While POST is in flight, view dispatch stays active and controls were disabled on ack.
        assert not v1.is_finished()
        assert len(i1.response.edited) == 1
        assert all(c.disabled for c in v1.children if isinstance(c, discord.ui.Button))

        await v2.confirm_btn.callback(i2)  # type: ignore[arg-type]
        release.set()
        await t1
        assert v1.is_finished()

        assert posted == [[sid1]]
        assert "already in progress" in i2.edits[-1][0]
        assert store.get_by_discord_user(db, "100").steam_id == sid1  # type: ignore[union-attr]

        started.clear()
        release.clear()
        posted.clear()
        v3 = cog_mod._ConfirmJoinView(cog, 200, ResolvedSteamAccount(sid3, "A"))
        v4 = cog_mod._ConfirmJoinView(cog, 300, ResolvedSteamAccount(sid3, "B"))
        i3 = _FakeInteraction(200)
        i4 = _FakeInteraction(300)
        t3 = asyncio.create_task(v3.confirm_btn.callback(i3))  # type: ignore[arg-type]
        await started.wait()
        await v4.confirm_btn.callback(i4)  # type: ignore[arg-type]
        release.set()
        await t3

        assert posted == [[sid3]]
        assert "another Discord account" in i4.edits[-1][0]
        assert store.get_by_steam_id(db, sid3).discord_user_id == "200"  # type: ignore[union-attr]

    try:
        asyncio.run(run())
    finally:
        db.close()


def test_failed_final_write_recovers_without_restart_via_retry_and_sync(tmp_path: Path) -> None:
    """Pass-2 regression #1: lock failure on complete_op must not strand the op until restart."""
    posted: list[list[str]] = []
    db_path = str(tmp_path / "bot.sqlite")
    cog_mod = _load_cog_module()
    os.environ["NORTHLAND_API_URL"] = "https://play.northland.gg"
    os.environ["NORTHLAND_API_TOKEN"] = "tok"
    os.environ.pop("NORTHLAND_LOG_CHANNEL_ID", None)
    db = Database(db_path)
    cogs_dir = Path(__file__).resolve().parent.parent / "ronergate" / "cogs"
    db.bootstrap(cogs_dir)
    locker = Database(db_path)

    class _LockingApi:
        def __init__(self):
            self.hold_lock = True

        async def add_allowlist_batch(self, ids: list[str]) -> AllowlistBatchResult:
            posted.append(list(ids))
            if self.hold_lock:
                # Hold a competing write lock on a second connection so complete_op fails.
                locker.conn.execute("BEGIN IMMEDIATE")
                locker.conn.execute(
                    "INSERT OR REPLACE INTO girldle_config "
                    "(guild_id, channel_id, private, approved, name) "
                    "VALUES ('777', '666', 0, 1, 'LockHolder')"
                )
            return AllowlistBatchResult(added=len(ids), ids=tuple(ids))

    api = _LockingApi()
    bot = _FakeBot(db, owners={1})
    cog = cog_mod.NorthlandCog(bot)  # type: ignore[arg-type]
    cog._api = api
    cog._http = AsyncMock(closed=False)

    orig_step = cog_mod._DB_RETRY_STEP_S
    orig_resolve = cog_mod.resolve_steam_account
    cog_mod._DB_RETRY_STEP_S = 0.005

    async def run() -> None:
        sid = "76561198000000077"
        v = cog_mod._ConfirmJoinView(cog, 800, ResolvedSteamAccount(sid, "LockedUser"))
        i = _FakeInteraction(800)
        await v.confirm_btn.callback(i)  # type: ignore[arg-type]
        assert "could not finish updating the bot database" in i.edits[-1][0]
        # The pending_op_id is still in SQLite, but active_ops no longer contains it!
        stuck = store.get_by_discord_user(db, "800")
        assert stuck is not None and stuck.status == "pending" and stuck.pending_op_id is not None
        assert stuck.pending_op_id not in cog.active_ops

        # Release the competing lock. Without restarting, both /northland join and sync recover!
        locker.conn.execute("COMMIT")
        api.hold_lock = False

        cog_mod.resolve_steam_account = AsyncMock(
            return_value=ResolvedSteamAccount(sid, "LockedUser")
        )
        i_retry = _FakeInteraction(800)
        await cog.join_cmd.callback(cog, i_retry, sid)  # type: ignore[arg-type]
        assert "Confirmed" in i_retry.followup.sent[-1][0]
        recovered = store.get_by_discord_user(db, "800")
        assert recovered is not None and recovered.status == "confirmed"
        assert recovered.pending_op_id is None

        # Also prove /northlandadmin sync recovers a failed final write without restart.
        sid_sync = "76561198000000078"
        api.hold_lock = True
        v2 = cog_mod._ConfirmJoinView(cog, 801, ResolvedSteamAccount(sid_sync, "SyncRecover"))
        i2 = _FakeInteraction(801)
        await v2.confirm_btn.callback(i2)  # type: ignore[arg-type]
        locker.conn.execute("COMMIT")
        api.hold_lock = False

        i_sync = _FakeInteraction(1)
        await cog.admin_sync_cmd.callback(cog, i_sync)  # type: ignore[arg-type]
        row_sync = store.get_by_discord_user(db, "801")
        assert row_sync is not None and row_sync.status == "confirmed"
        assert row_sync.pending_op_id is None

    try:
        asyncio.run(run())
    finally:
        cog_mod._DB_RETRY_STEP_S = orig_step
        cog_mod.resolve_steam_account = orig_resolve
        if locker.conn.in_transaction:
            locker.conn.execute("ROLLBACK")
        locker.close()
        db.close()


def test_failed_sync_preserves_abandoned_override_uncertainty_and_refresh_respects_unlink(
    tmp_path: Path,
) -> None:
    """Pass-3 regressions: failed sync keeps override uncertainty and refresh respects unlink."""
    posted: list[list[str]] = []
    mode = {"action": "lock_on_post"}
    db_path = str(tmp_path / "bot.sqlite")
    cog_mod = _load_cog_module()
    os.environ["NORTHLAND_API_URL"] = "https://play.northland.gg"
    os.environ["NORTHLAND_API_TOKEN"] = "tok"
    os.environ.pop("NORTHLAND_LOG_CHANNEL_ID", None)
    db = Database(db_path)
    cogs_dir = Path(__file__).resolve().parent.parent / "ronergate" / "cogs"
    db.bootstrap(cogs_dir)
    locker = Database(db_path)

    class _Api:
        async def add_allowlist_batch(self, ids: list[str]) -> AllowlistBatchResult:
            posted.append(list(ids))
            if mode["action"] == "lock_on_post":
                locker.conn.execute("BEGIN IMMEDIATE")
                locker.conn.execute(
                    "INSERT INTO girldle_config (guild_id, channel_id, private, approved, name) "
                    "VALUES ('321', '654', 0, 1, 'Lock')"
                )
                return AllowlistBatchResult(added=len(ids), ids=tuple(ids))
            if mode["action"] == "403":
                raise NorthlandApiError(
                    "Northland lobby API returned HTTP 403.",
                    status=403,
                    reason="http_403",
                )
            return AllowlistBatchResult(added=len(ids), ids=tuple(ids))

    bot = _FakeBot(db, owners={1})
    cog = cog_mod.NorthlandCog(bot)  # type: ignore[arg-type]
    cog._api = _Api()
    cog._http = AsyncMock(closed=False)
    orig_step = cog_mod._DB_RETRY_STEP_S
    orig_resolve = cog_mod.resolve_steam_account
    orig_begin = store.begin_self_link
    cog_mod._DB_RETRY_STEP_S = 0.005

    async def run() -> None:
        sid_a = "76561198000000031"
        sid_b = "76561198000000032"
        sid_c = "76561198000000033"

        # Regression 1: Confirmed A -> owner set B succeeds on lobby, fails final DB write.
        op_a = store.begin_self_link(db, "900", sid_a, "UserA")
        store.complete_op(db, op_a)

        cog_mod.resolve_steam_account = AsyncMock(return_value=ResolvedSteamAccount(sid_b, "UserB"))
        i_set_b = _FakeInteraction(1)
        await cog.admin_set_cmd.callback(cog, i_set_b, _FakeUser(900), sid_b)  # type: ignore[arg-type]
        locker.conn.execute("COMMIT")

        # Failed sync (403) must preserve uncertainty for abandoned override B.
        mode["action"] = "403"
        i_sync = _FakeInteraction(1)
        await cog.admin_sync_cmd.callback(cog, i_sync)  # type: ignore[arg-type]
        row = store.get_by_discord_user(db, "900")
        assert row is not None
        assert row.steam_id == sid_a
        assert row.pending_steam_id == sid_b
        assert row.pending_uncertain is True

        # Subsequent owner set C must stop BEFORE any POST!
        posted.clear()
        cog_mod.resolve_steam_account = AsyncMock(return_value=ResolvedSteamAccount(sid_c, "UserC"))
        i_set_c = _FakeInteraction(1)
        await cog.admin_set_cmd.callback(cog, i_set_c, _FakeUser(900), sid_c)  # type: ignore[arg-type]
        assert posted == []
        assert "unresolved pending update" in i_set_c.followup.sent[-1][0]

        # Regression 2: Repeat join hits busy on first begin_self_link attempt, owner unlinks
        # during async backoff, retry must NOT recreate the row or POST to the lobby.
        op_u = store.begin_self_link(db, "901", sid_c, "UserC")
        store.complete_op(db, op_u)
        posted.clear()
        mode["action"] = "ok"
        cog_mod.resolve_steam_account = AsyncMock(return_value=ResolvedSteamAccount(sid_c, "UserC"))

        calls = {"n": 0}

        def _busy_then_unlinked(*args: Any, **kwargs: Any) -> store.ReservedOp:
            calls["n"] += 1
            if calls["n"] == 1:
                store.admin_unlink(db, "901", active_op_ids=cog.active_ops)
                raise sqlite3.OperationalError("database is locked")
            return orig_begin(*args, **kwargs)

        store.begin_self_link = _busy_then_unlinked  # type: ignore[assignment]
        i_join = _FakeInteraction(901)
        await cog.join_cmd.callback(cog, i_join, sid_c)  # type: ignore[arg-type]
        assert calls["n"] == 2
        assert posted == []
        assert store.get_by_discord_user(db, "901") is None
        assert "removed while syncing" in i_join.followup.sent[-1][0]

    try:
        asyncio.run(run())
    finally:
        store.begin_self_link = orig_begin  # type: ignore[assignment]
        cog_mod._DB_RETRY_STEP_S = orig_step
        cog_mod.resolve_steam_account = orig_resolve
        if locker.conn.in_transaction:
            locker.conn.execute("ROLLBACK")
        locker.close()
        db.close()


def test_refused_retry_preserves_prior_uncertainty_and_admin_set_blocks_overwrite(
    tmp_path: Path,
) -> None:
    """Pass-2 regression #2: timeout followed by 403 refusal must NOT erase the pending row."""
    mode = {"action": "timeout"}

    class _ModeApi:
        async def add_allowlist_batch(self, ids: list[str]) -> AllowlistBatchResult:
            if mode["action"] == "timeout":
                raise NorthlandApiError(
                    "Timed out waiting for the Northland lobby API.",
                    status=None,
                    reason="timeout",
                )
            if mode["action"] == "403":
                raise NorthlandApiError(
                    "Northland lobby API returned HTTP 403.",
                    status=403,
                    reason="http_403",
                )
            return AllowlistBatchResult(added=len(ids), ids=tuple(ids))

    cog_mod, cog, db = _make_cog(tmp_path, _ModeApi(), owners={1})
    orig_resolve = cog_mod.resolve_steam_account

    async def run() -> None:
        sid1 = "76561198000000021"
        sid2 = "76561198000000022"
        sid3 = "76561198000000023"

        # Step 1: Uncertain timeout creates a pending row with pending_uncertain=True.
        v = cog_mod._ConfirmJoinView(cog, 501, ResolvedSteamAccount(sid1, "Uncertain"))
        i = _FakeInteraction(501)
        await v.confirm_btn.callback(i)  # type: ignore[arg-type]
        row = store.get_by_discord_user(db, "501")
        assert row is not None and row.status == "pending" and row.pending_uncertain

        # Step 2: Retrying the same ID with a 403 refusal must KEEP the row pending!
        mode["action"] = "403"
        cog_mod.resolve_steam_account = AsyncMock(
            return_value=ResolvedSteamAccount(sid1, "Uncertain")
        )
        i_refused = _FakeInteraction(501)
        await cog.join_cmd.callback(cog, i_refused, sid1)  # type: ignore[arg-type]
        still_there = store.get_by_discord_user(db, "501")
        assert still_there is not None and still_there.status == "pending"
        assert still_there.pending_uncertain is True
        # User still cannot switch to a different Steam ID.
        with pytest.raises(store.LinkConflictError):
            store.check_self_link(db, "501", sid2, active_op_ids=cog.active_ops)

        # Step 3: Admin set to a DIFFERENT ID is refused until reconciled.
        cog_mod.resolve_steam_account = AsyncMock(return_value=ResolvedSteamAccount(sid2, "Other"))
        i_set_other = _FakeInteraction(1)
        await cog.admin_set_cmd.callback(cog, i_set_other, _FakeUser(501), sid2)  # type: ignore[arg-type]
        assert "unresolved pending update" in i_set_other.followup.sent[-1][0]

        # Step 4: Admin unlink reports both current and pending override IDs.
        mode["action"] = "ok"
        cog_mod.resolve_steam_account = AsyncMock(
            return_value=ResolvedSteamAccount(sid1, "Uncertain")
        )
        i_ok = _FakeInteraction(501)
        await cog.join_cmd.callback(cog, i_ok, sid1)  # type: ignore[arg-type]
        assert store.get_by_discord_user(db, "501").status == "confirmed"  # type: ignore[union-attr]

        # Start an uncertain override to sid3, then unlink -> reply names both sid1 and sid3!
        mode["action"] = "timeout"
        cog_mod.resolve_steam_account = AsyncMock(return_value=ResolvedSteamAccount(sid3, "New"))
        i_ov = _FakeInteraction(1)
        await cog.admin_set_cmd.callback(cog, i_ov, _FakeUser(501), sid3)  # type: ignore[arg-type]
        i_un = _FakeInteraction(1)
        await cog.admin_unlink_cmd.callback(cog, i_un, _FakeUser(501))  # type: ignore[arg-type]
        un_msg = i_un.response.sent[-1][0]
        assert sid1 in un_msg and sid3 in un_msg
        assert store.get_by_discord_user(db, "501") is None

    try:
        asyncio.run(run())
    finally:
        cog_mod.resolve_steam_account = orig_resolve
        db.close()


def test_unlink_coordinated_with_inflight_and_sync_never_posts_unlinked_row(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """Pass-2 regression #3: unlinking row 101 during batch 1 prevents batch 2 from posting it."""
    batch1_started = asyncio.Event()
    batch1_release = asyncio.Event()
    posted_batches: list[list[str]] = []

    class _SyncBarrierApi:
        async def add_allowlist_batch(self, ids: list[str]) -> AllowlistBatchResult:
            posted_batches.append(list(ids))
            if len(posted_batches) == 1:
                batch1_started.set()
                await batch1_release.wait()
            return AllowlistBatchResult(added=len(ids), ids=tuple(ids))

    cog_mod, cog, db = _make_cog(tmp_path, _SyncBarrierApi(), owners={1})

    async def run() -> None:
        # Seed 105 users ordered by discord_user_id ("0000".."0104").
        for i in range(105):
            uid = f"{10000 + i}"
            sid = f"76561198000000{i:03d}"
            op = store.begin_self_link(db, uid, sid, f"User{i}")
            store.complete_op(db, op)

        # User 10102 (index 102) is in batch 2; user 10000 (index 0) is in batch 1.
        sid_102 = "76561198000000102"
        i_sync = _FakeInteraction(1)
        sync_task = asyncio.create_task(cog.admin_sync_cmd.callback(cog, i_sync))  # type: ignore[arg-type]
        await batch1_started.wait()

        # Unlinking user 10000 (currently in-flight in batch 1) is refused cleanly.
        i_in_flight = _FakeInteraction(1)
        await cog.admin_unlink_cmd.callback(cog, i_in_flight, _FakeUser(10000))  # type: ignore[arg-type]
        assert "currently in flight" in i_in_flight.response.sent[-1][0]

        # Unlinking user 10102 (not yet in a batch) succeeds during batch 1!
        i_unlink = _FakeInteraction(1)
        await cog.admin_unlink_cmd.callback(cog, i_unlink, _FakeUser(10102))  # type: ignore[arg-type]
        assert "Unlinked" in i_unlink.response.sent[-1][0]

        batch1_release.set()
        await sync_task

        # Batch 2 must NOT contain sid_102, and total synced must be 104!
        assert len(posted_batches) == 2
        assert len(posted_batches[0]) == 100
        assert len(posted_batches[1]) == 4
        assert sid_102 not in posted_batches[1]
        assert "**104**" in i_sync.followup.sent[-1][0]

    with caplog.at_level(logging.WARNING):
        try:
            asyncio.run(run())
        finally:
            db.close()


def test_view_hygiene_wrong_caller_cancel_duplicate_and_timeout(tmp_path: Path) -> None:
    posted: list[list[str]] = []

    class _OkApi:
        async def add_allowlist_batch(self, ids: list[str]) -> AllowlistBatchResult:
            posted.append(list(ids))
            return AllowlistBatchResult(added=len(ids), ids=tuple(ids))

    cog_mod, cog, db = _make_cog(tmp_path, _OkApi())

    async def run() -> None:
        acc = ResolvedSteamAccount("76561198000000099", "ViewUser")

        v = cog_mod._ConfirmJoinView(cog, 100, acc)
        i_wrong = _FakeInteraction(999)
        assert await v.interaction_check(i_wrong) is False  # type: ignore[arg-type]
        assert "Only the person" in i_wrong.response.sent[-1][0]
        assert i_wrong.response.sent[-1][1].get("ephemeral") is True

        # /northland whoami responds ephemerally.
        i_who = _FakeInteraction(100)
        await cog.whoami_cmd.callback(cog, i_who)  # type: ignore[arg-type]
        assert i_who.response.sent[-1][1].get("ephemeral") is True

        i_cancel = _FakeInteraction(100)
        await v.cancel_btn.callback(i_cancel)  # type: ignore[arg-type]
        assert v.is_finished()
        assert i_cancel.response.edited[-1][0] == "Cancelled."
        assert all(c.disabled for c in v.children if isinstance(c, discord.ui.Button))

        i_dup = _FakeInteraction(100)
        await v.confirm_btn.callback(i_dup)  # type: ignore[arg-type]
        assert "already handled" in i_dup.response.sent[-1][0]
        assert posted == []

        v_timeout = cog_mod._ConfirmJoinView(cog, 100, acc)
        msg_mock = AsyncMock()
        v_timeout.message = msg_mock
        await v_timeout.on_timeout()
        assert all(c.disabled for c in v_timeout.children if isinstance(c, discord.ui.Button))
        msg_mock.edit.assert_awaited_once()

    try:
        asyncio.run(run())
    finally:
        db.close()


def test_partial_sync_records_acknowledged_batches_and_list_paginates_under_2000(
    tmp_path: Path,
) -> None:
    batch_calls = {"n": 0}

    class _FailSecondBatchApi:
        async def add_allowlist_batch(self, ids: list[str]) -> AllowlistBatchResult:
            batch_calls["n"] += 1
            if batch_calls["n"] == 2:
                raise NorthlandApiError(
                    "Northland lobby API returned HTTP 503.",
                    status=503,
                    reason="http_503",
                )
            return AllowlistBatchResult(added=len(ids), ids=tuple(ids))

    cog_mod, cog, db = _make_cog(tmp_path, _FailSecondBatchApi(), owners={1})

    async def run() -> None:
        for i in range(105):
            uid = str(1000000000000000000 + i)
            sid = f"76561198000000{i:03d}"
            name = f"*__Player_{i:03d}_Long_Name_Testing_Escapes__*"
            op = store.begin_self_link(db, uid, sid, name)
            store.complete_op(db, op)
        with db.write_transaction() as conn:
            conn.execute("UPDATE northland_allowlist SET synced_at = NULL")

        i_sync = _FakeInteraction(1)
        await cog.admin_sync_cmd.callback(cog, i_sync)  # type: ignore[arg-type]
        reply = i_sync.followup.sent[-1][0]
        assert "100" in reply and "batch 2 failed" in reply

        links = store.list_all_links(db)
        synced_rows = [link for link in links if link.synced_at is not None]
        unsynced_rows = [link for link in links if link.synced_at is None]
        assert len(synced_rows) == 100
        assert len(unsynced_rows) == 5
        # Released batch-2 locks must not leave any pending_op_id stuck.
        assert all(link.pending_op_id is None for link in links)

        pages = cog_mod.format_tester_list_pages(links)
        assert len(pages) >= 5
        for page_text in pages:
            assert len(page_text) < 2000

        i_last = _FakeInteraction(1)
        await cog.admin_list_cmd.callback(cog, i_last, len(pages))  # type: ignore[arg-type]
        last_text, last_kwargs = i_last.response.sent[-1]
        assert last_text == pages[-1]
        assert last_kwargs["allowed_mentions"].to_dict() == discord.AllowedMentions.none().to_dict()

        i_oob = _FakeInteraction(1)
        await cog.admin_list_cmd.callback(cog, i_oob, len(pages) + 1)  # type: ignore[arg-type]
        assert "out of range" in i_oob.response.sent[-1][0]

        many_regions = tuple(
            [RegionStatus(name="default", agents=1, battles=0, capacity=4)]
            + [
                RegionStatus(name=f"region-{i:02d}", agents=2, battles=1, capacity=8)
                for i in range(80)
            ]
            + [RegionStatus(name=None, agents=1, battles=0, capacity=2)]
        )
        msg = cog_mod.format_status_message(
            LobbyStatus(
                players_online=42,
                maintenance=False,
                allowlist=True,
                battles=5,
                regions=many_regions,
            )
        )
        assert len(msg) < 2000
        assert "`default`" in msg
        assert "...and" in msg

        small_msg = cog_mod.format_status_message(
            LobbyStatus(
                players_online=1,
                maintenance=False,
                allowlist=True,
                battles=0,
                regions=(
                    RegionStatus(name="default", agents=1, battles=0, capacity=4),
                    RegionStatus(name=None, agents=1, battles=0, capacity=2),
                ),
            )
        )
        assert "`default`" in small_msg and "(unnamed)" in small_msg

    try:
        asyncio.run(run())
    finally:
        db.close()
