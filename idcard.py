"""/idcard, /idcardsetup and /setdepartment."""
import asyncio
import io
import os
import random
from typing import Optional

import discord
from discord import app_commands
from PIL import Image, ImageDraw, ImageFont

import badges
import funds

NAVY, GREEN, PAPER = (19, 25, 41), (47, 255, 136), (247, 248, 252)
LABEL, MUTED, WHITE = (104, 115, 139), (140, 148, 170), (255, 255, 255)


def plain_font(size):
    for file in ("DejaVuSans.ttf", "arial.ttf", "Arial.ttf"):
        try:
            return ImageFont.truetype(file, size)
        except OSError:
            continue
    return ImageFont.load_default(size)


def wrap(draw, text, font, width, max_lines=3):
    lines, line = [], ""
    for char in text:
        if draw.textlength(line + char, font=font) > width:
            cut = line.rfind(" ")
            if cut > 0:
                lines.append(line[:cut])
                line = line[cut + 1:]
            else:
                lines.append(line)
                line = ""
        line += char
    return (lines + [line])[:max_lines]


def render(card, avatar_bytes):
    image = Image.new("RGB", (1280, 808), PAPER)
    d = ImageDraw.Draw(image)

    def text(xy, value, size, fill=NAVY, width=800, anchor="ls"):
        value = str(value)
        d.text(xy, value, font=badges.fitted(d, value, size, width), fill=fill, anchor=anchor)

    # header and footer
    d.rectangle([0, 0, 1280, 150], fill=NAVY)
    d.rectangle([0, 150, 1280, 163], fill=GREEN)
    d.rectangle([0, 704, 1280, 808], fill=NAVY)
    text((48, 100), "TUNA INC", 72, WHITE)
    text((1232, 67), "EMPLOYEE ID", 34, GREEN, anchor="rs")
    text((1232, 111), f"{card['department'].upper()} DIVISION", 24, WHITE, 600, "rs")

    # photo and ID number
    d.rounded_rectangle([42, 196, 379, 611], radius=22, fill=NAVY)
    photo = Image.open(io.BytesIO(avatar_bytes)).convert("RGB")
    photo = photo.resize((401, 401), Image.LANCZOS).crop((40, 0, 361, 399))
    mask = Image.new("L", photo.size, 0)
    ImageDraw.Draw(mask).rounded_rectangle([0, 0, 320, 398], radius=15, fill=255)
    image.paste(photo, (50, 204), mask)
    number = f"TI-{card['number']}"
    text((210, 657), number, 34, anchor="ms")

    # details
    text((420, 215), "NAME", 20, LABEL)
    text((420, 284), card["name"], 64)
    text((420, 331), "DEPARTMENT", 20, LABEL)
    text((420, 374), card["department"], 36, width=400)
    text((850, 331), "JOINED", 20, LABEL)
    text((850, 374), card["joined"], 36)
    for x, label, value in ((420, "LEVEL", card["level"]), (600, "SERVER RANK", card["rank"]),
                            (850, "TOTAL XP", f"{card['xp']:,}"),
                            (1070, "FUNDS", f"{card['funds']:,}")):
        text((x, 423), label, 20, LABEL)
        text((x, 466), value, 36, width=170)
    d.line([420, 496, 1232, 496], fill=(195, 204, 218), width=2)

    text((420, 533), "ABOUT ME", 20, LABEL)
    font = plain_font(25)
    for i, line in enumerate(wrap(d, card["about"], font, 560)):
        d.text((420, 572 + i * 35), line, font=font, fill=NAVY, anchor="ls")

    # primary badge
    key, name = card["badge"]
    with Image.open(os.path.join(badges.IMAGE_DIR, f"{key}.png")) as source:
        badge = source.convert("RGBA").resize((150, 150), Image.LANCZOS)
    image.paste(badge, (1033, 513), badge)
    text((1108, 687), name, 24, width=230, anchor="ms")

    # barcode and footer text
    d.rounded_rectangle([42, 722, 523, 791], radius=8, fill=WHITE)
    rng, x = random.Random(number), 58
    while x < 500:
        bar = rng.choice((3, 3, 6, 9))
        d.rectangle([x, 732, x + bar - 1, 781], fill=NAVY)
        x += bar + rng.choice((3, 4, 6))
    text((1232, 764), "PROPERTY OF TUNA INC  •  IF FOUND, RETURN TO SECURITY", 20, MUTED, 690, "rs")

    buffer = io.BytesIO()
    image.save(buffer, "PNG")
    buffer.seek(0)
    return buffer


