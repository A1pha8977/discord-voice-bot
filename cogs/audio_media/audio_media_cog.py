import logging
from itertools import islice
from pathlib import Path
from typing import TYPE_CHECKING
from urllib.parse import urlparse

import discord
from discord import Member, app_commands
from discord.ext import commands

from cogs.audio_media._internal.songs import Songs
from services.discord_audio_source.audio_file_source import AudioFileSource
from services.voice_manager.errors import VoiceManagerQueueFullError
from services.voice_manager.playback_item import (
    PlaybackPriority,
    PlaybackSpec,
    PlaybackStatus,
)
from services.voice_manager.playback_voice_client import (
    PlaybackVoiceClient,
    get_playback_client,
)

if TYPE_CHECKING:
    from services.bili_audio.bili_audio import BiliAudio

_logger = logging.getLogger(__name__)

_AUDIO_KIND = "audio"

_BILIBILI_HOSTS = ("bilibili.com", "bilibili.tv", "b23.tv", "bili2233.cn")


def _is_bilibili_url(text: str) -> bool:
    """Report whether ``text`` is an HTTP link to a Bilibili page.

    Args:
        text: Text typed by the user, either a sound name or a URL.

    Returns:
        True when the text is an HTTP link whose host belongs to Bilibili, so
        the audio has to be downloaded instead of looked up locally.
    """
    parsed = urlparse(text)
    if parsed.scheme not in {"http", "https"}:
        return False
    host = (parsed.hostname or "").lower()
    return any(
        host == bilibili_host or host.endswith(f".{bilibili_host}")
        for bilibili_host in _BILIBILI_HOSTS
    )


