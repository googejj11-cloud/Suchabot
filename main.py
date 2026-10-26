import asyncio
import io
import os
import random
import re
import sqlite3
import time
from datetime import datetime, timedelta, timezone
from typing import Optional

import discord
from discord import app_commands
from discord.ext import commands
from dotenv import load_dotenv

load_dotenv()

TOKEN = os.getenv("DISCORD_TOKEN")
COLOR = discord.Color(0x00FF7B)  # every embed the bot sends uses this

# The status under the bot's name: "Watching <this text>". Max 128 characters.
# Change "watching" to playing, listening or competing if you prefer.
ACTIVITY_TYPE = discord.ActivityType.watching
ACTIVITY_TEXT = "Watching The Tuna Inc Complex"

intents = discord.Intents.default()
intents.members = True          # privileged: join/leave/role/nickname logs
intents.message_content = True  # privileged: message edit/delete content

bot = commands.Bot(
    command_prefix=commands.when_mentioned,
    intents=intents,
    max_messages=2000,  # how many recent messages are remembered for edit/delete logs
    activity=discord.Activity(type=ACTIVITY_TYPE, name=ACTIVITY_TEXT),
    status=discord.Status.online,
)

# ---------------------------------------------------------------------------
# Case storage (SQLite file next to bot.py). Case numbers are per server.
# ---------------------------------------------------------------------------
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
db = sqlite3.connect(os.path.join(BASE_DIR, "cases.db"))
db.execute(
    """
    CREATE TABLE IF NOT EXISTS cases (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        guild_id INTEGER NOT NULL,
        case_number INTEGER NOT NULL,
        user_id INTEGER NOT NULL,
        moderator_id INTEGER NOT NULL,
        action TEXT NOT NULL,
        reason TEXT NOT NULL,
        created_at TEXT DEFAULT CURRENT_TIMESTAMP,
        removed INTEGER NOT NULL DEFAULT 0
    )
    """
)
# Upgrade databases made by the older version of the bot.
if "removed" not in [row[1] for row in db.execute("PRAGMA table_info(cases)")]:
    db.execute("ALTER TABLE cases ADD COLUMN removed INTEGER NOT NULL DEFAULT 0")
db.execute(
    "CREATE TABLE IF NOT EXISTS settings (guild_id INTEGER PRIMARY KEY, log_channel_id INTEGER)"
)
db.commit()

# guild_id -> log channel id (kept in memory so events don't hit the database)
log_channels = {
    guild_id: channel_id
    for guild_id, channel_id in db.execute("SELECT guild_id, log_channel_id FROM settings")
    if channel_id
}


def set_log_channel(guild_id, channel_id):
    db.execute(
        "INSERT INTO settings (guild_id, log_channel_id) VALUES (?, ?) "
        "ON CONFLICT(guild_id) DO UPDATE SET log_channel_id = excluded.log_channel_id",
        (guild_id, channel_id),
    )
    db.commit()
    log_channels[guild_id] = channel_id


# ---------------------------------------------------------------------------
# Counting game storage: one counting channel per server, state kept in memory
# (channel_id -> state) and saved to the database after every change.
# ---------------------------------------------------------------------------
db.execute(
    """
    CREATE TABLE IF NOT EXISTS counting (
        guild_id INTEGER PRIMARY KEY,
        channel_id INTEGER NOT NULL,
        current_count INTEGER NOT NULL DEFAULT 0,
        last_user_id INTEGER,
        last_message_id INTEGER,
        high_score INTEGER NOT NULL DEFAULT 0
    )
    """
)
db.commit()


def _counting_state(row):
    return {
        "guild_id": row[0],
        "channel_id": row[1],
        "current_count": row[2],
        "last_user_id": row[3],
        "last_message_id": row[4],
        "high_score": row[5],
    }


_COUNTING_COLUMNS = "guild_id, channel_id, current_count, last_user_id, last_message_id, high_score"
counting_state = {
    row[1]: _counting_state(row)
    for row in db.execute(f"SELECT {_COUNTING_COLUMNS} FROM counting")
}


def set_counting_channel(guild_id, channel_id):
    """Make this the server's counting channel. Re-selecting the same channel keeps progress."""
    row = db.execute(
        f"SELECT {_COUNTING_COLUMNS} FROM counting WHERE guild_id = ?", (guild_id,)
    ).fetchone()
    if row and row[1] == channel_id:
        return counting_state.setdefault(channel_id, _counting_state(row))

    if row:
        counting_state.pop(row[1], None)  # stop counting in the old channel
    high_score = row[5] if row else 0
    db.execute(
        "INSERT INTO counting (guild_id, channel_id, current_count, last_user_id, last_message_id, high_score) "
        "VALUES (?, ?, 0, NULL, NULL, ?) "
        "ON CONFLICT(guild_id) DO UPDATE SET channel_id = excluded.channel_id, current_count = 0, "
        "last_user_id = NULL, last_message_id = NULL, high_score = excluded.high_score",
        (guild_id, channel_id, high_score),
    )
    db.commit()
    state = _counting_state((guild_id, channel_id, 0, None, None, high_score))
    counting_state[channel_id] = state
    return state


def save_counting(state):
    db.execute(
        "UPDATE counting SET current_count = ?, last_user_id = ?, last_message_id = ?, high_score = ? "
        "WHERE guild_id = ?",
        (state["current_count"], state["last_user_id"], state["last_message_id"],
         state["high_score"], state["guild_id"]),
    )
    db.commit()


# ---------------------------------------------------------------------------
# Levelling storage: total XP per member per server. Levels are worked out from XP.
# ---------------------------------------------------------------------------
db.execute(
    """
    CREATE TABLE IF NOT EXISTS levels (
        guild_id INTEGER NOT NULL,
        user_id INTEGER NOT NULL,
        xp INTEGER NOT NULL DEFAULT 0,
        PRIMARY KEY (guild_id, user_id)
    )
    """
)
db.execute(
    "CREATE TABLE IF NOT EXISTS level_settings (guild_id INTEGER PRIMARY KEY, channel_id INTEGER)"
)
db.commit()

# guild_id -> channel for level-up messages (none set = announce where they levelled up)
level_channels = {
    guild_id: channel_id
    for guild_id, channel_id in db.execute("SELECT guild_id, channel_id FROM level_settings")
    if channel_id
}

MAX_LEVEL = 1000


def xp_needed(level):
    """XP needed to go from `level` to `level + 1`."""
    return 5 * level ** 2 + 50 * level + 100


def total_xp_for_level(level):
    """Total XP a member has when they first reach `level`."""
    return sum(xp_needed(i) for i in range(level))


MAX_TOTAL_XP = total_xp_for_level(MAX_LEVEL)


def level_from_xp(xp):
    """Total XP -> (level, XP progress inside that level)."""
    level = 0
    while level < MAX_LEVEL:
        need = xp_needed(level)
        if xp < need:
            break
        xp -= need
        level += 1
    return level, xp


def get_xp(guild_id, user_id):
    row = db.execute(
        "SELECT xp FROM levels WHERE guild_id = ? AND user_id = ?", (guild_id, user_id)
    ).fetchone()
    return row[0] if row else 0


def set_xp(guild_id, user_id, xp):
    db.execute(
        "INSERT INTO levels (guild_id, user_id, xp) VALUES (?, ?, ?) "
        "ON CONFLICT(guild_id, user_id) DO UPDATE SET xp = excluded.xp",
        (guild_id, user_id, xp),
    )
    db.commit()


def add_xp(guild_id, user_id, amount):
    """Returns (old_xp, new_xp)."""
    old = get_xp(guild_id, user_id)
    new = min(old + amount, MAX_TOTAL_XP)
    set_xp(guild_id, user_id, new)
    return old, new


db.execute(
    "CREATE TABLE IF NOT EXISTS level_roles ("
    "guild_id INTEGER NOT NULL, level INTEGER NOT NULL, role_id INTEGER NOT NULL, "
    "PRIMARY KEY (guild_id, level))"
)
db.commit()


def level_role_rows(guild_id):
    """[(level, role_id)] for the server, lowest level first."""
    return db.execute(
        "SELECT level, role_id FROM level_roles WHERE guild_id = ? ORDER BY level ASC", (guild_id,)
    ).fetchall()


def add_level_role(guild_id, level, role_id):
    """One role per level, and a role can only belong to one level. Returns what it replaced."""
    replaced = db.execute(
        "SELECT level, role_id FROM level_roles WHERE guild_id = ? AND (level = ? OR role_id = ?)",
        (guild_id, level, role_id),
    ).fetchall()
    db.execute(
        "DELETE FROM level_roles WHERE guild_id = ? AND (level = ? OR role_id = ?)",
        (guild_id, level, role_id),
    )
    db.execute(
        "INSERT INTO level_roles (guild_id, level, role_id) VALUES (?, ?, ?)",
        (guild_id, level, role_id),
    )
    db.commit()
    return [row for row in replaced if row != (level, role_id)]


def remove_level_role(guild_id, role_id):
    cursor = db.execute(
        "DELETE FROM level_roles WHERE guild_id = ? AND role_id = ?", (guild_id, role_id)
    )
    db.commit()
    return cursor.rowcount > 0


def reset_levels(guild_id):
    """Delete everyone's XP in the server. Returns how many members were reset."""
    cursor = db.execute("DELETE FROM levels WHERE guild_id = ?", (guild_id,))
    db.commit()
    return cursor.rowcount


def set_level_channel(guild_id, channel_id):
    db.execute(
        "INSERT INTO level_settings (guild_id, channel_id) VALUES (?, ?) "
        "ON CONFLICT(guild_id) DO UPDATE SET channel_id = excluded.channel_id",
        (guild_id, channel_id),
    )
    db.commit()
    if channel_id:
        level_channels[guild_id] = channel_id
    else:
        level_channels.pop(guild_id, None)


db.execute(
    "CREATE TABLE IF NOT EXISTS welcome_settings (guild_id INTEGER PRIMARY KEY, channel_id INTEGER)"
)
db.commit()

# guild_id -> channel for welcome messages (no entry = welcome messages are off)
welcome_channels = {
    guild_id: channel_id
    for guild_id, channel_id in db.execute("SELECT guild_id, channel_id FROM welcome_settings")
    if channel_id
}


def set_welcome_channel(guild_id, channel_id):
    db.execute(
        "INSERT INTO welcome_settings (guild_id, channel_id) VALUES (?, ?) "
        "ON CONFLICT(guild_id) DO UPDATE SET channel_id = excluded.channel_id",
        (guild_id, channel_id),
    )
    db.commit()
    if channel_id:
        welcome_channels[guild_id] = channel_id
    else:
        welcome_channels.pop(guild_id, None)


def ranked_members(guild):
    """[(user_id, xp)] for members currently in the server, highest XP first."""
    rows = db.execute(
        "SELECT user_id, xp FROM levels WHERE guild_id = ? AND xp > 0 ORDER BY xp DESC, user_id ASC",
        (guild.id,),
    ).fetchall()
    return [(user_id, xp) for user_id, xp in rows if guild.get_member(user_id) is not None]


