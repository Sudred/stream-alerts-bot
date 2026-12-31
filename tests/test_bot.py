"""Тесты бота: вместо Twitch и Telegram поднимается локальный mock-сервер.

Запуск: python -m unittest discover -s tests -v
"""

from __future__ import annotations

import contextlib
import io
import json
import os
import sys
import tempfile
import threading
import unittest
from dataclasses import dataclass
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Callable
from unittest import mock
from urllib.parse import urlsplit

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import stream_alerts_bot as bot  # noqa: E402

TOKEN_JSON = json.dumps({"access_token": "tok-1", "expires_in": 3600, "token_type": "bearer"})


@dataclass
class RecordedRequest:
    method: str
    path: str
    query: str
    body: str
    headers: dict[str, str]


class MockApi:
    """Локальный HTTP-сервер, изображающий Twitch и Telegram API."""

    def __init__(self) -> None:
        self.requests: list[RecordedRequest] = []
        self.handler: Callable[[RecordedRequest], tuple[int, str]] = lambda request: (200, "{}")
        api = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def _handle(self) -> None:
                length = int(self.headers.get("Content-Length") or 0)
                body = self.rfile.read(length).decode("utf-8") if length else ""
                parts = urlsplit(self.path)
                api.requests.append(
                    RecordedRequest(
                        method=self.command,
                        path=parts.path,
                        query=parts.query,
                        body=body,
                        headers={key.lower(): value for key, value in self.headers.items()},
                    )
                )
                status, response_body = api.handler(api.requests[-1])
                payload = response_body.encode("utf-8")
                self.send_response(status)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

            do_GET = _handle
            do_POST = _handle

            def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
                pass

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)

    @property
    def base_url(self) -> str:
        host, port = self._server.server_address[:2]
        return f"http://{host}:{port}"

    def start(self) -> "MockApi":
        self._thread.start()
        return self

    def stop(self) -> None:
        self._server.shutdown()
        self._server.server_close()
        self._thread.join(timeout=5)

    def reset(self) -> None:
        self.requests.clear()
        self.handler = lambda request: (200, "{}")

    def paths(self) -> list[str]:
        return [request.path for request in self.requests]


class MockApiTestCase(unittest.TestCase):
    def setUp(self) -> None:
        self.api = MockApi().start()
        self.addCleanup(self.api.stop)

    def twitch_client(self, client_id: str = "cid", client_secret: str = "secret") -> bot.TwitchClient:
        return bot.TwitchClient(
            client_id,
            client_secret,
            token_url=self.api.base_url + "/oauth2/token",
            helix_base=self.api.base_url + "/helix/",
        )

    def telegram_client(self, token: str = "123:ABC") -> bot.TelegramClient:
        return bot.TelegramClient(token, base_url=f"{self.api.base_url}/bot{token}")

    @staticmethod
    def routes(table: dict[str, tuple[int, str]]) -> Callable[[RecordedRequest], tuple[int, str]]:
        return lambda request: table.get(request.path, (404, '{"error":"not found"}'))


