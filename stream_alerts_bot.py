#!/usr/bin/env python3
"""Telegram-бот: следит за одним стримером на Twitch и присылает уведомление о начале стрима.

Используется только стандартная библиотека Python (без pip-зависимостей).
"""

from __future__ import annotations

import argparse
import enum
import html
import json
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

TWITCH_TOKEN_URL = "https://id.twitch.tv/oauth2/token"
TWITCH_HELIX_BASE = "https://api.twitch.tv/helix/"
TWITCH_TIMEOUT = 30
TELEGRAM_TIMEOUT = 60


class BotError(Exception):
    """Базовая ошибка бота."""


class ConfigError(BotError):
    """Ошибка конфигурации."""


class TwitchApiError(BotError):
    """Ошибка Twitch API."""


class TelegramApiError(BotError):
    """Ошибка Telegram Bot API."""


def log(message: str) -> None:
    print(f"[{datetime.now():%Y-%m-%d %H:%M:%S}] {message}", flush=True)


def truncate(text: str, limit: int) -> str:
    return text if len(text) <= limit else text[: limit - 1] + "…"


# ---------------------------------------------------------------------------
# Конфигурация
# ---------------------------------------------------------------------------


@dataclass
class TwitchSettings:
    client_id: str = ""
    client_secret: str = ""
    login: str = ""


@dataclass
class TelegramSettings:
    token: str = ""
    chat_id: int = 0


@dataclass
class Settings:
    twitch: TwitchSettings = field(default_factory=TwitchSettings)
    telegram: TelegramSettings = field(default_factory=TelegramSettings)
    poll_interval_seconds: int = 60
    notify_on_end: bool = False
    use_thumbnail: bool = True
    send_startup_message: bool = False
    proxy_url: str = ""


ENV_VARS = (
    "TWITCH_CLIENT_ID",
    "TWITCH_CLIENT_SECRET",
    "TWITCH_LOGIN",
    "TELEGRAM_BOT_TOKEN",
    "TELEGRAM_CHAT_ID",
    "POLL_INTERVAL_SECONDS",
    "NOTIFY_ON_END",
    "USE_THUMBNAIL",
    "SEND_STARTUP_MESSAGE",
    "PROXY_URL",
)


def env_override_names() -> list[str]:
    """Какие переменные окружения реально перекрывают значения из config.json."""
    return [name for name in ENV_VARS if os.environ.get(name, "").strip()]


def _get_ci(mapping: dict[str, Any], name: str, default: Any = None) -> Any:
    """Регистронезависимый доступ к ключу словаря."""
    if name in mapping:
        return mapping[name]
    lowered = name.lower()
    for key, value in mapping.items():
        if key.lower() == lowered:
            return value
    return default


def _as_int(value: Any, name: str) -> int:
    if isinstance(value, bool):
        raise ConfigError(f"Поле {name} должно быть целым числом.")
    if isinstance(value, int):
        return value
    if isinstance(value, str) and value.strip().lstrip("+-").isdigit():
        return int(value.strip())
    raise ConfigError(f"Поле {name} должно быть целым числом, получено: {value!r}")


def _as_bool(value: Any, name: str) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        lowered = value.strip().lower()
        if lowered in {"1", "true", "yes", "on"}:
            return True
        if lowered in {"0", "false", "no", "off"}:
            return False
    raise ConfigError(f"Поле {name} должно быть true/false, получено: {value!r}")


def _env(name: str, fallback: str) -> str:
    value = os.environ.get(name)
    return value.strip() if value and value.strip() else fallback


def _env_bool(name: str, fallback: bool) -> bool:
    value = os.environ.get(name)
    return fallback if value is None or not value.strip() else _as_bool(value, name)


def find_config_path(explicit: str | None = None) -> Path | None:
    if explicit:
        path = Path(explicit).expanduser()
        return path if path.is_file() else None
    for candidate in (Path.cwd() / "config.json", Path(__file__).resolve().parent / "config.json"):
        if candidate.is_file():
            return candidate
    return None


