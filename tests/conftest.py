import os
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

BASE_ENV = {
    "DISCORD_TOKEN": "test-discord-token-value",
    "LITEROUTER_API_KEY": "test-literouter-key",
    "LITEROUTER_BASE_URL": "https://example.invalid/v1",
    "LITEROUTER_MODEL": "test-model",
}


@pytest.fixture
def env(monkeypatch, tmp_path):
    for key in list(os.environ):
        if key.startswith(("LITEROUTER_", "ELEVENLABS_", "DISCORD_", "DATABASE_", "MEMORY_", "AI_", "TTS_")):
            monkeypatch.delenv(key, raising=False)
    for k, v in BASE_ENV.items():
        monkeypatch.setenv(k, v)
    monkeypatch.setenv("DATABASE_PATH", str(tmp_path / "data" / "seris.db"))
    (tmp_path / "data").mkdir()
    return monkeypatch


@pytest.fixture
def settings(env):
    from bot.config import load_settings

    return load_settings(load_dotenv_file=False)