class TwitchTests(MockApiTestCase):
    def test_offline_channel(self) -> None:
        self.api.handler = self.routes(
            {
                "/oauth2/token": (200, TOKEN_JSON),
                "/helix/streams": (200, json.dumps({"data": [], "pagination": {}})),
            }
        )
        client = self.twitch_client()

        self.assertIsNone(client.get_stream("ninja"))
        self.assertIsNone(client.get_stream("ninja"))

        helix = [r for r in self.api.requests if r.path == "/helix/streams"]
        self.assertEqual(len(helix), 2)
        self.assertEqual(helix[0].headers["client-id"], "cid")
        self.assertEqual(helix[0].headers["authorization"], "Bearer tok-1")
        self.assertIn("user_login=ninja", helix[0].query)

        token_calls = [r for r in self.api.requests if r.path == "/oauth2/token"]
        self.assertEqual(len(token_calls), 1, "токен должен запрашиваться один раз")
        self.assertIn("grant_type=client_credentials", token_calls[0].body)

    def test_live_stream_parsing(self) -> None:
        self.api.handler = self.routes(
            {
                "/oauth2/token": (200, TOKEN_JSON),
                "/helix/streams": (
                    200,
                    json.dumps(
                        {
                            "data": [
                                {
                                    "id": "313131313",
                                    "user_login": "ninja",
                                    "user_name": "Ninja",
                                    "title": "Ranked & <b>chill</b>",
                                    "game_name": "Fortnite",
                                    "viewer_count": 15234,
                                    "started_at": "2026-12-31T10:20:30Z",
                                    "thumbnail_url": "https://example.com/live_user_ninja-{width}x{height}.jpg",
                                }
                            ]
                        }
                    ),
                ),
            }
        )
        stream = self.twitch_client().get_stream("ninja")
        self.assertIsNotNone(stream)
        assert stream is not None

        self.assertEqual(stream.id, "313131313")
        self.assertEqual(stream.user_name, "Ninja")
        self.assertEqual(stream.title, "Ranked & <b>chill</b>")
        self.assertEqual(stream.game_name, "Fortnite")
        self.assertEqual(stream.viewer_count, 15234)
        self.assertEqual(stream.started_at, datetime(2026, 12, 31, 10, 20, 30, tzinfo=timezone.utc))
        self.assertIn("{width}", stream.thumbnail_url)

    def test_token_refresh_on_401(self) -> None:
        helix_calls = {"count": 0}

        def handler(request: RecordedRequest) -> tuple[int, str]:
            if request.path == "/oauth2/token":
                return 200, TOKEN_JSON
            if request.path == "/helix/streams":
                helix_calls["count"] += 1
                if helix_calls["count"] == 1:
                    return 401, json.dumps({"error": "Unauthorized", "message": "Invalid OAuth token"})
                return 200, json.dumps({"data": []})
            return 404, "{}"

        self.api.handler = handler

        self.assertIsNone(self.twitch_client().get_stream("ninja"))

        token_calls = [r for r in self.api.requests if r.path == "/oauth2/token"]
        self.assertEqual(len(token_calls), 2, "токен должен быть перевыпущен")
        self.assertEqual(helix_calls["count"], 2, "helix должен вызываться дважды")

    def test_bad_credentials(self) -> None:
        self.api.handler = self.routes(
            {"/oauth2/token": (400, json.dumps({"status": 400, "message": "invalid client secret"}))}
        )
        with self.assertRaises(bot.TwitchApiError) as ctx:
            self.twitch_client(client_secret="bad").get_stream("ninja")

        self.assertIn("400", str(ctx.exception))
        self.assertIn("clientId", str(ctx.exception))

    def test_user_name_and_unknown_channel(self) -> None:
        self.api.handler = self.routes(
            {
                "/oauth2/token": (200, TOKEN_JSON),
                "/helix/users": (200, json.dumps({"data": [{"display_name": "Ninja"}]})),
            }
        )
        self.assertEqual(self.twitch_client().get_user_name("ninja"), "Ninja")

        self.api.reset()
        self.api.handler = self.routes(
            {"/oauth2/token": (200, TOKEN_JSON), "/helix/users": (200, '{"data":[]}')}
        )
        self.assertIsNone(self.twitch_client().get_user_name("no-such-user"))