def _apply_file(settings: Settings, data: dict[str, Any]) -> None:
    twitch = _get_ci(data, "twitch") or {}
    telegram = _get_ci(data, "telegram") or {}

    if isinstance(twitch, dict):
        settings.twitch.client_id = str(_get_ci(twitch, "clientId", "") or "")
        settings.twitch.client_secret = str(_get_ci(twitch, "clientSecret", "") or "")
        settings.twitch.login = str(_get_ci(twitch, "login", "") or "")

    if isinstance(telegram, dict):
        settings.telegram.token = str(_get_ci(telegram, "token", "") or "")
        settings.telegram.chat_id = _as_int(_get_ci(telegram, "chatId", 0), "telegram.chatId")

    settings.poll_interval_seconds = _as_int(
        _get_ci(data, "pollIntervalSeconds", 60), "pollIntervalSeconds"
    )
    settings.notify_on_end = _as_bool(_get_ci(data, "notifyOnEnd", False), "notifyOnEnd")
    settings.use_thumbnail = _as_bool(_get_ci(data, "useThumbnail", True), "useThumbnail")
    settings.send_startup_message = _as_bool(
        _get_ci(data, "sendStartupMessage", False), "sendStartupMessage"
    )
    settings.proxy_url = str(_get_ci(data, "proxyUrl", "") or "")


def _apply_env(settings: Settings) -> None:
    settings.twitch.client_id = _env("TWITCH_CLIENT_ID", settings.twitch.client_id)
    settings.twitch.client_secret = _env("TWITCH_CLIENT_SECRET", settings.twitch.client_secret)
    settings.twitch.login = _env("TWITCH_LOGIN", settings.twitch.login)
    settings.telegram.token = _env("TELEGRAM_BOT_TOKEN", settings.telegram.token)
    settings.proxy_url = _env("PROXY_URL", settings.proxy_url)

    chat_id = _env("TELEGRAM_CHAT_ID", "")
    if chat_id:
        settings.telegram.chat_id = _as_int(chat_id, "TELEGRAM_CHAT_ID")

    interval = _env("POLL_INTERVAL_SECONDS", "")
    if interval:
        settings.poll_interval_seconds = _as_int(interval, "POLL_INTERVAL_SECONDS")

    settings.notify_on_end = _env_bool("NOTIFY_ON_END", settings.notify_on_end)
    settings.use_thumbnail = _env_bool("USE_THUMBNAIL", settings.use_thumbnail)
    settings.send_startup_message = _env_bool("SEND_STARTUP_MESSAGE", settings.send_startup_message)


def normalize_login(login: str) -> str:
    """Принимает как "nickname", так и "https://www.twitch.tv/nickname"."""
    value = login.strip()
    if not value:
        return value
    value = value.split("?", 1)[0].split("#", 1)[0]
    if "/" in value and not value.endswith("/"):
        value = value.rsplit("/", 1)[1]
    return value.strip().lower()


def _normalize(settings: Settings) -> None:
    settings.twitch.client_id = settings.twitch.client_id.strip()
    settings.twitch.client_secret = settings.twitch.client_secret.strip()
    settings.telegram.token = settings.telegram.token.strip()
    settings.proxy_url = settings.proxy_url.strip()
    settings.twitch.login = normalize_login(settings.twitch.login)


def _validate(settings: Settings) -> None:
    missing: list[str] = []
    if not settings.twitch.login:
        missing.append("twitch.login (TWITCH_LOGIN)")
    if not settings.telegram.token:
        missing.append("telegram.token (TELEGRAM_BOT_TOKEN)")
    if settings.telegram.chat_id == 0:
        missing.append("telegram.chatId (TELEGRAM_CHAT_ID)")

    if missing:
        raise ConfigError("Не заполнены обязательные поля: " + ", ".join(missing) + ".")

    if bool(settings.twitch.client_id) != bool(settings.twitch.client_secret):
        raise ConfigError(
            "Укажите twitch.clientId и twitch.clientSecret вместе, либо оставьте оба пустыми — "
            "тогда бот работает через публичный веб-API Twitch без ключей."
        )

    if settings.poll_interval_seconds <= 0:
        raise ConfigError("pollIntervalSeconds должен быть больше нуля.")
    settings.poll_interval_seconds = max(10, min(3600, settings.poll_interval_seconds))

    if settings.proxy_url and "://" not in settings.proxy_url:
        raise ConfigError(
            "proxyUrl должен быть абсолютным адресом (например http://127.0.0.1:8080), "
            f"получено: {settings.proxy_url}"
        )