def create_case(guild_id, user_id, moderator_id, action, reason):
    """Insert a case and return (row_id, case_number)."""
    number = db.execute(
        "SELECT COALESCE(MAX(case_number), 0) + 1 FROM cases WHERE guild_id = ?",
        (guild_id,),
    ).fetchone()[0]
    cursor = db.execute(
        "INSERT INTO cases (guild_id, case_number, user_id, moderator_id, action, reason) "
        "VALUES (?, ?, ?, ?, ?, ?)",
        (guild_id, number, user_id, moderator_id, action, reason),
    )
    db.commit()
    return cursor.lastrowid, number


def delete_case(row_id):
    db.execute("DELETE FROM cases WHERE id = ?", (row_id,))
    db.commit()


def get_case(guild_id, case_number):
    return db.execute(
        "SELECT id, case_number, user_id, moderator_id, action, reason, created_at, removed "
        "FROM cases WHERE guild_id = ? AND case_number = ?",
        (guild_id, case_number),
    ).fetchone()


def active_warnings(guild_id, user_id):
    """Active warnings, newest first: (id, case_number, reason, moderator_id, created_at)."""
    return db.execute(
        "SELECT id, case_number, reason, moderator_id, created_at FROM cases "
        "WHERE guild_id = ? AND user_id = ? AND action = 'Warn' AND removed = 0 "
        "ORDER BY case_number DESC",
        (guild_id, user_id),
    ).fetchall()


def count_warnings(guild_id, user_id):
    return len(active_warnings(guild_id, user_id))


def remove_warnings(row_ids):
    db.executemany("UPDATE cases SET removed = 1 WHERE id = ?", [(i,) for i in row_ids])
    db.commit()


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------
def make_embed(description):
    return discord.Embed(description=description, color=COLOR)


def info_embed(title=None, description=None, fields=(), thumbnail=None):
    """Standard embed: green, optional fields, avatar top right, footer."""
    embed = discord.Embed(title=title, description=description, color=COLOR)
    for name, value, inline in fields:
        embed.add_field(name=name, value=value, inline=inline)
    if thumbnail:
        embed.set_thumbnail(url=thumbnail)
    embed.set_footer(text=f"Sent via {bot.user.name}")
    return embed


def clip(text, limit):
    return text if len(text) <= limit else text[: limit - 1] + "…"


def unix(created_at):
    """SQLite CURRENT_TIMESTAMP (UTC text) -> unix seconds for Discord timestamps."""
    parsed = datetime.strptime(created_at, "%Y-%m-%d %H:%M:%S").replace(tzinfo=timezone.utc)
    return int(parsed.timestamp())


async def resolve_user(user_id):
    user = bot.get_user(user_id)
    if user:
        return user
    try:
        return await bot.fetch_user(user_id)
    except discord.HTTPException:
        return None


async def fail(interaction, message, after_defer=False):
    """Send an error only the command user can see."""
    embed = make_embed(message)
    if not interaction.response.is_done():
        await interaction.response.send_message(embed=embed, ephemeral=True)
        return
    if after_defer:
        # A public "thinking..." placeholder can't become private, so remove it first.
        try:
            await interaction.delete_original_response()
        except discord.HTTPException:
            pass
    await interaction.followup.send(embed=embed, ephemeral=True)


UNITS = {"s": 1, "m": 60, "h": 3600, "d": 86400, "w": 604800}


def parse_duration(text):
    """'10m', '2h', '1d' -> (timedelta, '10m'). Returns None if invalid or over 28 days."""
    match = re.fullmatch(r"(\d+)\s*([smhdw])", text.strip().lower())
    if not match:
        return None
    seconds = int(match[1]) * UNITS[match[2]]
    if seconds < 1 or seconds > 28 * 86400:
        return None
    return timedelta(seconds=seconds), f"{match[1]}{match[2]}"


def check_target(interaction, member, bot_must_outrank=True):
    """Return an error message if the action isn't allowed, else None."""
    guild = interaction.guild
    moderator = interaction.user

    if member.id == moderator.id:
        return "You can't do that to yourself."
    if member.id == bot.user.id:
        return "I can't do that to myself."
    if member.id == guild.owner_id:
        return "You can't moderate the server owner."
    if moderator.id != guild.owner_id and member.top_role >= moderator.top_role:
        return "You can't moderate someone with an equal or higher role than yours."
    if bot_must_outrank and member.top_role >= guild.me.top_role:
        return "My role needs to be above that member's highest role."
    return None


TITLES = {
    "Warn": "Official Warning Issued",
    "Timeout": "Official Timeout Issued",
    "Untimeout": "Official Timeout Removed",
    "Kick": "Official Kick Issued",
    "Ban": "Official Ban Issued",
    "Softban": "Official Softban Issued",
    "Unban": "Official Unban Issued",
}


def build_case_embed(guild, member, moderator, action, case, reason,
                     duration=None, public=False, description=None):
    """The embed used for both the DM (public=False) and the channel confirmation."""
    embed = discord.Embed(
        title=f"{TITLES[action]} | Case #{case}",
        description=description,
        color=COLOR,
    )
    if not public:
        embed.add_field(name="Server", value=guild.name, inline=True)
    embed.add_field(name="Moderator", value=moderator.mention, inline=True)
    embed.add_field(name="Reason", value=reason, inline=False)
    if duration:
        embed.add_field(name="Duration", value=duration, inline=False)
    if action == "Warn":
        embed.add_field(
            name="Total Warnings",
            value=str(count_warnings(guild.id, member.id)),
            inline=False,
        )
    embed.set_thumbnail(url=member.display_avatar.url)  # affected user's picture, top right
    embed.set_footer(text=f"Sent via {bot.user.name}")
    return embed


async def send_dm(user, embed):
    """DM the user. Returns True if it was delivered."""
    try:
        await user.send(embed=embed)
        return True
    except discord.HTTPException:
        return False


# ---------------------------------------------------------------------------
# Logging helpers
# ---------------------------------------------------------------------------
purging = set()  # channel IDs being purged by /purge, so those deletes aren't logged twice


def logging_on(guild):
    return guild is not None and guild.id in log_channels


def log_embed(title, user=None, description=None, fields=(), thumbnail=None, footer=None):
    """Green log embed: user avatar + name on top, optional fields, ID footer, timestamp."""
    embed = discord.Embed(
        title=title,
        description=description,
        color=COLOR,
        timestamp=discord.utils.utcnow(),
    )
    if user is not None:
        embed.set_author(name=str(user), icon_url=user.display_avatar.url)
    for name, value, inline in fields:
        embed.add_field(name=name, value=clip(str(value), 1024) or "None", inline=inline)
    if thumbnail:
        embed.set_thumbnail(url=thumbnail)
    if footer is None and user is not None:
        footer = f"User ID: {user.id}"
    if footer:
        embed.set_footer(text=footer)
    return embed


async def send_log(guild, embed, file=None):
    """Post an embed to the server's log channel (does nothing if logging isn't set up)."""
    channel_id = log_channels.get(guild.id)
    channel = guild.get_channel(channel_id) if channel_id else None
    if channel is None:
        return
    try:
        await channel.send(embed=embed, file=file)
    except discord.Forbidden:
        if file is not None:  # probably missing Attach Files, so send the embed alone
            try:
                await channel.send(embed=embed)
            except discord.HTTPException:
                pass
    except discord.HTTPException:
        pass


async def audit_executor(guild, action, target_id, within=15):
    """Find who did something by checking the audit log. Returns the entry or None."""
    me = guild.me
    if me is None or not me.guild_permissions.view_audit_log:
        return None
    await asyncio.sleep(1)  # the audit log entry can lag a moment behind the event
    try:
        async for entry in guild.audit_logs(limit=6, action=action):
            if getattr(entry.target, "id", None) != target_id:
                continue
            if (discord.utils.utcnow() - entry.created_at).total_seconds() <= within:
                return entry
    except discord.HTTPException:
        pass
    return None


def by_bot(entry):
    """True if an audit entry was caused by this bot (those actions are logged as cases)."""
    return entry is not None and entry.user is not None and entry.user.id == bot.user.id


def role_list(roles):
    return ", ".join(r.mention for r in roles) or "None"


def channel_kind(channel):
    return channel.type.name.replace("_", " ").title()


def transcript_file(messages):
    """A .txt of deleted messages (only ones the bot still had cached)."""
    if not messages:
        return None
    lines = []
    for m in sorted(messages, key=lambda m: m.created_at):
        stamp = m.created_at.strftime("%Y-%m-%d %H:%M:%S")
        files = "".join(f" [attachment: {a.filename}]" for a in m.attachments)
        lines.append(f"[{stamp} UTC] {m.author} ({m.author.id}): {m.content}{files}")
    return discord.File(io.BytesIO("\n".join(lines).encode("utf-8")), filename="deleted-messages.txt")


async def moderate(interaction, member, action, past, reason,
                   perform=None, duration=None, bot_must_outrank=True):
    """Shared flow: checks -> case -> DM -> action -> confirmation embed."""
    error = check_target(interaction, member, bot_must_outrank)
    if error:
        await fail(interaction, error)
        return

    await interaction.response.defer()
    guild = interaction.guild
    row_id, case = create_case(guild.id, member.id, interaction.user.id, action, reason)
    audit_reason = f"[Case #{case}] {interaction.user} ({interaction.user.id}): {reason}"[:512]

    # DM first, because after a kick/ban we can no longer reach them.
    dm_embed = build_case_embed(guild, member, interaction.user, action, case, reason, duration)
    dm_sent = await send_dm(member, dm_embed)

    if perform:
        try:
            await perform(audit_reason)
        except discord.HTTPException:
            delete_case(row_id)
            await fail(
                interaction,
                "I couldn't do that. Check that I have the right permissions "
                "and that my role is above theirs.",
                after_defer=True,
            )
            return

    description = f"{member.mention} has been {past}."
    if not dm_sent:
        description += "\n*I couldn't DM them (their DMs are closed).*"

    embed = build_case_embed(
        guild, member, interaction.user, action, case, reason,
        duration, public=True, description=description,
    )
    await interaction.followup.send(embed=embed)
    await send_log(guild, embed)


# ---------------------------------------------------------------------------
# Events
# ---------------------------------------------------------------------------
@bot.event
async def setup_hook():
    for synced in await bot.tree.sync():
        command_mentions[synced.name] = synced.mention


@bot.event
async def on_ready():
    print(f"Logged in as {bot.user}")


@bot.tree.error
async def on_app_command_error(interaction: discord.Interaction, error: app_commands.AppCommandError):
    if isinstance(error, app_commands.MissingPermissions):
        message = "You don't have permission to use this command."
    else:
        message = "Something went wrong running that command."
        print(f"Command error: {error!r}")
    await fail(interaction, message)


