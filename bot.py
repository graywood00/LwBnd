import os
import time
import logging
import sqlite3
from pathlib import Path

import discord
from discord import app_commands
from discord.ext import commands
from dotenv import load_dotenv

# ---------------- CONFIGURATION ----------------

load_dotenv()

TOKEN = os.getenv("DISCORD_TOKEN", "").strip()
GUILD_ID = int(os.getenv("GUILD_ID", "0"))
FREQ_ROLE_ID = int(os.getenv("FREQ_ROLE_ID", "0"))
FREQ_CHANNEL_ID = int(os.getenv("FREQ_CHANNEL_ID", "0"))
BROADCAST_CHANNEL_ID = int(os.getenv("BROADCAST_CHANNEL_ID", "0"))
LOG_CHANNEL_ID = int(os.getenv("LOG_CHANNEL_ID", "0"))
MOD_ROLE_ID = int(os.getenv("MOD_ROLE_ID", "0"))

DB_PATH = Path(__file__).with_name("lwbnd.db")
GUILD_OBJECT = discord.Object(id=GUILD_ID)

if not TOKEN or not GUILD_ID or not FREQ_ROLE_ID or not FREQ_CHANNEL_ID:
    raise RuntimeError(
        "Missing configuration. Copy .env.example to .env and fill in "
        "DISCORD_TOKEN, GUILD_ID, FREQ_ROLE_ID, and FREQ_CHANNEL_ID."
    )

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)s | %(name)s | %(message)s"
)
log = logging.getLogger("lwbnd")

# No privileged intents. The bot does not read ordinary chat messages.
intents = discord.Intents.none()
intents.guilds = True

bot = commands.Bot(command_prefix="!", intents=intents)

LEVEL_ROLES = {
    1: "Static",
    5: "Listener",
    10: "Runner",
    20: "Insider",
    30: "Ghost",
}
OTHER_ROLES = ("Interceptor", "104.7")
roles_by_name = {}


# ---------------- SQLITE STORAGE ----------------

def db_connect():
    connection = sqlite3.connect(DB_PATH)
    connection.row_factory = sqlite3.Row
    return connection


def initialize_database():
    with db_connect() as db:
        db.execute("""
            CREATE TABLE IF NOT EXISTS users (
                guild_id INTEGER NOT NULL,
                user_id INTEGER NOT NULL,
                total_xp INTEGER NOT NULL DEFAULT 0,
                signal INTEGER NOT NULL DEFAULT 0,
                last_tune_at REAL NOT NULL DEFAULT 0,
                tuned_1047 INTEGER NOT NULL DEFAULT 0,
                PRIMARY KEY (guild_id, user_id)
            )
        """)
        db.commit()


def get_user(guild_id: int, user_id: int):
    with db_connect() as db:
        db.execute(
            "INSERT OR IGNORE INTO users (guild_id, user_id) VALUES (?, ?)",
            (guild_id, user_id),
        )
        row = db.execute(
            "SELECT * FROM users WHERE guild_id = ? AND user_id = ?",
            (guild_id, user_id),
        ).fetchone()
        db.commit()
        return dict(row)


def update_tune(guild_id: int, user_id: int, now: float):
    with db_connect() as db:
        db.execute(
            "INSERT OR IGNORE INTO users (guild_id, user_id) VALUES (?, ?)",
            (guild_id, user_id),
        )
        row = db.execute(
            "SELECT last_tune_at, tuned_1047, total_xp FROM users "
            "WHERE guild_id = ? AND user_id = ?",
            (guild_id, user_id),
        ).fetchone()

        remaining = 30 - (now - row["last_tune_at"])
        if remaining > 0:
            db.commit()
            return False, False, int(remaining + 0.999)

        first_tune = row["tuned_1047"] == 0
        new_xp = row["total_xp"] + (100 if first_tune else 0)

        db.execute(
            """
            UPDATE users
            SET last_tune_at = ?, tuned_1047 = 1, total_xp = ?
            WHERE guild_id = ? AND user_id = ?
            """,
            (now, new_xp, guild_id, user_id),
        )
        db.commit()
        return True, first_tune, 0


# Level 0 -> 1 costs 100 XP; level 1 -> 2 costs 200 XP, etc.
def calculate_level(total_xp: int):
    remaining_xp = max(0, total_xp)
    level = 0
    while remaining_xp >= 100 * (level + 1):
        remaining_xp -= 100 * (level + 1)
        level += 1
    next_level_cost = 100 * (level + 1)
    return level, remaining_xp, next_level_cost


def signal_display(bars: int):
    bars = max(0, min(4, bars))
    visual = "▰" * bars + "▱" * (4 - bars)
    status = "NO SIGNAL" if bars == 0 else f"{bars}/4 BARS"
    return visual, status


# ---------------- ROLE SETUP ----------------

async def ensure_role(guild: discord.Guild, name: str, role_id: int = 0):
    fetched_roles = await guild.fetch_roles()

    if role_id:
        for role in fetched_roles:
            if role.id == role_id:
                return role

    # If the configured ID is stale, reuse a role with the expected name.
    for role in fetched_roles:
        if role.name == name:
            return role

    log.info("Creating missing role: %s", name)
    return await guild.create_role(
        name=name,
        mentionable=False,
        hoist=False,
        reason="lwbnd startup role setup",
    )