def setup(bot, db, *, info_embed, fail, send_log, has_perms,
          get_xp, level_from_xp, ranked_members):
    db.execute("CREATE TABLE IF NOT EXISTS id_cards ("
               "guild_id INTEGER NOT NULL, user_id INTEGER NOT NULL, number INTEGER NOT NULL, "
               "about TEXT, badge TEXT, department TEXT, PRIMARY KEY (guild_id, user_id))")
    db.commit()

    def profile(guild_id, user_id):
        """(number, about, badge, department), creating the card the first time."""
        query = "SELECT number, about, badge, department FROM id_cards WHERE guild_id = ? AND user_id = ?"
        row = db.execute(query, (guild_id, user_id)).fetchone()
        if row:
            return row
        number = random.randint(100000, 999999)
        while db.execute("SELECT 1 FROM id_cards WHERE number = ?", (number,)).fetchone():
            number = random.randint(100000, 999999)
        db.execute("INSERT INTO id_cards (guild_id, user_id, number) VALUES (?, ?, ?)",
                   (guild_id, user_id, number))
        db.commit()
        return number, None, None, None

    def unlocked_badges(member):
        key = (member.guild.id, member.id)
        given = {r[0] for r in db.execute(
            "SELECT badge FROM badges WHERE guild_id = ? AND user_id = ?", key)}
        counts = dict(db.execute(
            "SELECT kind, total FROM attendance WHERE guild_id = ? AND user_id = ?", key))
        return {k: name for k, name, ok, _ in
                badges.badge_states(member.joined_at, given, counts) if ok}

    @bot.tree.command(name="idcard", description="Show your employee ID card")
    @app_commands.guild_only()
    async def idcard(interaction: discord.Interaction):
        await interaction.response.defer()
        member, guild = interaction.user, interaction.guild
        number, about, badge, department = profile(guild.id, member.id)
        xp = get_xp(guild.id, member.id)
        place = next((i for i, (uid, _) in enumerate(ranked_members(guild), 1)
                      if uid == member.id), None)
        owned = unlocked_badges(member)
        if badge not in owned:  # not chosen yet, or since taken away
            badge = "welcome"
        joined = member.joined_at
        card = {
            "number": number, "name": member.display_name,
            "department": department or "Unassigned",
            "joined": f"{joined.day} {joined:%b %Y}" if joined else "Unknown",
            "level": level_from_xp(xp)[0], "rank": f"#{place}" if place else "Unranked",
            "xp": xp, "funds": funds.get_funds(guild.id, member.id),
            "about": about or f"Use /idcardsetup to write your About Me.",
            "badge": (badge, owned[badge]),
        }
        avatar = await member.display_avatar.replace(size=512, static_format="png").read()
        buffer = await asyncio.to_thread(render, card, avatar)
        await interaction.followup.send(file=discord.File(buffer, filename="idcard.png"))

    async def badge_choices(interaction: discord.Interaction, current: str):
        return [app_commands.Choice(name=name, value=key)
                for key, name in unlocked_badges(interaction.user).items()
                if current.lower() in name.lower()][:25]

    @bot.tree.command(name="idcardsetup", description="Edit your ID card")
    @app_commands.guild_only()
    @app_commands.describe(about_me="Up to 100 characters",
                           primary_badge="An unlocked badge to show on your card")
    @app_commands.autocomplete(primary_badge=badge_choices)
    async def idcardsetup(interaction: discord.Interaction,
                          about_me: Optional[app_commands.Range[str, 1, 100]] = None,
                          primary_badge: Optional[str] = None):
        if about_me is None and primary_badge is None:
            await fail(interaction, "Fill in **about_me**, **primary_badge**, or both.")
            return
        owned = unlocked_badges(interaction.user)
        if primary_badge is not None and primary_badge not in owned:
            await fail(interaction, "Pick one of your unlocked badges from the list.")
            return
        key = (interaction.guild.id, interaction.user.id)
        profile(*key)
        if about_me is not None:
            db.execute("UPDATE id_cards SET about = ? WHERE guild_id = ? AND user_id = ?",
                       (" ".join(about_me.split()), *key))
        if primary_badge is not None:
            db.execute("UPDATE id_cards SET badge = ? WHERE guild_id = ? AND user_id = ?",
                       (primary_badge, *key))
        db.commit()
        await interaction.response.send_message(
            embed=info_embed(description="Your ID card has been updated. Use /idcard to see it."),
            ephemeral=True)

    @bot.tree.command(name="setdepartment", description="Set a member's department")
    @app_commands.guild_only()
    @app_commands.default_permissions(administrator=True)
    @has_perms(administrator=True)
    async def setdepartment(interaction: discord.Interaction, user: discord.Member,
                            department: app_commands.Range[str, 1, 30]):
        await interaction.response.defer()
        department = " ".join(department.split()) or "Unassigned"
        profile(interaction.guild.id, user.id)
        db.execute("UPDATE id_cards SET department = ? WHERE guild_id = ? AND user_id = ?",
                   (department, interaction.guild.id, user.id))
        db.commit()
        embed = info_embed(title="Department Set", fields=[
            ("User", user.mention, True), ("Department", department, True),
            ("By", interaction.user.mention, True)], thumbnail=user.display_avatar.url)
        await interaction.followup.send(embed=embed)
        await send_log(interaction.guild, embed)