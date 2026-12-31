"""/fundsbalance, /fundsleaderboard, /fundsadd and /fundsremove."""
from typing import Optional

import discord
from discord import app_commands

EMOJI = "<:Funds:1586490594245476452>"
_db = None


def get_funds(guild_id, user_id):
    row = _db.execute("SELECT balance FROM funds WHERE guild_id = ? AND user_id = ?",
                      (guild_id, user_id)).fetchone()
    return row[0] if row else 0


def change_funds(guild_id, user_id, delta):
    new = max(0, get_funds(guild_id, user_id) + delta)
    _db.execute("INSERT INTO funds (guild_id, user_id, balance) VALUES (?, ?, ?) "
                "ON CONFLICT(guild_id, user_id) DO UPDATE SET balance = excluded.balance",
                (guild_id, user_id, new))
    _db.commit()
    return new


def ranked_funds(guild):
    rows = _db.execute("SELECT user_id, balance FROM funds WHERE guild_id = ? AND balance > 0 "
                       "ORDER BY balance DESC, user_id ASC", (guild.id,)).fetchall()
    return [(uid, bal) for uid, bal in rows if guild.get_member(uid) is not None]


def setup(bot, db, *, info_embed, fail, send_log, has_perms):
    global _db
    _db = db
    db.execute("CREATE TABLE IF NOT EXISTS funds ("
               "guild_id INTEGER NOT NULL, user_id INTEGER NOT NULL, "
               "balance INTEGER NOT NULL DEFAULT 0, PRIMARY KEY (guild_id, user_id))")
    db.commit()

    @bot.tree.command(name="fundsbalance", description="Check your Funds, or another member's")
    @app_commands.guild_only()
    @app_commands.describe(user="The member to check (leave empty for yourself)")
    async def fundsbalance(interaction: discord.Interaction, user: Optional[discord.Member] = None):
        member = user or interaction.user
        board = ranked_funds(interaction.guild)
        place = next((i for i, (uid, _) in enumerate(board, 1) if uid == member.id), None)
        await interaction.response.send_message(embed=info_embed(
            title=f"Funds Balance | {member.display_name}",
            description=f"{EMOJI} **{get_funds(interaction.guild.id, member.id):,}**",
            fields=[("Rank", f"#{place} of {len(board)}" if place else "Unranked", True)],
            thumbnail=member.display_avatar.url,
        ))

    @bot.tree.command(name="fundsleaderboard", description="Show the members with the most Funds")
    @app_commands.guild_only()
    @app_commands.describe(page="Which page to show")
    async def fundsleaderboard(interaction: discord.Interaction,
                               page: app_commands.Range[int, 1, 1000] = 1):
        guild = interaction.guild
        board = ranked_funds(guild)
        pages = max(1, -(-len(board) // 10))
        page = min(page, pages)
        start = (page - 1) * 10
        medals = {1: "🥇", 2: "🥈", 3: "🥉"}
        lines = [f"{medals.get(place, f'**{place}.**')} <@{uid}> · {EMOJI} {bal:,}"
                 for place, (uid, bal) in enumerate(board[start:start + 10], start + 1)]
        embed = info_embed(title=f"Funds Leaderboard | {guild.name}",
                           description="\n".join(lines) or "Nobody has any Funds yet.",
                           thumbnail=guild.icon.url if guild.icon else None)
        embed.set_footer(text=f"Page {page} of {pages} · Sent via {bot.user.name}")
        await interaction.response.send_message(embed=embed)

    async def change(interaction, user, amount, reason, adding):
        if user.bot:
            await fail(interaction, "Bots can't hold Funds.")
            return
        if not adding:
            amount = min(amount, get_funds(interaction.guild.id, user.id))
            if amount <= 0:
                await fail(interaction, f"{user.mention} has no Funds to remove.")
                return
        new = change_funds(interaction.guild.id, user.id, amount if adding else -amount)
        embed = info_embed(
            title="Funds Added" if adding else "Funds Removed",
            fields=[("User", user.mention, True), ("Moderator", interaction.user.mention, True),
                    ("Amount", f"{EMOJI} {amount:,}", True),
                    ("New Balance", f"{EMOJI} {new:,}", True), ("Reason", reason, False)],
            thumbnail=user.display_avatar.url,
        )
        await interaction.response.send_message(embed=embed)
        await send_log(interaction.guild, embed)

    @bot.tree.command(name="fundsadd", description="Give Funds to a member")
    @app_commands.guild_only()
    @app_commands.default_permissions(administrator=True)
    @has_perms(administrator=True)
    async def fundsadd(interaction: discord.Interaction, user: discord.Member,
                       amount: app_commands.Range[int, 1, 1000000000],
                       reason: app_commands.Range[str, 1, 400] = "No reason provided"):
        await change(interaction, user, amount, reason, True)

    @bot.tree.command(name="fundsremove", description="Take Funds from a member")
    @app_commands.guild_only()
    @app_commands.default_permissions(administrator=True)
    @has_perms(administrator=True)
    async def fundsremove(interaction: discord.Interaction, user: discord.Member,
                          amount: app_commands.Range[int, 1, 1000000000],
                          reason: app_commands.Range[str, 1, 400] = "No reason provided"):
        await change(interaction, user, amount, reason, False)