# ---------------------------------------------------------------------------
# General
# ---------------------------------------------------------------------------
@bot.tree.command(name="ping", description="Check the bot's latency")
async def ping(interaction: discord.Interaction):
    await interaction.response.send_message(
        embed=make_embed(f"Pong! {round(bot.latency * 1000)}ms")
    )


# ---------------------------------------------------------------------------
# Info commands (anyone can use these)
# ---------------------------------------------------------------------------
def discord_time(dt):
    stamp = int(dt.timestamp())
    return f"<t:{stamp}:F> (<t:{stamp}:R>)"


def roles_text(roles):
    """Role mentions, highest first, trimmed to fit an embed field."""
    roles = sorted((r for r in roles if not r.is_default()), key=lambda r: r.position, reverse=True)
    if not roles:
        return "None"
    parts, length = [], 0
    for role in roles:
        if length + len(role.mention) + 1 > 900:
            parts.append(f"+{len(roles) - len(parts)} more")
            break
        parts.append(role.mention)
        length += len(role.mention) + 1
    return " ".join(parts)


def avatar_links(asset, custom=True):
    formats = ["png", "jpg", "webp"] if custom else ["png"]
    if custom and asset.is_animated():
        formats.append("gif")
    return " · ".join(
        f"[{fmt.upper()}]({asset.replace(size=1024, format=fmt).url})" for fmt in formats
    )


@bot.tree.command(name="userinfo", description="Show information about a user")
@app_commands.guild_only()
@app_commands.describe(user="The user to look up (leave empty for yourself)")
async def userinfo(interaction: discord.Interaction, user: Optional[discord.User] = None):
    user = user or interaction.user
    member = interaction.guild.get_member(user.id)

    fields = [
        ("Display Name", user.display_name, True),
        ("Username", user.name, True),
        ("ID", str(user.id), True),
        ("Account Created", discord_time(user.created_at), False),
    ]
    if user.bot:
        fields.insert(3, ("Bot", "Yes", True))

    if member:
        if member.joined_at:
            fields.append(("Joined Server", discord_time(member.joined_at), False))
        if member.premium_since:
            fields.append(("Boosting Since", discord_time(member.premium_since), False))
        role_count = len([r for r in member.roles if not r.is_default()])
        fields.append((f"Roles ({role_count})", roles_text(member.roles), False))
        if not member.top_role.is_default():
            fields.append(("Highest Role", member.top_role.mention, True))
    else:
        fields.append(("Server", "Not a member of this server", False))

    embed = info_embed(
        title=f"User Info | {user.display_name}",
        fields=fields,
        thumbnail=(member or user).display_avatar.url,
    )
    await interaction.response.send_message(embed=embed)


@bot.tree.command(name="serverinfo", description="Show information about this server")
@app_commands.guild_only()
async def serverinfo(interaction: discord.Interaction):
    guild = interaction.guild
    owner = f"<@{guild.owner_id}>" if guild.owner_id else "Unknown"
    channels = (
        f"{len(guild.text_channels)} text · {len(guild.voice_channels)} voice · "
        f"{len(guild.categories)} categories"
    )
    fields = [
        ("Owner", owner, True),
        ("ID", str(guild.id), True),
        ("Members", str(guild.member_count), True),
        ("Created", discord_time(guild.created_at), False),
        ("Channels", channels, False),
        ("Roles", str(len(guild.roles) - 1), True),
        ("Emojis", str(len(guild.emojis)), True),
        ("Boosts", f"Level {guild.premium_tier} ({guild.premium_subscription_count} boosts)", True),
        ("Verification", guild.verification_level.name.replace("_", " ").title(), True),
    ]
    if guild.description:
        fields.insert(0, ("Description", clip(guild.description, 500), False))

    embed = info_embed(
        title=f"Server Info | {guild.name}",
        fields=fields,
        thumbnail=guild.icon.url if guild.icon else None,
    )
    await interaction.response.send_message(embed=embed)


@bot.tree.command(name="avatar", description="Show a user's avatar in full size")
@app_commands.guild_only()
@app_commands.describe(user="The user whose avatar to show (leave empty for yourself)")
async def avatar(interaction: discord.Interaction, user: Optional[discord.User] = None):
    user = user or interaction.user
    member = interaction.guild.get_member(user.id)
    shown = (member or user).display_avatar

    has_server_avatar = member is not None and member.guild_avatar is not None
    custom = user.avatar is not None or has_server_avatar

    if has_server_avatar:
        description = f"**Server avatar:** {avatar_links(shown)}"
        if user.avatar is not None:
            description += f"\n**Global avatar:** {avatar_links(user.avatar)}"
    else:
        description = avatar_links(shown, custom)

    embed = info_embed(title=f"{user.display_name}'s Avatar", description=description)
    embed.set_image(url=shown.with_size(1024).url)
    await interaction.response.send_message(embed=embed)


# ---------------------------------------------------------------------------
# /help (lists every command, grouped by who can use it, and stays up to date by itself)
# ---------------------------------------------------------------------------
command_mentions = {}  # command name -> clickable mention, filled in after the commands sync


def mention_for(name):
    return command_mentions.get(name, f"`/{name}`")


@bot.tree.command(name="help", description="Show what the bot can do")
async def help_command(interaction: discord.Interaction):
    groups = {"Everyone": [], "Moderators": [], "Administrators": []}
    for command in sorted(bot.tree.get_commands(), key=lambda c: c.name):
        perms = command.default_permissions
        if perms is None:
            group = "Everyone"
        elif perms.administrator or perms.manage_guild:
            group = "Administrators"
        else:
            group = "Moderators"
        groups[group].append(f"{mention_for(command.name)} · {command.description}")

    sections = [f"**{name}**\n" + "\n".join(lines) for name, lines in groups.items() if lines]
    embed = info_embed(
        title=f"{bot.user.name} Commands",
        description=clip("\n\n".join(sections), 4000),
        thumbnail=bot.user.display_avatar.url,
    )
    await interaction.response.send_message(embed=embed, ephemeral=True)


# ---------------------------------------------------------------------------
# Punishments (Moderate Members / Kick Members / Ban Members)
# ---------------------------------------------------------------------------
@bot.tree.command(name="warn", description="Warn a member")
@app_commands.guild_only()
@app_commands.default_permissions(moderate_members=True)
@app_commands.checks.has_permissions(moderate_members=True)
@app_commands.describe(member="The member to warn", reason="Why they are being warned")
async def warn(interaction: discord.Interaction, member: discord.Member,
               reason: app_commands.Range[str, 1, 400]):
    await moderate(interaction, member, "Warn", "warned", reason, bot_must_outrank=False)


@bot.tree.command(name="timeout", description="Timeout a member")
@app_commands.guild_only()
@app_commands.default_permissions(moderate_members=True)
@app_commands.checks.has_permissions(moderate_members=True)
@app_commands.describe(
    member="The member to timeout",
    duration="How long, e.g. 10m, 2h, 1d (max 28d)",
    reason="Why they are being timed out",
)
async def timeout(interaction: discord.Interaction, member: discord.Member,
                  duration: str, reason: app_commands.Range[str, 1, 400]):
    parsed = parse_duration(duration)
    if not parsed:
        await fail(interaction, "Invalid duration. Use something like `10m`, `2h` or `1d` (max `28d`).")
        return
    delta, label = parsed

    async def perform(audit_reason):
        await member.timeout(delta, reason=audit_reason)

    await moderate(interaction, member, "Timeout", "timed out", reason,
                   perform=perform, duration=label)


@bot.tree.command(name="untimeout", description="Remove a member's timeout")
@app_commands.guild_only()
@app_commands.default_permissions(moderate_members=True)
@app_commands.checks.has_permissions(moderate_members=True)
@app_commands.describe(member="The member to untimeout", reason="Why the timeout is being removed")
async def untimeout(interaction: discord.Interaction, member: discord.Member,
                    reason: app_commands.Range[str, 1, 400] = "No reason provided"):
    if not member.is_timed_out():
        await fail(interaction, f"{member.mention} isn't timed out.")
        return

    async def perform(audit_reason):
        await member.timeout(None, reason=audit_reason)

    await moderate(interaction, member, "Untimeout", "removed from timeout", reason, perform=perform)


@bot.tree.command(name="kick", description="Kick a member")
@app_commands.guild_only()
@app_commands.default_permissions(kick_members=True)
@app_commands.checks.has_permissions(kick_members=True)
@app_commands.describe(member="The member to kick", reason="Why they are being kicked")
async def kick(interaction: discord.Interaction, member: discord.Member,
               reason: app_commands.Range[str, 1, 400]):
    async def perform(audit_reason):
        await member.kick(reason=audit_reason)

    await moderate(interaction, member, "Kick", "kicked", reason, perform=perform)


@bot.tree.command(name="ban", description="Ban a member")
@app_commands.guild_only()
@app_commands.default_permissions(ban_members=True)
@app_commands.checks.has_permissions(ban_members=True)
@app_commands.describe(member="The member to ban", reason="Why they are being banned")
async def ban(interaction: discord.Interaction, member: discord.Member,
              reason: app_commands.Range[str, 1, 400]):
    async def perform(audit_reason):
        await interaction.guild.ban(member, reason=audit_reason, delete_message_seconds=0)

    await moderate(interaction, member, "Ban", "banned", reason, perform=perform)


@bot.tree.command(name="softban", description="Ban then unban a member to delete their last 7 days of messages")
@app_commands.guild_only()
@app_commands.default_permissions(ban_members=True)
@app_commands.checks.has_permissions(ban_members=True)
@app_commands.describe(member="The member to softban", reason="Why they are being softbanned")
async def softban(interaction: discord.Interaction, member: discord.Member,
                  reason: app_commands.Range[str, 1, 400]):
    async def perform(audit_reason):
        await interaction.guild.ban(member, reason=audit_reason, delete_message_seconds=7 * 86400)
        await interaction.guild.unban(member, reason=f"Softban: {audit_reason}"[:512])

    await moderate(interaction, member, "Softban", "softbanned", reason, perform=perform)


async def banned_autocomplete(interaction: discord.Interaction, current: str):
    """Suggest banned users as you type (name or ID)."""
    if interaction.guild is None:
        return []
    needle = current.lower()
    choices = []
    try:
        async for entry in interaction.guild.bans(limit=1000):
            label = f"{entry.user} ({entry.user.id})"
            if needle in label.lower():
                choices.append(app_commands.Choice(name=label[:100], value=str(entry.user.id)))
                if len(choices) >= 25:
                    break
    except discord.HTTPException:
        pass
    return choices


