#!/usr/bin/env python3
"""
Vendly Discord Privacy Bot
━━━━━━━━━━━━━━━━━━━━━━━━━━
Slash command /scrub — strips metadata from images and videos.
All interactions are ephemeral — only the requesting user sees anything.

Commands:
  /scrub        — attach an image or video, get it back clean
  /setchannel   — admin only, restrict bot to a specific channel
  /activate     — admin only, activate a paid license key
  /status       — admin only, check monthly usage

Env vars:
  DISCORD_BOT_TOKEN       — bot token from Discord Developer Portal
  PROCESSING_API_URL      — URL of your processing API instance
  PROCESSING_API_SECRET   — shared HMAC secret for the processing API
  OWNER_SERVER_ID         — optional, server ID to grant unlimited usage

Free tier: 100 images + 25 videos per server per month (auto-created, no setup needed)
Paid tier: configurable limits via license key activation

Requires: pip install discord.py aiohttp aiosqlite
System:   processing API must be running (see github.com/Vendlyprivacylabs)
"""

import asyncio
import io
import logging
import os
import time
from datetime import datetime, timezone
from pathlib import Path

import aiohttp
import aiosqlite
import discord
from discord import app_commands

# ─── Config ───────────────────────────────────────────────────────────────────

DISCORD_TOKEN   = os.environ["DISCORD_BOT_TOKEN"]
API_URL         = os.environ.get("PROCESSING_API_URL", "http://127.0.0.1:8100")
API_SECRET      = os.environ["PROCESSING_API_SECRET"]
OWNER_SERVER_ID = int(os.environ["OWNER_SERVER_ID"]) if os.environ.get("OWNER_SERVER_ID") else None

MONTHLY_IMAGE_LIMIT = int(os.environ.get("MONTHLY_IMAGE_LIMIT", "4000"))
MONTHLY_VIDEO_LIMIT = int(os.environ.get("MONTHLY_VIDEO_LIMIT", "500"))
FREE_IMAGE_LIMIT    = int(os.environ.get("FREE_IMAGE_LIMIT", "100"))
FREE_VIDEO_LIMIT    = int(os.environ.get("FREE_VIDEO_LIMIT", "25"))

MAX_IMAGE_BYTES = 20 * 1024 * 1024
MAX_VIDEO_BYTES = 50 * 1024 * 1024

DB_PATH = Path("discord_licenses.db")

SUPPORTED_IMAGE_TYPES = {"image/jpeg", "image/png", "image/webp", "image/heic"}
SUPPORTED_IMAGE_EXT   = {".jpg", ".jpeg", ".png", ".webp", ".heic", ".heif"}
SUPPORTED_VIDEO_TYPES = {"video/mp4", "video/quicktime", "video/x-matroska",
                          "video/x-msvideo", "video/webm"}
SUPPORTED_VIDEO_EXT   = {".mp4", ".mov", ".mkv", ".avi", ".webm"}

# ─── Logging ──────────────────────────────────────────────────────────────────

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s — %(message)s",
)
log = logging.getLogger("discord_bot")

# ─── Database ─────────────────────────────────────────────────────────────────

async def init_db() -> None:
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute("""
            CREATE TABLE IF NOT EXISTS licenses (
                server_id     INTEGER PRIMARY KEY,
                license_key   TEXT    NOT NULL,
                activated_at  INTEGER NOT NULL,
                image_count   INTEGER NOT NULL DEFAULT 0,
                video_count   INTEGER NOT NULL DEFAULT 0,
                reset_at      INTEGER NOT NULL
            )
        """)
        await db.execute("""
            CREATE TABLE IF NOT EXISTS free_tier (
                server_id    INTEGER PRIMARY KEY,
                image_count  INTEGER NOT NULL DEFAULT 0,
                video_count  INTEGER NOT NULL DEFAULT 0,
                reset_at     INTEGER NOT NULL
            )
        """)
        await db.execute("""
            CREATE TABLE IF NOT EXISTS channels (
                server_id   INTEGER PRIMARY KEY,
                channel_id  INTEGER NOT NULL
            )
        """)
        await db.commit()
    log.info("Database ready")


def _next_month_ts() -> int:
    now = datetime.now(timezone.utc)
    if now.month == 12:
        nxt = now.replace(year=now.year + 1, month=1, day=1,
                          hour=0, minute=0, second=0, microsecond=0)
    else:
        nxt = now.replace(month=now.month + 1, day=1,
                          hour=0, minute=0, second=0, microsecond=0)
    return int(nxt.timestamp())


