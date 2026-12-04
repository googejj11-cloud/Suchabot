import asyncio
import json
import os
import random
import re
import shutil
import time
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, replace
from typing import Optional
from urllib.parse import parse_qs, urlparse

import aiohttp
import discord
from discord import app_commands

MaxPlaylist = 50
MaxQueue = 200
MaxPendingSuggestions = 3
SuggestionsPerPage = 4
PanelRefreshSeconds = 10
UserAgent = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/130.0 Safari/537.36"
LinkDomains = (
    "youtube.com", "youtu.be", "soundcloud.com", "bandcamp.com", "vimeo.com",
    "twitch.tv", "mixcloud.com", "audiomack.com",
)
BaseDir = os.path.dirname(os.path.abspath(__file__))

bot = None
db = None
Color = None
TrustedIds = set()
players = {}
session = None
executor = ThreadPoolExecutor(max_workers=1)


class MusicError(Exception):
    pass


@dataclass
class Track:
    title: str
    artist: str = ""
    album: str = ""
    duration: int = 0
    cover: str = ""
    page_url: str = ""
    source_url: str = ""
    requester_id: int = 0


def clip(text, limit):
    return text if len(text) <= limit else text[: limit - 1] + "…"


def make_embed(description, title=None):
    return discord.Embed(title=title, description=description, color=Color)


def format_time(seconds):
    seconds = max(0, int(seconds))
    hours, rest = divmod(seconds, 3600)
    minutes, secs = divmod(rest, 60)
    return f"{hours}:{minutes:02}:{secs:02}" if hours else f"{minutes}:{secs:02}"


def progress_bar(progress, need, width=12):
    filled = min(width, int(width * progress / need)) if need else 0
    return "▰" * filled + "▱" * (width - filled)


def host_matches(host, domain):
    return host == domain or host.endswith("." + domain)


def clean_title(title):
    title = re.sub(
        r"[\(\[][^\)\]]*(official|video|audio|lyric|visuali[sz]er|remaster|hd|4k)[^\)\]]*[\)\]]",
        "", title, flags=re.IGNORECASE,
    )
    title = re.sub(r"\s+(feat\.?|ft\.?)\s.*$", "", title, flags=re.IGNORECASE)
    return title.strip(" -|") or title


async def get_session():
    global session
    if session is None or session.closed:
        session = aiohttp.ClientSession(headers={"User-Agent": UserAgent})
    return session


async def fetch_text(url, params=None, timeout=10):
    client = await get_session()
    try:
        async with client.get(url, params=params, timeout=aiohttp.ClientTimeout(total=timeout)) as response:
            if response.status != 200:
                raise MusicError(f"That service answered with error {response.status}.")
            return await response.text()
    except (aiohttp.ClientError, asyncio.TimeoutError):
        raise MusicError("I couldn't reach that service. Try again in a moment.")


async def fetch_json(url, params=None, timeout=10):
    try:
        return json.loads(await fetch_text(url, params, timeout))
    except json.JSONDecodeError:
        raise MusicError("That service sent back something I couldn't read.")


def deno_path():
    try:
        from deno import find_deno_bin

        return str(find_deno_bin())
    except (ImportError, OSError):
        return shutil.which("deno")


def ytdl_options(flat):
    options = {
        "format": "bestaudio[acodec=opus]/bestaudio/best",
        "quiet": True,
        "no_warnings": False,
        "noplaylist": not flat,
        "playlistend": MaxPlaylist,
        "extract_flat": "in_playlist" if flat else False,
        "socket_timeout": 15,
        "source_address": "0.0.0.0",
        "cachedir": False,
    }
    cookies = os.path.join(BaseDir, "cookies.txt")
    if os.path.exists(cookies):
        options["cookiefile"] = cookies
    deno = deno_path()
    if deno:
        options["js_runtimes"] = {"deno": {"path": deno}}
    return options


def extract_blocking(query, flat):
    import yt_dlp

    with yt_dlp.YoutubeDL(ytdl_options(flat)) as ytdl:
        return ytdl.extract_info(query, download=False)


async def extract(query, flat=False):
    loop = asyncio.get_running_loop()
    try:
        info = await loop.run_in_executor(executor, extract_blocking, query, flat)
    except Exception as error:
        print(f"yt-dlp error for {query!r}: {error}")
        raise MusicError("I couldn't load that. It may be private, age restricted or blocked.")
    if not info:
        raise MusicError("Nothing was found.")
    return info


def track_from_entry(entry):
    url = entry.get("webpage_url") or entry.get("url") or ""
    thumbnails = entry.get("thumbnails") or []
    cover = entry.get("thumbnail") or (thumbnails[-1].get("url") if thumbnails else "")
    artists = entry.get("artists") or []
    artist = ", ".join(artists) or entry.get("artist") or entry.get("uploader") or entry.get("channel") or ""
    return Track(
        title=entry.get("track") or entry.get("title") or "Unknown title",
        artist=artist.removesuffix(" - Topic"),
        album=entry.get("album") or "",
        duration=int(entry.get("duration") or 0),
        cover=cover or "",
        page_url=url,
        source_url=url,
    )


