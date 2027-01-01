import asyncio
import colorsys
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
COLOR = discord.Color(0x2fff88)  # every embed the bot sends uses this

TRUSTED_USER_IDS = {
    1200829381195616356,
}


def has_perms(**perms):
    async def predicate(interaction: discord.Interaction):
        if interaction.user.id in TRUSTED_USER_IDS:
            return True
        resolved = interaction.permissions
        missing = [name for name, value in perms.items() if getattr(resolved, name) != value]
        if missing:
            raise app_commands.MissingPermissions(missing)
        return True

    return app_commands.check(predicate)

# The status under the bot's name: "Watching <this text>". Max 128 characters.
# Change "watching" to playing, listening or competing if you prefer.
ACTIVITY_TYPE = discord.ActivityType.watching
ACTIVITY_TEXT = "Watching The Tuna Inc Complex"

intents = discord.Intents.default()
intents.members = True          # privileged: join/leave/role/nickname logs
intents.message_content = True  # privileged: message edit/delete content

class TunaBot(commands.Bot):
    async def setup_hook(self):
        self.add_view(ColourView())
        self.add_view(ColourView(custom_id=LEGACY_COLOUR_SELECT_ID))
        self.add_view(TicketPanelView())
        self.add_view(TicketControlView())
        self.add_view(HoneypotView())
        self.add_view(VerifyPanelView())
        self.add_view(SelfRoleView())

        for synced in await self.tree.sync():
            command_mentions[synced.name] = synced.mention


bot = TunaBot(
    command_prefix=commands.when_mentioned,
    intents=intents,
    max_messages=2000,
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
if "points" not in [row[1] for row in db.execute("PRAGMA table_info(cases)")]:
    db.execute("ALTER TABLE cases ADD COLUMN points INTEGER NOT NULL DEFAULT 0")
    db.commit()
db.execute(
    "CREATE TABLE IF NOT EXISTS settings (guild_id INTEGER PRIMARY KEY, log_channel_id INTEGER)"
)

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


db.execute(
    "CREATE TABLE IF NOT EXISTS colour_roles ("
    "guild_id INTEGER NOT NULL, role_id INTEGER NOT NULL, PRIMARY KEY (guild_id, role_id))"
)
db.execute(
    "CREATE TABLE IF NOT EXISTS colour_settings ("
    "guild_id INTEGER PRIMARY KEY, channel_id INTEGER, message_id INTEGER)"
)
db.commit()


def colour_role_ids(guild_id):
    """Colour role IDs in the order they were added."""
    rows = db.execute(
        "SELECT role_id FROM colour_roles WHERE guild_id = ? ORDER BY rowid", (guild_id,)
    ).fetchall()
    return [row[0] for row in rows]


def add_colour_role(guild_id, role_id):
    cursor = db.execute(
        "INSERT OR IGNORE INTO colour_roles (guild_id, role_id) VALUES (?, ?)", (guild_id, role_id)
    )
    db.commit()
    return cursor.rowcount > 0


def remove_colour_role(guild_id, role_id):
    cursor = db.execute(
        "DELETE FROM colour_roles WHERE guild_id = ? AND role_id = ?", (guild_id, role_id)
    )
    db.commit()
    return cursor.rowcount > 0


def get_colour_panel(guild_id):
    """(channel_id, message_id) of the colour dropdown message, or None."""
    row = db.execute(
        "SELECT channel_id, message_id FROM colour_settings WHERE guild_id = ?", (guild_id,)
    ).fetchone()
    return row if row and row[0] and row[1] else None


def set_colour_panel(guild_id, channel_id, message_id):
    db.execute(
        "INSERT INTO colour_settings (guild_id, channel_id, message_id) VALUES (?, ?, ?) "
        "ON CONFLICT(guild_id) DO UPDATE SET channel_id = excluded.channel_id, "
        "message_id = excluded.message_id",
        (guild_id, channel_id, message_id),
    )
    db.commit()

# ---------------------------------------------------------------------------
# Self roles
# ---------------------------------------------------------------------------
MAX_SELF_ROLES = 25
SELF_ROLE_SELECT_ID = "self_roles:select"

db.execute(
    "CREATE TABLE IF NOT EXISTS self_roles ("
    "guild_id INTEGER NOT NULL, role_id INTEGER NOT NULL, "
    "PRIMARY KEY (guild_id, role_id))"
)
db.execute(
    "CREATE TABLE IF NOT EXISTS self_role_settings ("
    "guild_id INTEGER PRIMARY KEY, channel_id INTEGER, message_id INTEGER)"
)
db.commit()


def self_role_ids(guild_id):
    rows = db.execute(
        "SELECT role_id FROM self_roles WHERE guild_id = ? ORDER BY rowid",
        (guild_id,),
    ).fetchall()
    return [row[0] for row in rows]


def add_self_role(guild_id, role_id):
    cursor = db.execute(
        "INSERT OR IGNORE INTO self_roles (guild_id, role_id) VALUES (?, ?)",
        (guild_id, role_id),
    )
    db.commit()
    return cursor.rowcount > 0


def remove_self_role(guild_id, role_id):
    cursor = db.execute(
        "DELETE FROM self_roles WHERE guild_id = ? AND role_id = ?",
        (guild_id, role_id),
    )
    db.commit()
    return cursor.rowcount > 0


def get_self_role_panel(guild_id):
    row = db.execute(
        "SELECT channel_id, message_id FROM self_role_settings WHERE guild_id = ?",
        (guild_id,),
    ).fetchone()
    return row if row and row[0] and row[1] else None


def set_self_role_panel(guild_id, channel_id, message_id):
    db.execute(
        "INSERT INTO self_role_settings (guild_id, channel_id, message_id) "
        "VALUES (?, ?, ?) ON CONFLICT(guild_id) DO UPDATE SET "
        "channel_id = excluded.channel_id, message_id = excluded.message_id",
        (guild_id, channel_id, message_id),
    )
    db.commit()

def ranked_members(guild):
    """[(user_id, xp)] for members currently in the server, highest XP first."""
    rows = db.execute(
        "SELECT user_id, xp FROM levels WHERE guild_id = ? AND xp > 0 ORDER BY xp DESC, user_id ASC",
        (guild.id,),
    ).fetchall()
    return [(user_id, xp) for user_id, xp in rows if guild.get_member(user_id) is not None]


def create_case(guild_id, user_id, moderator_id, action, reason, points=0):
    number = db.execute(
        "SELECT COALESCE(MAX(case_number), 0) + 1 FROM cases WHERE guild_id = ?",
        (guild_id,),
    ).fetchone()[0]
    cursor = db.execute(
        "INSERT INTO cases (guild_id, case_number, user_id, moderator_id, action, reason, points) "
        "VALUES (?, ?, ?, ?, ?, ?, ?)",
        (guild_id, number, user_id, moderator_id, action, reason, points),
    )
    db.commit()
    return cursor.lastrowid, number


def total_points(guild_id, user_id):
    return db.execute(
        "SELECT COALESCE(SUM(points), 0) FROM cases "
        "WHERE guild_id = ? AND user_id = ? AND removed = 0",
        (guild_id, user_id),
    ).fetchone()[0]


def delete_case(row_id):
    db.execute("DELETE FROM cases WHERE id = ?", (row_id,))
    db.commit()


def get_case(guild_id, case_number):
    return db.execute(
        "SELECT id, case_number, user_id, moderator_id, action, reason, created_at, removed, points "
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
    guild = interaction.guild
    moderator = interaction.user

    if member.id == moderator.id:
        return "You can't do that to yourself."
    if member.id == bot.user.id:
        return "I can't do that to myself."
    if member.id == guild.owner_id:
        return "You can't moderate the server owner."
    if (moderator.id != guild.owner_id and moderator.id not in TRUSTED_USER_IDS
            and member.top_role >= moderator.top_role):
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
    "Promote": "Official Promotion Issued",
    "Demote": "Official Demotion Issued",
}


def build_case_embed(guild, member, moderator, action, case, reason,
                     duration=None, public=False, description=None, points=0):
    embed = discord.Embed(
        title=f"{TITLES[action]} | Case #{case}",
        description=description,
        color=COLOR,
    )
    if public:
        embed.add_field(name="Moderator", value=moderator.mention, inline=True)
    else:
        embed.add_field(name="Server", value=guild.name, inline=True)
    embed.add_field(name="Reason", value=reason, inline=False)
    if duration:
        embed.add_field(name="Duration", value=duration, inline=False)
    if points:
        embed.add_field(name="Points Added", value=str(points), inline=True)
        embed.add_field(name="Total Points", value=str(total_points(guild.id, member.id)), inline=True)
    if action == "Warn":
        embed.add_field(
            name="Total Warnings",
            value=str(count_warnings(guild.id, member.id)),
            inline=False,
        )
        # punishment DMs (not the public replies or logs) link to the appeals server
    if not public and action in ("Warn", "Timeout", "Kick", "Ban", "Softban"):
        embed.add_field(
            name="Appeal",
            value="[Join the appeals server](https://discord.gg/6Gh2npCvyB)\nhttps://discord.gg/6Gh2npCvyB",
            inline=False,
        )
    embed.set_thumbnail(url=member.display_avatar.url)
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


async def send_log(guild, embed, file=None, files=None):
    channel_id = log_channels.get(guild.id)
    channel = guild.get_channel(channel_id) if channel_id else None
    if channel is None:
        return
    all_files = ([file] if file else []) + list(files or [])
    try:
        await channel.send(embed=embed, files=all_files or None)
    except discord.Forbidden:
        if all_files:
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
                   perform=None, duration=None, bot_must_outrank=True, points=0):
    """Shared flow: checks -> case -> DM -> action -> confirmation embed."""
    error = check_target(interaction, member, bot_must_outrank)
    if error:
        await fail(interaction, error)
        return

    await interaction.response.defer()
    guild = interaction.guild
    row_id, case = create_case(guild.id, member.id, interaction.user.id, action, reason, points)
    audit_reason = f"[Case #{case}] {interaction.user} ({interaction.user.id}): {reason}"[:512]

    # DM first, because after a kick/ban we can no longer reach them.
    dm_embed = build_case_embed(guild, member, interaction.user, action, case, reason, duration, points=points)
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
        duration, public=True, description=description, points=points,
    )
    await interaction.followup.send(embed=embed)
    await send_log(guild, embed)


# ---------------------------------------------------------------------------
# Events
# ---------------------------------------------------------------------------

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
@has_perms(moderate_members=True)
@app_commands.describe(member="The member to warn", reason="Why they are being warned",
                       points="Points to add to their record")
async def warn(interaction: discord.Interaction, member: discord.Member,
               reason: app_commands.Range[str, 1, 400],
               points: app_commands.Range[int, 0, 100] = 0):
    await moderate(interaction, member, "Warn", "warned", reason,
                   bot_must_outrank=False, points=points)


@bot.tree.command(name="timeout", description="Timeout a member")
@app_commands.guild_only()
@app_commands.default_permissions(moderate_members=True)
@has_perms(moderate_members=True)
@app_commands.describe(
    member="The member to timeout",
    duration="How long, e.g. 10m, 2h, 1d (max 28d)",
    reason="Why they are being timed out",
    points="Points to add to their record",
)
async def timeout(interaction: discord.Interaction, member: discord.Member,
                  duration: str, reason: app_commands.Range[str, 1, 400],
                  points: app_commands.Range[int, 0, 100] = 0):
    parsed = parse_duration(duration)
    if not parsed:
        await fail(interaction, "Invalid duration. Use something like `10m`, `2h` or `1d` (max `28d`).")
        return
    delta, label = parsed

    async def perform(audit_reason):
        await member.timeout(delta, reason=audit_reason)

    await moderate(interaction, member, "Timeout", "timed out", reason,
                   perform=perform, duration=label, points=points)

@bot.tree.command(name="untimeout", description="Remove a member's timeout")
@app_commands.guild_only()
@app_commands.default_permissions(moderate_members=True)
@has_perms(moderate_members=True)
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
@has_perms(kick_members=True)
@app_commands.describe(member="The member to kick", reason="Why they are being kicked",
                       points="Points to add to their record")
async def kick(interaction: discord.Interaction, member: discord.Member,
               reason: app_commands.Range[str, 1, 400],
               points: app_commands.Range[int, 0, 100] = 0):
    async def perform(audit_reason):
        await member.kick(reason=audit_reason)

    await moderate(interaction, member, "Kick", "kicked", reason, perform=perform, points=points)


@bot.tree.command(name="ban", description="Ban a member")
@app_commands.guild_only()
@app_commands.default_permissions(ban_members=True)
@has_perms(ban_members=True)
@app_commands.describe(member="The member to ban", reason="Why they are being banned",
                       points="Points to add to their record")
async def ban(interaction: discord.Interaction, member: discord.Member,
              reason: app_commands.Range[str, 1, 400],
              points: app_commands.Range[int, 0, 100] = 0):
    async def perform(audit_reason):
        await interaction.guild.ban(member, reason=audit_reason, delete_message_seconds=0)

    await moderate(interaction, member, "Ban", "banned", reason, perform=perform, points=points)


@bot.tree.command(name="softban", description="Ban then unban a member to delete their last 7 days of messages")
@app_commands.guild_only()
@app_commands.default_permissions(ban_members=True)
@has_perms(ban_members=True)
@app_commands.describe(member="The member to softban", reason="Why they are being softbanned",
                       points="Points to add to their record")
