"""Northland self-serve allowlist and server status commands (Antistratégie guild only)."""

from __future__ import annotations

import asyncio
import logging
import os
import sqlite3
from collections.abc import Callable

import aiohttp
import discord
from discord import app_commands
from discord.ext import commands

from ...db import Database
from . import store
from .api import (
    MAX_BATCH_SIZE,
    LobbyStatus,
    NorthlandApiClient,
    NorthlandApiError,
    validate_base_url,
)
from .steam import ResolvedSteamAccount, SteamInputError, resolve_steam_account

log = logging.getLogger(__name__)

_NO_MENTIONS = discord.AllowedMentions.none()
_MAX_DISCORD_CHARS = 1900
_MAX_PERSONA_CHARS = 40
_DB_ASYNC_RETRIES = 5
_DB_RETRY_STEP_S = 0.05


def _require_env(name: str) -> str:
    raw = os.environ.get(name, "").strip()
    if not raw:
        raise RuntimeError(
            f"northland cog requires {name} env var. "
            "If this bot instance does not serve Northland, remove northland from COGS."
        )
    return raw


def _optional_int_env(name: str) -> int | None:
    raw = os.environ.get(name, "").strip()
    return int(raw) if raw else None


def _is_busy_error(err: sqlite3.OperationalError) -> bool:
    msg = str(err).lower()
    return "locked" in msg or "busy" in msg


async def _run_db_write[T](fn: Callable[[], T]) -> T:
    """Run a short BEGIN IMMEDIATE write with bounded non-blocking async retries on lock busy."""
    for attempt in range(_DB_ASYNC_RETRIES):
        try:
            return fn()
        except sqlite3.OperationalError as err:
            if not _is_busy_error(err) or attempt + 1 >= _DB_ASYNC_RETRIES:
                raise
            await asyncio.sleep(_DB_RETRY_STEP_S * (attempt + 1))
    raise AssertionError("unreachable")


_OWNER_GUILD_ID = int(_require_env("OWNER_GUILD_ID"))


def _safe_persona(name: str | None) -> str | None:
    if not name:
        return None
    cleaned = " ".join(name.split())
    if not cleaned:
        return None
    if len(cleaned) > _MAX_PERSONA_CHARS:
        cleaned = cleaned[: _MAX_PERSONA_CHARS - 1] + "…"
    return discord.utils.escape_markdown(cleaned)


def _format_account(account: ResolvedSteamAccount) -> str:
    safe_name = _safe_persona(account.persona_name)
    if safe_name:
        return f"**{safe_name}** (`{account.steam_id}`)"
    return f"`{account.steam_id}`"


def format_status_message(st: LobbyStatus, max_chars: int = _MAX_DISCORD_CHARS) -> str:
    state = "Maintenance (new matches paused)" if st.maintenance else "Online"
    access = "Allowlist open via `/northland join`" if st.allowlist else "Open sign-in"
    lines = [
        f"**Northland Lobby · {state}**",
        (
            f"Players online: **{st.players_online}** · "
            f"Active battles: **{st.battles}** · {access}"
        ),
    ]
    if st.regions:
        prefix = "Regions: "
        parts: list[str] = []
        base_len = len("\n".join(lines)) + 1 + len(prefix)
        omitted = 0
        for idx, r in enumerate(st.regions):
            r_label = f"`{r.name}`" if r.name is not None else "(unnamed)"
            bit = (
                f"{r_label} {r.battles}/{r.capacity} battles "
                f"({r.agents} server{'s' if r.agents != 1 else ''})"
            )
            sep_len = 3 if parts else 0
            remaining_after = len(st.regions) - idx - 1
            reserve = (
                len(f" · ...and {remaining_after + 1} more") if remaining_after > 0 else 0
            )
            used = base_len + sum(len(p) for p in parts) + 3 * max(0, len(parts) - 1)
            if used + sep_len + len(bit) + reserve > max_chars:
                omitted = len(st.regions) - idx
                break
            parts.append(bit)
        if omitted:
            parts.append(f"...and {omitted} more")
        if parts:
            lines.append(prefix + " · ".join(parts))
    return "\n".join(lines)