@bot.tree.command(name="unban", description="Unban a user")
@app_commands.guild_only()
@app_commands.default_permissions(ban_members=True)
@app_commands.checks.has_permissions(ban_members=True)
@app_commands.describe(user="Pick a banned user, or paste their user ID", reason="Why they are being unbanned")
@app_commands.autocomplete(user=banned_autocomplete)
async def unban(interaction: discord.Interaction, user: str,
                reason: app_commands.Range[str, 1, 400] = "No reason provided"):
    if not user.strip().isdigit():
        await fail(interaction, "Pick a banned user from the list, or paste their user ID.")
        return

    await interaction.response.defer()
    guild = interaction.guild
    target = await resolve_user(int(user.strip()))
    if target is None:
        await fail(interaction, "I couldn't find a user with that ID.", after_defer=True)
        return

    row_id, case = create_case(guild.id, target.id, interaction.user.id, "Unban", reason)
    audit_reason = f"[Case #{case}] {interaction.user} ({interaction.user.id}): {reason}"[:512]

    try:
        await guild.unban(target, reason=audit_reason)
    except discord.NotFound:
        delete_case(row_id)
        await fail(interaction, "That user isn't banned.", after_defer=True)
        return
    except discord.HTTPException:
        delete_case(row_id)
        await fail(interaction, "I couldn't do that. Check that I have the Ban Members permission.",
                   after_defer=True)
        return

    dm_embed = build_case_embed(guild, target, interaction.user, "Unban", case, reason)
    dm_sent = await send_dm(target, dm_embed)

    description = f"{target.mention} has been unbanned."
    if not dm_sent:
        description += "\n*I couldn't DM them.*"
    embed = build_case_embed(
        guild, target, interaction.user, "Unban", case, reason,
        public=True, description=description,
    )
    await interaction.followup.send(embed=embed)
    await send_log(guild, embed)


# ---------------------------------------------------------------------------
# Case lookup and warning management (Moderate Members). Lookups are private.
# ---------------------------------------------------------------------------
@bot.tree.command(name="warnings", description="View a member's active warnings")
@app_commands.guild_only()
@app_commands.default_permissions(moderate_members=True)
@app_commands.checks.has_permissions(moderate_members=True)
@app_commands.describe(user="The user to look up")
async def warnings_cmd(interaction: discord.Interaction, user: discord.User):
    rows = active_warnings(interaction.guild.id, user.id)

    if not rows:
        description = f"{user.mention} has no active warnings."
    else:
        shown = rows[:10]
        description = "\n\n".join(
            f"**Case #{r[1]}** · <t:{unix(r[4])}:R> · by <@{r[3]}>\n{clip(r[2], 150)}"
            for r in shown
        )
        if len(rows) > len(shown):
            description += f"\n\n*...and {len(rows) - len(shown)} older. Use /history to see everything.*"

    embed = info_embed(
        title=f"Warnings for {user.display_name} ({len(rows)})",
        description=description,
        thumbnail=user.display_avatar.url,
    )
    await interaction.response.send_message(embed=embed, ephemeral=True)


@bot.tree.command(name="case", description="Look up a case by its number")
@app_commands.guild_only()
@app_commands.default_permissions(moderate_members=True)
@app_commands.checks.has_permissions(moderate_members=True)
@app_commands.describe(number="The case number")
async def case_lookup(interaction: discord.Interaction, number: app_commands.Range[int, 1, 1000000]):
    await interaction.response.defer(ephemeral=True)
    row = get_case(interaction.guild.id, number)
    if not row:
        await fail(interaction, f"I couldn't find case #{number}.")
        return

    _, num, user_id, mod_id, action, reason, created_at, removed = row
    target = await resolve_user(user_id)

    fields = [
        ("Action", action, True),
        ("User", f"<@{user_id}>", True),
        ("Moderator", f"<@{mod_id}>", True),
        ("Date", f"<t:{unix(created_at)}:F>", False),
        ("Reason", reason, False),
    ]
    if action == "Warn":
        fields.append(("Status", "Removed" if removed else "Active", False))

    embed = info_embed(
        title=f"Case #{num}",
        fields=fields,
        thumbnail=target.display_avatar.url if target else None,
    )
    await interaction.followup.send(embed=embed, ephemeral=True)


@bot.tree.command(name="history", description="View every moderation case for a user")
@app_commands.guild_only()
@app_commands.default_permissions(moderate_members=True)
@app_commands.checks.has_permissions(moderate_members=True)
@app_commands.describe(user="The user to look up")
async def history_cmd(interaction: discord.Interaction, user: discord.User):
    rows = db.execute(
        "SELECT case_number, action, reason, created_at, removed FROM cases "
        "WHERE guild_id = ? AND user_id = ? ORDER BY case_number DESC",
        (interaction.guild.id, user.id),
    ).fetchall()

    if not rows:
        description = f"{user.mention} has no moderation history."
    else:
        shown = rows[:10]
        description = "\n\n".join(
            f"**Case #{n}** · {action}{' (removed)' if removed else ''} · <t:{unix(created)}:R>\n"
            f"{clip(reason, 80)}"
            for n, action, reason, created, removed in shown
        )
        if len(rows) > len(shown):
            description += f"\n\n*...and {len(rows) - len(shown)} older cases. Use /case to view one.*"

    embed = info_embed(
        title=f"History for {user.display_name} ({len(rows)})",
        description=description,
        thumbnail=user.display_avatar.url,
    )
    await interaction.response.send_message(embed=embed, ephemeral=True)


@bot.tree.command(name="delwarn", description="Remove warnings from a user")
@app_commands.guild_only()
@app_commands.default_permissions(moderate_members=True)
@app_commands.checks.has_permissions(moderate_members=True)
@app_commands.describe(
    user="The user to remove warnings from",
    case="Remove one specific warning by its case number",
    amount="Or remove their most recent warnings (default 1)",
)
async def delwarn(interaction: discord.Interaction, user: discord.User,
                  case: Optional[int] = None, amount: Optional[int] = None):
    if case is not None and amount is not None:
        await fail(interaction, "Use either a case number or an amount, not both.")
        return
    if case is not None and case < 1:
        await fail(interaction, "That isn't a valid case number.")
        return
    if amount is not None and not 1 <= amount <= 50:
        await fail(interaction, "Amount must be between 1 and 50.")
        return

    rows = active_warnings(interaction.guild.id, user.id)
    if not rows:
        await fail(interaction, f"{user.mention} has no active warnings.")
        return

    if case is not None:
        chosen = [r for r in rows if r[1] == case]
        if not chosen:
            await fail(interaction, f"{user.mention} doesn't have an active warning with case #{case}.")
            return
    else:
        chosen = rows[: amount or 1]

    remove_warnings([r[0] for r in chosen])
    embed = info_embed(
        title="Warnings Removed",
        fields=[
            ("User", user.mention, True),
            ("Moderator", interaction.user.mention, True),
            ("Removed", ", ".join(f"#{r[1]}" for r in chosen), False),
            ("Remaining Warnings", str(len(rows) - len(chosen)), False),
        ],
        thumbnail=user.display_avatar.url,
    )
    await interaction.response.send_message(embed=embed)
    await send_log(interaction.guild, embed)


@bot.tree.command(name="clearwarnings", description="Remove all of a user's warnings")
@app_commands.guild_only()
@app_commands.default_permissions(moderate_members=True)
@app_commands.checks.has_permissions(moderate_members=True)
@app_commands.describe(user="The user to clear")
async def clearwarnings(interaction: discord.Interaction, user: discord.User):
    rows = active_warnings(interaction.guild.id, user.id)
    if not rows:
        await fail(interaction, f"{user.mention} has no active warnings.")
        return

    remove_warnings([r[0] for r in rows])
    embed = info_embed(
        title="Warnings Cleared",
        fields=[
            ("User", user.mention, True),
            ("Moderator", interaction.user.mention, True),
            ("Warnings Removed", str(len(rows)), False),
        ],
        thumbnail=user.display_avatar.url,
    )
    await interaction.response.send_message(embed=embed)
    await send_log(interaction.guild, embed)


@bot.tree.command(name="reason", description="Edit the reason on a case")
@app_commands.guild_only()
@app_commands.default_permissions(moderate_members=True)
@app_commands.checks.has_permissions(moderate_members=True)
@app_commands.describe(case="The case number", new_reason="The new reason")
async def edit_reason(interaction: discord.Interaction,
                      case: app_commands.Range[int, 1, 1000000],
                      new_reason: app_commands.Range[str, 1, 400]):
    row = get_case(interaction.guild.id, case)
    if not row:
        await fail(interaction, f"I couldn't find case #{case}.")
        return

    old_reason = row[5]
    db.execute(
        "UPDATE cases SET reason = ? WHERE guild_id = ? AND case_number = ?",
        (new_reason, interaction.guild.id, case),
    )
    db.commit()

    embed = info_embed(
        title=f"Case #{case} Updated",
        fields=[
            ("Moderator", interaction.user.mention, False),
            ("Old Reason", old_reason, False),
            ("New Reason", new_reason, False),
        ],
    )
    await interaction.response.send_message(embed=embed)
    await send_log(interaction.guild, embed)


# ---------------------------------------------------------------------------
# Channel and member tools
# ---------------------------------------------------------------------------
@bot.tree.command(name="purge", description="Delete recent messages in this channel")
@app_commands.guild_only()
@app_commands.default_permissions(manage_messages=True)
@app_commands.checks.has_permissions(manage_messages=True)
@app_commands.describe(amount="How many messages to delete (1-100)")
async def purge(interaction: discord.Interaction, amount: app_commands.Range[int, 1, 100]):
    channel = interaction.channel
    if not hasattr(channel, "purge"):
        await fail(interaction, "I can't purge messages in this kind of channel.")
        return

    await interaction.response.defer(ephemeral=True)
    purging.add(channel.id)
    try:
        deleted = await channel.purge(
            limit=amount,
            reason=f"Purge by {interaction.user} ({interaction.user.id})",
        )
    except discord.HTTPException:
        purging.discard(channel.id)
        await fail(
            interaction,
            "I couldn't delete those messages. Check that I have Manage Messages "
            "and Read Message History in this channel.",
        )
        return
    # keep ignoring the delete events for a few seconds, they arrive after purge() returns
    asyncio.get_running_loop().call_later(5, purging.discard, channel.id)

    count = len(deleted)
    await interaction.followup.send(
        embed=make_embed(f"Deleted {count} message{'s' if count != 1 else ''}."),
        ephemeral=True,
    )
    log = log_embed(
        "Messages Purged",
        description=f"**{count} message{'s' if count != 1 else ''} purged in {channel.mention}**",
        fields=[("Moderator", interaction.user.mention, True)],
        footer=f"Moderator ID: {interaction.user.id}",
    )
    await send_log(interaction.guild, log, transcript_file(deleted))


@bot.tree.command(name="slowmode", description="Set slowmode in this channel")
@app_commands.guild_only()
@app_commands.default_permissions(manage_channels=True)
@app_commands.checks.has_permissions(manage_channels=True)
@app_commands.describe(seconds="Seconds between messages (0 turns it off, max 21600)")
async def slowmode(interaction: discord.Interaction, seconds: app_commands.Range[int, 0, 21600]):
    channel = interaction.channel
    if not isinstance(channel, (discord.TextChannel, discord.Thread)):
        await fail(interaction, "Slowmode can only be set in text channels and threads.")
        return

    try:
        await channel.edit(
            slowmode_delay=seconds,
            reason=f"Slowmode by {interaction.user} ({interaction.user.id})",
        )
    except discord.HTTPException:
        await fail(interaction, "I couldn't change slowmode. Check that I have Manage Channels here.")
        return

    embed = info_embed(
        title="Slowmode Updated",
        fields=[
            ("Moderator", interaction.user.mention, True),
            ("Slowmode", "Off" if seconds == 0 else f"{seconds}s", True),
        ],
    )
    await interaction.response.send_message(embed=embed)
    await send_log(interaction.guild, embed)