class TwitchWebTests(MockApiTestCase):
    """Публичный веб-API Twitch (gql.twitch.tv) — режим без ключей."""

    LIVE_JSON = json.dumps(
        [
            {
                "data": {
                    "user": {
                        "id": "30814134",
                        "login": "welovegames",
                        "displayName": "WELOVEGAMES",
                        "stream": {
                            "id": "317598063446",
                            "title": "Играем & отдыхаем",
                            "viewersCount": 4321,
                            "createdAt": "2026-12-31T12:13:25Z",
                            "game": {"name": "Just Chatting"},
                            "previewImageURL": "https://static-cdn.jtvnw.net/previews-ttv/live_user_welovegames-640x360.jpg",
                        },
                    }
                }
            }
        ]
    )

    def web_client(self) -> bot.TwitchWebClient:
        return bot.TwitchWebClient(gql_url=self.api.base_url + "/gql")

    def test_live_stream_parsing(self) -> None:
        self.api.handler = self.routes({"/gql": (200, self.LIVE_JSON)})

        stream = self.web_client().get_stream("welovegames")
        self.assertIsNotNone(stream)
        assert stream is not None

        self.assertEqual(stream.id, "317598063446")
        self.assertEqual(stream.user_login, "welovegames")
        self.assertEqual(stream.user_name, "WELOVEGAMES")
        self.assertEqual(stream.title, "Играем & отдыхаем")
        self.assertEqual(stream.game_name, "Just Chatting")
        self.assertEqual(stream.viewer_count, 4321)
        self.assertEqual(stream.started_at, datetime(2026, 12, 31, 12, 13, 25, tzinfo=timezone.utc))
        self.assertIn("live_user_welovegames-640x360.jpg", stream.thumbnail_url)

        request = self.api.requests[-1]
        self.assertEqual(request.method, "POST")
        self.assertEqual(request.headers["client-id"], bot.TWITCH_WEB_CLIENT_ID)
        payload = json.loads(request.body)
        self.assertEqual(payload[0]["variables"]["login"], "welovegames")
        self.assertIn("StreamStatus", payload[0]["query"])

    def test_offline_channel(self) -> None:
        self.api.handler = self.routes(
            {
                "/gql": (
                    200,
                    json.dumps(
                        [{"data": {"user": {"id": "30814134", "login": "welovegames", "displayName": "WELOVEGAMES", "stream": None}}}]
                    ),
                )
            }
        )
        client = self.web_client()

        self.assertIsNone(client.get_stream("welovegames"))
        self.assertEqual(client.get_user_name("welovegames"), "WELOVEGAMES")

    def test_unknown_channel(self) -> None:
        self.api.handler = self.routes({"/gql": (200, json.dumps([{"data": {"user": None}}]))})
        client = self.web_client()

        self.assertIsNone(client.get_user_name("no_such_user_zzz123"))
        self.assertIsNone(client.get_stream("no_such_user_zzz123"))

    def test_graphql_error(self) -> None:
        self.api.handler = self.routes(
            {"/gql": (200, json.dumps([{"errors": [{"message": "persisted query not found"}]}]))}
        )
        with self.assertRaises(bot.TwitchApiError) as ctx:
            self.web_client().get_stream("welovegames")
        self.assertIn("persisted query not found", str(ctx.exception))

    def test_http_error(self) -> None:
        self.api.handler = self.routes({"/gql": (500, "internal error")})
        with self.assertRaises(bot.TwitchApiError) as ctx:
            self.web_client().get_stream("welovegames")
        self.assertIn("500", str(ctx.exception))