def format_tester_list_pages(
    links: list[store.AllowlistLink],
    max_chars: int = _MAX_DISCORD_CHARS,
) -> list[str]:
    """Split formatted tester rows across Discord-safe pages without breaking a row."""
    if not links:
        return []
    row_lines: list[str] = []
    for link in links:
        safe_name = _safe_persona(link.steam_name)
        name_part = f" ({safe_name})" if safe_name else ""
        if link.status != "confirmed":
            state = " [pending]"
        elif link.pending_steam_id and link.pending_steam_id != link.steam_id:
            state = f" [pending `{link.pending_steam_id}`]"
        else:
            state = ""
        row_lines.append(f"- <@{link.discord_user_id}> · `{link.steam_id}`{name_part}{state}")

    header_budget = 80
    body_limit = max(200, max_chars - header_budget)
    chunks: list[list[str]] = []
    current: list[str] = []
    current_len = 0
    for line in row_lines:
        extra = len(line) + (1 if current else 0)
        if current and current_len + extra > body_limit:
            chunks.append(current)
            current = [line]
            current_len = len(line)
        else:
            current.append(line)
            current_len += extra
    if current:
        chunks.append(current)

    total_pages = len(chunks)
    pages: list[str] = []
    for page_num, chunk in enumerate(chunks, start=1):
        suffix = f" · page {page_num}/{total_pages}" if total_pages > 1 else ""
        header = f"**Northland allowlist links ({len(links)} total{suffix}):**"
        pages.append("\n".join([header, *chunk]))
    return pages