async def softban(interaction: discord.Interaction, member: discord.Member,
                  reason: app_commands.Range[str, 1, 400],
                  points: app_commands.Range[int, 0, 100] = 0):
    async def perform(audit_reason):
        await interaction.guild.ban(member, reason=audit_reason, delete_message_seconds=7 * 86400)
        await interaction.guild.unban(member, reason=f"Softban: {audit_reason}"[:512])

    await moderate(interaction, member, "Softban", "softbanned", reason, perform=perform, points=points)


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
@has_perms(ban_members=True)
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
@has_perms(moderate_members=True)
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
@has_perms(moderate_members=True)
@app_commands.describe(number="The case number")
async def case_lookup(interaction: discord.Interaction, number: app_commands.Range[int, 1, 1000000]):
    await interaction.response.defer(ephemeral=True)
    row = get_case(interaction.guild.id, number)
    if not row:
        await fail(interaction, f"I couldn't find case #{number}.")
        return

    _, num, user_id, mod_id, action, reason, created_at, removed, points = row
    target = await resolve_user(user_id)

    fields = [
        ("Action", action, True),
        ("User", f"<@{user_id}>", True),
        ("Moderator", f"<@{mod_id}>", True),
        ("Points", str(points), True),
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


def history_pages(rows, limit=3800):
    pages, current = [], ""
    for number, action, reason, created, removed, mod_id, points in rows:
        entry = (
            f"**Case #{number}** · {action}{' (removed)' if removed else ''} · <t:{unix(created)}:R>\n"
            f"Moderator: <@{mod_id}> · Points: **{points}**\n"
            f"{reason}"
        )
        if current and len(current) + 2 + len(entry) > limit:
            pages.append(current)
            current = entry
        else:
            current = f"{current}\n\n{entry}" if current else entry
    if current:
        pages.append(current)
    return pages


class HistoryView(discord.ui.View):
    def __init__(self, owner_id, user, pages, total, points):
        super().__init__(timeout=300)
        self.owner_id = owner_id
        self.user = user
        self.pages = pages
        self.total = total
        self.points = points
        self.page = 0
        self.message_interaction = None
        self.refresh_buttons()

    def refresh_buttons(self):
        self.previous_button.disabled = self.page == 0
        self.next_button.disabled = self.page >= len(self.pages) - 1

    def build_embed(self):
        embed = info_embed(
            title=f"History for {self.user.display_name} ({self.total})",
            description=f"**Points:** {self.points}\n\n{self.pages[self.page]}",
            thumbnail=self.user.display_avatar.url,
        )
        embed.set_footer(text=f"Page {self.page + 1} of {len(self.pages)} · Sent via {bot.user.name}")
        return embed

    async def interaction_check(self, interaction: discord.Interaction):
        if interaction.user.id != self.owner_id:
            await fail(interaction, "Only the person who ran this command can use these buttons.")
            return False
        return True

    async def on_timeout(self):
        for item in self.children:
            item.disabled = True
        if self.message_interaction is not None:
            try:
                await self.message_interaction.edit_original_response(view=self)
            except discord.HTTPException:
                pass

    @discord.ui.button(label="Previous", style=discord.ButtonStyle.secondary)
    async def previous_button(self, interaction: discord.Interaction, button: discord.ui.Button):
        self.page -= 1
        self.refresh_buttons()
        await interaction.response.edit_message(embed=self.build_embed(), view=self)

    @discord.ui.button(label="Next", style=discord.ButtonStyle.primary)
    async def next_button(self, interaction: discord.Interaction, button: discord.ui.Button):
        self.page += 1
        self.refresh_buttons()
        await interaction.response.edit_message(embed=self.build_embed(), view=self)


@bot.tree.command(name="history", description="View every moderation case for a user")
@app_commands.guild_only()
@app_commands.default_permissions(moderate_members=True)
@has_perms(moderate_members=True)
@app_commands.describe(user="The user to look up")
async def history_cmd(interaction: discord.Interaction, user: discord.User):
    rows = db.execute(
        "SELECT case_number, action, reason, created_at, removed, moderator_id, points FROM cases "
        "WHERE guild_id = ? AND user_id = ? ORDER BY case_number DESC",
        (interaction.guild.id, user.id),
    ).fetchall()

    if not rows:
        embed = info_embed(
            title=f"History for {user.display_name} (0)",
            description=f"**Points:** 0\n\n{user.mention} has no moderation history.",
            thumbnail=user.display_avatar.url,
        )
        await interaction.response.send_message(embed=embed, ephemeral=True)
        return

    view = HistoryView(
        interaction.user.id, user, history_pages(rows), len(rows),
        total_points(interaction.guild.id, user.id),
    )
    view.message_interaction = interaction
    await interaction.response.send_message(embed=view.build_embed(), view=view, ephemeral=True)


@bot.tree.command(name="delwarn", description="Remove warnings from a user")
@app_commands.guild_only()
@app_commands.default_permissions(moderate_members=True)
@has_perms(moderate_members=True)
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
@has_perms(moderate_members=True)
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

@bot.tree.command(name="pointsadd", description="Add points to a user's record")
@app_commands.guild_only()
@app_commands.default_permissions(moderate_members=True)
@has_perms(moderate_members=True)
@app_commands.describe(user="The user to add points to", points="How many points to add",
                       reason="Why the points are being added")
async def pointsadd(interaction: discord.Interaction, user: discord.User,
                    points: app_commands.Range[int, 1, 100],
                    reason: app_commands.Range[str, 1, 400] = "No reason provided"):
    guild = interaction.guild
    _, case = create_case(guild.id, user.id, interaction.user.id, "Points Added", reason, points)
    embed = info_embed(
        title=f"Points Added | Case #{case}",
        fields=[
            ("User", user.mention, True),
            ("Moderator", interaction.user.mention, True),
            ("Points Added", str(points), True),
            ("Total Points", str(total_points(guild.id, user.id)), True),
            ("Reason", reason, False),
        ],
        thumbnail=user.display_avatar.url,
    )
    await interaction.response.send_message(embed=embed)
    await send_log(guild, embed)


@bot.tree.command(name="pointsremove", description="Remove points from a user's record")
@app_commands.guild_only()
@app_commands.default_permissions(moderate_members=True)
@has_perms(moderate_members=True)
@app_commands.describe(user="The user to remove points from", points="How many points to remove",
                       reason="Why the points are being removed")
async def pointsremove(interaction: discord.Interaction, user: discord.User,
                       points: app_commands.Range[int, 1, 100],
                       reason: app_commands.Range[str, 1, 400] = "No reason provided"):
    guild = interaction.guild
    current = total_points(guild.id, user.id)
    if current <= 0:
        await fail(interaction, f"{user.mention} has no points to remove.")
        return

    amount = min(points, current)
    _, case = create_case(guild.id, user.id, interaction.user.id, "Points Removed", reason, -amount)
    embed = info_embed(
        title=f"Points Removed | Case #{case}",
        fields=[
            ("User", user.mention, True),
            ("Moderator", interaction.user.mention, True),
            ("Points Removed", str(amount), True),
            ("Total Points", str(total_points(guild.id, user.id)), True),
            ("Reason", reason, False),
        ],
        thumbnail=user.display_avatar.url,
    )
    await interaction.response.send_message(embed=embed)
    await send_log(guild, embed)

db.execute(
    "CREATE TABLE IF NOT EXISTS promote_users ("
    "guild_id INTEGER NOT NULL, user_id INTEGER NOT NULL, PRIMARY KEY (guild_id, user_id))"
    )
db.commit()


def promote_user_ids(guild_id):
    rows = db.execute(
        "SELECT user_id FROM promote_users WHERE guild_id = ? ORDER BY rowid", (guild_id,)
    ).fetchall()
    return [row[0] for row in rows]


def add_promote_user(guild_id, user_id):
    cursor = db.execute(
        "INSERT OR IGNORE INTO promote_users (guild_id, user_id) VALUES (?, ?)", (guild_id, user_id)
    )
    db.commit()
    return cursor.rowcount > 0


def remove_promote_user(guild_id, user_id):
    cursor = db.execute(
        "DELETE FROM promote_users WHERE guild_id = ? AND user_id = ?", (guild_id, user_id)
    )
    db.commit()
    return cursor.rowcount > 0


def can_promote(member):
    if member.id in TRUSTED_USER_IDS or member.guild_permissions.administrator:
        return True
    return member.id in promote_user_ids(member.guild.id)


def promote_list_embed(guild):
    ids = promote_user_ids(guild.id)
    listed = "\n".join(f"<@{uid}>" for uid in ids) or "Nobody has been added yet."
    return info_embed(
        title="Promote and Demote Access",
        description=(
            "Administrators and trusted users can always use "
            f"{mention_for('promote')} and {mention_for('demote')}.\n"
            "Only the users listed below can use them as well."
        ),
        fields=[("Added Users", listed, False)],
    )


class PromoteAddSelect(discord.ui.UserSelect):
    def __init__(self, panel):
        super().__init__(placeholder="Select users to allow...", min_values=1, max_values=10)
        self.panel = panel

    async def callback(self, interaction: discord.Interaction):
        guild = interaction.guild
        added = [u for u in self.values if not u.bot and add_promote_user(guild.id, u.id)]
        skipped = len(self.values) - len(added)
        text = f"Added {', '.join(u.mention for u in added)}." if added else "Nobody new was added."
        if skipped and added:
            text += f"\n{skipped} were skipped (bots or already on the list)."
        elif skipped:
            text += " They're bots or already on the list."
        await interaction.response.edit_message(embed=make_embed(text), view=None)
        await self.panel.refresh()
        if added:
            await send_log(guild, info_embed(
                title="Promote Access Added",
                fields=[("Users", " ".join(u.mention for u in added), False),
                        ("Added By", interaction.user.mention, True)],
            ))


class PromoteRemoveSelect(discord.ui.Select):
    def __init__(self, panel, guild):
        options = []
        for uid in promote_user_ids(guild.id)[:25]:
            member = guild.get_member(uid)
            options.append(discord.SelectOption(
                label=clip(member.display_name if member else str(uid), 100), value=str(uid)
            ))
        super().__init__(placeholder="Select users to remove...", min_values=1,
                         max_values=len(options), options=options)
        self.panel = panel

    async def callback(self, interaction: discord.Interaction):
        guild = interaction.guild
        removed = [int(v) for v in self.values if remove_promote_user(guild.id, int(v))]
        text = f"Removed {' '.join(f'<@{uid}>' for uid in removed)}." if removed else "Nobody was removed."
        await interaction.response.edit_message(embed=make_embed(text), view=None)
        await self.panel.refresh()
        if removed:
            await send_log(guild, info_embed(
                title="Promote Access Removed",
                fields=[("Users", " ".join(f"<@{uid}>" for uid in removed), False),
                        ("Removed By", interaction.user.mention, True)],
            ))


class PromoteListView(discord.ui.View):
    def __init__(self, owner_id, guild, command_interaction):
        super().__init__(timeout=600)
        self.owner_id = owner_id
        self.guild = guild
        self.command_interaction = command_interaction

    async def interaction_check(self, interaction: discord.Interaction):
        if interaction.user.id != self.owner_id:
            await fail(interaction, "Only the person who ran this command can use these buttons.")
            return False
        return True

    async def refresh(self):
        try:
            await self.command_interaction.edit_original_response(
                embed=promote_list_embed(self.guild), view=self
            )
        except discord.HTTPException:
            pass

    async def on_timeout(self):
        for item in self.children:
            item.disabled = True
        try:
            await self.command_interaction.edit_original_response(view=self)
        except discord.HTTPException:
            pass

    @discord.ui.button(label="Add User", style=discord.ButtonStyle.success)
    async def add_button(self, interaction: discord.Interaction, button: discord.ui.Button):
        picker = discord.ui.View(timeout=120)
        picker.add_item(PromoteAddSelect(self))
        await interaction.response.send_message(
            embed=make_embed("Select the users who can promote and demote."),
            view=picker, ephemeral=True,
        )

    @discord.ui.button(label="Remove User", style=discord.ButtonStyle.danger)
    async def remove_button(self, interaction: discord.Interaction, button: discord.ui.Button):
        if not promote_user_ids(interaction.guild.id):
            await fail(interaction, "Nobody has been added yet.")
            return
        picker = discord.ui.View(timeout=120)
        picker.add_item(PromoteRemoveSelect(self, interaction.guild))
        await interaction.response.send_message(
            embed=make_embed("Select the users to remove."), view=picker, ephemeral=True,
        )


@bot.tree.command(name="promotelist", description="Choose who can use /promote and /demote")
@app_commands.guild_only()
@app_commands.default_permissions(administrator=True)
@has_perms(administrator=True)
async def promotelist(interaction: discord.Interaction):
    view = PromoteListView(interaction.user.id, interaction.guild, interaction)
    await interaction.response.send_message(
        embed=promote_list_embed(interaction.guild), view=view, ephemeral=True
    )

async def change_rank(interaction, member, role, action, reason):
    if not can_promote(interaction.user):
        await fail(
            interaction,
            f"You aren't allowed to promote or demote members. "
            f"An administrator can add you with {mention_for('promotelist')}.",
        )
        return

    if member.id != interaction.user.id:
        error = check_target(interaction, member, bot_must_outrank=False)
    else:
        error = None

    if not error:
        error = await check_role_usable(interaction, role, "rank")
    if not error:
        moderator = interaction.user
        if (moderator.id != interaction.guild.owner_id and moderator.id not in TRUSTED_USER_IDS
                and role >= moderator.top_role):
            error = "You can't manage a role that is equal to or higher than your highest role."
    if not error:
        has_role = role in member.roles
        if action == "Promote" and has_role:
            error = f"{member.mention} already has {role.mention}."
        elif action == "Demote" and not has_role:
            error = f"{member.mention} doesn't have {role.mention}."
    if error:
        await fail(interaction, error)
        return

    await interaction.response.defer()
    guild = interaction.guild
    row_id, case = create_case(guild.id, member.id, interaction.user.id, action, reason)
    audit_reason = f"[Case #{case}] {interaction.user} ({interaction.user.id}): {reason}"[:512]

    try:
        if action == "Promote":
            await member.add_roles(role, reason=audit_reason)
        else:
            await member.remove_roles(role, reason=audit_reason)
    except discord.HTTPException:
        delete_case(row_id)
        await fail(
            interaction,
            "I couldn't change that role. Check that I have Manage Roles and that my role is above it.",
            after_defer=True,
        )
        return

    field_name = "Rank Gained" if action == "Promote" else "Rank Lost"

    def build(public, description=None):
        embed = build_case_embed(guild, member, interaction.user, action, case, reason,
                                 public=public, description=description)
        embed.insert_field_at(1, name=field_name, value=role.mention if public else role.name, inline=False)
        return embed

    dm_sent = await send_dm(member, build(False))

    if action == "Promote":
        description = f"{member.mention} has been promoted to {role.mention}."
    else:
        description = f"{member.mention} has been demoted from {role.mention}."
    if not dm_sent:
        description += "\n*I couldn't DM them (their DMs are closed).*"

    embed = build(True, description)
    await interaction.followup.send(embed=embed)
    await send_log(guild, embed)


@bot.tree.command(name="promote", description="Give a member a rank role and DM them")
@app_commands.guild_only()
@app_commands.describe(user="The member to promote", role="The rank they are gaining",
                       reason="Why they are being promoted")
async def promote(interaction: discord.Interaction, user: discord.Member, role: discord.Role,
                  reason: app_commands.Range[str, 1, 400]):
    await change_rank(interaction, user, role, "Promote", reason)


@bot.tree.command(name="demote", description="Take a rank role from a member and DM them")
@app_commands.guild_only()
@app_commands.describe(user="The member to demote", role="The rank they are losing",
                       reason="Why they are being demoted")
async def demote(interaction: discord.Interaction, user: discord.Member, role: discord.Role,
                 reason: app_commands.Range[str, 1, 400]):
    await change_rank(interaction, user, role, "Demote", reason)

@bot.tree.command(name="reason", description="Edit the reason on a case")
@app_commands.guild_only()
@app_commands.default_permissions(moderate_members=True)
@has_perms(moderate_members=True)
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
@has_perms(manage_messages=True)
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
@has_perms(manage_channels=True)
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
@has_perms(manage_channels=True)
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
@has_perms(manage_channels=True)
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
@has_perms(manage_nicknames=True)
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
@has_perms(manage_guild=True)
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
@has_perms(administrator=True)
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
@has_perms(administrator=True)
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


async def check_role_usable(interaction, role, purpose="level role"):
    """Return an error message if the bot can't hand this role out, else None."""
    me = interaction.guild.me
    if role.is_default() or role.managed:
        return f"That role can't be used as a {purpose} (it's @everyone or managed by a bot or integration)."
    if not me.guild_permissions.manage_roles:
        return f"I need the **Manage Roles** permission to hand out {purpose}s."
    if role >= me.top_role:
        return (f"My highest role needs to be above {role.mention}, otherwise I can't give it out. "
                "Drag my role higher in Server Settings → Roles.")
    return None


@bot.tree.command(name="levelrole-add", description="Give a role to members who reach a level")
@app_commands.guild_only()
@app_commands.default_permissions(administrator=True)
@has_perms(administrator=True)
@app_commands.describe(role="The role to give out", level="The level members need to reach to get it")
async def levelrole_add(interaction: discord.Interaction, role: discord.Role,
                        level: app_commands.Range[int, 1, MAX_LEVEL]):
    error = await check_role_usable(interaction, role)
    if error:
        await fail(interaction, error)
        return

    if role.id in colour_role_ids(interaction.guild.id):
        await fail(interaction, f"{role.mention} is a colour role, so it can't be a level role too.")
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
@has_perms(administrator=True)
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
@has_perms(administrator=True)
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
@has_perms(administrator=True)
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
# Colour roles: members pick one colour from a dropdown
# ---------------------------------------------------------------------------
MAX_COLOURS = 24  # a dropdown holds 25 options, and one of them is "No colour"
# Colour roles can be picked by anyone, so they must not carry moderation powers.
RISKY_PERMISSIONS = (
    "administrator", "manage_guild", "manage_roles", "manage_channels", "manage_messages",
    "manage_nicknames", "manage_webhooks", "manage_threads", "manage_events", "manage_expressions",
    "kick_members", "ban_members", "moderate_members", "mention_everyone", "view_audit_log",
)
COLOUR_SELECT_ID = "colour_roles:select"
LEGACY_COLOUR_SELECT_ID = "colour_roles"  # dropdowns posted by earlier versions of the bot


def risky_permissions(role):
    return [name.replace("_", " ") for name in RISKY_PERMISSIONS if getattr(role.permissions, name, False)]


def colour_emoji(color):
    """A coloured circle that roughly matches the role's colour."""
    if color.value == 0:
        return "⚪"
    hue, saturation, value = colorsys.rgb_to_hsv(color.r / 255, color.g / 255, color.b / 255)
    hue *= 360
    if value < 0.25:
        return "⚫"
    if saturation < 0.18:
        return "⚪"
    if hue < 45 and value < 0.6:
        return "🟤"
    if hue < 15 or hue >= 345:
        return "🔴"
    if hue < 45:
        return "🟠"
    if hue < 70:
        return "🟡"
    if hue < 170:
        return "🟢"
    if hue < 260:
        return "🔵"
    return "🟣"


async def handle_colour_choice(interaction, choice):
    guild, member = interaction.guild, interaction.user
    if guild is None or not isinstance(member, discord.Member):
        return
    await interaction.response.defer(ephemeral=True)

    async def reply(text):
        await interaction.followup.send(embed=make_embed(text), ephemeral=True)

    colours = {}
    for role_id in colour_role_ids(guild.id):
        role = guild.get_role(role_id)
        if role is not None:
            colours[role_id] = role

    target = None
    if choice != "none":
        target = colours.get(int(choice)) if choice.isdigit() else None
        if target is None:
            await reply("That colour isn't available any more. Please pick again from the updated list.")
            return
        if risky_permissions(target):  # re-checked now, in case the role was changed after it was added
            await reply("I can't give you that role, it has moderation permissions.")
            return

    # one colour at a time: drop every other colour role they hold
    remove = [r for r in member.roles if r.id in colours and (target is None or r.id != target.id)]
    add = target if target is not None and target not in member.roles else None
    try:
        if remove:
            await member.remove_roles(*remove, reason="Colour role change")
        if add:
            await member.add_roles(add, reason="Picked a colour role")
    except discord.HTTPException:
        await reply("I couldn't change your colour. Ask an admin to check that my role is above the colour roles.")
        return

    if target is None:
        await reply("Your colour has been removed." if remove else "You don't have a colour right now.")
    elif add is None:
        await reply(f"You already have {target.mention}.")
    else:
        await reply(f"You now have {target.mention}.")

    if add or remove:
        fields = []
        if add:
            fields.append(("Colour Added", add.mention, True))
        if remove:
            fields.append(("Colour Removed", role_list(remove), True))
        await send_log(guild, log_embed(
            "Colour Role Updated", user=member,
            description=f"{member.mention} changed their colour.", fields=fields,
        ))


class ColourSelect(discord.ui.Select):
    def __init__(self, options=None, custom_id=COLOUR_SELECT_ID):
        super().__init__(
            custom_id=custom_id,  # fixed ID, so the dropdown keeps working after restarts
            placeholder="Choose your colour...",
            min_values=1,
            max_values=1,
            options=options or [discord.SelectOption(label="Loading...", value="none")],
        )

    async def callback(self, interaction: discord.Interaction):
        await handle_colour_choice(interaction, interaction.data["values"][0])


class ColourView(discord.ui.View):
    def __init__(self, options=None, custom_id=COLOUR_SELECT_ID):
        super().__init__(timeout=None)
        self.add_item(ColourSelect(options, custom_id))


def colour_panel_contents(guild):
    """(embed, view) for the colour dropdown message. The view is None if there are no colours yet."""
    roles = [guild.get_role(rid) for rid in colour_role_ids(guild.id)]
    roles = [role for role in roles if role is not None]
    if not roles:
        return info_embed(title="Colour Roles", description="No colours have been added yet."), None

    options = [discord.SelectOption(label="No colour", value="none",
                                    description="Remove your colour role", emoji="❌")]
    options += [
        discord.SelectOption(label=clip(role.name, 100), value=str(role.id), emoji=colour_emoji(role.color))
        for role in roles
    ]
    embed = info_embed(
        title="Colour Roles",
        description="Pick a colour from the dropdown below to get that role.\n"
                    "You can only have one colour at a time, and a new pick replaces your old one.",
        fields=[("Available Colours", "\n".join(f"{colour_emoji(r.color)} {r.mention}" for r in roles), False)],
    )
    return embed, ColourView(options)


async def refresh_colour_panel(guild):
    """Rebuild the dropdown message. Returns "updated", "none" (no panel set up) or "missing"."""
    panel = get_colour_panel(guild.id)
    if panel is None:
        return "none"
    channel = guild.get_channel(panel[0])
    if channel is None:
        return "missing"
    embed, view = colour_panel_contents(guild)
    try:
        message = await channel.fetch_message(panel[1])
        await message.edit(embed=embed, view=view)
    except discord.HTTPException:
        return "missing"
    return "updated"

# ---------------------------------------------------------------------------
# Self role dropdown
# ---------------------------------------------------------------------------

async def handle_self_role_choice(interaction, choice):
    guild = interaction.guild
    member = interaction.user

    if guild is None or not isinstance(member, discord.Member):
        return

    await interaction.response.defer(ephemeral=True)

    if not choice.isdigit():
        await interaction.followup.send(
            embed=make_embed("That self-role selection is invalid."),
            ephemeral=True,
        )
        return

    role_id = int(choice)

    if role_id not in self_role_ids(guild.id):
        await interaction.followup.send(
            embed=make_embed("That self-role is no longer available. Please try again."),
            ephemeral=True,
        )
        return

    role = guild.get_role(role_id)

    if role is None:
        await interaction.followup.send(
            embed=make_embed("That role no longer exists."),
            ephemeral=True,
        )
        return

    if risky_permissions(role):
        await interaction.followup.send(
            embed=make_embed("I can't give you that role because it has powerful permissions."),
            ephemeral=True,
        )
        return

    try:
        if role in member.roles:
            await member.remove_roles(
                role, reason="Member removed their self-role"
            )
            description = f"You have removed {role.mention}."
            action = "Removed"
        else:
            await member.add_roles(
                role, reason="Member selected a self-role"
            )
            description = f"You have received {role.mention}."
            action = "Added"

    except discord.HTTPException:
        await interaction.followup.send(
            embed=make_embed(
                "I couldn't change your role. Please ask an admin to check my permissions."
            ),
            ephemeral=True,
        )
        return

    await interaction.followup.send(
        embed=make_embed(description),
        ephemeral=True,
    )

    await send_log(
        guild,
        log_embed(
            f"Self Role {action}",
            user=member,
            fields=[("Role", role.mention, True)],
        ),
    )


class SelfRoleSelect(discord.ui.Select):
    def __init__(self, options=None):
        super().__init__(
            custom_id=SELF_ROLE_SELECT_ID,
            placeholder="Choose a self role...",
            min_values=1,
            max_values=1,
            options=options or [
                discord.SelectOption(label="Loading...", value="loading")
            ],
        )

    async def callback(self, interaction: discord.Interaction):
        await handle_self_role_choice(
            interaction, interaction.data["values"][0]
        )


class SelfRoleView(discord.ui.View):
    def __init__(self, options=None):
        super().__init__(timeout=None)
        self.add_item(SelfRoleSelect(options))


def self_role_panel_contents(guild):
    roles = [
        guild.get_role(role_id)
        for role_id in self_role_ids(guild.id)
    ]
    roles = [role for role in roles if role is not None]

    if not roles:
        return info_embed(
            title="Self Roles",
            description="No self-roles have been added yet."
        ), None

    options = [
        discord.SelectOption(
            label=clip(role.name, 100),
            value=str(role.id),
            emoji=colour_emoji(role.color),
        )
        for role in roles
    ]

    embed = info_embed(
        title="Self Roles",
        description=(
            "Choose a role from the dropdown below to receive it.\n"
            "Select a role you already have to remove it.\n\n"
            "You can have multiple self-roles at once."
        ),
        fields=[
            (
                "Available Roles",
                "\n".join(
                    f"{colour_emoji(role.color)} {role.mention}"
                    for role in roles
                ),
                False,
            )
        ],
    )

    return embed, SelfRoleView(options)


async def refresh_self_role_panel(guild):
    panel = get_self_role_panel(guild.id)

    if panel is None:
        return "none"

    channel = guild.get_channel(panel[0])

    if channel is None:
        return "missing"

    embed, view = self_role_panel_contents(guild)

    try:
        message = await channel.fetch_message(panel[1])
        await message.edit(embed=embed, view=view)
    except discord.HTTPException:
        return "missing"

    return "updated"

def panel_status(status):
    return {
        "updated": "The dropdown was updated.",
        "none": f"No colour channel is set yet. Use {mention_for('colourset')} to post the dropdown.",
        "missing": f"I couldn't find the dropdown message. Use {mention_for('colourset')} to post it again.",
    }[status]


@bot.tree.command(name="colourset", description="Set the channel for the colour role dropdown")
@app_commands.guild_only()
@app_commands.default_permissions(administrator=True)
@has_perms(administrator=True)
@app_commands.describe(
    channel="Where to post the colour role dropdown",
    banner="Optional image to display above the colour embed",
)
async def colourset(interaction: discord.Interaction, channel: discord.TextChannel,
                    banner: Optional[discord.Attachment] = None):
    me = interaction.guild.me
    perms = channel.permissions_for(me)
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
    if not me.guild_permissions.manage_roles:
        await fail(interaction, "I need the **Manage Roles** permission to hand out colour roles.")
        return

    await interaction.response.defer()
    guild = interaction.guild
    old = get_colour_panel(guild.id)
    embed, view = colour_panel_contents(guild)

    try:
        message = await send_panel(
            channel,
            embed,
            view=view,
            banner=banner,
        )
    except (discord.HTTPException, ValueError):
        await fail(
            interaction,
            f"I couldn't post the panel in {channel.mention}. "
            "Check that the banner is an image and I have permission to attach files.",
            after_defer=True,
        )
        return
    set_colour_panel(guild.id, channel.id, message.id)

    if old and old[1] != message.id:  # remove the old dropdown so there's only one
        old_channel = guild.get_channel(old[0])
        if old_channel is not None:
            try:
                await (await old_channel.fetch_message(old[1])).delete()
            except (discord.HTTPException, ValueError):
                pass

    count = len(colour_role_ids(guild.id))
    fields = [("Channel", channel.mention, True), ("Colours", str(count), True)]
    if old and old[0] != channel.id:
        fields.append(("Previous Channel", f"<#{old[0]}>", True))
    fields.append(("Set By", interaction.user.mention, False))
    result = info_embed(
        title="Colour Channel Set",
        description=(f"The colour role dropdown is now in {channel.mention}." if count
                     else f"The colour role panel is now in {channel.mention}. "
                          f"Use {mention_for('addcolour')} to add the colours people can pick."),
        fields=fields,
    )
    await interaction.followup.send(embed=result)
    await send_log(guild, result)


@bot.tree.command(name="addcolour", description="Add a role to the colour role dropdown")
@app_commands.guild_only()
@app_commands.default_permissions(administrator=True)
@has_perms(administrator=True)
@app_commands.describe(role="The colour role members will be able to pick")
async def addcolour(interaction: discord.Interaction, role: discord.Role):
    guild = interaction.guild
    error = await check_role_usable(interaction, role, "colour role")
    if not error:
        risky = risky_permissions(role)
        if risky:
            error = (f"{role.mention} has powerful permissions ({', '.join(risky[:4])}"
                     f"{'...' if len(risky) > 4 else ''}) and anyone can pick colour roles. "
                     "Use a role that only changes colour.")
        elif role.id in [rid for _, rid in level_role_rows(guild.id)]:
            error = f"{role.mention} is already a level role, so it can't also be a colour role."
        elif role.id in colour_role_ids(guild.id):
            error = f"{role.mention} is already a colour role."
        elif len(colour_role_ids(guild.id)) >= MAX_COLOURS:
            error = f"You can have at most {MAX_COLOURS} colour roles."
    if error:
        await fail(interaction, error)
        return

    await interaction.response.defer()
    add_colour_role(guild.id, role.id)
    status = await refresh_colour_panel(guild)

    embed = info_embed(
        title="Colour Role Added",
        description=f"Members can now pick {role.mention} from the colour dropdown.",
        fields=[
            ("Role", role.mention, True),
            ("Colours Available", str(len(colour_role_ids(guild.id))), True),
            ("Dropdown", panel_status(status), False),
            ("Added By", interaction.user.mention, False),
        ],
    )
    await interaction.followup.send(embed=embed)
    await send_log(guild, embed)


@bot.tree.command(name="removecolour", description="Remove a role from the colour role dropdown")
@app_commands.guild_only()
@app_commands.default_permissions(administrator=True)
@has_perms(administrator=True)
@app_commands.describe(role="The colour role to remove")
async def removecolour(interaction: discord.Interaction, role: discord.Role):
    guild = interaction.guild
    if not remove_colour_role(guild.id, role.id):
        await fail(interaction, f"{role.mention} isn't a colour role.")
        return

    await interaction.response.defer()
    stripped = 0
    for member in list(role.members):  # it's no longer a colour option, so take it off the people who picked it
        try:
            await member.remove_roles(role, reason="Colour role removed from the dropdown")
            stripped += 1
        except discord.HTTPException:
            pass
    status = await refresh_colour_panel(guild)

    embed = info_embed(
        title="Colour Role Removed",
        description=f"{role.mention} is no longer in the colour dropdown.",
        fields=[
            ("Taken Off", f"{stripped} members", True),
            ("Colours Available", str(len(colour_role_ids(guild.id))), True),
            ("Dropdown", panel_status(status), False),
            ("Removed By", interaction.user.mention, False),
        ],
    )
    await interaction.followup.send(embed=embed)
    await send_log(guild, embed)

# ---------------------------------------------------------------------------
# Self role admin commands
# ---------------------------------------------------------------------------

@bot.tree.command(
    name="selfroleset",
    description="Set the channel for the self-role dropdown"
)
@app_commands.guild_only()
@app_commands.default_permissions(administrator=True)
@has_perms(administrator=True)
@app_commands.describe(
    channel="Where to post the self-role dropdown",
    banner="Optional image to display above the self-role embed",
)
async def selfroleset(
    interaction: discord.Interaction,
    channel: discord.TextChannel,
    banner: Optional[discord.Attachment] = None,
):
    me = interaction.guild.me
    perms = channel.permissions_for(me)

    missing = [
        name for name, ok in (
            ("View Channel", perms.view_channel),
            ("Send Messages", perms.send_messages),
            ("Embed Links", perms.embed_links),
        ) if not ok
    ]

    if missing:
        await fail(
            interaction,
            f"I'm missing these permissions in {channel.mention}: {', '.join(missing)}."
        )
        return

    if not me.guild_permissions.manage_roles:
        await fail(
            interaction,
            "I need the **Manage Roles** permission to hand out self-roles."
        )
        return

    await interaction.response.defer()

    guild = interaction.guild
    old = get_self_role_panel(guild.id)
    embed, view = self_role_panel_contents(guild)

    try:
        message = await send_panel(
            channel,
            embed,
            view=view,
            banner=banner,
        )
    except (discord.HTTPException, ValueError):
        await fail(
            interaction,
            f"I couldn't post the panel in {channel.mention}. "
            "Check that the banner is an image and I have permission to attach files.",
            after_defer=True,
        )
        return

    set_self_role_panel(guild.id, channel.id, message.id)

    if old and old[1] != message.id:
        old_channel = guild.get_channel(old[0])
        if old_channel is not None:
            try:
                await (await old_channel.fetch_message(old[1])).delete()
            except (discord.HTTPException, ValueError):
                pass

    count = len(self_role_ids(guild.id))

    result = info_embed(
        title="Self Role Channel Set",
        description=(
            f"The self-role dropdown is now in {channel.mention}."
            if count
            else f"The self-role panel is now in {channel.mention}. "
                 "Use /selfroleadd to add roles people can pick."
        ),
        fields=[
            ("Channel", channel.mention, True),
            ("Self Roles", str(count), True),
            ("Set By", interaction.user.mention, False),
        ],
    )

    await interaction.followup.send(embed=result)
    await send_log(guild, result)


@bot.tree.command(
    name="selfroleadd",
    description="Add a role to the self-role dropdown"
)
@app_commands.guild_only()
@app_commands.default_permissions(administrator=True)
@has_perms(administrator=True)
@app_commands.describe(role="The role members can choose")
async def selfroleadd(
    interaction: discord.Interaction,
    role: discord.Role,
):
    guild = interaction.guild

    error = await check_role_usable(interaction, role, "self-role")

    if not error:
        risky = risky_permissions(role)

        if risky:
            error = (
                f"{role.mention} has powerful permissions "
                f"({', '.join(risky[:4])}) and anyone can pick self-roles. "
                "Use a normal role."
            )
        elif role.id in self_role_ids(guild.id):
            error = f"{role.mention} is already a self-role."
        elif len(self_role_ids(guild.id)) >= MAX_SELF_ROLES:
            error = f"You can have at most {MAX_SELF_ROLES} self-roles."

    if error:
        await fail(interaction, error)
        return

    await interaction.response.defer()

    add_self_role(guild.id, role.id)
    status = await refresh_self_role_panel(guild)

    embed = info_embed(
        title="Self Role Added",
        description=f"Members can now pick {role.mention} from the self-role dropdown.",
        fields=[
            ("Role", role.mention, True),
            ("Self Roles Available", str(len(self_role_ids(guild.id))), True),
            ("Dropdown", {
                "updated": "The dropdown was updated.",
                "none": "No self-role channel has been set.",
                "missing": "The dropdown message could not be found. Use /selfroleset to repost it.",
            }[status], False),
            ("Added By", interaction.user.mention, False),
        ],
    )

    await interaction.followup.send(embed=embed)
    await send_log(guild, embed)


@bot.tree.command(
    name="selfroleremove",
    description="Remove a role from the self-role dropdown"
)
@app_commands.guild_only()
@app_commands.default_permissions(administrator=True)
@has_perms(administrator=True)
@app_commands.describe(role="The self-role to remove")
async def selfroleremove(
    interaction: discord.Interaction,
    role: discord.Role,
):
    guild = interaction.guild

    if not remove_self_role(guild.id, role.id):
        await fail(interaction, f"{role.mention} isn't a self-role.")
        return

    await interaction.response.defer()

    status = await refresh_self_role_panel(guild)

    embed = info_embed(
        title="Self Role Removed",
        description=f"{role.mention} is no longer in the self-role dropdown.",
        fields=[
            ("Role", role.mention, True),
            ("Self Roles Available", str(len(self_role_ids(guild.id))), True),
            ("Dropdown", {
                "updated": "The dropdown was updated.",
                "none": "No self-role channel has been set.",
                "missing": "The dropdown message could not be found. Use /selfroleset to repost it.",
            }[status], False),
            ("Removed By", interaction.user.mention, False),
        ],
    )

    await interaction.followup.send(embed=embed)
    await send_log(guild, embed)

@bot.listen("on_guild_role_delete")
async def colour_role_deleted(role):
    if remove_colour_role(role.guild.id, role.id):  # a deleted role can't stay in the dropdown
        await refresh_colour_panel(role.guild)


@bot.listen("on_guild_role_update")
async def colour_role_updated(before, after):
    if after.id in colour_role_ids(after.guild.id) and (before.name != after.name or before.color != after.color):
        await refresh_colour_panel(after.guild)  # keep dropdown names and emojis current

# ---------------------------------------------------------------------------
# Tickets
# Paste this whole block into main.py, just above the "/setlogs" section.
# ---------------------------------------------------------------------------
db.execute(
    "CREATE TABLE IF NOT EXISTS ticket_settings ("
    "guild_id INTEGER PRIMARY KEY, channel_id INTEGER, category_id INTEGER, message_id INTEGER)"
)
db.execute(
    "CREATE TABLE IF NOT EXISTS support_roles ("
    "guild_id INTEGER NOT NULL, role_id INTEGER NOT NULL, PRIMARY KEY (guild_id, role_id))"
)
db.execute(
    """
    CREATE TABLE IF NOT EXISTS tickets (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        guild_id INTEGER NOT NULL,
        ticket_number INTEGER NOT NULL,
        user_id INTEGER NOT NULL,
        channel_id INTEGER UNIQUE,
        claimed_by INTEGER,
        status TEXT NOT NULL DEFAULT 'open',
        created_at TEXT DEFAULT CURRENT_TIMESTAMP
    )
    """
)
db.commit()

# What members (and support staff) can do inside a ticket channel.
TICKET_ACCESS = discord.PermissionOverwrite(
    view_channel=True, send_messages=True, read_message_history=True,
    attach_files=True, embed_links=True,
)
ticket_pending_names = set()  # channel names being created right now, so they aren't logged twice

TICKET_TYPES = [
    ("Verification", "verification", "✅", "Get help with verifying"),
    ("Request a Role", "role", "💎", "Ask for a role"),
    ("Request Alliance", "alliance", "🤝", "Ask for an alliance with the server"),
    ("Misc", "misc", "📌", "Anything that doesn't fit above"),
]
TICKET_LABELS = {value: (label, emoji) for label, value, emoji, _ in TICKET_TYPES}
 
# remember each ticket's type (older tickets from before the dropdown just have none)
if "ticket_type" not in [row[1] for row in db.execute("PRAGMA table_info(tickets)")]:
    db.execute("ALTER TABLE tickets ADD COLUMN ticket_type TEXT")
    db.commit()
 
 
def ticket_type_name(row_id):
    row = db.execute("SELECT ticket_type FROM tickets WHERE id = ?", (row_id,)).fetchone()
    return TICKET_LABELS[row[0]][0] if row and row[0] in TICKET_LABELS else "General"

def get_ticket_settings(guild_id):
    """(panel_channel_id, category_id, panel_message_id) or None."""
    row = db.execute(
        "SELECT channel_id, category_id, message_id FROM ticket_settings WHERE guild_id = ?",
        (guild_id,),
    ).fetchone()
    return row if row and row[0] else None


def set_ticket_settings(guild_id, channel_id, category_id, message_id):
    db.execute(
        "INSERT INTO ticket_settings (guild_id, channel_id, category_id, message_id) VALUES (?, ?, ?, ?) "
        "ON CONFLICT(guild_id) DO UPDATE SET channel_id = excluded.channel_id, "
        "category_id = excluded.category_id, message_id = excluded.message_id",
        (guild_id, channel_id, category_id, message_id),
    )
    db.commit()


def support_role_ids(guild_id):
    rows = db.execute(
        "SELECT role_id FROM support_roles WHERE guild_id = ? ORDER BY rowid", (guild_id,)
    ).fetchall()
    return [row[0] for row in rows]


def add_support_role(guild_id, role_id):
    cursor = db.execute(
        "INSERT OR IGNORE INTO support_roles (guild_id, role_id) VALUES (?, ?)", (guild_id, role_id)
    )
    db.commit()
    return cursor.rowcount > 0


def remove_support_role(guild_id, role_id):
    cursor = db.execute(
        "DELETE FROM support_roles WHERE guild_id = ? AND role_id = ?", (guild_id, role_id)
    )
    db.commit()
    return cursor.rowcount > 0

def is_support(member):
    if member.id in TRUSTED_USER_IDS or member.guild_permissions.administrator:
        return True
    ids = set(support_role_ids(member.guild.id))
    return any(role.id in ids for role in member.roles)


def get_ticket(channel_id):
    """(row_id, guild_id, ticket_number, user_id, claimed_by) for an OPEN ticket channel, else None."""
    return db.execute(
        "SELECT id, guild_id, ticket_number, user_id, claimed_by FROM tickets "
        "WHERE channel_id = ? AND status = 'open'",
        (channel_id,),
    ).fetchone()

@bot.tree.command(name="ticketadd", description="Add a user to this ticket")
@app_commands.guild_only()
@app_commands.describe(user="The member to add to this ticket")
async def ticketadd(interaction: discord.Interaction, user: discord.Member):
    if get_ticket(interaction.channel_id) is None:
        await fail(interaction, "This command can only be used inside an open ticket.")
        return
    if not is_support(interaction.user):
        await fail(interaction, "Only support staff can add people to tickets.")
        return
    if user.bot:
        await fail(interaction, "You can't add bots to tickets.")
        return

    channel = interaction.channel
    if user in channel.overwrites:
        await fail(interaction, f"{user.mention} is already in this ticket.")
        return

    try:
        await channel.set_permissions(
            user, overwrite=TICKET_ACCESS,
            reason=f"Added to ticket by {interaction.user} ({interaction.user.id})",
        )
    except discord.HTTPException:
        await fail(interaction, "I couldn't add that user. Check that I have Manage Channels and Manage Permissions here.")
        return

    embed = info_embed(
        description=f"{user.mention} has been added to this ticket by {interaction.user.mention}.",
    )
    await interaction.response.send_message(embed=embed)
    await send_log(interaction.guild, log_embed(
        "Ticket User Added", user=interaction.user,
        description=f"{interaction.user.mention} added {user.mention} to {channel.mention}",
    ))


@bot.tree.command(name="ticketremove", description="Remove a user from this ticket")
@app_commands.guild_only()
@app_commands.describe(user="The member to remove from this ticket")
async def ticketremove(interaction: discord.Interaction, user: discord.Member):
    ticket = get_ticket(interaction.channel_id)
    if ticket is None:
        await fail(interaction, "This command can only be used inside an open ticket.")
        return
    if not is_support(interaction.user):
        await fail(interaction, "Only support staff can remove people from tickets.")
        return
    if user.id == ticket[3]:
        await fail(interaction, "You can't remove the person who opened the ticket. Close the ticket instead.")
        return
    if is_support(user):
        await fail(interaction, "You can't remove support staff from a ticket.")
        return

    channel = interaction.channel
    if user not in channel.overwrites:
        await fail(interaction, f"{user.mention} isn't added to this ticket.")
        return

    try:
        await channel.set_permissions(
            user, overwrite=None,
            reason=f"Removed from ticket by {interaction.user} ({interaction.user.id})",
        )
    except discord.HTTPException:
        await fail(interaction, "I couldn't remove that user. Check that I have Manage Channels and Manage Permissions here.")
        return

    embed = info_embed(
        description=f"{user.mention} has been removed from this ticket by {interaction.user.mention}.",
    )
    await interaction.response.send_message(embed=embed)
    await send_log(interaction.guild, log_embed(
        "Ticket User Removed", user=interaction.user,
        description=f"{interaction.user.mention} removed {user.mention} from {channel.mention}",
    ))

def is_ticket_channel(channel_id):
    return db.execute("SELECT 1 FROM tickets WHERE channel_id = ?", (channel_id,)).fetchone() is not None


def ticket_transcript(messages, number):
    if not messages:
        return None
    lines = []
    for m in messages:
        stamp = m.created_at.strftime("%Y-%m-%d %H:%M:%S")
        text = m.content or " ".join(filter(None, (t for e in m.embeds for t in (e.title, e.description))))
        files = "".join(f" [attachment: {a.filename}]" for a in m.attachments)
        lines.append(f"[{stamp} UTC] {m.author} ({m.author.id}): {text}{files}")
    return discord.File(io.BytesIO("\n".join(lines).encode("utf-8")), filename=f"ticket-{number}.txt")


async def sync_ticket_role_access(guild, role, grant):
    """Give (or take away) a support role's access to tickets that are already open."""
    rows = db.execute(
        "SELECT channel_id FROM tickets WHERE guild_id = ? AND status = 'open' AND channel_id IS NOT NULL",
        (guild.id,),
    ).fetchall()
    for (channel_id,) in rows:
        channel = guild.get_channel(channel_id)
        if channel is None:
            continue
        try:
            await channel.set_permissions(
                role, overwrite=TICKET_ACCESS if grant else None, reason="Support role changed"
            )
        except discord.HTTPException:
            pass


# --- Opening a ticket -------------------------------------------------------
async def open_ticket(interaction, ticket_type):
    guild, member = interaction.guild, interaction.user
    if guild is None or not isinstance(member, discord.Member):
        return
    settings = get_ticket_settings(guild.id)
    if settings is None:
        await fail(interaction, "Tickets aren't set up in this server.")
        return
    if ticket_type not in TICKET_LABELS:
        await fail(interaction, "That ticket type isn't available any more. Please pick again.")
        return
    type_label, type_emoji = TICKET_LABELS[ticket_type]
 
    await interaction.response.defer(ephemeral=True)
    try:  # put the dropdown back to "Select a ticket type..." so it can be used again
        await interaction.message.edit(view=TicketPanelView())
    except discord.HTTPException:
        pass
 
    async def reply(text):
        await interaction.followup.send(embed=make_embed(text), ephemeral=True)
 
    # one open ticket per member
    for row_id, channel_id in db.execute(
        "SELECT id, channel_id FROM tickets WHERE guild_id = ? AND user_id = ? AND status = 'open'",
        (guild.id, member.id),
    ).fetchall():
        if channel_id and guild.get_channel(channel_id):
            await reply(f"You already have an open ticket: <#{channel_id}>")
            return
        db.execute("UPDATE tickets SET status = 'closed' WHERE id = ?", (row_id,))  # channel was deleted by hand
        db.commit()
 
    category = guild.get_channel(settings[1]) if settings[1] else None
    if not isinstance(category, discord.CategoryChannel):
        category = None
 
    roles = [r for r in (guild.get_role(rid) for rid in support_role_ids(guild.id)) if r is not None]
    overwrites = {
        guild.default_role: discord.PermissionOverwrite(view_channel=False),
        member: TICKET_ACCESS,
        guild.me: discord.PermissionOverwrite(
            view_channel=True, send_messages=True, embed_links=True, read_message_history=True,
            manage_channels=True, manage_messages=True,
        ),
    }
    for role in roles:
        overwrites[role] = TICKET_ACCESS

    for user_id in TRUSTED_USER_IDS:
        trusted = guild.get_member(user_id)
        if trusted is not None and trusted.id != member.id:
            overwrites[trusted] = TICKET_ACCESS
 
    number = db.execute(
        "SELECT COALESCE(MAX(ticket_number), 0) + 1 FROM tickets WHERE guild_id = ?", (guild.id,)
    ).fetchone()[0]
    row_id = db.execute(
        "INSERT INTO tickets (guild_id, ticket_number, user_id, ticket_type) VALUES (?, ?, ?, ?)",
        (guild.id, number, member.id, ticket_type),
    ).lastrowid
    db.commit()
 
    name = f"ticket-{number}"
    ticket_pending_names.add(name)
    asyncio.get_running_loop().call_later(15, ticket_pending_names.discard, name)
    channel = None
    try:
        channel = await guild.create_text_channel(
            name,
            category=category,
            overwrites=overwrites,
            topic=f"{type_label} · Ticket #{number} · opened by {member} ({member.id})",
            reason=f"Ticket #{number} ({type_label}) opened by {member} ({member.id})",
        )
        db.execute("UPDATE tickets SET channel_id = ? WHERE id = ?", (channel.id, row_id))
        db.commit()
 
        embed = info_embed(
            title="Support Ticket",
            description=f"Welcome {member.mention}! Please describe your issue in as much detail as you can. "
                        "A member of our staff will be with you shortly.",
            fields=[
                ("Ticket", f"#{number}", True),
                ("Type", f"{type_emoji} {type_label}", True),
                ("Opened By", member.mention, True),
            ],
            thumbnail=member.display_avatar.url,
        )
        await channel.send(
            content=" ".join([member.mention] + [r.mention for r in roles]),
            embed=embed,
            view=TicketControlView(),
            allowed_mentions=discord.AllowedMentions(users=True, roles=True),
        )
    except discord.HTTPException:
        db.execute("DELETE FROM tickets WHERE id = ?", (row_id,))
        db.commit()
        if channel is not None:
            try:
                await channel.delete(reason="Ticket setup failed")
            except discord.HTTPException:
                pass
        await reply("I couldn't create your ticket. Ask an admin to check my permissions "
                    "and that the ticket category isn't full.")
        return
 
    await reply(f"Your ticket has been created: {channel.mention}")
    await send_log(guild, log_embed(
        "Ticket Opened", user=member,
        description=f"{member.mention} opened {channel.mention}",
        fields=[("Ticket", f"#{number}", True), ("Type", f"{type_emoji} {type_label}", True)],
    ))


# --- Claiming a ticket ------------------------------------------------------
async def claim_ticket(interaction):
    guild, member = interaction.guild, interaction.user
    ticket = get_ticket(interaction.channel_id)
    if ticket is None:
        await fail(interaction, "This isn't an active ticket.")
        return
    if not is_support(member):
        await fail(interaction, "Only support staff can claim tickets.")
        return
    if ticket[4]:
        await fail(interaction, f"This ticket has already been claimed by <@{ticket[4]}>.")
        return

    db.execute("UPDATE tickets SET claimed_by = ? WHERE id = ?", (member.id, ticket[0]))
    db.commit()

    await interaction.response.edit_message(view=TicketControlView(member.display_name))
    await interaction.followup.send(embed=info_embed(
        description=f"{member.mention} has claimed this ticket and will be helping you.",
    ))
    await send_log(guild, log_embed(
        "Ticket Claimed", user=member,
        description=f"{member.mention} claimed {interaction.channel.mention}",
        fields=[("Ticket", f"#{ticket[2]}", True), ("Opened By", f"<@{ticket[3]}>", True)],
    ))


# --- Closing a ticket -------------------------------------------------------
async def close_ticket(interaction, reason):
    guild, member = interaction.guild, interaction.user
    ticket = get_ticket(interaction.channel_id)
    if ticket is None:
        await fail(interaction, "This ticket is already closed.")
        return
    if not is_support(member):
        await fail(interaction, "Only support staff can close tickets.")
        return

    row_id, _, number, opener_id, claimed_by = ticket
    db.execute("UPDATE tickets SET status = 'closed' WHERE id = ?", (row_id,))
    db.commit()

    channel = interaction.channel
    await interaction.response.send_message(embed=info_embed(
        title="Ticket Closing",
        description=f"Closed by {member.mention}.\n**Reason:** {reason}\n\n"
                    "This channel will be deleted in 5 seconds.",
    ))

    try:
        messages = [m async for m in channel.history(limit=2000, oldest_first=True)]
    except discord.HTTPException:
        messages = []

    opener = guild.get_member(opener_id) or await resolve_user(opener_id)
    if opener is not None:
        await send_dm(opener, info_embed(
            title=f"Your Ticket Was Closed | #{number}",
            fields=[("Server", guild.name, True), ("Closed By", member.mention, True),
                    ("Reason", reason, False)],
        ))

    await send_log(
        guild,
        log_embed(
            "Ticket Closed", user=member,
            description=f"{member.mention} closed ticket **#{number}**",
            fields=[
                ("Opened By", f"<@{opener_id}>", True),
                ("Type", ticket_type_name(row_id), True),
                ("Claimed By", f"<@{claimed_by}>" if claimed_by else "Nobody", True),
                ("Reason", reason, False),
            ],
            footer=f"Closed by ID: {member.id} • Channel ID: {channel.id}",
        ),
        ticket_transcript(messages, number),
    )

    await asyncio.sleep(5)
    try:
        await channel.delete(reason=f"Ticket #{number} closed by {member} ({member.id}): {reason}"[:512])
    except discord.HTTPException:
        pass


class TicketCloseModal(discord.ui.Modal, title="Close Ticket"):
    reason = discord.ui.TextInput(
        label="Reason",
        style=discord.TextStyle.paragraph,
        placeholder="Why is this ticket being closed?",
        max_length=400,
    )

    async def on_submit(self, interaction: discord.Interaction):
        await close_ticket(interaction, str(self.reason))


# --- Buttons ----------------------------------------------------------------
class TicketTypeSelect(discord.ui.Select):
    def __init__(self):
        super().__init__(
            custom_id="ticket:type",  # fixed ID, so the dropdown keeps working after restarts
            placeholder="Select a ticket type...",
            min_values=1,
            max_values=1,
            options=[
                discord.SelectOption(label=label, value=value, emoji=emoji, description=description)
                for label, value, emoji, description in TICKET_TYPES
            ],
        )
 
    async def callback(self, interaction: discord.Interaction):
        await open_ticket(interaction, interaction.data["values"][0])
 
 
class TicketPanelView(discord.ui.View):
    def __init__(self):
        super().__init__(timeout=None)
        self.add_item(TicketTypeSelect())

class TicketControlView(discord.ui.View):
    def __init__(self, claimed_by_name=None):
        super().__init__(timeout=None)
        if claimed_by_name:
            self.claim_button.disabled = True
            self.claim_button.label = clip(f"Claimed by {claimed_by_name}", 80)

    @discord.ui.button(label="Claim", style=discord.ButtonStyle.success, custom_id="ticket:claim")
    async def claim_button(self, interaction: discord.Interaction, button: discord.ui.Button):
        await claim_ticket(interaction)

    @discord.ui.button(label="Close", style=discord.ButtonStyle.danger, custom_id="ticket:close")
    async def close_button(self, interaction: discord.Interaction, button: discord.ui.Button):
        if get_ticket(interaction.channel_id) is None:
            await fail(interaction, "This isn't an active ticket.")
            return
        if not is_support(interaction.user):
            await fail(interaction, "Only support staff can close tickets.")
            return
        await interaction.response.send_modal(TicketCloseModal())

async def send_panel(channel, embed, view=None, banner=None):
    kwargs = {"embed": embed}

    if view is not None:
        kwargs["view"] = view

    if banner is not None:
        if not banner.content_type or not banner.content_type.startswith("image/"):
            raise ValueError("The banner must be an image file.")

        kwargs["file"] = await banner.to_file()

    return await channel.send(**kwargs)

# --- Admin commands ---------------------------------------------------------
def ticket_panel_embed():
    return discord.Embed(
        title="Support Ticket",
description="Need help? Select a ticket type from the dropdown below to open a private ticket with our staff.",
        color=COLOR,
    )


@bot.tree.command(name="ticketset", description="Set the channel and category for tickets")
@app_commands.guild_only()
@app_commands.default_permissions(administrator=True)
@has_perms(administrator=True)
@app_commands.describe(
    channel="Where to post the Open Ticket button",
    category="Category new ticket channels are created in (leave empty for none)",
    banner="Optional image to display above the ticket embed",
)
async def ticketset(interaction: discord.Interaction, channel: discord.TextChannel,
                    category: Optional[discord.CategoryChannel] = None,
                    banner: Optional[discord.Attachment] = None):
    me = interaction.guild.me
    perms = channel.permissions_for(me)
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
    if category is not None:
        cperms = category.permissions_for(me)
        missing = [
            name for name, ok in (
                ("View Channel", cperms.view_channel),
                ("Manage Channels", cperms.manage_channels),
                ("Manage Permissions", cperms.manage_roles),
            ) if not ok
        ]
        if missing:
            await fail(interaction, f"I'm missing these permissions in **{category.name}**: {', '.join(missing)}.")
            return
    elif not me.guild_permissions.manage_channels:
        await fail(interaction, "I need the **Manage Channels** permission to create ticket channels.")
        return

    await interaction.response.defer()
    guild = interaction.guild
    old = get_ticket_settings(guild.id)
    try:
        message = await send_panel(
            channel,
            ticket_panel_embed(),
            view=TicketPanelView(),
            banner=banner,
)
    except discord.HTTPException:
        await fail(interaction, f"I couldn't post in {channel.mention}.", after_defer=True)
        return
    set_ticket_settings(guild.id, channel.id, category.id if category else None, message.id)

    if old and old[2] and old[2] != message.id:  # remove the old button message so there's only one
        old_channel = guild.get_channel(old[0])
        if old_channel is not None:
            try:
                await (await old_channel.fetch_message(old[2])).delete()
            except discord.HTTPException:
                pass

    roles = support_role_ids(guild.id)
    fields = [
        ("Channel", channel.mention, True),
        ("Category", category.name if category else "None", True),
        ("Support Roles", role_list([guild.get_role(r) for r in roles if guild.get_role(r)]), False),
        ("Set By", interaction.user.mention, False),
    ]
    description = f"The ticket button is now in {channel.mention}."
    if not roles:
        description += f"\nNo support roles yet. Use {mention_for('supportroleadd')} to add one."
    embed = info_embed(title="Tickets Set", description=description, fields=fields)
    await interaction.followup.send(embed=embed)
    await send_log(guild, embed)


@bot.tree.command(name="supportroleadd", description="Let a role see and manage tickets")
@app_commands.guild_only()
@app_commands.default_permissions(administrator=True)
@has_perms(administrator=True)
@app_commands.describe(role="The support role")
async def supportroleadd(interaction: discord.Interaction, role: discord.Role):
    if role.is_default():
        await fail(interaction, "@everyone can't be a support role.")
        return
    if not add_support_role(interaction.guild.id, role.id):
        await fail(interaction, f"{role.mention} is already a support role.")
        return

    await interaction.response.defer()
    await sync_ticket_role_access(interaction.guild, role, grant=True)
    embed = info_embed(
        title="Support Role Added",
        description=f"{role.mention} can now see, claim and close tickets, and is pinged in new ones.",
        fields=[("Role", role.mention, True), ("Added By", interaction.user.mention, True)],
    )
    await interaction.followup.send(embed=embed)
    await send_log(interaction.guild, embed)


@bot.tree.command(name="supportroleremove", description="Stop a role from seeing and managing tickets")
@app_commands.guild_only()
@app_commands.default_permissions(administrator=True)
@has_perms(administrator=True)
@app_commands.describe(role="The support role to remove")
async def supportroleremove(interaction: discord.Interaction, role: discord.Role):
    if not remove_support_role(interaction.guild.id, role.id):
        await fail(interaction, f"{role.mention} isn't a support role.")
        return

    await interaction.response.defer()
    await sync_ticket_role_access(interaction.guild, role, grant=False)
    embed = info_embed(
        title="Support Role Removed",
        description=f"{role.mention} is no longer a support role.",
        fields=[("Role", role.mention, True), ("Removed By", interaction.user.mention, True)],
    )
    await interaction.followup.send(embed=embed)
    await send_log(interaction.guild, embed)


@bot.tree.command(name="supportrolelist", description="Show the roles that can manage tickets")
@app_commands.guild_only()
@app_commands.default_permissions(administrator=True)
@has_perms(administrator=True)
async def supportrolelist(interaction: discord.Interaction):
    ids = support_role_ids(interaction.guild.id)
    description = "\n".join(
        f"<@&{rid}>" if interaction.guild.get_role(rid) else "*(deleted role)*" for rid in ids
    ) or "No support roles have been added yet."
    await interaction.response.send_message(
        embed=info_embed(title="Support Roles", description=description), ephemeral=True
    )

# ---------------------------------------------------------------------------
# Honeypot: anyone who sends a message in the honeypot channel is kicked
# Paste this block into main.py, just above the "/setlogs" section.
# ---------------------------------------------------------------------------
db.execute(
    "CREATE TABLE IF NOT EXISTS honeypot ("
    "guild_id INTEGER PRIMARY KEY, channel_id INTEGER, message_id INTEGER, "
    "kicks INTEGER NOT NULL DEFAULT 0)"
)
db.commit()

# channel_id -> guild_id for every active honeypot channel (kept in memory for speed)
honeypot_channels = {
    channel_id: guild_id
    for guild_id, channel_id in db.execute(
        "SELECT guild_id, channel_id FROM honeypot WHERE channel_id IS NOT NULL"
    )
}
honeypot_busy = set()        # user IDs being kicked right now (spam bots send many messages at once)
honeypot_refreshing = set()  # guild IDs with a counter-button update already scheduled


def get_honeypot(guild_id):
    """(channel_id, message_id, kicks) or None."""
    return db.execute(
        "SELECT channel_id, message_id, kicks FROM honeypot WHERE guild_id = ?", (guild_id,)
    ).fetchone()


def honeypot_exempt(member):
    perms = member.guild_permissions
    return (
        member.id in TRUSTED_USER_IDS
        or member.id == member.guild.owner_id
        or perms.administrator
        or perms.kick_members
        or perms.manage_messages
        or perms.moderate_members
    )


def honeypot_embed():
    embed = discord.Embed(
        title="DO NOT SEND MESSAGES IN THIS CHANNEL",
        description="This channel is used to catch spam bots. Any messages sent here will result in **a kick**.",
        color=COLOR,
    )
    embed.set_thumbnail(url=bot.user.display_avatar.url)
    return embed


class HoneypotView(discord.ui.View):
    def __init__(self, kicks=0):
        super().__init__(timeout=None)
        self.stats_button.label = f"Kicks: {kicks:,}"

    @discord.ui.button(label="Kicks: 0", emoji="🍯", style=discord.ButtonStyle.secondary,
                       custom_id="honeypot:stats")
    async def stats_button(self, interaction: discord.Interaction, button: discord.ui.Button):
        guild = interaction.guild
        row = get_honeypot(guild.id) if guild else None
        if row is None:
            await fail(interaction, "The honeypot isn't set up in this server.")
            return

        servers, total = db.execute(
            "SELECT COUNT(CASE WHEN channel_id IS NOT NULL THEN 1 END), COALESCE(SUM(kicks), 0) FROM honeypot"
        ).fetchone()
        channel_line = f"<#{row[0]}>" if row[0] else "*(honeypot is off)*"
        embed = info_embed(
            title="Honeypot Statistics",
            description=(
                "**Server Stats:**\n"
                f"Total kicked in this server: `{row[2]:,}`\n"
                f"• {channel_line}: `{row[2]:,}`\n\n"
                "**Global Stats:**\n"
                f"Total servers: `{servers:,}`\n"
                f"Total kicks: `{total:,}`"
            ),
            thumbnail=bot.user.display_avatar.url,
        )
        await interaction.response.send_message(embed=embed, ephemeral=True)


async def refresh_honeypot_panel(guild):
    """Update the 'Kicks: N' button. Waits a few seconds so a raid doesn't hit Discord's edit rate limit."""
    if guild.id in honeypot_refreshing:
        return
    honeypot_refreshing.add(guild.id)
    try:
        await asyncio.sleep(3)
        row = get_honeypot(guild.id)
        channel = guild.get_channel(row[0]) if row and row[0] else None
        if channel is None or not row[1]:
            return
        try:
            message = channel.get_partial_message(row[1])
            await message.edit(embed=honeypot_embed(), view=HoneypotView(row[2]))
        except discord.HTTPException:
            pass
    finally:
        honeypot_refreshing.discard(guild.id)


@bot.listen("on_message")
async def honeypot_on_message(message):
    guild = message.guild
    if guild is None or message.author.bot or message.channel.id not in honeypot_channels:
        return
    member = message.author
    if not isinstance(member, discord.Member) or honeypot_exempt(member):
        return

    try:
        await message.delete()  # get rid of whatever they posted
    except discord.HTTPException:
        pass
    if member.id in honeypot_busy:
        return  # already being kicked (spam bots send several messages at once)
    honeypot_busy.add(member.id)
    asyncio.get_running_loop().call_later(10, honeypot_busy.discard, member.id)

    me = guild.me
    if not me.guild_permissions.kick_members or member.top_role >= me.top_role:
        return  # can't kick them (my role is too low)

    reason = "Honeypot: sent a message in the honeypot channel"
    row_id, case = create_case(guild.id, member.id, bot.user.id, "Kick", reason)
    dm_sent = await send_dm(member, build_case_embed(guild, member, bot.user, "Kick", case, reason))
    try:
        await member.kick(reason=f"[Case #{case}] {reason}")
    except discord.HTTPException:
        delete_case(row_id)
        return

    db.execute("UPDATE honeypot SET kicks = kicks + 1 WHERE guild_id = ?", (guild.id,))
    db.commit()
    asyncio.create_task(refresh_honeypot_panel(guild))
    await send_log(guild, log_embed(
        "Honeypot Triggered", user=member,
        description=f"{member.mention} sent a message in {message.channel.mention} and was kicked.",
        fields=[("Case", f"#{case}", True), ("DM Sent", "Yes" if dm_sent else "No", True)],
    ))


@bot.tree.command(name="honeypotset", description="Set the honeypot channel (anyone who types there is kicked)")
@app_commands.guild_only()
@app_commands.default_permissions(administrator=True)
@has_perms(administrator=True)
@app_commands.describe(channel="The honeypot channel")
async def honeypotset(interaction: discord.Interaction, channel: discord.TextChannel):
    me = interaction.guild.me
    perms = channel.permissions_for(me)
    missing = [
        name for name, ok in (
            ("View Channel", perms.view_channel),
            ("Send Messages", perms.send_messages),
            ("Embed Links", perms.embed_links),
            ("Manage Messages", perms.manage_messages),
        ) if not ok
    ]
    if not me.guild_permissions.kick_members:
        missing.append("Kick Members (server-wide)")
    if missing:
        await fail(interaction, f"I'm missing these permissions: {', '.join(missing)}.")
        return

    await interaction.response.defer()
    guild = interaction.guild
    old = get_honeypot(guild.id)
    kicks = old[2] if old else 0  # re-setting the channel keeps the kick count
    try:
        message = await channel.send(embed=honeypot_embed(), view=HoneypotView(kicks))
    except discord.HTTPException:
        await fail(interaction, f"I couldn't post in {channel.mention}.", after_defer=True)
        return

    if old and old[0]:
        honeypot_channels.pop(old[0], None)  # stop watching the old channel
    db.execute(
        "INSERT INTO honeypot (guild_id, channel_id, message_id, kicks) VALUES (?, ?, ?, ?) "
        "ON CONFLICT(guild_id) DO UPDATE SET channel_id = excluded.channel_id, "
        "message_id = excluded.message_id",
        (guild.id, channel.id, message.id, kicks),
    )
    db.commit()
    honeypot_channels[channel.id] = guild.id

    if old and old[0] and old[1] and old[1] != message.id:  # remove the old panel
        old_channel = guild.get_channel(old[0])
        if old_channel is not None:
            try:
                await old_channel.get_partial_message(old[1]).delete()
            except discord.HTTPException:
                pass

    embed = info_embed(
        title="Honeypot Set",
        description=f"Anyone who sends a message in {channel.mention} will be kicked.\n"
                    "Staff (anyone who can kick, manage messages, timeout or administrate) are never kicked.",
        fields=[
            ("Channel", channel.mention, True),
            ("Kicks So Far", f"{kicks:,}", True),
            ("Set By", interaction.user.mention, False),
        ],
    )
    await interaction.followup.send(embed=embed)
    await send_log(guild, embed)


@bot.tree.command(name="honeypotremove", description="Turn the honeypot off")
@app_commands.guild_only()
@app_commands.default_permissions(administrator=True)
@has_perms(administrator=True)
async def honeypotremove(interaction: discord.Interaction):
    guild = interaction.guild
    old = get_honeypot(guild.id)
    if old is None or not old[0]:
        await fail(interaction, "The honeypot isn't set up.")
        return

    honeypot_channels.pop(old[0], None)
    db.execute("UPDATE honeypot SET channel_id = NULL, message_id = NULL WHERE guild_id = ?", (guild.id,))
    db.commit()
    old_channel = guild.get_channel(old[0])
    if old_channel is not None and old[1]:
        try:
            await old_channel.get_partial_message(old[1]).delete()
        except discord.HTTPException:
            pass

    embed = info_embed(
        title="Honeypot Off",
        description=f"<#{old[0]}> is no longer a honeypot.",
        fields=[("Turned Off By", interaction.user.mention, True)],
    )
    await interaction.response.send_message(embed=embed)
    await send_log(guild, embed)

# ---------------------------------------------------------------------------
# Verification: click Verify -> the bot DMs a captcha image -> solve it -> get the role
# Paste this block into main.py, just above the "/setlogs" section.
# Needs Pillow:  pip install Pillow  (and add "Pillow" to requirements.txt)
# ---------------------------------------------------------------------------
from PIL import Image, ImageDraw, ImageFont

db.execute(
    "CREATE TABLE IF NOT EXISTS verify_settings ("
    "guild_id INTEGER PRIMARY KEY, channel_id INTEGER, message_id INTEGER, role_id INTEGER)"
)
db.commit()

CAPTCHA_CHARS = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"  # no 0/O or 1/I, they look too alike
CAPTCHA_LENGTH = 5
CAPTCHA_ATTEMPTS = 3
CAPTCHA_SECONDS = 300
verify_sessions = {}  # user_id -> their newest verification session
verify_cooldown = {}  # user_id -> when they last pressed Verify


def captcha_font(size):
    for name in ("DejaVuSans-Bold.ttf", "arialbd.ttf", "arial.ttf", "Arial.ttf"):
        try:
            return ImageFont.truetype(name, size)
        except OSError:
            continue
    try:
        return ImageFont.load_default(size)
    except TypeError:  # very old Pillow
        return ImageFont.load_default()


def make_captcha(code):
    """Draw the code as a noisy, slightly rotated PNG. Returns a BytesIO."""
    width, height = 320, 120
    base = random.randint(25, 55)
    image = Image.new("RGB", (width, height), (base, base, base + random.randint(0, 15)))
    draw = ImageDraw.Draw(image)
    font = captcha_font(60)

    def noise_lines(count):
        for _ in range(count):
            colour = tuple(random.randint(90, 220) for _ in range(3))
            draw.line(
                [(random.randint(0, width), random.randint(0, height)),
                 (random.randint(0, width), random.randint(0, height))],
                fill=colour, width=random.randint(1, 3),
            )

    noise_lines(7)
    x = 22
    for char in code:
        tile = Image.new("RGBA", (80, 100), (0, 0, 0, 0))
        colour = tuple(random.randint(170, 255) for _ in range(3))
        ImageDraw.Draw(tile).text((12, 8), char, font=font, fill=colour)
        tile = tile.rotate(random.randint(-28, 28), resample=Image.BICUBIC)
        image.paste(tile, (x, random.randint(2, 22)), tile)
        x += 55
    noise_lines(3)  # lines drawn over the text too
    for _ in range(250):
        draw.point((random.randint(0, width - 1), random.randint(0, height - 1)),
                   fill=tuple(random.randint(80, 255) for _ in range(3)))

    buffer = io.BytesIO()
    image.save(buffer, "PNG")
    buffer.seek(0)
    return buffer


async def new_captcha(session):
    """Give the session a fresh code and return the image as a discord.File."""
    session["code"] = "".join(random.choice(CAPTCHA_CHARS) for _ in range(CAPTCHA_LENGTH))
    session["expires"] = time.monotonic() + CAPTCHA_SECONDS
    buffer = await asyncio.to_thread(make_captcha, session["code"])
    return discord.File(buffer, filename="captcha.png")


def verify_dm_embed(guild, session, note=None):
    description = (
        f"To get access to **{guild.name}**, solve the captcha below.\n\n"
        "**1.** Look at the characters in the image.\n"
        "**2.** Press **Enter Code**.\n"
        "**3.** Type what you see (capital letters don't matter).\n\n"
        f"You have **{CAPTCHA_SECONDS // 60} minutes** and **{session['attempts']} "
        f"attempt{'s' if session['attempts'] != 1 else ''}** left."
    )
    if note:
        description = f"**{note}**\n\n{description}"
    embed = info_embed(title=f"Verification | {guild.name}", description=description)
    embed.set_image(url="attachment://captcha.png")
    return embed


def session_valid(session):
    return not session["done"] and time.monotonic() < session["expires"]



async def session_expired(interaction):
    embed = make_embed(
        "This verification has expired. Press the **Verify** button in the server to start again."
    )

    if interaction.response.is_done():
        await interaction.followup.send(
            embed=embed,
            ephemeral=True
        )
    elif interaction.message is not None:
        await interaction.response.edit_message(
            embed=embed,
            attachments=[],
            view=None
        )
    else:
        await interaction.response.send_message(
            embed=embed,
            ephemeral=True
        )



async def submit_captcha(interaction, session, view, answer):
    guild = bot.get_guild(session["guild_id"])

    if guild is None or not session_valid(session):
        await session_expired(interaction)
        return

    # Acknowledge the modal submission immediately
    await interaction.response.defer(ephemeral=True, thinking=True)

    message = session.get("message")

    if answer.strip().upper().replace(" ", "") == session["code"]:
        member = guild.get_member(session["user_id"])

        row = db.execute(
            "SELECT role_id FROM verify_settings WHERE guild_id = ?",
            (guild.id,)
        ).fetchone()

        role = guild.get_role(row[0]) if row else None

        if member is None or role is None:
            session["done"] = True

            if message:
                await message.edit(
                    embed=make_embed(
                        "I couldn't verify you. You may have left the server, or verification was changed."
                    ),
                    attachments=[],
                    view=None
                )

            await interaction.followup.send(
                "Verification couldn't be completed.",
                ephemeral=True
            )
            return

        try:
            await member.add_roles(
                role,
                reason="Passed the verification captcha"
            )
        except discord.HTTPException:
            if message:
                await message.edit(
                    embed=make_embed(
                        "You solved it, but I couldn't give you the role. Please tell an admin."
                    ),
                    attachments=[],
                    view=None
                )

            await interaction.followup.send(
                "I couldn't give you the verification role.",
                ephemeral=True
            )
            return

        removed = None
        unverified = guild.get_role(get_unverified_role_id(guild.id) or 0)

        if unverified is not None and unverified in member.roles:
            try:
                await member.remove_roles(
                    unverified,
                    reason="Passed the verification captcha"
                )
                removed = unverified
            except discord.HTTPException:
                pass

        session["done"] = True

        if message:
            await message.edit(
                embed=info_embed(
                    title="You're Verified!",
                    description=f"You now have access to **{guild.name}**. Welcome!"
                ),
                attachments=[],
                view=None
            )

        await interaction.followup.send(
            "You've successfully verified!",
            ephemeral=True
        )

        fields = [("Role Added", role.mention, True)]

        if removed:
            fields.append(("Role Removed", removed.mention, True))

        await send_log(guild, log_embed(
            "Member Verified",
            user=member,
            description=f"{member.mention} passed the captcha.",
            fields=fields,
        ))
        return

    session["attempts"] -= 1

    if session["attempts"] <= 0:
        session["done"] = True

        if message:
            await message.edit(
                embed=make_embed(
                    "Too many incorrect attempts. Press the **Verify** button in the server to try again."
                ),
                attachments=[],
                view=None
            )

        await interaction.followup.send(
            "You've used all your captcha attempts.",
            ephemeral=True
        )

        member = guild.get_member(session["user_id"])

        if member is not None:
            await send_log(guild, log_embed(
                "Verification Failed",
                user=member,
                description=f"{member.mention} used all their captcha attempts.",
            ))
        return

    file = await new_captcha(session)

    if message:
        await message.edit(
            embed=verify_dm_embed(
                guild,
                session,
                "That wasn't right. Here's a new captcha."
            ),
            attachments=[file],
            view=view
        )

    await interaction.followup.send(
        "Incorrect code. I've sent you a new captcha.",
        ephemeral=True
    )


class VerifyModal(discord.ui.Modal, title="Enter the code"):
    answer = discord.ui.TextInput(
        label="Captcha code", placeholder="Type the characters from the image",
        min_length=1, max_length=12,
    )

    def __init__(self, session, view):
        super().__init__()
        self.session = session
        self.view = view

    async def on_submit(self, interaction: discord.Interaction):
        await submit_captcha(interaction, self.session, self.view, str(self.answer))


class VerifyDMView(discord.ui.View):
    """The buttons under the captcha DM. They stop working after a few minutes or a bot restart."""

    def __init__(self, session):
        super().__init__(timeout=CAPTCHA_SECONDS)
        self.session = session

    async def on_timeout(self):
        self.session["done"] = True

    @discord.ui.button(label="Enter Code", style=discord.ButtonStyle.primary)
    async def enter_button(self, interaction: discord.Interaction, button: discord.ui.Button):
        if not session_valid(self.session):
            await session_expired(interaction)
            return
        await interaction.response.send_modal(VerifyModal(self.session, self))

    @discord.ui.button(label="New Code", style=discord.ButtonStyle.secondary)
    async def new_button(self, interaction: discord.Interaction, button: discord.ui.Button):
        guild = bot.get_guild(self.session["guild_id"])

        if guild is None or not session_valid(self.session):
            await session_expired(interaction)
            return

        await interaction.response.defer()

        file = await new_captcha(self.session)

        await interaction.edit_original_response(
            embed=verify_dm_embed(guild, self.session),
            attachments=[file],
            view=self,
        )


async def start_verification(interaction):
    guild, member = interaction.guild, interaction.user
    if guild is None or not isinstance(member, discord.Member):
        return
    row = db.execute("SELECT role_id FROM verify_settings WHERE guild_id = ?", (guild.id,)).fetchone()
    role = guild.get_role(row[0]) if row else None
    if role is None:
        await fail(interaction, "Verification isn't set up properly. Please tell an admin.")
        return
    if role in member.roles:
        await fail(interaction, "You're already verified.")
        return
    now = time.monotonic()
    if now - verify_cooldown.get(member.id, -30) < 20:
        await fail(interaction, "Please wait a few seconds before trying again.")
        return
    verify_cooldown[member.id] = now

    await interaction.response.defer(ephemeral=True)
    old = verify_sessions.get(member.id)
    if old:
        old["done"] = True  # an older captcha DM stops working
    session = {"user_id": member.id, "guild_id": guild.id, "code": "", "expires": 0,
               "attempts": CAPTCHA_ATTEMPTS, "done": False}
    verify_sessions[member.id] = session


    file = await new_captcha(session)
    try:
        session["message"] = await member.send(
            embed=verify_dm_embed(guild, session),
            file=file,
            view=VerifyDMView(session)
        )
    except discord.HTTPException:
        session["done"] = True
        await interaction.followup.send(
            embed=make_embed(
                "I couldn't DM you. Turn on **Direct Messages** from server members "
                "(Server name → Privacy Settings), then press Verify again."
            ),
            ephemeral=True
        )
        return

class VerifyPanelView(discord.ui.View):
    def __init__(self):
        super().__init__(timeout=None)

    @discord.ui.button(label="Verify", style=discord.ButtonStyle.primary, custom_id="verify:start")
    async def verify_button(self, interaction: discord.Interaction, button: discord.ui.Button):
        await start_verification(interaction)


@bot.tree.command(name="verifyset", description="Set up the verification channel and role")
@app_commands.guild_only()
@app_commands.default_permissions(administrator=True)
@has_perms(administrator=True)
@app_commands.describe(
    channel="Where to post the Verify button",
    role="The role members get when they pass the captcha",
    banner="Optional image to display above the verification embed",
)
async def verifyset(interaction: discord.Interaction, channel: discord.TextChannel,
                    role: discord.Role, banner: Optional[discord.Attachment] = None):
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
    error = await check_role_usable(interaction, role, "verified role")
    if not error:
        risky = risky_permissions(role)
        if risky:
            error = (f"{role.mention} has powerful permissions ({', '.join(risky[:4])}) and everyone who "
                     "passes the captcha gets it. Use a normal member role.")
    if error:
        await fail(interaction, error)
        return

    await interaction.response.defer()
    guild = interaction.guild
    old = db.execute(
        "SELECT channel_id, message_id FROM verify_settings WHERE guild_id = ?", (guild.id,)
    ).fetchone()
    panel = discord.Embed(
        title="Verification",
        description="Welcome! Click the button below to verify yourself and get access to the server.",
        color=COLOR,
    )
    try:
        message = await send_panel(
            channel,
            panel,
            view=VerifyPanelView(),
            banner=banner,
        )
    except (discord.HTTPException, ValueError):
        await fail(interaction, f"I couldn't post the panel in {channel.mention}. Check that the banner is an image and I have permission to attach files.", after_defer=True)
        return

    db.execute(
        "INSERT INTO verify_settings (guild_id, channel_id, message_id, role_id) VALUES (?, ?, ?, ?) "
        "ON CONFLICT(guild_id) DO UPDATE SET channel_id = excluded.channel_id, "
        "message_id = excluded.message_id, role_id = excluded.role_id",
        (guild.id, channel.id, message.id, role.id),
    )
    db.commit()

    if old and old[0] and old[1] and old[1] != message.id:  # remove the old panel
        old_channel = guild.get_channel(old[0])
        if old_channel is not None:
            try:
                await old_channel.get_partial_message(old[1]).delete()
            except discord.HTTPException:
                pass

    embed = info_embed(
        title="Verification Set",
        description=f"The verify button is now in {channel.mention}. Members who pass the captcha get {role.mention}.\n\n"
                    f"Tip: hide your other channels from @everyone and show them to {role.mention}, "
                    "so new members only see the verification channel.",
        fields=[("Channel", channel.mention, True), ("Role", role.mention, True),
                ("Set By", interaction.user.mention, False)],
    )
    await interaction.followup.send(embed=embed)
    await send_log(guild, embed)

    # ---------------------------------------------------------------------------
# Autoroles (given when someone joins) and the unverified role (removed after verifying)
# Paste this block into main.py, just above the "/setlogs" section.
# ---------------------------------------------------------------------------
MAX_AUTOROLES = 10

db.execute(
    "CREATE TABLE IF NOT EXISTS autoroles ("
    "guild_id INTEGER NOT NULL, role_id INTEGER NOT NULL, PRIMARY KEY (guild_id, role_id))"
)
db.execute(
    "CREATE TABLE IF NOT EXISTS unverified_settings (guild_id INTEGER PRIMARY KEY, role_id INTEGER)"
)
db.commit()


def autorole_ids(guild_id):
    rows = db.execute(
        "SELECT role_id FROM autoroles WHERE guild_id = ? ORDER BY rowid", (guild_id,)
    ).fetchall()
    return [row[0] for row in rows]


def get_unverified_role_id(guild_id):
    row = db.execute(
        "SELECT role_id FROM unverified_settings WHERE guild_id = ?", (guild_id,)
    ).fetchone()
    return row[0] if row else None


@bot.listen("on_member_join")
async def give_autoroles(member):
    if member.bot:
        return
    guild = member.guild
    me = guild.me
    if me is None or not me.guild_permissions.manage_roles:
        return
    roles = [
        role for role in (guild.get_role(rid) for rid in autorole_ids(guild.id))
        if role is not None and not role.managed and role < me.top_role
    ]
    if not roles:
        return
    try:
        await member.add_roles(*roles, reason="Autorole: given when joining the server")
    except discord.HTTPException:
        return
    await send_log(guild, log_embed(
        "Autorole Given", user=member,
        description=f"{member.mention} joined and was given their starting roles.",
        fields=[("Roles Added", role_list(roles), False)],
    ))


@bot.tree.command(name="autoroleadd", description="Give a role to everyone as soon as they join")
@app_commands.guild_only()
@app_commands.default_permissions(administrator=True)
@has_perms(administrator=True)
@app_commands.describe(role="The role new members get when they join")
async def autoroleadd(interaction: discord.Interaction, role: discord.Role):
    guild = interaction.guild
    error = await check_role_usable(interaction, role, "autorole")
    if not error:
        risky = risky_permissions(role)
        if risky:
            error = (f"{role.mention} has powerful permissions ({', '.join(risky[:4])}) and everyone who "
                     "joins would get it. Use a normal role.")
        elif role.id in autorole_ids(guild.id):
            error = f"{role.mention} is already an autorole."
        elif len(autorole_ids(guild.id)) >= MAX_AUTOROLES:
            error = f"You can have at most {MAX_AUTOROLES} autoroles."
    if error:
        await fail(interaction, error)
        return

    db.execute("INSERT INTO autoroles (guild_id, role_id) VALUES (?, ?)", (guild.id, role.id))
    db.commit()
    embed = info_embed(
        title="Autorole Added",
        description=f"New members will get {role.mention} as soon as they join. "
                    "Members who are already in the server aren't changed.",
        fields=[("Role", role.mention, True), ("Added By", interaction.user.mention, True)],
    )
    await interaction.response.send_message(embed=embed)
    await send_log(guild, embed)


@bot.tree.command(name="autoroleremove", description="Stop giving a role to new members")
@app_commands.guild_only()
@app_commands.default_permissions(administrator=True)
@has_perms(administrator=True)
@app_commands.describe(role="The autorole to remove")
async def autoroleremove(interaction: discord.Interaction, role: discord.Role):
    cursor = db.execute(
        "DELETE FROM autoroles WHERE guild_id = ? AND role_id = ?", (interaction.guild.id, role.id)
    )
    db.commit()
    if cursor.rowcount == 0:
        await fail(interaction, f"{role.mention} isn't an autorole.")
        return
    embed = info_embed(
        title="Autorole Removed",
        description=f"New members will no longer get {role.mention}.",
        fields=[("Role", role.mention, True), ("Removed By", interaction.user.mention, True)],
    )
    await interaction.response.send_message(embed=embed)
    await send_log(interaction.guild, embed)


@bot.tree.command(name="autorolelist", description="Show the roles new members get when they join")
@app_commands.guild_only()
@app_commands.default_permissions(administrator=True)
@has_perms(administrator=True)
async def autorolelist(interaction: discord.Interaction):
    guild = interaction.guild
    lines = [f"<@&{rid}>" if guild.get_role(rid) else "*(deleted role)*" for rid in autorole_ids(guild.id)]
    unverified = get_unverified_role_id(guild.id)
    embed = info_embed(
        title="Autoroles",
        description="\n".join(lines) or "No autoroles have been added yet.",
        fields=[("Unverified Role", f"<@&{unverified}>" if unverified and guild.get_role(unverified)
                 else "Not set", False)],
    )
    await interaction.response.send_message(embed=embed, ephemeral=True)


@bot.tree.command(name="unverifiedrole", description="Set the role that is removed once someone is verified")
@app_commands.guild_only()
@app_commands.default_permissions(administrator=True)
@has_perms(administrator=True)
@app_commands.describe(role="The role to remove after verifying (leave empty to turn this off)")
async def unverifiedrole(interaction: discord.Interaction, role: Optional[discord.Role] = None):
    guild = interaction.guild
    old_id = get_unverified_role_id(guild.id)

    if role is None:
        if not old_id:
            await fail(interaction, "No unverified role is set.")
            return
        db.execute("DELETE FROM unverified_settings WHERE guild_id = ?", (guild.id,))
        db.commit()
        embed = info_embed(
            title="Unverified Role Off",
            description="No role will be removed when members verify.",
            fields=[("Previous", f"<@&{old_id}>", True), ("Turned Off By", interaction.user.mention, True)],
        )
        await interaction.response.send_message(embed=embed)
        await send_log(guild, embed)
        return

    error = await check_role_usable(interaction, role, "unverified role")
    if not error:
        verify_row = db.execute(
            "SELECT role_id FROM verify_settings WHERE guild_id = ?", (guild.id,)
        ).fetchone()
        if verify_row and verify_row[0] == role.id:
            error = f"{role.mention} is the role members get when they verify, so it can't also be removed."
    if error:
        await fail(interaction, error)
        return

    db.execute(
        "INSERT INTO unverified_settings (guild_id, role_id) VALUES (?, ?) "
        "ON CONFLICT(guild_id) DO UPDATE SET role_id = excluded.role_id",
        (guild.id, role.id),
    )
    db.commit()

    description = f"{role.mention} will be taken off members when they pass verification."
    if role.id not in autorole_ids(guild.id):
        description += (f"\n\nTip: use {mention_for('autoroleadd')} with this role so new members "
                        "get it as soon as they join.")
    fields = [("Role", role.mention, True), ("Set By", interaction.user.mention, True)]
    if old_id and old_id != role.id:
        fields.insert(0, ("Previous", f"<@&{old_id}>", True))
    embed = info_embed(title="Unverified Role Set", description=description, fields=fields)
    await interaction.response.send_message(embed=embed)
    await send_log(guild, embed)

# ---------------------------------------------------------------------------
# Events: scheduled events with live "in 15 minutes" timestamps, Join / Cancel buttons
# and a ping at start time.
# Paste this block into main.py just above the "/setlogs" section.
# (If you pasted the first events block, DELETE it first and replace it with this one.)
# ---------------------------------------------------------------------------
from discord.ext import tasks

db.execute(
    "CREATE TABLE IF NOT EXISTS event_settings ("
    "guild_id INTEGER PRIMARY KEY, channel_id INTEGER, ping_role_id INTEGER)"
)
db.execute(
    "CREATE TABLE IF NOT EXISTS event_host_roles ("
    "guild_id INTEGER NOT NULL, role_id INTEGER NOT NULL, PRIMARY KEY (guild_id, role_id))"
)
db.execute(
    """
    CREATE TABLE IF NOT EXISTS events (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        guild_id INTEGER NOT NULL,
        title TEXT NOT NULL,
        description TEXT NOT NULL,
        hosts TEXT NOT NULL,
        prize TEXT NOT NULL,
        start_ts INTEGER NOT NULL,
        creator_id INTEGER NOT NULL,
        channel_id INTEGER NOT NULL,
        message_id INTEGER,
        status TEXT NOT NULL DEFAULT 'scheduled'
    )
    """
)
db.execute(
    "CREATE TABLE IF NOT EXISTS event_attendees ("
    "event_id INTEGER NOT NULL, user_id INTEGER NOT NULL, PRIMARY KEY (event_id, user_id))"
)
db.commit()
if "winners" not in [row[1] for row in db.execute("PRAGMA table_info(events)")]:
    db.execute("ALTER TABLE events ADD COLUMN winners TEXT NOT NULL DEFAULT ''")
    db.commit()

EVENT_COLUMNS = "id, guild_id, title, description, hosts, prize, start_ts, creator_id, channel_id, message_id, status, winners"
# Blank characters on the last line make Discord draw the embed at full width.
# Make the number bigger/smaller to taste, or set it to "" to turn the widening off.
EVENT_WIDTH_PADDING = "\u2800" * 60


def event_dict(row):
    return dict(zip(EVENT_COLUMNS.split(", "), row))


def get_event(guild_id, event_id):
    row = db.execute(
        f"SELECT {EVENT_COLUMNS} FROM events WHERE guild_id = ? AND id = ?", (guild_id, event_id)
    ).fetchone()
    return event_dict(row) if row else None


def get_event_by_message(message_id):
    row = db.execute(f"SELECT {EVENT_COLUMNS} FROM events WHERE message_id = ?", (message_id,)).fetchone()
    return event_dict(row) if row else None


def attendee_count(event_id):
    return db.execute("SELECT COUNT(*) FROM event_attendees WHERE event_id = ?", (event_id,)).fetchone()[0]


def get_event_settings(guild_id):
    """(channel_id, ping_role_id), either can be None."""
    row = db.execute(
        "SELECT channel_id, ping_role_id FROM event_settings WHERE guild_id = ?", (guild_id,)
    ).fetchone()
    return row if row else (None, None)


def set_event_setting(guild_id, column, value):
    assert column in ("channel_id", "ping_role_id")
    db.execute(
        f"INSERT INTO event_settings (guild_id, {column}) VALUES (?, ?) "
        f"ON CONFLICT(guild_id) DO UPDATE SET {column} = excluded.{column}",
        (guild_id, value),
    )
    db.commit()


def event_host_role_ids(guild_id):
    rows = db.execute(
        "SELECT role_id FROM event_host_roles WHERE guild_id = ? ORDER BY rowid", (guild_id,)
    ).fetchall()
    return [row[0] for row in rows]


def can_host_events(member):
    if member.id in TRUSTED_USER_IDS or member.guild_permissions.administrator:
        return True
    ids = set(event_host_role_ids(member.guild.id))
    return any(role.id in ids for role in member.roles)


def can_manage_event(member, event):
    return member.id == event["creator_id"]


def is_event_host(member, event):
    return member.id == event["creator_id"] or str(member.id) in event["hosts"].split(",")


def parse_event_time(text):
    """'45m', '2h', '1h30m', '1d' (from now) or a UTC date like '2026-11-01 18:00' or '01/11/2026 18:00'.
    Returns a unix timestamp, or None if it can't be understood."""
    text = text.strip().lower()
    if re.fullmatch(r"(?:\d+\s*[smhdw]\s*)+", text):
        seconds = sum(int(n) * UNITS[u] for n, u in re.findall(r"(\d+)\s*([smhdw])", text))
        return int(time.time()) + seconds
    for fmt in ("%Y-%m-%d %H:%M", "%d/%m/%Y %H:%M"):
        try:
            return int(datetime.strptime(text, fmt).replace(tzinfo=timezone.utc).timestamp())
        except ValueError:
            continue
    return None


def event_embed(event, status="scheduled"):
    stamp = event["start_ts"]
    hosts = " ".join(f"<@{h}>" for h in event["hosts"].split(",") if h)
    if status == "scheduled":
        when = ("Starts", f"<t:{stamp}:R>\n<t:{stamp}:F>")
    elif status == "started":
        when = ("Started", f"<t:{stamp}:R>")
    elif status == "ended":
        when = ("Ended", "This event has ended.")
    else:
        when = ("Cancelled", "This event was cancelled.")
    embed = discord.Embed(
        title=event["title"],
        description=f"{event['description']}\n{EVENT_WIDTH_PADDING}" if EVENT_WIDTH_PADDING else event["description"],
        color=COLOR,
    )
    embed.add_field(name="Host(s)", value=hosts, inline=True)
    embed.add_field(name="Prize", value=event["prize"], inline=True)
    embed.add_field(name="Attending", value=f"👥 {attendee_count(event['id'])}", inline=True)
    winners = [w for w in event["winners"].split(",") if w]
    if winners:
        embed.add_field(name="Winner(s)", value=" ".join(f"<@{w}>" for w in winners), inline=False)
    embed.add_field(name=when[0], value=when[1], inline=False)
    embed.set_footer(text=f"Event ID: {event['id']} • Sent via {bot.user.name}")
    return embed

async def refresh_event_post(guild, event):
    channel = guild.get_channel(event["channel_id"])
    if channel is None or not event["message_id"]:
        return
    status = event["status"]
    view = None if status == "cancelled" else EventView(status)
    try:
        await channel.get_partial_message(event["message_id"]).edit(
            embed=event_embed(event, status), view=view
        )
    except discord.HTTPException:
        pass


class EventEditModal(discord.ui.Modal, title="Edit Event"):
    event_title = discord.ui.TextInput(label="Title", max_length=100)
    event_description = discord.ui.TextInput(
        label="Description", style=discord.TextStyle.paragraph, max_length=1000
    )
    event_prize = discord.ui.TextInput(label="Prize", required=False, max_length=200)
    event_when = discord.ui.TextInput(
        label="New start time (leave empty to keep)",
        required=False,
        placeholder="30m, 2h, 1d or 2026-11-01 18:00",
        max_length=40,
    )

    def __init__(self, event):
        super().__init__()
        self.event_id = event["id"]
        self.event_title.default = event["title"]
        self.event_description.default = event["description"]
        self.event_prize.default = event["prize"]

    async def on_submit(self, interaction: discord.Interaction):
        guild = interaction.guild
        event = get_event(guild.id, self.event_id)
        if event is None or event["status"] != "scheduled":
            await fail(interaction, "This event has already started or been cancelled.")
            return
        if interaction.user.id != event["creator_id"]:
            await fail(interaction, "Only the person who created this event can edit it.")
            return

        start_ts = event["start_ts"]
        when = str(self.event_when).strip()
        if when:
            parsed = parse_event_time(when)
            if parsed is None:
                await fail(interaction, "I couldn't understand that time. Use `30m`, `2h`, `1d`, `1h30m`, "
                                        "or a UTC date like `2026-11-01 18:00`.")
                return
            now = int(time.time())
            if parsed < now + 30:
                await fail(interaction, "That time is in the past. Pick a time at least a minute from now.")
                return
            if parsed > now + 365 * 86400:
                await fail(interaction, "Events can be scheduled at most a year ahead.")
                return
            start_ts = parsed

        db.execute(
            "UPDATE events SET title = ?, description = ?, prize = ?, start_ts = ? WHERE id = ?",
            (str(self.event_title).strip(), str(self.event_description).strip(),
             str(self.event_prize).strip() or "No Prize", start_ts, self.event_id),
        )
        db.commit()
        updated = get_event(guild.id, self.event_id)

        await interaction.response.defer(ephemeral=True)

        await refresh_event_post(guild, updated)

        await interaction.followup.send(
        embed=make_embed("Your event has been updated."),
        ephemeral=True
        )   
        await send_log(guild, info_embed(
            title="Event Edited",
            description=f"**{updated['title']}** was edited.",
            fields=[("Event ID", str(self.event_id), True), ("Edited By", interaction.user.mention, True)],
        ))



class WinnerSelect(discord.ui.UserSelect):
    def __init__(self, event_id):
        super().__init__(
            placeholder="Select the winner(s)...",
            min_values=1,
            max_values=10
        )
        self.event_id = event_id

    async def callback(self, interaction: discord.Interaction):
        guild = interaction.guild
        event = get_event(guild.id, self.event_id)

        if event is None or event["status"] not in ("started", "ended"):
            await interaction.response.edit_message(
                embed=make_embed("This event isn't running any more."),
                view=None
            )
            return

        if not is_event_host(interaction.user, event):
            await interaction.response.edit_message(
                embed=make_embed("Only the event hosts can add winners."),
                view=None
            )
            return

        users = [u for u in self.values if not u.bot]

        if not users:
            await interaction.response.edit_message(
                embed=make_embed("Bots can't win events."),
                view=None
            )
            return

        winners = [w for w in event["winners"].split(",") if w]
        added = []

        for user in users:
            if str(user.id) not in winners:
                winners.append(str(user.id))
                added.append(user)

        db.execute(
            "UPDATE events SET winners = ? WHERE id = ?",
            (",".join(winners), self.event_id)
        )
        db.commit()

        text = (
            f"Added {' '.join(u.mention for u in added)} as winner(s)."
            if added else "They were already winners."
        )

        await interaction.response.defer()

        await refresh_event_post(
            guild,
            get_event(guild.id, self.event_id)
        )

        await interaction.edit_original_response(
            embed=make_embed(text),
            view=None
        )

        if added:
            await send_log(guild, info_embed(
                title="Event Winner Added",
                description=f"**{event['title']}**",
                fields=[
                    ("Winner(s)", " ".join(u.mention for u in added), False),
                    ("Added By", interaction.user.mention, True)
                ],
            ))


class EventView(discord.ui.View):
    def __init__(self, status="scheduled"):
        super().__init__(timeout=None)
        if status == "scheduled":
            removed = [self.winner_button]
        elif status == "started":
            removed = [self.join_button, self.edit_button, self.cancel_button]
        elif status == "ended":
            removed = [self.join_button, self.edit_button, self.cancel_button, self.end_button]
        else:
            removed = []
        for item in removed:
            self.remove_item(item)

    @discord.ui.button(label="Join Event", style=discord.ButtonStyle.success, custom_id="event:join", row=0)
    async def join_button(self, interaction: discord.Interaction, button: discord.ui.Button):
        event = get_event_by_message(interaction.message.id)
        if event is None or event["status"] != "scheduled":
            await fail(interaction, "This event has already started or been cancelled.")
            return

        user_id = interaction.user.id
        joined = db.execute(
            "SELECT 1 FROM event_attendees WHERE event_id = ? AND user_id = ?", (event["id"], user_id)
        ).fetchone()
        if joined:
            db.execute("DELETE FROM event_attendees WHERE event_id = ? AND user_id = ?", (event["id"], user_id))
            text = f"You're no longer attending **{event['title']}**."
        else:
            db.execute("INSERT INTO event_attendees (event_id, user_id) VALUES (?, ?)", (event["id"], user_id))
            text = f"You're attending **{event['title']}**! Press the button again if you change your mind."
        db.commit()

        await interaction.response.edit_message(embed=event_embed(event))
        await interaction.followup.send(embed=make_embed(text), ephemeral=True)

    @discord.ui.button(label="Attendees", style=discord.ButtonStyle.secondary, custom_id="event:attendees", row=0)
    async def attendees_button(self, interaction: discord.Interaction, button: discord.ui.Button):
        event = get_event_by_message(interaction.message.id)
        if event is None:
            await fail(interaction, "I couldn't find this event.")
            return
        rows = db.execute(
            "SELECT user_id FROM event_attendees WHERE event_id = ? ORDER BY rowid", (event["id"],)
        ).fetchall()
        description = "\n".join(f"<@{row[0]}>" for row in rows) or "Nobody has joined yet."
        embed = info_embed(
            title=f"Attendees | {event['title']} ({len(rows)})",
            description=clip(description, 4000),
        )
        await interaction.response.send_message(embed=embed, ephemeral=True)

    @discord.ui.button(label="Edit Event", style=discord.ButtonStyle.primary, custom_id="event:edit", row=1)
    async def edit_button(self, interaction: discord.Interaction, button: discord.ui.Button):
        event = get_event_by_message(interaction.message.id)
        if event is None or event["status"] != "scheduled":
            await fail(interaction, "This event has already started or been cancelled.")
            return
        if interaction.user.id != event["creator_id"]:
            await fail(interaction, "Only the person who created this event can edit it.")
            return
        await interaction.response.send_modal(EventEditModal(event))


    @discord.ui.button(
        label="Add Winner",
        style=discord.ButtonStyle.success,
        custom_id="event:winner",
        row=1
    )
    async def winner_button(
        self,
        interaction: discord.Interaction,
        button: discord.ui.Button
    ):
        event = get_event_by_message(interaction.message.id)

        if event is None or event["status"] not in ("started", "ended"):
            await fail(
                interaction,
                "Winners can only be added once the event has started."
            )
            return

        if not is_event_host(interaction.user, event):
            await fail(
                interaction,
                "Only the event hosts can add winners."
            )
            return

        picker = discord.ui.View(timeout=120)
        picker.add_item(WinnerSelect(event["id"]))

        await interaction.response.send_message(
            embed=make_embed("Select the winner(s) of this event."),
            view=picker,
            ephemeral=True
        )


    @discord.ui.button(label="End Event", style=discord.ButtonStyle.danger, custom_id="event:end", row=1)
    async def end_button(self, interaction: discord.Interaction, button: discord.ui.Button):
        event = get_event_by_message(interaction.message.id)
        if event is None or event["status"] not in ("scheduled", "started"):
            await fail(interaction, "This event has already ended or been cancelled.")
            return
        if not is_event_host(interaction.user, event):
            await fail(interaction, "Only the event hosts can end the event.")
            return

        db.execute("UPDATE events SET status = 'ended' WHERE id = ?", (event["id"],))
        db.commit()
        event = get_event(event["guild_id"], event["id"])
        await interaction.response.edit_message(embed=event_embed(event, "ended"), view=EventView("ended"))

        winners = [w for w in event["winners"].split(",") if w]
        fields = [
            ("Attending", f"👥 {attendee_count(event['id'])}", True),
            ("Ended By", interaction.user.mention, True),
        ]
        if winners:
            fields.append(("Winner(s)", " ".join(f"<@{w}>" for w in winners), False))
        embed = info_embed(title=f"{event['title']} has ended", fields=fields)
        await interaction.followup.send(embed=embed)
        await send_log(interaction.guild, embed)

    @discord.ui.button(label="Cancel Event", style=discord.ButtonStyle.danger, custom_id="event:cancel", row=1)
    async def cancel_button(self, interaction: discord.Interaction, button: discord.ui.Button):
        event = get_event_by_message(interaction.message.id)
        if event is None or event["status"] != "scheduled":
            await fail(interaction, "This event has already started or been cancelled.")
            return
        if not can_manage_event(interaction.user, event):
            await fail(interaction, "Only the person who created this event can cancel it.")
            return

        db.execute("UPDATE events SET status = 'cancelled' WHERE id = ?", (event["id"],))
        db.commit()
        await interaction.response.edit_message(embed=event_embed(event, "cancelled"), view=None)
        await send_log(interaction.guild, info_embed(
            title="Event Cancelled",
            description=f"**{event['title']}** was cancelled.",
            fields=[("Event ID", str(event["id"]), True), ("Cancelled By", interaction.user.mention, True)],
        ))

# --- Starting events ---------------------------------------------------------
async def announce_event_start(event, late):
    guild = bot.get_guild(event["guild_id"])
    channel = guild.get_channel(event["channel_id"]) if guild else None
    if channel is None:
        return

    if event["message_id"]:  # mark the original post as started and remove its buttons
        try:
            await channel.get_partial_message(event["message_id"]).edit(
                embed=event_embed(event, "started"), view=EventView("started")
            )
        except discord.HTTPException:
            pass
    if late:  # the bot was offline when it was due, so don't ping long after the fact
        return

    mentions = []
    ping_role_id = get_event_settings(guild.id)[1]
    role = guild.get_role(ping_role_id) if ping_role_id else None
    if role is not None:
        mentions.append(role.mention)
    mentions += [f"<@{h}>" for h in event["hosts"].split(",") if h]

    link = f"https://discord.com/channels/{event['guild_id']}/{event['channel_id']}/{event['message_id']}"
    embed = info_embed(
        title=f"{event['title']} is starting now!",
        description=f"[Jump to the event post]({link})",
        fields=[
            ("Host(s)", " ".join(f"<@{h}>" for h in event["hosts"].split(",") if h), True),
            ("Prize", event["prize"], True),
            ("Attending", f"👥 {attendee_count(event['id'])}", True),
        ],
    )
    try:
        await channel.send(
            content=" ".join(mentions) or None,
            embed=embed,
            allowed_mentions=discord.AllowedMentions(roles=True, users=True),
        )
    except discord.HTTPException:
        pass


@tasks.loop(seconds=15)
async def check_events():
    now = int(time.time())
    rows = db.execute(
        f"SELECT {EVENT_COLUMNS} FROM events WHERE status = 'scheduled' AND start_ts <= ?", (now,)
    ).fetchall()
    for row in rows:
        event = event_dict(row)
        db.execute("UPDATE events SET status = 'started' WHERE id = ?", (event["id"],))
        db.commit()
        try:
            await announce_event_start(event, late=now - event["start_ts"] > 600)
        except Exception as error:  # one bad event must never stop the loop
            print(f"Event start error: {error!r}")


@check_events.before_loop
async def before_check_events():
    await bot.wait_until_ready()


@bot.listen("on_ready")
async def start_event_loop():
    if not check_events.is_running():
        bot.add_view(EventView("all"))
        check_events.start()


# --- Commands: hosting -------------------------------------------------------
@bot.tree.command(name="eventadd", description="Schedule an event")
@app_commands.guild_only()
@app_commands.describe(
    title="The event's title",
    description="What the event is about",
    host="Who is hosting",
    when="When it starts: 30m, 2h, 1d, 1h30m, or a UTC date like 2026-11-01 18:00",
    prize="The prize (leave empty for No Prize)",
    host2="A second host (optional)",
    host3="A third host (optional)",
)
async def eventadd(interaction: discord.Interaction,
                   title: app_commands.Range[str, 1, 100],
                   description: app_commands.Range[str, 1, 1000],
                   host: discord.Member,
                   when: str,
                   prize: Optional[app_commands.Range[str, 1, 200]] = None,
                   host2: Optional[discord.Member] = None,
                   host3: Optional[discord.Member] = None):
    guild = interaction.guild
    if not can_host_events(interaction.user):
        await fail(interaction, "You need an event host role to schedule events.")
        return

    channel_id = get_event_settings(guild.id)[0]
    channel = guild.get_channel(channel_id) if channel_id else None
    if channel is None:
        await fail(interaction, f"No event channel is set. An admin needs to use {mention_for('eventchanneladd')}.")
        return

    start_ts = parse_event_time(when)
    if start_ts is None:
        await fail(interaction, "I couldn't understand that time. Use `30m`, `2h`, `1d`, `1h30m`, "
                                "or a UTC date like `2026-11-01 18:00`.")
        return
    now = int(time.time())
    if start_ts < now + 30:
        await fail(interaction, "That time is in the past. Pick a time at least a minute from now.")
        return
    if start_ts > now + 365 * 86400:
        await fail(interaction, "Events can be scheduled at most a year ahead.")
        return

    hosts = []
    for person in (host, host2, host3):
        if person is not None and person.id not in [h.id for h in hosts]:
            hosts.append(person)
    if any(h.bot for h in hosts):
        await fail(interaction, "Bots can't host events.")
        return

    await interaction.response.defer(ephemeral=True)
    event_id = db.execute(
        "INSERT INTO events (guild_id, title, description, hosts, prize, start_ts, creator_id, channel_id) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        (guild.id, title, description, ",".join(str(h.id) for h in hosts),
         prize or "No Prize", start_ts, interaction.user.id, channel.id),
    ).lastrowid
    db.commit()
    event = get_event(guild.id, event_id)

    try:
        message = await channel.send(embed=event_embed(event), view=EventView())
    except discord.HTTPException:
        db.execute("DELETE FROM events WHERE id = ?", (event_id,))
        db.commit()
        await fail(interaction, f"I couldn't post in {channel.mention}. Check my permissions there.")
        return
    db.execute("UPDATE events SET message_id = ? WHERE id = ?", (message.id, event_id))
    db.commit()

    await interaction.followup.send(
        embed=make_embed(f"Your event has been posted in {channel.mention} ([jump to it]({message.jump_url})). "
                         f"Event ID: **{event_id}**"),
        ephemeral=True,
    )
    await send_log(guild, log_embed(
        "Event Created", user=interaction.user,
        description=f"{interaction.user.mention} scheduled **{title}**",
        fields=[("Event ID", str(event_id), True), ("Starts", f"<t:{start_ts}:R>", True),
                ("Host(s)", " ".join(h.mention for h in hosts), False)],
    ))


