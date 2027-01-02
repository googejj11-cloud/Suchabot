"""/badges, /addbadge, /removebadge and /addattendance. Badge pictures live in the "badges" folder."""
import asyncio
import calendar
import io
import os
from datetime import datetime, timezone
from typing import Optional

import discord
from discord import app_commands
from PIL import Image, ImageDraw, ImageEnhance, ImageFont

IMAGE_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "badges")

# key (also the picture's file name): (name, kind, requirement). Listed in the order shown.
BADGES = {
    "welcome": ("Welcome", "welcome", 0),
    "1_month": ("1 Month", "time", 1),
    "6_months": ("6 Months", "time", 6),
    "1_year": ("1 Year", "time", 12),
    "2_years": ("2 Years", "time", 24),
    "security_personnel": ("Security Personnel", "manual", 0),
    "tunair_personnel": ("Tunair Personnel", "manual", 0),
    "5_trainings": ("5 Trainings", "training", 5),
    "15_trainings": ("15 Trainings", "training", 15),
    "30_trainings": ("30 Trainings", "training", 30),
    "watchman": ("Watchman+ Rank", "manual", 0),
    "5_flights": ("5 Flights", "flight", 5),
    "15_flights": ("15 Flights", "flight", 15),
    "captain": ("Captain Rank", "manual", 0),
    "operation_snowfall": ("Operation Snowfall", "manual", 0),
    "Booster": ("Booster", "manual", 0),
    "Community_Contributor": ("Community Contributor", "manual", 0),
    "Content_Creator": ("Content Creator", "manual", 0),
    "Developer": ("Developer", "manual", 0),
    "Website_Contributor": ("Website Contributor", "manual", 0),
    "Server_Staff": ("Server_Staff", "manual", 0),
}
# page name -> the badges on it
PAGES = {
    "Membership": ("welcome", "1_month", "6_months", "1_year", "2_years"),
    "Branch": ("security_personnel", "tunair_personnel"),
    "Tunair": ("5_flights", "15_flights", "captain"),
    "Security": ("5_trainings", "15_trainings", "30_trainings", "watchman"),
    "Events": ("operation_snowfall",),
    "Community": ("Booster", "Community_Contributor", "Content_Creator", "Developer", "Website_Contributor", "Server_Staff"),
}

# Badges an admin can give by hand (everything that isn't Welcome or a time badge).
CHOICES = [app_commands.Choice(name=name, value=key)
           for key, (name, kind, _) in BADGES.items() if kind not in ("welcome", "time")]

GREEN, WHITE, GREY = (47, 255, 136), (240, 243, 248), (140, 148, 165)


def add_months(date, months):
    month = date.month - 1 + months
    year, month = date.year + month // 12, month % 12 + 1
    return date.replace(year=year, month=month, day=min(date.day, calendar.monthrange(year, month)[1]))


def badge_states(joined_at, given, counts):
    """[(key, name, unlocked, text under the name)]"""
    now = datetime.now(timezone.utc)
    states = []
    for key, (name, kind, need) in BADGES.items():
        unlocked, note = key in given, "Not earned yet"
        if kind == "welcome":
            unlocked = True
        elif kind == "time":
            if joined_at:
                due = add_months(joined_at, need)
                unlocked, note = now >= due, f"Unlocks {due.day} {due:%b %Y}"
        elif kind in ("training", "flight"):
            have = counts.get(kind, 0)
            unlocked = unlocked or have >= need
            note = f"{have}/{need} {kind}s"
        elif key == "operation_snowfall":
            note = "Not attended"
        states.append((key, name, unlocked, "Unlocked" if unlocked else note))
    return states


def font(size):
    for file in ("DejaVuSans-Bold.ttf", "arialbd.ttf", "Arial Bold.ttf"):
        try:
            return ImageFont.truetype(file, size)
        except OSError:
            continue
    return ImageFont.load_default(size)


def fitted(draw, text, size, width):
    while size > 10 and draw.textlength(text, font=font(size)) > width:
        size -= 1
    return font(size)


