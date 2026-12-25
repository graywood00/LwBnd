import os
import math
import uuid
import datetime
import random
import asyncio
import time
import logging
import sqlite3
from pathlib import Path

import discord
from discord import app_commands
from discord.ext import commands, tasks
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
# nosgnl Admin role explicitly approved for private drop logs.
ADMIN_ROLE_ID = 1564836657155539004
TRUSTED_LOG_ROLE_IDS = {MOD_ROLE_ID, ADMIN_ROLE_ID}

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

# No privileged intents. Message events are used without reading content.
intents = discord.Intents.none()
intents.guilds = True
intents.guild_messages = True

bot = commands.Bot(command_prefix="!", intents=intents, allowed_mentions=discord.AllowedMentions.none())

LEVEL_ROLES = {
    1: "Static",
    5: "Listener",
    10: "Runner",
    20: "Insider",
    30: "Ghost",
}
OTHER_ROLES = ("Interceptor", "104.7")
roles_by_name = {}
state_lock = asyncio.Lock()
ready = False


# ---------------- SQLITE STORAGE ----------------

def db_connect():
    connection = sqlite3.connect(DB_PATH)
    connection.execute("PRAGMA secure_delete=ON")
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
        columns = {row[1] for row in db.execute("PRAGMA table_info(users)")}
        for name in ("last_xp_at", "last_activity_at", "last_signal_at", "decay_at"):
            if name not in columns:
                db.execute(f"ALTER TABLE users ADD COLUMN {name} REAL NOT NULL DEFAULT 0")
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


# ---------------- ACTIVITY ----------------