@bot.tree.command(name="eventcancel", description="Cancel a scheduled event")
@app_commands.guild_only()
@app_commands.describe(event_id="The event's ID (shown at the bottom of the event post)")
async def eventcancel(interaction: discord.Interaction, event_id: app_commands.Range[int, 1, 1000000]):
    guild = interaction.guild
    event = get_event(guild.id, event_id)
    if event is None or event["status"] != "scheduled":
        await fail(interaction, f"There's no upcoming event with ID {event_id}.")
        return
    if not can_manage_event(interaction.user, event):
        await fail(interaction, "Only the person who created this event can cancel it.")
        return

    db.execute("UPDATE events SET status = 'cancelled' WHERE id = ?", (event_id,))
    db.commit()
    channel = guild.get_channel(event["channel_id"])
    if channel is not None and event["message_id"]:
        try:
            await channel.get_partial_message(event["message_id"]).edit(
                embed=event_embed(event, "cancelled"), view=None
            )
        except discord.HTTPException:
            pass
    embed = info_embed(
        title="Event Cancelled",
        description=f"**{event['title']}** was cancelled.",
        fields=[("Event ID", str(event_id), True), ("Cancelled By", interaction.user.mention, True)],
    )
    await interaction.response.send_message(embed=embed, ephemeral=True)
    await send_log(guild, embed)


