"""Northland closed-test allowlist and server status cog."""

from __future__ import annotations

from discord.ext import commands


async def setup(bot: commands.Bot) -> None:
    from .cog import NorthlandCog

    await bot.add_cog(NorthlandCog(bot))
