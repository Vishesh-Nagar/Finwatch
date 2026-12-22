import json
from http import HTTPStatus
from unittest.mock import AsyncMock, MagicMock

import pytest
from tornado.testing import AsyncHTTPTestCase

from bot.config import Config
from bot.main import create_webhook_app, run_webhook_server


class TestWebhookAndHealthEndpoints(AsyncHTTPTestCase):
    def get_app(self):
        self.mock_bot = MagicMock()
        self.mock_bot.defaults = None
        self.mock_app = MagicMock()
        self.mock_app.bot = self.mock_bot
        self.mock_app.update_queue = AsyncMock()
        self.mock_app.update_queue.put = AsyncMock()
        return create_webhook_app(self.mock_app, secret_token="test-secret")

    def test_health_check_returns_200(self):
        response = self.fetch("/")
        assert response.code == HTTPStatus.OK
        assert response.headers.get("Content-Type", "").startswith("text/html")
        assert b"Finwatch Active" in response.body

    def test_webhook_rejects_invalid_secret(self):
        response = self.fetch(
            "/webhook",
            method="POST",
            body=json.dumps({"update_id": 1}),
            headers={"X-Telegram-Bot-Api-Secret-Token": "wrong-secret"},
        )
        assert response.code == HTTPStatus.FORBIDDEN
        self.mock_app.update_queue.put.assert_not_called()

    def test_webhook_rejects_invalid_json(self):
        response = self.fetch(
            "/webhook",
            method="POST",
            body=b"{not-json",
            headers={"X-Telegram-Bot-Api-Secret-Token": "test-secret"},
        )
        assert response.code == HTTPStatus.BAD_REQUEST

    def test_webhook_enqueues_valid_update(self):
        payload = {
            "update_id": 1001,
            "message": {
                "message_id": 42,
                "date": 1700000000,
                "chat": {"id": 12345, "type": "private"},
                "text": "hello",
            },
        }
        response = self.fetch(
            "/webhook",
            method="POST",
            body=json.dumps(payload),
            headers={"X-Telegram-Bot-Api-Secret-Token": "test-secret"},
        )
        assert response.code == HTTPStatus.OK
        self.mock_app.update_queue.put.assert_awaited_once()
        enqueued = self.mock_app.update_queue.put.call_args[0][0]
        assert enqueued.update_id == 1001


@pytest.mark.asyncio
async def test_run_webhook_server_registers_webhook_without_dropping_updates(monkeypatch):
    mock_app = MagicMock()
    mock_app.initialize = AsyncMock()
    mock_app.start = AsyncMock()
    mock_app.stop = AsyncMock()
    mock_app.shutdown = AsyncMock()
    mock_app.bot = MagicMock()
    mock_app.bot.set_webhook = AsyncMock()

    mock_server = MagicMock()
    mock_server.close_all_connections = AsyncMock()

    stop_event = MagicMock()
    stop_event.wait = AsyncMock(return_value=None)

    monkeypatch.setattr("bot.main.tornado.httpserver.HTTPServer", lambda app: mock_server)
    monkeypatch.setattr("bot.main.asyncio.Event", lambda: stop_event)

    await run_webhook_server(
        mock_app,
        webhook_base_url="https://finwatch-telegram-bot.onrender.com/",
        port=10000,
        secret_token="my-secret",
    )

    mock_app.initialize.assert_awaited_once()
    mock_app.start.assert_awaited_once()
    mock_server.listen.assert_called_once_with(10000, address="0.0.0.0")
    mock_app.bot.set_webhook.assert_awaited_once_with(
        url="https://finwatch-telegram-bot.onrender.com/webhook",
        secret_token="my-secret",
        drop_pending_updates=False,
    )
    mock_server.stop.assert_called_once()
    mock_server.close_all_connections.assert_awaited_once()
    mock_app.stop.assert_awaited_once()
    mock_app.shutdown.assert_awaited_once()


def test_config_webhook_url_uses_render_external_url(monkeypatch):
    monkeypatch.setattr(Config, "WEBHOOK_URL", "")
    monkeypatch.setenv("RENDER_EXTERNAL_URL", "https://finwatch-telegram-bot.onrender.com/")
    assert Config.get_webhook_url() == "https://finwatch-telegram-bot.onrender.com"


def test_config_webhook_secret_normalizes_illegal_chars(monkeypatch):
    monkeypatch.setattr(Config, "TELEGRAM_WEBHOOK_SECRET", "abc+def/ghi==")
    normalized = Config.get_webhook_secret()
    assert normalized is not None
    assert len(normalized) == 64
    assert normalized.isalnum()
    assert normalized == Config.get_webhook_secret()

    monkeypatch.setattr(Config, "TELEGRAM_WEBHOOK_SECRET", "valid_Secret-123")
    assert Config.get_webhook_secret() == "valid_Secret-123"
