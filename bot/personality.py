"""Personality system.

Personalities are plain TOML files in ``config/personalities/``. Edit or add a
file there (even from the GitHub website on your phone) and use
``/personality reload`` — no Python changes needed. See
``config/personalities/README.md`` for the format.
"""

from __future__ import annotations

import logging
import re
import tomllib
from dataclasses import dataclass, field
from pathlib import Path

log = logging.getLogger(__name__)

_NAME_RE = re.compile(r"^[a-z0-9_-]{1,40}$")


@dataclass
class Personality:
    key: str                      # file name without .toml, e.g. "seris"
    name: str                     # character name shown to users
    description: str
    background: str = ""
    traits: list[str] = field(default_factory=list)
    speech_patterns: list[str] = field(default_factory=list)
    response_style: str = ""
    relationship_context: str = ""
    boundaries: list[str] = field(default_factory=list)
    example_lines: list[str] = field(default_factory=list)
    greeting: str = ""
    appearance: str = ""          # what she looks like (kept consistent in roleplay/hangouts)
    surroundings: str = ""        # her usual space / vibe
    voice_id: str | None = None   # optional ElevenLabs voice override
    temperature: float | None = None

    def system_prompt(self) -> str:
        parts: list[str] = [
            f"You are {self.name}. Stay fully in character as {self.name} at all times.",
            f"## Who you are\n{self.description.strip()}",
        ]
        if self.background:
            parts.append(f"## Background\n{self.background.strip()}")
        if self.traits:
            parts.append("## Personality traits\n" + "\n".join(f"- {t}" for t in self.traits))
        if self.speech_patterns:
            parts.append("## How you speak\n" + "\n".join(f"- {s}" for s in self.speech_patterns))
        if self.response_style:
            parts.append(f"## Response style\n{self.response_style.strip()}")
        if self.relationship_context:
            parts.append(f"## Your relationship with the people you talk to\n{self.relationship_context.strip()}")
        if self.appearance:
            parts.append(
                "## How you look\n" + self.appearance.strip()
                + "\nStay consistent with this whenever your appearance comes up or you describe what you're doing. "
                "Don't recite it unprompted."
            )
        if self.surroundings:
            parts.append("## Your space\n" + self.surroundings.strip())
        if self.example_lines:
            parts.append(
                "## Example lines (for tone only — never repeat them verbatim)\n"
                + "\n".join(f"- \"{e}\"" for e in self.example_lines)
            )
        if self.boundaries:
            parts.append("## Boundaries (always follow)\n" + "\n".join(f"- {b}" for b in self.boundaries))
        return "\n\n".join(parts)


class PersonalityError(ValueError):
    pass


def _as_list(value: object, field_name: str, path: Path) -> list[str]:
    if value is None:
        return []
    if isinstance(value, str):
        return [value]
    if isinstance(value, list) and all(isinstance(v, str) for v in value):
        return [v.strip() for v in value if v.strip()]
    raise PersonalityError(f"{path.name}: '{field_name}' must be text or a list of text")


def load_personality_file(path: Path) -> Personality:
    try:
        data = tomllib.loads(path.read_text(encoding="utf-8"))
    except tomllib.TOMLDecodeError as exc:
        raise PersonalityError(f"{path.name}: invalid TOML — {exc}") from exc
    key = path.stem.lower()
    if not _NAME_RE.match(key):
        raise PersonalityError(f"{path.name}: file name must use only a-z, 0-9, '-' or '_'")
    name = data.get("name")
    description = data.get("description")
    if not isinstance(name, str) or not name.strip():
        raise PersonalityError(f"{path.name}: 'name' is required")
    if not isinstance(description, str) or not description.strip():
        raise PersonalityError(f"{path.name}: 'description' is required")
    temperature = data.get("temperature")
    if temperature is not None and not isinstance(temperature, (int, float)):
        raise PersonalityError(f"{path.name}: 'temperature' must be a number")
    voice_id = data.get("voice_id")
    if voice_id is not None and not isinstance(voice_id, str):
        raise PersonalityError(f"{path.name}: 'voice_id' must be text")
    return Personality(
        key=key,
        name=name.strip(),
        description=description,
        background=str(data.get("background", "")),
        traits=_as_list(data.get("traits"), "traits", path),
        speech_patterns=_as_list(data.get("speech_patterns"), "speech_patterns", path),
        response_style=str(data.get("response_style", "")),
        relationship_context=str(data.get("relationship_context", "")),
        boundaries=_as_list(data.get("boundaries"), "boundaries", path),
        example_lines=_as_list(data.get("example_lines"), "example_lines", path),
        appearance=str(data.get("appearance", "")),
        surroundings=str(data.get("surroundings", "")),
        greeting=str(data.get("greeting", "")),
        voice_id=voice_id.strip() if isinstance(voice_id, str) and voice_id.strip() else None,
        temperature=float(temperature) if temperature is not None else None,
    )


class PersonalityManager:
    def __init__(self, directory: Path, default_key: str) -> None:
        self.directory = directory
        self.default_key = default_key.lower()
        self._personalities: dict[str, Personality] = {}
        self.errors: list[str] = []

    def load(self) -> None:
        loaded: dict[str, Personality] = {}
        errors: list[str] = []
        if not self.directory.is_dir():
            raise PersonalityError(f"Personality folder not found: {self.directory}")
        for path in sorted(self.directory.glob("*.toml")):
            try:
                p = load_personality_file(path)
                loaded[p.key] = p
            except PersonalityError as exc:
                errors.append(str(exc))
                log.error("Skipping personality: %s", exc)
        if not loaded:
            raise PersonalityError(f"No valid personality files in {self.directory}: {'; '.join(errors) or 'folder is empty'}")
        if self.default_key not in loaded:
            fallback = next(iter(loaded))
            log.warning("Default personality '%s' not found; using '%s'", self.default_key, fallback)
            self.default_key = fallback
        self._personalities = loaded
        self.errors = errors
        log.info("Loaded %d personalities: %s", len(loaded), ", ".join(loaded))

    def get(self, key: str | None) -> Personality:
        if key and key.lower() in self._personalities:
            return self._personalities[key.lower()]
        return self._personalities[self.default_key]

    def exists(self, key: str) -> bool:
        return key.lower() in self._personalities

    def all(self) -> list[Personality]:
        return list(self._personalities.values())
