import logging
import os
import discord
from discord.ext import commands
from dotenv import load_dotenv
from db import Database
from cogs.autorole import AutoRole
from cogs.logger import Logger
from cogs.loggerserver import LoggerServer
from cogs.general import General
from cogs.music import Music, MusicAccessDenied

logger = logging.getLogger(__name__)

load_dotenv(os.getenv("ENV_FILE", "config/.env"))
TOKEN = os.getenv("DISCORD_TOKEN")

intents = discord.Intents.default()
intents.members = True
intents.message_content = True
intents.voice_states = True
intents.guilds = True

class AutoRoleBot(commands.Bot):
    def __init__(self):
        super().__init__(command_prefix="!", intents=intents)
        self.db = Database()

    async def setup_hook(self):
        await self.db.setup()
        await self.add_cog(AutoRole(self))
        await self.add_cog(Logger(self))
        await self.add_cog(LoggerServer(self))
        await self.add_cog(General(self))
        await self.add_cog(Music(self))
        
        self.tree.on_error = self.on_app_command_error

        # Глобальная синхронизация команд
        try:
            global_synced = await self.tree.sync()
            print(f"🌍 Synced global commands: {len(global_synced)}")
        except Exception as e:
            print(f"❌ Failed to sync global commands: {e}")
    
    async def on_app_command_error(self, interaction: discord.Interaction, error: discord.app_commands.AppCommandError):
        if isinstance(error, discord.app_commands.CheckFailure):
            message = (
                str(error) if isinstance(error, MusicAccessDenied)
                else "❌ You do not have administrator permissions for this command."
            )
            try:
                if interaction.response.is_done():
                    await interaction.followup.send(message, ephemeral=True)
                else:
                    await interaction.response.send_message(message, ephemeral=True)
                return
            except discord.HTTPException as exc:
                error = exc

        command = getattr(interaction.command, "qualified_name", "unknown")
        cause = getattr(error, "original", error)
        if isinstance(cause, discord.NotFound) and cause.code == 10062:
            age = (discord.utils.utcnow() - interaction.created_at).total_seconds()
            logger.warning("Unknown interaction (10062) for /%s, age=%.2fs", command, age)
            return

        logger.error("Command /%s failed", command, exc_info=error)

bot = AutoRoleBot()
@bot.event
async def on_ready():
    print(f"✅ Bot is started: {bot.user}")
    print('Creator intNeo for intNeo Production server.')
    activity = discord.Activity(type=discord.ActivityType.listening, name="/help")
    await bot.change_presence(status=discord.Status.online, activity=activity)
@bot.event
async def on_guild_join(guild):
    print(f"✅ Bot joined new guild: {guild.name} ({guild.id})")

if not TOKEN:
    raise RuntimeError(
        "DISCORD_TOKEN is not set. Check config/.env or ENV_FILE path."
    )
bot.run(TOKEN)