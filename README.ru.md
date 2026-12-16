# Neurovia

[English](README.md) · [Русский](README.ru.md)

**Neurovia** — многофункциональный Telegram-бот для общения с ИИ, поиска музыки, обработки мультимедиа и управления приложением.

> Документация описывает реализацию текущего релиза. Если документация расходится с кодом, источником истины является код.

## Возможности

- **ИИ и общение:** диалог с историей, тематические роли, помощь с обучением и программированием, перевод, тексты и шутки.
- **Музыка:** поиск и загрузка аудио, поиск текстов песен, продолжение песни, распознавание музыки и подбор популярных треков исполнителя.
- **Мультимедиа:** анализ фотографий и стикеров, распознавание речи из голосовых сообщений.
- **Пользовательские инструменты:** главное меню, очистка истории и отмена музыкальных операций.
- **Администрирование:** реестр пользователей, карточки, модерация, диагностика API и контроль доступа.
- **Эксплуатация:** лимиты запросов, постоянные квоты Groq, SQLite-кэш, метрики, Silent Chat и отдельный Control Manager.

Подробный перечень сценариев, команд и ограничений: [Каталог возможностей](docs/FEATURES.md).

## Документация

| Документ | Содержание |
|---|---|
| [Каталог возможностей](docs/FEATURES.md) | Возможности бота, пользовательские сценарии, команды и административные инструменты |
| [Конфигурация](docs/CONFIGURATION.md) | Переменные окружения, обязательные и необязательные настройки |
| [Руководство разработчика](docs/DEVELOPMENT.md) | Архитектура, правила изменений, тесты и инженерные соглашения |
| [Control Manager](docs/CONTROL_MANAGER.md) | Удалённое управление основным процессом |
| [Архитектурные решения](docs/adr/README.md) | Решения по SQLite, IPC, квотам и очереди задач |

## Технологии

- Python 3.11+
- pyTelegramBotAPI, Groq API
- yt-dlp, ytmusicapi, ShazamIO, LyricsGenius
- Pillow, psutil, requests
- SQLite
- FFmpeg/FFprobe; Node.js может потребоваться для отдельных сценариев YouTube

## Требования

- Python 3.11 или новее.
- Telegram Bot Token и Groq API Key.
- Доступ в интернет.
- FFmpeg и FFprobe для обработки аудио.
- Node.js — при необходимости, в зависимости от окружения и сценария YouTube.

## Быстрый запуск (PowerShell)

Из корневой папки проекта:

```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install --upgrade pip
python -m pip install -r requirements.txt
Copy-Item .env.example .env
```

Заполни в `.env` обязательные `TELEGRAM_TOKEN` и `GROQ_API_KEY`, затем запусти:

```powershell
python main.py
```

Если активация окружения запрещена политикой PowerShell, используй интерпретатор напрямую:

```powershell
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
.\.venv\Scripts\python.exe main.py
```

Все настройки описаны в [`.env.example`](.env.example) и [руководстве по конфигурации](docs/CONFIGURATION.md). Не публикуй `.env`, токены и ключи.

## Тесты и качество кода

Установи зависимости разработки и запусти:

```powershell
python -m pip install -r requirements-dev.txt
python -m pytest -q
ruff check .
```

## Данные и журналы

- `storage/data/neurovia.sqlite3` — пользователи, история, квоты Groq, модерация и метрики.
- `storage/data/music_cache.sqlite3` — музыкальные метаданные и результаты поиска.
- `logs/` — журналы основного приложения и Control Manager.

Не удаляй базы SQLite и WAL-файлы при работающем приложении. Локальные данные, медиа, журналы и секреты не должны попадать в Git.

## Контакты и обратная связь

Нашли ошибку или хотите предложить улучшение? Создайте issue в репозитории или свяжитесь с автором проекта:

- **Telegram-бот:** [@NEUR0VIA_bot](https://t.me/NEUR0VIA_bot) — работает в ознакомительном режиме в рамках дневных лимитов API.
- **Автор:** [@ur_rnaster](https://t.me/ur_rnaster)
- **YouTube:** [@whtfly](https://www.youtube.com/@whtfly)
- **TikTok:** [@whtflyx](https://www.tiktok.com/@whtflyx)

---

[English documentation](README.md)