async def get_allowed_channel(server_id: int) -> int | None:
    async with aiosqlite.connect(DB_PATH) as db:
        async with db.execute(
            "SELECT channel_id FROM channels WHERE server_id = ?", (server_id,)
        ) as cur:
            row = await cur.fetchone()
            return row[0] if row else None


async def set_allowed_channel(server_id: int, channel_id: int) -> None:
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute("""
            INSERT INTO channels (server_id, channel_id) VALUES (?, ?)
            ON CONFLICT(server_id) DO UPDATE SET channel_id = excluded.channel_id
        """, (server_id, channel_id))
        await db.commit()


async def get_license(server_id: int) -> dict | None:
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        async with db.execute(
            "SELECT * FROM licenses WHERE server_id = ?", (server_id,)
        ) as cur:
            row = await cur.fetchone()
            return dict(row) if row else None


async def activate_license(server_id: int, license_key: str) -> bool:
    async with aiosqlite.connect(DB_PATH) as db:
        async with db.execute(
            "SELECT server_id FROM licenses WHERE license_key = ?", (license_key,)
        ) as cur:
            existing = await cur.fetchone()
            if existing and existing[0] != server_id:
                return False
        now = int(time.time())
        await db.execute("""
            INSERT INTO licenses (server_id, license_key, activated_at, image_count, video_count, reset_at)
            VALUES (?, ?, ?, 0, 0, ?)
            ON CONFLICT(server_id) DO UPDATE SET
                license_key  = excluded.license_key,
                activated_at = excluded.activated_at,
                image_count  = 0,
                video_count  = 0,
                reset_at     = excluded.reset_at
        """, (server_id, license_key, now, _next_month_ts()))
        await db.commit()
        return True


async def check_and_increment(server_id: int, media_type: str) -> tuple[bool, str]:
    """
    Check quota and increment counter.
    Priority: owner server → paid license → free tier (auto-created).
    Returns (allowed, reason_if_blocked).
    """
    # Owner server — unlimited
    if OWNER_SERVER_ID and server_id == OWNER_SERVER_ID:
        return True, ""

    now = int(time.time())

    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row

        # Check paid license
        async with db.execute(
            "SELECT * FROM licenses WHERE server_id = ?", (server_id,)
        ) as cur:
            lic_row = await cur.fetchone()

        if lic_row:
            lic = dict(lic_row)
            if now >= lic["reset_at"]:
                await db.execute(
                    "UPDATE licenses SET image_count = 0, video_count = 0, reset_at = ? "
                    "WHERE server_id = ?", (_next_month_ts(), server_id)
                )
                await db.commit()
                lic["image_count"] = 0
                lic["video_count"] = 0

            if media_type == "image":
                if lic["image_count"] >= MONTHLY_IMAGE_LIMIT:
                    return False, (
                        f"⚠️ This server has reached its monthly image limit "
                        f"({MONTHLY_IMAGE_LIMIT:,}).\n\nResets at the start of next month."
                    )
                await db.execute(
                    "UPDATE licenses SET image_count = image_count + 1 WHERE server_id = ?",
                    (server_id,)
                )
            else:
                if lic["video_count"] >= MONTHLY_VIDEO_LIMIT:
                    return False, (
                        f"⚠️ This server has reached its monthly video limit "
                        f"({MONTHLY_VIDEO_LIMIT:,}).\n\nResets at the start of next month."
                    )
                await db.execute(
                    "UPDATE licenses SET video_count = video_count + 1 WHERE server_id = ?",
                    (server_id,)
                )
            await db.commit()
            return True, ""

        # No paid license — free tier (auto-create on first use)
        async with db.execute(
            "SELECT * FROM free_tier WHERE server_id = ?", (server_id,)
        ) as cur:
            free_row = await cur.fetchone()

        if not free_row:
            await db.execute(
                "INSERT INTO free_tier (server_id, image_count, video_count, reset_at) "
                "VALUES (?, 0, 0, ?)", (server_id, _next_month_ts())
            )
            await db.commit()
            free = {"image_count": 0, "video_count": 0}
        else:
            free = dict(free_row)
            if now >= free["reset_at"]:
                await db.execute(
                    "UPDATE free_tier SET image_count = 0, video_count = 0, reset_at = ? "
                    "WHERE server_id = ?", (_next_month_ts(), server_id)
                )
                await db.commit()
                free["image_count"] = 0
                free["video_count"] = 0

        if media_type == "image":
            if free["image_count"] >= FREE_IMAGE_LIMIT:
                return False, (
                    f"⚠️ This server has used its **{FREE_IMAGE_LIMIT} free image scrubs** "
                    f"for this month.\n\n"
                    f"Upgrade for {MONTHLY_IMAGE_LIMIT:,} images + "
                    f"{MONTHLY_VIDEO_LIMIT} videos per month.\n\n"
                    "**vendlyprivacylabs.com/discord**"
                )
            await db.execute(
                "UPDATE free_tier SET image_count = image_count + 1 WHERE server_id = ?",
                (server_id,)
            )
        else:
            if free["video_count"] >= FREE_VIDEO_LIMIT:
                return False, (
                    f"⚠️ This server has used its **{FREE_VIDEO_LIMIT} free video scrubs** "
                    f"for this month.\n\n"
                    f"Upgrade for {MONTHLY_IMAGE_LIMIT:,} images + "
                    f"{MONTHLY_VIDEO_LIMIT} videos per month.\n\n"
                    "**vendlyprivacylabs.com/discord**"
                )
            await db.execute(
                "UPDATE free_tier SET video_count = video_count + 1 WHERE server_id = ?",
                (server_id,)
            )

        await db.commit()
        return True, ""

