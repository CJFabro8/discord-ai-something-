# Personalities

Each `.toml` file in this folder is one personality. The file name (without `.toml`) is its ID, used in
`/personality set <id>`. Use only lowercase letters, numbers, `-` and `_` in file names.

You can edit these files directly on github.com (tap the file → pencil icon → edit → **Commit changes**).
After the host pulls the change (redeploy/restart), run `/personality reload` in Discord — or just restart.

| Field                  | Required | What it does                                                     |
|------------------------|----------|------------------------------------------------------------------|
| `name`                 | yes      | Character name                                                   |
| `description`          | yes      | Who the character is                                             |
| `background`           | no       | Backstory / context                                              |
| `traits`               | no       | List of behavioural traits                                       |
| `speech_patterns`      | no       | List describing how they talk                                    |
| `response_style`       | no       | Length, tone, formatting                                         |
| `relationship_context` | no       | How they relate to the people they talk to                       |
| `example_lines`        | no       | Sample lines for tone (never repeated verbatim)                  |
| `boundaries`           | no       | Rules the character always follows                               |
| `greeting`             | no       | Spoken when joining a voice channel                              |
| `appearance`           | no       | What the character looks like (kept consistent, shown on the panel) |
| `surroundings`         | no       | Their usual space / vibe                                         |
| `voice_id`             | no       | ElevenLabs voice for this personality                            |
| `temperature`          | no       | Creativity, 0.0–1.5 (default from `AI_TEMPERATURE`)              |

TOML tips: text in `"quotes"`, multi-line text in `"""triple quotes"""`, lists in `[ "a", "b" ]`.
If a file has a mistake, the bot logs the error, skips that file and `/personality list` shows a warning.

The default personality is set by the `DEFAULT_PERSONALITY` environment variable (default `seris`).
Server admins (Manage Server permission) can pick a different one per server with `/personality set`.