def load_settings(validate: bool = True, explicit_path: str | None = None) -> Settings:
    """Читает config.json (если он есть) и применяет переменные окружения (у них приоритет)."""
    path = find_config_path(explicit_path)
    settings = Settings()

    if path is not None:
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except json.JSONDecodeError as exc:
            raise ConfigError(f"Файл {path} содержит некорректный JSON: {exc}") from exc
        except OSError as exc:
            raise ConfigError(f"Не удалось прочитать {path}: {exc}") from exc
        if not isinstance(data, dict):
            raise ConfigError(f"Файл {path} должен содержать JSON-объект.")
        _apply_file(settings, data)

    _apply_env(settings)
    _normalize(settings)

    if validate:
        try:
            _validate(settings)
        except ConfigError as exc:
            if path is None:
                raise ConfigError(
                    f"{exc} Файл config.json не найден: скопируйте config.example.json в config.json "
                    "или задайте значения переменными окружения."
                ) from exc
            raise

    return settings


# ---------------------------------------------------------------------------
# HTTP-транспорт
# ---------------------------------------------------------------------------


def build_opener(proxy_url: str = "") -> urllib.request.OpenerDirector:
    """opener с прокси (http/https) или без него."""
    if proxy_url:
        return urllib.request.build_opener(
            urllib.request.ProxyHandler({"http": proxy_url, "https": proxy_url})
        )
    return urllib.request.build_opener()


def http_request(
    opener: urllib.request.OpenerDirector,
    url: str,
    *,
    method: str = "GET",
    data: bytes | None = None,
    headers: dict[str, str] | None = None,
    timeout: int = 30,
) -> tuple[int, str]:
    """Возвращает (статус, текст ответа). Сетевые сбои превращает в BotError."""
    host = urllib.parse.urlsplit(url).netloc
    request = urllib.request.Request(url, data=data, method=method, headers=headers or {})
    try:
        with opener.open(request, timeout=timeout) as response:
            return response.status, response.read().decode("utf-8", errors="replace")
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read().decode("utf-8", errors="replace")
    except urllib.error.URLError as exc:
        raise BotError(f"Нет соединения с {host}: {exc.reason}") from exc
    except TimeoutError as exc:
        raise BotError(f"Таймаут при обращении к {host}") from exc
    except OSError as exc:
        raise BotError(f"Сетевая ошибка при обращении к {host}: {exc}") from exc


# ---------------------------------------------------------------------------
# Twitch
# ---------------------------------------------------------------------------


@dataclass
class StreamInfo:
    id: str
    user_login: str
    user_name: str
    title: str
    game_name: str
    viewer_count: int
    started_at: datetime
    thumbnail_url: str


class TwitchClient:
    """client_credentials токен + запрос статуса стрима через Helix API."""

    def __init__(
        self,
        client_id: str,
        client_secret: str,
        *,
        opener: urllib.request.OpenerDirector | None = None,
        token_url: str = TWITCH_TOKEN_URL,
        helix_base: str = TWITCH_HELIX_BASE,
        timeout: int = TWITCH_TIMEOUT,
    ) -> None:
        self._client_id = client_id
        self._client_secret = client_secret
        self._opener = opener or build_opener()
        self._token_url = token_url
        self._helix_base = helix_base.rstrip("/") + "/"
        self._timeout = timeout
        self._token: str | None = None
        self._token_expires_at = 0.0

    def get_stream(self, login: str) -> StreamInfo | None:
        """Активный стрим канала или None, если канал оффлайн."""
        payload = self._helix_get(
            "streams?" + urllib.parse.urlencode({"user_login": login, "first": 1})
        )
        data = payload.get("data") or []
        if not data:
            return None

        item = data[0]
        started_at = datetime.now(timezone.utc)
        raw_started = item.get("started_at")
        if isinstance(raw_started, str):
            try:
                started_at = datetime.fromisoformat(raw_started.replace("Z", "+00:00"))
            except ValueError:
                pass

        return StreamInfo(
            id=str(item.get("id") or ""),
            user_login=item.get("user_login") or login,
            user_name=item.get("user_name") or login,
            title=item.get("title") or "",
            game_name=item.get("game_name") or "",
            viewer_count=int(item.get("viewer_count") or 0),
            started_at=started_at,
            thumbnail_url=item.get("thumbnail_url") or "",
        )

    def get_user_name(self, login: str) -> str | None:
        """Отображаемое имя канала или None, если логин не существует."""
        payload = self._helix_get("users?" + urllib.parse.urlencode({"login": login}))
        data = payload.get("data") or []
        if not data:
            return None
        return data[0].get("display_name") or login

    def _helix_get(self, relative_url: str) -> dict[str, Any]:
        for attempt in range(2):
            token = self._access_token(force_refresh=attempt > 0)
            status, body = http_request(
                self._opener,
                self._helix_base + relative_url,
                headers={"Client-Id": self._client_id, "Authorization": f"Bearer {token}"},
                timeout=self._timeout,
            )
            if status == 401 and attempt == 0:
                continue  # токен протух — перевыпустим и повторим один раз
            if status != 200:
                raise TwitchApiError(f"Twitch API вернул HTTP {status}: {truncate(body, 300)}")
            try:
                return json.loads(body)
            except json.JSONDecodeError as exc:
                raise TwitchApiError(f"Twitch API вернул не JSON: {truncate(body, 300)}") from exc

        raise TwitchApiError("Не удалось авторизоваться в Twitch API (401 после обновления токена).")

    def _access_token(self, force_refresh: bool = False) -> str:
        if not force_refresh and self._token and time.time() < self._token_expires_at:
            return self._token

        body = urllib.parse.urlencode(
            {
                "client_id": self._client_id,
                "client_secret": self._client_secret,
                "grant_type": "client_credentials",
            }
        ).encode()
        status, text = http_request(
            self._opener,
            self._token_url,
            method="POST",
            data=body,
            headers={"Content-Type": "application/x-www-form-urlencoded"},
            timeout=self._timeout,
        )
        if status != 200:
            raise TwitchApiError(
                f"Не удалось получить токен Twitch (HTTP {status}): {truncate(text, 300)}. "
                "Проверьте twitch.clientId и twitch.clientSecret."
            )

        try:
            payload = json.loads(text)
        except json.JSONDecodeError as exc:
            raise TwitchApiError(
                f"Twitch вернул не JSON при выдаче токена: {truncate(text, 300)}"
            ) from exc

        token = payload.get("access_token")
        if not token:
            raise TwitchApiError("Twitch не вернул access_token.")

        expires_in = int(payload.get("expires_in") or 3600)
        self._token = token
        self._token_expires_at = time.time() + max(60, expires_in - 120)
        return token