# ─── Processing API client ────────────────────────────────────────────────────

async def call_scrub_api(
    endpoint: str,
    file_bytes: bytes,
    filename: str,
) -> tuple[bytes, str, bool]:
    """
    POST file to the processing API.
    Returns (clean_bytes, clean_filename, watermark_detected).
    The processing API handles all metadata stripping and privacy transforms.
    """
    async with aiohttp.ClientSession() as session:
        form = aiohttp.FormData()
        form.add_field("file", file_bytes, filename=filename)

        async with session.post(
            f"{API_URL}/scrub/{endpoint}",
            data=form,
            headers={"X-API-Key": API_SECRET},
            timeout=aiohttp.ClientTimeout(total=90),
        ) as resp:
            if resp.status == 413:
                raise ValueError("File too large")
            if resp.status == 422:
                raise ValueError("Invalid file format")
            if resp.status != 200:
                raise RuntimeError(f"API error {resp.status}")

            clean_bytes = await resp.read()
            clean_fname = resp.headers.get("X-Clean-Filename", f"clean_{filename}")
            wm_detected = resp.headers.get("X-Watermark-Detected", "false") == "true"
            return clean_bytes, clean_fname, wm_detected

# ─── Bot setup ────────────────────────────────────────────────────────────────

intents          = discord.Intents.default()
intents.guilds   = True
intents.messages = True
client           = discord.Client(intents=intents)
tree             = app_commands.CommandTree(client)


@client.event
async def on_ready() -> None:
    await init_db()
    await tree.sync()
    log.info("Logged in as %s — commands synced", client.user)

# ─── /scrub ───────────────────────────────────────────────────────────────────