@bot.tree.command(name="lock", description="Stop members from sending messages in this channel")
@app_commands.guild_only()
@app_commands.default_permissions(manage_channels=True)
@app_commands.checks.has_permissions(manage_channels=True)
@app_commands.describe(reason="Why the channel is being locked")
async def lock(interaction: discord.Interaction,
               reason: app_commands.Range[str, 1, 400] = "No reason provided"):
    channel = interaction.channel
    if not isinstance(channel, discord.TextChannel):
        await fail(interaction, "I can only lock text channels.")
        return

    everyone = interaction.guild.default_role
    overwrite = channel.overwrites_for(everyone)
    if overwrite.send_messages is False:
        await fail(interaction, "This channel is already locked.")
        return

    overwrite.send_messages = False
    overwrite.send_messages_in_threads = False
    try:
        await channel.set_permissions(
            everyone, overwrite=overwrite,
            reason=f"Lock by {interaction.user} ({interaction.user.id}): {reason}"[:512],
        )
    except discord.HTTPException:
        await fail(interaction, "I couldn't lock this channel. Check that I have Manage Channels "
                                "and Manage Roles here.")
        return

    embed = info_embed(
        title="Channel Locked",
        fields=[
            ("Channel", channel.mention, True),
            ("Moderator", interaction.user.mention, True),
            ("Reason", reason, False),
        ],
    )
    await interaction.response.send_message(embed=embed)
    await send_log(interaction.guild, embed)


@bot.tree.command(name="unlock", description="Let members send messages in this channel again")
@app_commands.guild_only()
@app_commands.default_permissions(manage_channels=True)
@app_commands.checks.has_permissions(manage_channels=True)
@app_commands.describe(reason="Why the channel is being unlocked")
async def unlock(interaction: discord.Interaction,
                 reason: app_commands.Range[str, 1, 400] = "No reason provided"):
    channel = interaction.channel
    if not isinstance(channel, discord.TextChannel):
        await fail(interaction, "I can only unlock text channels.")
        return

    everyone = interaction.guild.default_role
    overwrite = channel.overwrites_for(everyone)
    if overwrite.send_messages is not False:
        await fail(interaction, "This channel isn't locked.")
        return

    overwrite.send_messages = None
    overwrite.send_messages_in_threads = None
    try:
        await channel.set_permissions(
            everyone,
            overwrite=None if overwrite.is_empty() else overwrite,
            reason=f"Unlock by {interaction.user} ({interaction.user.id}): {reason}"[:512],
        )
    except discord.HTTPException:
        await fail(interaction, "I couldn't unlock this channel. Check that I have Manage Channels "
                                "and Manage Roles here.")
        return

    embed = info_embed(
        title="Channel Unlocked",
        fields=[
            ("Channel", channel.mention, True),
            ("Moderator", interaction.user.mention, True),
            ("Reason", reason, False),
        ],
    )
    await interaction.response.send_message(embed=embed)
    await send_log(interaction.guild, embed)


@bot.tree.command(name="nick", description="Change or reset a member's nickname")
@app_commands.guild_only()
@app_commands.default_permissions(manage_nicknames=True)
@app_commands.checks.has_permissions(manage_nicknames=True)
@app_commands.describe(member="The member to rename", nickname="The new nickname (leave empty to reset)")
async def nick(interaction: discord.Interaction, member: discord.Member,
               nickname: Optional[str] = None):
    nickname = (nickname or "").strip() or None
    if nickname and len(nickname) > 32:
        await fail(interaction, "Nicknames can be at most 32 characters.")
        return

    error = check_target(interaction, member)
    if error:
        await fail(interaction, error)
        return

    old_name = member.display_name
    try:
        await member.edit(
            nick=nickname,
            reason=f"Nickname change by {interaction.user} ({interaction.user.id})",
        )
    except discord.HTTPException:
        await fail(interaction, "I couldn't change that nickname. Check that I have Manage Nicknames "
                                "and that my role is above theirs.")
        return

    embed = info_embed(
        title="Nickname Updated",
        fields=[
            ("User", member.mention, True),
            ("Moderator", interaction.user.mention, True),
            ("Old Nickname", old_name, False),
            ("New Nickname", nickname or "Reset", False),
        ],
        thumbnail=member.display_avatar.url,
    )
    await interaction.response.send_message(embed=embed)
    await send_log(interaction.guild, embed)


# ---------------------------------------------------------------------------
# Counting game
# ---------------------------------------------------------------------------
@bot.tree.command(name="countingset", description="Set the channel for the counting game")
@app_commands.guild_only()
@app_commands.default_permissions(manage_guild=True)
@app_commands.checks.has_permissions(manage_guild=True)
@app_commands.describe(channel="The channel where people will count")
async def countingset(interaction: discord.Interaction, channel: discord.TextChannel):
    perms = channel.permissions_for(interaction.guild.me)
    missing = [
        name for name, ok in (
            ("View Channel", perms.view_channel),
            ("Send Messages", perms.send_messages),
            ("Embed Links", perms.embed_links),
            ("Add Reactions", perms.add_reactions),
            ("Read Message History", perms.read_message_history),
        ) if not ok
    ]
    if missing:
        await fail(interaction, f"I'm missing these permissions in {channel.mention}: {', '.join(missing)}.")
        return

    guild = interaction.guild
    row = db.execute("SELECT channel_id FROM counting WHERE guild_id = ?", (guild.id,)).fetchone()
    old_id = row[0] if row and row[0] != channel.id else None
    state = set_counting_channel(guild.id, channel.id)

    fields = [
        ("Next Number", str(state["current_count"] + 1), True),
        ("High Score", str(state["high_score"]), True),
        ("Set By", interaction.user.mention, False),
    ]
    if old_id:
        fields.insert(0, ("Previous Channel", f"<#{old_id}>", False))
    embed = info_embed(
        title="Counting Channel Set",
        description=f"People can now count in {channel.mention}.",
        fields=fields,
    )
    old_channel = guild.get_channel(old_id) if old_id else None
    if old_channel is not None:  # tell people in the old channel where counting went
        try:
            await old_channel.send(embed=info_embed(
                title="Counting Moved",
                description=f"Counting has moved to {channel.mention}. Messages here no longer count.",
            ))
        except discord.HTTPException:
            pass
    await interaction.response.send_message(embed=embed)
    await send_log(interaction.guild, embed)

    if channel.id != interaction.channel_id:
        rules = info_embed(
            title="Counting",
            description="Count up one number at a time, starting from the next number.\n"
                        "You can't count twice in a row, and getting a number wrong resets the count.\n"
                        "Chat messages that aren't numbers are fine.",
            fields=[("Next Number", str(state["current_count"] + 1), True)],
        )
        try:
            await channel.send(embed=rules)
        except discord.HTTPException:
            pass


@bot.listen("on_message")
async def counting_on_message(message):
    state = counting_state.get(message.channel.id)
    if state is None or message.guild is None or message.author.bot:
        return

    content = message.content.strip()
    if not re.fullmatch(r"\d{1,18}", content):
        return  # normal chat is allowed in the counting channel

    number = int(content)
    expected = state["current_count"] + 1
    twice_in_a_row = message.author.id == state["last_user_id"]

    if number == expected and not twice_in_a_row:
        # update the state straight away so two people typing at once can't both count
        state["current_count"] = number
        state["last_user_id"] = message.author.id
        state["last_message_id"] = message.id
        state["high_score"] = max(state["high_score"], number)
        save_counting(state)
        try:
            await message.add_reaction("✅")
        except discord.HTTPException:
            pass
        return

    # wrong number (or counting twice in a row): reset
    previous = state["current_count"]
    state["current_count"] = 0
    state["last_user_id"] = None
    state["last_message_id"] = None
    save_counting(state)

    if previous == 0:
        text = f"{message.author.mention} ruined it right at the start!"
    else:
        text = f"{message.author.mention} ruined it at **{previous}**!"
    if number == expected:
        text += "\nYou can't count twice in a row."
    else:
        text += f"\nThe next number was **{expected}**, not **{number}**."
    text += f"\nThe count is back to **0**, so start again from **1**.\nHigh score: **{state['high_score']}**"

    try:
        await message.add_reaction("❌")
    except discord.HTTPException:
        pass
    embed = info_embed(
        title="Count Ruined",
        description=text,
        thumbnail=message.author.display_avatar.url,
    )
    try:
        await message.channel.send(embed=embed)
    except discord.HTTPException:
        pass


async def _counting_notice(channel_id, text):
    channel = bot.get_channel(channel_id)
    if channel is None:
        return
    try:
        await channel.send(embed=info_embed(description=text))
    except discord.HTTPException:
        pass


@bot.listen("on_raw_message_delete")
async def counting_on_delete(payload):
    state = counting_state.get(payload.channel_id)
    if state is None or state["current_count"] == 0 or payload.message_id != state["last_message_id"]:
        return
    state["last_message_id"] = None
    save_counting(state)
    await _counting_notice(
        payload.channel_id,
        f"<@{state['last_user_id']}> deleted their number! "
        f"The next number is **{state['current_count'] + 1}**.",
    )


@bot.listen("on_raw_message_edit")
async def counting_on_edit(payload):
    state = counting_state.get(payload.channel_id)
    if state is None or state["current_count"] == 0 or payload.message_id != state["last_message_id"]:
        return
    content = payload.data.get("content")
    if content is None:
        return
    content = content.strip()
    if re.fullmatch(r"\d{1,18}", content) and int(content) == state["current_count"]:
        return  # same number, nothing changed
    state["last_message_id"] = None
    save_counting(state)
    await _counting_notice(
        payload.channel_id,
        f"<@{state['last_user_id']}> edited their number! "
        f"The next number is **{state['current_count'] + 1}**.",
    )


# ---------------------------------------------------------------------------
# Levelling
# ---------------------------------------------------------------------------
XP_COOLDOWN = 10  # seconds between XP gains per member
last_xp_gain = {}


def progress_bar(progress, need, width=12):
    filled = int(width * progress / need) if need else 0
    return "▰" * filled + "▱" * (width - filled)


async def announce_level_up(message, level, new_role=None):
    description = f"{message.author.mention} reached **level {level}**!"
    if new_role is not None:
        description += f"\nThey earned the {new_role.mention} role."
    embed = info_embed(
        title="Level Up!",
        description=description,
        thumbnail=message.author.display_avatar.url,
    )
    channel_id = level_channels.get(message.guild.id)
    targets = []
    if channel_id and message.guild.get_channel(channel_id):
        targets.append(message.guild.get_channel(channel_id))
    targets.append(message.channel)  # fallback if the level channel can't be used
    for channel in targets:
        try:
            await channel.send(embed=embed)
            return
        except discord.HTTPException:
            continue