# ---------------------------------------------------------------------------
# Twitch без ключей (публичный веб-API)
# ---------------------------------------------------------------------------

# Client-ID публичного веб-клиента twitch.tv — тот же, что использует сам сайт.
# Секрета у него нет, поэтому ключи разработчика Twitch не нужны.
TWITCH_WEB_CLIENT_ID = "kimne78kx3ncx6brgo4mv6wki5h1ko"
TWITCH_GQL_URL = "https://gql.twitch.tv/gql"
TWITCH_GQL_QUERY = (
    "query StreamStatus($login:String!){user(login:$login){id login displayName "
    "stream{id title viewersCount createdAt game{name} previewImageURL(width:640,height:360)}}}"
)


class TwitchWebClient:
    """Статус стрима через публичный веб-API Twitch (gql.twitch.tv) — без client id/secret."""

    def __init__(
        self,
        *,
        opener: urllib.request.OpenerDirector | None = None,
        gql_url: str = TWITCH_GQL_URL,
        timeout: int = TWITCH_TIMEOUT,
    ) -> None:
        self._opener = opener or build_opener()
        self._gql_url = gql_url
        self._timeout = timeout

    def get_stream(self, login: str) -> StreamInfo | None:
        """Активный стрим канала или None, если канал оффлайн."""
        user = self._user(login)
        if not user:
            return None

        stream = user.get("stream")
        if not isinstance(stream, dict):
            return None

        started_at = datetime.now(timezone.utc)
        raw_started = stream.get("createdAt")
        if isinstance(raw_started, str):
            try:
                started_at = datetime.fromisoformat(raw_started.replace("Z", "+00:00"))
            except ValueError:
                pass

        game = stream.get("game")
        game_name = ""
        if isinstance(game, dict):
            game_name = game.get("name") or ""

        return StreamInfo(
            id=str(stream.get("id") or ""),
            user_login=user.get("login") or login,
            user_name=user.get("displayName") or login,
            title=stream.get("title") or "",
            game_name=game_name,
            viewer_count=int(stream.get("viewersCount") or 0),
            started_at=started_at,
            thumbnail_url=stream.get("previewImageURL") or "",
        )

    def get_user_name(self, login: str) -> str | None:
        """Отображаемое имя канала или None, если логин не существует."""
        user = self._user(login)
        if not user:
            return None
        return user.get("displayName") or login

    def _user(self, login: str) -> dict[str, Any] | None:
        payload = [
            {
                "operationName": "StreamStatus",
                "variables": {"login": login},
                "query": TWITCH_GQL_QUERY,
            }
        ]
        status, text = http_request(
            self._opener,
            self._gql_url,
            method="POST",
            data=json.dumps(payload).encode("utf-8"),
            headers={"Client-ID": TWITCH_WEB_CLIENT_ID, "Content-Type": "application/json"},
            timeout=self._timeout,
        )
        if status != 200:
            raise TwitchApiError(f"Twitch GQL вернул HTTP {status}: {truncate(text, 300)}")

        try:
            body = json.loads(text)
        except json.JSONDecodeError as exc:
            raise TwitchApiError(f"Twitch GQL вернул не JSON: {truncate(text, 300)}") from exc

        item = body[0] if isinstance(body, list) and body else {}
        if not isinstance(item, dict):
            raise TwitchApiError(f"Twitch GQL: неожиданный ответ — {truncate(text, 300)}")

        errors = item.get("errors")
        if errors:
            raise TwitchApiError(
                f"Twitch GQL: {truncate(json.dumps(errors, ensure_ascii=False), 300)}"
            )

        user = (item.get("data") or {}).get("user")
        return user if isinstance(user, dict) else None


