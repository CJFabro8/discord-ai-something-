"""Entry point: validate configuration and storage, then run the bot.

Exit codes (useful in host logs):
  0  clean shutdown
  1  repeated unexpected crashes (host should restart us)
  2  configuration error (fix environment variables)
  3  persistent storage error (fix /data volume or DATABASE_PATH)
  4  Discord rejected the token
  5  privileged intent (Message Content) not enabled
"""

from __future__ import annotations

import asyncio
import logging
import signal
import sys
import time

import aiohttp
import discord

from bot import __version__
from bot.config import PROJECT_ROOT, ConfigError, Settings, load_settings
from bot.database import Database, StorageError, apply_pending_restore, check_storage
from bot.logging_setup import setup_logging
from bot.personality import PersonalityError, PersonalityManager
from bot.voice import find_ffmpeg
from bot.tasks import spawn

log = logging.getLogger("seris")


def _banner(settings: Settings) -> None:
    log.info("Seris v%s starting (Python %s, discord.py %s)", __version__, sys.version.split()[0], discord.__version__)
    log.info("AI endpoint: %s  model: %s", settings.literouter_base_url, settings.literouter_model)
    log.info("Database: %s", settings.database_path)
    if not settings.voice_enabled:
        log.warning("ELEVENLABS_API_KEY / ELEVENLABS_VOICE_ID not set: voice features are disabled")
    from bot.listen import HAS_VOICE_RECV, _try_load_opus

    if settings.listen_enabled and settings.voice_enabled:
        if not HAS_VOICE_RECV:
            log.warning("discord-ext-voice-recv not installed: Seris can speak in voice but not listen")
        elif not _try_load_opus():
            log.warning("libopus not found: Seris can speak in voice but not listen (install libopus0)")
        else:
            log.info("Voice listening enabled for %d user(s)", len(settings.listen_user_ids))
    if find_ffmpeg() is None:
        log.warning("FFmpeg was not found on PATH: voice playback will not work (see README -> FFmpeg)")
    try:
        settings.database_path.relative_to(PROJECT_ROOT)
        log.warning(
            "DATABASE_PATH is inside the application folder (%s). Redeploying from GitHub may wipe it. "
            "Use a persistent volume such as /data instead.",
            PROJECT_ROOT,
        )
    except ValueError:
        pass


async def _run_once(settings: Settings) -> None:
    from bot.client import SerisBot

    restored = apply_pending_restore(settings.database_path)
    if restored:
        log.warning(restored)
    db = Database(settings.database_path)
    await db.open()
    personalities = PersonalityManager(settings.personalities_dir, settings.default_personality)
    personalities.load()

    bot = SerisBot(settings, db, personalities)
    loop = asyncio.get_running_loop()
    stop_requested = asyncio.Event()

    def _request_stop(signame: str) -> None:
        log.info("Received %s; shutting down gracefully", signame)
        stop_requested.set()
        spawn(bot.close(), name="shutdown")

    for sig in (signal.SIGTERM, signal.SIGINT):
        try:
            loop.add_signal_handler(sig, _request_stop, sig.name)
        except (NotImplementedError, RuntimeError):  # e.g. Windows
            pass
    try:
        async with bot:
            await bot.start(settings.discord_token, reconnect=True)
    finally:
        if not bot.is_closed():
            await bot.close()
        await db.close()
        log.info("Database closed cleanly")
    if stop_requested.is_set():
        raise SystemExit(0)


def main() -> None:
    log_filter = setup_logging("INFO")
    try:
        settings = load_settings()
    except ConfigError as exc:
        log.error("CONFIGURATION ERROR: %s", exc)
        sys.exit(2)
    log_filter.add_secrets(settings.secret_values())
    logging.getLogger().setLevel(getattr(logging, settings.log_level, logging.INFO))
    _banner(settings)

    try:
        check_storage(settings.database_path)
    except StorageError as exc:
        log.error("STORAGE ERROR — refusing to start so no memories are lost:\n%s", exc)
        sys.exit(3)

    crashes: list[float] = []
    while True:
        try:
            asyncio.run(_run_once(settings))
            log.info("Bot stopped")
            sys.exit(0)
        except SystemExit:
            raise
        except KeyboardInterrupt:
            sys.exit(0)
        except discord.LoginFailure:
            log.error("Discord rejected DISCORD_TOKEN. Reset the token in the Developer Portal and update the variable.")
            sys.exit(4)
        except discord.PrivilegedIntentsRequired:
            log.error(
                "The MESSAGE CONTENT intent is not enabled. Developer Portal -> your app -> Bot -> "
                "Privileged Gateway Intents -> enable 'Message Content Intent', then restart."
            )
            sys.exit(5)
        except StorageError as exc:
            log.error("STORAGE ERROR: %s", exc)
            sys.exit(3)
        except PersonalityError as exc:
            log.error("PERSONALITY ERROR: %s", exc)
            sys.exit(2)
        except Exception as exc:
            if isinstance(exc, (aiohttp.ClientError, OSError, asyncio.TimeoutError)):
                log.error("Network problem connecting to Discord: %s", exc)
            else:
                log.exception("Bot crashed unexpectedly")
            now = time.time()
            crashes = [t for t in crashes if now - t < 900] + [now]
            if len(crashes) >= 5:
                log.error("Crashed 5 times in 15 minutes; exiting so the host can restart the process")
                sys.exit(1)
            delay = min(120, 5 * 2 ** (len(crashes) - 1))
            log.info("Restarting in %ds…", delay)
            time.sleep(delay)


if __name__ == "__main__":
    main()
