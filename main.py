import os
import re
import sqlite3
from datetime import datetime, timedelta, timezone
from typing import Optional

import discord
from discord import app_commands
from discord.ext import commands
from dotenv import load_dotenv

load_dotenv()

TOKEN = os.getenv("DISCORD_TOKEN")
COLOR = discord.Color(0x00FF7B)  # every embed the bot sends uses this

bot = commands.Bot(command_prefix=commands.when_mentioned, intents=discord.Intents.default())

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
db.commit()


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


# ---------------------------------------------------------------------------
# Events
# ---------------------------------------------------------------------------
@bot.event
async def setup_hook():
    await bot.tree.sync()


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
    try:
        deleted = await channel.purge(
            limit=amount,
            reason=f"Purge by {interaction.user} ({interaction.user.id})",
        )
    except discord.HTTPException:
        await fail(
            interaction,
            "I couldn't delete those messages. Check that I have Manage Messages "
            "and Read Message History in this channel.",
        )
        return

    count = len(deleted)
    await interaction.followup.send(
        embed=make_embed(f"Deleted {count} message{'s' if count != 1 else ''}."),
        ephemeral=True,
    )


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


if __name__ == "__main__":
    if not TOKEN:
        raise SystemExit("DISCORD_TOKEN is missing.")
    bot.run(TOKEN)