def twitch_mode(settings: Settings) -> str:
    """'api' — официальный Helix с ключами, 'web' — публичный веб-API без ключей."""
    return "api" if (settings.twitch.client_id and settings.twitch.client_secret) else "web"


def build_twitch_client(
    settings: Settings, opener: urllib.request.OpenerDirector | None = None
) -> TwitchClient | TwitchWebClient:
    opener = opener or build_opener(settings.proxy_url)
    if twitch_mode(settings) == "api":
        return TwitchClient(
            settings.twitch.client_id, settings.twitch.client_secret, opener=opener
        )
    return TwitchWebClient(opener=opener)


# ---------------------------------------------------------------------------
# Telegram
# ---------------------------------------------------------------------------


@dataclass
class ChatInfo:
    chat_id: int
    type: str
    title: str


UPDATE_MESSAGE_KEYS = (
    "message",
    "edited_message",
    "channel_post",
    "edited_channel_post",
    "my_chat_member",
)

# Подсказки к частым ошибкам Bot API (порядок важен: частные случаи идут раньше общих).
TELEGRAM_ERROR_HINTS: tuple[tuple[str, str], ...] = (
    ("unauthorized", "Проверьте telegram.token — нужен токен от @BotFather вида 123456789:AA..."),
    ("chat not found", "Проверьте telegram.chatId. Свой id узнайте командой --discover-chat, "
                       "предварительно отправив боту /start."),
    ("bot can't initiate conversation", "Откройте чат с ботом в Telegram и нажмите Start (или отправьте /start), "
                                        "после этого бот сможет вам писать."),
    ("bot was blocked by the user", "Вы заблокировали бота — разблокируйте его в чате с ним."),
    ("bot was kicked", "Бот удалён из чата — добавьте его обратно."),
    ("not found", "Проверьте telegram.token — похоже, он неполный или неверный."),
)


def _telegram_hint(description: str) -> str:
    lowered = description.lower()
    for fragment, hint in TELEGRAM_ERROR_HINTS:
        if fragment in lowered:
            return f" {hint}"
    return ""


