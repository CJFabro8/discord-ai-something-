"""Diagnose a deployment without starting the bot.

Usage: python scripts/check_setup.py
Checks environment variables, storage, FFmpeg, personalities and Python packages.
Never prints secret values.
"""

from __future__ import annotations

import shutil
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))


def main() -> int:
    from bot.config import REQUIRED_CORE, REQUIRED_VOICE, ConfigError, load_settings
    import os

    problems = 0
    print(f"Python {sys.version.split()[0]}")
    if sys.version_info < (3, 11):
        print("  ✗ Python 3.11 or newer is required"); problems += 1
    for name in REQUIRED_CORE + REQUIRED_VOICE:
        print(f"  {'✓' if os.environ.get(name) else '✗'} {name} {'set' if os.environ.get(name) else 'MISSING'}")
    try:
        import discord, nacl, davey  # noqa: F401
        print(f"  ✓ discord.py {discord.__version__} with voice support")
    except ImportError as exc:
        print(f"  ✗ Missing package: {exc.name}. Run: pip install -r requirements.txt"); problems += 1
    try:
        from bot.listen import HAS_VOICE_RECV, _try_load_opus
        print(f"  {'✓' if HAS_VOICE_RECV else '✗'} voice receive library {'installed' if HAS_VOICE_RECV else 'MISSING (listening disabled)'}")
        print(f"  {'✓' if _try_load_opus() else '✗'} libopus {'found' if _try_load_opus() else 'NOT FOUND (listening disabled)'}")
    except Exception as exc:
        print(f"  ✗ listening check failed: {exc}")
    ff = os.environ.get("FFMPEG_PATH") or shutil.which("ffmpeg")
    print(f"  {'✓' if ff else '✗'} FFmpeg {ff or 'NOT FOUND (voice playback will not work)'}")
    try:
        s = load_settings()
    except ConfigError as exc:
        print(f"  ✗ {exc}"); return 1
    from bot.database import StorageError, check_storage
    try:
        check_storage(s.database_path)
        print(f"  ✓ Storage writable: {s.database_path.parent} (database {'exists' if s.database_path.exists() else 'will be created'})")
    except StorageError as exc:
        print(f"  ✗ {exc}"); problems += 1
    from bot.personality import PersonalityManager
    pm = PersonalityManager(s.personalities_dir, s.default_personality)
    try:
        pm.load()
        print(f"  ✓ Personalities: {', '.join(p.key for p in pm.all())}")
        for err in pm.errors:
            print(f"  ✗ {err}"); problems += 1
    except Exception as exc:
        print(f"  ✗ {exc}"); problems += 1
    print("All checks passed." if not problems else f"{problems} problem(s) found.")
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main())