class _ConfirmJoinView(discord.ui.View):
    def __init__(
        self,
        cog: NorthlandCog,
        user_id: int,
        account: ResolvedSteamAccount,
    ):
        super().__init__(timeout=120.0)
        self._cog = cog
        self._user_id = user_id
        self._account = account
        self._done = False
        self.message: discord.Message | None = None

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self._user_id:
            await interaction.response.send_message(
                "Only the person who ran `/northland join` can confirm this.",
                ephemeral=True,
                allowed_mentions=_NO_MENTIONS,
            )
            return False
        return True

    def _disable_all(self) -> None:
        self._done = True
        for child in self.children:
            if isinstance(child, discord.ui.Button):
                child.disabled = True

    async def on_timeout(self) -> None:
        if self._done:
            return
        self._disable_all()
        if self.message is not None:
            try:
                await self.message.edit(
                    content=(
                        "Confirmation timed out. Run `/northland join` again if you still want "
                        "to link your Steam account."
                    ),
                    view=self,
                    allowed_mentions=_NO_MENTIONS,
                )
            except discord.HTTPException:
                log.debug("Could not edit expired Northland confirmation message")

    async def _safe_edit(self, interaction: discord.Interaction, content: str) -> None:
        try:
            await interaction.edit_original_response(
                content=content,
                view=self,
                allowed_mentions=_NO_MENTIONS,
            )
        except discord.HTTPException:
            log.warning("Could not update Northland confirmation response for %s", self._user_id)

    @discord.ui.button(label="Confirm", style=discord.ButtonStyle.success)
    async def confirm_btn(
        self, interaction: discord.Interaction, _button: discord.ui.Button
    ) -> None:
        if self._done:
            await interaction.response.send_message(
                "That confirmation was already handled.",
                ephemeral=True,
                allowed_mentions=_NO_MENTIONS,
            )
            return
        self._disable_all()
        user_id = str(self._user_id)
        label = _format_account(self._account)

        # Acknowledge and disable the visible controls immediately while keeping view dispatch
        # active until the final edit finishes.
        try:
            await interaction.response.edit_message(
                content=f"Adding {label} to the Northland allowlist...",
                view=self,
                allowed_mentions=_NO_MENTIONS,
            )
        except discord.HTTPException:
            await interaction.response.defer(ephemeral=True)

        op: store.ReservedOp | None = None
        try:
            try:
                op = await _run_db_write(
                    lambda: store.begin_self_link(
                        self._cog.db,
                        user_id,
                        self._account.steam_id,
                        self._account.persona_name,
                        active_op_ids=self._cog.active_ops,
                    )
                )
            except store.LinkConflictError as err:
                await self._safe_edit(interaction, str(err))
                return
            except sqlite3.Error as err:
                log.warning("Northland DB reserve failed for %s: %s", user_id, type(err).__name__)
                await self._safe_edit(
                    interaction,
                    "Database is busy right now. Nothing was sent to the lobby, "
                    "please try again shortly.",
                )
                return

            self._cog.active_ops.add(op.op_id)
            try:
                await self._cog.api.add_allowlist_batch([self._account.steam_id])
            except NorthlandApiError as err:
                log.warning(
                    "Northland allowlist add failed for %s (reason=%s status=%s)",
                    user_id,
                    err.reason,
                    err.status,
                )
                if err.is_definite_refusal:
                    released = False
                    try:
                        released = await _run_db_write(lambda: store.abort_op(self._cog.db, op))
                    except sqlite3.Error as db_err:
                        log.warning(
                            "Northland DB abort failed for %s: %s", user_id, type(db_err).__name__
                        )
                    if released:
                        await self._safe_edit(
                            interaction,
                            f"The Northland lobby refused the request ({err.public_message}). "
                            "Nothing was saved, please try again shortly.",
                        )
                    else:
                        await self._safe_edit(
                            interaction,
                            f"The Northland lobby refused the retry ({err.public_message}), "
                            "but an earlier pending attempt is still held for reconciliation. "
                            "Run `/northland join` with the same Steam ID later or ask an admin.",
                        )
                else:
                    try:
                        await _run_db_write(lambda: store.mark_op_uncertain(self._cog.db, op))
                    except sqlite3.Error as db_err:
                        log.warning(
                            "Northland DB uncertain mark failed for %s: %s",
                            user_id,
                            type(db_err).__name__,
                        )
                    await self._safe_edit(
                        interaction,
                        f"Could not confirm whether the Northland lobby saved {label} "
                        f"({err.public_message}). Your link is held as pending so nothing "
                        "conflicts. Run `/northland join` with the same Steam ID shortly to "
                        "confirm it.",
                    )
                return

            try:
                completed = await _run_db_write(lambda: store.complete_op(self._cog.db, op))
            except sqlite3.Error as err:
                log.warning("Northland DB complete failed for %s: %s", user_id, type(err).__name__)
                await self._safe_edit(
                    interaction,
                    f"Added {label} to the Northland allowlist, but could not finish updating the "
                    "bot database. Run `/northland join` again shortly to sync your record.",
                )
                return

            if completed is None:
                await self._safe_edit(
                    interaction,
                    "Your link changed while confirming. "
                    "Check `/northland whoami` or ask an admin.",
                )
                return

            await self._safe_edit(
                interaction,
                f"Added {label} to the Northland allowlist. You can sign in through Steam now.",
            )
            await self._cog.post_audit_log(f"Allowlist added: <@{self._user_id}> · {label}")
        finally:
            if op is not None:
                self._cog.active_ops.discard(op.op_id)
            self.stop()

    @discord.ui.button(label="Cancel", style=discord.ButtonStyle.secondary)
    async def cancel_btn(
        self, interaction: discord.Interaction, _button: discord.ui.Button
    ) -> None:
        if self._done:
            await interaction.response.send_message(
                "That confirmation was already handled.",
                ephemeral=True,
                allowed_mentions=_NO_MENTIONS,
            )
            return
        self._disable_all()
        await interaction.response.edit_message(
            content="Cancelled.",
            view=self,
            allowed_mentions=_NO_MENTIONS,
        )
        self.stop()