class TelegramClient:
    """Минимальный клиент Telegram Bot API."""

    def __init__(
        self,
        token: str,
        *,
        opener: urllib.request.OpenerDirector | None = None,
        base_url: str | None = None,
        timeout: int = TELEGRAM_TIMEOUT,
    ) -> None:
        if not token or not token.strip():
            raise ConfigError("Токен Telegram-бота не задан.")
        self._opener = opener or build_opener()
        self._base_url = (
            base_url.rstrip("/") + "/" if base_url else f"https://api.telegram.org/bot{token.strip()}/"
        )
        self._timeout = timeout

    def get_me(self) -> str | None:
        """Имя бота (без @) — заодно проверка, что токен рабочий."""
        result = self._call("getMe").get("result") or {}
        return result.get("username")

    def send_message(self, chat_id: int, html_text: str) -> None:
        self._call(
            "sendMessage",
            {
                "chat_id": chat_id,
                "text": html_text,
                "parse_mode": "HTML",
                "link_preview_options": {"is_disabled": True},
            },
        )

    def try_send_photo(self, chat_id: int, photo_url: str, html_caption: str) -> bool:
        """True при успехе; False — нужен фолбэк на текстовое сообщение."""
        try:
            self._call(
                "sendPhoto",
                {
                    "chat_id": chat_id,
                    "photo": photo_url,
                    "caption": html_caption,
                    "parse_mode": "HTML",
                },
            )
            return True
        except TelegramApiError:
            return False

    def get_chats(self) -> list[ChatInfo]:
        """chat_id из последних апдейтов — помогает узнать свой chat_id."""
        payload = self._call("getUpdates")
        chats: dict[int, ChatInfo] = {}
        for update in payload.get("result") or []:
            if not isinstance(update, dict):
                continue
            for key in UPDATE_MESSAGE_KEYS:
                message = update.get(key)
                if not isinstance(message, dict):
                    continue
                chat = message.get("chat")
                if not isinstance(chat, dict):
                    continue
                chat_id = chat.get("id")
                if not isinstance(chat_id, int):
                    continue
                title = (
                    chat.get("title")
                    or chat.get("username")
                    or chat.get("first_name")
                    or "(без названия)"
                )
                chats[chat_id] = ChatInfo(
                    chat_id=chat_id, type=chat.get("type") or "unknown", title=title
                )
        return list(chats.values())

    def _call(self, method: str, payload: dict[str, Any] | None = None) -> dict[str, Any]:
        data = None if payload is None else json.dumps(payload, ensure_ascii=False).encode("utf-8")
        headers = {"Content-Type": "application/json"} if payload is not None else {}
        status, text = http_request(
            self._opener,
            self._base_url + method,
            method="GET" if payload is None else "POST",
            data=data,
            headers=headers,
            timeout=self._timeout,
        )

        try:
            body = json.loads(text)
        except json.JSONDecodeError as exc:
            raise TelegramApiError(f"Telegram {method}: HTTP {status} — {truncate(text, 300)}") from exc

        if status != 200 or not body.get("ok", False):
            description = body.get("description") or truncate(text, 300)
            raise TelegramApiError(
                f"Telegram {method}: HTTP {status} — {description}{_telegram_hint(description)}"
            )

        return body


# ---------------------------------------------------------------------------
# Логика уведомлений
# ---------------------------------------------------------------------------


class StreamEvent(enum.Enum):
    NONE = "none"
    STARTED = "started"
    ENDED = "ended"


class StreamStateTracker:
    """Хранит состояние «канал в эфире / id обработанного стрима» и выдаёт события для уведомлений."""

    def __init__(self, notify_on_end: bool) -> None:
        self._notify_on_end = notify_on_end
        self._notified_stream_id: str | None = None
        self._previous_stream_id: str | None = None

    @property
    def is_live(self) -> bool:
        return self._notified_stream_id is not None

    def update(self, stream: StreamInfo | None) -> StreamEvent:
        self._previous_stream_id = self._notified_stream_id

        if stream is not None:
            if stream.id == self._notified_stream_id:
                return StreamEvent.NONE
            self._notified_stream_id = stream.id
            return StreamEvent.STARTED

        if self._notify_on_end and self._notified_stream_id is not None:
            self._notified_stream_id = None
            return StreamEvent.ENDED

        return StreamEvent.NONE

    def rollback(self) -> None:
        """Откат последнего update: уведомление не отправилось, попробуем ещё раз."""
        self._notified_stream_id = self._previous_stream_id


def build_started_message(stream: StreamInfo) -> str:
    lines = [
        "🔴 <b>Стрим начался!</b>",
        "",
        f"<b>{html.escape(stream.user_name)}</b> в эфире",
    ]
    if stream.game_name:
        lines.append(f"🎮 {html.escape(stream.game_name)}")
    if stream.title:
        lines.append(f"📝 {html.escape(stream.title)}")
    lines.append(f"👀 Зрителей: {stream.viewer_count}")
    lines.append(f"🕒 Начало: {stream.started_at.astimezone():%H:%M %d.%m.%Y}")
    lines.append("")
    lines.append(
        f'<a href="https://www.twitch.tv/{html.escape(stream.user_login)}">Смотреть на Twitch</a>'
    )
    return "\n".join(lines)


def build_ended_message(display_name: str, login: str) -> str:
    return (
        "⚫️ <b>Стрим закончился</b>\n\n"
        f"<b>{html.escape(display_name)}</b> завершил эфир.\n"
        f'<a href="https://www.twitch.tv/{html.escape(login)}">Канал на Twitch</a>'
    )


