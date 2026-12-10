# Seris — Discord AI Companion

Seris is an AI companion for Discord. You talk to her like a person, not a command bot. She:

- answers when you **@mention** her or **reply** to one of her messages in a server (DMs are off for everyone except user `889978165055873134`)
- keeps the **recent conversation** in mind and tells different people apart in a busy channel
- builds a **long-term memory profile for each person** (preferences, things you've shared, recurring topics, how your friendship is going), stored permanently in SQLite
- has a **personality you can edit** in plain text files, with no coding needed
- **joins voice channels** and talks out loud using **ElevenLabs** voices

This guide assumes you're doing everything **from an iPhone**. Each step is labelled:

| Label | Meaning |
|---|---|
| ✅ **Done in GitHub** | Already in this repository. Nothing for you to do. |
| 📱 **You do this** | A step on an external website (Discord, LiteRouter, ElevenLabs, FadeHost). |

---

## Contents

1. [What's already done](#1-whats-already-done-in-github)
2. [Create the Discord bot](#2-create-the-discord-bot--you-do-this)
3. [Get the LiteRouter API details](#3-get-your-literouter-details--you-do-this)
4. [Get the ElevenLabs details](#4-get-your-elevenlabs-details--you-do-this)
5. [Deploy on FadeHost](#5-deploy-on-fadehost--you-do-this)
6. [Persistent storage (/data)](#6-persistent-storage-data--important)
7. [Environment variables reference](#7-environment-variables-reference)
8. [Using Seris](#8-using-seris)
9. [Check that memory survives restarts](#9-check-that-memory-survives-restarts)
10. [Back up and restore memories](#10-back-up-and-restore-memories)
11. [Personalities](#11-personalities)
12. [Troubleshooting](#12-troubleshooting)
13. [How it works (architecture)](#13-how-it-works)
14. [What was tested and what wasn't](#14-what-was-tested-and-what-wasnt)

---

## 1. What's already done (in GitHub)

✅ All of this is already in the repository:

- The complete bot (`bot/` folder): Discord chat, slash commands, LiteRouter AI client, SQLite memory, ElevenLabs speech, real voice-channel playback
- The default personality, Seris (`config/personalities/seris.toml`), modelled on **syr**, the original inspiration: lowercase, deadpan, smug, calls people "babe", playfully contemptuous, but gives accurate, detailed answers to real questions. There's also an example alternative called Noct
- `requirements.txt`, the list of Python packages the host installs
- `main.py`, the startup file to point the hosting panel at
- `start.sh` (an optional launcher script) and a `Dockerfile` for hosts that build from one
- `.env.example`, a list of every setting with placeholder values (no real secrets)
- Backup, restore and diagnostic scripts in `scripts/`
- Automated tests in `tests/`

---

## 2. Create the Discord bot (📱 You do this)

Use Safari. The Discord Developer Portal works on a phone, but it's easier if you tap **aA → Request Desktop Website**.

1. Go to **https://discord.com/developers/applications** and log in.
2. Tap **New Application**, name it **Seris**, accept the terms and tap **Create**.
3. In the left menu (tap ☰ if you don't see it), open **Bot**.
4. Under **Token**, tap **Reset Token**, confirm and **Copy** the token.
   - Paste it into the Notes app for now. You'll put it into FadeHost as `DISCORD_TOKEN`.
   - ⚠️ Treat this like a password. Never post it anywhere or commit it to GitHub. If it leaks, tap Reset Token again.
5. On the same **Bot** page, scroll to **Privileged Gateway Intents** and turn on:
   - ✅ **Message Content Intent** (required: Seris needs to read messages that mention her)
   - Presence Intent and Server Members Intent can stay **off**.
   - Tap **Save Changes**.
6. Optional: on the same page, turn **Public Bot** off so only you can add Seris to servers.

### Invite the bot to your server

7. Open **OAuth2** in the left menu, then **URL Generator**.
8. Under **Scopes**, tick **`bot`** and **`applications.commands`**.
9. Under **Bot Permissions**, tick:
   - View Channels
   - Send Messages
   - Send Messages in Threads
   - Read Message History
   - Embed Links
   - Attach Files
   - Add Reactions
   - Use Slash Commands
   - **Connect** (voice)
   - **Speak** (voice)
10. Copy the **Generated URL** at the bottom, open it in Safari, pick your server and tap **Authorize**.

### Get your own user ID (optional, for owner-only commands)

11. In the Discord app: **Settings → Advanced → Developer Mode: on**.
12. Tap your profile picture, then **⋯ → Copy User ID**. You can use this as `BOT_OWNER_IDS`. If you skip this, the bot automatically treats the application's owner as the owner.
13. To get a server ID for `DEV_GUILD_ID`, long-press the server icon and tap **Copy Server ID**. With this set, slash commands appear in that server instantly instead of after a delay.

---

## 3. Get your LiteRouter details (📱 You do this)

Seris works with any **OpenAI-compatible** API. You need three values from your LiteRouter account dashboard or docs:

| Variable | What it is | Where to find it |
|---|---|---|
| `LITEROUTER_API_KEY` | Your secret API key | API keys section of the LiteRouter dashboard |
| `LITEROUTER_BASE_URL` | The API address, usually ending in `/v1` | LiteRouter docs ("base URL" / "OpenAI-compatible endpoint") |
| `LITEROUTER_MODEL` | The model name exactly as LiteRouter lists it | LiteRouter models page |

> ⚠️ I couldn't check LiteRouter's documentation while building this, so no base URL is guessed or hard-coded. Copy it exactly from LiteRouter. The bot calls `<LITEROUTER_BASE_URL>/chat/completions`. If you accidentally paste the full `/chat/completions` address, the bot trims it for you.

**Picking a model:** a chat model that's good at role-play and casual conversation works best. If the model you pick rejects the `frequency_penalty`/`presence_penalty` settings, the bot notices and switches them off on its own. You can also set `AI_SEND_PENALTIES=false`.

Optional: set `MEMORY_MODEL` to a cheaper or faster model for the background job that writes memory notes.

---

## 4. Get your ElevenLabs details (📱 You do this)

1. Sign up at **https://elevenlabs.io**.
2. Tap your profile, then **API Keys → Create API key**. Copy it as `ELEVENLABS_API_KEY`.
   - If the key has permission settings, allow **Text to Speech** and **Voices (read)**.
3. Open **Voices**, pick a voice (or add one from the Voice Library to My Voices), open its menu and choose **Copy voice ID**. That's `ELEVENLABS_VOICE_ID`.

Without these two values, Seris still chats in text and the voice commands explain that voice isn't set up.

Usage note: ElevenLabs charges per character spoken, and free plans have a small monthly allowance. `TTS_MAX_CHARS` (default 1200) caps how much of one reply gets spoken. The full reply is always posted in text.

---

## 5. Deploy on FadeHost (📱 You do this)

> **Please read:** I couldn't open FadeHost's website or panel while building this, so I can't confirm their exact menu names or which features the free plan includes. The steps below describe what a Python bot needs from **any** host and the usual places to find each setting. Wherever a step says "check", look in the FadeHost panel or ask FadeHost support. Nothing here claims a deployment has succeeded. Check it yourself using the steps in section 9.

### What the host needs to provide

| Requirement | Why |
|---|---|
| **Python 3.11 or newer** (3.12 recommended) | The code uses Python's built-in TOML reader (`tomllib`) |
| Running `pip install -r requirements.txt` | Installs discord.py with voice support |
| Startup file **`main.py`** (or the command `python main.py`) | Starts the bot |
| **Environment variables** (sometimes called "startup variables") | Your tokens and keys |
| A **persistent folder** for the database | Permanent memory (see section 6) |
| **FFmpeg** installed | Playing audio in voice channels |
| Auto-restart on crash, if offered | Keeps Seris online |

### Step by step

1. **Create a server or app** in FadeHost and choose the **Python** (or "Discord bot – Python") type. If you get to choose a Python version, pick **3.12**.
2. **Connect the GitHub repository.** Check the panel for a "Git", "GitHub", "Repository" or "Startup → Git Repo Address" option.
   - Repository URL: `https://github.com/CJFabro8/discord-ai-something-`
   - Branch: whichever branch holds this code. It's on `claude/seris-discord-ai-8cauan` until you merge it into `main`.
   - **Private repository?** Most panels ask for a GitHub username and a **personal access token** in that case. On GitHub: Settings → Developer settings → Personal access tokens → Fine-grained → read-only access to **this repo's Contents**. Never use your GitHub password.
   - **Auto-update / git pull on start:** if the panel offers it, turn it on so new commits deploy when you restart.
   - **No GitHub option?** Use the panel's **File Manager** to upload the project files instead: download the repo as a ZIP from GitHub, upload it, then unzip it in the panel.
3. **Startup file or command.** Set the startup/main file to **`main.py`**. If the panel asks for a full command instead, use `python main.py` (or `python3 main.py`). If dependencies aren't installed automatically, use `bash start.sh`, which installs `requirements.txt` and then starts the bot.
4. **Requirements file.** If the panel has a "Requirements file" field, enter `requirements.txt`. Many Python setups also have an "Additional Python packages" field. Leave it empty.
5. **Environment variables.** Add each variable from section 7 in the panel's Variables / Environment / Startup area. Paste values with no quotes and no spaces around them.
6. **Persistent storage.** Follow section 6 *before* the first start.
7. **Auto-restart.** If the panel has a "restart on crash" or "auto restart" setting, turn it on. The bot also restarts itself after unexpected errors. It exits on purpose for problems that need you to fix something (exit codes are listed in section 12).
8. **Start** the server and open the **Console**. You should see something like:
   ```
   Seris v1.0.0 starting ...
   Database: /data/seris.db
   Created database schema v1 at /data/seris.db      (first start only)
   Loaded 2 personalities: noct, seris
   Synced 8 global slash commands
   Logged in as Seris#1234 ...
   ```
9. In Discord, type `@Seris hi`. Slash commands can take a few minutes to appear the first time, or appear instantly if you set `DEV_GUILD_ID`.

### FFmpeg

Voice playback needs the `ffmpeg` program on the server. Run `python scripts/check_setup.py` in the panel console (if it has one), or look at the startup log: it warns `FFmpeg was not found` if it's missing. If it's missing:
- Check whether FadeHost offers a Python image or egg that includes FFmpeg, or a setting for extra system packages, or ask their support.
- If you can upload files, a static FFmpeg build (Linux x86-64 "static" binary) can go in the project folder. Set `FFMPEG_PATH` to its full path, and make sure it's executable.
- Text chat and memory work without FFmpeg. Only voice playback needs it.
- **Listening** also needs `libopus` (package `libopus0`). Check for it the same way.

### RAM

The bot uses roughly **50 MB** of RAM when idle in testing, plus a little more while speaking (FFmpeg runs only while audio plays). It doesn't load any machine-learning models. Memory search uses SQLite's built-in full-text index.

---

## 6. Persistent storage (/data) — IMPORTANT

All of Seris's memories live in **one SQLite file**, by default **`/data/seris.db`**.

- The database is **never** stored in the GitHub repository (`.gitignore` blocks `*.db`).
- On first start the bot **creates the database and all tables automatically**.
- On every start it checks that `/data` **exists and is writable**. If not, it **refuses to start** and prints a clear `STORAGE ERROR` explaining what to fix. It never quietly switches to temporary storage, because that would silently lose memories.

### What you need to do (📱 You do this)

Hosts differ, and **I could not check how FadeHost handles storage**, so first find out which of these applies:

1. **The host offers a persistent volume or mount.** Create or attach one and set its mount path to **`/data`**. Keep `DATABASE_PATH=/data/seris.db` (the default).
2. **There's no `/data` but the server's own files folder is persistent.** For example, on many game-panel-style hosts everything under the server's home folder survives restarts. Use a folder **outside the code folder that git updates**, or at least one git never touches:
   - Create a folder such as `seris-data` with the panel's File Manager.
   - Set `DATABASE_PATH` to its **full path**, for example `/home/container/seris-data/seris.db`. The console's startup error shows the paths the bot sees, which helps you work this out.
   - ⚠️ If the panel's "reinstall" or "redeploy from git" **wipes the whole folder**, this is not safe. Ask FadeHost support: *"Which directory is preserved across restarts, reinstalls and git redeploys?"*
3. **Docker-based hosting.** Mount a volume at `/data`. The Dockerfile already declares `VOLUME /data`.

If the database ends up inside the code folder, the bot logs a warning at startup, because redeploying from GitHub might delete it.

**Don't assume a GitHub deploy keeps your data.** Run the restart test in section 9 once, after setting this up.

### Technical details

- WAL journal mode, `busy_timeout` of 30 seconds, and explicit `BEGIN IMMEDIATE` transactions for every write.
- One database connection on a dedicated worker thread. Database work never blocks Discord's event loop, and the bot's own writes can't lock each other.
- Indexes on channel history, per-user messages and per-user memories, plus a full-text index on memories.
- Recent chat history is capped per channel (`HISTORY_RETENTION_PER_CHANNEL`, default 1000 messages), so the file doesn't grow forever. **Long-term memories are never pruned automatically.**
- Automatic backups go to `/data/backups/` every 24 hours, keeping the last 7 (`BACKUP_INTERVAL_HOURS`, `BACKUP_KEEP`).

---

## 7. Environment variables reference

Set these in the FadeHost panel. **Never** put real values in GitHub. `.env.example` shows the format.

### Required

| Variable | Example | Notes |
|---|---|---|
| `DISCORD_TOKEN` | `MTE…` | From the Developer Portal → Bot → Reset Token |
| `LITEROUTER_API_KEY` | `sk-…` | Your LiteRouter key |
| `LITEROUTER_BASE_URL` | `https://…/v1` | From LiteRouter's docs |
| `LITEROUTER_MODEL` | *model name* | Exactly as LiteRouter lists it |
| `ELEVENLABS_API_KEY` | `sk_…` | Needed for voice |
| `ELEVENLABS_VOICE_ID` | `21m00Tcm4TlvDq8ikWAM` | Needed for voice |

### Optional

| Variable | Default | What it does |
|---|---|---|
| `DATABASE_PATH` | `/data/seris.db` | Where the memory database lives (must be persistent) |
| `BACKUP_DIR` | `<database folder>/backups` | Where automatic backups go |
| `BACKUP_KEEP` | `7` | How many automatic backups to keep (`0` turns them off) |
| `BACKUP_INTERVAL_HOURS` | `24` | How often to back up (`0` turns it off) |
| `BOT_OWNER_IDS` | *(app owner)* | Comma-separated user IDs allowed to run `/memory backup` and toggle maintenance |
| `HUSBAND_USER_IDS` | `889978165055873134` | Who can use `husband mode on/off` |
| `GOSSIP_GUILD_IDS` | — | Server(s) where Seris may talk about drama and other servers |
| `GOSSIP_USER_IDS` | `889978165055873134` | User(s) she'll gossip with in DMs |
| `DM_ALLOWED_USER_IDS` | `889978165055873134` | The only user(s) Seris answers in DMs; everyone else is ignored |
| `CONTROL_USER_IDS` | `889978165055873134` | Who can remote-control her (DM commands / panel) |
| `CONTROL_PANEL_TOKEN` | — | Password for the web control panel (panel is off without it) |
| `CONTROL_PANEL_PORT` | *(SERVER_PORT / PORT)* | Port for the web control panel |
| `STORY_ALLOW_MATURE` | `false` | Allow 🔞 mature narrator presets in the panel's Story tab (adults-only, private) |
| `OBSERVE_RETENTION_DAYS` | `14` | How long raw server messages are kept |
| `DIGEST_RETENTION_DAYS` | `180` | How long server diary entries are kept |
| `DIGEST_MIN_MESSAGES` | `25` | New messages needed before a server gets a new diary entry (or 6 hours with at least 5) |
| `MAINTENANCE_USER_IDS` | `889978165055873134` | Extra users (besides owners) who can use `seris maintenance on/off` |
| `DEV_GUILD_ID` | — | A server ID where slash commands update instantly |
| `CHAT_CHANNEL_IDS` | — | Channel IDs where Seris answers **every** message, with no mention needed |
| `DEFAULT_PERSONALITY` | `seris` | The personality file used by default |
| `MEMORY_MODEL` | same as `LITEROUTER_MODEL` | Model used to write memory notes |
| `AI_TEMPERATURE` | `0.85` | Creativity (a personality file can override this) |
| `AI_MAX_TOKENS` | `600` | Maximum reply length |
| `AI_TIMEOUT_SECONDS` | `60` | How long to wait for the AI |
| `AI_MAX_CONCURRENCY` | `3` | Maximum AI requests at once |
| `AI_SEND_PENALTIES` | `true` | Send anti-repetition penalties |
| `AI_FREQUENCY_PENALTY` / `AI_PRESENCE_PENALTY` | `0.4` / `0.3` | Anti-repetition strength |
| `ELEVENLABS_MODEL` | `eleven_multilingual_v2` | `eleven_flash_v2_5` is faster and cheaper |
| `ELEVENLABS_STABILITY` | `0.55` | 0–1. Higher = steadier, flatter delivery (good for deadpan); lower = more emotional and varied |
| `ELEVENLABS_SIMILARITY` | `0.8` | 0–1. How closely it sticks to the original voice |
| `ELEVENLABS_STYLE` | `0.1` | 0–1. Exaggerates the voice's style; keep low (0–0.2) for natural speech |
| `ELEVENLABS_SPEED` | `1.0` | 0.7–1.2. Speaking speed (0.9 = more relaxed) |
| `ELEVENLABS_OUTPUT_FORMAT` | `mp3_44100_128` | Audio format requested from ElevenLabs |
| `TTS_MAX_CHARS` | `1200` | Maximum characters spoken per reply |
| `TTS_CHUNK_CHARS` | `400` | Long replies are spoken in chunks of this size |
| `TTS_MAX_CONCURRENCY` | `1` | Speech generations at once (saves RAM and credits) |
| `HISTORY_MESSAGES` | `20` | Recent messages sent to the AI as context |
| `HISTORY_CHAR_BUDGET` | `8000` | Character limit for that context |
| `HISTORY_RETENTION_PER_CHANNEL` | `1000` | Recent-history rows kept per channel |
| `MEMORY_TOP_K` | `8` | Long-term memories included per reply |
| `MEMORY_MAX_PER_USER` | `400` | Most long-term memories kept per person (least important/least used are dropped first; `0` = no limit) |
| `MEMORY_MIN_IMPORTANCE` | `3` | Minimum importance (1–5) for auto-saved memories |
| `MEMORY_EXTRACT_EVERY` | `3` | Look for new memories every N messages per person |
| `USER_COOLDOWN_SECONDS` | `2` | Anti-spam delay per person |
| `VOICE_IDLE_TIMEOUT_SECONDS` | `1800` | Leave voice after this long with nothing said (`0` = never). Seris always leaves after about a minute alone in the channel |
| `LISTEN_ENABLED` | `true` | Let Seris hear the allowed user's mic in voice |
| `LISTEN_USER_IDS` | `889978165055873134` | Whose voice she listens to (everyone else is ignored) |
| `LISTEN_REQUIRE_NAME` | `false` | Only reply when you say her name |
| `LISTEN_SILENCE_SECONDS` | `0.7` | Pause length that ends a sentence (lower = faster replies) |
| `VOICE_STREAMING` | `true` | Start speaking the first sentence before the whole reply is written |
| `VOICE_TTS_MODEL` | `eleven_flash_v2_5` | ElevenLabs model for speech in calls (fastest) |
| `VOICE_MAX_TOKENS` | `220` | Maximum reply length in calls |
| `VOICE_REPLY_COOLDOWN_SECONDS` | `1.0` | After she stops talking, how long to wait before taking the next voice request |
| `LISTEN_THRESHOLD` | `350` | Mic loudness needed to count as speech |
| `STT_MODEL` | `scribe_v1` | ElevenLabs speech-to-text model |
| `STT_LANGUAGE` | `en` | Voice transcription language (`auto` to detect) |
| `REPLY_LANGUAGE` | `English` | Language she always replies in unless asked otherwise |
| `VISION_ENABLED` | `true` | Let her look at images and screen snapshots |
| `VISION_MODEL` | same as `LITEROUTER_MODEL` | A vision-capable model for images |
| `SCREEN_WEBHOOK_IDS` | — | Webhook ID(s) the screen-watch script posts with |
| `SCREEN_OWNER_IDS` | `889978165055873134` | Whose screen it is (their turns include the latest snapshot) |
| `SCREEN_MIN_INTERVAL_SECONDS` | `20` | Minimum time between screen comments |
| `SCREEN_CONTEXT_SECONDS` | `120` | How long a snapshot counts as "what's on screen now" |
| `MEDIA_ENABLED` | `true` | Allow songs and sound effects |
| `MUSIC_DEFAULT_SECONDS` | `30` | Song length when none is asked for |
| `MUSIC_MAX_SECONDS` | `120` | Longest song allowed |
| `MEDIA_COOLDOWN_SECONDS` | `30` | Per-person wait between songs/sound effects (`0` = none) |
| `FFMPEG_PATH` | *(auto)* | Full path to `ffmpeg` if it isn't on PATH |
| `TEMP_AUDIO_DIR` | `/tmp/seris-audio` | Scratch folder for audio (cleaned automatically) |
| `PERSONALITIES_DIR` | `config/personalities` | Where personality files are loaded from |
| `LOG_LEVEL` | `INFO` | `DEBUG` for more detail |

Secrets are never printed. The logger hides the token and keys even if an error message contains them.

---

## 8. Using Seris

### Talking

- **Mention her:** `@Seris what should I watch tonight?`
- **Reply** to any of her messages to continue the thread.
- **DMs are disabled.** Seris only works inside servers. DMs and slash commands sent to her in DMs are ignored (slash commands reply "I only work inside servers"). The **only exception** is user `889978165055873134` (`DM_ALLOWED_USER_IDS`), who can still DM her normally. Anything she learns in those DMs is marked private 🔒 and **never** used in servers.
- Several people can talk to her in the same channel. Each person has their own memories and relationship.

### Voice messages, songs and sound effects

Anyone in a server can ask in normal chat (mention or reply to her), or use the slash commands:

| Ask her… | Or use | What you get |
|---|---|---|
| "send me a voice message", "send a vm saying goodnight", "let me hear your voice" | `/voicemessage` | A **real Discord voice message** (the playable waveform bubble) in her ElevenLabs voice |
| "make a song about my cat", "write me a lofi beat", "sing me something", "make a 60 second rap about…" | `/song` | An MP3 song from **ElevenLabs Music**, with a short in-character caption |
| "make a sound effect of a door creaking" | `/sfx` | An MP3 from **ElevenLabs Sound Effects** |

- Song length: say it ("a 45 second song") or use `/song seconds:`. The default is 30 seconds, capped at `MUSIC_MAX_SECONDS` (120).
- To protect your ElevenLabs credits, songs and sound effects have a per-person cooldown (`MEDIA_COOLDOWN_SECONDS`, default 30). Bot owners skip it, and `0` turns it off. Voice messages have no cooldown.
- Music and sound effects use your existing ElevenLabs key, but your **ElevenLabs plan must include them**. If it doesn't, she says so in chat.
- ElevenLabs applies its own content rules. For example, it refuses prompts that name real artists or copyrighted lyrics and suggests an alternative prompt, which she passes on. The bot can't override that.
- Voice messages need FFmpeg (already needed for voice).

### Images and "watching your screen"

**Images:** post a screenshot or photo when you mention or reply to Seris (or reply to an image while mentioning her) and she'll look at it and respond. This needs a **vision-capable model**: set `VISION_MODEL` to one if your main `LITEROUTER_MODEL` can't read images. If the model rejects images, she says she can't see them, and the log tells you to set `VISION_MODEL`.

**Screenshare:** ⚠️ Discord does **not** let bots watch Go Live / screenshare video. The only workarounds use user-account "self-bots", which break Discord's rules and can get accounts banned, so this project doesn't do that. Instead, a small script on your PC sends her snapshots of your screen:

1. 📱/💻 In Discord, open the channel where she should comment, then **Edit Channel → Integrations → Webhooks → New Webhook → Copy Webhook URL**.
2. The webhook ID is the number in that URL after `/webhooks/`. Set it in FadeHost as `SCREEN_WEBHOOK_IDS`, then restart the bot. Also give the bot **Manage Messages** in that channel so it can delete the snapshots after reading them.
3. 💻 On your PC (needs Python): download `tools/screen_watch.py` from this repo, run `pip install mss pillow`, then run
   `python screen_watch.py --webhook "PASTE_WEBHOOK_URL"`
4. Whenever your screen changes (at most every 8 seconds), a snapshot is sent. Seris comments on anything notable, out loud too if she's in your voice channel, and stays quiet when nothing interesting is happening. When you talk to her by text or mic, she also sees your current screen, so "what do you think of this?" works.
5. Press Ctrl+C in that window to stop.

Keep the webhook URL private; anyone with it can post in that channel. Only snapshots from the webhook IDs you list are treated as your screen. Each snapshot costs a vision-model request, so use `--interval` or `SCREEN_MIN_INTERVAL_SECONDS` to slow it down.

### Language

Seris always replies in **English** (`REPLY_LANGUAGE`) unless someone asks for another language. Voice transcription is also locked to English (`STT_LANGUAGE=en`), which stops short or mumbled clips from being misheard as another language. Set `STT_LANGUAGE=auto` to let it detect the language.

### Her bond with you (grows over time)

She doesn't start out in love with you. Every message you send her (text or voice) adds a point, up to 60 a day. Each stage needs **both** enough points and enough days since you started:

| Stage | Needs | How she is with you |
|---|---|---|
| Warming up | from the start | Loyal and won't trash you, otherwise treats you like a regular she's starting to like; no "babe"; deflects flirting |
| Friends | 40 pts + 1 day | Warmer, backs you up quicker, still casual |
| Close | 150 pts + 4 days | You're clearly her favourite (she'd never say so); calls you babe now and then; flustered by flirting |
| Has feelings | 400 pts + 10 days | Feelings that show in her dry way: babe, openly on your side, a bit possessive, flirts back |

**Husband mode** still overrides this (married) whenever you turn it on. The control panel shows the current stage under Switches → *Bond with you*. The Story narrator follows the same stage.

### Loyalty to her creator

User `889978165055873134` (everyone in `HUSBAND_USER_IDS` and `BOT_OWNER_IDS`) is always treated as her **creator**, whoever she's talking to. He's only her **husband** while `husband mode on` is active; otherwise she won't call him her husband or act romantic with him. She won't roast, mock, embarrass or make sexual jokes about him to anyone, takes his side when people bait her, and never speculates about his deleted messages. She recognises him by his server nickname, display name and username. Her attitude is still for everyone else.

### Remote control: talk as Seris (user `889978165055873134` only)

**Option 1: DM her (works now, nothing to install).** Commands:

| DM her | What happens |
|---|---|
| `say <channel> <text>` | Posts `<text>` as Seris in that channel |
| `vc <text>` | She says `<text>` out loud in the voice channel she's in |
| `vm <channel> <text>` | Sends `<text>` as a voice message in her voice |
| `ask <channel> <topic>` | She writes and posts something about `<topic>` in her own words |
| `join <voice channel>` / `leave` | Join or leave voice |
| `puppet <channel>` | **Puppet mode:** everything you DM her is posted as her in that channel, and spoken too if she's in voice in that server. A ✅ reaction confirms each one. `puppet off` stops it |
| `where` | Lists her servers, voice connections and puppet target |
| `control help` | Shows this list |

For `<channel>`, long-press a channel → **Copy Link** and paste it (a `#mention` or channel ID also works). Everything said this way is added to her memory of the conversation, so she stays consistent afterwards. Normal DMs that aren't commands (like "say something nice") are still regular chat with her.

**Option 2: web control panel (phone-friendly buttons).** It starts only if you set both of these:
- `CONTROL_PANEL_TOKEN`: a long password you make up. Anyone who has it can control her, so keep it private.
- A port: `CONTROL_PANEL_PORT`, or the `SERVER_PORT` / `PORT` your host provides.

Then open `http://<your server address>:<port>/` in Safari and enter the token. The panel shows:
- **Status:** online and latency, voice channel, whether she's talking, maintenance, husband mode.
- **Conversation:** the channel's recent conversation with her, refreshed automatically.
- **Talk as Seris:** Post, Voice (say it in VC), Voice message, or Her words (she writes it), plus saved quick phrases.
- **Voice:** join, leave, stop talking.
- **Switches:** husband mode, wake word, spoken replies and maintenance, plus a personality picker.

**📖 Story tab (narrated roleplay).** A **Narrator** runs the story. It describes the world and side characters, and plays **Seris as a character** from her personality sheet (looks, voice, attitude). You play yourself, and the Narrator never writes your actions or lines. Pick a scene (presets like 🚗 late-night drive, ☕ rainy café, 🌙 her room at 3am, 🕵️ noir case, 🗡️ fantasy road) or write your own. Use *asterisks* for actions and ((double parentheses)) for notes to the Narrator. **▶ Continue** moves the story on, and **↻ Retry** rerolls the last passage.
- **Nothing is memorized while you play.** It's a separate scratch story, not her normal chat.
- **💾 End & save** writes a title and a 2–3 sentence summary into her long-term memory as one memory, so she can remember it in Discord, and files the story under **Saved stories**. Deleting a saved story also deletes that memory.
- **🗑 Discard** throws the story away without saving anything.
- If husband mode is on, the Narrator writes you two as married.
- **Narrator style presets:** 📖 Default, 🕯️ Slow-burn romance, ☕ Cozy, 🌑 Dark & gritty, 😂 Chaotic comedy, 🗺️ Adventure, 🔞 Mature. You can also write **your own instructions** to the narrator (always applied) and **save them as presets** of your own.
- **🔞 Mature mode** is off until the bot owner sets `STORY_ALLOW_MATURE=true` in FadeHost. When on, it applies only to the Story tab. The prompt states every character is an adult and rules out anything involving minors or non-consent. Stories that used mature mode are saved as a **private** memory with a **non-explicit** summary, so they never come up in servers. Your AI model's own content rules still apply; some models refuse explicit writing whatever the prompt says, so use **Story model** to pick one that suits.
- **Story model:** the tab has its own model picker, filled from LiteRouter's model list when it provides one, or type a name. It's tested before switching, saved across restarts, and **only used for stories**. Her normal Discord chat keeps `LITEROUTER_MODEL`. Tap **Use default** to switch back.
- Updating to this version wipes the old Hangout chat data once (a database upgrade). Memories saved by the old Hangout stay until you remove them with `/memory forget`.

Tip: in Safari, tap Share → **Add to Home Screen** to use it like an app. Note that `.app` web addresses only work over HTTPS, so if `http://<name>.fadehost.app:<port>` won't load, use the server's IP address instead. ⚠️ I couldn't check whether FadeHost gives bots a public port and address. Look in your FadeHost panel for an allocated port or network address. If there isn't one, use the DM controls.

To let other people control her too, add their IDs to `CONTROL_USER_IDS`. After 8 wrong tokens from the same address in 10 minutes, the panel locks that address out for the rest of the 10 minutes. `/healthz` is a public health check that returns `{"ok": true}` and no private data.

### Server awareness and gossip

Seris quietly remembers **what happens in every server she's in**, not just messages sent to her:

- Every human message she can see is recorded. Bot messages, DMs and age-restricted channels are skipped.
- About every 30 minutes she writes a short **server diary entry** for each busy server: drama and who was involved, arguments, announcements and running jokes. These entries are her long-term memory of each server (kept 180 days).
- Raw messages are deleted after **14 days**, and a message deleted on Discord is deleted from her records too.

**Where she'll talk about it:**

| Where | What she does |
|---|---|
| The gossip server (`GOSSIP_GUILD_IDS`) | Talks freely about drama and what's happening in **all** her servers |
| DMs with user `889978165055873134` (`GOSSIP_USER_IDS`) | Same: full gossip |
| Any other server | Only uses recent chatter from the **current channel** to follow the conversation. She won't discuss drama or other servers there and brushes it off in character ("not here babe") |

📱 **You do this:** set `GOSSIP_GUILD_IDS` to your gossip server's ID in FadeHost. To get it, long-press the server icon and tap **Copy Server ID** (needs Developer Mode). Until it's set, she only gossips in DMs with you.

`/status` shows how many messages and diary entries she has, and whether gossip is allowed where you ran it.

### Voice

1. Join a voice channel, then run **`/join`**. Seris connects for real and says her greeting.
2. Mention or reply to her in the text channel where you ran `/join`, or from anywhere if you're in her voice channel. She answers in text **and** out loud.
3. **`/speak message:`** talks to her and hears the answer aloud. **`/speak message: repeat:True`** has her read your text out word for word.
4. **`/leave`** when you're done. She also leaves on her own when the channel is empty.

Voice and text share **the same conversation history**: things said through `/speak` show up in the text channel's context and the other way round.

### Talking to her with your mic (user `889978165055873134` only)

Seris joins voice **undeafened**, so she can hear the channel. For the user(s) in `LISTEN_USER_IDS` (default: only `889978165055873134`), you can just **talk**, with no `/speak` needed:

1. Run `/join` while you're in the voice channel.
2. Speak normally. When you pause for about a second, she transcribes what you said, replies out loud, and posts the exchange in the text channel where you ran `/join` (`🎙️ you: … / Seris: …`).
3. Everyone else's audio is ignored and never transcribed or stored.

**Speed:** call replies are tuned for low latency:
- She treats a **0.7 second** pause as the end of your sentence (`LISTEN_SILENCE_SECONDS`).
- The AI reply is **streamed**: she starts speaking the **first sentence while the rest is still being written** (`VOICE_STREAMING`).
- Call replies are capped at a shorter length (`VOICE_MAX_TOKENS`, default 220).
- Call speech uses ElevenLabs' fastest model, **Flash v2.5** (`VOICE_TTS_MODEL`). Voice messages keep the higher-quality `ELEVENLABS_MODEL`.
- Your screen snapshot is only included when you seem to be asking about it ("look at this", "what do you think").
- The console logs `Voice reply: first audio queued after X s` so you can see the timing.

**Request cooldown:** she finishes before taking the next request. Anything you say while she's working on an answer or talking, or within `VOICE_REPLY_COOLDOWN_SECONDS` (default 1) after she stops, is ignored rather than queued. While she's talking, a mention in the voice text channel gets a ⏳ reaction, and `/speak` replies "let me finish talking first". `/voice stop` cuts her off.

If she cuts you off mid-thought, raise `LISTEN_SILENCE_SECONDS` to `1.0`. If you prefer her richer voice in calls over speed, set `VOICE_TTS_MODEL=eleven_multilingual_v2`.

**Encryption fix:** discord.py 2.7.1 joins Discord's end-to-end voice encryption (DAVE) group but never activates the decryption keys. Its own code notes "the session should be signaled too". `bot/dave_fix.py` adds that missing step, so Seris can decrypt your mic audio.

How it works: [`discord-ext-voice-recv`](https://github.com/imayhaveborkedit/discord-ext-voice-recv) receives the audio. Seris removes Discord's end-to-end voice encryption (DAVE) using discord.py's own session, decodes the Opus audio, detects when you stop talking, and sends the clip to **ElevenLabs Speech-to-Text (Scribe)**. That uses your existing ElevenLabs key, so there's no new account. It costs ElevenLabs credits per minute of your speech.

**Say-her-name toggle (just type it in chat):** `wake word off` means she answers everything you say in voice (this is the default). `wake word on` means she only answers when you say "Seris". `wake word status` shows which is set. Only the listening user can change this, and it's saved across restarts.

Settings: `LISTEN_REQUIRE_NAME=true` sets the default to "only when you say Seris", which is useful if you also talk to other people in VC. `LISTEN_SILENCE_SECONDS` sets how long a pause ends your sentence (default 1.0). `LISTEN_THRESHOLD` sets the mic loudness needed to count as speech (raise it if background noise sets her off). `LISTEN_ENABLED=false` turns listening off.

> ⚠️ **Honest status:** listening uses a third-party receive library that's still a pre-release, plus a DAVE decryption step I wrote and tested with simulated packets. I couldn't test it in a real voice channel from here. If she joins and speaks but never reacts to your voice, check `/voice info` (it shows the listening status) and the console logs. Text, `/speak` and spoken replies keep working either way.

**Needs on the host:** the `libopus` audio library (Debian/Ubuntu package `libopus0`; often installed alongside FFmpeg). Without it, listening switches off and she still speaks. `python scripts/check_setup.py` reports it.

### Chat commands (just type them, no slash)

| Type this | Who can use it | What it does |
|---|---|---|
| `seris help` | everyone | Lists all commands |
| `husband mode on` | **only user `889978165055873134`** | Seris treats you as her husband: warm, affectionate and loyal (still in her voice, still wholesome). Everyone else gets normal Seris |
| `husband mode off` | only that user | Back to normal |
| `husband mode status` | only that user | Shows whether it's on |
| `seris maintenance on` | bot owners and user `889978165055873134` | **Switches the bot off**: she leaves voice, ignores all messages, slash commands reply "under maintenance", and her status turns red (Do Not Disturb). Owners can still use `/status` |
| `seris maintenance off` | same | Switches the bot back on |

- Capital letters, a leading @mention and trailing punctuation don't matter (`@Seris Husband mode on!` works).
- Both switches are saved in the database, so they **survive restarts**. If the bot is restarted during maintenance, it stays off until someone types `seris maintenance off`.
- Anyone else who types these gets a short refusal (or no reply at all during maintenance) and nothing changes.
- To change who's allowed, set `HUSBAND_USER_IDS` / `MAINTENANCE_USER_IDS` (comma-separated user IDs).

### Slash commands

| Command | What it does |
|---|---|
| `/join [channel]` | Join your voice channel (or the one you choose) |
| `/leave` | Leave voice |
| `/speak message [repeat]` | Talk to Seris and hear the reply, or have her read text aloud |
| `/voice info` | Show the voice settings |
| `/voice set voice_id` | Change the voice for this server (needs Manage Server) |
| `/voice reset` | Go back to the default voice |
| `/voice list` | List your ElevenLabs voices |
| `/voice autospeak enabled` | Turn automatic spoken replies on or off |
| `/voice stop` | Stop talking and clear the speech queue |
| `/personality list / info / set / reload` | View or switch personalities (`set` and `reload` need Manage Server) |
| `/reset` | Clear the recent conversation in this channel (memories are kept) |
| `/reset what: Everything about me` | Delete all your memories, stored messages and profile (asks you to confirm) |
| `/status` | Health, model, database path and size, memory counts, last backup |
| `/memory view [page]` | See what Seris remembers about you (only you can see it) |
| `/memory add text [kind] [importance]` | Tell her something to remember |
| `/memory forget memory_id` | Delete one memory |
| `/memory clear` | Delete all your memories (asks you to confirm) |
| `/memory export` | Download everything stored about you as JSON |
| `/memory backup` | **Owner only:** full database backup, attached to the reply |

Everyone can only see and manage **their own** memories.

---

## 9. Check that memory survives restarts

Do this once after deploying, and again after your first GitHub update.

1. In Discord: `/memory add text: My favourite snack is mango sticky rice importance: 5`
2. Run `/status` and note two values under **Memory database**: the **Created** time and the **ID**.
3. **Restart** the server in the FadeHost panel.
4. Run `/status` again. The **Created** time and **ID** must be **the same**, and `/memory view` must still show the snack.
5. Now **redeploy**: push any small commit to GitHub (for example, edit a personality file on github.com), then pull or redeploy it in FadeHost, then restart. Check `/status` again.

If the **ID changed**, a brand-new empty database was created, which means your storage is **not persistent**. Go back to section 6.

---

## 10. Back up and restore memories

### Automatic backups
Every 24 hours the bot writes a consistent snapshot to `/data/backups/seris-YYYYMMDD-HHMMSS.db` and keeps the newest 7. They're made with SQLite's online-backup API, so it's safe while the bot is running. **These backups sit on the same disk as the database.** Keep an off-server copy too (see below).

### Backup from your iPhone
- Run **`/memory backup`** (owner only). Seris makes a fresh snapshot and attaches it to an ephemeral reply, as long as it's under Discord's upload limit (about 10 MB). Tap it, then **Save to Files**. ⚠️ It contains **everyone's** memories, so keep it private.
- Or download a file from `/data/backups/` using the panel's File Manager.

### Backup from a console
```
python scripts/backup_db.py                # writes to /data/backups/
python scripts/backup_db.py /data/my.db    # or a specific path
```

### Restore with no console (iPhone-friendly)
1. In the File Manager, create the folder **`/data/restore/`** (the `restore` folder next to your database).
2. Upload the backup file there and name it **`seris.db`** (the same name as your database file).
3. Restart the bot. At startup it checks the file's integrity, keeps the current database as `seris.db.pre-restore-<time>`, and swaps in the backup. The console logs `Restored database from uploaded file`. A damaged file is rejected and renamed `.rejected-<time>`.

### Restore with a console
Stop the bot, then run:
```
python scripts/restore_db.py /data/backups/seris-20261209-120000.db
```
Then start the bot again.

### Per-person export
Anyone can run `/memory export` to download their own data as JSON.

---

## 11. Personalities

Personalities are plain-text **TOML** files in `config/personalities/`. To change Seris's personality from your iPhone:

1. On github.com, open `config/personalities/seris.toml`, tap ✏️, edit, then tap **Commit changes**.
2. Pull or redeploy on FadeHost (or restart, if auto-update is on), then run **`/personality reload`** in Discord.

To make a new personality, add a new `.toml` file (copy `seris.toml` as a template), reload, then run `/personality set`. Each server can use a different personality, and a personality can have its own `voice_id`. The full field list is in [`config/personalities/README.md`](config/personalities/README.md).

---

## 12. Troubleshooting

| Symptom | Fix |
|---|---|
| Console shows `CONFIGURATION ERROR: Missing required environment variable(s)` (exit code 2) | Add the listed variables in the panel and restart |
| `STORAGE ERROR … does not exist` or `not writable` (exit code 3) | Set up persistent storage (section 6) or fix `DATABASE_PATH` |
| `Discord rejected DISCORD_TOKEN` (exit code 4) | Reset the token in the Developer Portal and paste the new one |
| `MESSAGE CONTENT intent is not enabled` (exit code 5) | Developer Portal → Bot → turn on **Message Content Intent** |
| Bot is online but ignores messages | Make sure you **@mention** or **reply** to it. Check that it can see and send messages in that channel |
| Slash commands don't appear | Wait a few minutes, or set `DEV_GUILD_ID` and restart. Re-invite with the `applications.commands` scope |
| "The AI endpoint or model wasn't found" | Check `LITEROUTER_BASE_URL` (usually ends in `/v1`) and `LITEROUTER_MODEL` |
| "rejected the API key" | Check `LITEROUTER_API_KEY` |
| "being rate-limited" | Provider limits. Wait, use a different model, or lower `AI_MAX_CONCURRENCY` |
| `/join` says voice isn't configured | Set `ELEVENLABS_API_KEY` and `ELEVENLABS_VOICE_ID` |
| `/join` says FFmpeg isn't installed | See **FFmpeg** in section 5 |
| Joins voice but no sound | Check the bot has **Speak** permission. Run `/voice info`, look for 🔇 messages in the text channel and check the console logs |
| ElevenLabs "quota" error | Your ElevenLabs character allowance ran out. Wait for it to reset or upgrade |
| Memories disappear after a restart | Storage isn't persistent: see sections 6 and 9 |
| `database is locked` in the logs | Usually something outside the bot is holding the file open (for example a long copy). The bot waits up to 30 seconds and retries. Avoid opening the live database in other tools while it runs. Copy a backup instead |
| Crashes repeatedly | The bot restarts itself with increasing delays. After 5 crashes in 15 minutes it exits with code 1 so the host's auto-restart can take over. Read the error just above that message in the console |

Run **`python scripts/check_setup.py`** in the console for a full diagnosis. It never prints secrets.

---

## 13. How it works

```
main.py                  startup file → bot/main.py
bot/
  main.py                config + storage checks, restart loop, graceful shutdown
  config.py              all environment variables, validated
  logging_setup.py       logging that hides secrets
  client.py              Discord client: events, mentions/replies, wiring
  chat.py                conversation pipeline (shared by text, /speak, voice)
  commands.py            slash commands
  text_commands.py       typed chat commands (husband mode, maintenance, help)
  observer.py            server awareness: records server messages, writes server diaries, gossip rules
  ai.py                  LiteRouter client (retries, rate limits), prompt builder,
                         memory extractor
  memory.py              SQLite-backed history + long-term memory + retrieval
  database.py            SQLite connection/thread, schema, transactions, backups, restore
  personality.py         loads config/personalities/*.toml
  voice.py               voice channels: join/leave/queue/playback/idle-leave
  listen.py              voice receive: DAVE decrypt, Opus decode, end-of-speech detection
  dave_fix.py            activates DAVE decryption keys (missing step in discord.py 2.7.1)
  stt.py                 speech-to-text (ElevenLabs Scribe)
  media.py               voice messages, songs (ElevenLabs Music), sound effects
  vision.py              image understanding + screen-watch frames
  control.py             remote control: DM commands and puppet mode
  control_panel.py       optional web control panel (token-protected)
  roleplay.py            panel "Story": Narrator-run roleplay, saved as one memory when you end it
  tasks.py               safe fire-and-forget background tasks
  static/panel.html      the control panel page
tools/screen_watch.py    runs on your PC: sends screen snapshots for Seris to watch
  tts/
    base.py              provider interface + text cleanup/chunking
    elevenlabs.py        ElevenLabs implementation
config/personalities/    personality files (seris.toml, noct.toml)
scripts/                 backup_db.py, restore_db.py, check_setup.py
tests/                   automated tests
```

**One reply, step by step:**
1. The message is saved to the channel's conversation history with Seris. Separately, every server message also goes into the short-lived server-awareness log (see "Server awareness and gossip").
2. Recent history for the channel is loaded, limited by message count and characters.
3. **Memory retrieval:** your long-term memories are searched with SQLite full-text search (BM25 relevance), then ranked by relevance (55%), importance (30%) and recency (15%). Your most important "core" memories are always considered. Memories from DMs are left out in servers.
4. The prompt combines the personality, the conversation rules, who you are (first met, message count, relationship) and the selected memories. Each user message is labelled with the speaker's name so Seris can tell people apart.
5. LiteRouter generates the reply (with retries for timeouts, 5xx errors and 429 rate limits). If the reply is too similar to something she said recently, it's regenerated once.
6. The reply is saved. Every few messages (or when you say something like "remember…"), a **background** job asks the AI to pull out *durable* facts as JSON. Only items of importance ≥ 3 are kept, and near-duplicates **update** existing memories instead of adding copies.

**Adding another TTS provider:** subclass `TTSProvider` in `bot/tts/base.py`, implement `synthesize()`, and return it from `create_tts_provider()` in `bot/tts/__init__.py`.

### Running locally (optional, needs a computer)
```
python -m venv .venv && source .venv/bin/activate
pip install -r requirements-dev.txt
cp .env.example .env        # fill in real values; set DATABASE_PATH=./data/seris.db and create ./data
python main.py
pytest                      # run the tests
```

---

## 14. What was tested and what wasn't

**Tested automatically in this repository (no credentials needed), 110 tests passing:**
- Config validation, missing-variable errors, base URL clean-up
- Storage checks: a missing `/data` gives a clear error and exit code 3. The database file is created with all tables, WAL mode and schema version, and **data survives closing and reopening the database**
- Transaction rollback, backup rotation, the restore-from-upload flow, rejection of corrupt backups, and the backup and restore scripts
- Memory: saving, de-duplication and updating, relevance retrieval, keeping each user's memories separate, hiding DM-private memories in servers, core memories, history limits, `/reset`, pruning, forget, clear and export
- LiteRouter client against a local fake OpenAI-compatible server: auth header, model, 429 retry with Retry-After, 5xx retry, friendly auth errors that don't leak the key, automatic removal of unsupported penalty settings, stripping `<think>` blocks
- A full conversation run (user message → reply → memory extraction → the memory being used in the next prompt) against the fake server
- ElevenLabs client against a fake server (audio download, voice-not-found error, voice list), speech text clean-up and chunking
- **FFmpeg → Opus decoding** with the exact audio source used for voice playback
- Backend hardening: background tasks can't be lost and their errors are logged, panel lockout and health check, per-person memory cap, provider errors returned with HTTP 200, story Retry/Continue
- Story mode: Narrator prompt with Seris as a character, nothing memorized during play, Retry/Continue, End & save writing one memory and an archived story, Discard, deleting a saved story removing its memory, husband mode, and the one-time wipe of old Hangout data
- Remote control: channel-link parsing, DM commands, puppet mode on/off, normal DMs still treated as chat, and the web panel's token check and actions
- Fast voice: streamed AI replies split into sentences (first one released early, hidden reasoning removed), short first speech chunk, and streamed replies still saved to history
- Vision: images reaching the vision model as content parts, falling back when a model can't read images, screen-frame rules (owner only, freshness, rate limit), unrecorded screen turns, the screen-watch script's change detection and upload format, and the English reply rule
- Media: request detection, song-length parsing, voice-message Ogg/Opus encoding, duration and waveform, the exact voice-message API payload, and ElevenLabs Music/Sound Effects (including plan and content-rule errors) against a fake server
- Voice connection: joins with `self_deaf=False` / `self_mute=False` using the receive-capable client, and leaving stops playback before disconnecting
- Listening: user filtering, DAVE decryption (with a simulated session), real Opus decode, end-of-speech detection, noise and blip rejection, WAV conversion, ElevenLabs STT against a fake server, transcript → reply hand-off
- Chat commands: husband mode limited to its one user and changing the prompt, maintenance on/off permissions, persistence across restarts, and silence during maintenance
- DMs: ignored for everyone (no AI replies, no chat commands) except the allowed user
- Server awareness: recording, skipping bots and age-restricted channels, deleting removed messages, diary summaries, expiry, and gossip being limited to the gossip server and DMs with the gossip user
- Upgrading an existing database to the new schema while keeping its data and ID
- Building the real bot object and **all slash commands serialised** exactly as they'd be sent to Discord, with the correct intents
- Real startup: missing storage gives exit code 3. With valid storage the database is created, personalities load, and when Discord can't be reached it retries with backoff
- Idle memory use measured at about 50 MB

**Not tested, because it needs your credentials or hosting access:**
- Actually logging in to Discord, syncing slash commands and replying in a server
- Real LiteRouter responses (base URL and model name), and how well your chosen model follows the JSON memory format
- Real ElevenLabs audio, and joining a real voice channel and playing audio there (including Discord's DAVE voice encryption, handled by discord.py 2.7 and `davey`)
- Real vision-model output, and the screen-watch script against a real screen and webhook
- Sending a real voice message to Discord, and real ElevenLabs Music / Sound Effects output
- **Hearing a real mic in a real voice channel** (receiving and decrypting live DAVE audio, real ElevenLabs transcription)
- Anything on FadeHost: Python version, GitHub connection, startup settings, whether FFmpeg is available, and **whether your storage path survives restarts and redeploys** (use section 9 to check)