class TelegramTests(MockApiTestCase):
    def test_send_message_payload(self) -> None:
        self.api.handler = self.routes(
            {"/bot123:ABC/sendMessage": (200, json.dumps({"ok": True, "result": {"message_id": 1}}))}
        )
        self.telegram_client().send_message(-1001234567890, "<b>привет</b>")

        request = self.api.requests[-1]
        self.assertEqual(request.method, "POST")
        payload = json.loads(request.body)
        self.assertEqual(payload["chat_id"], -1001234567890)
        self.assertEqual(payload["parse_mode"], "HTML")
        self.assertEqual(payload["text"], "<b>привет</b>")
        self.assertTrue(payload["link_preview_options"]["is_disabled"])

    def test_photo_fallback_to_text(self) -> None:
        self.api.handler = self.routes(
            {
                "/bot123:ABC/sendPhoto": (
                    400,
                    json.dumps({"ok": False, "error_code": 400, "description": "Bad Request: wrong file identifier"}),
                ),
                "/bot123:ABC/sendMessage": (200, json.dumps({"ok": True, "result": {}})),
            }
        )
        telegram = self.telegram_client()

        self.assertFalse(telegram.try_send_photo(-100, "https://example.com/t.jpg", "<b>Стрим</b>"))
        telegram.send_message(-100, "<b>Стрим</b>")
        self.assertEqual(self.api.paths()[-1], "/bot123:ABC/sendMessage")

        self.api.handler = self.routes(
            {"/bot123:ABC/sendPhoto": (200, json.dumps({"ok": True, "result": {}}))}
        )
        self.assertTrue(telegram.try_send_photo(-100, "https://example.com/t.jpg", "<b>Стрим</b>"))

    def test_error_description_is_reported(self) -> None:
        self.api.handler = self.routes(
            {
                "/bot123:ABC/sendMessage": (
                    403,
                    json.dumps({"ok": False, "description": "Forbidden: bot was blocked by the user"}),
                )
            }
        )
        with self.assertRaises(bot.TelegramApiError) as ctx:
            self.telegram_client().send_message(1, "test")
        self.assertIn("bot was blocked", str(ctx.exception))

    def test_get_chats(self) -> None:
        self.api.handler = self.routes(
            {
                "/bot123:ABC/getUpdates": (
                    200,
                    json.dumps(
                        {
                            "ok": True,
                            "result": [
                                {"update_id": 1, "message": {"message_id": 5, "chat": {"id": 123456789, "type": "private", "first_name": "Иван"}}},
                                {"update_id": 2, "message": {"message_id": 6, "chat": {"id": 123456789, "type": "private", "first_name": "Иван"}}},
                                {"update_id": 3, "channel_post": {"message_id": 7, "chat": {"id": -1001555000000, "type": "channel", "title": "Стримы"}}},
                            ],
                        }
                    ),
                )
            }
        )
        chats = {chat.chat_id: chat for chat in self.telegram_client().get_chats()}

        self.assertEqual(len(chats), 2, "должно быть два уникальных чата")
        self.assertEqual(chats[-1001555000000].type, "channel")
        self.assertEqual(chats[-1001555000000].title, "Стримы")
        self.assertEqual(chats[123456789].title, "Иван")

    def test_error_hints_for_typical_mistakes(self) -> None:
        cases = [
            (
                401,
                "Unauthorized",
                "Проверьте telegram.token",
                "неверный токен",
            ),
            (
                400,
                "Bad Request: chat not found",
                "--discover-chat",
                "неизвестный chat_id",
            ),
            (
                403,
                "Forbidden: bot can't initiate conversation with a user",
                "нажмите Start",
                "боту не разрешили писать первым",
            ),
            (
                403,
                "Forbidden: bot was blocked by the user",
                "разблокируйте",
                "бот заблокирован",
            ),
        ]
        for status, description, expected_hint, label in cases:
            with self.subTest(label=label):
                self.api.handler = self.routes(
                    {"/bot123:ABC/sendMessage": (status, json.dumps({"ok": False, "description": description}))}
                )
                with self.assertRaises(bot.TelegramApiError) as ctx:
                    self.telegram_client().send_message(1, "test")
                self.assertIn(expected_hint, str(ctx.exception), label)

    def test_get_me(self) -> None:
        self.api.handler = self.routes(
            {"/bot123:ABC/getMe": (200, json.dumps({"ok": True, "result": {"username": "my_alert_bot"}}))}
        )
        self.assertEqual(self.telegram_client().get_me(), "my_alert_bot")


class TrackerTests(unittest.TestCase):
    @staticmethod
    def stream(stream_id: str) -> bot.StreamInfo:
        return bot.StreamInfo(
            id=stream_id,
            user_login="streamer",
            user_name="Streamer",
            title="Тестовый стрим",
            game_name="Game",
            viewer_count=7,
            started_at=datetime(2026, 1, 1, tzinfo=timezone.utc),
            thumbnail_url="https://example.com/t.jpg",
        )

    def test_no_duplicates_and_new_stream(self) -> None:
        tracker = bot.StreamStateTracker(notify_on_end=False)
        stream_a, stream_b = self.stream("111"), self.stream("222")

        self.assertIs(tracker.update(None), bot.StreamEvent.NONE)
        self.assertIs(tracker.update(stream_a), bot.StreamEvent.STARTED)
        self.assertIs(tracker.update(stream_a), bot.StreamEvent.NONE, "повторный опрос того же эфира")
        self.assertTrue(tracker.is_live)
        self.assertIs(tracker.update(None), bot.StreamEvent.NONE, "окончание без notifyOnEnd")
        self.assertIs(tracker.update(stream_b), bot.StreamEvent.STARTED, "новый эфир — новое уведомление")
        self.assertIs(tracker.update(stream_b), bot.StreamEvent.NONE)

    def test_notify_on_end(self) -> None:
        tracker = bot.StreamStateTracker(notify_on_end=True)

        self.assertIs(tracker.update(self.stream("111")), bot.StreamEvent.STARTED)
        self.assertIs(tracker.update(None), bot.StreamEvent.ENDED)
        self.assertIs(tracker.update(None), bot.StreamEvent.NONE, "повторный оффлайн не спамит")
        self.assertFalse(tracker.is_live)

    def test_rollback_retries_notification(self) -> None:
        tracker = bot.StreamStateTracker(notify_on_end=False)
        stream = self.stream("111")

        self.assertIs(tracker.update(stream), bot.StreamEvent.STARTED)
        tracker.rollback()
        self.assertFalse(tracker.is_live, "после отката состояние прежнее")
        self.assertIs(tracker.update(stream), bot.StreamEvent.STARTED, "после отката уведомление повторяется")