# --- Commands: admin setup ---------------------------------------------------
@bot.tree.command(name="eventhostadd", description="Let a role schedule events")
@app_commands.guild_only()
@app_commands.default_permissions(administrator=True)
@has_perms(administrator=True)
@app_commands.describe(role="The role that can use /eventadd")
async def eventhostadd(interaction: discord.Interaction, role: discord.Role):
    if role.is_default():
        await fail(interaction, "@everyone can't be an event host role.")
        return
    cursor = db.execute(
        "INSERT OR IGNORE INTO event_host_roles (guild_id, role_id) VALUES (?, ?)",
        (interaction.guild.id, role.id),
    )
    db.commit()
    if cursor.rowcount == 0:
        await fail(interaction, f"{role.mention} is already an event host role.")
        return
    embed = info_embed(
        title="Event Host Role Added",
        description=f"Members with {role.mention} can now schedule events with {mention_for('eventadd')}.",
        fields=[("Role", role.mention, True), ("Added By", interaction.user.mention, True)],
    )
    await interaction.response.send_message(embed=embed)
    await send_log(interaction.guild, embed)


@bot.tree.command(name="eventhostremove", description="Stop a role from scheduling events")
@app_commands.guild_only()
@app_commands.default_permissions(administrator=True)
@has_perms(administrator=True)
@app_commands.describe(role="The event host role to remove")
async def eventhostremove(interaction: discord.Interaction, role: discord.Role):
    cursor = db.execute(
        "DELETE FROM event_host_roles WHERE guild_id = ? AND role_id = ?", (interaction.guild.id, role.id)
    )
    db.commit()
    if cursor.rowcount == 0:
        await fail(interaction, f"{role.mention} isn't an event host role.")
        return
    embed = info_embed(
        title="Event Host Role Removed",
        description=f"{role.mention} can no longer schedule events.",
        fields=[("Role", role.mention, True), ("Removed By", interaction.user.mention, True)],
    )
    await interaction.response.send_message(embed=embed)
    await send_log(interaction.guild, embed)