def notify_started(stream: StreamInfo, settings: Settings, telegram: TelegramClient) -> None:
    text = build_started_message(stream)

    if settings.use_thumbnail and stream.thumbnail_url:
        thumbnail = stream.thumbnail_url.replace("{width}", "640").replace("{height}", "360")
        if telegram.try_send_photo(settings.telegram.chat_id, thumbnail, truncate(text, 1024)):
            log("Уведомление отправлено (с превью).")
            return

    telegram.send_message(settings.telegram.chat_id, text)
    log("Уведомление отправлено (текстом).")


# ---------------------------------------------------------------------------
# Режимы запуска
# ---------------------------------------------------------------------------


def run_polling(settings: Settings) -> int:
    opener = build_opener(settings.proxy_url)
    twitch = build_twitch_client(settings, opener)
    telegram = TelegramClient(settings.telegram.token, opener=opener)

    login = settings.twitch.login
    log(
        "Twitch: публичный веб-API без ключей"
        if twitch_mode(settings) == "web"
        else "Twitch: официальный Helix API (clientId/clientSecret заданы)"
    )
    display_name = twitch.get_user_name(login)
    if display_name is None:
        raise ConfigError(f"Канал Twitch «{login}» не найден. Проверьте twitch.login.")

    log(f"Канал: {display_name} — https://www.twitch.tv/{login}")
    try:
        bot_name = telegram.get_me()
        log(f"Бот: @{bot_name}, чат: {settings.telegram.chat_id}")
    except BotError as exc:
        log(f"Предупреждение: не удалось проверить токен Telegram ({exc}). Продолжаю опрос.")
    log(f"Интервал опроса: {settings.poll_interval_seconds} с. Остановка — Ctrl+C.")

    if settings.send_startup_message:
        try:
            telegram.send_message(
                settings.telegram.chat_id,
                "✅ <b>Бот запущен</b>\n"
                f"Отслеживаю стрим <b>{html.escape(display_name)}</b> "
                f"(twitch.tv/{html.escape(login)}).",
            )
        except BotError as exc:
            log(f"Не удалось отправить сообщение о запуске: {exc}")

    tracker = StreamStateTracker(settings.notify_on_end)
    offline_logged = False

    while True:
        try:
            stream = twitch.get_stream(login)

            if stream is None and not offline_logged:
                log("Стрим не идёт.")
                offline_logged = True
            elif stream is not None:
                offline_logged = False

            event = tracker.update(stream)
            if event is StreamEvent.STARTED and stream is not None:
                log(
                    f"Стрим идёт: «{stream.title}» ({stream.game_name}), "
                    f"зрителей {stream.viewer_count}, id {stream.id}."
                )
                notify_started(stream, settings, telegram)
            elif event is StreamEvent.ENDED:
                log("Стрим закончился.")
                telegram.send_message(
                    settings.telegram.chat_id, build_ended_message(display_name, login)
                )
                log("Отправлено уведомление об окончании стрима.")

            time.sleep(settings.poll_interval_seconds)
        except KeyboardInterrupt:
            log("Останавливаюсь...")
            return 0
        except Exception as exc:  # цикл не должен падать из-за сетевых сбоев
            tracker.rollback()
            log(f"Ошибка опроса: {exc} Повтор через 15 с.")
            try:
                time.sleep(15)
            except KeyboardInterrupt:
                log("Останавливаюсь...")
                return 0


def run_once(settings: Settings) -> int:
    opener = build_opener(settings.proxy_url)
    twitch = build_twitch_client(settings, opener)
    display_name = twitch.get_user_name(settings.twitch.login)
    if display_name is None:
        raise ConfigError(
            f"Канал Twitch «{settings.twitch.login}» не найден. Проверьте twitch.login."
        )

    stream = twitch.get_stream(settings.twitch.login)
    if stream is None:
        print(f"{display_name}: стрим не идёт.")
    else:
        print(
            f"{display_name}: стрим ИДЁТ — «{stream.title}» ({stream.game_name}), "
            f"зрителей {stream.viewer_count}, id {stream.id}"
        )
    return 0


def run_test(settings: Settings) -> int:
    opener = build_opener(settings.proxy_url)
    telegram = TelegramClient(settings.telegram.token, opener=opener)
    telegram.send_message(
        settings.telegram.chat_id,
        "🧪 <b>Тестовое сообщение</b>\n"
        "Если вы это видите — уведомления о стримах будут приходить в этот чат.",
    )
    log(f"Тестовое сообщение отправлено в чат {settings.telegram.chat_id}.")
    return 0