class MessageTests(MockApiTestCase):
    def test_started_message_escapes_html(self) -> None:
        stream = bot.StreamInfo(
            id="1",
            user_login="ninja",
            user_name="Ninja <script>",
            title="Ranked & <b>chill</b>",
            game_name="Fortnite",
            viewer_count=1234,
            started_at=datetime(2026, 12, 31, 10, 20, 30, tzinfo=timezone.utc),
            thumbnail_url="https://example.com/t-{width}x{height}.jpg",
        )
        text = bot.build_started_message(stream)

        self.assertIn("&lt;script&gt;", text)
        self.assertIn("Ranked &amp; &lt;b&gt;chill&lt;/b&gt;", text)
        self.assertIn("1234", text)
        self.assertIn("https://www.twitch.tv/ninja", text)
        self.assertNotIn("<script>", text)

    def test_notify_started_falls_back_to_text(self) -> None:
        self.api.handler = self.routes(
            {
                "/bot123:ABC/sendPhoto": (400, json.dumps({"ok": False, "description": "Bad Request"})),
                "/bot123:ABC/sendMessage": (200, json.dumps({"ok": True, "result": {}})),
            }
        )
        settings = bot.Settings()
        settings.telegram.token = "123:ABC"
        settings.telegram.chat_id = -100
        settings.use_thumbnail = True
        stream = bot.StreamInfo(
            id="1",
            user_login="ninja",
            user_name="Ninja",
            title="Стрим",
            game_name="Fortnite",
            viewer_count=1,
            started_at=datetime(2026, 1, 1, tzinfo=timezone.utc),
            thumbnail_url="https://example.com/t-{width}x{height}.jpg",
        )

        bot.notify_started(stream, settings, self.telegram_client())

        self.assertIn("/bot123:ABC/sendPhoto", self.api.paths())
        self.assertEqual(self.api.paths()[-1], "/bot123:ABC/sendMessage")