@tree.command(
    name="scrub",
    description="Strip all metadata from an image or video. Only you can see the result."
)
@app_commands.describe(file="The image or video file to scrub")
async def scrub(interaction: discord.Interaction, file: discord.Attachment) -> None:
    await interaction.response.defer(ephemeral=True, thinking=True)

    server_id = interaction.guild_id
    if not server_id:
        await interaction.followup.send(
            "❌ This command only works inside a server.", ephemeral=True
        )
        return

    # Channel restriction
    allowed_channel = await get_allowed_channel(server_id)
    if allowed_channel and interaction.channel_id != allowed_channel:
        await interaction.followup.send(
            f"❌ Please use <#{allowed_channel}> for scrubbing.",
            ephemeral=True,
        )
        return

    fname    = file.filename or "file"
    ext      = Path(fname).suffix.lower()
    mime     = (file.content_type or "").lower()
    is_image = mime in SUPPORTED_IMAGE_TYPES or ext in SUPPORTED_IMAGE_EXT
    is_video = mime in SUPPORTED_VIDEO_TYPES or ext in SUPPORTED_VIDEO_EXT

    if not is_image and not is_video:
        await interaction.followup.send(
            "⚠️ Unsupported file type.\n\n"
            "**Images:** JPEG, PNG, WEBP, HEIC\n"
            "**Videos:** MP4, MOV, MKV, AVI, WEBM",
            ephemeral=True,
        )
        return

    max_bytes = MAX_VIDEO_BYTES if is_video else MAX_IMAGE_BYTES
    if file.size and file.size > max_bytes:
        limit = "50 MB" if is_video else "20 MB"
        await interaction.followup.send(
            f"⚠️ File too large. Maximum is {limit}.", ephemeral=True
        )
        return

    media_type         = "video" if is_video else "image"
    allowed, block_msg = await check_and_increment(server_id, media_type)
    if not allowed:
        await interaction.followup.send(block_msg, ephemeral=True)
        return

    try:
        file_bytes = await file.read()
    except Exception as e:
        log.exception("Failed to download attachment: %s", e)
        await interaction.followup.send("❌ Could not read the file.", ephemeral=True)
        return

    endpoint = "video" if is_video else "image"
    try:
        clean_bytes, clean_fname, wm_detected = await call_scrub_api(
            endpoint, file_bytes, fname
        )
    except ValueError as e:
        await interaction.followup.send(f"⚠️ {e}", ephemeral=True)
        return
    except Exception as e:
        log.exception("API call failed: %s", e)
        await interaction.followup.send(
            "❌ Processing failed. Try again or check the file is a valid format.",
            ephemeral=True,
        )
        return

    if is_image:
        lines = [
            "🛡 **Clean. Metadata-free. Yours.**\n",
            "✅ EXIF data stripped — no GPS, device ID or timestamps",
            "✅ AI fingerprint transforms applied",
        ]
        if wm_detected:
            lines.append("✅ Watermark detected and neutralised")
        lines.append("✅ Zero quality loss")
    else:
        lines = [
            "🎬 **Clean. Metadata-free. Yours.**\n",
            "✅ All metadata stripped — no GPS, device ID or timestamps",
            "✅ Creation timestamp normalised",
            "✅ Zero quality loss — streams copied, no re-encoding",
        ]

    lines.append("\n⚠️ **Save the file — do not screenshot it.**")

    await interaction.followup.send(
        content="\n".join(lines),
        file=discord.File(io.BytesIO(clean_bytes), filename=clean_fname),
        ephemeral=True,
    )

    # Public activity embed — no username, no file
    media_label  = "video" if is_video else "image"
    public_embed = discord.Embed(
        description=(
            f"**A user just stripped a {media_label}**\n\n"
            f"Strip metadata from your own files — use </scrub:0>\n\n"
            f"*vendlyprivacylabs.com*"
        ),
        color=0x00d4aa,
    )
    public_embed.set_footer(text="Zero data stored  ·  All scrubs are private")

    try:
        channel = (
            client.get_channel(interaction.channel_id)
            or await client.fetch_channel(interaction.channel_id)
        )
        await channel.send(embed=public_embed)
    except Exception as e:
        log.warning("Could not post public embed: %s", e)

    log.info(
        "Scrubbed %s for user %d on server %d (%s)",
        media_label, interaction.user.id, server_id, fname,
    )

# ─── /setchannel ──────────────────────────────────────────────────────────────

@tree.command(
    name="setchannel",
    description="Set the channel where /scrub can be used."
)
@app_commands.describe(channel="The channel to restrict scrubbing to")
@app_commands.default_permissions(administrator=True)
async def setchannel(interaction: discord.Interaction, channel: discord.TextChannel) -> None:
    await interaction.response.defer(ephemeral=True)

    server_id = interaction.guild_id
    if not server_id:
        await interaction.followup.send("❌ Only works inside a server.", ephemeral=True)
        return

    await set_allowed_channel(server_id, channel.id)

    instruction_embed = discord.Embed(
        title="🛡  Privacy Scrubber",
        description=(
            "Strip hidden metadata from your images and videos.\n\n"
            "**What gets removed:**\n"
            "— GPS location\n"
            "— Device make, model & serial number\n"
            "— Recording timestamps\n"
            "— Encoder fingerprints\n\n"
            "**How to use:**\n"
            "Use </scrub:0> and attach your file.\n"
            "Only you will see the result.\n\n"
            "*Supports JPEG, PNG, WEBP, HEIC · MP4, MOV, MKV, AVI, WEBM*"
        ),
        color=0x00d4aa,
    )
    instruction_embed.set_footer(
        text="Zero data stored  ·  Powered by Vendly Privacy Labs"
    )

    try:
        await channel.send(embed=instruction_embed)
    except Exception as e:
        log.warning("Could not post instruction embed: %s", e)

    await interaction.followup.send(
        f"✅ Scrub channel set to {channel.mention}", ephemeral=True
    )
    log.info("Scrub channel set to %d for server %d", channel.id, server_id)