def deezer_track(data, album=None):
    album = album or data.get("album") or {}
    return Track(
        title=data.get("title") or "Unknown title",
        artist=(data.get("artist") or {}).get("name", ""),
        album=album.get("title", ""),
        duration=int(data.get("duration") or 0),
        cover=album.get("cover_big") or album.get("cover_medium") or "",
        page_url=data.get("link") or "",
    )


async def deezer_get(path, params=None, timeout=10):
    data = await fetch_json(f"https://api.deezer.com/{path}", params, timeout)
    if data.get("error"):
        raise MusicError("Deezer couldn't find that.")
    return data


async def from_deezer(kind, item_id):
    data = await deezer_get(f"{kind}/{item_id}")
    if kind == "track":
        return [deezer_track(data)]
    tracks = await deezer_get(f"{kind}/{item_id}/tracks", {"limit": MaxPlaylist})
    album = data if kind == "album" else None
    return [deezer_track(item, album) for item in tracks.get("data", [])]


def find_entity(node):
    if isinstance(node, dict):
        entity = node.get("entity")
        if isinstance(entity, dict) and (entity.get("name") or entity.get("title")):
            return entity
        children = node.values()
    elif isinstance(node, list):
        children = node
    else:
        return None
    for child in children:
        found = find_entity(child)
        if found:
            return found
    return None


def best_image(entity):
    images = ((entity.get("visualIdentity") or {}).get("image")
              or (entity.get("coverArt") or {}).get("sources") or [])
    if not images:
        return ""
    return max(images, key=lambda i: i.get("maxWidth") or i.get("width") or 0).get("url", "")


def parse_spotify_page(html, kind, item_id):
    match = re.search(r'<script id="__NEXT_DATA__"[^>]*>(.*?)</script>', html, re.DOTALL)
    entity = find_entity(json.loads(match[1])) if match else None
    if not entity:
        raise MusicError("I couldn't read that Spotify link. Make sure it's public.")
    name = entity.get("name") or entity.get("title")
    cover = best_image(entity)
    link = f"https://open.spotify.com/{kind}/{item_id}"
    if kind == "track":
        artists = ", ".join(a.get("name", "") for a in entity.get("artists") or []) or entity.get("subtitle", "")
        return [Track(
            title=name, artist=artists, duration=int((entity.get("duration") or 0) / 1000),
            cover=cover, page_url=link,
        )]
    tracks = []
    for item in (entity.get("trackList") or [])[:MaxPlaylist]:
        if not item.get("title"):
            continue
        track_id = str(item.get("uri", "")).rsplit(":", 1)[-1]
        tracks.append(Track(
            title=item["title"],
            artist=(item.get("subtitle") or "").replace("\xa0", " "),
            album=name if kind == "album" else "",
            duration=int((item.get("duration") or 0) / 1000),
            cover=cover if kind == "album" else "",
            page_url=f"https://open.spotify.com/track/{track_id}" if track_id else link,
        ))
    return tracks


async def from_spotify(url):
    if urlparse(url).hostname in ("spotify.link", "spotify.app.link"):
        client = await get_session()
        try:
            async with client.get(url, timeout=aiohttp.ClientTimeout(total=10)) as response:
                url = str(response.url)
        except (aiohttp.ClientError, asyncio.TimeoutError):
            raise MusicError("I couldn't open that Spotify short link.")
    match = re.search(r"(track|album|playlist)[/:]([A-Za-z0-9]{10,})", url)
    if not match:
        raise MusicError("Only Spotify songs, albums and playlists work.")
    kind, item_id = match[1], match[2]
    html = await fetch_text(f"https://open.spotify.com/embed/{kind}/{item_id}")
    return parse_spotify_page(html, kind, item_id)


async def from_apple(url):
    parsed = urlparse(url)
    song_id = parse_qs(parsed.query).get("i", [None])[0]
    match = re.search(r"/(album|song)/(?:[^/]+/)?(\d+)", parsed.path)
    if not match:
        raise MusicError("Only Apple Music songs and albums work, not playlists.")
    country = parsed.path.strip("/").split("/")[0]
    params = {"id": song_id or match[2], "entity": "song", "limit": MaxPlaylist}
    if len(country) == 2:
        params["country"] = country
    data = await fetch_json("https://itunes.apple.com/lookup", params)
    return [Track(
        title=item.get("trackName", "Unknown title"),
        artist=item.get("artistName", ""),
        album=item.get("collectionName", ""),
        duration=int(item.get("trackTimeMillis", 0) / 1000),
        cover=item.get("artworkUrl100", "").replace("100x100", "600x600"),
        page_url=item.get("trackViewUrl", url),
    ) for item in data.get("results", []) if item.get("wrapperType") == "track"][:MaxPlaylist]


