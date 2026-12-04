import logging
from itertools import islice
from math import sqrt
from pathlib import Path
from urllib.parse import urlparse

import discord
from discord import Member, app_commands
from discord.ext import commands

from cogs.audio_media._internal.songs import Songs
from services.bili_audio.bili_audio import BiliAudio, BiliAudioError, BiliAudioTrack
from services.discord_audio_source.audio_file_source import AudioFileSource
from services.voice_manager.errors import VoiceManagerQueueFullError
from services.voice_manager.playback_item import (
    PlaybackHandle,
    PlaybackPriority,
    PlaybackSpec,
    PlaybackStatus,
)
from services.voice_manager.playback_voice_client import (
    PlaybackVoiceClient,
    get_playback_client,
)

_logger = logging.getLogger(__name__)

_AUDIO_KIND = "audio"

_PLAYING_MARK = "\u25b6\ufe0f"
_PAUSED_MARK = "\u23f8\ufe0f"
_EMPTY_QUEUE = "The queue is empty"
_TRUNCATED_MARK = "\u2026"

_CODE_FENCE = "```"
_MESSAGE_MAX_LENGTH = 2000
_BODY_MAX_LENGTH = _MESSAGE_MAX_LENGTH - 2 * len(_CODE_FENCE) - 2
"""Characters left for the lines once the reply wraps them in a code block."""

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


def _queue_lines(playbacks: list[PlaybackHandle]) -> list[str]:
    """Return one line per playback, numbered by the order it plays.

    The first playback is marked when it plays or is paused. A playback that
    only waits keeps its own position without a mark, so the queue starts at the
    first entry that still has to start.

    Args:
        playbacks: Playbacks of the guild, in the order they play.

    Returns:
        The lines that fit a code block. The last line is a truncated mark when
        the playbacks do not all fit.
    """
    lines: list[str] = []
    length = 0
    for index, playback in enumerate(playbacks, start=1):
        mark = _mark_of(index, playback.status())
        line = f"{mark} {index}. {playback.spec.name}"
        if length + len(line) + 1 > _BODY_MAX_LENGTH:
            lines.append(_TRUNCATED_MARK)
            break
        lines.append(line)
        length += len(line) + 1
    return lines


def _mark_of(index: int, status: PlaybackStatus) -> str:
    """Return the mark that comes before the line of one playback.

    Args:
        index: Position of the playback, starting at 1.
        status: State of the playback.

    Returns:
        The playing or paused mark for the first playback, and two spaces for
        every other line. The mark renders two columns wide, so the numbers of
        every line start at the same column once the line format adds its own
        space.
    """
    if index == 1 and status is PlaybackStatus.PLAYING:
        return f"{_PLAYING_MARK}"
    if index == 1 and status is PlaybackStatus.PAUSED:
        return f"{_PAUSED_MARK}"
    return "  "


def _track_metadata(track: BiliAudioTrack) -> dict[str, str]:
    """Return the display data of a downloaded Bilibili track.

    Args:
        track: Track whose video information is described.

    Returns:
        Text values for the queue display, leaving out whatever yt-dlp did not
        report.
    """
    metadata = {"title": track.title, "video_id": track.video_id}
    if track.uploader is not None:
        metadata["uploader"] = track.uploader
    if track.duration is not None:
        metadata["duration"] = f"{track.duration:.0f}"
    return metadata


def _volume_multiplier(percent: int) -> float:
    """Return the source multiplier of a volume percentage.

    Below 100 percent the ratio is squared, because the amplitude of a source
    follows the square of the loudness it produces; above it the ratio stays
    linear, since squaring a boost would exceed the 2.0 limit of the playback
    client.

    Args:
        percent: Volume as typed by the user, between 0 and 200.

    Returns:
        The multiplier handed to ``PlaybackVoiceClient.set_volume``.
    """
    ratio = percent / 100
    return ratio if percent >= 100 else ratio**2


def _volume_percent(multiplier: float) -> int:
    """Return the percentage that ``_volume_multiplier`` turns into ``multiplier``.

    Args:
        multiplier: Volume stored by the playback client.

    Returns:
        The percentage shown to the user, rounded to the nearest whole number.
    """
    if multiplier < 1.0:
        return round(sqrt(multiplier) * 100)
    return round(multiplier * 100)


class AudioMediaCog(commands.Cog):
    """Play local sound files and the audio of Bilibili links."""

    def __init__(self, songs_dir: Path, bili_audio: BiliAudio) -> None:
        """Create the cog and scan the local songs.

        Args:
            songs_dir: Directory holding the local sound files.
            bili_audio: Downloader of the audio behind Bilibili links.
        """
        self._songs_dir = songs_dir
        self._bili_audio = bili_audio
        self._songs = Songs()
        self._discover_songs()

    async def cog_unload(self) -> None:
        """Remove the downloads that no playback is using."""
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
        assert interaction.user is not None

        await interaction.response.defer(ephemeral=True, thinking=True)
        try:
            track = await self._bili_audio.fetch(url)
        except BiliAudioError as error:
            _logger.warning(
                "Bilibili audio download failed: url=%s reason=%s", url, error
            )
            await interaction.edit_original_response(
                content=f"Failed to download the audio: {error}"
            )
            return
        spec = PlaybackSpec(
            kind=_AUDIO_KIND,
            name=f"{interaction.user.display_name}: {track.title}",
            priority=PlaybackPriority.LOW,
            metadata=_track_metadata(track),
        )
        _logger.info(
            "Bilibili audio downloaded: playback=%s uploader=%s video_id=%s",
            spec.name,
            track.uploader,
            track.video_id,
        )
        try:
            task = playback_client.plan(
                track.source,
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
            track.source.cleanup()
            await interaction.edit_original_response(content="The audio queue is full.")
            return
        except Exception:
            track.source.cleanup()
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
            percent = _volume_percent(playback_client.get_volume(_AUDIO_KIND))
            await interaction.response.send_message(f"Song volume is {percent}%")
            return
        playback_client.set_volume(_AUDIO_KIND, _volume_multiplier(volume))
        await interaction.response.send_message(f"Song volume set to {volume}%")

    @app_commands.command(name="playing")
    @app_commands.guild_only()
    async def playing(self, interaction: discord.Interaction) -> None:
        """Show the playbacks of the guild in the order they play."""
        if (
            not interaction.channel
            or not isinstance(interaction.user, Member)
            or not interaction.guild
        ):
            await interaction.response.send_message(
                f"/{self.playing.name} is only available in guild", ephemeral=True
            )
            return
        playback_client = get_playback_client(interaction.guild)
        if playback_client is None:
            await interaction.response.send_message(
                "The bot is not in a voice channel", ephemeral=True
            )
            return
        lines = _queue_lines(playback_client.playbacks())
        if not lines:
            await interaction.response.send_message(_EMPTY_QUEUE, ephemeral=True)
            return
        body = "\n".join(lines)
        await interaction.response.send_message(
            f"{_CODE_FENCE}\n{body}\n{_CODE_FENCE}", ephemeral=True
        )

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