class SettingsTests(unittest.TestCase):
    def setUp(self) -> None:
        self._cwd = Path.cwd()
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.addCleanup(os.chdir, self._cwd)
        os.chdir(self._tmp.name)

        clean_env = mock.patch.dict(os.environ, {}, clear=True)
        clean_env.start()
        self.addCleanup(clean_env.stop)

        self.config_path = Path(self._tmp.name) / "config.json"

    def write_config(self, data: Any) -> None:
        self.config_path.write_text(json.dumps(data), encoding="utf-8")

    def test_normalization_env_override_and_limits(self) -> None:
        self.write_config(
            {
                "twitch": {
                    "clientId": "  cid  ",
                    "clientSecret": " sec ",
                    "login": "https://www.twitch.tv/SomeStreamer?foo=1",
                },
                "telegram": {"token": " 1:A ", "chatId": 111},
                "pollIntervalSeconds": 3,
                "useThumbnail": False,
            }
        )
        with mock.patch.dict(os.environ, {"TELEGRAM_CHAT_ID": "-100777"}):
            settings = bot.load_settings()

        self.assertEqual(settings.twitch.client_id, "cid")
        self.assertEqual(settings.twitch.client_secret, "sec")
        self.assertEqual(settings.telegram.token, "1:A")
        self.assertEqual(settings.twitch.login, "somestreamer")
        self.assertEqual(settings.telegram.chat_id, -100777, "chatId берётся из переменной окружения")
        self.assertEqual(settings.poll_interval_seconds, 10, "маленький интервал поднимается до 10 с")
        self.assertFalse(settings.use_thumbnail)
        self.assertFalse(settings.notify_on_end)

    def test_invalid_json(self) -> None:
        self.config_path.write_text("{ не json ", encoding="utf-8")
        with self.assertRaises(bot.ConfigError) as ctx:
            bot.load_settings()
        self.assertIn("некорректный JSON", str(ctx.exception))

    def test_missing_fields(self) -> None:
        self.write_config({})
        with self.assertRaises(bot.ConfigError) as ctx:
            bot.load_settings()
        self.assertIn("twitch.login", str(ctx.exception))

    def test_half_filled_twitch_keys(self) -> None:
        self.write_config(
            {
                "twitch": {"clientId": "cid", "clientSecret": "", "login": "welovegames"},
                "telegram": {"token": "1:A", "chatId": 42},
            }
        )
        with self.assertRaises(bot.ConfigError) as ctx:
            bot.load_settings()
        self.assertIn("оба пустыми", str(ctx.exception))

    def test_twitch_mode_detection(self) -> None:
        base = {"telegram": {"token": "1:A", "chatId": 42}}
        self.write_config({**base, "twitch": {"clientId": "", "clientSecret": "", "login": "welovegames"}})
        settings = bot.load_settings()
        self.assertEqual(bot.twitch_mode(settings), "web")
        self.assertIsInstance(bot.build_twitch_client(settings), bot.TwitchWebClient)

        self.write_config({**base, "twitch": {"clientId": "cid", "clientSecret": "sec", "login": "welovegames"}})
        settings = bot.load_settings()
        self.assertEqual(bot.twitch_mode(settings), "api")
        self.assertIsInstance(bot.build_twitch_client(settings), bot.TwitchClient)

    def test_env_override_names(self) -> None:
        self.assertEqual(bot.env_override_names(), [], "без переменных окружения список пуст")
        with mock.patch.dict(os.environ, {"TELEGRAM_BOT_TOKEN": "1:A", "PROXY_URL": "  "}):
            self.assertEqual(bot.env_override_names(), ["TELEGRAM_BOT_TOKEN"])

    def test_bad_chat_id_type(self) -> None:
        self.write_config({"telegram": {"token": "1:A", "chatId": "abc"}})
        with self.assertRaises(bot.ConfigError):
            bot.load_settings()

    def test_proxy_validation(self) -> None:
        base = {
            "twitch": {"clientId": "cid", "clientSecret": "sec", "login": "ninja"},
            "telegram": {"token": "1:A", "chatId": 42},
        }
        self.write_config({**base, "proxyUrl": "not a url"})
        with self.assertRaises(bot.ConfigError) as ctx:
            bot.load_settings()
        self.assertIn("proxyUrl", str(ctx.exception))

        self.write_config({**base, "proxyUrl": "  http://127.0.0.1:8080  "})
        self.assertEqual(bot.load_settings().proxy_url, "http://127.0.0.1:8080")

    def test_env_only_without_config_file(self) -> None:
        env = {
            "TWITCH_CLIENT_ID": "cid",
            "TWITCH_CLIENT_SECRET": "sec",
            "TWITCH_LOGIN": "https://www.twitch.tv/Ninja",
            "TELEGRAM_BOT_TOKEN": "1:A",
            "TELEGRAM_CHAT_ID": "-100777",
            "POLL_INTERVAL_SECONDS": "45",
        }
        missing_path = str(Path(self._tmp.name) / "nope.json")
        with mock.patch.dict(os.environ, env):
            settings = bot.load_settings(explicit_path=missing_path)

        self.assertEqual(settings.twitch.login, "ninja")
        self.assertEqual(settings.telegram.chat_id, -100777)
        self.assertEqual(settings.poll_interval_seconds, 45)

    def test_config_error_when_nothing_configured(self) -> None:
        missing_path = str(Path(self._tmp.name) / "nope.json")
        with self.assertRaises(bot.ConfigError) as ctx:
            bot.load_settings(explicit_path=missing_path)
        self.assertIn("config.json не найден", str(ctx.exception))