async def load_tracks(query):
    query = query.strip().strip("<>")
    if query.startswith("dz:") and query[3:].isdigit():
        tracks = await from_deezer("track", query[3:])
    elif re.match(r"https?://", query, re.IGNORECASE):
        host = (urlparse(query).hostname or "").lower()
        if host_matches(host, "spotify.com") or host in ("spotify.link", "spotify.app.link"):
            tracks = await from_spotify(query)
        elif host_matches(host, "deezer.com"):
            match = re.search(r"/(track|album|playlist)/(\d+)", query)
            if not match:
                raise MusicError("Use a full Deezer song, album or playlist link.")
            tracks = await from_deezer(match[1], match[2])
        elif host_matches(host, "music.apple.com"):
            tracks = await from_apple(query)
        elif any(host_matches(host, domain) for domain in LinkDomains):
            try:
                info = await extract(query, flat=True)
            except MusicError:
                if not (host_matches(host, "youtube.com") or host == "youtu.be"):
                    raise
                return [await youtube_title_track(query)]
            entries = info.get("entries")
            if entries is None:
                tracks = [track_from_entry(info)]
            else:
                tracks = [
                    track_from_entry(e) for e in list(entries)[:MaxPlaylist]
                    if e and e.get("title") not in ("[Private video]", "[Deleted video]")
                ]
        else:
            raise MusicError("I don't support links from that site.")
    else:
        info = await extract(f"ytsearch1:{query}", flat=True)
        tracks = [track_from_entry(e) for e in list(info.get("entries") or [])[:1]]
    if not tracks:
        raise MusicError("I couldn't find any songs there.")
    return tracks


async def youtube_title_track(url):
    data = await fetch_json("https://www.youtube.com/oembed", {"url": url, "format": "json"})
    return Track(
        title=data.get("title") or "Unknown title",
        artist=data.get("author_name", "").removesuffix(" - Topic"),
        cover=data.get("thumbnail_url", ""),
        page_url=url,
        source_url=url,
    )


def pick_match(entries, duration):
    entries = [e for e in entries if e]
    if not entries:
        raise MusicError("I couldn't find that song on YouTube.")
    if duration:
        for entry in entries:
            if entry.get("duration") and abs(entry["duration"] - duration) <= 8:
                return entry
    return entries[0]


async def enrich(track):
    if track.cover and track.album:
        return
    try:
        data = await deezer_get(
            "search", {"q": f"{track.artist.split(',')[0]} {clean_title(track.title)}", "limit": 1}, timeout=4,
        )
    except MusicError:
        return
    if not data.get("data"):
        return
    found = deezer_track(data["data"][0])
    if track.duration and abs(found.duration - track.duration) > 8:
        return
    track.album = track.album or found.album
    track.cover = found.cover or track.cover


async def youtube_stream(track):
    url = track.source_url
    if not url:
        info = await extract(f"ytsearch5:{track.artist} {track.title} audio", flat=True)
        url = pick_match(list(info.get("entries") or []), track.duration).get("url")
    info = await extract(url)
    if info.get("entries"):
        info = list(info["entries"])[0]
    return url, info


def is_preview(info):
    return "preview" in f"{info.get('format_id', '')} {info.get('url', '')}"


async def soundcloud_stream(track):
    title = clean_title(track.title)
    artist = "" if " - " in title else track.artist.split(",")[0]
    results = await extract(f"scsearch8:{artist} {title}".strip(), flat=True)
    entries = [e for e in results.get("entries") or [] if e and e.get("url")]
    if track.duration:
        entries.sort(key=lambda e: abs((e.get("duration") or 0) - track.duration))
    for entry in entries[:5]:
        try:
            info = await extract(entry["url"])
        except MusicError:
            continue
        length = info.get("duration") or 0
        if not info.get("url") or is_preview(info):
            continue
        if track.duration and abs(length - track.duration) > 15:
            continue
        if not track.duration and length < 45:
            continue
        return entry["url"], info
    raise MusicError("YouTube is blocking me and I couldn't find a full copy on SoundCloud.")


async def resolve_stream(track):
    try:
        url, info = await youtube_stream(track)
    except MusicError:
        url, info = await soundcloud_stream(track)
        print(f"Music: using SoundCloud for {track.title!r}: {url}")
    if not info.get("url"):
        raise MusicError("I couldn't get audio for that song.")
    found = track_from_entry(info)
    track.source_url = url
    track.page_url = track.page_url or found.page_url
    track.duration = track.duration or found.duration
    track.cover = track.cover or found.cover
    track.artist = track.artist or found.artist
    track.album = track.album or found.album
    return info


def ffmpeg_path():
    found = shutil.which("ffmpeg")
    if found:
        return found
    import imageio_ffmpeg

    return imageio_ffmpeg.get_ffmpeg_exe()


def make_source(info, volume, offset):
    headers = "".join(f"{k}: {v}\r\n" for k, v in (info.get("http_headers") or {}).items())
    headers = headers.replace('"', "")
    before = "-reconnect 1 -reconnect_streamed 1 -reconnect_delay_max 5"
    if headers:
        before += f' -headers "{headers}"'
    if offset > 0:
        before += f" -ss {offset:.2f}"
    options = "-vn"
    codec = "opus" if info.get("acodec") == "opus" else None
    if volume != 100:
        options += f" -af volume={volume / 100:.2f}"
        codec = None
    return discord.FFmpegOpusAudio(
        info["url"], executable=ffmpeg_path(), before_options=before, options=options, codec=codec,
    )