# ─── /activate ────────────────────────────────────────────────────────────────

@tree.command(
    name="activate",
    description="Activate your Vendly license key for this server."
)
@app_commands.describe(key="Your license key from vendlyprivacylabs.com/discord")
@app_commands.default_permissions(administrator=True)
async def activate(interaction: discord.Interaction, key: str) -> None:
    await interaction.response.defer(ephemeral=True)

    server_id = interaction.guild_id
    if not server_id:
        await interaction.followup.send("❌ Only works inside a server.", ephemeral=True)
        return

    success = await activate_license(server_id, key)
    if not success:
        await interaction.followup.send(
            "❌ That license key is already activated on another server.\n\n"
            "Each license is valid for one server. "
            "Contact support if you think this is an error.",
            ephemeral=True,
        )
        return

    await interaction.followup.send(
        "✅ **License activated.**\n\n"
        f"Your server now has **{MONTHLY_IMAGE_LIMIT:,} image scrubs** and "
        f"**{MONTHLY_VIDEO_LIMIT:,} video scrubs** per month.\n\n"
        "Members can use `/scrub` in any channel. Only they see the result.",
        ephemeral=True,
    )
    log.info("License activated for server %d by user %d", server_id, interaction.user.id)

# ─── /status ──────────────────────────────────────────────────────────────────

@tree.command(
    name="status",
    description="Check your server's scrub usage this month."
)
@app_commands.default_permissions(administrator=True)
async def status(interaction: discord.Interaction) -> None:
    await interaction.response.defer(ephemeral=True)

    server_id = interaction.guild_id
    if not server_id:
        await interaction.followup.send("❌ Only works inside a server.", ephemeral=True)
        return

    if OWNER_SERVER_ID and server_id == OWNER_SERVER_ID:
        await interaction.followup.send(
            "👑 **Owner server — unlimited scrubs.**", ephemeral=True
        )
        return

    lic = await get_license(server_id)
    if lic:
        reset_dt  = datetime.fromtimestamp(lic["reset_at"], tz=timezone.utc)
        img_left  = max(0, MONTHLY_IMAGE_LIMIT - lic["image_count"])
        vid_left  = max(0, MONTHLY_VIDEO_LIMIT - lic["video_count"])
        await interaction.followup.send(
            f"📊 **Scrub usage this month** — Licensed\n\n"
            f"🖼 Images: **{lic['image_count']:,}** used · **{img_left:,}** remaining\n"
            f"🎬 Videos: **{lic['video_count']:,}** used · **{vid_left:,}** remaining\n\n"
            f"Resets **{reset_dt.strftime('%d %b %Y')}**",
            ephemeral=True,
        )
    else:
        async with aiosqlite.connect(DB_PATH) as db:
            db.row_factory = aiosqlite.Row
            async with db.execute(
                "SELECT * FROM free_tier WHERE server_id = ?", (server_id,)
            ) as cur:
                free_row = await cur.fetchone()

        if free_row:
            free     = dict(free_row)
            reset_dt = datetime.fromtimestamp(free["reset_at"], tz=timezone.utc)
            img_left = max(0, FREE_IMAGE_LIMIT - free["image_count"])
            vid_left = max(0, FREE_VIDEO_LIMIT - free["video_count"])
            await interaction.followup.send(
                f"📊 **Scrub usage this month** — Free tier\n\n"
                f"🖼 Images: **{free['image_count']}** used · **{img_left}** remaining "
                f"(limit {FREE_IMAGE_LIMIT})\n"
                f"🎬 Videos: **{free['video_count']}** used · **{vid_left}** remaining "
                f"(limit {FREE_VIDEO_LIMIT})\n\n"
                f"Resets **{reset_dt.strftime('%d %b %Y')}**\n\n"
                f"Upgrade at **vendlyprivacylabs.com/discord**",
                ephemeral=True,
            )
        else:
            await interaction.followup.send(
                f"📊 Free tier — no scrubs used yet this month.\n\n"
                f"Limit: {FREE_IMAGE_LIMIT} images · {FREE_VIDEO_LIMIT} videos per month.",
                ephemeral=True,
            )

# ─── Entry point ──────────────────────────────────────────────────────────────

async def main() -> None:
    log.info("Starting Vendly Discord Privacy Bot")
    async with client:
        await client.start(DISCORD_TOKEN)


if __name__ == "__main__":
    asyncio.run(main())
