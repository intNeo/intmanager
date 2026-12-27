import asyncio
import shutil
import tempfile
import threading
from pathlib import Path
import discord
import yt_dlp

from discord import app_commands
from discord.ext import commands


YDL_OPTIONS = {
    "format": "bestaudio/best",
    "noplaylist": True,
    "quiet": True,
    "default_search": "ytsearch",
    "source_address": "0.0.0.0",

    "js_runtimes": {
        "node": {"path": "/usr/local/bin/node"},
    },

    "extractor_args": {
        "youtube": {
            "player_client": ["default", "web_embedded"],
        },
    },
}

FFMPEG_OPTIONS = {
    "options": "-vn",
}


class MusicAccessDenied(app_commands.CheckFailure):
    """A user-facing music access restriction."""


class MusicTrack:
    def __init__(self, title, url, webpage_url, requester):
        self.title = title
        self.url = webpage_url
        self.local_dir = None
        self.local_path = None
        self.webpage_url = webpage_url
        self.requester = requester


class Music(commands.GroupCog, name="music"):
    def __init__(self, bot):
        self.bot = bot
        self.ydl_options = dict(YDL_OPTIONS)
        cookies_file = Path(__file__).resolve().parent.parent / "config" / "cookies.txt"
        if cookies_file.is_file():
            self.ydl_options["cookiefile"] = str(cookies_file)
            print("🍪 YouTube cookies enabled for yt-dlp.")
        else:
            print("ℹ️ config/cookies.txt not found; continuing without YouTube cookies.")
        self.queues = {}
        self.current = {}
        self.repeat = {}
        self.db = bot.db
        self._players = {}
        self._actions = {}
        self._downloads = {}
        self._closed = False
        self._ydl_lock = threading.Lock()

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.guild is None:
            raise MusicAccessDenied("❌ Music commands can only be used in a server.")

        # Configuration stays accessible to admins from any channel or role.
        if interaction.command.name in {"add", "delete", "show", "role", "unrole"}:
            return True

        # Acknowledge repeat before the database checks and before toggling state.
        if interaction.command.name == "repeat":
            try:
                await interaction.response.defer(ephemeral=True)
            except discord.HTTPException as exc:
                # Checks run outside the command callback's exception wrapper.
                raise app_commands.CommandInvokeError(interaction.command, exc) from exc

        channel_id = await self.db.get_music_channel(interaction.guild.id)
        role_id = await self.db.get_music_role(interaction.guild.id)
        if channel_id and interaction.channel_id != channel_id:
            channel = interaction.guild.get_channel(channel_id)
            if channel is None:
                raise MusicAccessDenied(
                    "❌ The configured music channel was deleted. Ask an administrator "
                    "to update /music add or remove it with /music delete."
                )
            raise MusicAccessDenied(f"❌ Use music commands in {channel.mention}.")
        if role_id and not any(role.id == role_id for role in interaction.user.roles):
            role = interaction.guild.get_role(role_id)
            if role is None:
                raise MusicAccessDenied(
                    "❌ The configured music role was deleted. Ask an administrator "
                    "to update /music role or remove it with /music unrole."
                )
            raise MusicAccessDenied(f"❌ You need {role.mention} to use music commands.")
        return True

    async def get_music_text_channel(self, guild: discord.Guild, fallback_channel):
        channel_id = await self.db.get_music_channel(guild.id)

        if not channel_id:
            return fallback_channel

        channel = guild.get_channel(channel_id)

        if not channel:
            return fallback_channel

        return channel
    
    def get_queue(self, guild_id):
        if guild_id not in self.queues:
            self.queues[guild_id] = asyncio.Queue()
        return self.queues[guild_id]

    async def search_track(self, query, requester):
        loop = asyncio.get_running_loop()

        def extract():
            with self._ydl_lock, yt_dlp.YoutubeDL(self.ydl_options) as ydl:
                return ydl.extract_info(query, download=False)

        data = await loop.run_in_executor(None, extract)

        if "entries" in data:
            data = data["entries"][0]

        return MusicTrack(
            title=data.get("title", "Unknown title"),
            url=data.get("webpage_url", query),
            webpage_url=data.get("webpage_url", query),
            requester=requester,
        )

    async def ensure_voice(self, interaction: discord.Interaction):
        if not interaction.user.voice or not interaction.user.voice.channel:
            await interaction.followup.send(
                "❌ You must be in a voice channel.",
                ephemeral=True,
            )
            return None

        voice_channel = interaction.user.voice.channel
        voice_client = interaction.guild.voice_client

        try:
            if voice_client and voice_client.is_connected():
                if voice_client.channel != voice_channel:
                    await voice_client.move_to(voice_channel)
            else:
                if voice_client:
                    await voice_client.disconnect(force=True)

                await voice_channel.connect(
                    timeout=45,
                    reconnect=True,
                    self_deaf=True,
                )

        except TimeoutError:
            await interaction.followup.send(
                "❌ Voice connection timed out. Try again or change the voice region.",
                ephemeral=True,
            )
            return None

        except Exception as exc:
            await interaction.followup.send(
                f"❌ Failed to connect to voice: `{exc}`",
                ephemeral=True,
            )
            return None

        return interaction.guild.voice_client
    
    def _cleanup_track(self, track):
        if track.local_dir:
            shutil.rmtree(track.local_dir, ignore_errors=True)
        track.local_dir = None
        track.local_path = None

    async def _download_track(self, guild_id, track):
        cancelled = threading.Event()
        self._downloads[guild_id] = cancelled

        def download():
            directory = tempfile.mkdtemp(prefix="intmanager-audio-")
            def progress(_status):
                if cancelled.is_set():
                    raise RuntimeError("Download cancelled")
            options = dict(self.ydl_options)
            options.update({
                "outtmpl": str(Path(directory) / "audio.%(ext)s"),
                "progress_hooks": [progress],
                "retries": 3,
                "fragment_retries": 3,
                "socket_timeout": 20,
                "match_filter": lambda info, **kwargs: "Live streams are not supported" if info.get("is_live") else None,
                "http_chunk_size": 1024 * 1024,
            })
            try:
                with self._ydl_lock, yt_dlp.YoutubeDL(options) as ydl:
                    info = ydl.extract_info(track.webpage_url, download=True)
                    if info.get("is_live"):
                        raise RuntimeError("Live streams are not supported by file playback")
                    filename = ydl.prepare_filename(info)
                if cancelled.is_set():
                    raise RuntimeError("Download cancelled")
                if not Path(filename).is_file():
                    raise RuntimeError("Downloaded audio file not found")
                return directory, filename
            except BaseException:
                shutil.rmtree(directory, ignore_errors=True)
                raise

        worker = asyncio.create_task(asyncio.to_thread(download))
        try:
            track.local_dir, track.local_path = await asyncio.shield(worker)
        except asyncio.CancelledError:
            cancelled.set()
            def dispose(task):
                if not task.cancelled():
                    try:
                        directory, _ = task.result()
                        shutil.rmtree(directory, ignore_errors=True)
                    except Exception:
                        pass
            worker.add_done_callback(dispose)
            raise
        finally:
            if self._downloads.get(guild_id) is cancelled:
                self._downloads.pop(guild_id, None)

    async def _notify(self, guild, fallback, **kwargs):
        channel = await self.get_music_text_channel(guild, fallback)
        if channel:
            try:
                await channel.send(**kwargs)
            except discord.HTTPException:
                pass

    async def play_next(self, interaction_or_guild, text_channel):
        guild = getattr(interaction_or_guild, "guild", interaction_or_guild)
        task = self._players.get(guild.id)
        if self._closed or (task and not task.done()):
            return
        self._players[guild.id] = asyncio.create_task(self._player(guild, text_channel))

    async def _player(self, guild, text_channel):
        guild_id = guild.id
        track = None
        voice = None
        try:
            queue = self.get_queue(guild_id)
            while not queue.empty() and not self._closed:
                voice = guild.voice_client
                if not voice or not voice.is_connected():
                    break
                track = queue.get_nowait()
                queue.task_done()
                self.current[guild_id] = track
                self._actions[guild_id] = None
                try:
                    await self._download_track(guild_id, track)
                    while True:
                        if self._actions.get(guild_id) == "skip":
                            break
                        voice = guild.voice_client
                        if not voice or not voice.is_connected():
                            return
                        finished = asyncio.get_running_loop().create_future()
                        loop = asyncio.get_running_loop()
                        def finish(error, finished=finished):
                            if not finished.done():
                                finished.set_result(error)
                        def after(error, loop=loop, finish=finish):
                            loop.call_soon_threadsafe(finish, error)
                        source = discord.FFmpegPCMAudio(track.local_path, **FFMPEG_OPTIONS)
                        try:
                            voice.play(source, after=after)
                        except BaseException:
                            source.cleanup()
                            raise
                        embed = discord.Embed(
                            title="🎶 Now playing",
                            description=f"[{track.title}]({track.webpage_url})",
                            color=discord.Color.green(),
                        )
                        embed.add_field(name="Requested by", value=track.requester.mention)
                        await self._notify(guild, text_channel, embed=embed)
                        error = await finished
                        action = self._actions.pop(guild_id, None)
                        if error:
                            raise error
                        if action == "skip":
                            break
                        if action == "replay" or self.repeat.get(guild_id, False):
                            continue
                        break
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    if self._actions.get(guild_id) != "skip":
                        print(f"Music preparation/playback failed ({guild_id}): {type(exc).__name__}")
                        await self._notify(
                            guild, text_channel,
                            content=f"❌ Could not prepare or play **{track.title}**. Skipping track.",
                        )
                finally:
                    self._cleanup_track(track)
                    if self.current.get(guild_id) is track:
                        self.current.pop(guild_id, None)
                    track = None
        finally:
            if voice and (voice.is_playing() or voice.is_paused()):
                voice.stop()
            if track:
                self._cleanup_track(track)
            self.current.pop(guild_id, None)
            self._actions.pop(guild_id, None)
            if self._players.get(guild_id) is asyncio.current_task():
                self._players.pop(guild_id, None)

    async def _stop_player(self, guild):
        guild_id = guild.id
        self.repeat.pop(guild_id, None)
        cancelled = self._downloads.get(guild_id)
        if cancelled:
            cancelled.set()
        task = self._players.get(guild_id)
        if task and not task.done():
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass
        queue = self.get_queue(guild_id)
        while not queue.empty():
            queue.get_nowait()
            queue.task_done()
        voice = guild.voice_client
        if voice:
            voice.stop()

    @commands.Cog.listener()
    async def on_voice_state_update(self, member, before, after):
        if member.id == self.bot.user.id and before.channel and after.channel is None:
            await self._stop_player(member.guild)

    async def cog_unload(self):
        self._closed = True
        for cancelled in self._downloads.values():
            cancelled.set()
        tasks = list(self._players.values())
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)

    @app_commands.command(name="add", description="Set music text channel")
    @app_commands.describe(channel="Text channel for music messages")
    @app_commands.checks.has_permissions(administrator=True)
    async def add(self, interaction: discord.Interaction, channel: discord.TextChannel):
        await self.db.set_music_channel(interaction.guild.id, channel.id)

        await interaction.response.send_message(
            f"✅ Music channel set to {channel.mention}",
            ephemeral=True,
        )


    @app_commands.command(name="delete", description="Remove music text channel")
    @app_commands.checks.has_permissions(administrator=True)
    async def delete(self, interaction: discord.Interaction):
        await self.db.delete_music_channel(interaction.guild.id)

        await interaction.response.send_message(
            "🗑️ Music channel removed.",
            ephemeral=True,
        )


    @app_commands.command(name="role", description="Set the role allowed to use music commands")
    @app_commands.describe(role="Required music role (not assigned automatically)")
    @app_commands.checks.has_permissions(administrator=True)
    async def set_role(self, interaction: discord.Interaction, role: discord.Role):
        await self.db.set_music_role(interaction.guild.id, role.id)
        await interaction.response.send_message(
            f"✅ Music role set to {role.mention}.", ephemeral=True,
        )

    @app_commands.command(name="unrole", description="Remove the music role restriction")
    @app_commands.checks.has_permissions(administrator=True)
    async def unset_role(self, interaction: discord.Interaction):
        await self.db.del_music_role(interaction.guild.id)
        await interaction.response.send_message("🗑️ Music role restriction removed.", ephemeral=True)

    @app_commands.command(name="show", description="Show current music channel and role restrictions")
    @app_commands.checks.has_permissions(administrator=True)
    async def show(self, interaction: discord.Interaction):
        channel_id = await self.db.get_music_channel(interaction.guild.id)
        role_id = await self.db.get_music_role(interaction.guild.id)
        channel = interaction.guild.get_channel(channel_id) if channel_id else None
        role = interaction.guild.get_role(role_id) if role_id else None
        channel_text = (channel.mention if channel else "Deleted channel — update or remove restriction") if channel_id else "Any channel"
        role_text = (role.mention if role else "Deleted role — update or remove restriction") if role_id else "Everyone"
        await interaction.response.send_message(
            f"🎵 Music channel: {channel_text}\n🎫 Music role: {role_text}\n"
            "When both are configured, both restrictions apply.", ephemeral=True,
        )

    @app_commands.command(name="play", description="Play music from YouTube URL or search query")
    @app_commands.describe(query="YouTube URL or search query")
    async def play(self, interaction: discord.Interaction, query: str):
        await interaction.response.defer()

        voice_client = await self.ensure_voice(interaction)
        if not voice_client:
            return

        try:
            track = await self.search_track(query, interaction.user)
        except Exception as exc:
            await interaction.followup.send(
                f"❌ Failed to load track: `{exc}`",
                ephemeral=True,
            )
            return

        queue = self.get_queue(interaction.guild.id)
        await queue.put(track)

        await interaction.followup.send(
            f"✅ Added to queue: **{track.title}**",
            ephemeral=True
        )

        voice_client = interaction.guild.voice_client

        if voice_client and not voice_client.is_playing() and not voice_client.is_paused():
            await self.play_next(interaction, interaction.channel)

    @app_commands.command(name="pause", description="Pause current track")
    async def pause(self, interaction: discord.Interaction):
        voice = interaction.guild.voice_client

        if not voice or not voice.is_playing():
            await interaction.response.send_message(
                "❌ Nothing is playing.",
                ephemeral=True,
            )
            return

        voice.pause()
        await interaction.response.send_message(
                "⏸️ Playback paused.",
                ephemeral=True
            )

    @app_commands.command(name="resume", description="Resume current track")
    async def resume(self, interaction: discord.Interaction):
        voice = interaction.guild.voice_client

        if not voice or not voice.is_paused():
            await interaction.response.send_message(
                "❌ Playback is not paused.",
                ephemeral=True,
            )
            return

        voice.resume()
        await interaction.response.send_message(
                "▶️ Playback resumed.",
                ephemeral=True
            )

    @app_commands.command(name="skip", description="Skip current track")
    async def skip(self, interaction: discord.Interaction):
        guild_id = interaction.guild.id
        if guild_id not in self.current:
            await interaction.response.send_message("❌ Nothing is playing.", ephemeral=True)
            return
        self._actions[guild_id] = "skip"
        cancelled = self._downloads.get(guild_id)
        if cancelled:
            cancelled.set()
        voice = interaction.guild.voice_client
        if voice and (voice.is_playing() or voice.is_paused()):
            voice.stop()
        await interaction.response.send_message("⏭️ Track skipped.", ephemeral=True)

    @app_commands.command(name="stop", description="Stop playback and clear queue")
    async def stop(self, interaction: discord.Interaction):
        await interaction.response.defer(ephemeral=True)
        await self._stop_player(interaction.guild)
        voice = interaction.guild.voice_client
        if voice:
            await voice.disconnect()
        await interaction.followup.send("⏹️ Playback stopped and queue cleared.", ephemeral=True)

    @app_commands.command(name="queue", description="Show current music queue")
    async def queue(self, interaction: discord.Interaction):
        queue = self.get_queue(interaction.guild.id)

        if queue.empty():
            await interaction.response.send_message(
                "📭 Queue is empty.",
                ephemeral=True,
            )
            return

        tracks = list(queue._queue)

        description = "\n".join(
            f"`{index + 1}.` [{track.title}]({track.webpage_url}) — {track.requester.mention}"
            for index, track in enumerate(tracks[:10])
        )

        if len(tracks) > 10:
            description += f"\n\nAnd **{len(tracks) - 10}** more..."

        embed = discord.Embed(
            title="🎵 Music queue",
            description=description,
            color=discord.Color.blurple(),
        )

        await interaction.response.send_message(
            embed=embed,
            ephemeral=True
        )

    @app_commands.command(name="nowplaying", description="Show current track")
    async def nowplaying(self, interaction: discord.Interaction):
        track = self.current.get(interaction.guild.id)

        if not track:
            await interaction.response.send_message(
                "❌ Nothing is playing.",
                ephemeral=True,
            )
            return

        embed = discord.Embed(
            title="🎶 Now playing",
            description=f"[{track.title}]({track.webpage_url})",
            color=discord.Color.green(),
        )
        embed.add_field(name="Requested by", value=track.requester.mention, inline=True)

        await interaction.response.send_message(
            embed=embed,
            ephemeral=True
        )

    @app_commands.command(name="repeat", description="Toggle repeat for current track")
    async def repeat(self, interaction: discord.Interaction):
        guild_id = interaction.guild.id

        if not self.current.get(guild_id):
            await interaction.edit_original_response(content="❌ Nothing is playing.")
            return

        self.repeat[guild_id] = not self.repeat.get(guild_id, False)
        status = "enabled" if self.repeat[guild_id] else "disabled"

        await interaction.edit_original_response(content=f"🔁 Repeat is now **{status}**.")


    @app_commands.command(name="replay", description="Restart current track")
    async def replay(self, interaction: discord.Interaction):
        voice = interaction.guild.voice_client
        guild_id = interaction.guild.id

        if not voice or not self.current.get(guild_id):
            await interaction.response.send_message(
                "❌ Nothing is playing.",
                ephemeral=True,
            )
            return

        if not (voice.is_playing() or voice.is_paused()):
            await interaction.response.send_message("⏳ Track is still downloading.", ephemeral=True)
            return
        self._actions[guild_id] = "replay"
        voice.stop()

        await interaction.response.send_message(
            f"🔄 Restarting: **{self.current[guild_id].title}**",
            ephemeral=True,
        )

async def setup(bot):
    await bot.add_cog(Music(bot))