def render(username, avatar_bytes, states, page):
    states = [s for s in states if s[0] in PAGES[page]]
    rows = (len(states) + 4) // 5
    height = 216 + rows * 204
    image = Image.new("RGB", (800, height), (15, 20, 30))
    draw = ImageDraw.Draw(image)
    draw.rounded_rectangle([8, 8, 791, height - 9], radius=22, fill=(19, 25, 37), outline=GREEN, width=3)

    # header: avatar, name, progress
    avatar = Image.open(io.BytesIO(avatar_bytes)).convert("RGB").resize((112, 112), Image.LANCZOS)
    mask = Image.new("L", (448, 448), 0)
    ImageDraw.Draw(mask).ellipse([0, 0, 447, 447], fill=255)
    image.paste(avatar, (46, 34), mask.resize((112, 112), Image.LANCZOS))
    draw.ellipse([43, 31, 161, 149], outline=GREEN, width=4)

    total = sum(s[2] for s in states)
    draw.text((188, 36), username, font=fitted(draw, username, 40, 560), fill=WHITE)
    draw.text((188, 98), f"{page.upper()} BADGES", font=font(19), fill=GREEN, anchor="lm")
    draw.text((752, 98), f"{total} / {len(states)} UNLOCKED", font=font(19), fill=GREY, anchor="rm")
    draw.rounded_rectangle([188, 122, 752, 138], radius=8, fill=(45, 53, 70))
    if total:
        draw.rounded_rectangle([188, 122, 188 + max(16, 564 * total // len(states)), 138],
                               radius=8, fill=GREEN)

    for i, (key, name, unlocked, note) in enumerate(states):
        in_row = min(5, len(states) - (i // 5) * 5)  # centre short rows
        left = 41 + (i % 5) * 146 + (5 - in_row) * 73
        top = 177 + (i // 5) * 204
        cx = left + 68
        draw.rounded_rectangle([left, top, left + 136, top + 195], radius=12,
                               fill=(32, 41, 58) if unlocked else (23, 30, 43))
        with Image.open(os.path.join(IMAGE_DIR, f"{key}.png")) as source:
            badge = source.convert("RGBA").resize((128, 128), Image.LANCZOS)
        if not unlocked:  # grey and faded
            alpha = badge.getchannel("A").point(lambda a: a * 6 // 10)
            badge = ImageEnhance.Brightness(badge.convert("L")).enhance(0.8).convert("RGBA")
            badge.putalpha(alpha)
        image.paste(badge, (cx - 64, top + 6), badge)
        if not unlocked:  # padlock
            y = top + 70
            draw.arc([cx - 13, y - 22, cx + 13, y + 8], 180, 360, fill=WHITE, width=6)
            draw.line([cx - 10, y - 8, cx - 10, y], fill=WHITE, width=6)
            draw.line([cx + 10, y - 8, cx + 10, y], fill=WHITE, width=6)
            draw.rounded_rectangle([cx - 19, y - 2, cx + 19, y + 27], radius=6, fill=WHITE)
            draw.ellipse([cx - 4, y + 8, cx + 4, y + 16], fill=(23, 30, 43))
        draw.text((cx, top + 154), name, font=fitted(draw, name, 15, 128),
                  fill=WHITE if unlocked else GREY, anchor="mm")
        draw.text((cx, top + 176), note, font=fitted(draw, note, 13, 128),
                  fill=GREEN if unlocked else GREY, anchor="mm")

    buffer = io.BytesIO()
    image.save(buffer, "PNG")
    buffer.seek(0)
    return buffer


class BadgePages(discord.ui.View):
    def __init__(self, owner_id, username, avatar, states, fail):
        super().__init__(timeout=600)
        self.owner_id, self.username, self.avatar = owner_id, username, avatar
        self.states, self.fail = states, fail
        self.page = next(iter(PAGES))
        self.message = None
        for name in PAGES:
            button = discord.ui.Button(label=name)
            button.callback = self.opener(name)
            self.add_item(button)
        self.highlight()

    def highlight(self):
        for button in self.children:
            current = button.label == self.page
            button.style = discord.ButtonStyle.success if current else discord.ButtonStyle.secondary

    async def file(self):
        buffer = await asyncio.to_thread(render, self.username, self.avatar, self.states, self.page)
        return discord.File(buffer, filename="badges.png")

    def opener(self, name):
        async def callback(interaction):
            await interaction.response.defer()
            self.page = name
            self.highlight()
            await interaction.edit_original_response(attachments=[await self.file()], view=self)
        return callback

    async def interaction_check(self, interaction):
        if interaction.user.id != self.owner_id:
            await self.fail(interaction, "Run /badges yourself to use these buttons.")
            return False
        return True

    async def on_timeout(self):
        for button in self.children:
            button.disabled = True
        if self.message:
            try:
                await self.message.edit(view=self)
            except discord.HTTPException:
                pass


def setup(bot, db, *, info_embed, fail, send_log, has_perms, can_host=None):
    db.execute("CREATE TABLE IF NOT EXISTS badges ("
               "guild_id INTEGER NOT NULL, user_id INTEGER NOT NULL, badge TEXT NOT NULL, "
               "PRIMARY KEY (guild_id, user_id, badge))")
    db.execute("CREATE TABLE IF NOT EXISTS attendance ("
               "guild_id INTEGER NOT NULL, user_id INTEGER NOT NULL, kind TEXT NOT NULL, "
               "total INTEGER NOT NULL, PRIMARY KEY (guild_id, user_id, kind))")
    db.commit()

    def load(guild_id, user_id):
        given = {row[0] for row in db.execute(
            "SELECT badge FROM badges WHERE guild_id = ? AND user_id = ?", (guild_id, user_id))}
        counts = dict(db.execute(
            "SELECT kind, total FROM attendance WHERE guild_id = ? AND user_id = ?", (guild_id, user_id)))
        return given, counts

    async def announce(interaction, title, member, fields):
        embed = info_embed(
            title=title,
            fields=[("User", member.mention, True), ("By", interaction.user.mention, True)] + fields,
            thumbnail=member.display_avatar.url,
        )
        await interaction.response.send_message(embed=embed)
        await send_log(interaction.guild, embed)

    @bot.tree.command(name="badges", description="View your badges, or another member's")
    @app_commands.guild_only()
    @app_commands.describe(user="The member to view (leave empty for yourself)")
    async def badges_command(interaction: discord.Interaction, user: Optional[discord.Member] = None):
        member = user or interaction.user
        if member.bot:
            await fail(interaction, "Bots don't have badges.")
            return
        await interaction.response.defer()
        states = badge_states(member.joined_at, *load(interaction.guild.id, member.id))
        avatar = await member.display_avatar.replace(size=256, static_format="png").read()
        view = BadgePages(interaction.user.id, member.display_name, avatar, states, fail)
        sent = await interaction.followup.send(file=await view.file(), view=view, wait=True)
        # a plain channel message can still be edited after the command token expires
        view.message = interaction.channel.get_partial_message(sent.id)

    @bot.tree.command(name="addbadge", description="Give a member a badge")
    @app_commands.guild_only()
    @app_commands.default_permissions(administrator=True)
    @has_perms(administrator=True)
    @app_commands.describe(user="The member to give it to", badge="The badge to give")
    @app_commands.choices(badge=CHOICES)
    async def addbadge(interaction: discord.Interaction, user: discord.Member,
                       badge: app_commands.Choice[str]):
        if user.bot:
            await fail(interaction, "Bots can't have badges.")
            return
        cursor = db.execute("INSERT OR IGNORE INTO badges VALUES (?, ?, ?)",
                            (interaction.guild.id, user.id, badge.value))
        db.commit()
        if not cursor.rowcount:
            await fail(interaction, f"{user.mention} already has **{badge.name}**.")
            return
        await announce(interaction, "Badge Added", user, [("Badge", badge.name, False)])

    @bot.tree.command(name="removebadge", description="Take back a badge that was given by hand")
    @app_commands.guild_only()
    @app_commands.default_permissions(administrator=True)
    @has_perms(administrator=True)
    @app_commands.describe(user="The member to take it from", badge="The badge to remove")
    @app_commands.choices(badge=CHOICES)
    async def removebadge(interaction: discord.Interaction, user: discord.Member,
                          badge: app_commands.Choice[str]):
        cursor = db.execute("DELETE FROM badges WHERE guild_id = ? AND user_id = ? AND badge = ?",
                            (interaction.guild.id, user.id, badge.value))
        db.commit()
        if not cursor.rowcount:
            await fail(interaction, f"{user.mention} wasn't given **{badge.name}** by hand.")
            return
        await announce(interaction, "Badge Removed", user, [("Badge", badge.name, False)])

    @bot.tree.command(name="addattendance", description="Add trainings or flights to a member's total")
    @app_commands.guild_only()
    @app_commands.default_permissions(administrator=True)
    @has_perms(administrator=True)
    @app_commands.describe(user="The member", kind="Training or flight",
                           amount="How many to add (use a negative number to fix mistakes)")
    @app_commands.choices(kind=[app_commands.Choice(name="Training", value="training"),
                                app_commands.Choice(name="Flight", value="flight")])
    async def addattendance(interaction: discord.Interaction, user: discord.Member,
                            kind: app_commands.Choice[str],
                            amount: app_commands.Range[int, -100, 100] = 1):
        if user.bot:
            await fail(interaction, "Bots can't attend.")
            return
        key = (interaction.guild.id, user.id, kind.value)
        total = max(0, load(*key[:2])[1].get(kind.value, 0) + amount)
        db.execute("INSERT INTO attendance VALUES (?, ?, ?, ?) "
                   "ON CONFLICT(guild_id, user_id, kind) DO UPDATE SET total = excluded.total",
                   (*key, total))
        db.commit()
        await announce(interaction, "Attendance Updated", user,
                       [(f"Total {kind.name}s", str(total), False)])