@bot.listen("on_message")
async def levels_on_message(message):
    if message.guild is None or message.author.bot or message.channel.id in counting_state:
        return
    key = (message.guild.id, message.author.id)
    now = time.monotonic()
    if now - last_xp_gain.get(key, -XP_COOLDOWN) < XP_COOLDOWN:
        return
    last_xp_gain[key] = now

    old_xp, new_xp = add_xp(message.guild.id, message.author.id, random.randint(15, 25))
    new_level = level_from_xp(new_xp)[0]
    if new_level > level_from_xp(old_xp)[0]:
        new_role, removed = await apply_level_role(message.author, new_level)
        await announce_level_up(message, new_level, new_role)
        if new_role or removed:
            fields = []
            if new_role:
                fields.append(("Role Added", new_role.mention, True))
            if removed:
                fields.append(("Role Removed", role_list(removed), True))
            await send_log(message.guild, log_embed(
                "Level Role Updated", user=message.author,
                description=f"{message.author.mention} reached **level {new_level}**.",
                fields=fields,
            ))


@bot.tree.command(name="rank", description="Check your rank, or another member's")
@app_commands.guild_only()
@app_commands.describe(user="The member to check (leave empty for yourself)")
async def rank(interaction: discord.Interaction, user: Optional[discord.Member] = None):
    member = user or interaction.user
    xp = get_xp(interaction.guild.id, member.id)
    level, progress = level_from_xp(xp)
    need = xp_needed(level)

    board = ranked_members(interaction.guild)
    position = next((i for i, (uid, _) in enumerate(board, 1) if uid == member.id), None)

    embed = info_embed(
        title=f"Rank | {member.display_name}",
        description=f"{progress_bar(progress, need)}  {int(100 * progress / need)}% to level {level + 1}",
        fields=[
            ("Rank", f"#{position} of {len(board)}" if position else "Unranked", True),
            ("Level", str(level), True),
            ("XP", f"{progress:,} / {need:,}", True),
            ("Total XP", f"{xp:,}", True),
        ],
        thumbnail=member.display_avatar.url,
    )
    await interaction.response.send_message(embed=embed)