def decay_user(db, user, now):
    anchor = user["decay_at"] or user["last_activity_at"]
    if not anchor:
        return user["signal"]
    days = max(0, int((now - anchor) // 86400))
    bars = max(0, user["signal"] - days)
    if days:
        db.execute("UPDATE users SET signal=?, decay_at=? WHERE guild_id=? AND user_id=?",
                   (bars, anchor + days * 86400, user["guild_id"], user["user_id"]))
    return bars


def record_activity(user_id, now):
    get_user(GUILD_ID, user_id)
    with db_connect() as db:
        user = db.execute("SELECT * FROM users WHERE guild_id=? AND user_id=?", (GUILD_ID, user_id)).fetchone()
        bars = decay_user(db, user, now)
        signal_at = user["last_signal_at"]
        if now - signal_at >= 3600:
            bars = min(4, bars + 1)
            signal_at = now
        xp_at = user["last_xp_at"]
        xp = user["total_xp"]
        if now - xp_at >= 60:
            xp += round(random.randint(15, 25) * (1 + bars / 10))
            xp_at = now
        db.execute("UPDATE users SET total_xp=?, signal=?, last_xp_at=?, last_signal_at=?, last_activity_at=?, decay_at=? WHERE guild_id=? AND user_id=?",
                   (xp, bars, xp_at, signal_at, now, now, GUILD_ID, user_id))
    return xp


async def sync_level_roles(member, xp):
    level = calculate_level(xp)[0]
    # Keep all earned milestone roles; never remove unrelated roles.
    missing = [roles_by_name[name] for threshold, name in LEVEL_ROLES.items()
               if level >= threshold and name in roles_by_name and roles_by_name[name] not in member.roles]
    if missing:
        try:
            await member.add_roles(*missing, reason="lwbnd level milestone")
        except discord.HTTPException:
            log.exception("Unable to assign level roles to %s", member.id)


@bot.event
async def on_message(message):
    if not ready or not message.guild or message.guild.id != GUILD_ID or message.author.bot or message.webhook_id:
        return
    if message.type not in (discord.MessageType.default, discord.MessageType.reply):
        return
    if not isinstance(message.author, discord.Member):
        return
    async with state_lock:
        if is_blocked(message.author.id):
            return
        xp = record_activity(message.author.id, time.time())
        await sync_level_roles(message.author, xp)


@tasks.loop(minutes=10)
async def decay_signals():
    with db_connect() as db:
        for user in db.execute("SELECT * FROM users WHERE guild_id=? AND signal>0", (GUILD_ID,)).fetchall():
            decay_user(db, user, time.time())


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
    if not mailbox_allowed(interaction):
        await interaction.response.send_message(
            "ACCESS DENIED // UNKNOWN SERVER",
            ephemeral=True,
            allowed_mentions=discord.AllowedMentions.none(),
        )
        return

    await interaction.response.defer(ephemeral=True)
    async with state_lock:
        if is_blocked(interaction.user.id):
            await private_reply(interaction, "SIGNAL BLOCKED")
            return
        user = get_user(GUILD_ID, interaction.user.id)
        with db_connect() as db:
            user["signal"] = decay_user(db, user, time.time())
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
    await private_reply(interaction, message)


@bot.tree.command(
    name="tune",
    description="Tune into a frequency and claim its signal role.",
    guild=GUILD_OBJECT,
)
@app_commands.describe(frequency="The frequency to tune into, e.g. 104.7")
@app_commands.guild_only()
async def tune(interaction: discord.Interaction, frequency: str):
    if not mailbox_allowed(interaction):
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

    await interaction.response.defer(ephemeral=True)
    async with state_lock:
        if is_blocked(interaction.user.id):
            await private_reply(interaction, "SIGNAL BLOCKED")
            return
        now = time.time()
        user = get_user(GUILD_ID, interaction.user.id)
        remaining = 30 - (now - user["last_tune_at"])
        if remaining > 0:
            await interaction.followup.send(f"COOLDOWN // RETRY IN {int(remaining + 0.999)}s", ephemeral=True)
            return
        try:
            if role not in interaction.user.roles:
                await interaction.user.add_roles(role, reason="lwbnd /tune 104.7")
        except discord.HTTPException:
            await interaction.followup.send("ROLE ASSIGNMENT FAILED // CHECK PERMISSIONS", ephemeral=True)
            return
        _, first_tune, _ = update_tune(GUILD_ID, interaction.user.id, now)
        response = "TUNED // 104.7 ROLE ACQUIRED // +100 XP" if first_tune else "TUNED // 104.7 SIGNAL CONFIRMED // NO FIRST-TIME XP"
        await interaction.followup.send(f"```text\n{response}\n```", ephemeral=True, allowed_mentions=discord.AllowedMentions.none())
        await sync_level_roles(interaction.user, get_user(GUILD_ID, interaction.user.id)["total_xp"])


# ---------------- BROADCASTS ----------------

MORSE = dict(zip('ABCDEFGHIJKLMNOPQRSTUVWXYZ', '.- -... -.-. -.. . ..-. --. .... .. .--- -.- .-.. -- -. --- .--. --.- .-. ... - ..- ...- .-- -..- -.-- --..'.split()))
WORDS = ('SIGNAL LOST', 'STAY TUNED', 'NO SIGNAL', 'STATIC FIELD', 'AFTER DARK', 'UNKNOWN SOURCE', 'DEAD AIR', 'LOW BAND', 'HIDDEN FREQUENCY', 'NIGHT TRANSMISSION')

def initialize_broadcasts():
    with db_connect() as db:
        db.execute('CREATE TABLE IF NOT EXISTS broadcast_state (id INTEGER PRIMARY KEY CHECK(id=1), next_at REAL NOT NULL, answer TEXT, encoded TEXT, message_id INTEGER, winner INTEGER)')
        db.execute('INSERT OR IGNORE INTO broadcast_state (id,next_at) VALUES (1,?)', (time.time()+random.randint(43200,129600),))

def make_puzzle():
    answer = random.choice(WORDS)
    mode = random.choice(('MORSE','CAESAR','A1Z26'))
    if mode == 'MORSE':
        encoded = ' '.join(MORSE.get(c,'/') for c in answer)
    elif mode == 'CAESAR':
        shift = random.randint(1,25)
        encoded = ''.join(chr((ord(c)-65+shift)%26+65) if c != ' ' else ' ' for c in answer)
        mode += f' +{shift}'
    else:
        encoded = ' '.join(str(ord(c)-64) if c != ' ' else '/' for c in answer)
    return answer, mode, encoded

async def publish_broadcast():
    channel = bot.get_channel(BROADCAST_CHANNEL_ID) or await bot.fetch_channel(BROADCAST_CHANNEL_ID)
    if not isinstance(channel, discord.TextChannel) or channel.guild.id != GUILD_ID:
        raise RuntimeError('Invalid broadcast channel')
    answer, mode, encoded = make_puzzle()
    message = await channel.send(f'**INCOMING TRANSMISSION**\nENCODING: {mode}\n```text\n{encoded}\n```\nREWARD: 200 XP + INTERCEPTOR + FULL SIGNAL\nSTATUS: UNCLAIMED\nUse `/crack` to intercept.', allowed_mentions=discord.AllowedMentions.none())
    with db_connect() as db:
        db.execute('UPDATE broadcast_state SET next_at=?,answer=?,encoded=?,message_id=?,winner=NULL WHERE id=1', (time.time()+random.randint(43200,129600),answer,encoded,message.id))
    log.info('Broadcast published: %s', message.id)

@tasks.loop(seconds=30)
async def broadcast_scheduler():
    if not ready:
        return
    async with state_lock:
        with db_connect() as db:
            state = db.execute('SELECT * FROM broadcast_state WHERE id=1').fetchone()
        if state and time.time() >= state['next_at']:
            try:
                await publish_broadcast()
            except (discord.HTTPException, RuntimeError):
                log.exception('Broadcast failed; will retry.')

@bot.tree.command(name='broadcast', description='Post a test broadcast (moderators only).', guild=GUILD_OBJECT)
@app_commands.guild_only()
async def broadcast(interaction: discord.Interaction):
    if not is_moderator(interaction):
        await interaction.response.send_message('ACCESS DENIED', ephemeral=True)
        return
    await interaction.response.defer(ephemeral=True)
    async with state_lock:
        try:
            await publish_broadcast()
        except (discord.HTTPException, RuntimeError):
            log.exception('Test broadcast failed')
            await interaction.followup.send('TRANSMISSION FAILED // CHECK CHANNEL PERMISSIONS', ephemeral=True)
            return
    await interaction.followup.send('TRANSMISSION SENT', ephemeral=True)

@bot.tree.command(name='crack', description='Decode the current broadcast.', guild=GUILD_OBJECT)
@app_commands.describe(answer='Your decoded message')
@app_commands.guild_only()
async def crack(interaction: discord.Interaction, answer: str):
    if not mailbox_allowed(interaction):
        await interaction.response.send_message('ACCESS DENIED', ephemeral=True)
        return
    await interaction.response.defer(ephemeral=True)
    async with state_lock:
        if is_blocked(interaction.user.id):
            await private_reply(interaction, "SIGNAL BLOCKED")
            return
        with db_connect() as db:
            state = db.execute('SELECT * FROM broadcast_state WHERE id=1').fetchone()
        if not state or not state['answer'] or state['winner'] is not None:
            await interaction.followup.send('NO UNCLAIMED TRANSMISSION', ephemeral=True)
            return
        if ' '.join(answer.upper().split()) != state['answer']:
            await interaction.followup.send('DECODE FAILED', ephemeral=True)
            return
        role = roles_by_name.get('Interceptor')
        try:
            if role is None:
                raise RuntimeError('Interceptor missing')
            if role not in interaction.user.roles:
                await interaction.user.add_roles(role, reason='lwbnd broadcast interception')
        except (discord.HTTPException, RuntimeError):
            await interaction.followup.send('REWARD FAILED // CONTACT A MODERATOR', ephemeral=True)
            return
        now = time.time()
        with db_connect() as db:
            db.execute('INSERT OR IGNORE INTO users (guild_id,user_id) VALUES (?,?)',(GUILD_ID,interaction.user.id))
            db.execute('UPDATE users SET total_xp=total_xp+200,signal=4,last_signal_at=?,last_activity_at=?,decay_at=? WHERE guild_id=? AND user_id=?',(now,now,now,GUILD_ID,interaction.user.id))
            db.execute('UPDATE broadcast_state SET winner=? WHERE id=1',(interaction.user.id,))
        await interaction.followup.send('INTERCEPTED // +200 XP // FULL SIGNAL', ephemeral=True)
        await sync_level_roles(interaction.user,get_user(GUILD_ID,interaction.user.id)['total_xp'])
        try:
            channel = bot.get_channel(BROADCAST_CHANNEL_ID) or await bot.fetch_channel(BROADCAST_CHANNEL_ID)
            message = await channel.fetch_message(state['message_id'])
            await message.edit(content=f'**TRANSMISSION INTERCEPTED**\n```text\n{state["encoded"]}\n```\nSTATUS: CLAIMED', allowed_mentions=discord.AllowedMentions.none())
        except discord.HTTPException:
            log.warning('Could not update claimed broadcast message.')


# ---------------- DROPS & WHISPERS ----------------

# A single shared cooldown for both posting commands, across restarts.
POST_COOLDOWN = 60
DROP_LIFETIME = 30 * 86400
WHISPER_LIFETIME = 60
CORRUPT_LIFETIME = 5
PENDING_GRACE = 120
PRIVACY_URL = os.getenv("PRIVACY_URL", "").strip()


def initialize_mailbox():
    with db_connect() as db:
        db.executescript("""
            CREATE TABLE IF NOT EXISTS post_cooldowns (
                user_id INTEGER PRIMARY KEY,
                last_post_at REAL NOT NULL
            );
            CREATE TABLE IF NOT EXISTS drops (
                id TEXT PRIMARY KEY,
                sender_id INTEGER NOT NULL,
                body TEXT,
                created_at REAL NOT NULL,
                log_channel_id INTEGER NOT NULL,
                log_message_id INTEGER,
                state TEXT NOT NULL DEFAULT 'pending'
            );
            CREATE TABLE IF NOT EXISTS whispers (
                id TEXT PRIMARY KEY,
                sender_id INTEGER NOT NULL,
                channel_id INTEGER NOT NULL,
                message_id INTEGER,
                created_at REAL NOT NULL,
                corrupt_at REAL NOT NULL,
                delete_at REAL,
                corruption_confirmed INTEGER NOT NULL DEFAULT 0,
                purge_requested INTEGER NOT NULL DEFAULT 0
            );
        """)
        # Older versions recorded a deletion time before the edit succeeded.
        # Existing rows therefore need a confirmed corruption before deletion.
        columns = {row["name"] for row in db.execute("PRAGMA table_info(whispers)")}
        if "corruption_confirmed" not in columns:
            db.execute("ALTER TABLE whispers ADD COLUMN corruption_confirmed INTEGER NOT NULL DEFAULT 0")
        if "purge_requested" not in columns:
            db.execute("ALTER TABLE whispers ADD COLUMN purge_requested INTEGER NOT NULL DEFAULT 0")
        db.execute("CREATE INDEX IF NOT EXISTS drops_expiry ON drops(created_at)")
        db.execute("CREATE INDEX IF NOT EXISTS drops_sender ON drops(sender_id)")
        db.execute("CREATE INDEX IF NOT EXISTS whispers_expiry ON whispers(corrupt_at)")


def mailbox_allowed(interaction):
    return ready and interaction.guild_id == GUILD_ID and isinstance(interaction.user, discord.Member)


def cooldown_left(user_id, now):
    with db_connect() as db:
        row = db.execute("SELECT last_post_at FROM post_cooldowns WHERE user_id=?", (user_id,)).fetchone()
    if not row:
        return 0
    return max(0, math.ceil(POST_COOLDOWN - (now - row["last_post_at"])))


def remember_post(db, user_id, now):
    db.execute("INSERT INTO post_cooldowns(user_id,last_post_at) VALUES (?,?) "
               "ON CONFLICT(user_id) DO UPDATE SET last_post_at=excluded.last_post_at", (user_id, now))


async def mailbox_channel(channel_id):
    channel = bot.get_channel(channel_id) or await bot.fetch_channel(channel_id)
    if not isinstance(channel, (discord.TextChannel, discord.Thread)) or channel.guild.id != GUILD_ID:
        raise RuntimeError("Invalid mailbox channel")
    return channel


async def private_log_channel():
    if not LOG_CHANNEL_ID:
        raise RuntimeError("LOG_CHANNEL_ID is missing from the hosting environment")
    if not MOD_ROLE_ID:
        raise RuntimeError("MOD_ROLE_ID is missing from the hosting environment")
    channel = await mailbox_channel(LOG_CHANNEL_ID)
    if not isinstance(channel, discord.TextChannel):
        raise RuntimeError(f"LOG_CHANNEL_ID {LOG_CHANNEL_ID} must point to a text channel")
    guild = channel.guild
    me = guild.me
    if me is None:
        raise RuntimeError("Cannot resolve LwBnd's server member")
    if guild.get_role(MOD_ROLE_ID) is None:
        raise RuntimeError(f"MOD_ROLE_ID {MOD_ROLE_ID} does not match a role in this server")
    if channel.permissions_for(guild.default_role).view_channel:
        raise RuntimeError(f"@everyone can view #{channel.name}; deny View Channel explicitly")

    permissions = channel.permissions_for(me)
    missing = [
        label for label, allowed in (
            ("View Channel", permissions.view_channel),
            ("Send Messages", permissions.send_messages),
            ("Read Message History", permissions.read_message_history),
        ) if not allowed
    ]
    if missing:
        raise RuntimeError(f"LwBnd is missing {', '.join(missing)} in #{channel.name}")

    # Authorize the bot's own managed role, not shared roles it may also hold.
    bot_role_ids = {
        role.id for role in me.roles
        if role.tags is not None and role.tags.bot_id == me.id
    }
    for role in guild.roles:
        if role.id in TRUSTED_LOG_ROLE_IDS or role.id in bot_role_ids or role.permissions.administrator:
            continue
        if channel.permissions_for(role).view_channel:
            raise RuntimeError(
                f"Role '{role.name}' (ID {role.id}) can view #{channel.name}; "
                "remove its View Channel grant or authorize its staff role ID"
            )

    known_role_ids = {role.id for role in guild.roles}
    for target, overwrite in channel.overwrites.items():
        if target.id not in known_role_ids and target.id not in (me.id, guild.owner_id):
            if overwrite.view_channel is True:
                raise RuntimeError(
                    f"Individual member/unknown overwrite ID {target.id} allows View Channel in "
                    f"#{channel.name}; use the configured moderator role for access"
                )
    return channel


async def private_reply(interaction, content):
    kwargs = dict(ephemeral=True, allowed_mentions=discord.AllowedMentions.none(), suppress_embeds=True)
    if interaction.response.is_done():
        await interaction.followup.send(content, **kwargs)
    else:
        await interaction.response.send_message(content, **kwargs)


def safe_text(value):
    # Keep the supplied text readable, suppress its formatting/mention syntax.
    return discord.utils.escape_mentions(discord.utils.escape_markdown(value))


@bot.tree.command(name="drop", description="Store an anonymous transmission for another member.", guild=GUILD_OBJECT)
@app_commands.describe(message="Your anonymous message (up to 500 characters)")
@app_commands.guild_only()
async def drop(interaction: discord.Interaction, message: str):
    if not mailbox_allowed(interaction):
        await private_reply(interaction, "ACCESS DENIED // OFFLINE")
        return
    body = message.strip()
    if not body or len(message) > 500:
        await private_reply(interaction, "INVALID DROP // 1–500 CHARACTERS")
        return
    await interaction.response.defer(ephemeral=True)
    async with state_lock:
        if is_blocked(interaction.user.id):
            await private_reply(interaction, "SIGNAL BLOCKED")
            return
        now = time.time()
        remaining = cooldown_left(interaction.user.id, now)
        if remaining:
            await private_reply(interaction, f"COOLDOWN // {remaining}s")
            return
        try:
            channel = await private_log_channel()
        except (discord.HTTPException, RuntimeError) as exc:
            log.warning("DROP OFFLINE // %s", exc)
            if interaction.user.guild_permissions.administrator or any(
                role.id in TRUSTED_LOG_ROLE_IDS for role in interaction.user.roles
            ):
                await private_reply(interaction, f"DROP OFFLINE // {safe_text(str(exc))}")
            else:
                await private_reply(interaction, "DROP OFFLINE // CONTACT A MODERATOR")
            return
        drop_id = uuid.uuid4().hex
        with db_connect() as db:
            db.execute("INSERT INTO drops(id,sender_id,body,created_at,log_channel_id) VALUES (?,?,?,?,?)",
                       (drop_id, interaction.user.id, body, now, channel.id))
            remember_post(db, interaction.user.id, now)
        try:
            entry = await channel.send(
                f"DROP LOG // {drop_id}\nSENDER ID: {interaction.user.id}",
                allowed_mentions=discord.AllowedMentions.none(), suppress_embeds=True,
            )
        except discord.HTTPException:
            # An ambiguous send can have succeeded on Discord. Keep the
            # pending marker for recovery, but never expose an unlogged drop.
            await private_reply(interaction, "DROP FAILED // RETRY LATER")
            return
        with db_connect() as db:
            db.execute("UPDATE drops SET log_message_id=?,state='active' WHERE id=?", (entry.id, drop_id))
        await private_reply(interaction, "DROP STORED // ANONYMOUS TO MEMBERS; MODS CAN IDENTIFY SENDER")


@bot.tree.command(name="pickup", description="Receive a random drop from another member privately.", guild=GUILD_OBJECT)
@app_commands.guild_only()
async def pickup(interaction: discord.Interaction):
    if not mailbox_allowed(interaction):
        await private_reply(interaction, "ACCESS DENIED // OFFLINE")
        return
    await interaction.response.defer(ephemeral=True)
    async with state_lock:
        if is_blocked(interaction.user.id):
            await private_reply(interaction, "SIGNAL BLOCKED")
            return
        with db_connect() as db:
            row = db.execute(
                "SELECT id,body FROM drops WHERE state='active' AND sender_id!=? "
                "AND created_at>? AND NOT EXISTS (SELECT 1 FROM blocked_members "
                "WHERE blocked_members.user_id=drops.sender_id) ORDER BY RANDOM() LIMIT 1",
                (interaction.user.id, time.time()-DROP_LIFETIME),
            ).fetchone()
        if not row:
            await private_reply(interaction, "NO DROPS FOUND")
            return
        await private_reply(interaction, f"**ANONYMOUS DROP**\n{safe_text(row['body'])}\n\nID: `{row['id']}`")


@bot.tree.command(name="whisper", description="Post a signed message that corrupts and disappears.", guild=GUILD_OBJECT)
@app_commands.describe(message="Your temporary message (up to 500 characters)")
@app_commands.guild_only()
async def whisper(interaction: discord.Interaction, message: str):
    if not mailbox_allowed(interaction):
        await private_reply(interaction, "ACCESS DENIED // OFFLINE")
        return
    body = message.strip()
    if not body or len(message) > 500:
        await private_reply(interaction, "INVALID WHISPER // 1–500 CHARACTERS")
        return
    await interaction.response.defer(ephemeral=True)
    async with state_lock:
        if is_blocked(interaction.user.id):
            await private_reply(interaction, "SIGNAL BLOCKED")
            return
        now = time.time()
        remaining = cooldown_left(interaction.user.id, now)
        if remaining:
            await private_reply(interaction, f"COOLDOWN // {remaining}s")
            return
        try:
            channel = await mailbox_channel(interaction.channel_id)
            me = channel.guild.me
            if not me:
                raise RuntimeError("Bot member unavailable")
            permissions = channel.permissions_for(me)
            if not permissions.view_channel or not permissions.read_message_history:
                raise RuntimeError("Whisper channel needs view/history")
            if isinstance(channel, discord.Thread):
                if not permissions.send_messages_in_threads:
                    raise RuntimeError("Cannot send in thread")
            elif not permissions.send_messages:
                raise RuntimeError("Cannot send in channel")
        except (discord.HTTPException, RuntimeError):
            await private_reply(interaction, "WHISPER OFFLINE // CHECK CHANNEL PERMISSIONS")
            return
        whisper_id = uuid.uuid4().hex
        with db_connect() as db:
            db.execute("INSERT INTO whispers(id,sender_id,channel_id,created_at,corrupt_at) VALUES (?,?,?,?,?)",
                       (whisper_id, interaction.user.id, channel.id, now, now+WHISPER_LIFETIME))
            remember_post(db, interaction.user.id, now)
        try:
            sent = await channel.send(
                f"**WHISPER // {safe_text(interaction.user.display_name)}**\n{safe_text(body)}\n"
                f"-# FADES IN 60s // {whisper_id}",
                allowed_mentions=discord.AllowedMentions.none(), suppress_embeds=True,
            )
        except discord.HTTPException:
            await private_reply(interaction, "WHISPER FAILED // RETRY LATER")
            return
        with db_connect() as db:
            db.execute("UPDATE whispers SET message_id=?,corrupt_at=? WHERE id=?",
                       (sent.id, time.time()+WHISPER_LIFETIME, whisper_id))
        await private_reply(interaction, "WHISPER SENT // 60s")


@bot.tree.command(name="privacy", description="Read how LwBnd handles your data.", guild=GUILD_OBJECT)
@app_commands.guild_only()
async def privacy(interaction: discord.Interaction):
    if interaction.guild_id != GUILD_ID:
        await private_reply(interaction, "ACCESS DENIED")
        return
    url = PRIVACY_URL if PRIVACY_URL.startswith("https://") else "[YOUR LINK — not configured]"
    await private_reply(interaction,
        "**LWBND // PRIVACY**\n"
        "Ordinary chat text is not saved; user IDs, XP, activity times, signal, rewards and active blocks are stored. "
        "Drops contain your submitted text and sender ID for 30 days; trusted moderators can identify senders in private logs. "
        "Whispers are public, signed with your display name and deleted after corruption; the bot stores only cleanup metadata. "
        "Messages may remain visible while the bot is offline or if Discord permissions fail. Other members can copy messages; "
        "backups may retain older data. Contact moderators for data deletion; future activity can create new records.\n"
        f"POLICY: {url}")


async def recover_sent_message(channel, created_at, marker):
    # If a process died between Discord accepting a send and SQLite recording
    # the ID, find the bot's own message using its unique marker.
    me = channel.guild.me
    if not me or not channel.permissions_for(me).read_message_history:
        raise RuntimeError("Cannot recover pending message without history access")
    after = datetime.datetime.fromtimestamp(created_at-2, datetime.timezone.utc)
    before = datetime.datetime.fromtimestamp(created_at+PENDING_GRACE, datetime.timezone.utc)
    async for message in channel.history(limit=None, after=after, before=before, oldest_first=True):
        if bot.user and message.author.id == bot.user.id and marker in message.content:
            return message
    return None


async def remove_drop(row, now):
    # Expired/failed drops immediately become inaccessible and lose body text.
    # Keep only a cleanup pointer until Discord confirms the log is gone.
    with db_connect() as db:
        db.execute("UPDATE drops SET body=NULL,state='purging' WHERE id=?", (row["id"],))
    if row["log_message_id"] is None and now-row["created_at"] < PENDING_GRACE:
        return
    try:
        channel = await mailbox_channel(row["log_channel_id"])
        if row["log_message_id"] is not None:
            await channel.get_partial_message(row["log_message_id"]).delete()
        else:
            message = await recover_sent_message(channel, row["created_at"], f"DROP LOG // {row['id']}")
            if message:
                await message.delete()
    except discord.NotFound:
        pass
    except (discord.HTTPException, RuntimeError) as exc:
        log.warning("Drop log cleanup delayed for %s: %s", row["id"], exc)
        return
    with db_connect() as db:
        db.execute("DELETE FROM drops WHERE id=?", (row["id"],))


async def expire_whisper(row, now):
    try:
        channel = await mailbox_channel(row["channel_id"])
        message_id = row["message_id"]
        if message_id is None:
            if now-row["created_at"] < PENDING_GRACE:
                return
            recovered = await recover_sent_message(channel, row["created_at"], f"FADES IN 60s // {row['id']}")
            if recovered is None:
                with db_connect() as db:
                    db.execute("DELETE FROM whispers WHERE id=?", (row["id"],))
                return
            message_id = recovered.id
            with db_connect() as db:
                db.execute("UPDATE whispers SET message_id=? WHERE id=?", (message_id, row["id"]))
        message = channel.get_partial_message(message_id)
        if row["purge_requested"]:
            await message.delete()
            log.info("Whisper purged // %s", row["id"])
        elif row["corruption_confirmed"] and row["delete_at"] is not None:
            if now < row["delete_at"]:
                return
            await message.delete()
            log.info("Whisper deleted // %s", row["id"])
        else:
            # PartialMessage.edit does not accept suppress in Discord.py 2.7.
            # The original send already disabled link previews.
            await message.edit(content="▓▒░", allowed_mentions=discord.AllowedMentions.none())
            # Persist only after Discord confirms the edit. The old text will
            # be retried if an edit fails or a restart happens mid-operation.
            with db_connect() as db:
                db.execute(
                    "UPDATE whispers SET delete_at=?,corruption_confirmed=1 WHERE id=?",
                    (time.time()+CORRUPT_LIFETIME, row["id"]),
                )
            log.info("Whisper corrupted // %s", row["id"])
            return
    except discord.NotFound:
        pass
    except (discord.HTTPException, RuntimeError) as exc:
        log.warning("Whisper cleanup delayed for %s: %s", row["id"], exc)
        return
    with db_connect() as db:
        db.execute("DELETE FROM whispers WHERE id=?", (row["id"],))


@tasks.loop(seconds=5)
async def mailbox_cleanup():
    if not ready:
        return
    # All writes are short synchronous SQLite transactions; no transaction is
    # held open during Discord requests. Lock prevents cleanup/post races.
    async with state_lock:
        now = time.time()
        with db_connect() as db:
            whispers = db.execute("SELECT * FROM whispers WHERE purge_requested=1 OR (corrupt_at<=? AND "
                                  "(corruption_confirmed=0 OR delete_at IS NULL OR delete_at<=?))", (now, now)).fetchall()
            drops = db.execute("SELECT * FROM drops WHERE created_at<=? OR state='purging' "
                               "OR (state='pending' AND created_at<=?)",
                               (now-DROP_LIFETIME, now-PENDING_GRACE)).fetchall()
            db.execute("DELETE FROM post_cooldowns WHERE last_post_at<=?", (now-POST_COOLDOWN,))
        for row in whispers:
            try:
                await expire_whisper(row, now)
            except Exception:
                log.exception("Unexpected failure cleaning whisper %s; will retry", row["id"])
        for row in drops:
            try:
                await remove_drop(row, now)
            except Exception:
                log.exception("Unexpected failure cleaning drop %s; will retry", row["id"])



# ---------------- MODERATION ----------------

def initialize_moderation():
    with db_connect() as db:
        db.execute("""
            CREATE TABLE IF NOT EXISTS blocked_members (
                user_id INTEGER PRIMARY KEY
            )
        """)


def is_blocked(user_id):
    with db_connect() as db:
        return db.execute(
            "SELECT 1 FROM blocked_members WHERE user_id=?", (user_id,)
        ).fetchone() is not None


def is_moderator(interaction):
    # Preserve the prior test-broadcast authorization: configured Mod role
    # or Discord Administrator. The extra approved Admin log role is not
    # granted destructive command access solely by its name or log access.
    return (
        ready
        and interaction.guild_id == GUILD_ID
        and isinstance(interaction.user, discord.Member)
        and (
            interaction.user.guild_permissions.administrator
            or any(role.id == MOD_ROLE_ID for role in interaction.user.roles)
        )
    )


async def moderation_target_allowed(interaction, member):
    if not is_moderator(interaction):
        await private_reply(interaction, "ACCESS DENIED // STAFF ONLY")
        return False
    if member.guild.id != GUILD_ID or member.bot:
        await private_reply(interaction, "INVALID MEMBER")
        return False
    return True


async def remove_reward_roles(member, names):
    # Use fresh member data in case a reward was granted just before this
    # command acquired the lock. Discord's REST lookup needs no member intent.
    try:
        current = await member.guild.fetch_member(member.id)
        role_ids = {roles_by_name[name].id for name in names if name in roles_by_name}
        owned = [role for role in current.roles if role.id in role_ids]
        if owned:
            await current.remove_roles(*owned, reason="lwbnd moderator data cleanup")
        return True
    except discord.NotFound:
        return True
    except discord.HTTPException:
        log.warning("Reward role cleanup failed for member %s", member.id)
        return False


def reset_member_progress(user_id):
    with db_connect() as db:
        # Preserve tuning redemption and its cooldown. Reset only the
        # progression and activity fields, so the bonus cannot be farmed.
        db.execute(
            "UPDATE users SET total_xp=0, signal=0, last_xp_at=0, "
            "last_signal_at=0, last_activity_at=0, decay_at=0 "
            "WHERE guild_id=? AND user_id=?",
            (GUILD_ID, user_id),
        )


@bot.tree.command(name="reset", description="Clear a member's XP, signal and level roles (staff only).", guild=GUILD_OBJECT)
@app_commands.describe(member="Member whose progression will be reset")
@app_commands.guild_only()
async def reset(interaction: discord.Interaction, member: discord.Member):
    if not await moderation_target_allowed(interaction, member):
        return
    await interaction.response.defer(ephemeral=True)
    async with state_lock:
        reset_member_progress(member.id)
        roles_removed = await remove_reward_roles(member, LEVEL_ROLES.values())
    status = "PROGRESS RESET // 0 XP // NO SIGNAL"
    if not roles_removed:
        status += " // LEVEL ROLE REMOVAL FAILED; CHECK ROLE HIERARCHY"
    await private_reply(interaction, status)


@bot.tree.command(name="block", description="Block a member from LwBnd activity and commands (staff only).", guild=GUILD_OBJECT)
@app_commands.describe(member="Member to block from LwBnd")
@app_commands.guild_only()
async def block(interaction: discord.Interaction, member: discord.Member):
    if not await moderation_target_allowed(interaction, member):
        return
    await interaction.response.defer(ephemeral=True)
    async with state_lock:
        with db_connect() as db:
            result = db.execute("INSERT OR IGNORE INTO blocked_members(user_id) VALUES (?)", (member.id,))
            added = result.rowcount == 1
    await private_reply(interaction, "SIGNAL BLOCKED" if added else "SIGNAL ALREADY BLOCKED")


@bot.tree.command(name="unblock", description="Restore a member's access to LwBnd (staff only).", guild=GUILD_OBJECT)
@app_commands.describe(member="Member to restore")
@app_commands.guild_only()
async def unblock(interaction: discord.Interaction, member: discord.Member):
    if not await moderation_target_allowed(interaction, member):
        return
    await interaction.response.defer(ephemeral=True)
    async with state_lock:
        with db_connect() as db:
            result = db.execute("DELETE FROM blocked_members WHERE user_id=?", (member.id,))
            removed = result.rowcount == 1
    await private_reply(interaction, "SIGNAL RESTORED" if removed else "SIGNAL ALREADY OPEN")


@bot.tree.command(name="removedrop", description="Remove a drop and its private log using the drop ID (staff only).", guild=GUILD_OBJECT)
@app_commands.describe(id="The ID shown by /pickup or in the private drop log")
@app_commands.guild_only()
async def removedrop(interaction: discord.Interaction, id: str):
    if not is_moderator(interaction):
        await private_reply(interaction, "ACCESS DENIED // STAFF ONLY")
        return
    drop_id = id.strip().strip("`").lower()
    if len(drop_id) != 32 or any(char not in "0123456789abcdef" for char in drop_id):
        await private_reply(interaction, "INVALID DROP ID")
        return
    await interaction.response.defer(ephemeral=True)
    async with state_lock:
        with db_connect() as db:
            row = db.execute("SELECT * FROM drops WHERE id=?", (drop_id,)).fetchone()
        if row is None:
            status = "DROP NOT FOUND"
        else:
            await remove_drop(row, time.time())
            with db_connect() as db:
                pending = db.execute("SELECT 1 FROM drops WHERE id=?", (drop_id,)).fetchone() is not None
            status = "DROP PURGED // LOG CLEANUP PENDING" if pending else "DROP REMOVED // LOG DELETED"
    await private_reply(interaction, status)


def erase_member_records(user_id):
    # Mark Discord records for cleanup before deleting the other data. The
    # pending records keep only what is needed to delete their messages/logs.
    with db_connect() as db:
        db.execute("UPDATE drops SET body=NULL,state='purging' WHERE sender_id=?", (user_id,))
        db.execute("UPDATE whispers SET purge_requested=1 WHERE sender_id=?", (user_id,))
        db.execute("DELETE FROM post_cooldowns WHERE user_id=?", (user_id,))
        db.execute("DELETE FROM blocked_members WHERE user_id=?", (user_id,))
        db.execute("DELETE FROM users WHERE guild_id=? AND user_id=?", (GUILD_ID, user_id))
        # Preserve the puzzle's claimed status without retaining the winner ID.
        db.execute("UPDATE broadcast_state SET winner=0 WHERE winner=?", (user_id,))
        drops = db.execute("SELECT * FROM drops WHERE sender_id=?", (user_id,)).fetchall()
        whispers = db.execute("SELECT * FROM whispers WHERE sender_id=?", (user_id,)).fetchall()
    return drops, whispers


@bot.tree.command(name="forget", description="Permanently erase member data, drops, logs and whispers (staff only).", guild=GUILD_OBJECT)
@app_commands.describe(member="Member whose LwBnd data will be erased")
@app_commands.guild_only()
async def forget(interaction: discord.Interaction, member: discord.Member):
    if not await moderation_target_allowed(interaction, member):
        return
    await interaction.response.defer(ephemeral=True)
    async with state_lock:
        now = time.time()
        drops, whispers = erase_member_records(member.id)
        for row in drops:
            try:
                await remove_drop(row, now)
            except Exception:
                log.exception("Forget cleanup delayed for drop %s", row["id"])
        for row in whispers:
            try:
                await expire_whisper(row, now)
            except Exception:
                log.exception("Forget cleanup delayed for whisper %s", row["id"])
        roles_removed = await remove_reward_roles(member, (*LEVEL_ROLES.values(), *OTHER_ROLES))
        with db_connect() as db:
            pending_drops = db.execute("SELECT count(*) FROM drops WHERE sender_id=?", (member.id,)).fetchone()[0]
            pending_whispers = db.execute("SELECT count(*) FROM whispers WHERE sender_id=?", (member.id,)).fetchone()[0]
    if pending_drops or pending_whispers:
        status = (
            f"PROGRESS ERASED // DISCORD CLEANUP PENDING: {pending_drops} LOG(S), "
            f"{pending_whispers} WHISPER(S); WILL RETRY"
        )
    else:
        status = "DATA FORGOTTEN // DROPS, LOGS AND WHISPERS CLEARED"
    if not roles_removed:
        status += " // REWARD ROLE REMOVAL FAILED; CHECK ROLE HIERARCHY"
    await private_reply(interaction, status)



# ---------------- STARTUP ----------------

@bot.event
async def on_ready():
    global ready
    ready = False
    initialize_database()
    initialize_broadcasts()
    initialize_mailbox()
    initialize_moderation()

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
        ready = True
        if not decay_signals.is_running():
            decay_signals.start()
        log.info("Stage 2 activity tracking enabled.")
        if not broadcast_scheduler.is_running():
            broadcast_scheduler.start()
        log.info("Stage 3 broadcast scheduler enabled.")
        if not mailbox_cleanup.is_running():
            mailbox_cleanup.start()
        log.info("Stage 4 drops and whispers enabled (whisper cleanup fix).")
        log.info("Stage 5 moderation enabled.")
        try:
            channel = await private_log_channel()
            log.info("DROP LOG READY // #%s (%s)", channel.name, channel.id)
        except (discord.HTTPException, RuntimeError) as exc:
            log.warning("DROP OFFLINE // %s", exc)
    except discord.Forbidden:
        log.exception(
            "Missing permissions. Check Manage Roles, View Channels, and role hierarchy."
        )
    except discord.HTTPException:
        log.exception("Discord API error during startup.")

    log.info("lwbnd online as %s.", bot.user)


if __name__ == "__main__":
    bot.run(TOKEN, log_handler=None)