class Player:
    def __init__(self, guild):
        self.guild = guild
        self.queue = deque()
        self.current = None
        self.info = None
        self.message = None
        self.updater = None
        self.loop_mode = "off"
        self.volume = 100
        self.token = 0
        self.offset = 0.0
        self.started = 0.0
        self.paused_at = None
        self.closed = False
        self.lock = asyncio.Lock()

    @property
    def voice(self):
        return self.guild.voice_client

    def position(self):
        if self.current is None:
            return 0
        now = self.paused_at or time.monotonic()
        return self.offset + now - self.started

    def add(self, tracks, front=False):
        space = max(0, MaxQueue - len(self.queue))
        added = tracks[:space]
        if front:
            self.queue.extendleft(reversed(added))
        else:
            self.queue.extend(added)
        return len(added)

    async def say(self, text):
        if self.voice is None:
            return
        try:
            await self.voice.channel.send(embed=make_embed(text))
        except discord.HTTPException:
            pass

    async def ensure_playing(self):
        async with self.lock:
            if self.current is None:
                await self._start_next()

    async def advance(self, token, skipped=True):
        async with self.lock:
            if self.closed or token != self.token or self.current is None:
                return False
            finished = self.current
            broke = not skipped and finished.duration > 10 and self.position() < 3
            await self._clear_current()
            if broke:
                await self.say(f"**{clip(finished.title, 200)}** stopped unexpectedly, so I moved on.")
            elif self.loop_mode == "song" and not skipped:
                self.queue.appendleft(finished)
            elif self.loop_mode == "queue":
                self.queue.append(finished)
            await self._start_next()
            return True

    async def play_now(self, track):
        async with self.lock:
            if self.current is not None:
                await self._clear_current()
            self.queue.appendleft(track)
            await self._start_next()

    async def _clear_current(self):
        self.token += 1
        self.current = None
        self.info = None
        self.paused_at = None
        if self.updater:
            self.updater.cancel()
            self.updater = None
        if self.voice and (self.voice.is_playing() or self.voice.is_paused()):
            self.voice.stop()
        if self.message:
            message, self.message = self.message, None
            try:
                await message.delete()
            except discord.HTTPException:
                pass

    async def _start_next(self):
        while self.queue and not self.closed and self.voice:
            track = self.queue.popleft()
            try:
                info = await resolve_stream(track)
                await enrich(track)
                if self.closed or not self.voice:
                    return
                self.current = track
                self.info = info
                self._play(0)
            except Exception as error:
                self.current = None
                print(f"Playback error: {error!r}")
                reason = str(error) if isinstance(error, MusicError) else "Playback failed."
                await self.say(f"Skipped **{clip(track.title, 200)}**: {reason}")
                continue
            await self._send_panel()
            return

    def _play(self, offset):
        self.token += 1
        token = self.token
        loop = asyncio.get_running_loop()

        def after(error):
            if error:
                print(f"Voice error: {error!r}")
            asyncio.run_coroutine_threadsafe(self.advance(token, skipped=False), loop)

        if self.voice.is_playing() or self.voice.is_paused():
            self.voice.stop()
        self.voice.play(make_source(self.info, self.volume, offset), after=after)
        self.offset = offset
        self.started = time.monotonic()
        self.paused_at = None

    async def set_volume(self, volume):
        async with self.lock:
            self.volume = volume
            if self.current is None or not self.voice:
                return
            paused = self.paused_at is not None
            self._play(self.position())
            if paused:
                self.pause()

    def pause(self):
        if self.current is None or not self.voice or not self.voice.is_playing():
            return False
        self.voice.pause()
        self.paused_at = time.monotonic()
        return True

    def resume(self):
        if self.current is None or not self.voice or not self.voice.is_paused():
            return False
        self.voice.resume()
        self.started += time.monotonic() - self.paused_at
        self.paused_at = None
        return True

    def now_playing_embed(self):
        track = self.current
        position = self.position()
        if track.duration:
            position = min(position, track.duration)
            bar = (f"{progress_bar(position, track.duration)}\n"
                   f"{format_time(position)} / {format_time(track.duration)}")
        else:
            bar = f"Live · {format_time(position)}"
        embed = discord.Embed(
            title=clip(track.title, 256), url=track.page_url or None, description=bar, color=Color,
        )
        embed.set_author(name="Paused" if self.paused_at else "Now Playing")
        embed.add_field(name="Artist", value=clip(track.artist or "Unknown", 1024), inline=True)
        if track.album:
            embed.add_field(name="Album", value=clip(track.album, 1024), inline=True)
        embed.add_field(name="Requested by", value=f"<@{track.requester_id}>", inline=True)
        if track.cover:
            embed.set_thumbnail(url=track.cover)
        footer = f"{len(self.queue)} in queue · Volume {self.volume}%"
        if self.loop_mode != "off":
            footer += f" · Looping {self.loop_mode}"
        embed.set_footer(text=footer)
        return embed

    async def _send_panel(self):
        track = self.current
        try:
            message = await self.voice.channel.send(
                embed=self.now_playing_embed(), view=NowPlayingView(self),
            )
        except (discord.HTTPException, AttributeError) as error:
            print(f"Couldn't post the now playing message: {error!r}")
            return
        if self.closed or self.current is not track:
            try:
                await message.delete()
            except discord.HTTPException:
                pass
            return
        self.message = message
        self.updater = asyncio.create_task(self._update_panel(message, track))

    async def _update_panel(self, message, track):
        while self.current is track and not self.closed:
            await asyncio.sleep(PanelRefreshSeconds)
            if self.current is not track or self.paused_at:
                continue
            try:
                await message.edit(embed=self.now_playing_embed())
            except discord.NotFound:
                return
            except discord.HTTPException:
                pass

    async def refresh_panel(self):
        if self.message and self.current:
            try:
                await self.message.edit(embed=self.now_playing_embed())
            except discord.HTTPException:
                pass

    async def destroy(self):
        if self.closed:
            return
        self.closed = True
        self.queue.clear()
        players.pop(self.guild.id, None)
        await self._clear_current()
        if self.voice:
            await self.voice.disconnect(force=True)