class AudioMediaCog(commands.Cog):
    """Play local sound files and, when it is available, Bilibili audio links."""

    def __init__(self, songs_dir: Path, bili_audio: "BiliAudio | None" = None) -> None:
        """Create the cog and scan the local songs.

        Args:
            songs_dir: Directory holding the local sound files.
            bili_audio: Downloader of the audio behind Bilibili links. Without
                it the cog plays local sounds only and rejects such links.
        """
        self._songs_dir = songs_dir
        self._bili_audio = bili_audio
        self._songs = Songs()
        self._discover_songs()

    async def cog_unload(self) -> None:
        """Remove the downloads that no playback is using."""
        if self._bili_audio is not None:
            self._bili_audio.cleanup()

    @app_commands.command(name="play")
    @app_commands.guild_only()
    async def play(self, interaction: discord.Interaction, song_or_url: str) -> None:
        """Play the local sound ``song_or_url``, or download its Bilibili audio."""
        if (
            not interaction.channel
            or not isinstance(interaction.user, Member)
            or not interaction.guild
        ):
            await interaction.response.send_message(
                f"/{self.play.name} is only available in guild", ephemeral=True
            )
            return
        playback_client = get_playback_client(interaction.guild)
        if playback_client is None:
            await interaction.response.send_message(
                "The bot is not in a voice channel", ephemeral=True
            )
            return
        if _is_bilibili_url(song_or_url):
            if self._bili_audio is None:
                await interaction.response.send_message(
                    "Bilibili playback is not available", ephemeral=True
                )
                return
            await self._play_url(interaction, song_or_url, playback_client)
            return
        if song_or_url not in self._songs.names():
            await interaction.response.send_message(
                f"unknown sound name: {song_or_url}", ephemeral=True
            )
            return
        song_path = self._songs[song_or_url]
        spec = PlaybackSpec(
            kind=_AUDIO_KIND,
            name=f"{interaction.user.display_name}: {song_or_url}",
            priority=PlaybackPriority.LOW,
        )
        await interaction.response.defer(ephemeral=True, thinking=True)
        audio_source: AudioFileSource | None = None
        try:
            audio_source = AudioFileSource(song_path)
            task = playback_client.plan(
                audio_source,
                spec,
                finished_callback=lambda task: _logger.info(
                    "playback finished: playback=%s", task.spec.name
                ),
                failed_callback=lambda task: _logger.error(
                    "playback failed: playback=%s reason=%s",
                    task.spec.name,
                    task.failed_reason(),
                ),
            )
        except (
            VoiceManagerQueueFullError,
            discord.ClientException,
            OSError,
            RuntimeError,
            ValueError,
        ) as error:
            message = "Failed to plan audio."
            if isinstance(error, VoiceManagerQueueFullError):
                message = "The audio queue is full."
            else:
                _logger.exception("Failed to plan audio: playback=%s", spec.name)
            try:
                if audio_source is not None:
                    audio_source.cleanup()
            finally:
                await interaction.edit_original_response(content=message)
            return

        if task.status() == PlaybackStatus.FAILED:
            await interaction.edit_original_response(content="Failed to plan audio.")
            return
        await interaction.edit_original_response(content="Audio planned")

    async def _play_url(
        self,
        interaction: discord.Interaction,
        url: str,
        playback_client: PlaybackVoiceClient,
    ) -> None:
        """Download ``url`` and queue its audio as one playback item.

        A download that fails before the item owns it is deleted, so a rejected
        request leaves nothing behind.
        """
        assert self._bili_audio is not None
        assert interaction.user is not None
        # Imported here so the cog loads even when the downloader is unavailable.
        from services.bili_audio.bili_audio import BiliAudioError

        spec = PlaybackSpec(
            kind=_AUDIO_KIND,
            name=f"{interaction.user.display_name}: {url}",
            priority=PlaybackPriority.LOW,
        )
        await interaction.response.defer(ephemeral=True, thinking=True)
        try:
            audio_source = await self._bili_audio.fetch(url)
        except BiliAudioError as error:
            _logger.warning(
                "Bilibili audio download failed: playback=%s reason=%s",
                spec.name,
                error,
            )
            await interaction.edit_original_response(
                content=f"Failed to download the audio: {error}"
            )
            return
        try:
            task = playback_client.plan(
                audio_source,
                spec,
                finished_callback=lambda task: _logger.info(
                    "playback finished: playback=%s", task.spec.name
                ),
                failed_callback=lambda task: _logger.error(
                    "playback failed: playback=%s reason=%s",
                    task.spec.name,
                    task.failed_reason(),
                ),
            )
        except VoiceManagerQueueFullError:
            audio_source.cleanup()
            await interaction.edit_original_response(content="The audio queue is full.")
            return
        except Exception:
            audio_source.cleanup()
            _logger.exception("Failed to plan audio: playback=%s", spec.name)
            await interaction.edit_original_response(content="Failed to plan audio.")
            return
        if task.status() == PlaybackStatus.FAILED:
            await interaction.edit_original_response(content="Failed to plan audio.")
            return
        await interaction.edit_original_response(content="Audio planned")

    @play.autocomplete(str(play.parameters[0].name))
    async def play_autocomplete(
        self, interaction: discord.Interaction, current: str
    ) -> list[app_commands.Choice[str]]:
        """Suggest up to 25 original names matching a case-insensitive prefix."""
        prefix = current.casefold()
        names = sorted(self._songs.names(), key=lambda name: (name.casefold(), name))
        matches = (name for name in names if name.casefold().startswith(prefix))
        return [
            app_commands.Choice(name=song_name, value=song_name)
            for song_name in islice(matches, 25)
        ]

    @app_commands.command(name="volume_song")
    @app_commands.guild_only()
    async def volume_song(
        self,
        interaction: discord.Interaction,
        volume: app_commands.Range[int, 0, 200] | None = None,
    ) -> None:
        """Show or set the volume of the local audio playback in percent."""
        if (
            not interaction.channel
            or not isinstance(interaction.user, Member)
            or not interaction.guild
        ):
            await interaction.response.send_message(
                f"/{self.volume_song.name} is only available in guild", ephemeral=True
            )
            return
        playback_client = get_playback_client(interaction.guild)
        if playback_client is None:
            await interaction.response.send_message(
                "The bot is not in a voice channel", ephemeral=True
            )
            return
        if volume is None:
            current = playback_client.get_volume(_AUDIO_KIND)
            await interaction.response.send_message(f"Song volume is {current:.0%}")
            return
        playback_client.set_volume(_AUDIO_KIND, volume / 100)
        await interaction.response.send_message(f"Song volume set to {volume}%")

    @app_commands.command(name="songs")
    @app_commands.guild_only()
    async def songs(self, interaction: discord.Interaction) -> None:
        if (
            not interaction.channel
            or not isinstance(interaction.user, Member)
            or not interaction.guild
        ):
            await interaction.response.send_message(
                f"/{self.songs.name} is only available in guild", ephemeral=True
            )
            return
        songs = sorted(self._songs.names())
        if not songs:
            await interaction.response.send_message(
                "no song is available", ephemeral=True
            )
        else:
            await interaction.response.send_message("\n".join(songs), ephemeral=True)

    @app_commands.command(name="reload_songs")
    @app_commands.guild_only()
    async def reload_songs(self, interaction: discord.Interaction) -> None:
        if (
            not interaction.channel
            or not isinstance(interaction.user, Member)
            or not interaction.guild
        ):
            await interaction.response.send_message(
                f"/{self.reload_songs.name} is only available in guild", ephemeral=True
            )
            return
        try:
            self._discover_songs()
        except OSError:
            _logger.exception("Failed to reload songs")
            await interaction.response.send_message(
                "Failed to reload songs.", ephemeral=True
            )
            return
        await interaction.response.send_message("songs reloaded", ephemeral=True)

    def _discover_songs(self) -> None:
        """Replace the catalog after scanning the current readable song files."""
        songs = Songs()
        for file in self._songs_dir.iterdir():
            if file.is_file():
                try:
                    with open(file, "rb") as _:
                        songs[file.stem] = file
                        _logger.info(f"added sound: {file}")
                except OSError:
                    _logger.error(f"can not open file: {file}")
            else:
                _logger.warning(f"unexpected file type: {file}")
        self._songs = songs
