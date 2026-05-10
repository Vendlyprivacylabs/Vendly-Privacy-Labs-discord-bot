# Vendly Discord Privacy Bot

A Discord bot that strips all metadata from images and videos. Members use `/scrub` — only they see the result. No data stored.

**Live bot: [Add to your server](https://vendlyprivacylabs.com/discord)**  
**By [Vendly Privacy Labs](https://vendlyprivacylabs.com)**

---

## What it does

Strips hidden metadata from images and videos directly inside Discord. GPS coordinates, device make and model, serial numbers, timestamps — all removed. The scrubbed file is sent back as an ephemeral message visible only to the user who requested it. Nobody else in the server sees what was scrubbed.

---

## Commands

| Command | Who | Description |
|---|---|---|
| `/scrub` | Everyone | Attach a file, get it back clean. Ephemeral — only you see it. |
| `/setchannel` | Admins | Restrict `/scrub` to a specific channel. Posts instruction embed. |
| `/activate` | Admins | Activate a paid license key for higher monthly limits. |
| `/status` | Admins | Check monthly usage and remaining quota. |

---

## Zero storage architecture

```
User runs /scrub + attaches file
          │
          ▼
   File downloaded to
   processing API (RAM only)
          │
          ▼
   Metadata stripped
   File processed
          │
          ▼
   Clean file returned
   to user (ephemeral)
          │
          ▼
   Original deleted immediately
   Nothing retained
```

The bot itself never stores files. All processing is handled by the API, which deletes temp files in a `finally` block — even if the process crashes.

The public channel only ever sees:

```
A user just stripped an image
Strip metadata from your own files — /scrub
```

No username. No file. No identifying information.

---

## How it works

The bot calls a shared processing API for all scrubbing. The API handles:
- Image metadata strip + privacy transforms
- Video metadata strip via ffmpeg

The bot itself contains no processing logic — it's purely the Discord interface. This means the scrubbing pipeline can be updated independently without redeploying the bot.

---

## Free tier

Each server gets a free monthly allowance with no setup or payment required:

| Type | Free limit |
|---|---|
| Images | 100 per month |
| Videos | 25 per month |

The free tier is created automatically on first use. When a server hits the limit they see an upgrade message. Limits reset on the 1st of each month.

---

## Self-hosting

### Requirements

- Python 3.10+
- A Discord bot token from [Discord Developer Portal](https://discord.com/developers/applications)
- A running instance of the [Vendly Processing API](https://github.com/Vendlyprivacylabs)

### Install

```bash
git clone https://github.com/Vendlyprivacylabs/Vendly-Privacy-Labs-discord-bot
cd Vendly-Privacy-Labs-discord-bot
pip install -r requirements.txt
```

### Configure

Create a `.env` file:

```
DISCORD_BOT_TOKEN=your_bot_token_here
PROCESSING_API_URL=http://127.0.0.1:8100
PROCESSING_API_SECRET=your_api_secret_here
OWNER_SERVER_ID=your_server_id_here

# Optional — override default limits
MONTHLY_IMAGE_LIMIT=4000
MONTHLY_VIDEO_LIMIT=500
FREE_IMAGE_LIMIT=100
FREE_VIDEO_LIMIT=25
```

### Discord bot setup

1. Go to [Discord Developer Portal](https://discord.com/developers/applications)
2. New Application → Bot → Reset Token → copy token
3. OAuth2 → URL Generator → scopes: `bot` + `applications.commands`
4. Bot permissions: `Send Messages`, `Embed Links`, `Attach Files`
5. Copy the generated URL and add the bot to your server

### Run

```bash
python bot.py
```

### First-time setup in Discord

After adding the bot, an admin should run `/setchannel #your-channel` to:
- Restrict `/scrub` to that channel only
- Post the instruction embed so members know how to use it

---

## License

MIT — free to use, modify and self-host.

---

*Part of the [Vendly Privacy Labs](https://vendlyprivacylabs.com) open source toolkit.*