def get_dj_role_id(guild_id):
    row = db.execute("SELECT role_id FROM music_dj WHERE guild_id = ?", (guild_id,)).fetchone()
    return row[0] if row else None


def is_dj(member):
    if member.id in TrustedIds or member.guild_permissions.administrator:
        return True
    role_id = get_dj_role_id(member.guild.id)
    return any(role.id == role_id for role in member.roles)


async def reply(interaction, text):
    embed = make_embed(text)
    if interaction.response.is_done():
        await interaction.followup.send(embed=embed, ephemeral=True)
    else:
        await interaction.response.send_message(embed=embed, ephemeral=True)


async def dj_check(interaction, need_player=True):
    if interaction.guild is None:
        await reply(interaction, "This only works in a server.")
        return False
    member = interaction.user
    if not is_dj(member):
        await reply(interaction, "Only DJs can do that.")
        return False
    if member.voice is None or member.voice.channel is None:
        await reply(interaction, "Join a voice channel first.")
        return False
    voice = interaction.guild.voice_client
    if voice and voice.channel != member.voice.channel:
        await reply(interaction, f"You need to be in {voice.channel.mention}.")
        return False
    if need_player and (voice is None or interaction.guild.id not in players):
        await reply(interaction, "Nothing is playing.")
        return False
    return True


async def connect(interaction):
    guild = interaction.guild
    channel = interaction.user.voice.channel
    player = players.get(guild.id)
    if guild.voice_client and guild.voice_client.is_connected() and player:
        return player
    permissions = channel.permissions_for(guild.me)
    if not permissions.connect or not permissions.speak:
        raise MusicError("I need permission to connect and speak in your voice channel.")
    if player:
        await player.destroy()
    try:
        if guild.voice_client:
            await guild.voice_client.disconnect(force=True)
        await channel.connect(self_deaf=True, timeout=20)
    except Exception as error:
        print(f"Voice connect error: {error!r}")
        raise MusicError("I couldn't join your voice channel.")
    return players.setdefault(guild.id, Player(guild))


async def queue_query(interaction, query, now=False):
    try:
        tracks = await load_tracks(query)
        if not await dj_check(interaction, need_player=False):
            return False
        player = await connect(interaction)
    except MusicError as error:
        await reply(interaction, str(error))
        return False
    tracks = [replace(t, requester_id=interaction.user.id) for t in tracks]
    if now:
        rest = tracks[1:]
        player.add(rest, front=True)
        await player.play_now(tracks[0])
        await reply(interaction, f"Playing **{clip(tracks[0].title, 200)}** now.")
        return True
    added = player.add(tracks)
    if not added:
        await reply(interaction, "The queue is full.")
        return False
    what = f"**{clip(tracks[0].title, 200)}**" if added == 1 else f"**{added} songs**"
    await reply(interaction, f"Added {what} to the queue.")
    await player.ensure_playing()
    await player.refresh_panel()
    return True


def split_text(text, limit=3800):
    pages, page = [], ""
    for line in text.splitlines():
        line = clip(line, limit)
        if len(page) + len(line) + 1 > limit:
            pages.append(page)
            page = ""
        page += line + "\n"
    if page.strip():
        pages.append(page)
    return pages


async def find_lyrics(track):
    title = clean_title(track.title)
    artist = track.artist.split(",")[0].strip()
    if " - " in title:
        artist, title = (part.strip() for part in title.split(" - ", 1))
    for params in ({"track_name": title, "artist_name": artist}, {"q": f"{artist} {title}"}, {"q": title}):
        results = await fetch_json("https://lrclib.net/api/search", params)
        matches = [r for r in results if r.get("plainLyrics")]
        if track.duration:
            matches = [r for r in matches if abs((r.get("duration") or 0) - track.duration) <= 15]
        if matches:
            return matches[0]["plainLyrics"]
    return None


