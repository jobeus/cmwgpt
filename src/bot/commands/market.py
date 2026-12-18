"""
Market Game Commands - /resetmarketgame, which wipes the paper-trading game.
"""

import logging

import discord
from discord import app_commands

from src.services.alpaca_service import AlpacaError
from src.services.paper_trading_service import PaperTradeError
from src.utils.async_utils import safe_run
from src.utils.discord_error_utils import safe_defer

logger = logging.getLogger(__name__)


class MarketCommands:
    """Handles the paper-trading game's slash commands."""

    def __init__(self, bot: discord.ext.commands.Bot, *, paper_trading_service):
        self.bot = bot
        self._paper_trading = paper_trading_service

    def setup_commands(self) -> None:
        @self.bot.tree.command(
            name="resetmarketgame",
            description="Wipe the paper-trading game: every player, holding and order (admin only)")
        @app_commands.describe(
            confirm="True to really wipe the game for everyone",
            new_account="True to also move to the next season's Alpaca account (ALPACA_NEXT_API_KEY)")
        @app_commands.default_permissions(administrator=True)
        async def resetmarketgame(interaction: discord.Interaction, confirm: bool, new_account: bool = False):
            if not getattr(interaction.user, "guild_permissions", None) or not interaction.user.guild_permissions.administrator:
                await interaction.response.send_message(
                    "❌ You need administrator permissions to use this command.", ephemeral=True
                )
                return
            if not confirm:
                await interaction.response.send_message("Nothing was reset. Set `confirm` to True to wipe the game.", ephemeral=True)
                return
            if not await safe_defer(interaction, thinking=True):
                return
            await safe_run(interaction, self._handle_reset, interaction, new_account)

    async def _handle_reset(self, interaction: discord.Interaction, new_account: bool = False) -> None:
        logger.warning("[paper] %s asked to reset the game (new_account=%s)", interaction.user.id, new_account)
        try:
            text = await self._paper_trading.reset(new_account=new_account)
        except (AlpacaError, PaperTradeError) as e:
            await interaction.followup.send(f"❌ The game wasn't reset. {e}")
            return
        # A Discord message holds 2,000 characters.
        await interaction.followup.send(text if len(text) <= 2000 else text[:1990] + "…")
