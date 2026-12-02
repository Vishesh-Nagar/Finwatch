import asyncio
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from bot.main import KEEP_ALIVE_INTERVAL_SECONDS, keep_service_awake, ping_health_endpoint, post_init


def test_ping_health_endpoint():
    response = MagicMock()
    response.status = 200
    mock_urlopen = MagicMock()
    mock_urlopen.return_value.__enter__.return_value = response

    with patch("bot.main.urlopen", mock_urlopen):
        ping_health_endpoint("https://finwatch-telegram-bot.onrender.com/")

    mock_urlopen.assert_called_once_with(
        "https://finwatch-telegram-bot.onrender.com/",
        timeout=10,
    )


@pytest.mark.asyncio
async def test_keep_service_awake_pings_every_twelve_minutes():
    sleep = AsyncMock()

    async def cancel_after_ping(function, url):
        assert function.__name__ == "ping_health_endpoint"
        assert url == "https://finwatch-telegram-bot.onrender.com/"
        raise asyncio.CancelledError

    with patch("bot.main.asyncio.sleep", sleep), patch(
        "bot.main.asyncio.to_thread",
        side_effect=cancel_after_ping,
    ):
        with pytest.raises(asyncio.CancelledError):
            await keep_service_awake("https://finwatch-telegram-bot.onrender.com/")

    sleep.assert_awaited_once_with(KEEP_ALIVE_INTERVAL_SECONDS)
    assert KEEP_ALIVE_INTERVAL_SECONDS == 12 * 60


@pytest.mark.asyncio
async def test_post_init_schedules_render_keep_alive(monkeypatch):
    external_url = "https://finwatch-telegram-bot.onrender.com"
    monkeypatch.setenv("PORT", "10000")
    monkeypatch.setenv("RENDER_EXTERNAL_URL", external_url)
    application = MagicMock()

    async def fake_keep_service_awake(url):
        pass

    with patch("bot.main.asyncio.create_task") as create_server_task, patch(
        "bot.main.keep_service_awake",
        side_effect=fake_keep_service_awake,
    ) as create_keep_alive_task:
        await post_init(application)

    create_server_task.assert_called_once()
    create_server_task.call_args.args[0].close()
    create_keep_alive_task.assert_called_once_with(external_url + "/")
    application.create_task.assert_called_once()
    assert application.create_task.call_args.kwargs["name"] == "render-keep-alive"
    application.create_task.call_args.args[0].close()