async def send_lyrics(interaction):
    player = players.get(interaction.guild_id)
    if player is None or player.current is None:
        await reply(interaction, "Nothing is playing.")
        return
    track = player.current
    await interaction.response.defer(ephemeral=True, thinking=True)
    try:
        lyrics = await find_lyrics(track)
    except MusicError as error:
        await reply(interaction, str(error))
        return
    if not lyrics:
        await reply(interaction, "I couldn't find lyrics for this song.")
        return
    pages = split_text(lyrics)[:3]
    for number, page in enumerate(pages, 1):
        embed = make_embed(page, title=clip(f"Lyrics · {track.title}", 256) if number == 1 else None)
        embed.set_footer(text=f"From LRCLIB · {number}/{len(pages)}")
        await interaction.followup.send(embed=embed, ephemeral=True)


class NowPlayingView(discord.ui.View):
    def __init__(self, player):
        super().__init__(timeout=None)
        self.player = player
        self.track = player.current

    async def allowed(self, interaction):
        if not await dj_check(interaction):
            return False
        if players.get(interaction.guild_id) is not self.player or self.player.current is not self.track:
            await reply(interaction, "That song has already finished.")
            return False
        return True

    @discord.ui.button(label="Pause / Resume", style=discord.ButtonStyle.secondary)
    async def toggle(self, interaction, button):
        if not await self.allowed(interaction):
            return
        if not (self.player.pause() or self.player.resume()):
            await reply(interaction, "I couldn't do that right now.")
            return
        await interaction.response.edit_message(embed=self.player.now_playing_embed())

    @discord.ui.button(label="Skip", style=discord.ButtonStyle.primary)
    async def skip_button(self, interaction, button):
        if not await self.allowed(interaction):
            return
        token = self.player.token
        await interaction.response.defer()
        await self.player.advance(token)

    @discord.ui.button(label="Stop", style=discord.ButtonStyle.danger)
    async def stop_button(self, interaction, button):
        if not await self.allowed(interaction):
            return
        await interaction.response.defer()
        await self.player.destroy()

    @discord.ui.button(label="Lyrics", style=discord.ButtonStyle.success)
    async def lyrics_button(self, interaction, button):
        await send_lyrics(interaction)


def suggestion_rows(guild_id):
    return db.execute(
        "SELECT id, user_id, query, label FROM music_suggestions WHERE guild_id = ? ORDER BY id", (guild_id,)
    ).fetchall()


def delete_suggestion(suggestion_id):
    cursor = db.execute("DELETE FROM music_suggestions WHERE id = ?", (suggestion_id,))
    db.commit()
    return cursor.rowcount > 0


def restore_suggestion(guild_id, row):
    db.execute(
        "INSERT OR IGNORE INTO music_suggestions (id, guild_id, user_id, query, label) VALUES (?, ?, ?, ?, ?)",
        (row[0], guild_id, row[1], row[2], row[3]),
    )
    db.commit()


class SuggestionButton(discord.ui.Button):
    def __init__(self, action, row_data, number, line):
        labels = {"queue": "Queue", "now": "Play now", "dismiss": "Dismiss"}
        styles = {
            "queue": discord.ButtonStyle.primary,
            "now": discord.ButtonStyle.success,
            "dismiss": discord.ButtonStyle.secondary,
        }
        super().__init__(label=f"{labels[action]} #{number}", style=styles[action], row=line)
        self.action = action
        self.row_data = row_data

    async def callback(self, interaction):
        if self.action == "dismiss":
            if not is_dj(interaction.user):
                await reply(interaction, "Only DJs can do that.")
                return
            delete_suggestion(self.row_data[0])
            await self.view.redraw(interaction)
            return
        view = self.view
        if not await dj_check(interaction, need_player=False):
            return
        if not delete_suggestion(self.row_data[0]):
            await reply(interaction, "Someone already handled that suggestion.")
            return
        await interaction.response.defer(ephemeral=True, thinking=True)
        if not await queue_query(interaction, self.row_data[2], now=self.action == "now"):
            restore_suggestion(interaction.guild_id, self.row_data)
        if view:
            try:
                await interaction.followup.edit_message(interaction.message.id, embed=view.build(), view=view)
            except discord.HTTPException:
                pass


class PageButton(discord.ui.Button):
    def __init__(self, label, step, disabled):
        super().__init__(label=label, disabled=disabled, row=4)
        self.step = step

    async def callback(self, interaction):
        if not is_dj(interaction.user):
            await reply(interaction, "Only DJs can do that.")
            return
        self.view.page += self.step
        await self.view.redraw(interaction)


