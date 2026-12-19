# Neurovia

[English](README.md) · [Русский](README.ru.md)

**Neurovia** is a multifunctional Telegram bot for AI conversations, music discovery, multimedia processing, and application management.

> The documentation describes the implementation in the current release. If documentation and code differ, the code is the source of truth.

## Features

- **AI assistant:** conversational AI with history, specialized roles, help with learning and programming, translation, writing, and humor.
- **Music:** audio search and downloads, song lyrics, track continuation, music recognition, and popular-track discovery. YouTube bot-check/sign-in failures suppress YouTube choices for the current search session; a new search restores them. Artist parsing is best-effort, and cookie-based authentication or CAPTCHA bypass is intentionally unsupported.
- **Multimedia:** photo and sticker analysis, speech recognition for Telegram voice messages.
- **User tools:** interactive main menu, conversation history cleanup, and cancellation of music operations.
- **Administration:** user registry, user profiles, moderation, API diagnostics, and access control.
- **Operations:** request limits, persistent Groq quotas, SQLite caching, daily reports, Silent Chat, and a separate Control Manager.

See the [Feature Catalog](docs/FEATURES.md) for supported scenarios, commands, and limitations.

## Documentation

| Document | Description |
|---|---|
| [Feature Catalog](docs/FEATURES.md) | Bot capabilities, user scenarios, commands, and administrative tools |
| [Music Architecture](docs/MUSIC_ARCHITECTURE.md) | Music search architecture, provider behavior, and known limitations |
| [Configuration](docs/CONFIGURATION.md) | Environment variables and required/optional settings |
| [Developer Guide](docs/DEVELOPMENT.md) | Architecture, contribution rules, tests, and engineering conventions |
| [Control Manager](docs/CONTROL_MANAGER.md) | Remote management of the main process |
| [Architecture Decision Records](docs/adr/README.md) | Decisions about SQLite, IPC, quotas, and task queues |

## Technology Stack

- Python 3.11+
- pyTelegramBotAPI, Groq API
- yt-dlp, ytmusicapi, ShazamIO, LyricsGenius
- Pillow, psutil, requests
- SQLite
- FFmpeg/FFprobe; Node.js may be required for certain YouTube scenarios

## Requirements

- Python 3.11 or newer.
- A Telegram Bot Token and a Groq API Key.
- Internet access.
- FFmpeg and FFprobe for audio processing.
- Node.js when required by the selected YouTube workflow and environment.

## Quick Start (PowerShell)

Run these commands from the project root:

```powershell
py -3 -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install --upgrade pip
python -m pip install -r requirements.txt
Copy-Item .env.example .env
```

Set the required `TELEGRAM_TOKEN` and `GROQ_API_KEY` values in `.env`, then start the bot:

```powershell
python main.py
```

If PowerShell blocks virtual-environment activation, use the interpreter directly:

```powershell
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
.\.venv\Scripts\python.exe main.py
```

All settings are documented in [`.env.example`](.env.example) and the [configuration guide](docs/CONFIGURATION.md). Never commit `.env` files, tokens, or API keys.

## Tests and Code Quality

Install development dependencies and run:

```powershell
python -m pip install -r requirements-dev.txt
python -m pytest -q
ruff check .
```

## Data and Logs

- `storage/data/neurovia.sqlite3` — users, conversation history, Groq quotas, moderation, and metrics.
- `storage/data/music_cache.sqlite3` — music metadata and search results.
- `logs/` — application and Control Manager logs.

Do not delete SQLite databases or WAL files while the application is running. Local data, media, logs, and secrets must not be committed to Git.

## Feedback and Contacts

Found a bug or have an idea? Open an issue in the repository or contact the project author:

- **Telegram bot:** [@NEUR0VIA_bot](https://t.me/NEUR0VIA_bot) — currently available in limited introductory mode, subject to daily API quotas.
- **Author:** [@ur_rnaster](https://t.me/ur_rnaster)
- **YouTube:** [@whtfly](https://www.youtube.com/@whtfly)
- **TikTok:** [@whtflyx](https://www.tiktok.com/@whtflyx)

---

[Русская версия документации](README.ru.md)