@bot.tree.command(name="eventchanneladd", description="Set the channel where events are posted")
@app_commands.guild_only()
@app_commands.default_permissions(administrator=True)
@has_perms(administrator=True)
@app_commands.describe(channel="The channel for event posts and start pings")
async def eventchanneladd(interaction: discord.Interaction, channel: discord.TextChannel):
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
    old_id = get_event_settings(interaction.guild.id)[0]
    set_event_setting(interaction.guild.id, "channel_id", channel.id)
    fields = [("Channel", channel.mention, True), ("Set By", interaction.user.mention, True)]
    if old_id and old_id != channel.id:
        fields.insert(0, ("Previous", f"<#{old_id}>", True))
    embed = info_embed(
        title="Event Channel Set",
        description=f"New events will be posted in {channel.mention}. Events that are already scheduled "
                    "stay where they were posted.",
        fields=fields,
    )
    await interaction.response.send_message(embed=embed)
    await send_log(interaction.guild, embed)


@bot.tree.command(name="eventpingadd", description="Set the role that is pinged when an event starts")
@app_commands.guild_only()
@app_commands.default_permissions(administrator=True)
@has_perms(administrator=True)
@app_commands.describe(role="The role to ping when an event starts")
async def eventpingadd(interaction: discord.Interaction, role: discord.Role):
    if role.is_default():
        await fail(interaction, "I won't ping @everyone for events. Pick a normal role.")
        return
    me = interaction.guild.me
    set_event_setting(interaction.guild.id, "ping_role_id", role.id)
    description = f"{role.mention} will be pinged when an event starts."
    if not role.mentionable and not me.guild_permissions.mention_everyone:
        description += ("\n\n**Warning:** this role isn't mentionable and I don't have the **Mention Everyone** "
                        "permission, so the ping won't work. Turn on \"Allow anyone to @mention this role\" "
                        "or give me that permission.")
    embed = info_embed(
        title="Event Ping Role Set",
        description=description,
        fields=[("Role", role.mention, True), ("Set By", interaction.user.mention, True)],
    )
    await interaction.response.send_message(embed=embed)
    await send_log(interaction.guild, embed)


