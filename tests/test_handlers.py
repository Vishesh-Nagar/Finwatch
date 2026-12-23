import pytest
from unittest.mock import AsyncMock, MagicMock, patch
from telegram import Update, User, Message, Chat, CallbackQuery
from telegram.constants import ParseMode
from telegram.error import Conflict, NetworkError
from bot.main import (
    cmd_start,
    cmd_id,
    cmd_status,
    cmd_help,
    handle_photo,
    handle_callback_query,
    handle_text,
    error_handler,
    _with_network_retry,
    build_category_keyboard,
    session_manager
)
from bot.config import Config
from bot.vision import TransactionDetails

@pytest.fixture(autouse=True)
def reset_config_and_session():
    Config.ALLOWED_USER_IDS_RAW = "12345"
    session_manager._sessions.clear()
    yield
    session_manager._sessions.clear()

@pytest.mark.asyncio
async def test_cmd_start_authorized():
    update = MagicMock(spec=Update)
    user = MagicMock(spec=User)
    user.id = 12345
    user.first_name = "Vishesh"
    update.effective_user = user
    update.message = AsyncMock(spec=Message)

    context = MagicMock()
    await cmd_start(update, context)
    update.message.reply_text.assert_called_once()
    assert "Welcome to Finwatch" in update.message.reply_text.call_args[0][0]

@pytest.mark.asyncio
async def test_cmd_start_unauthorized():
    update = MagicMock(spec=Update)
    user = MagicMock(spec=User)
    user.id = 99999  # unauthorized
    update.effective_user = user
    update.message = AsyncMock(spec=Message)

    context = MagicMock()
    await cmd_start(update, context)
    assert "Unauthorized" in update.message.reply_text.call_args[0][0]

@pytest.mark.asyncio
async def test_cmd_id():
    update = MagicMock(spec=Update)
    user = MagicMock(spec=User)
    user.id = 12345
    update.effective_user = user
    update.message = AsyncMock(spec=Message)

    context = MagicMock()
    await cmd_id(update, context)
    assert "12345" in update.message.reply_text.call_args[0][0]

@pytest.mark.asyncio
async def test_handle_text_no_active_session():
    update = MagicMock(spec=Update)
    user = MagicMock(spec=User)
    user.id = 12345
    update.effective_user = user
    update.message = AsyncMock(spec=Message)
    update.message.text = "food"

    context = MagicMock()
    await handle_text(update, context)
    assert "Share a payment screenshot" in update.message.reply_text.call_args[0][0]

@pytest.mark.asyncio
async def test_handle_text_with_active_session():
    details = TransactionDetails(
        is_payment_receipt=True,
        amount=120.0,
        payee="Chai Point",
        category="Other"
    )
    session_manager.set_active_transaction(
        user_id=12345,
        row_index=5,
        bot_msg_id=777,
        details=details
    )

    update = MagicMock(spec=Update)
    user = MagicMock(spec=User)
    user.id = 12345
    update.effective_user = user
    update.message = AsyncMock(spec=Message)
    update.message.text = "food"

    mock_sm = MagicMock()
    with patch("bot.main.get_sheets_manager", return_value=mock_sm):
        context = MagicMock()
        await handle_text(update, context)

        mock_sm.update_category.assert_called_with(5, "Food")
        update.message.reply_text.assert_called_once()
        assert "Category updated to <b>Food</b>" in update.message.reply_text.call_args[0][0]

@pytest.mark.asyncio
async def test_handle_callback_query():
    query = AsyncMock(spec=CallbackQuery)
    query.data = "cat:Sports:8"
    query.message = AsyncMock()
    query.message.text_html = "• <b>Category:</b> <code>Other</code>"

    update = MagicMock(spec=Update)
    user = MagicMock(spec=User)
    user.id = 12345
    update.effective_user = user
    update.callback_query = query

    mock_sm = MagicMock()
    with patch("bot.main.get_sheets_manager", return_value=mock_sm):
        context = MagicMock()
        await handle_callback_query(update, context)

        mock_sm.update_category.assert_called_with(8, "Sports")
        query.edit_message_text.assert_called_once()

@pytest.mark.asyncio
async def test_error_handler_conflict_logs_warning():
    context = MagicMock()
    context.error = Conflict("terminated by other getUpdates request")

    with patch("bot.main.logger") as mock_logger:
        await error_handler(None, context)
        mock_logger.warning.assert_called_once()
        mock_logger.error.assert_not_called()

@pytest.mark.asyncio
async def test_error_handler_other_logs_error():
    context = MagicMock()
    context.error = RuntimeError("boom")

    with patch("bot.main.logger") as mock_logger:
        await error_handler(None, context)
        mock_logger.error.assert_called_once()
        mock_logger.warning.assert_not_called()

@pytest.mark.asyncio
async def test_error_handler_network_error_logs_warning():
    context = MagicMock()
    context.error = NetworkError("httpx.ConnectError")

    with patch("bot.main.logger") as mock_logger:
        await error_handler(None, context)
        mock_logger.warning.assert_called_once()
        mock_logger.error.assert_not_called()

@pytest.mark.asyncio
async def test_with_network_retry_recovers_after_transient_failure():
    attempts = 0

    async def flaky():
        nonlocal attempts
        attempts += 1
        if attempts < 2:
            raise NetworkError("httpx.ConnectError")
        return "ok"

    with patch("bot.main.asyncio.sleep", new_callable=AsyncMock):
        result = await _with_network_retry(flaky, retries=2, base_delay=0.01)
    assert result == "ok"
    assert attempts == 2

@pytest.mark.asyncio
async def test_handle_photo_continues_when_typing_action_fails():
    update = MagicMock(spec=Update)
    user = MagicMock(spec=User)
    user.id = 12345
    update.effective_user = user

    status_msg = AsyncMock()
    photo_file = AsyncMock()
    photo_file.download_as_bytearray = AsyncMock(return_value=bytearray(b"img"))
    photo_size = MagicMock()
    photo_size.get_file = AsyncMock(return_value=photo_file)

    msg = AsyncMock(spec=Message)
    msg.chat_id = 12345
    msg.message_id = 99
    msg.caption = ""
    msg.photo = [photo_size]
    msg.reply_text = AsyncMock(return_value=status_msg)
    update.message = msg

    context = MagicMock()
    context.bot = MagicMock()
    context.bot.send_chat_action = AsyncMock(side_effect=NetworkError("httpx.ConnectError"))

    details = TransactionDetails(
        is_payment_receipt=True,
        amount=250.0,
        payee="Cafe",
        category="Food",
        upi_ref_id="REF123",
    )
    mock_sm = MagicMock()
    mock_sm.is_duplicate_ref.return_value = False
    mock_sm.append_transaction.return_value = 10

    with patch("bot.main.parse_receipt_gemini", return_value=details), \
         patch("bot.main.get_sheets_manager", return_value=mock_sm):
        await handle_photo(update, context)

    mock_sm.append_transaction.assert_called_once()
    status_msg.edit_text.assert_awaited_once()
