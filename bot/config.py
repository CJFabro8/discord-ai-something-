"""Configuration loaded from environment variables.

Every credential and tunable lives in the environment. Nothing secret is ever
hard-coded or written to logs. Call :func:`load_settings` once at startup.
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent

# Required by the bot to start at all.
REQUIRED_CORE = ("DISCORD_TOKEN", "LITEROUTER_API_KEY", "LITEROUTER_BASE_URL", "LITEROUTER_MODEL")
# Required for voice features. The bot still starts without these, but voice
# commands report that text-to-speech is not configured.
REQUIRED_VOICE = ("ELEVENLABS_API_KEY", "ELEVENLABS_VOICE_ID")


# The only Discord user allowed to use "husband mode" (and, with bot owners,
# maintenance mode) unless overridden by HUSBAND_USER_IDS / MAINTENANCE_USER_IDS.
DEFAULT_HUSBAND_ID = "889978165055873134"


class ConfigError(Exception):
    """Raised when configuration is missing or invalid."""


def _get(name: str, default: str | None = None) -> str | None:
    value = os.environ.get(name)
    if value is None:
        return default
    value = value.strip()
    return value if value else default


def _int(name: str, default: int, minimum: int | None = None, maximum: int | None = None) -> int:
    raw = _get(name)
    if raw is None:
        return default
    try:
        value = int(raw)
    except ValueError as exc:
        raise ConfigError(f"{name} must be a whole number, got {raw!r}") from exc
    if minimum is not None and value < minimum:
        raise ConfigError(f"{name} must be at least {minimum}, got {value}")
    if maximum is not None and value > maximum:
        raise ConfigError(f"{name} must be at most {maximum}, got {value}")
    return value


def _float(name: str, default: float, minimum: float | None = None, maximum: float | None = None) -> float:
    raw = _get(name)
    if raw is None:
        return default
    try:
        value = float(raw)
    except ValueError as exc:
        raise ConfigError(f"{name} must be a number, got {raw!r}") from exc
    if minimum is not None and value < minimum:
        raise ConfigError(f"{name} must be at least {minimum}, got {value}")
    if maximum is not None and value > maximum:
        raise ConfigError(f"{name} must be at most {maximum}, got {value}")
    return value


def _bool(name: str, default: bool) -> bool:
    raw = _get(name)
    if raw is None:
        return default
    return raw.lower() in {"1", "true", "yes", "on", "y"}


def _id_list(name: str, default: str = "") -> frozenset[int]:
    raw = _get(name, default) or ""
    ids: set[int] = set()
    for part in raw.replace(";", ",").split(","):
        part = part.strip()
        if not part:
            continue
        if not part.isdigit():
            raise ConfigError(f"{name} must be a comma-separated list of Discord IDs, got {part!r}")
        ids.add(int(part))
    return frozenset(ids)


def _port() -> int | None:
    for name in ("CONTROL_PANEL_PORT", "SERVER_PORT", "PORT"):
        raw = _get(name)
        if raw:
            if not raw.isdigit() or not 1 <= int(raw) <= 65535:
                raise ConfigError(f"{name} must be a port number (1-65535), got {raw!r}")
            return int(raw)
    return None


@dataclass(frozen=True)
class Settings:
    # Discord
    discord_token: str
    owner_ids: frozenset[int]
    chat_channel_ids: frozenset[int]
    husband_user_ids: frozenset[int]
    maintenance_user_ids: frozenset[int]
    dm_allowed_user_ids: frozenset[int]
    control_user_ids: frozenset[int]
    control_panel_token: str | None
    story_allow_mature: bool
    control_panel_port: int | None
    gossip_guild_ids: frozenset[int]
    gossip_user_ids: frozenset[int]
    observe_retention_days: int
    digest_retention_days: int
    digest_min_messages: int
    dev_guild_id: int | None

    # LiteRouter (OpenAI-compatible)
    literouter_api_key: str
    literouter_base_url: str
    literouter_model: str
    memory_model: str
    ai_temperature: float
    ai_max_tokens: int
    ai_timeout: float
    ai_max_concurrency: int
    ai_frequency_penalty: float
    ai_presence_penalty: float
    ai_send_penalties: bool

    # ElevenLabs
    elevenlabs_api_key: str | None
    elevenlabs_voice_id: str | None
    elevenlabs_model: str
    elevenlabs_output_format: str
    elevenlabs_stability: float
    elevenlabs_similarity: float
    elevenlabs_style: float
    elevenlabs_speed: float
    listen_enabled: bool
    media_enabled: bool
    music_default_seconds: int
    music_max_seconds: int
    media_cooldown_seconds: float
    listen_user_ids: frozenset[int]
    listen_require_name: bool
    listen_silence_seconds: float
    voice_tts_model: str
    voice_max_tokens: int
    voice_streaming: bool
    voice_reply_cooldown: float
    listen_threshold: int
    stt_model: str
    stt_language: str | None
    reply_language: str
    vision_enabled: bool
    vision_model: str
    screen_webhook_ids: frozenset[int]
    screen_owner_ids: frozenset[int]
    screen_min_interval: float
    screen_context_seconds: float
    tts_max_concurrency: int
    tts_max_chars: int
    tts_chunk_chars: int

    # Storage
    database_path: Path
    backup_dir: Path
    backup_keep: int
    backup_interval_hours: int
    temp_audio_dir: Path

    # Conversation / memory tuning
    history_messages: int
    history_char_budget: int
    history_retention_per_channel: int
    memory_top_k: int
    memory_max_per_user: int
    memory_min_importance: int
    memory_extract_every: int
    user_cooldown_seconds: float
    voice_idle_timeout: int
    default_personality: str
    personalities_dir: Path

    log_level: str

    voice_enabled: bool = field(init=False)

    def __post_init__(self) -> None:
        object.__setattr__(self, "voice_enabled", bool(self.elevenlabs_api_key and self.elevenlabs_voice_id))

    def secret_values(self) -> list[str]:
        """Values that must never appear in logs."""
        return [v for v in (self.discord_token, self.literouter_api_key, self.elevenlabs_api_key) if v]


def load_settings(load_dotenv_file: bool = True) -> Settings:
    """Read configuration from the environment and validate it.

    A local ``.env`` file is loaded if python-dotenv is installed and the file
    exists. This is a convenience for running on your own computer; on a host,
    set the variables in the hosting panel instead.
    """
    if load_dotenv_file:
        try:
            from dotenv import load_dotenv

            load_dotenv(PROJECT_ROOT / ".env", override=False)
        except ImportError:  # pragma: no cover - optional
            pass

    missing = [name for name in REQUIRED_CORE if not _get(name)]
    if missing:
        raise ConfigError(
            "Missing required environment variable(s): "
            + ", ".join(missing)
            + ". Set them in your hosting panel (or in a local .env file). See README.md."
        )

    base_url = (_get("LITEROUTER_BASE_URL") or "").rstrip("/")
    if not base_url.startswith(("https://", "http://")):
        raise ConfigError("LITEROUTER_BASE_URL must start with https:// (for example https://<provider>/v1)")
    # Allow people to paste the full endpoint by mistake.
    if base_url.endswith("/chat/completions"):
        base_url = base_url[: -len("/chat/completions")]

    db_path = Path(_get("DATABASE_PATH", "/data/seris.db")).expanduser()
    if not db_path.is_absolute():
        db_path = (PROJECT_ROOT / db_path).resolve()

    backup_dir_raw = _get("BACKUP_DIR")
    backup_dir = Path(backup_dir_raw).expanduser() if backup_dir_raw else db_path.parent / "backups"

    temp_dir_raw = _get("TEMP_AUDIO_DIR")
    temp_audio_dir = Path(temp_dir_raw).expanduser() if temp_dir_raw else Path(os.environ.get("TMPDIR", "/tmp")) / "seris-audio"

    model = _get("LITEROUTER_MODEL")
    dev_guild = _get("DEV_GUILD_ID")
    if dev_guild is not None and not dev_guild.isdigit():
        raise ConfigError("DEV_GUILD_ID must be a Discord server ID (numbers only)")

    personalities_dir = Path(_get("PERSONALITIES_DIR", str(PROJECT_ROOT / "config" / "personalities"))).expanduser()

    return Settings(
        discord_token=_get("DISCORD_TOKEN"),
        owner_ids=_id_list("BOT_OWNER_IDS"),
        chat_channel_ids=_id_list("CHAT_CHANNEL_IDS"),
        husband_user_ids=_id_list("HUSBAND_USER_IDS", DEFAULT_HUSBAND_ID),
        maintenance_user_ids=_id_list("MAINTENANCE_USER_IDS", DEFAULT_HUSBAND_ID),
        dm_allowed_user_ids=_id_list("DM_ALLOWED_USER_IDS", DEFAULT_HUSBAND_ID),
        control_user_ids=_id_list("CONTROL_USER_IDS", DEFAULT_HUSBAND_ID),
        control_panel_token=_get("CONTROL_PANEL_TOKEN"),
        story_allow_mature=_bool("STORY_ALLOW_MATURE", False),
        control_panel_port=_port(),
        gossip_guild_ids=_id_list("GOSSIP_GUILD_IDS"),
        gossip_user_ids=_id_list("GOSSIP_USER_IDS", DEFAULT_HUSBAND_ID),
        observe_retention_days=_int("OBSERVE_RETENTION_DAYS", 14, 1, 365),
        digest_retention_days=_int("DIGEST_RETENTION_DAYS", 180, 1, 3650),
        digest_min_messages=_int("DIGEST_MIN_MESSAGES", 25, 5, 1000),
        dev_guild_id=int(dev_guild) if dev_guild else None,
        literouter_api_key=_get("LITEROUTER_API_KEY"),
        literouter_base_url=base_url,
        literouter_model=model,
        memory_model=_get("MEMORY_MODEL", model),
        ai_temperature=_float("AI_TEMPERATURE", 0.85, 0.0, 2.0),
        ai_max_tokens=_int("AI_MAX_TOKENS", 600, 50, 8000),
        ai_timeout=_float("AI_TIMEOUT_SECONDS", 60.0, 5.0, 600.0),
        ai_max_concurrency=_int("AI_MAX_CONCURRENCY", 3, 1, 20),
        ai_frequency_penalty=_float("AI_FREQUENCY_PENALTY", 0.4, -2.0, 2.0),
        ai_presence_penalty=_float("AI_PRESENCE_PENALTY", 0.3, -2.0, 2.0),
        ai_send_penalties=_bool("AI_SEND_PENALTIES", True),
        elevenlabs_api_key=_get("ELEVENLABS_API_KEY"),
        elevenlabs_voice_id=_get("ELEVENLABS_VOICE_ID"),
        elevenlabs_model=_get("ELEVENLABS_MODEL", "eleven_multilingual_v2"),
        elevenlabs_output_format=_get("ELEVENLABS_OUTPUT_FORMAT", "mp3_44100_128"),
        elevenlabs_stability=_float("ELEVENLABS_STABILITY", 0.55, 0.0, 1.0),
        elevenlabs_similarity=_float("ELEVENLABS_SIMILARITY", 0.8, 0.0, 1.0),
        elevenlabs_style=_float("ELEVENLABS_STYLE", 0.1, 0.0, 1.0),
        elevenlabs_speed=_float("ELEVENLABS_SPEED", 1.0, 0.7, 1.2),
        listen_enabled=_bool("LISTEN_ENABLED", True),
        media_enabled=_bool("MEDIA_ENABLED", True),
        music_default_seconds=_int("MUSIC_DEFAULT_SECONDS", 30, 10, 300),
        music_max_seconds=_int("MUSIC_MAX_SECONDS", 120, 10, 300),
        media_cooldown_seconds=_float("MEDIA_COOLDOWN_SECONDS", 30.0, 0.0, 3600.0),
        listen_user_ids=_id_list("LISTEN_USER_IDS", DEFAULT_HUSBAND_ID),
        listen_require_name=_bool("LISTEN_REQUIRE_NAME", False),
        listen_silence_seconds=_float("LISTEN_SILENCE_SECONDS", 0.7, 0.3, 5.0),
        voice_tts_model=_get("VOICE_TTS_MODEL", "eleven_flash_v2_5"),
        voice_max_tokens=_int("VOICE_MAX_TOKENS", 220, 30, 4000),
        voice_streaming=_bool("VOICE_STREAMING", True),
        voice_reply_cooldown=_float("VOICE_REPLY_COOLDOWN_SECONDS", 1.0, 0.0, 30.0),
        listen_threshold=_int("LISTEN_THRESHOLD", 350, 0, 10000),
        stt_model=_get("STT_MODEL", "scribe_v1"),
        stt_language=(None if (_get("STT_LANGUAGE", "en") or "").lower() in ("auto", "") else _get("STT_LANGUAGE", "en")),
        reply_language=_get("REPLY_LANGUAGE", "English"),
        vision_enabled=_bool("VISION_ENABLED", True),
        vision_model=_get("VISION_MODEL", model),
        screen_webhook_ids=_id_list("SCREEN_WEBHOOK_IDS"),
        screen_owner_ids=_id_list("SCREEN_OWNER_IDS", DEFAULT_HUSBAND_ID),
        screen_min_interval=_float("SCREEN_MIN_INTERVAL_SECONDS", 20.0, 3.0, 3600.0),
        screen_context_seconds=_float("SCREEN_CONTEXT_SECONDS", 120.0, 10.0, 3600.0),
        tts_max_concurrency=_int("TTS_MAX_CONCURRENCY", 1, 1, 5),
        tts_max_chars=_int("TTS_MAX_CHARS", 1200, 50, 10000),
        tts_chunk_chars=_int("TTS_CHUNK_CHARS", 400, 80, 2500),
        database_path=db_path,
        backup_dir=backup_dir,
        backup_keep=_int("BACKUP_KEEP", 7, 0, 365),
        backup_interval_hours=_int("BACKUP_INTERVAL_HOURS", 24, 0, 24 * 30),
        temp_audio_dir=temp_audio_dir,
        history_messages=_int("HISTORY_MESSAGES", 20, 2, 200),
        history_char_budget=_int("HISTORY_CHAR_BUDGET", 8000, 500, 200000),
        history_retention_per_channel=_int("HISTORY_RETENTION_PER_CHANNEL", 1000, 50, 1000000),
        memory_top_k=_int("MEMORY_TOP_K", 8, 0, 50),
        memory_max_per_user=_int("MEMORY_MAX_PER_USER", 400, 0, 100000),
        memory_min_importance=_int("MEMORY_MIN_IMPORTANCE", 3, 1, 5),
        memory_extract_every=_int("MEMORY_EXTRACT_EVERY", 3, 1, 50),
        user_cooldown_seconds=_float("USER_COOLDOWN_SECONDS", 2.0, 0.0, 60.0),
        voice_idle_timeout=_int("VOICE_IDLE_TIMEOUT_SECONDS", 1800, 0, 86400),
        default_personality=_get("DEFAULT_PERSONALITY", "seris"),
        personalities_dir=personalities_dir,
        log_level=(_get("LOG_LEVEL", "INFO") or "INFO").upper(),
    )