async def prepare_guild(guild: discord.Guild):
    global roles_by_name
    roles_by_name = {}

    for role_name in LEVEL_ROLES.values():
        roles_by_name[role_name] = await ensure_role(guild, role_name)

    roles_by_name["Interceptor"] = await ensure_role(guild, "Interceptor")
    roles_by_name["104.7"] = await ensure_role(guild, "104.7", FREQ_ROLE_ID)

    freq_channel = guild.get_channel(FREQ_CHANNEL_ID)
    broadcast_channel = guild.get_channel(BROADCAST_CHANNEL_ID) if BROADCAST_CHANNEL_ID else None
    log_channel = guild.get_channel(LOG_CHANNEL_ID) if LOG_CHANNEL_ID else None

    if freq_channel is None:
        log.warning("Configured 104.7 channel ID was not found in the server cache.")
    if BROADCAST_CHANNEL_ID and broadcast_channel is None:
        log.warning("Configured #broadcasts channel ID was not found in the server cache.")
    if LOG_CHANNEL_ID and log_channel is None:
        log.warning("Configured #lwbnd-log channel ID was not found in the server cache.")

    me = guild.me
    if me:
        for role_name, role in roles_by_name.items():
            if role >= me.top_role:
                log.warning(
                    "Role hierarchy: move the lwbnd bot role above '%s' in Server Settings > Roles.",
                    role_name,
                )

    log.info("Role setup complete for guild %s (%s).", guild.name, guild.id)


# ---------------- SLASH COMMANDS ----------------

@bot.tree.command(
    name="rank",
    description="Inspect your current level, XP and signal.",
    guild=GUILD_OBJECT,
)
@app_commands.guild_only()
async def rank(interaction: discord.Interaction):
    if interaction.guild_id != GUILD_ID:
        await interaction.response.send_message(
            "ACCESS DENIED // UNKNOWN SERVER",
            ephemeral=True,
            allowed_mentions=discord.AllowedMentions.none(),
        )
        return

    user = get_user(GUILD_ID, interaction.user.id)
    level, progress, required = calculate_level(user["total_xp"])
    bars, status = signal_display(user["signal"])

    message = (
        "```text\n"
        "LWBND // USER READOUT\n"
        "--------------------\n"
        f"LEVEL    {level}\n"
        f"XP       {progress}/{required}  ({user['total_xp']} TOTAL)\n"
        f"SIGNAL   {bars}  {status}\n"
        "--------------------\n"
        "END TRANSMISSION\n"
        "```"
    )
    await interaction.response.send_message(
        message,
        ephemeral=True,
        allowed_mentions=discord.AllowedMentions.none(),
    )


@bot.tree.command(
    name="tune",
    description="Tune into a frequency and claim its signal role.",
    guild=GUILD_OBJECT,
)
@app_commands.describe(frequency="The frequency to tune into, e.g. 104.7")
@app_commands.guild_only()
async def tune(interaction: discord.Interaction, frequency: str):
    if interaction.guild_id != GUILD_ID:
        await interaction.response.send_message(
            "ACCESS DENIED // UNKNOWN SERVER",
            ephemeral=True,
            allowed_mentions=discord.AllowedMentions.none(),
        )
        return

    normalized = frequency.strip()
    if normalized != "104.7":
        await interaction.response.send_message(
            "FREQUENCY NOT FOUND // TRY 104.7",
            ephemeral=True,
            allowed_mentions=discord.AllowedMentions.none(),
        )
        return

    if not isinstance(interaction.user, discord.Member):
        await interaction.response.send_message(
            "MEMBER DATA UNAVAILABLE",
            ephemeral=True,
            allowed_mentions=discord.AllowedMentions.none(),
        )
        return

    role = roles_by_name.get("104.7")
    if role is None:
        await interaction.response.send_message(
            "SIGNAL ROLE UNAVAILABLE // CONTACT A MODERATOR",
            ephemeral=True,
            allowed_mentions=discord.AllowedMentions.none(),
        )
        return

    now = time.time()
    allowed, first_tune, cooldown = update_tune(
        GUILD_ID, interaction.user.id, now
    )

    if not allowed:
        await interaction.response.send_message(
            f"COOLDOWN // RETRY IN {cooldown}s",
            ephemeral=True,
            allowed_mentions=discord.AllowedMentions.none(),
        )
        return

    try:
        if role not in interaction.user.roles:
            await interaction.user.add_roles(
                role,
                reason="lwbnd /tune 104.7",
            )
    except discord.Forbidden:
        await interaction.response.send_message(
            "ROLE ASSIGNMENT FAILED // CHECK BOT ROLE POSITION AND MANAGE ROLES",
            ephemeral=True,
            allowed_mentions=discord.AllowedMentions.none(),
        )
        return
    except discord.HTTPException:
        await interaction.response.send_message(
            "TRANSMISSION FAILED // TRY AGAIN",
            ephemeral=True,
            allowed_mentions=discord.AllowedMentions.none(),
        )
        return

    if first_tune:
        response = "TUNED // 104.7 ROLE ACQUIRED // +100 XP"
    else:
        response = "TUNED // 104.7 SIGNAL CONFIRMED // NO FIRST-TIME XP"

    await interaction.response.send_message(
        f"```text\n{response}\n```",
        ephemeral=True,
        allowed_mentions=discord.AllowedMentions.none(),
    )


# ---------------- STARTUP ----------------

@bot.event
async def on_ready():
    initialize_database()

    guild = bot.get_guild(GUILD_ID)
    if guild is None:
        log.error(
            "Configured server not found. Check GUILD_ID and ensure the bot is in nosgnl."
        )
        return

    try:
        await prepare_guild(guild)
        synced = await bot.tree.sync(guild=GUILD_OBJECT)
        log.info("Synced %s server-only slash commands.", len(synced))
    except discord.Forbidden:
        log.exception(
            "Missing permissions. Check Manage Roles, View Channels, and role hierarchy."
        )
    except discord.HTTPException:
        log.exception("Discord API error during startup.")

    log.info("lwbnd online as %s.", bot.user)


if __name__ == "__main__":
    bot.run(TOKEN, log_handler=None)
