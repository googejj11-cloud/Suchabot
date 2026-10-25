import os
import re
import sqlite3
from datetime import timedelta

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
        created_at TEXT DEFAULT CURRENT_TIMESTAMP
    )
    """
)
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


def count_warnings(guild_id, user_id):
    return db.execute(
        "SELECT COUNT(*) FROM cases WHERE guild_id = ? AND user_id = ? AND action = 'Warn'",
        (guild_id, user_id),
    ).fetchone()[0]


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------
def make_embed(description):
    return discord.Embed(description=description, color=COLOR)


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


TITLE_NAMES = {
    "Warn": "Warning",
    "Timeout": "Timeout",
    "Kick": "Kick",
    "Ban": "Ban",
    "Softban": "Softban",
}


def build_case_embed(guild, member, moderator, action, case, reason,
                     duration=None, public=False, description=None):
    """The embed used for both the DM (public=False) and the channel confirmation."""
    embed = discord.Embed(
        title=f"Official {TITLE_NAMES[action]} Issued | Case #{case}",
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


async def send_dm(member, embed):
    """DM the member. Returns True if it was delivered."""
    try:
        await member.send(embed=embed)
        return True
    except discord.HTTPException:
        return False


async def moderate(interaction, member, action, past, reason,
                   perform=None, duration=None, bot_must_outrank=True):
    """Shared flow: checks -> case -> DM -> action -> confirmation embed."""
    error = check_target(interaction, member, bot_must_outrank)
    if error:
        await interaction.response.send_message(embed=make_embed(error), ephemeral=True)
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
            await interaction.followup.send(
                embed=make_embed(
                    "I couldn't do that. Check that I have the right permissions "
                    "and that my role is above theirs."
                ),
                ephemeral=True,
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

    embed = make_embed(message)
    if interaction.response.is_done():
        await interaction.followup.send(embed=embed, ephemeral=True)
    else:
        await interaction.response.send_message(embed=embed, ephemeral=True)


# ---------------------------------------------------------------------------
# Commands
# ---------------------------------------------------------------------------
@bot.tree.command(name="ping", description="Check the bot's latency")
async def ping(interaction: discord.Interaction):
    await interaction.response.send_message(
        embed=make_embed(f"Pong! {round(bot.latency * 1000)}ms")
    )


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
        await interaction.response.send_message(
            embed=make_embed("Invalid duration. Use something like `10m`, `2h` or `1d` (max `28d`)."),
            ephemeral=True,
        )
        return
    delta, label = parsed

    async def perform(audit_reason):
        await member.timeout(delta, reason=audit_reason)

    await moderate(interaction, member, "Timeout", "timed out", reason,
                   perform=perform, duration=label)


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


if __name__ == "__main__":
    if not TOKEN:
        raise SystemExit("DISCORD_TOKEN is missing.")
    bot.run(TOKEN)