class SuggestionsView(discord.ui.View):
    def __init__(self, guild_id):
        super().__init__(timeout=300)
        self.guild_id = guild_id
        self.page = 0
        self.embed = self.build()

    def build(self):
        self.clear_items()
        rows = suggestion_rows(self.guild_id)
        pages = max(1, (len(rows) + SuggestionsPerPage - 1) // SuggestionsPerPage)
        self.page = min(max(self.page, 0), pages - 1)
        start = self.page * SuggestionsPerPage
        lines = []
        for line, row in enumerate(rows[start:start + SuggestionsPerPage]):
            number = start + line + 1
            lines.append(f"**#{number}** {discord.utils.escape_markdown(row[3])}\nFrom <@{row[1]}>")
            for action in ("queue", "now", "dismiss"):
                self.add_item(SuggestionButton(action, row, number, line))
        self.add_item(PageButton("Previous", -1, self.page == 0))
        self.add_item(PageButton("Next", 1, self.page >= pages - 1))
        self.add_item(PageButton("Refresh", 0, False))
        embed = make_embed("\n\n".join(lines) or "There are no suggestions.", title="Song Suggestions")
        embed.set_footer(text=f"Page {self.page + 1}/{pages} · {len(rows)} waiting")
        return embed

    async def redraw(self, interaction):
        embed = self.build()
        await interaction.response.edit_message(embed=embed, view=self)


async def song_autocomplete(interaction, current):
    current = current.strip()
    if len(current) < 2 or current.lower().startswith("http"):
        return []
    try:
        data = await deezer_get("search", {"q": current, "limit": 10}, timeout=2)
    except MusicError:
        return []
    return [
        app_commands.Choice(
            name=clip(f"{item.get('title', '?')} - {(item.get('artist') or {}).get('name', '?')}", 100),
            value=f"dz:{item['id']}",
        )
        for item in data.get("data", [])
    ]


@app_commands.command(name="djroleadd", description="Set the DJ role")
@app_commands.describe(role="The role that can control music")
@app_commands.default_permissions(administrator=True)
@app_commands.guild_only()
async def djroleadd(interaction: discord.Interaction, role: discord.Role):
    if interaction.user.id not in TrustedIds and not interaction.permissions.administrator:
        await reply(interaction, "You don't have permission to use this command.")
        return
    if role.is_default():
        await reply(interaction, "Pick a role other than @everyone.")
        return
    db.execute(
        "INSERT INTO music_dj (guild_id, role_id) VALUES (?, ?) "
        "ON CONFLICT(guild_id) DO UPDATE SET role_id = excluded.role_id",
        (interaction.guild_id, role.id),
    )
    db.commit()
    await reply(interaction, f"{role.mention} is now the DJ role.")


@app_commands.command(name="play", description="Play a song or add it to the queue (DJ)")
@app_commands.describe(song="Song name or link")
@app_commands.autocomplete(song=song_autocomplete)
@app_commands.guild_only()
async def play(interaction: discord.Interaction, song: app_commands.Range[str, 1, 400]):
    if not await dj_check(interaction, need_player=False):
        return
    await interaction.response.defer(ephemeral=True, thinking=True)
    await queue_query(interaction, song)


@app_commands.command(name="stop", description="Stop the music and leave the voice channel (DJ)")
@app_commands.guild_only()
async def stop(interaction: discord.Interaction):
    voice = interaction.guild.voice_client
    if not await dj_check(interaction, need_player=False):
        return
    if voice is None:
        await reply(interaction, "I'm not in a voice channel.")
        return
    await interaction.response.defer(ephemeral=True, thinking=True)
    player = players.get(interaction.guild_id)
    if player:
        await player.destroy()
    else:
        await voice.disconnect(force=True)
    await reply(interaction, "Stopped and left the voice channel.")


@app_commands.command(name="pause", description="Pause the music (DJ)")
@app_commands.guild_only()
async def pause(interaction: discord.Interaction):
    if not await dj_check(interaction):
        return
    player = players[interaction.guild_id]
    await reply(interaction, "Paused." if player.pause() else "Nothing to pause.")
    await player.refresh_panel()


@app_commands.command(name="resume", description="Resume paused music (DJ)")
@app_commands.guild_only()
async def resume(interaction: discord.Interaction):
    if not await dj_check(interaction):
        return
    player = players[interaction.guild_id]
    await reply(interaction, "Resumed." if player.resume() else "Nothing is paused.")
    await player.refresh_panel()


@app_commands.command(name="skip", description="Skip to the next song (DJ)")
@app_commands.guild_only()
async def skip(interaction: discord.Interaction):
    if not await dj_check(interaction):
        return
    player = players[interaction.guild_id]
    if player.current is None:
        await reply(interaction, "Nothing is playing.")
        return
    token = player.token
    await interaction.response.defer(ephemeral=True, thinking=True)
    done = await player.advance(token)
    await reply(interaction, "Skipped." if done else "That song had already finished.")


@app_commands.command(name="queue", description="Show the music queue")
@app_commands.guild_only()
async def show_queue(interaction: discord.Interaction):
    player = players.get(interaction.guild_id)
    if player is None or (player.current is None and not player.queue):
        await reply(interaction, "The queue is empty.")
        return
    lines = []
    if player.current:
        lines.append(f"**Now:** {clip(player.current.title, 100)}")
    for number, track in enumerate(list(player.queue)[:15], 1):
        lines.append(f"**{number}.** {clip(track.title, 80)} · {clip(track.artist, 60)}")
    if len(player.queue) > 15:
        lines.append(f"…and {len(player.queue) - 15} more")
    await interaction.response.send_message(
        embed=make_embed("\n".join(lines), title="Music Queue"), ephemeral=True,
    )


@app_commands.command(name="shuffle", description="Shuffle the queue (DJ)")
@app_commands.guild_only()
async def shuffle(interaction: discord.Interaction):
    if not await dj_check(interaction):
        return
    player = players[interaction.guild_id]
    items = list(player.queue)
    random.shuffle(items)
    player.queue = deque(items)
    await reply(interaction, f"Shuffled {len(items)} songs.")


@app_commands.command(name="volume", description="Change the music volume (DJ)")
@app_commands.describe(percent="1 to 150")
@app_commands.guild_only()
async def volume(interaction: discord.Interaction, percent: app_commands.Range[int, 1, 150]):
    if not await dj_check(interaction):
        return
    await interaction.response.defer(ephemeral=True, thinking=True)
    player = players.get(interaction.guild_id)
    if player is None:
        await reply(interaction, "Nothing is playing.")
        return
    await player.set_volume(percent)
    await player.refresh_panel()
    await reply(interaction, f"Volume set to {percent}%.")


@app_commands.command(name="loop", description="Loop the song or the queue (DJ)")
@app_commands.choices(mode=[
    app_commands.Choice(name="Off", value="off"),
    app_commands.Choice(name="Song", value="song"),
    app_commands.Choice(name="Queue", value="queue"),
])
@app_commands.guild_only()
async def loop_command(interaction: discord.Interaction, mode: app_commands.Choice[str]):
    if not await dj_check(interaction):
        return
    player = players[interaction.guild_id]
    player.loop_mode = mode.value
    await reply(interaction, f"Loop set to {mode.name.lower()}.")
    await player.refresh_panel()


@app_commands.command(name="musicsuggest", description="Suggest a song for the DJs")
@app_commands.describe(song="Song name or link")
@app_commands.autocomplete(song=song_autocomplete)
@app_commands.guild_only()
async def musicsuggest(interaction: discord.Interaction, song: app_commands.Range[str, 1, 400]):
    await interaction.response.defer(ephemeral=True, thinking=True)
    query = song.strip()
    label = query
    if query.startswith("dz:") and query[3:].isdigit():
        try:
            found = (await from_deezer("track", query[3:]))[0]
            label = f"{found.title} - {found.artist}"
        except MusicError as error:
            await reply(interaction, str(error))
            return
    pending = sum(1 for row in suggestion_rows(interaction.guild_id) if row[1] == interaction.user.id)
    if pending >= MaxPendingSuggestions:
        await reply(interaction, f"You already have {MaxPendingSuggestions} suggestions waiting.")
        return
    db.execute(
        "INSERT INTO music_suggestions (guild_id, user_id, query, label) VALUES (?, ?, ?, ?)",
        (interaction.guild_id, interaction.user.id, query, clip(label, 200)),
    )
    db.commit()
    await reply(interaction, f"Suggested **{discord.utils.escape_markdown(clip(label, 200))}**.")


@app_commands.command(name="suggestview", description="View song suggestions (DJ)")
@app_commands.guild_only()
async def suggestview(interaction: discord.Interaction):
    if not is_dj(interaction.user):
        await reply(interaction, "Only DJs can do that.")
        return
    view = SuggestionsView(interaction.guild_id)
    await interaction.response.send_message(embed=view.embed, view=view, ephemeral=True)


@app_commands.command(name="lyrics", description="Show lyrics for the current song")
@app_commands.guild_only()
async def lyrics_command(interaction: discord.Interaction):
    await send_lyrics(interaction)


async def on_music_voice_update(member, before, after):
    if bot.user and member.id == bot.user.id and before.channel and after.channel is None:
        player = players.get(member.guild.id)
        if player:
            await player.destroy()


def setup(client, database, color, trusted_ids):
    global bot, db, Color, TrustedIds
    bot, db, Color, TrustedIds = client, database, color, trusted_ids
    cookies = os.path.join(BaseDir, "cookies.txt")
    if os.path.exists(cookies):
        print(f"Music: cookies.txt found ({os.path.getsize(cookies)} bytes)")
    else:
        print(f"Music: cookies.txt NOT found, expected at {cookies}")
    print(f"Music: Deno {'found at ' + deno_path() if deno_path() else 'NOT found'}")
    db.execute("CREATE TABLE IF NOT EXISTS music_dj (guild_id INTEGER PRIMARY KEY, role_id INTEGER NOT NULL)")
    db.execute(
        "CREATE TABLE IF NOT EXISTS music_suggestions ("
        "id INTEGER PRIMARY KEY AUTOINCREMENT, guild_id INTEGER NOT NULL, user_id INTEGER NOT NULL, "
        "query TEXT NOT NULL, label TEXT NOT NULL)"
    )
    db.commit()
    for command in (
        djroleadd, play, stop, pause, resume, skip, show_queue, shuffle, volume, loop_command,
        musicsuggest, suggestview, lyrics_command,
    ):
        bot.tree.add_command(command)
    bot.add_listener(on_music_voice_update, "on_voice_state_update")