def run_discover_chat(settings: Settings) -> int:
    opener = build_opener(settings.proxy_url)
    telegram = TelegramClient(settings.telegram.token, opener=opener)
    chats = telegram.get_chats()
    if not chats:
        print(
            "Апдейтов нет. Напишите что-нибудь боту в Telegram "
            "(или добавьте его в нужный чат) и повторите команду."
        )
        return 0

    for chat in chats:
        print(f"chat_id: {chat.chat_id}  тип: {chat.type}  название: {chat.title}")
    return 0


def read_state(state_path: str) -> str | None:
    """id стрима, о котором уже уведомили (для запусков по расписанию)."""
    path = Path(state_path)
    if not path.is_file():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        log(f"Предупреждение: не читается {state_path} ({exc}) — считаю состояние пустым.")
        return None
    if not isinstance(data, dict):
        return None
    value = data.get("notified_stream_id")
    return str(value) if value else None


def write_state(state_path: str, stream_id: str | None) -> None:
    path = Path(state_path)
    payload = {
        "notified_stream_id": stream_id,
        "updated_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
    }
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def run_check(settings: Settings, state_path: str) -> int:
    """Один опрос для запуска по расписанию (GitHub Actions): состояние хранится в файле."""
    opener = build_opener(settings.proxy_url)
    twitch = build_twitch_client(settings, opener)
    telegram = TelegramClient(settings.telegram.token, opener=opener)

    login = settings.twitch.login
    display_name = twitch.get_user_name(login)
    if display_name is None:
        raise ConfigError(f"Канал Twitch «{login}» не найден. Проверьте twitch.login.")

    notified_id = read_state(state_path)
    stream = twitch.get_stream(login)

    if stream is not None and stream.id != notified_id:
        log(
            f"Стрим идёт: «{stream.title}» ({stream.game_name}), "
            f"зрителей {stream.viewer_count}, id {stream.id}."
        )
        notify_started(stream, settings, telegram)
        write_state(state_path, stream.id)
        return 0

    if stream is None and notified_id is not None:
        if settings.notify_on_end:
            log("Стрим закончился.")
            telegram.send_message(
                settings.telegram.chat_id, build_ended_message(display_name, login)
            )
            log("Отправлено уведомление об окончании стрима.")
        write_state(state_path, None)
        return 0

    if stream is None:
        log("Стрим не идёт.")
    else:
        log(f"Стрим идёт (id {stream.id}), уведомление уже отправлялось.")
    return 0


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="stream_alerts_bot.py",
        description="Уведомления в Telegram о начале стрима на Twitch.",
    )
    parser.add_argument("--once", action="store_true", help="один раз проверить статус канала и выйти")
    parser.add_argument("--test", action="store_true", help="отправить тестовое сообщение в Telegram")
    parser.add_argument(
        "--check",
        action="store_true",
        help="один опрос для запуска по расписанию: помнит отправленное в файле состояния",
    )
    parser.add_argument(
        "--state",
        metavar="PATH",
        default="state.json",
        help="файл состояния для --check (по умолчанию state.json)",
    )
    parser.add_argument(
        "--discover-chat", action="store_true", help="показать chat_id из последних сообщений боту"
    )
    parser.add_argument(
        "--config", metavar="PATH", help="путь к config.json (по умолчанию — рядом со скриптом)"
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    # Кодировку консоли не меняем, только не даём упасть на символах, которых в ней нет.
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            try:
                stream.reconfigure(errors="replace")
            except (ValueError, OSError):
                pass

    args = parse_args(argv)

    try:
        overrides = env_override_names()
        if overrides:
            log(
                "Внимание: config.json перекрыт переменными окружения: "
                + ", ".join(overrides)
            )

        if args.discover_chat:
            settings = load_settings(validate=False, explicit_path=args.config)
            if not settings.telegram.token:
                raise ConfigError("Не задан telegram.token (или переменная TELEGRAM_BOT_TOKEN).")
            return run_discover_chat(settings)

        settings = load_settings(explicit_path=args.config)
        if args.check:
            return run_check(settings, args.state)
        if args.once:
            return run_once(settings)
        if args.test:
            return run_test(settings)
        return run_polling(settings)
    except ConfigError as exc:
        log(f"Ошибка конфигурации: {exc}")
        return 2
    except KeyboardInterrupt:
        log("Останавливаюсь...")
        return 0
    except BotError as exc:
        log(f"Ошибка: {exc}")
        return 1


if __name__ == "__main__":
    sys.exit(main())