class PollingLoopTests(unittest.TestCase):
    @staticmethod
    def stream(stream_id: str) -> bot.StreamInfo:
        return bot.StreamInfo(
            id=stream_id,
            user_login="ninja",
            user_name="Ninja",
            title="Тестовый стрим",
            game_name="Fortnite",
            viewer_count=7,
            started_at=datetime(2026, 1, 1, tzinfo=timezone.utc),
            thumbnail_url="https://example.com/t.jpg",
        )

    def run_loop(self, streams: list[bot.StreamInfo | None], send_failures: int = 0) -> list[str]:
        """Прогоняет run_polling на фейковых клиентах и возвращает отправленные тексты."""
        sent: list[str] = []
        state = {"failures": send_failures, "sleeps": 0}

        class FakeTwitch:
            def __init__(self, *args: Any, **kwargs: Any) -> None:
                pass

            def get_user_name(self, login: str) -> str:
                return "Ninja"

            def get_stream(self, login: str) -> bot.StreamInfo | None:
                return streams.pop(0) if streams else None

        class FakeTelegram:
            def __init__(self, *args: Any, **kwargs: Any) -> None:
                pass

            def get_me(self) -> str:
                return "test_bot"

            def try_send_photo(self, chat_id: int, photo_url: str, caption: str) -> bool:
                return False

            def send_message(self, chat_id: int, text: str) -> None:
                if state["failures"] > 0:
                    state["failures"] -= 1
                    raise bot.TelegramApiError("Telegram sendMessage: HTTP 502 — Bad Gateway")
                sent.append(text)

        def fake_sleep(seconds: float) -> None:
            state["sleeps"] += 1
            if state["sleeps"] > 20:
                raise KeyboardInterrupt

        settings = bot.Settings()
        settings.twitch.client_id = "cid"
        settings.twitch.client_secret = "sec"
        settings.twitch.login = "ninja"
        settings.telegram.token = "123:ABC"
        settings.telegram.chat_id = -100
        settings.use_thumbnail = False
        settings.poll_interval_seconds = 10

        with (
            mock.patch.object(bot, "TwitchClient", FakeTwitch),
            mock.patch.object(bot, "TelegramClient", FakeTelegram),
            mock.patch.object(bot, "build_opener", lambda *a, **k: None),
            mock.patch("time.sleep", fake_sleep),
            contextlib.redirect_stdout(io.StringIO()),
        ):
            code = bot.run_polling(settings)

        self.assertEqual(code, 0)
        return sent

    def test_notifies_once_per_stream(self) -> None:
        stream_a, stream_b = self.stream("111"), self.stream("222")

        sent = self.run_loop([None, stream_a, stream_a, None, stream_b])

        self.assertEqual(len(sent), 2, "уведомление должно прийти один раз на каждый эфир")
        self.assertIn("Стрим начался", sent[0])
        self.assertIn("https://www.twitch.tv/ninja", sent[0])

    def test_retries_notification_after_failure(self) -> None:
        stream_a = self.stream("111")

        sent = self.run_loop([stream_a, stream_a], send_failures=1)

        self.assertEqual(len(sent), 1, "после сбоя отправки уведомление должно повториться")

    def test_notify_on_end(self) -> None:
        stream_a = self.stream("111")

        settings = bot.Settings()
        settings.twitch.client_id = "cid"
        settings.twitch.client_secret = "sec"
        settings.twitch.login = "ninja"
        settings.telegram.token = "123:ABC"
        settings.telegram.chat_id = -100
        settings.use_thumbnail = False
        settings.notify_on_end = True
        settings.poll_interval_seconds = 10

        sent: list[str] = []
        streams = [stream_a, None]

        class FakeTwitch:
            def __init__(self, *args: Any, **kwargs: Any) -> None:
                pass

            def get_user_name(self, login: str) -> str:
                return "Ninja"

            def get_stream(self, login: str) -> bot.StreamInfo | None:
                return streams.pop(0) if streams else None

        class FakeTelegram:
            def __init__(self, *args: Any, **kwargs: Any) -> None:
                pass

            def get_me(self) -> str:
                return "test_bot"

            def try_send_photo(self, chat_id: int, photo_url: str, caption: str) -> bool:
                return False

            def send_message(self, chat_id: int, text: str) -> None:
                sent.append(text)

        state = {"sleeps": 0}

        def fake_sleep(seconds: float) -> None:
            state["sleeps"] += 1
            if state["sleeps"] > 10:
                raise KeyboardInterrupt

        with (
            mock.patch.object(bot, "TwitchClient", FakeTwitch),
            mock.patch.object(bot, "TelegramClient", FakeTelegram),
            mock.patch.object(bot, "build_opener", lambda *a, **k: None),
            mock.patch("time.sleep", fake_sleep),
            contextlib.redirect_stdout(io.StringIO()),
        ):
            bot.run_polling(settings)

        self.assertEqual(len(sent), 2, "уведомления о начале и окончании эфира")
        self.assertIn("Стрим закончился", sent[1])