@bot.tree.command(name="leaderboard", description="Show the server's top members by XP")
@app_commands.guild_only()
@app_commands.describe(page="Which page to show")
async def leaderboard(interaction: discord.Interaction, page: app_commands.Range[int, 1, 1000] = 1):
    guild = interaction.guild
    board = ranked_members(guild)
    if not board:
        await interaction.response.send_message(
            embed=info_embed(title=f"Leaderboard | {guild.name}",
                             description="Nobody has earned any XP yet. Start chatting!")
        )
        return

    pages = -(-len(board) // 10)
    page = min(page, pages)
    start = (page - 1) * 10
    medals = {1: "🥇", 2: "🥈", 3: "🥉"}
    lines = [
        f"{medals.get(place, f'**{place}.**')} <@{uid}> · Level {level_from_xp(xp)[0]} · {xp:,} XP"
        for place, (uid, xp) in enumerate(board[start:start + 10], start + 1)
    ]
    embed = info_embed(
        title=f"Leaderboard | {guild.name}",
        description="\n".join(lines),
        thumbnail=guild.icon.url if guild.icon else None,
    )
    embed.set_footer(text=f"Page {page} of {pages} · Sent via {bot.user.name}")
    await interaction.response.send_message(embed=embed)


@bot.tree.command(name="levelset", description="Set a member's level")
@app_commands.guild_only()
@app_commands.default_permissions(administrator=True)
@app_commands.checks.has_permissions(administrator=True)
@app_commands.describe(user="The member to change", level=f"The level to set (0-{MAX_LEVEL})")
async def levelset(interaction: discord.Interaction, user: discord.Member,
                   level: app_commands.Range[int, 0, MAX_LEVEL]):
    if user.bot:
        await fail(interaction, "Bots don't earn XP.")
        return

    old_level = level_from_xp(get_xp(interaction.guild.id, user.id))[0]
    set_xp(interaction.guild.id, user.id, total_xp_for_level(level))
    added, removed = await apply_level_role(user, level)

    fields = [
        ("User", user.mention, True),
        ("Moderator", interaction.user.mention, True),
        ("Level", f"{old_level} → {level}", False),
    ]
    if added:
        fields.append(("Role Added", added.mention, True))
    if removed:
        fields.append(("Role Removed", role_list(removed), True))
    embed = info_embed(
        title="Level Set",
        fields=fields,
        thumbnail=user.display_avatar.url,
    )
    await interaction.response.send_message(embed=embed)
    await send_log(interaction.guild, embed)


@bot.tree.command(name="levelchannelset", description="Set the channel for level-up messages")
@app_commands.guild_only()
@app_commands.default_permissions(administrator=True)
@app_commands.checks.has_permissions(administrator=True)
@app_commands.describe(channel="Where to announce level-ups (leave empty to announce in the channel they chat in)")
async def levelchannelset(interaction: discord.Interaction,
                          channel: Optional[discord.TextChannel] = None):
    if channel is not None:
        perms = channel.permissions_for(interaction.guild.me)
        missing = [
            name for name, ok in (
                ("View Channel", perms.view_channel),
                ("Send Messages", perms.send_messages),
                ("Embed Links", perms.embed_links),
            ) if not ok
        ]
        if missing:
            await fail(interaction, f"I'm missing these permissions in {channel.mention}: {', '.join(missing)}.")
            return

    old_id = level_channels.get(interaction.guild.id)
    set_level_channel(interaction.guild.id, channel.id if channel else None)
    embed = info_embed(
        title="Level Channel Set" if channel else "Level Channel Reset",
        description=(f"Level-ups will be announced in {channel.mention}." if channel
                     else "Level-ups will be announced in the channel the member is chatting in."),
        fields=[
            ("Previous", f"<#{old_id}>" if old_id else "Not set (announced where they chat)", True),
            ("Set By", interaction.user.mention, True),
        ],
    )
    await interaction.response.send_message(embed=embed)
    await send_log(interaction.guild, embed)


# ---------------------------------------------------------------------------
# Level roles: a member holds only the highest level role they've earned
# ---------------------------------------------------------------------------
def level_role_targets(guild):
    """[(level, Role)] for level roles that still exist, lowest level first."""
    pairs = []
    for level, role_id in level_role_rows(guild.id):
        role = guild.get_role(role_id)
        if role is not None:
            pairs.append((level, role))
    return pairs


async def apply_level_role(member, level, extra_remove=()):
    """Give the member the one level role for `level` and take away their other level roles.
    Returns (role_added_or_None, [roles_removed])."""
    pairs = level_role_targets(member.guild)
    configured = {role.id for _, role in pairs} | set(extra_remove)
    if not configured:
        return None, []

    target = None
    for needed, role in pairs:
        if level >= needed:
            target = role  # ends on the highest role they qualify for

    remove = [r for r in member.roles if r.id in configured and (target is None or r.id != target.id)]
    add = target if target is not None and target not in member.roles else None
    try:
        if remove:
            await member.remove_roles(*remove, reason="Level roles: only the highest one is kept")
        if add:
            await member.add_roles(add, reason=f"Reached level {level}")
    except discord.HTTPException:
        return None, []
    return add, remove


async def sync_level_roles(guild, extra_remove=()):
    """Make everyone's level role match their XP. Returns how many members were changed."""
    pairs = level_role_targets(guild)
    configured = {role.id for _, role in pairs} | set(extra_remove)
    if not configured:
        return 0

    xp_by_user = dict(db.execute("SELECT user_id, xp FROM levels WHERE guild_id = ?", (guild.id,)))
    members = {uid: guild.get_member(uid) for uid in xp_by_user}
    members = {uid: m for uid, m in members.items() if m is not None}
    for role_id in configured:  # also catch people holding a level role they haven't earned
        role = guild.get_role(role_id)
        if role is not None:
            for m in role.members:
                members[m.id] = m

    changed = 0
    for uid, member in members.items():
        if member.bot:
            continue
        added, removed = await apply_level_role(member, level_from_xp(xp_by_user.get(uid, 0))[0], extra_remove)
        if added or removed:
            changed += 1
    return changed


async def check_role_usable(interaction, role):
    """Return an error message if the bot can't hand this role out, else None."""
    me = interaction.guild.me
    if role.is_default() or role.managed:
        return "That role can't be used as a level role (it's @everyone or managed by a bot or integration)."
    if not me.guild_permissions.manage_roles:
        return "I need the **Manage Roles** permission to hand out level roles."
    if role >= me.top_role:
        return (f"My highest role needs to be above {role.mention}, otherwise I can't give it out. "
                "Drag my role higher in Server Settings → Roles.")
    return None


@bot.tree.command(name="levelrole-add", description="Give a role to members who reach a level")
@app_commands.guild_only()
@app_commands.default_permissions(administrator=True)
@app_commands.checks.has_permissions(administrator=True)
@app_commands.describe(role="The role to give out", level="The level members need to reach to get it")
async def levelrole_add(interaction: discord.Interaction, role: discord.Role,
                        level: app_commands.Range[int, 1, MAX_LEVEL]):
    error = await check_role_usable(interaction, role)
    if error:
        await fail(interaction, error)
        return

    await interaction.response.defer()
    guild = interaction.guild
    replaced = add_level_role(guild.id, level, role.id)
    changed = await sync_level_roles(guild)

    fields = [
        ("Role", role.mention, True),
        ("Level Required", str(level), True),
        ("Members Updated", str(changed), True),
    ]
    if replaced:
        fields.append(("Replaced", "\n".join(f"Level {lvl}: <@&{rid}>" for lvl, rid in replaced), False))
    embed = info_embed(
        title="Level Role Added",
        description=f"Members who reach **level {level}** get {role.mention}. It replaces their previous level role.",
        fields=fields + [("Set By", interaction.user.mention, False)],
    )
    await interaction.followup.send(embed=embed)
    await send_log(guild, embed)


@bot.tree.command(name="levelrole-remove", description="Stop giving out a level role")
@app_commands.guild_only()
@app_commands.default_permissions(administrator=True)
@app_commands.checks.has_permissions(administrator=True)
@app_commands.describe(role="The level role to remove")
async def levelrole_remove(interaction: discord.Interaction, role: discord.Role):
    level = next((lvl for lvl, rid in level_role_rows(interaction.guild.id) if rid == role.id), None)
    if not remove_level_role(interaction.guild.id, role.id):
        await fail(interaction, f"{role.mention} isn't a level role.")
        return

    await interaction.response.defer()
    # the role is taken off everyone who had it, and members drop to the next role they qualify for
    changed = await sync_level_roles(interaction.guild, extra_remove=(role.id,))
    embed = info_embed(
        title="Level Role Removed",
        description=f"{role.mention} is no longer a level role, and was taken off the members who had it.",
        fields=[
            ("Level It Was For", str(level), True),
            ("Members Updated", str(changed), True),
            ("Removed By", interaction.user.mention, True),
        ],
    )
    await interaction.followup.send(embed=embed)
    await send_log(interaction.guild, embed)


@bot.tree.command(name="levelrole-list", description="Show which roles you get at which levels")
@app_commands.guild_only()
async def levelrole_list(interaction: discord.Interaction):
    rows = level_role_rows(interaction.guild.id)
    if not rows:
        description = "No level roles have been set up yet."
    else:
        description = "\n".join(
            f"**Level {level}** → "
            f"{f'<@&{role_id}>' if interaction.guild.get_role(role_id) else '*(deleted role)*'}"
            for level, role_id in rows
        )
    await interaction.response.send_message(
        embed=info_embed(title="Level Roles", description=description)
    )


@bot.tree.command(name="levelreset", description="Reset everyone's XP and levels in this server")
@app_commands.guild_only()
@app_commands.default_permissions(administrator=True)
@app_commands.checks.has_permissions(administrator=True)
@app_commands.describe(confirm="Turn this on to confirm. This deletes everyone's XP and can't be undone.")
async def levelreset(interaction: discord.Interaction, confirm: bool = False):
    if not confirm:
        await fail(interaction, "This deletes **everyone's** XP and levels and can't be undone. "
                                "Run the command again with **confirm** turned on if you're sure.")
        return

    await interaction.response.defer()
    guild = interaction.guild
    count = reset_levels(guild.id)
    for key in [k for k in last_xp_gain if k[0] == guild.id]:
        del last_xp_gain[key]
    changed = await sync_level_roles(guild)  # everyone is level 0 now, so level roles come off

    embed = info_embed(
        title="Levels Reset",
        description="Everyone is back to level 0.",
        fields=[
            ("Members Reset", str(count), True),
            ("Roles Updated", str(changed), True),
            ("Reset By", interaction.user.mention, False),
        ],
    )
    await interaction.followup.send(embed=embed)
    await send_log(guild, embed)


# ---------------------------------------------------------------------------
# Welcome messages
# ---------------------------------------------------------------------------
def welcome_embed(member):
    guild = member.guild
    embed = discord.Embed(
        title=f"Welcome to {guild.name} {member.display_name}!",
        description=f"We now have **{guild.member_count}** members!",
        color=COLOR,
    )
    embed.set_thumbnail(url=member.display_avatar.url)  # their picture, top right
    embed.set_footer(text=f"User ID: {member.id}")
    return embed


@bot.listen("on_member_join")
async def send_welcome(member):
    if member.bot:
        return
    channel_id = welcome_channels.get(member.guild.id)
    channel = member.guild.get_channel(channel_id) if channel_id else None
    if channel is None:
        return
    try:
        await channel.send(f"Welcome {member.mention}!", embed=welcome_embed(member))
    except discord.HTTPException:
        pass


@bot.tree.command(name="welcomeset", description="Set the channel for welcome messages")
@app_commands.guild_only()
@app_commands.default_permissions(administrator=True)
@app_commands.checks.has_permissions(administrator=True)
@app_commands.describe(channel="Where to welcome new members (leave empty to turn welcome messages off)")
async def welcomeset(interaction: discord.Interaction, channel: Optional[discord.TextChannel] = None):
    if channel is not None:
        perms = channel.permissions_for(interaction.guild.me)
        missing = [
            name for name, ok in (
                ("View Channel", perms.view_channel),
                ("Send Messages", perms.send_messages),
                ("Embed Links", perms.embed_links),
            ) if not ok
        ]
        if missing:
            await fail(interaction, f"I'm missing these permissions in {channel.mention}: {', '.join(missing)}.")
            return

    guild = interaction.guild
    old_id = welcome_channels.get(guild.id)
    set_welcome_channel(guild.id, channel.id if channel else None)

    embed = info_embed(
        title="Welcome Channel Set" if channel else "Welcome Messages Off",
        description=(f"New members will be welcomed in {channel.mention}." if channel
                     else "New members will no longer be welcomed."),
        fields=[
            ("Previous", f"<#{old_id}>" if old_id else "Not set", True),
            ("Set By", interaction.user.mention, True),
        ],
    )
    await interaction.response.send_message(embed=embed)
    await send_log(guild, embed)

    if channel is not None:  # show the admin what it will look like, using themselves as the new member
        await interaction.followup.send(
            content=f"Preview of the welcome message:\n\nWelcome {interaction.user.mention}!",
            embed=welcome_embed(interaction.user),
            ephemeral=True,
        )


# ---------------------------------------------------------------------------
# /setlogs (administrators only)
# ---------------------------------------------------------------------------
@bot.tree.command(name="setlogs", description="Set the channel where the bot logs server activity")
@app_commands.guild_only()
@app_commands.default_permissions(administrator=True)
@app_commands.checks.has_permissions(administrator=True)
@app_commands.describe(channel="The channel to send logs to")
async def setlogs(interaction: discord.Interaction, channel: discord.TextChannel):
    perms = channel.permissions_for(interaction.guild.me)
    missing = [
        name for name, ok in (
            ("View Channel", perms.view_channel),
            ("Send Messages", perms.send_messages),
            ("Embed Links", perms.embed_links),
        ) if not ok
    ]
    if missing:
        await fail(interaction, f"I'm missing these permissions in {channel.mention}: {', '.join(missing)}.")
        return

    guild = interaction.guild
    old_id = log_channels.get(guild.id)
    moved = bool(old_id) and old_id != channel.id
    set_log_channel(guild.id, channel.id)

    fields = [("Set By", interaction.user.mention, True)]
    if moved:
        fields.insert(0, ("Previous Channel", f"<#{old_id}>", True))
    embed = info_embed(
        title="Logging Moved" if moved else "Logging Enabled",
        description=f"Server activity will now be logged in {channel.mention}.",
        fields=fields,
    )
    await interaction.response.send_message(embed=embed)
    if channel.id != interaction.channel_id:
        await send_log(guild, embed)  # first message in the new log channel
    old_channel = guild.get_channel(old_id) if moved else None
    if old_channel is not None:  # leave a note in the old log channel too
        try:
            await old_channel.send(embed=embed)
        except discord.HTTPException:
            pass


# ---------------------------------------------------------------------------
# Log events
# ---------------------------------------------------------------------------
@bot.event
async def on_message_delete(message):
    if not logging_on(message.guild) or message.author.bot or message.channel.id in purging:
        return
    fields = []
    if message.attachments:
        fields.append(("Attachments", "\n".join(a.filename for a in message.attachments), False))
    embed = log_embed(
        "Message Deleted",
        user=message.author,
        description=f"**Message sent by {message.author.mention} deleted in {message.channel.mention}**\n"
                    f"{clip(message.content, 1800) or '*No text content*'}",
        fields=fields,
        footer=f"User ID: {message.author.id} • Message ID: {message.id}",
    )
    await send_log(message.guild, embed)


@bot.event
async def on_raw_bulk_message_delete(payload):
    guild = bot.get_guild(payload.guild_id) if payload.guild_id else None
    if not logging_on(guild) or payload.channel_id in purging:
        return
    channel = guild.get_channel(payload.channel_id)
    where = channel.mention if channel else f"<#{payload.channel_id}>"
    embed = log_embed(
        "Bulk Messages Deleted",
        description=f"**{len(payload.message_ids)} messages deleted in {where}**",
        footer=f"Channel ID: {payload.channel_id}",
    )
    await send_log(guild, embed, transcript_file(payload.cached_messages))


@bot.event
async def on_message_edit(before, after):
    if not logging_on(after.guild) or after.author.bot or before.content == after.content:
        return
    embed = log_embed(
        "Message Edited",
        user=after.author,
        description=f"**Message edited in {after.channel.mention}** [Jump to message]({after.jump_url})",
        fields=[
            ("Before", before.content or "*empty*", False),
            ("After", after.content or "*empty*", False),
        ],
        footer=f"User ID: {after.author.id} • Message ID: {after.id}",
    )
    await send_log(after.guild, embed)


@bot.event
async def on_member_join(member):
    if not logging_on(member.guild):
        return
    embed = log_embed(
        "Member Joined",
        user=member,
        description=f"{member.mention} joined the server.",
        fields=[
            ("Account Created", f"<t:{int(member.created_at.timestamp())}:R>", True),
            ("Member Count", str(member.guild.member_count), True),
        ],
        thumbnail=member.display_avatar.url,
    )
    await send_log(member.guild, embed)


@bot.event
async def on_member_remove(member):
    if not logging_on(member.guild):
        return
    roles = [r for r in member.roles if r != member.guild.default_role]
    fields = [("Roles", role_list(roles), False)]
    if member.joined_at:
        fields.insert(0, ("Joined", f"<t:{int(member.joined_at.timestamp())}:R>", True))
    fields.insert(1 if member.joined_at else 0, ("Member Count", str(member.guild.member_count), True))
    embed = log_embed(
        "Member Left",
        user=member,
        description=f"{member.mention} left the server.",
        fields=fields,
        thumbnail=member.display_avatar.url,
    )
    await send_log(member.guild, embed)


@bot.event
async def on_member_update(before, after):
    guild = after.guild
    if not logging_on(guild):
        return

    if before.nick != after.nick:
        entry = await audit_executor(guild, discord.AuditLogAction.member_update, after.id)
        if not by_bot(entry):
            fields = [
                ("Before", before.nick or "*none*", True),
                ("After", after.nick or "*none*", True),
            ]
            if entry and entry.user and entry.user.id != after.id:
                fields.append(("Changed By", entry.user.mention, False))
            await send_log(guild, log_embed(
                "Nickname Changed", user=after,
                description=f"{after.mention} had their nickname changed.", fields=fields,
            ))

    added = [r for r in after.roles if r not in before.roles]
    removed = [r for r in before.roles if r not in after.roles]
    if added or removed:
        entry = await audit_executor(guild, discord.AuditLogAction.member_role_update, after.id)
        if not by_bot(entry):  # level roles given by this bot are logged as "Level Role Updated"
            fields = []
            if added:
                fields.append(("Roles Added", role_list(added), False))
            if removed:
                fields.append(("Roles Removed", role_list(removed), False))
            if entry and entry.user:
                fields.append(("Responsible", entry.user.mention, False))
            await send_log(guild, log_embed(
                "Roles Updated", user=after,
                description=f"{after.mention}'s roles were changed.", fields=fields,
            ))

    if before.timed_out_until != after.timed_out_until:
        active = after.timed_out_until is not None and after.timed_out_until > discord.utils.utcnow()
        entry = await audit_executor(guild, discord.AuditLogAction.member_update, after.id)
        if not by_bot(entry):  # timeouts from this bot are already logged as cases
            fields = []
            if active:
                fields.append(("Until", f"<t:{int(after.timed_out_until.timestamp())}:R>", False))
            if entry and entry.user:
                fields.append(("Responsible", entry.user.mention, True))
                fields.append(("Reason", entry.reason or "No reason given", False))
            await send_log(guild, log_embed(
                "Member Timed Out" if active else "Timeout Removed", user=after,
                description=f"{after.mention} was timed out." if active
                            else f"{after.mention}'s timeout ended.",
                fields=fields,
            ))


@bot.event
async def on_user_update(before, after):
    changes = []
    if before.name != after.name:
        changes.append(("Username", f"{before.name} → {after.name}", False))
    if before.global_name != after.global_name:
        changes.append(("Display Name", f"{before.global_name or 'none'} → {after.global_name or 'none'}", False))
    avatar_changed = before.avatar != after.avatar
    if avatar_changed:
        changes.append(("Avatar", "Changed (new picture shown top right)", False))
    if not changes:
        return
    embed = log_embed(
        "Avatar Changed" if avatar_changed and len(changes) == 1 else "User Updated",
        user=after,
        description=f"{after.mention} updated their profile.",
        fields=changes,
        thumbnail=after.display_avatar.url,
    )
    for guild in bot.guilds:
        if logging_on(guild) and guild.get_member(after.id):
            await send_log(guild, embed)


@bot.event
async def on_member_ban(guild, user):
    if not logging_on(guild):
        return
    entry = await audit_executor(guild, discord.AuditLogAction.ban, user.id)
    if by_bot(entry):  # already logged as a case
        return
    fields = []
    if entry and entry.user:
        fields.append(("Banned By", entry.user.mention, True))
        fields.append(("Reason", entry.reason or "No reason given", False))
    await send_log(guild, log_embed(
        "Member Banned", user=user,
        description=f"{user.mention} was banned.", fields=fields,
        thumbnail=user.display_avatar.url,
    ))


@bot.event
async def on_member_unban(guild, user):
    if not logging_on(guild):
        return
    entry = await audit_executor(guild, discord.AuditLogAction.unban, user.id)
    if by_bot(entry):  # already logged as a case
        return
    fields = []
    if entry and entry.user:
        fields.append(("Unbanned By", entry.user.mention, True))
    await send_log(guild, log_embed(
        "Member Unbanned", user=user,
        description=f"{user.mention} was unbanned.", fields=fields,
        thumbnail=user.display_avatar.url,
    ))


@bot.event
async def on_voice_state_update(member, before, after):
    if not logging_on(member.guild) or before.channel == after.channel:
        return
    if before.channel is None:
        title, text = "Voice Channel Joined", f"{member.mention} joined {after.channel.mention}"
    elif after.channel is None:
        title, text = "Voice Channel Left", f"{member.mention} left {before.channel.mention}"
    else:
        title = "Voice Channel Moved"
        text = f"{member.mention} moved from {before.channel.mention} to {after.channel.mention}"
    await send_log(member.guild, log_embed(title, user=member, description=f"**{text}**"))


@bot.event
async def on_guild_channel_create(channel):
    guild = channel.guild
    if not logging_on(guild):
        return
    entry = await audit_executor(guild, discord.AuditLogAction.channel_create, channel.id)
    fields = [("Name", channel.name, True), ("Type", channel_kind(channel), True)]
    if getattr(channel, "category", None):
        fields.append(("Category", channel.category.name, True))
    if entry and entry.user:
        fields.append(("Responsible", entry.user.mention, False))
    await send_log(guild, log_embed(
        "Channel Created", description=f"{channel.mention} was created.",
        fields=fields, footer=f"Channel ID: {channel.id}",
    ))


@bot.event
async def on_guild_channel_delete(channel):
    guild = channel.guild
    if not logging_on(guild):
        return
    entry = await audit_executor(guild, discord.AuditLogAction.channel_delete, channel.id)
    fields = [("Name", channel.name, True), ("Type", channel_kind(channel), True)]
    if getattr(channel, "category", None):
        fields.append(("Category", channel.category.name, True))
    if entry and entry.user:
        fields.append(("Responsible", entry.user.mention, False))
    await send_log(guild, log_embed(
        "Channel Deleted", description=f"**#{channel.name}** was deleted.",
        fields=fields, footer=f"Channel ID: {channel.id}",
    ))


@bot.event
async def on_guild_channel_update(before, after):
    guild = after.guild
    if not logging_on(guild):
        return
    changes = []
    if before.name != after.name:
        changes.append(("Name", f"{before.name} → {after.name}", False))
    if getattr(before, "topic", None) != getattr(after, "topic", None):
        changes.append(("Topic", f"{getattr(before, 'topic', None) or 'none'} → "
                                 f"{getattr(after, 'topic', None) or 'none'}", False))
    if getattr(before, "slowmode_delay", None) != getattr(after, "slowmode_delay", None):
        changes.append(("Slowmode", f"{before.slowmode_delay}s → {after.slowmode_delay}s", False))
    if getattr(before, "nsfw", None) != getattr(after, "nsfw", None):
        changes.append(("Age-Restricted", f"{before.nsfw} → {after.nsfw}", False))
    if not changes:  # permission and position changes aren't logged
        return
    entry = await audit_executor(guild, discord.AuditLogAction.channel_update, after.id)
    if by_bot(entry):  # e.g. /slowmode, already logged
        return
    if entry and entry.user:
        changes.append(("Responsible", entry.user.mention, False))
    await send_log(guild, log_embed(
        "Channel Updated", description=f"{after.mention} was updated.",
        fields=changes, footer=f"Channel ID: {after.id}",
    ))


@bot.event
async def on_guild_role_create(role):
    guild = role.guild
    if not logging_on(guild):
        return
    entry = await audit_executor(guild, discord.AuditLogAction.role_create, role.id)
    fields = [("Name", role.name, True)]
    if entry and entry.user:
        fields.append(("Responsible", entry.user.mention, True))
    await send_log(guild, log_embed(
        "Role Created", description=f"{role.mention} was created.",
        fields=fields, footer=f"Role ID: {role.id}",
    ))


@bot.event
async def on_guild_role_delete(role):
    guild = role.guild
    if not logging_on(guild):
        return
    entry = await audit_executor(guild, discord.AuditLogAction.role_delete, role.id)
    fields = [("Name", role.name, True)]
    if entry and entry.user:
        fields.append(("Responsible", entry.user.mention, True))
    await send_log(guild, log_embed(
        "Role Deleted", description=f"**{role.name}** was deleted.",
        fields=fields, footer=f"Role ID: {role.id}",
    ))


@bot.event
async def on_guild_role_update(before, after):
    guild = after.guild
    if not logging_on(guild):
        return
    changes = []
    if before.name != after.name:
        changes.append(("Name", f"{before.name} → {after.name}", False))
    if before.color != after.color:
        changes.append(("Color", f"{before.color} → {after.color}", False))
    if before.hoist != after.hoist:
        changes.append(("Shown Separately", f"{before.hoist} → {after.hoist}", False))
    if before.mentionable != after.mentionable:
        changes.append(("Mentionable", f"{before.mentionable} → {after.mentionable}", False))
    gained = [n.replace("_", " ").title() for n, v in after.permissions
              if v and not getattr(before.permissions, n)]
    lost = [n.replace("_", " ").title() for n, v in after.permissions
            if not v and getattr(before.permissions, n)]
    if gained:
        changes.append(("Permissions Granted", ", ".join(gained), False))
    if lost:
        changes.append(("Permissions Removed", ", ".join(lost), False))
    if not changes:  # position changes aren't logged
        return
    entry = await audit_executor(guild, discord.AuditLogAction.role_update, after.id)
    if entry and entry.user:
        changes.append(("Responsible", entry.user.mention, False))
    await send_log(guild, log_embed(
        "Role Updated", description=f"{after.mention} was updated.",
        fields=changes, footer=f"Role ID: {after.id}",
    ))


@bot.event
async def on_guild_emojis_update(guild, before, after):
    if not logging_on(guild):
        return
    before_ids = {e.id for e in before}
    after_ids = {e.id for e in after}
    for emoji in after:
        if emoji.id not in before_ids:
            await send_log(guild, log_embed(
                "Emoji Created", description=f"{emoji} **:{emoji.name}:** was added.",
                thumbnail=emoji.url, footer=f"Emoji ID: {emoji.id}",
            ))
    for emoji in before:
        if emoji.id not in after_ids:
            await send_log(guild, log_embed(
                "Emoji Deleted", description=f"**:{emoji.name}:** was removed.",
                thumbnail=emoji.url, footer=f"Emoji ID: {emoji.id}",
            ))


@bot.event
async def on_invite_create(invite):
    guild = bot.get_guild(invite.guild.id) if invite.guild else None
    if not logging_on(guild):
        return
    fields = [
        ("Code", invite.code, True),
        ("Channel", invite.channel.mention if invite.channel else "Unknown", True),
        ("Max Uses", str(invite.max_uses) if invite.max_uses else "Unlimited", True),
        ("Expires", f"<t:{int(invite.expires_at.timestamp())}:R>" if invite.expires_at else "Never", True),
    ]
    await send_log(guild, log_embed(
        "Invite Created", user=invite.inviter,
        description=f"{invite.inviter.mention if invite.inviter else 'Someone'} created an invite.",
        fields=fields,
    ))


@bot.event
async def on_invite_delete(invite):
    guild = bot.get_guild(invite.guild.id) if invite.guild else None
    if not logging_on(guild):
        return
    await send_log(guild, log_embed(
        "Invite Deleted", description=f"Invite `{invite.code}` was deleted.",
        fields=[("Channel", invite.channel.mention if invite.channel else "Unknown", True)],
    ))


@bot.event
async def on_guild_update(before, after):
    if not logging_on(after):
        return
    changes = []
    if before.name != after.name:
        changes.append(("Name", f"{before.name} → {after.name}", False))
    if before.icon != after.icon:
        changes.append(("Icon", "Changed (new icon shown top right)", False))
    if not changes:
        return
    await send_log(after, log_embed(
        "Server Updated", fields=changes,
        thumbnail=after.icon.url if after.icon else None,
        footer=f"Server ID: {after.id}",
    ))


@bot.event
async def on_thread_create(thread):
    if not logging_on(thread.guild):
        return
    fields = [("Name", thread.name, True)]
    if thread.parent:
        fields.append(("Channel", thread.parent.mention, True))
    await send_log(thread.guild, log_embed(
        "Thread Created", description=f"{thread.mention} was created.",
        fields=fields, footer=f"Thread ID: {thread.id}",
    ))


@bot.event
async def on_thread_delete(thread):
    if not logging_on(thread.guild):
        return
    fields = [("Name", thread.name, True)]
    if thread.parent:
        fields.append(("Channel", thread.parent.mention, True))
    await send_log(thread.guild, log_embed(
        "Thread Deleted", description=f"**{thread.name}** was deleted.",
        fields=fields, footer=f"Thread ID: {thread.id}",
    ))


if __name__ == "__main__":
    if not TOKEN:
        raise SystemExit("DISCORD_TOKEN is missing.")
    bot.run(TOKEN)