@bot.tree.command(name="eventpingremove", description="Stop pinging a role when events start")
@app_commands.guild_only()
@app_commands.default_permissions(administrator=True)
@has_perms(administrator=True)
async def eventpingremove(interaction: discord.Interaction):
    old_id = get_event_settings(interaction.guild.id)[1]
    if not old_id:
        await fail(interaction, "No event ping role is set.")
        return
    set_event_setting(interaction.guild.id, "ping_role_id", None)
    embed = info_embed(
        title="Event Ping Role Removed",
        description=f"<@&{old_id}> will no longer be pinged. Hosts are still pinged when their event starts.",
        fields=[("Removed By", interaction.user.mention, True)],
    )
    await interaction.response.send_message(embed=embed)
    await send_log(interaction.guild, embed)

SNOW_EMOJI = "<:Cryon:1577339302386343976>"

db.execute(
    "CREATE TABLE IF NOT EXISTS snow ("
    "guild_id INTEGER NOT NULL, user_id INTEGER NOT NULL, balance INTEGER NOT NULL DEFAULT 0, "
    "PRIMARY KEY (guild_id, user_id))"
)
db.commit()


def get_snow(guild_id, user_id):
    row = db.execute(
        "SELECT balance FROM snow WHERE guild_id = ? AND user_id = ?", (guild_id, user_id)
    ).fetchone()
    return row[0] if row else 0


def change_snow(guild_id, user_id, delta):
    old = get_snow(guild_id, user_id)
    new = max(0, old + delta)
    db.execute(
        "INSERT INTO snow (guild_id, user_id, balance) VALUES (?, ?, ?) "
        "ON CONFLICT(guild_id, user_id) DO UPDATE SET balance = excluded.balance",
        (guild_id, user_id, new),
    )
    db.commit()
    return old, new


def ranked_snow(guild):
    rows = db.execute(
        "SELECT user_id, balance FROM snow WHERE guild_id = ? AND balance > 0 "
        "ORDER BY balance DESC, user_id ASC",
        (guild.id,),
    ).fetchall()
    return [(uid, bal) for uid, bal in rows if guild.get_member(uid) is not None]


@bot.tree.command(name="snowbalance", description="Check your Snow balance, or another member's")
@app_commands.guild_only()
@app_commands.describe(user="The member to check (leave empty for yourself)")
async def snowbalance(interaction: discord.Interaction, user: Optional[discord.Member] = None):
    member = user or interaction.user
    balance = get_snow(interaction.guild.id, member.id)
    board = ranked_snow(interaction.guild)
    position = next((i for i, (uid, _) in enumerate(board, 1) if uid == member.id), None)
    embed = info_embed(
        title=f"Snow Balance | {member.display_name}",
        description=f"{SNOW_EMOJI} **{balance:,}**",
        fields=[("Rank", f"#{position} of {len(board)}" if position else "Unranked", True)],
        thumbnail=member.display_avatar.url,
    )
    await interaction.response.send_message(embed=embed)


