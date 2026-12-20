"""
Register slash commands for the bot.
"""

import logging

import discord
from discord import app_commands

from utils.sanitization import contains_prohibited_minor_content

logger = logging.getLogger(__name__)


def register_slash_commands(bot: discord.AutoShardedClient):
    """Register all slash commands to the bot's CommandTree."""
    
    @bot.tree.command(name="status", description="Check the system status of the bot and its AI backends.")
    async def status_slash(interaction: discord.Interaction):
        from bot.commands.handlers import build_status_embed
        # Defer response since health checks might take a few seconds
        await interaction.response.defer()

        try:
            embed = await build_status_embed(bot.config, bot)
        except Exception as e:
            logger.exception(f"Error building status embed: {e}")
            await interaction.followup.send("❌ Couldn't collect system status right now.")
            return

        await interaction.followup.send(embed=embed)

    @bot.tree.command(name="draw", description="Generate an image using the current Stable Diffusion model.")
    @app_commands.describe(prompt="What do you want to see?")
    async def draw_slash(interaction: discord.Interaction, prompt: str):
        from bot.commands.handlers import PROHIBITED_REFUSAL, queue_image_request

        await interaction.response.defer(ephemeral=True, thinking=True)

        if contains_prohibited_minor_content(prompt):
            logger.warning(f"Refused prohibited /draw prompt from user {interaction.user.id}")
            await interaction.followup.send(PROHIBITED_REFUSAL, ephemeral=True)
            return

        channel = interaction.channel
        if not bot.can_respond_in(channel, interaction.user.id):
            await interaction.followup.send("🚫 I can't draw here.", ephemeral=True)
            return

        is_safe, reason = bot.sanitizer.check_safety(prompt)
        if not is_safe:
            logger.warning(f"Unsafe /draw prompt from {interaction.user.id}: {reason}")
            refusal = (
                PROHIBITED_REFUSAL if reason == "PROHIBITED_CONTENT"
                else "⚠️ I can't process that prompt."
            )
            await interaction.followup.send(refusal, ephemeral=True)
            return

        try:
            error = await queue_image_request(
                channel=channel,
                author=interaction.user,
                guild=interaction.guild,
                command=f"!draw {prompt}",
            )
        except discord.HTTPException as e:
            logger.error(f"Failed to queue /draw request: {e}")
            error = "❌ I couldn't post in this channel."

        await interaction.followup.send(
            error or "🎨 Your image request is queued.", ephemeral=True
        )