class NorthlandCog(commands.Cog):
    northland = app_commands.Group(
        name="northland",
        description="Northland closed-test access and server status.",
        guild_ids=[_OWNER_GUILD_ID],
    )
    northlandadmin = app_commands.Group(
        name="northlandadmin",
        description="Bot-owner Northland allowlist controls.",
        guild_ids=[_OWNER_GUILD_ID],
    )

    def __init__(self, bot: commands.Bot):
        self.bot = bot
        self.db: Database = bot.db  # type: ignore[attr-defined]
        # Validate URL eagerly at load so a bad URL never fails after reserving a DB row.
        self._api_url = validate_base_url(_require_env("NORTHLAND_API_URL"))
        self._api_token = _require_env("NORTHLAND_API_TOKEN")
        self._log_channel_id = _optional_int_env("NORTHLAND_LOG_CHANNEL_ID")
        self._http: aiohttp.ClientSession | None = None
        self._api: NorthlandApiClient | None = None
        self.active_ops: set[str] = set()
        try:
            released = store.release_stale_in_flight_ops(self.db)
            if released:
                log.info("Released %d stale in-flight Northland allowlist op(s)", released)
        except sqlite3.Error as err:
            log.warning("Could not release stale Northland ops on startup: %s", type(err).__name__)

    @property
    def http(self) -> aiohttp.ClientSession:
        if self._http is None or self._http.closed:
            self._http = aiohttp.ClientSession()
        return self._http

    @property
    def api(self) -> NorthlandApiClient:
        if self._api is None or self._http is None or self._http.closed:
            self._api = NorthlandApiClient(self._api_url, self._api_token, self.http)
        return self._api

    async def cog_unload(self) -> None:
        if self._http is not None and not self._http.closed:
            await self._http.close()

    async def post_audit_log(self, message: str) -> None:
        if self._log_channel_id is None:
            return
        channel = self.bot.get_channel(self._log_channel_id)
        if channel is None:
            try:
                channel = await self.bot.fetch_channel(self._log_channel_id)
            except discord.HTTPException:
                return
        if isinstance(channel, discord.abc.Messageable):
            try:
                await channel.send(message, silent=True, allowed_mentions=_NO_MENTIONS)
            except discord.HTTPException:
                log.warning("Failed to post Northland audit log to %s", self._log_channel_id)

    @northland.command(
        name="join",
        description="Link your Steam account and add it to the Northland allowlist.",
    )
    @app_commands.describe(
        steam="Your 17-digit Steam ID64 or Steam community profile URL",
    )
    async def join_cmd(self, interaction: discord.Interaction, steam: str) -> None:
        await interaction.response.defer(ephemeral=True)
        try:
            account = await resolve_steam_account(steam, self.http)
        except SteamInputError as err:
            await interaction.followup.send(str(err), ephemeral=True, allowed_mentions=_NO_MENTIONS)
            return

        user_id = str(interaction.user.id)
        try:
            existing = store.check_self_link(
                self.db, user_id, account.steam_id, active_op_ids=self.active_ops
            )
        except store.LinkConflictError as err:
            await interaction.followup.send(str(err), ephemeral=True, allowed_mentions=_NO_MENTIONS)
            return
        except sqlite3.Error as err:
            log.warning("Northland DB read failed for %s: %s", user_id, type(err).__name__)
            await interaction.followup.send(
                "Database is busy right now. Please try again shortly.",
                ephemeral=True,
                allowed_mentions=_NO_MENTIONS,
            )
            return

        label = _format_account(account)
        if existing is not None:
            op: store.ReservedOp | None = None
            try:
                op = await _run_db_write(
                    lambda: store.begin_self_link(
                        self.db,
                        user_id,
                        account.steam_id,
                        account.persona_name,
                        active_op_ids=self.active_ops,
                        require_existing=True,
                    )
                )
            except store.LinkConflictError as err:
                await interaction.followup.send(
                    str(err), ephemeral=True, allowed_mentions=_NO_MENTIONS
                )
                return
            except sqlite3.Error as err:
                log.warning(
                    "Northland DB refresh reserve failed for %s: %s", user_id, type(err).__name__
                )
                await interaction.followup.send(
                    "Database is busy right now. Please try again shortly.",
                    ephemeral=True,
                    allowed_mentions=_NO_MENTIONS,
                )
                return

            self.active_ops.add(op.op_id)
            try:
                try:
                    await self.api.add_allowlist_batch([account.steam_id])
                except NorthlandApiError as err:
                    log.warning(
                        "Northland allowlist re-sync failed for %s (reason=%s status=%s)",
                        user_id,
                        err.reason,
                        err.status,
                    )
                    try:
                        if err.is_definite_refusal:
                            await _run_db_write(lambda: store.abort_op(self.db, op))
                        else:
                            await _run_db_write(lambda: store.mark_op_uncertain(self.db, op))
                    except sqlite3.Error as db_err:
                        log.warning(
                            "Northland DB cleanup failed for %s: %s",
                            user_id,
                            type(db_err).__name__,
                        )
                    state_word = (
                        "pending for" if existing.status != "confirmed" else "already linked to"
                    )
                    await interaction.followup.send(
                        f"{label} is {state_word} your Discord account, "
                        f"but the lobby could not confirm sync right now ({err.public_message}).",
                        ephemeral=True,
                        allowed_mentions=_NO_MENTIONS,
                    )
                    return

                try:
                    completed = await _run_db_write(lambda: store.complete_op(self.db, op))
                except sqlite3.Error as err:
                    log.warning(
                        "Northland DB refresh complete failed for %s: %s",
                        user_id,
                        type(err).__name__,
                    )
                    await interaction.followup.send(
                        f"Lobby confirmed {label}, but the bot database was busy. "
                        "Run `/northland join` again shortly to finish saving.",
                        ephemeral=True,
                        allowed_mentions=_NO_MENTIONS,
                    )
                    return
            finally:
                self.active_ops.discard(op.op_id)

            if completed is None:
                await interaction.followup.send(
                    "Your link changed while syncing. Check `/northland whoami` or ask an admin.",
                    ephemeral=True,
                    allowed_mentions=_NO_MENTIONS,
                )
                return

            if existing.status != "confirmed":
                await interaction.followup.send(
                    f"Confirmed {label} on the Northland allowlist. "
                    "You can sign in through Steam now.",
                    ephemeral=True,
                    allowed_mentions=_NO_MENTIONS,
                )
                await self.post_audit_log(f"Allowlist confirmed: <@{user_id}> · {label}")
                return

            await interaction.followup.send(
                f"{label} is already linked to your Discord account and on the Northland "
                "allowlist.",
                ephemeral=True,
                allowed_mentions=_NO_MENTIONS,
            )
            return

        view = _ConfirmJoinView(self, interaction.user.id, account)
        note = (
            ""
            if account.persona_name
            else "\n(Could not fetch the Steam profile name right now, double-check the ID.)"
        )
        msg = await interaction.followup.send(
            f"Link Steam account {label} to your Discord account and add it to the Northland "
            f"allowlist? You can only link one Steam account.{note}",
            view=view,
            wait=True,
            ephemeral=True,
            allowed_mentions=_NO_MENTIONS,
        )
        view.message = msg

    @northland.command(
        name="whoami",
        description="Show the Steam ID linked to your Discord account.",
    )
    async def whoami_cmd(self, interaction: discord.Interaction) -> None:
        try:
            link = store.get_by_discord_user(self.db, str(interaction.user.id))
        except sqlite3.Error as err:
            log.warning(
                "Northland whoami DB read failed for %s: %s",
                interaction.user.id,
                type(err).__name__,
            )
            await interaction.response.send_message(
                "Database is busy right now. Try again shortly.",
                ephemeral=True,
                allowed_mentions=_NO_MENTIONS,
            )
            return
        if link is None:
            await interaction.response.send_message(
                "No Steam account linked yet. Run `/northland join` with your Steam ID "
                "or profile URL.",
                ephemeral=True,
                allowed_mentions=_NO_MENTIONS,
            )
            return
        safe_name = _safe_persona(link.steam_name)
        name_part = f"**{safe_name}** · " if safe_name else ""
        if link.status != "confirmed":
            await interaction.response.send_message(
                f"Pending Steam account: {name_part}`{link.steam_id}` "
                "(not yet confirmed with the lobby). "
                "Run `/northland join` with the same Steam ID to retry.",
                ephemeral=True,
                allowed_mentions=_NO_MENTIONS,
            )
            return
        pending_note = (
            f" (override to `{link.pending_steam_id}` pending confirmation)"
            if link.pending_steam_id and link.pending_steam_id != link.steam_id
            else ""
        )
        await interaction.response.send_message(
            f"Linked Steam account: {name_part}`{link.steam_id}` "
            f"(since {link.linked_at}).{pending_note}",
            ephemeral=True,
            allowed_mentions=_NO_MENTIONS,
        )

    @northland.command(
        name="status",
        description="Show live Northland server population and regions.",
    )
    async def status_cmd(self, interaction: discord.Interaction) -> None:
        await interaction.response.defer()
        try:
            st = await self.api.get_status()
        except NorthlandApiError as err:
            log.warning(
                "Northland status check failed (reason=%s status=%s)",
                err.reason,
                err.status,
            )
            await interaction.followup.send(
                "Could not reach the Northland lobby right now.",
                allowed_mentions=_NO_MENTIONS,
            )
            return

        await interaction.followup.send(
            format_status_message(st),
            allowed_mentions=_NO_MENTIONS,
        )

    @northlandadmin.command(
        name="set",
        description="Link or replace a Discord user's Steam ID and push it to the allowlist.",
    )
    @app_commands.describe(
        user="Discord member to update",
        steam="17-digit Steam ID64 or Steam community profile URL",
    )
    async def admin_set_cmd(
        self,
        interaction: discord.Interaction,
        user: discord.User,
        steam: str,
    ) -> None:
        if not await self.bot.is_owner(interaction.user):
            await interaction.response.send_message("Owner only.", allowed_mentions=_NO_MENTIONS)
            return
        await interaction.response.defer()
        try:
            account = await resolve_steam_account(steam, self.http)
        except SteamInputError as err:
            await interaction.followup.send(str(err), allowed_mentions=_NO_MENTIONS)
            return

        try:
            op = await _run_db_write(
                lambda: store.begin_admin_set(
                    self.db,
                    str(user.id),
                    account.steam_id,
                    account.persona_name,
                    active_op_ids=self.active_ops,
                )
            )
        except store.LinkConflictError as err:
            await interaction.followup.send(str(err), allowed_mentions=_NO_MENTIONS)
            return
        except sqlite3.Error as err:
            log.warning(
                "Northland admin set DB reserve failed for %s: %s", user.id, type(err).__name__
            )
            await interaction.followup.send(
                "Database is busy right now. Nothing was sent to the lobby.",
                allowed_mentions=_NO_MENTIONS,
            )
            return

        label = _format_account(account)
        self.active_ops.add(op.op_id)
        try:
            try:
                await self.api.add_allowlist_batch([account.steam_id])
            except NorthlandApiError as err:
                log.warning(
                    "Northland admin set API failed for %s (reason=%s status=%s)",
                    user.id,
                    err.reason,
                    err.status,
                )
                if err.is_definite_refusal:
                    released = False
                    try:
                        released = await _run_db_write(lambda: store.abort_op(self.db, op))
                    except sqlite3.Error as db_err:
                        log.warning(
                            "Northland admin set DB abort failed for %s: %s",
                            user.id,
                            type(db_err).__name__,
                        )
                    if released:
                        await interaction.followup.send(
                            f"Lobby refused the update ({err.public_message}). "
                            "Existing record unchanged.",
                            allowed_mentions=_NO_MENTIONS,
                        )
                    else:
                        await interaction.followup.send(
                            f"Lobby refused the retry ({err.public_message}), but an earlier "
                            "uncertain reservation is kept pending reconciliation.",
                            allowed_mentions=_NO_MENTIONS,
                        )
                else:
                    try:
                        await _run_db_write(lambda: store.mark_op_uncertain(self.db, op))
                    except sqlite3.Error as db_err:
                        log.warning(
                            "Northland admin set DB uncertain mark failed for %s: %s",
                            user.id,
                            type(db_err).__name__,
                        )
                    await interaction.followup.send(
                        f"Could not confirm whether the lobby saved {label} "
                        f"({err.public_message}). The change is held as pending. "
                        "Retry `/northlandadmin set` or run `/northlandadmin sync`.",
                        allowed_mentions=_NO_MENTIONS,
                    )
                return

            try:
                completed = await _run_db_write(lambda: store.complete_op(self.db, op))
            except sqlite3.Error as err:
                log.warning(
                    "Northland admin set DB complete failed for %s: %s",
                    user.id,
                    type(err).__name__,
                )
                await interaction.followup.send(
                    f"Lobby confirmed {label}, but the bot database was busy. "
                    "Retry `/northlandadmin set` or run `/northlandadmin sync` shortly.",
                    allowed_mentions=_NO_MENTIONS,
                )
                return
        finally:
            self.active_ops.discard(op.op_id)

        if completed is None:
            await interaction.followup.send(
                "The target record changed while updating. Check `/northlandadmin list`.",
                allowed_mentions=_NO_MENTIONS,
            )
            return

        prev_note = (
            f" (replaced `{op.previous_steam_id}`, remove the old ID on the lobby if you want it "
            "revoked)"
            if op.previous_steam_id and op.previous_steam_id != account.steam_id
            else ""
        )
        await interaction.followup.send(
            f"Linked <@{user.id}> to {label} and added to allowlist.{prev_note}",
            allowed_mentions=_NO_MENTIONS,
        )
        await self.post_audit_log(f"Allowlist set by owner: <@{user.id}> · {label}{prev_note}")

    @northlandadmin.command(
        name="unlink",
        description="Remove a Discord user's Steam link from ROnergate's database.",
    )
    async def admin_unlink_cmd(
        self, interaction: discord.Interaction, user: discord.User
    ) -> None:
        if not await self.bot.is_owner(interaction.user):
            await interaction.response.send_message("Owner only.", allowed_mentions=_NO_MENTIONS)
            return
        try:
            removed = await _run_db_write(
                lambda: store.admin_unlink(
                    self.db, str(user.id), active_op_ids=self.active_ops
                )
            )
        except store.LinkConflictError as err:
            await interaction.response.send_message(str(err), allowed_mentions=_NO_MENTIONS)
            return
        except sqlite3.Error as err:
            log.warning("Northland unlink DB failed for %s: %s", user.id, type(err).__name__)
            await interaction.response.send_message(
                "Database is busy right now. Try again shortly.",
                allowed_mentions=_NO_MENTIONS,
            )
            return

        if removed is None:
            await interaction.response.send_message(
                f"<@{user.id}> had no linked Steam account.",
                allowed_mentions=_NO_MENTIONS,
            )
            return

        pending_extra = (
            f" and pending override `{removed.pending_steam_id}`"
            if removed.pending_steam_id and removed.pending_steam_id != removed.steam_id
            else ""
        )
        await interaction.response.send_message(
            f"Unlinked <@{user.id}> (`{removed.steam_id}`{pending_extra}). "
            "Run `admin allowlist remove` on the lobby if you also want to revoke access.",
            allowed_mentions=_NO_MENTIONS,
        )
        await self.post_audit_log(
            f"Allowlist unlinked by owner: <@{user.id}> · `{removed.steam_id}`{pending_extra}"
        )

    @northlandadmin.command(
        name="sync",
        description="Push every saved Steam ID in ROnergate to the lobby allowlist.",
    )
    async def admin_sync_cmd(self, interaction: discord.Interaction) -> None:
        if not await self.bot.is_owner(interaction.user):
            await interaction.response.send_message("Owner only.", allowed_mentions=_NO_MENTIONS)
            return
        await interaction.response.defer()

        seen_users: set[str] = set()
        applied_total = 0
        skipped_total = 0
        total_newly_added = 0
        batch_num = 0

        while True:
            try:
                ops, skipped_active = await _run_db_write(
                    lambda: store.begin_sync_batch(
                        self.db, seen_users, MAX_BATCH_SIZE, active_op_ids=self.active_ops
                    )
                )
            except sqlite3.Error as err:
                log.warning("Northland sync DB reserve failed: %s", type(err).__name__)
                await interaction.followup.send(
                    f"Database is busy during sync (already synced **{applied_total}**).",
                    allowed_mentions=_NO_MENTIONS,
                )
                return

            skipped_total += skipped_active
            if not ops:
                break

            batch_num += 1
            batch_ids = [op.steam_id for op in ops]
            for op in ops:
                self.active_ops.add(op.op_id)
            try:
                try:
                    res = await self.api.add_allowlist_batch(batch_ids)
                except NorthlandApiError as err:
                    log.warning(
                        "Northland sync batch %d failed (reason=%s status=%s)",
                        batch_num,
                        err.reason,
                        err.status,
                    )
                    try:
                        await _run_db_write(
                            lambda batch=ops: store.release_sync_batch(self.db, batch)
                        )
                    except sqlite3.Error as db_err:
                        log.warning(
                            "Northland sync DB release failed: %s", type(db_err).__name__
                        )
                    if applied_total > 0:
                        await interaction.followup.send(
                            f"Synced **{applied_total}** Steam ID(s), then batch {batch_num} "
                            f"failed ({err.public_message}). "
                            "Run `/northlandadmin sync` again to finish.",
                            allowed_mentions=_NO_MENTIONS,
                        )
                    else:
                        await interaction.followup.send(
                            f"Sync failed ({err.public_message}).",
                            allowed_mentions=_NO_MENTIONS,
                        )
                    return

                try:
                    applied, skipped_changed = await _run_db_write(
                        lambda batch=ops: store.complete_sync_batch(self.db, batch)
                    )
                except sqlite3.Error as err:
                    log.warning("Northland sync DB complete failed: %s", type(err).__name__)
                    await interaction.followup.send(
                        f"Batch {batch_num} succeeded on the lobby, but the bot database was "
                        "busy. Run `/northlandadmin sync` again shortly to finish saving.",
                        allowed_mentions=_NO_MENTIONS,
                    )
                    return
                applied_total += applied
                skipped_total += skipped_changed
                total_newly_added += res.added
            finally:
                for op in ops:
                    self.active_ops.discard(op.op_id)

        if applied_total == 0 and skipped_total == 0:
            await interaction.followup.send(
                "No Steam IDs stored to sync.",
                allowed_mentions=_NO_MENTIONS,
            )
            return

        skip_note = (
            f" ({skipped_total} skipped due to concurrent updates)"
            if skipped_total > 0
            else ""
        )
        await interaction.followup.send(
            f"Synced **{applied_total}** Steam ID(s) to the Northland lobby allowlist "
            f"(**{total_newly_added}** newly added).{skip_note}",
            allowed_mentions=_NO_MENTIONS,
        )

    @northlandadmin.command(
        name="list",
        description="List linked Northland testers stored in ROnergate.",
    )
    @app_commands.describe(page="Page number (default 1)")
    async def admin_list_cmd(
        self, interaction: discord.Interaction, page: app_commands.Range[int, 1, 1000] = 1
    ) -> None:
        if not await self.bot.is_owner(interaction.user):
            await interaction.response.send_message("Owner only.", allowed_mentions=_NO_MENTIONS)
            return
        try:
            links = store.list_all_links(self.db)
        except sqlite3.Error as err:
            log.warning("Northland list DB read failed: %s", type(err).__name__)
            await interaction.response.send_message(
                "Database is busy right now. Try again shortly.",
                allowed_mentions=_NO_MENTIONS,
            )
            return
        if not links:
            await interaction.response.send_message(
                "No testers linked yet.",
                allowed_mentions=_NO_MENTIONS,
            )
            return
        pages = format_tester_list_pages(links)
        if page > len(pages):
            noun = "is" if len(pages) == 1 else "are"
            plural = "" if len(pages) == 1 else "s"
            await interaction.response.send_message(
                f"Page {page} is out of range (there {noun} {len(pages)} page{plural}).",
                allowed_mentions=_NO_MENTIONS,
            )
            return
        await interaction.response.send_message(
            pages[page - 1],
            allowed_mentions=_NO_MENTIONS,
        )