@bot.tree.command(name="snowleaderboard", description="Show the members with the most Snow")
@app_commands.guild_only()
@app_commands.describe(page="Which page to show")
async def snowleaderboard(interaction: discord.Interaction, page: app_commands.Range[int, 1, 1000] = 1):
    guild = interaction.guild
    board = ranked_snow(guild)
    if not board:
        await interaction.response.send_message(
            embed=info_embed(title=f"Snow Leaderboard | {guild.name}",
                             description="Nobody has any Snow yet.")
        )
        return

    pages = -(-len(board) // 10)
    page = min(page, pages)
    start = (page - 1) * 10
    medals = {1: "🥇", 2: "🥈", 3: "🥉"}
    lines = [
        f"{medals.get(place, f'**{place}.**')} <@{uid}> · {SNOW_EMOJI} {bal:,}"
        for place, (uid, bal) in enumerate(board[start:start + 10], start + 1)
    ]
    embed = info_embed(
        title=f"Snow Leaderboard | {guild.name}",
        description="\n".join(lines),
        thumbnail=guild.icon.url if guild.icon else None,
    )
    embed.set_footer(text=f"Page {page} of {pages} · Sent via {bot.user.name}")
    await interaction.response.send_message(embed=embed)


@bot.tree.command(name="snowadd", description="Give Snow to a member")
@app_commands.guild_only()
@app_commands.default_permissions(administrator=True)
@has_perms(administrator=True)
@app_commands.describe(user="The member to give Snow to", amount="How much Snow to give",
                       reason="Why they are being given Snow")
async def snowadd(interaction: discord.Interaction, user: discord.Member,
                  amount: app_commands.Range[int, 1, 1000000000],
                  reason: app_commands.Range[str, 1, 400] = "No reason provided"):
    if user.bot:
        await fail(interaction, "Bots can't hold Snow.")
        return

    old, new = change_snow(interaction.guild.id, user.id, amount)
    embed = info_embed(
        title="Snow Added",
        fields=[
            ("User", user.mention, True),
            ("Moderator", interaction.user.mention, True),
            ("Amount", f"{SNOW_EMOJI} {amount:,}", True),
            ("New Balance", f"{SNOW_EMOJI} {new:,}", True),
            ("Reason", reason, False),
        ],
        thumbnail=user.display_avatar.url,
    )
    await interaction.response.send_message(embed=embed)
    await send_log(interaction.guild, embed)


@bot.tree.command(name="snowremove", description="Take Snow from a member")
@app_commands.guild_only()
@app_commands.default_permissions(administrator=True)
@has_perms(administrator=True)
@app_commands.describe(user="The member to take Snow from", amount="How much Snow to take",
                       reason="Why the Snow is being taken")
async def snowremove(interaction: discord.Interaction, user: discord.Member,
                     amount: app_commands.Range[int, 1, 1000000000],
                     reason: app_commands.Range[str, 1, 400] = "No reason provided"):
    current = get_snow(interaction.guild.id, user.id)
    if current <= 0:
        await fail(interaction, f"{user.mention} has no Snow to remove.")
        return

    taken = min(amount, current)
    old, new = change_snow(interaction.guild.id, user.id, -taken)
    embed = info_embed(
        title="Snow Removed",
        fields=[
            ("User", user.mention, True),
            ("Moderator", interaction.user.mention, True),
            ("Amount", f"{SNOW_EMOJI} {taken:,}", True),
            ("New Balance", f"{SNOW_EMOJI} {new:,}", True),
            ("Reason", reason, False),
        ],
        thumbnail=user.display_avatar.url,
    )
    await interaction.response.send_message(embed=embed)
    await send_log(interaction.guild, embed)

# ---------------------------------------------------------------------------
# Minesweeper: /minesweeper and /mineleaderboard
# Paste this block into main.py, just above the "/setlogs" section.
# It must be BELOW the verification block (it uses Image, ImageDraw and captcha_font).
# ---------------------------------------------------------------------------
db.execute(
    "CREATE TABLE IF NOT EXISTS mine_wins ("
    "id INTEGER PRIMARY KEY AUTOINCREMENT, guild_id INTEGER NOT NULL, user_id INTEGER NOT NULL, "
    "difficulty TEXT NOT NULL, stars INTEGER NOT NULL, seconds INTEGER NOT NULL, "
    "completed_at INTEGER NOT NULL)"
)
db.commit()

# difficulty -> (label, board size, mines, stars)
MINE_LEVELS = {
    "easy": ("Easy", 8, 8, 1),
    "medium": ("Medium", 10, 13, 2),
    "hard": ("Hard", 12, 28, 3),
    "extreme": ("Extreme", 14, 45, 5),
}
MINE_LETTERS = "ABCDEFGHIJKLMN"
MINE_TIMEOUT = 900  # seconds without a move before a game is abandoned
mine_games = {}  # (guild_id, user_id) -> their active MineView


def star_text(stars):
    return "★" * stars + "☆" * (5 - stars)


class MineGame:
    def __init__(self, difficulty):
        self.difficulty = difficulty
        self.label, self.size, self.mine_count, self.stars = MINE_LEVELS[difficulty]
        self.mines = set()  # placed on the first dig, so the first dig is always safe
        self.revealed = set()
        self.flags = set()
        self.exploded = None
        self.started = None

    def neighbours(self, cell):
        x, y = cell
        for dx in (-1, 0, 1):
            for dy in (-1, 0, 1):
                nx, ny = x + dx, y + dy
                if (dx or dy) and 0 <= nx < self.size and 0 <= ny < self.size:
                    yield nx, ny

    def number(self, cell):
        return sum(n in self.mines for n in self.neighbours(cell))

    def dig(self, cell):
        if not self.mines:
            safe = {cell, *self.neighbours(cell)}
            cells = [(x, y) for x in range(self.size) for y in range(self.size) if (x, y) not in safe]
            self.mines = set(random.sample(cells, self.mine_count))
            self.started = time.monotonic()
        if cell in self.mines:
            self.exploded = cell
            return
        stack = [cell]
        while stack:  # opening a 0 also opens everything around it
            current = stack.pop()
            if current in self.revealed:
                continue
            self.revealed.add(current)
            self.flags.discard(current)
            if self.number(current) == 0:
                stack.extend(self.neighbours(current))

    @property
    def won(self):
        return len(self.revealed) == self.size ** 2 - self.mine_count


def draw_board(game, column=None, row=None, over=False):
    cell, margin = 44, 34
    side = margin + game.size * cell + 4
    image = Image.new("RGB", (side, side), (49, 36, 40))
    draw = ImageDraw.Draw(image)
    font = captcha_font(24)
    small = captcha_font(18)
    number_colours = [(52, 132, 190), (52, 132, 190), (58, 145, 90), (190, 70, 70),
                      (125, 85, 180), (180, 115, 40), (40, 140, 140), (90, 90, 90), (60, 60, 60)]

    for i in range(game.size):
        middle = margin + i * cell + cell // 2
        draw.text((middle, margin // 2), MINE_LETTERS[i], font=small, fill=(220, 220, 220), anchor="mm")
        draw.text((margin // 2, middle), str(i + 1), font=small, fill=(220, 220, 220), anchor="mm")

    for x in range(game.size):
        for y in range(game.size):
            left, top = margin + x * cell, margin + y * cell
            box = [left + 2, top + 2, left + cell - 2, top + cell - 2]
            centre = (left + cell // 2, top + cell // 2)
            pos = (x, y)
            if pos in game.revealed:
                number = game.number(pos)
                if number == 0:  # empty square: a flat, sunken tile with no number
                    draw.rounded_rectangle(box, radius=6, fill=(34, 25, 28), outline=(62, 46, 50), width=2)
                    continue
                draw.rounded_rectangle(box, radius=6, fill=number_colours[number])
                draw.text(centre, str(number), font=font, fill="white", anchor="mm")
                continue
            draw.rounded_rectangle(box, radius=6, fill=(78, 58, 63))
            cx, cy = centre
            if over and pos in game.mines:
                if pos == game.exploded:
                    draw.rounded_rectangle(box, radius=6, fill=(230, 80, 60))
                draw.ellipse([cx - 10, cy - 10, cx + 10, cy + 10], fill=(20, 20, 20))
                for dx, dy in ((15, 0), (0, 15), (11, 11), (11, -11)):
                    draw.line([cx - dx, cy - dy, cx + dx, cy + dy], fill=(20, 20, 20), width=3)
            elif pos in game.flags:
                draw.line([cx - 6, cy - 13, cx - 6, cy + 13], fill="white", width=3)
                draw.polygon([(cx - 5, cy - 13), (cx + 13, cy - 6), (cx - 5, cy + 1)], fill=(255, 81, 81))

    yellow = (255, 215, 80)  # outline the selected column, row and square
    if column is not None:
        left = margin + column * cell
        draw.rectangle([left, margin, left + cell, side - 4], outline=yellow, width=1)
    if row is not None:
        top = margin + row * cell
        draw.rectangle([margin, top, side - 4, top + cell], outline=yellow, width=1)
    if column is not None and row is not None:
        left, top = margin + column * cell, margin + row * cell
        draw.rectangle([left, top, left + cell, top + cell], outline=yellow, width=4)

    buffer = io.BytesIO()
    image.save(buffer, "PNG")
    buffer.seek(0)
    return discord.File(buffer, filename="minesweeper.png")


def mine_embed(view, note=None):
    game = view.game
    header = (f"**# {game.size} × {game.size}  |  💣 {game.mine_count}  |  {star_text(game.stars)}**\n"
              f"{view.player.mention} · {game.label} · 🚩 {len(game.flags)}")
    embed = info_embed(title="Minesweeper",
                       description=f"{header}\n{note}" if note else header)
    embed.set_image(url="attachment://minesweeper.png")
    return embed


class MineSelect(discord.ui.Select):
    def __init__(self, axis, size, row):
        values = MINE_LETTERS[:size] if axis == "column" else [str(i + 1) for i in range(size)]
        super().__init__(
            placeholder=f"Choose a {axis}...", row=row,
            options=[discord.SelectOption(label=f"{axis.title()} {v}", value=str(i))
                     for i, v in enumerate(values)],
        )
        self.axis = axis

    async def callback(self, interaction: discord.Interaction):
        value = int(self.values[0])
        setattr(self.view, self.axis, value)
        for option in self.options:  # keep the choice showing after the edit
            option.default = option.value == str(value)
        await self.view.update(interaction)


class MineView(discord.ui.View):
    def __init__(self, player, guild_id, difficulty):
        super().__init__(timeout=MINE_TIMEOUT)
        self.player = player
        self.key = (guild_id, player.id)
        self.game = MineGame(difficulty)
        self.column = None
        self.row = None
        self.message = None
        self.lock = asyncio.Lock()
        self.add_item(MineSelect("column", self.game.size, 0))
        self.add_item(MineSelect("row", self.game.size, 1))

    async def interaction_check(self, interaction: discord.Interaction):
        if interaction.user.id != self.player.id:
            await fail(interaction, "This isn't your game. Start your own with /minesweeper.")
            return False
        return True

    def close(self):
        self.stop()
        if mine_games.get(self.key) is self:
            del mine_games[self.key]

    async def update(self, interaction, note=None, over=False):
        await interaction.response.defer()
        async with self.lock:
            over = over or self.is_finished()
            await interaction.edit_original_response(
                embed=mine_embed(self, note),
                attachments=[draw_board(self.game, None if over else self.column,
                                        None if over else self.row, over)],
                view=None if over else self,
            )

    async def chosen_cell(self, interaction):
        if self.is_finished():
            await fail(interaction, "This game is over.")
        elif self.column is None or self.row is None:
            await fail(interaction, "Pick a column and a row first.")
        else:
            return self.column, self.row
        return None

    @discord.ui.button(label="Dig", emoji="⛏️", style=discord.ButtonStyle.success, row=2)
    async def dig_button(self, interaction: discord.Interaction, button: discord.ui.Button):
        cell = await self.chosen_cell(interaction)
        if cell is None:
            return
        game = self.game
        if cell in game.flags:
            await fail(interaction, "That square is flagged. Press Flag to remove the flag first.")
            return
        if cell in game.revealed:
            await fail(interaction, "You've already dug that square.")
            return

        game.dig(cell)
        if game.exploded:
            self.close()
            await self.update(interaction, "💥 **You hit a mine!** Better luck next time.", over=True)
        elif game.won:
            self.close()  # closed before saving, so a win can only be counted once
            seconds = int(time.monotonic() - game.started)
            db.execute(
                "INSERT INTO mine_wins (guild_id, user_id, difficulty, stars, seconds, completed_at) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                (self.key[0], self.player.id, game.difficulty, game.stars, seconds, int(time.time())),
            )
            db.commit()
            await self.update(
                interaction,
                f"🎉 **Board cleared in {seconds}s!** You earned **{game.stars} "
                f"star{'s' if game.stars != 1 else ''}**.",
                over=True,
            )
        else:
            await self.update(interaction)

    @discord.ui.button(label="Flag", emoji="🚩", style=discord.ButtonStyle.primary, row=2)
    async def flag_button(self, interaction: discord.Interaction, button: discord.ui.Button):
        cell = await self.chosen_cell(interaction)
        if cell is None:
            return
        if cell in self.game.revealed:
            await fail(interaction, "You can't flag a square you've dug.")
            return
        self.game.flags ^= {cell}
        await self.update(interaction)

    @discord.ui.button(label="Give Up", style=discord.ButtonStyle.danger, row=2)
    async def quit_button(self, interaction: discord.Interaction, button: discord.ui.Button):
        self.close()
        await self.update(interaction, "You gave up.", over=True)

    async def on_timeout(self):
        self.close()
        if self.message is not None:
            try:
                await self.message.edit(embed=mine_embed(self, "⌛ Game timed out."),
                                        attachments=[draw_board(self.game, over=True)], view=None)
            except discord.HTTPException:
                pass


@bot.tree.command(name="minesweeper", description="Play a game of minesweeper")
@app_commands.guild_only()
@app_commands.describe(difficulty="Harder boards are worth more stars")
@app_commands.choices(difficulty=[
    app_commands.Choice(name=f"{label} ({size}x{size}, {stars} star{'s' if stars != 1 else ''})", value=key)
    for key, (label, size, _, stars) in MINE_LEVELS.items()
])
async def minesweeper(interaction: discord.Interaction, difficulty: app_commands.Choice[str]):
    key = (interaction.guild.id, interaction.user.id)
    if key in mine_games:
        await fail(interaction, "You already have a game running. Finish it or press **Give Up**.")
        return
    view = MineView(interaction.user, interaction.guild.id, difficulty.value)
    mine_games[key] = view
    try:
        await interaction.response.send_message(
            embed=mine_embed(view), file=draw_board(view.game), view=view
        )
        sent = await interaction.original_response()
        # a normal message object can still be edited after the 15 minute command token expires
        view.message = interaction.channel.get_partial_message(sent.id)
    except discord.HTTPException:
        view.close()
        raise


# --- Leaderboard -------------------------------------------------------------
def week_start():
    """Unix time of the most recent Monday 00:00 UTC."""
    now = datetime.now(timezone.utc)
    monday = (now - timedelta(days=now.weekday())).replace(hour=0, minute=0, second=0, microsecond=0)
    return int(monday.timestamp())


def mine_leaderboard_embed(guild, weekly):
    rows = db.execute(
        "SELECT user_id, SUM(stars) AS total, COUNT(*) AS wins FROM mine_wins "
        "WHERE guild_id = ? AND completed_at >= ? GROUP BY user_id "
        "ORDER BY total DESC, wins DESC, user_id ASC",
        (guild.id, week_start() if weekly else 0),
    ).fetchall()
    rows = [r for r in rows if guild.get_member(r[0]) is not None]
    medals = {1: "🥇", 2: "🥈", 3: "🥉"}
    lines = [
        f"{medals.get(place, f'**{place}.**')} <@{uid}> · ⭐ {total:,} · {wins:,} board{'s' if wins != 1 else ''}"
        for place, (uid, total, wins) in enumerate(rows[:10], 1)
    ]
    description = "\n".join(lines) or "Nobody has cleared a board yet."
    if weekly:
        description += f"\n\nResets <t:{week_start() + 7 * 86400}:R>"
    return info_embed(
        title=f"Minesweeper {'Weekly' if weekly else 'All Time'} Leaderboard",
        description=description,
        thumbnail=guild.icon.url if guild.icon else None,
    )


class MineBoardView(discord.ui.View):
    def __init__(self, command_interaction):
        super().__init__(timeout=600)
        self.command_interaction = command_interaction
        self.weekly = False

    @discord.ui.button(label="Show Weekly", style=discord.ButtonStyle.primary)
    async def switch_button(self, interaction: discord.Interaction, button: discord.ui.Button):
        if interaction.user.id != self.command_interaction.user.id:
            await fail(interaction, "Run /mineleaderboard yourself to use the buttons.")
            return
        self.weekly = not self.weekly
        button.label = "Show All Time" if self.weekly else "Show Weekly"
        await interaction.response.edit_message(
            embed=mine_leaderboard_embed(interaction.guild, self.weekly), view=self
        )

    async def on_timeout(self):
        for item in self.children:
            item.disabled = True
        try:
            await self.command_interaction.edit_original_response(view=self)
        except discord.HTTPException:
            pass


@bot.tree.command(name="mineleaderboard", description="Show the top minesweeper players")
@app_commands.guild_only()
async def mineleaderboard(interaction: discord.Interaction):
    await interaction.response.send_message(
        embed=mine_leaderboard_embed(interaction.guild, False), view=MineBoardView(interaction)
    )

# ---------------------------------------------------------------------------
# /devping and /eventping
# Paste this block into main.py, just above the "/setlogs" section.
# It must be BELOW the events block (it uses get_event_settings and set_event_setting).
# ---------------------------------------------------------------------------
db.execute(
    "CREATE TABLE IF NOT EXISTS ping_settings ("
    "guild_id INTEGER NOT NULL, name TEXT NOT NULL, role_id INTEGER NOT NULL, "
    "PRIMARY KEY (guild_id, name))"
)
db.commit()


def get_ping_setting(guild_id, name):
    row = db.execute(
        "SELECT role_id FROM ping_settings WHERE guild_id = ? AND name = ?", (guild_id, name)
    ).fetchone()
    return row[0] if row else None


def set_ping_setting(guild_id, name, role_id):
    db.execute(
        "INSERT INTO ping_settings (guild_id, name, role_id) VALUES (?, ?, ?) "
        "ON CONFLICT(guild_id, name) DO UPDATE SET role_id = excluded.role_id",
        (guild_id, name, role_id),
    )
    db.commit()


async def send_ping(interaction, label, ping_role_id, perm_name, message):
    guild, member = interaction.guild, interaction.user
    perm_role_id = get_ping_setting(guild.id, perm_name)
    allowed = (
        member.id in TRUSTED_USER_IDS
        or member.guild_permissions.administrator
        or any(role.id == perm_role_id for role in member.roles)
    )
    if not allowed:
        await fail(interaction, "You don't have permission to use this command.")
        return

    role = guild.get_role(ping_role_id) if ping_role_id else None
    if role is None:
        await fail(interaction, f"No {label.lower()} ping role is set. An administrator needs to set one.")
        return

    channel = interaction.channel
    if not role.mentionable and not channel.permissions_for(guild.me).mention_everyone:
        await fail(interaction, f"I can't ping {role.mention} here. Make the role mentionable, or give me "
                                "the **Mention @everyone, @here, and All Roles** permission.")
        return

    embed = info_embed(
        title=f"{label} Ping",
        description=message,
        fields=[("Sent By", member.mention, True)],
    )
    await interaction.response.defer(ephemeral=True)
    try:
        await channel.send(
            content=role.mention, embed=embed,
            allowed_mentions=discord.AllowedMentions(everyone=False, users=False, roles=[role]),
        )
    except discord.HTTPException:
        await fail(interaction, "I couldn't send the ping. Check my permissions in this channel.")
        return
    await interaction.followup.send(embed=make_embed("Ping sent."), ephemeral=True)
    await send_log(guild, log_embed(
        f"{label} Ping Sent", user=member,
        description=f"{member.mention} pinged {role.mention} in {channel.mention}",
    ))


async def confirm_ping_setting(interaction, title, description):
    embed = info_embed(title=title, description=description,
                       fields=[("Set By", interaction.user.mention, True)])
    await interaction.response.send_message(embed=embed)
    await send_log(interaction.guild, embed)


# --- Sending pings -----------------------------------------------------------
@bot.tree.command(name="devping", description="Ping the dev ping role")
@app_commands.guild_only()
@app_commands.describe(message="Optional message to send with the ping")
async def devping(interaction: discord.Interaction,
                  message: Optional[app_commands.Range[str, 1, 1000]] = None):
    await send_ping(interaction, "Dev", get_ping_setting(interaction.guild.id, "dev_ping"),
                    "dev_perm", message)


@bot.tree.command(name="eventping", description="Ping the event ping role")
@app_commands.guild_only()
@app_commands.describe(message="Optional message to send with the ping")
async def eventping(interaction: discord.Interaction,
                    message: Optional[app_commands.Range[str, 1, 1000]] = None):
    await send_ping(interaction, "Event", get_event_settings(interaction.guild.id)[1],
                    "event_perm", message)


# --- Admin setup -------------------------------------------------------------
@bot.tree.command(name="devpingrole", description="Set the role that /devping pings")
@app_commands.guild_only()
@app_commands.default_permissions(administrator=True)
@has_perms(administrator=True)
@app_commands.describe(role="The role to ping")
async def devpingrole(interaction: discord.Interaction, role: discord.Role):
    if role.is_default():
        await fail(interaction, "@everyone can't be a ping role.")
        return
    set_ping_setting(interaction.guild.id, "dev_ping", role.id)
    await confirm_ping_setting(interaction, "Dev Ping Role Set", f"/devping will now ping {role.mention}.")


@bot.tree.command(name="eventpingrole", description="Set the role that /eventping and event starts ping")
@app_commands.guild_only()
@app_commands.default_permissions(administrator=True)
@has_perms(administrator=True)
@app_commands.describe(role="The role to ping")
async def eventpingrole(interaction: discord.Interaction, role: discord.Role):
    if role.is_default():
        await fail(interaction, "@everyone can't be a ping role.")
        return
    set_event_setting(interaction.guild.id, "ping_role_id", role.id)
    await confirm_ping_setting(interaction, "Event Ping Role Set",
                               f"/eventping and event starts will now ping {role.mention}.")


@bot.tree.command(name="devpingperm", description="Set which role can use /devping")
@app_commands.guild_only()
@app_commands.default_permissions(administrator=True)
@has_perms(administrator=True)
@app_commands.describe(role="The role that can use /devping")
async def devpingperm(interaction: discord.Interaction, role: discord.Role):
    if role.is_default():
        await fail(interaction, "@everyone can't be given ping access.")
        return
    set_ping_setting(interaction.guild.id, "dev_perm", role.id)
    await confirm_ping_setting(interaction, "Dev Ping Access Set",
                               f"Members with {role.mention} can now use /devping.")


@bot.tree.command(name="eventpingperm", description="Set which role can use /eventping")
@app_commands.guild_only()
@app_commands.default_permissions(administrator=True)
@has_perms(administrator=True)
@app_commands.describe(role="The role that can use /eventping")
async def eventpingperm(interaction: discord.Interaction, role: discord.Role):
    if role.is_default():
        await fail(interaction, "@everyone can't be given ping access.")
        return
    set_ping_setting(interaction.guild.id, "event_perm", role.id)
    await confirm_ping_setting(interaction, "Event Ping Access Set",
                               f"Members with {role.mention} can now use /eventping.")

# ---------------------------------------------------------------------------
# Push Your Luck: /luckgame, /multiplayerluckgame and /luckleaderboard
# Paste this block into main.py, just above the "/setlogs" section.
# It must be BELOW the minesweeper block (it uses Image, ImageDraw, captcha_font and week_start).
# ---------------------------------------------------------------------------
import math

db.execute(
    "CREATE TABLE IF NOT EXISTS luck_scores ("
    "id INTEGER PRIMARY KEY AUTOINCREMENT, guild_id INTEGER NOT NULL, user_id INTEGER NOT NULL, "
    "points INTEGER NOT NULL, won INTEGER NOT NULL, completed_at INTEGER NOT NULL)"
)
db.commit()

LUCK_SEATS = 8
LUCK_CHOICE_SECONDS = 30
LUCK_BONUS = 15
# name: (banks once unbanked points reach this, banks if best odds are below this, style)
LUCK_BOTS = {
    "Risky Jim": (55, 0.50, "high"),
    "Careful Carol": (15, 0.75, "smart"),
    "Banker Bob": (22, 0.65, "smart"),
    "Lucky Lucy": (35, 0.55, "random"),
    "All-In Al": (999, 0.0, "high"),
    "Nervous Nina": (8, 0.80, "smart"),
    "Maths Max": (40, 0.62, "smart"),
}
luck_busy = set()   # (guild_id, user_id) of everyone in a lobby or game
luck_tasks = set()  # keeps running games from being garbage collected


class LuckPlayer:
    def __init__(self, name, user_id=None):
        self.name = name
        self.user_id = user_id  # None for AI players
        self.display = name
        self.bank = 0
        self.points = 0
        self.status = "in"  # in / banked / bust

    @property
    def label(self):
        return f"<@{self.user_id}>" if self.user_id else f"🤖 {self.name}"

    def cash_in(self, bonus=0):
        self.bank += self.points + bonus
        self.points = 0
        self.status = "banked"


def luck_bot_choice(player, current, remaining):
    target, nerve, style = LUCK_BOTS[player.name]
    high = sum(n > current for n in remaining) / len(remaining)
    best = max(high, 1 - high)
    if player.points and best < 1 and (player.points >= target or best < nerve):
        return "bank"
    if style == "random" and random.random() < 0.3:
        return random.choice(("higher", "lower"))
    if style == "high" and high >= 0.4:  # goes for the bigger numbers
        return "higher"
    return "higher" if high >= 0.5 else "lower"


LUCK_ORDER = [1, 9, 4, 11, 6, 8, 2, 13, 5, 10, 3, 7, 12]  # places on the wheel
LUCK_STEP = 360 / 13


def luck_angle(number):
    """Clockwise turn that puts `number` under the pointer."""
    return 270 - (LUCK_ORDER.index(number) + 0.5) * LUCK_STEP


def luck_wheel(remaining):
    """The wheel. Numbers already used stay in place but are greyed out."""
    image = Image.new("RGBA", (440, 440), (0, 0, 0, 0))
    draw = ImageDraw.Draw(image)
    for i, number in enumerate(LUCK_ORDER):
        live = number in remaining
        fill = ((240, 185, 45) if i < 8 else (140, 90, 220)) if live else (55, 55, 75)
        draw.pieslice([4, 4, 436, 436], i * LUCK_STEP, (i + 1) * LUCK_STEP,
                      fill=fill, outline="white", width=3)
        angle = math.radians((i + 0.5) * LUCK_STEP)
        spot = (220 + 165 * math.cos(angle), 220 + 165 * math.sin(angle))
        draw.text(spot, str(number), font=captcha_font(34), anchor="mm",
                  fill="white" if live else (115, 115, 135))
    return image


def luck_panel(players):
    """Background with the player cards down the left."""
    image = Image.new("RGB", (800, 480), (20, 22, 55))
    draw = ImageDraw.Draw(image)
    for i, p in enumerate(players):
        top = 8 + i * 59
        fill = (24, 120, 100) if p.user_id else (45, 50, 120)
        draw.rounded_rectangle([10, top, 310, top + 52], radius=9, fill=fill)
        draw.text((22, top + 15), p.display[:18], font=captcha_font(20), fill="white", anchor="lm")
        state, colour = {
            "banked": ("BANKED", (130, 235, 150)),
            "bust": ("BUST", (255, 120, 120)),
            "in": (f"at risk: {p.points}", (255, 215, 80)),
        }[p.status]
        draw.text((22, top + 39), state, font=captcha_font(16), fill=colour, anchor="lm")
        draw.text((298, top + 26), str(p.bank), font=captcha_font(30), fill="white", anchor="rm")
    return image


def luck_board(panel, wheel, angle, centre):
    image = panel.copy()
    turned = wheel.rotate(-angle, resample=Image.BICUBIC)
    image.paste(turned, (340, 25), turned)
    draw = ImageDraw.Draw(image)
    draw.polygon([(540, 6), (580, 6), (560, 54)], fill=(80, 215, 255), outline="white")
    draw.ellipse([492, 177, 628, 313], fill=(45, 170, 80), outline="white", width=6)
    draw.text((560, 245), centre, font=captcha_font(60), fill="white", anchor="mm")
    return image


def luck_still(players, remaining, current):
    buffer = io.BytesIO()
    board = luck_board(luck_panel(players), luck_wheel(remaining), luck_angle(current), str(current))
    board.save(buffer, "PNG")
    buffer.seek(0)
    return discord.File(buffer, filename="wheel.png")


def luck_spin(players, remaining, current, result):
    """A GIF of the wheel spinning from `current` and stopping on `result`."""
    panel, wheel = luck_panel(players), luck_wheel(remaining)
    start = luck_angle(current)
    travel = 1080 + (luck_angle(result) - start) % 360
    frames = []
    for k in range(25):
        eased = 1 - (1 - k / 24) ** 3
        frames.append(luck_board(panel, wheel, start + travel * eased,
                                 str(result) if k == 24 else "?"))
    buffer = io.BytesIO()
    # no "loop" setting, so it plays once and stops on the result
    frames[0].save(buffer, "GIF", save_all=True, append_images=frames[1:],
                   duration=[90] * 24 + [5000])
    buffer.seek(0)
    return discord.File(buffer, filename="wheel.gif")


class LuckChoiceView(discord.ui.View):
    def __init__(self, game):
        super().__init__(timeout=None)
        self.game = game
        self.choices = {}
        self.done = asyncio.Event()
        self.prompt = ""

    async def choose(self, interaction, choice):
        player = next((p for p in self.game.players if p.user_id == interaction.user.id), None)
        if player is None:
            await fail(interaction, "You're not in this game.")
            return
        if self.done.is_set() or player.status != "in":
            await fail(interaction, "You can't choose right now. Wait for the next round.")
            return
        self.choices[player.user_id] = choice
        waiting = [p.label for p in self.game.humans_in() if p.user_id not in self.choices]
        if waiting:  # show who still needs to pick
            await interaction.response.edit_message(
                embed=self.game.embed(f"{self.prompt}\nWaiting for {', '.join(waiting)}", "wheel.png")
            )
        else:
            self.done.set()
            await interaction.response.defer()

    @discord.ui.button(label="Bank", emoji="🏦", style=discord.ButtonStyle.success)
    async def bank(self, interaction: discord.Interaction, button: discord.ui.Button):
        await self.choose(interaction, "bank")

    @discord.ui.button(label="Lower", emoji="⬇️", style=discord.ButtonStyle.primary)
    async def lower(self, interaction: discord.Interaction, button: discord.ui.Button):
        await self.choose(interaction, "lower")

    @discord.ui.button(label="Higher", emoji="⬆️", style=discord.ButtonStyle.primary)
    async def higher(self, interaction: discord.Interaction, button: discord.ui.Button):
        await self.choose(interaction, "higher")

    @discord.ui.button(label="End Game", style=discord.ButtonStyle.danger)
    async def end(self, interaction: discord.Interaction, button: discord.ui.Button):
        if interaction.user.id != self.game.host_id:
            await fail(interaction, "Only the host can end the game.")
            return
        self.game.cancelled = True
        self.done.set()
        await interaction.response.defer()


class LuckGame:
    def __init__(self, guild_id, host_id, players, rounds):
        self.guild_id = guild_id
        self.host_id = host_id
        self.players = players
        self.rounds = rounds
        self.round = 1
        self.cancelled = False
        self.message = None

    def humans_in(self):
        return [p for p in self.players if p.user_id and p.status == "in"]

    def embed(self, note, filename=None, title=None):
        embed = info_embed(
            title=title or f"Push Your Luck | Round {self.round} of {self.rounds}",
            description=note,
        )
        if filename:
            embed.set_image(url=f"attachment://{filename}")
        return embed

    async def show(self, note, file=None, view=None, title=None):
        if file is None:
            file = await asyncio.to_thread(luck_still, self.players, self.remaining, self.current)
        await self.message.edit(
            content=None, embed=self.embed(note, file.filename, title),
            attachments=[file], view=view,
        )

    async def play_round(self):
        for p in self.players:
            p.points, p.status = 0, "in"
        remaining = list(range(1, 14))
        current = random.choice(remaining)
        remaining.remove(current)
        self.remaining, self.current = remaining, current
        note = f"New round! The wheel starts on **{current}**."

        while remaining and any(p.status == "in" for p in self.players):
            # AI players decide before seeing what the humans do
            choices = {
                p.name: luck_bot_choice(p, current, remaining)
                for p in self.players if not p.user_id and p.status == "in"
            }
            humans = self.humans_in()
            if humans:
                view = LuckChoiceView(self)
                view.prompt = (f"{note}\n**Higher or lower than {current}?** "
                               f"Auto-bank <t:{int(time.time()) + LUCK_CHOICE_SECONDS}:R>.")
                await self.show(view.prompt, view=view)
                try:
                    await asyncio.wait_for(view.done.wait(), LUCK_CHOICE_SECONDS)
                except asyncio.TimeoutError:
                    pass
                view.done.set()  # no late choices
                view.stop()
                if self.cancelled:
                    return
                for p in humans:
                    choices[p.name] = view.choices.get(p.user_id, "bank")

            active = [p for p in self.players if p.status == "in"]
            for p in active:
                if choices[p.name] == "bank":
                    p.cash_in()
            active = [p for p in active if p.status == "in"]
            if not active:
                break

            result = random.choice(remaining)
            spin = await asyncio.to_thread(luck_spin, self.players, remaining, current, result)
            await self.show("🎡 Spinning...", spin)
            await asyncio.sleep(3.5)

            went = "higher" if result > current else "lower"
            for p in active:
                if choices[p.name] == went:
                    p.points += result
                else:
                    p.points, p.status = 0, "bust"
            remaining.remove(result)
            current = self.current = result
            note = f"It landed on **{result}**, which is **{went}**."

        if not remaining:
            survivors = [p for p in self.players if p.status == "in"]
            for p in survivors:
                p.cash_in(LUCK_BONUS)
            if survivors:
                note += (f"\n🌟 {', '.join(p.label for p in survivors)} cleared the wheel "
                         f"and got **+{LUCK_BONUS}**!")
        await self.show(f"{note}\n**Round {self.round} over.**")
        await asyncio.sleep(5)

    async def run(self):
        try:
            for self.round in range(1, self.rounds + 1):
                await self.play_round()
                if self.cancelled:
                    await self.show("The host ended the game. No points were saved.",
                                    title="Game Ended")
                    return

            top = max(p.bank for p in self.players)
            winners = [p for p in self.players if p.bank == top]
            now = int(time.time())
            for p in self.players:
                if p.user_id:
                    db.execute(
                        "INSERT INTO luck_scores (guild_id, user_id, points, won, completed_at) "
                        "VALUES (?, ?, ?, ?, ?)",
                        (self.guild_id, p.user_id, p.bank, int(p.bank == top), now),
                    )
            db.commit()
            for p in self.players:
                p.points, p.status = 0, "banked"
            await self.show(
                f"🏆 {', '.join(p.label for p in winners)} won with **{top}** points!",
                title="Push Your Luck | Final Results",
            )
        except discord.HTTPException as error:
            print(f"Luck game stopped: {error!r}")
        finally:
            for p in self.players:
                luck_busy.discard((self.guild_id, p.user_id))


def start_luck_game(guild_id, host_id, humans, rounds, message):
    players = [LuckPlayer(user.display_name, user.id) for user in humans]
    # a key that can't clash with a member who is named like an AI
    for p in players:
        p.name = f"user-{p.user_id}"
    bots = list(LUCK_BOTS)[: LUCK_SEATS - len(players)]
    players += [LuckPlayer(name) for name in bots]
    game = LuckGame(guild_id, host_id, players, rounds)
    game.message = message
    task = asyncio.create_task(game.run())
    luck_tasks.add(task)
    task.add_done_callback(luck_tasks.discard)


class LuckLobbyView(discord.ui.View):
    def __init__(self, host, guild_id, rounds):
        super().__init__(timeout=600)
        self.host = host
        self.guild_id = guild_id
        self.rounds = rounds
        self.members = {host.id: host}
        self.message = None
        self.closed = False

    def embed(self):
        names = "\n".join(f"<@{uid}>{' 👑' if uid == self.host.id else ''}" for uid in self.members)
        return info_embed(
            title="Push Your Luck | Lobby",
            description=f"**Rounds:** {self.rounds}\n"
                        f"**Players ({len(self.members)}/{LUCK_SEATS}):**\n{names}\n\n"
                        "The host needs 2 or more players to start. AIs fill the empty spots.",
        )

    def release(self):
        self.closed = True
        self.stop()
        for uid in self.members:
            luck_busy.discard((self.guild_id, uid))

    async def interaction_check(self, interaction: discord.Interaction):
        if self.closed:
            await fail(interaction, "This lobby is closed.")
            return False
        return True

    @discord.ui.button(label="Join", style=discord.ButtonStyle.success)
    async def join(self, interaction: discord.Interaction, button: discord.ui.Button):
        key = (self.guild_id, interaction.user.id)
        if interaction.user.id in self.members:
            await fail(interaction, "You've already joined.")
        elif key in luck_busy:
            await fail(interaction, "You're already in another luck game.")
        elif len(self.members) >= LUCK_SEATS:
            await fail(interaction, "This game is full.")
        else:
            luck_busy.add(key)
            self.members[interaction.user.id] = interaction.user
            await interaction.response.edit_message(embed=self.embed())

    @discord.ui.button(label="Leave", style=discord.ButtonStyle.secondary)
    async def leave(self, interaction: discord.Interaction, button: discord.ui.Button):
        if interaction.user.id == self.host.id:
            await fail(interaction, "You're the host. Use Cancel Game instead.")
        elif interaction.user.id not in self.members:
            await fail(interaction, "You're not in this game.")
        else:
            del self.members[interaction.user.id]
            luck_busy.discard((self.guild_id, interaction.user.id))
            await interaction.response.edit_message(embed=self.embed())

    @discord.ui.button(label="Start", style=discord.ButtonStyle.primary)
    async def start(self, interaction: discord.Interaction, button: discord.ui.Button):
        if interaction.user.id != self.host.id:
            await fail(interaction, "Only the host can start the game.")
        elif len(self.members) < 2:
            await fail(interaction, "You need at least 2 players to start.")
        else:
            self.closed = True  # players stay marked as busy while the game runs
            self.stop()
            await interaction.response.defer()
            start_luck_game(self.guild_id, self.host.id, list(self.members.values()),
                            self.rounds, self.message)

    @discord.ui.button(label="Cancel Game", style=discord.ButtonStyle.danger)
    async def cancel(self, interaction: discord.Interaction, button: discord.ui.Button):
        if interaction.user.id != self.host.id:
            await fail(interaction, "Only the host can cancel the game.")
            return
        self.release()
        await interaction.response.edit_message(
            embed=info_embed(title="Game Cancelled", description="The host cancelled the game."),
            view=None,
        )

    async def on_timeout(self):
        if self.closed:
            return
        self.release()
        try:
            await self.message.edit(
                embed=info_embed(title="Lobby Closed", description="The game wasn't started in time."),
                view=None,
            )
        except discord.HTTPException:
            pass


@bot.tree.command(name="luckgame", description="Play Push Your Luck against 7 AI players")
@app_commands.guild_only()
@app_commands.describe(rounds="How many rounds to play (5-20)")
async def luckgame(interaction: discord.Interaction, rounds: app_commands.Range[int, 5, 20]):
    key = (interaction.guild.id, interaction.user.id)
    if key in luck_busy:
        await fail(interaction, "You're already in a luck game.")
        return
    luck_busy.add(key)
    try:
        await interaction.response.send_message(embed=make_embed("Starting your game..."))
        sent = await interaction.original_response()
    except discord.HTTPException:
        luck_busy.discard(key)
        raise
    # a partial message can still be edited after the 15 minute command token expires
    message = interaction.channel.get_partial_message(sent.id)
    start_luck_game(interaction.guild.id, interaction.user.id, [interaction.user], rounds, message)


@bot.tree.command(name="multiplayerluckgame", description="Host a Push Your Luck game")
@app_commands.guild_only()
@app_commands.describe(rounds="How many rounds to play (5-20)")
async def multiplayerluckgame(interaction: discord.Interaction,
                              rounds: app_commands.Range[int, 5, 20]):
    key = (interaction.guild.id, interaction.user.id)
    if key in luck_busy:
        await fail(interaction, "You're already in a luck game.")
        return
    luck_busy.add(key)
    view = LuckLobbyView(interaction.user, interaction.guild.id, rounds)
    try:
        await interaction.response.send_message(embed=view.embed(), view=view)
        sent = await interaction.original_response()
    except discord.HTTPException:
        view.release()
        raise
    view.message = interaction.channel.get_partial_message(sent.id)


def luck_leaderboard_embed(guild, weekly):
    rows = db.execute(
        "SELECT user_id, SUM(points) AS total, COUNT(*), SUM(won) FROM luck_scores "
        "WHERE guild_id = ? AND completed_at >= ? GROUP BY user_id "
        "ORDER BY total DESC, user_id ASC",
        (guild.id, week_start() if weekly else 0),
    ).fetchall()
    rows = [r for r in rows if guild.get_member(r[0]) is not None]
    medals = {1: "🥇", 2: "🥈", 3: "🥉"}
    lines = [
        f"{medals.get(place, f'**{place}.**')} <@{uid}> · {total:,} points · "
        f"{games:,} game{'s' if games != 1 else ''} · {wins:,} win{'s' if wins != 1 else ''}"
        for place, (uid, total, games, wins) in enumerate(rows[:10], 1)
    ]
    description = "\n".join(lines) or "Nobody has finished a game yet."
    if weekly:
        description += f"\n\nResets <t:{week_start() + 7 * 86400}:R>"
    return info_embed(
        title=f"Push Your Luck {'Weekly' if weekly else 'All Time'} Leaderboard",
        description=description,
        thumbnail=guild.icon.url if guild.icon else None,
    )


class LuckBoardView(discord.ui.View):
    def __init__(self, command_interaction):
        super().__init__(timeout=600)
        self.command_interaction = command_interaction
        self.weekly = False

    @discord.ui.button(label="Show Weekly", style=discord.ButtonStyle.primary)
    async def switch(self, interaction: discord.Interaction, button: discord.ui.Button):
        if interaction.user.id != self.command_interaction.user.id:
            await fail(interaction, "Run /luckleaderboard yourself to use the buttons.")
            return
        self.weekly = not self.weekly
        button.label = "Show All Time" if self.weekly else "Show Weekly"
        await interaction.response.edit_message(
            embed=luck_leaderboard_embed(interaction.guild, self.weekly), view=self
        )

    async def on_timeout(self):
        for item in self.children:
            item.disabled = True
        try:
            await self.command_interaction.edit_original_response(view=self)
        except discord.HTTPException:
            pass


@bot.tree.command(name="luckleaderboard", description="Show the top Push Your Luck players")
@app_commands.guild_only()
async def luckleaderboard(interaction: discord.Interaction):
    await interaction.response.send_message(
        embed=luck_leaderboard_embed(interaction.guild, False), view=LuckBoardView(interaction)
    )

# ---------------------------------------------------------------------------
# Badges
# ---------------------------------------------------------------------------
import badges

badges.setup(
    bot, db,
    info_embed=info_embed, fail=fail, send_log=send_log,
    has_perms=has_perms,
)

print("Badges loaded from", __file__)

import funds
import idcard

funds.setup(bot, db, info_embed=info_embed, fail=fail, send_log=send_log, has_perms=has_perms)
idcard.setup(
    bot, db,
    info_embed=info_embed, fail=fail, send_log=send_log, has_perms=has_perms,
    get_xp=get_xp, level_from_xp=level_from_xp, ranked_members=ranked_members,
)

# ---------------------------------------------------------------------------
# /setlogs (administrators only)
# ---------------------------------------------------------------------------
@bot.tree.command(name="setlogs", description="Set the channel where the bot logs server activity")
@app_commands.guild_only()
@app_commands.default_permissions(administrator=True)
@has_perms(administrator=True)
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
    files = []
    others = []
    image_name = None
    for attachment in message.attachments:
        is_image = (attachment.content_type or "").startswith("image/")
        if is_image and attachment.size <= 8_000_000 and len(files) < 9:
            try:
                data = await attachment.read()
            except discord.HTTPException:
                others.append(attachment.filename)
                continue
            extension = os.path.splitext(attachment.filename)[1] or ".png"
            name = f"deleted-{attachment.id}{extension}"
            files.append(discord.File(io.BytesIO(data), filename=name))
            if image_name is None:
                image_name = name
        else:
            others.append(attachment.filename)
    if others:
        fields.append(("Attachments", "\n".join(others), False))
    embed = log_embed(
        "Message Deleted",
        user=message.author,
        description=f"**Message sent by {message.author.mention} deleted in {message.channel.mention}**\n"
                    f"{clip(message.content, 1800) or '*No text content*'}",
        fields=fields,
        footer=f"User ID: {message.author.id} • Message ID: {message.id}",
    )
    if image_name:
        embed.set_image(url=f"attachment://{image_name}")
    await send_log(message.guild, embed, files=files)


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
    if not logging_on(guild) or channel.name in ticket_pending_names:   # changed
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
    if not logging_on(guild) or is_ticket_channel(channel.id):          # changed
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