class CheckModeTests(unittest.TestCase):
    """Режим --check: один опрос по расписанию, состояние — в файле."""

    @staticmethod
    def stream(stream_id: str) -> bot.StreamInfo:
        return bot.StreamInfo(
            id=stream_id,
            user_login="welovegames",
            user_name="WELOVEGAMES",
            title="Тестовый стрим",
            game_name="Just Chatting",
            viewer_count=7,
            started_at=datetime(2026, 1, 1, tzinfo=timezone.utc),
            thumbnail_url="https://example.com/t.jpg",
        )

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.state_path = str(Path(self._tmp.name) / "state.json")

    def run_check(self, stream: bot.StreamInfo | None, notify_on_end: bool = False, send_failures: int = 0) -> list[str]:
        sent: list[str] = []
        state = {"failures": send_failures, "stream": stream}

        class FakeTwitch:
            def __init__(self, *args: Any, **kwargs: Any) -> None:
                pass

            def get_user_name(self, login: str) -> str:
                return "WELOVEGAMES"

            def get_stream(self, login: str) -> bot.StreamInfo | None:
                return state["stream"]

        class FakeTelegram:
            def __init__(self, *args: Any, **kwargs: Any) -> None:
                pass

            def get_me(self) -> str:
                return "test_bot"

            def try_send_photo(self, chat_id: int, photo_url: str, caption: str) -> bool:
                return False

            def send_message(self, chat_id: int, text: str) -> None:
                if state["failures"] > 0:
                    state["failures"] -= 1
                    raise bot.TelegramApiError("Telegram sendMessage: HTTP 502 — Bad Gateway")
                sent.append(text)

        settings = bot.Settings()
        settings.twitch.login = "welovegames"
        settings.telegram.token = "123:ABC"
        settings.telegram.chat_id = -100
        settings.use_thumbnail = False
        settings.notify_on_end = notify_on_end

        with (
            mock.patch.object(bot, "build_twitch_client", FakeTwitch),
            mock.patch.object(bot, "TelegramClient", FakeTelegram),
            mock.patch.object(bot, "build_opener", lambda *a, **k: None),
            contextlib.redirect_stdout(io.StringIO()),
        ):
            bot.run_check(settings, self.state_path)
        return sent

    def test_notifies_once_per_stream(self) -> None:
        stream = self.stream("111")

        self.assertEqual(len(self.run_check(stream)), 1)
        self.assertEqual(bot.read_state(self.state_path), "111")
        self.assertEqual(self.run_check(stream), [], "повторный запуск не шлёт дубль")

    def test_state_reset_after_stream_ends(self) -> None:
        self.run_check(self.stream("111"))
        self.assertEqual(self.run_check(None), [], "окончание без notifyOnEnd не уведомляет")
        self.assertIsNone(bot.read_state(self.state_path), "состояние очищается, когда эфир закончился")
        self.assertEqual(len(self.run_check(self.stream("222"))), 1, "новый эфир — новое уведомление")

    def test_notify_on_end(self) -> None:
        self.run_check(self.stream("111"), notify_on_end=True)

        sent = self.run_check(None, notify_on_end=True)

        self.assertEqual(len(sent), 1)
        self.assertIn("Стрим закончился", sent[0])
        self.assertIsNone(bot.read_state(self.state_path))

    def test_failed_send_is_retried_next_run(self) -> None:
        stream = self.stream("111")

        with self.assertRaises(bot.TelegramApiError):
            self.run_check(stream, send_failures=1)
        self.assertIsNone(bot.read_state(self.state_path), "при сбое состояние не должно фиксироваться")

        self.assertEqual(len(self.run_check(stream)), 1, "на следующем запуске уведомление уходит")

    def test_corrupt_state_file_is_ignored(self) -> None:
        Path(self.state_path).write_text("{ не json", encoding="utf-8")

        self.assertEqual(len(self.run_check(self.stream("111"))), 1)
        self.assertEqual(bot.read_state(self.state_path), "111")


class CliTests(unittest.TestCase):
    def test_missing_config_returns_code_2(self) -> None:
        with tempfile.TemporaryDirectory() as tmp, mock.patch.dict(os.environ, {}, clear=True):
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                code = bot.main(["--once", "--config", str(Path(tmp) / "nope.json")])
        self.assertEqual(code, 2)
        self.assertIn("Ошибка конфигурации", out.getvalue())

    def test_help_exits_zero(self) -> None:
        with contextlib.redirect_stdout(io.StringIO()):
            with self.assertRaises(SystemExit) as ctx:
                bot.main(["--help"])
        self.assertEqual(ctx.exception.code, 0)


if __name__ == "__main__":
    unittest.main()

