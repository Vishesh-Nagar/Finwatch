import asyncio
import hmac
import io
import json
import logging
import signal
from http import HTTPStatus
from typing import Optional

import tornado.httpserver
import tornado.web
from telegram import Update, InlineKeyboardButton, InlineKeyboardMarkup
from telegram.constants import ParseMode, ChatAction
from telegram.error import Conflict, NetworkError
from telegram.ext import (
    Application,
    CommandHandler,
    MessageHandler,
    CallbackQueryHandler,
    ContextTypes,
    filters
)

from bot.config import Config
from bot.vision import parse_receipt_gemini, TransactionDetails
from bot.sheets import SheetsManager
from bot.session import SessionManager, STANDARD_CATEGORIES

# Configure logging
logging.basicConfig(
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
    level=logging.INFO
)
logger = logging.getLogger("FinwatchBot")

WEBHOOK_PATH = "/webhook"

# Initialize global managers
session_manager = SessionManager(ttl_seconds=300)
_sheets_manager: Optional[SheetsManager] = None

def get_sheets_manager() -> SheetsManager:
    global _sheets_manager
    if _sheets_manager is None:
        creds = Config.get_google_credentials_dict()
        if not creds:
            raise RuntimeError("Google Service Account credentials not found. Configure credentials.json or GOOGLE_SERVICE_ACCOUNT_JSON.")
        if not Config.SPREADSHEET_ID:
            raise RuntimeError("SPREADSHEET_ID is not configured in environment.")
        _sheets_manager = SheetsManager(
            credentials_dict=creds,
            spreadsheet_id=Config.SPREADSHEET_ID,
            sheet_name=Config.SHEET_NAME
        )
    return _sheets_manager

def is_authorized(user_id: int) -> bool:
    allowed_ids = Config.get_allowed_user_ids()
    if not allowed_ids:
        # If not explicitly restricted, allow and log warning
        return True
    return user_id in allowed_ids

def build_category_keyboard(row_index: int) -> InlineKeyboardMarkup:
    """Builds a 3-column inline grid for quick category selection."""
    buttons = []
    category_icons = {
        "Food": "🍔 Food",
        "Travel": "🚕 Travel",
        "Sports": "⚽ Sports",
        "Shopping": "🛒 Shopping",
        "Bills": "💡 Bills",
        "Groceries": "🥦 Groceries",
        "Entertainment": "🍿 Fun",
        "Health": "🏥 Health",
        "Other": "✏️ Other"
    }

    row = []
    for cat in STANDARD_CATEGORIES:
        label = category_icons.get(cat, cat)
        row.append(InlineKeyboardButton(label, callback_data=f"cat:{cat}:{row_index}"))
        if len(row) == 3:
            buttons.append(row)
            row = []
    if row:
        buttons.append(row)

    return InlineKeyboardMarkup(buttons)

async def cmd_start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user = update.effective_user
    if not is_authorized(user.id):
        await update.message.reply_text("⛔ Unauthorized. This is a private finance tracking bot.")
        return

    text = (
        f"👋 <b>Welcome to Finwatch, {user.first_name}!</b>\n\n"
        "Send me any UPI payment screenshot (Google Pay, PhonePe, Paytm, BHIM):\n"
        "• <b>With caption:</b> Add notes/category like <code>Dinner with team</code> or <code>Sports gear</code>.\n"
        "• <b>Without caption:</b> Just send image, then tap a category button or reply with follow-up text.\n\n"
        "<b>Commands:</b>\n"
        "/id - Show your Telegram User ID\n"
        "/status - Check bot connection health\n"
        "/help - Instructions and tips"
    )
    await update.message.reply_text(text, parse_mode=ParseMode.HTML)

async def cmd_id(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user = update.effective_user
    await update.message.reply_text(
        f"🆔 Your Telegram User ID is: <code>{user.id}</code>\n\n"
        f"Add this to <code>ALLOWED_TELEGRAM_USER_IDS</code> in your <code>.env</code> or Render settings.",
        parse_mode=ParseMode.HTML
    )

async def cmd_status(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user = update.effective_user
    if not is_authorized(user.id):
        return

    val = Config.validate()
    status_lines = [
        "🔍 <b>Finwatch System Status:</b>",
        f"• Telegram Token: {'✅ Configured' if val['telegram_token_present'] else '❌ Missing'}",
        f"• Gemini API Key: {'✅ Configured' if val['gemini_api_key_present'] else '❌ Missing'}",
        f"• Google Credentials: {'✅ Loaded' if val['google_credentials_present'] else '❌ Missing'}",
        f"• Spreadsheet ID: {'✅ Configured' if val['spreadsheet_id_present'] else '❌ Missing'}",
        f"• Allowed Users Filter: {'🔒 Active' if val['has_allowed_users'] else '⚠️ Open to all'}"
    ]

    # Test Google Sheets access
    if val['google_credentials_present'] and val['spreadsheet_id_present']:
        try:
            sm = get_sheets_manager()
            ws = sm.get_worksheet()
            status_lines.append(f"• Google Sheets Connection: ✅ Connected to '{ws.title}'")
        except Exception as e:
            status_lines.append(f"• Google Sheets Connection: ❌ Error ({str(e)})")

    await update.message.reply_text("\n".join(status_lines), parse_mode=ParseMode.HTML)

async def cmd_help(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user = update.effective_user
    if not is_authorized(user.id):
        return

    text = (
        "📖 <b>How to Use Finwatch:</b>\n\n"
        "1. <b>Capture Receipt:</b> Take a screenshot of the payment confirmation screen on GPay, PhonePe, Paytm, or BHIM.\n"
        "2. <b>Send or Share:</b> Share directly to this chat.\n"
        "3. <b>Optional Caption:</b> Add a caption when sharing (e.g. <code>Zomato food</code>, <code>Uber to office</code>, <code>Gym fee</code>).\n"
        "4. <b>Interactive Quick-Buttons:</b> If no caption was given, tap any category button under the bot confirmation to set the category in Google Sheets.\n"
        "5. <b>Follow-up Messages:</b> You can also just type a category like <code>travel</code> or <code>food</code> right after sending a photo."
    )
    await update.message.reply_text(text, parse_mode=ParseMode.HTML)

async def handle_photo(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user = update.effective_user
    if not is_authorized(user.id):
        await update.message.reply_text("⛔ Unauthorized.")
        return

    msg = update.message
    caption = msg.caption or ""
    
    # Indicate bot is processing (non-fatal if Telegram API has a transient blip)
    try:
        await context.bot.send_chat_action(chat_id=msg.chat_id, action=ChatAction.TYPING)
    except NetworkError as e:
        logger.warning("Failed to send typing action (continuing): %s", e)

    status_msg = await _with_network_retry(
        lambda: msg.reply_text("⏳ Analyzing payment screenshot with Gemini Vision...")
    )

    try:
        # Download highest resolution photo
        photo_file = await _with_network_retry(lambda: msg.photo[-1].get_file())
        photo_bytes = await _with_network_retry(lambda: photo_file.download_as_bytearray())

        # Parse with Gemini Vision
        details: TransactionDetails = parse_receipt_gemini(
            image_bytes=bytes(photo_bytes),
            api_key=Config.GEMINI_API_KEY,
            user_caption=caption
        )

        if not details.is_payment_receipt:
            await status_msg.edit_text(
                "⚠️ <b>Could not recognize a successful UPI receipt.</b>\n"
                "Please make sure the screenshot clearly displays the payment confirmation or debit amount.",
                parse_mode=ParseMode.HTML
            )
            return

        # Check for duplicate UPI reference ID
        sm = get_sheets_manager()
        is_dup = sm.is_duplicate_ref(details.upi_ref_id)

        # Append row to Google Sheets
        row_idx = sm.append_transaction(details, telegram_msg_id=msg.message_id)

        # Store session for follow-up edits
        session_manager.set_active_transaction(
            user_id=user.id,
            row_index=row_idx,
            bot_msg_id=status_msg.message_id,
            details=details
        )

        # Build response card
        dup_warning = "\n⚠️ <i>Note: This UPI Ref was already recorded earlier!</i>\n" if is_dup else ""
        card = (
            f"✅ <b>Logged to Google Sheet!</b>{dup_warning}\n\n"
            f"• <b>Amount:</b> ₹{details.amount:,.2f}\n"
            f"• <b>Payee:</b> {details.payee or 'Unknown'}\n"
            f"• <b>Category:</b> <code>{details.category or 'Other'}</code>\n"
            f"• <b>Payment App:</b> {details.source_app or 'UPI'}\n"
            f"• <b>Date:</b> {details.date or 'Today'} | {details.time or ''}\n"
            f"• <b>UPI Ref:</b> <code>{details.upi_ref_id or 'N/A'}</code>\n"
        )
        if details.debited_account:
            card += f"• <b>Account:</b> {details.debited_account}\n"
        if details.notes:
            card += f"• <b>Notes:</b> {details.notes}\n"

        card += "\n<i>Tap to change category or reply with text:</i>"

        keyboard = build_category_keyboard(row_idx)
        await status_msg.edit_text(card, reply_markup=keyboard, parse_mode=ParseMode.HTML)

    except Exception as e:
        logger.error(f"Error handling receipt photo: {e}", exc_info=True)
        await status_msg.edit_text(f"❌ Failed to process receipt: {str(e)}")

async def handle_callback_query(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    await query.answer()

    user = update.effective_user
    if not is_authorized(user.id):
        return

    data = query.data
    if not data or not data.startswith("cat:"):
        return

    parts = data.split(":")
    if len(parts) != 3:
        return

    new_category = parts[1]
    try:
        row_index = int(parts[2])
    except ValueError:
        return

    try:
        sm = get_sheets_manager()
        sm.update_category(row_index, new_category)

        # Update message
        original_text = query.message.text_html or query.message.text
        # Replace category line in message
        lines = original_text.split("\n")
        updated_lines = []
        for line in lines:
            if "Category:" in line:
                updated_lines.append(f"• <b>Category:</b> <code>{new_category}</code> (updated)")
            else:
                updated_lines.append(line)

        updated_text = "\n".join(updated_lines)
        await query.edit_message_text(
            updated_text,
            reply_markup=build_category_keyboard(row_index),
            parse_mode=ParseMode.HTML
        )
    except Exception as e:
        logger.error(f"Error updating category via callback: {e}")
        await query.message.reply_text(f"❌ Failed to update category in Sheet: {str(e)}")

async def handle_text(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user = update.effective_user
    if not is_authorized(user.id):
        return

    text = update.message.text.strip()
    active_session = session_manager.get_active_transaction(user.id)

    if not active_session:
        await update.message.reply_text(
            "ℹ️ Share a payment screenshot to log a transaction.\nType /help for instructions."
        )
        return

    row_index = active_session["row_index"]
    matched_cat = SessionManager.match_category(text)

    try:
        sm = get_sheets_manager()
        if matched_cat:
            sm.update_category(row_index, matched_cat)
            await update.message.reply_text(
                f"✅ Category updated to <b>{matched_cat}</b> for your last transaction in Google Sheets.",
                parse_mode=ParseMode.HTML
            )
        else:
            sm.update_notes(row_index, text)
            await update.message.reply_text(
                f"📝 Added note: <i>'{text}'</i> to your last transaction in Google Sheets.",
                parse_mode=ParseMode.HTML
            )
    except Exception as e:
        logger.error(f"Error handling follow-up text: {e}")
        await update.message.reply_text(f"❌ Failed to update transaction: {str(e)}")

HEALTH_PAGE_HTML = """<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="utf-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1" />
  <title>Finwatch · Active</title>
  <style>
    :root {
      color-scheme: dark;
      --bg: #0b0f17;
      --card: #121826;
      --border: rgba(255, 255, 255, 0.08);
      --text: #f3f4f6;
      --muted: #9ca3af;
      --accent: #10b981;
      --accent-glow: rgba(16, 185, 129, 0.25);
    }
    * { box-sizing: border-box; margin: 0; padding: 0; }
    body {
      min-height: 100vh;
      display: grid;
      place-items: center;
      padding: 24px;
      font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif;
      background:
        radial-gradient(600px circle at 20% 20%, rgba(16, 185, 129, 0.12), transparent 50%),
        radial-gradient(500px circle at 80% 80%, rgba(59, 130, 246, 0.10), transparent 50%),
        var(--bg);
      color: var(--text);
    }
    .card {
      width: 100%;
      max-width: 420px;
      background: var(--card);
      border: 1px solid var(--border);
      border-radius: 16px;
      padding: 28px;
      box-shadow: 0 20px 50px rgba(0, 0, 0, 0.45);
    }
    .header {
      display: flex;
      align-items: center;
      justify-content: space-between;
      gap: 12px;
      margin-bottom: 14px;
    }
    .brand {
      display: flex;
      align-items: center;
      gap: 10px;
      font-size: 1.25rem;
      font-weight: 700;
      letter-spacing: -0.02em;
    }
    .logo {
      width: 34px;
      height: 34px;
      border-radius: 10px;
      display: grid;
      place-items: center;
      background: linear-gradient(135deg, #10b981, #059669);
      color: #052e16;
      font-weight: 800;
      font-size: 1rem;
    }
    .badge {
      display: inline-flex;
      align-items: center;
      gap: 8px;
      padding: 6px 12px;
      border-radius: 999px;
      font-size: 0.78rem;
      font-weight: 600;
      color: #6ee7b7;
      background: rgba(16, 185, 129, 0.12);
      border: 1px solid rgba(16, 185, 129, 0.28);
    }
    .dot {
      width: 8px;
      height: 8px;
      border-radius: 50%;
      background: var(--accent);
      box-shadow: 0 0 0 4px var(--accent-glow);
      animation: pulse 2s infinite;
    }
    @keyframes pulse {
      0%, 100% { box-shadow: 0 0 0 0 var(--accent-glow); }
      50% { box-shadow: 0 0 0 6px transparent; }
    }
    .desc {
      color: var(--muted);
      font-size: 0.92rem;
      line-height: 1.5;
      margin-bottom: 22px;
    }
    .meta {
      border-top: 1px solid var(--border);
      padding-top: 16px;
      display: grid;
      gap: 10px;
      font-size: 0.85rem;
    }
    .row {
      display: flex;
      justify-content: space-between;
      align-items: center;
    }
    .label { color: var(--muted); }
    .val { font-family: ui-monospace, SFMono-Regular, Menlo, monospace; color: var(--text); }
  </style>
</head>
<body>
  <main class="card">
    <div class="header">
      <div class="brand">
        <div class="logo">F</div>
        <span>Finwatch</span>
      </div>
      <span class="badge"><span class="dot"></span>Finwatch Active</span>
    </div>
    <p class="desc">Telegram receipt &amp; expense tracker powered by Gemini Vision and Google Sheets.</p>
    <div class="meta">
      <div class="row"><span class="label">Service</span><span class="val">Online</span></div>
      <div class="row"><span class="label">Mode</span><span class="val">Webhook</span></div>
      <div class="row"><span class="label">Health</span><span class="val">200 OK</span></div>
    </div>
  </main>
</body>
</html>
"""


class HealthCheckHandler(tornado.web.RequestHandler):
    """Lightweight HTTP handler on / for Render health checks."""

    async def get(self) -> None:
        self.set_status(HTTPStatus.OK)
        self.set_header("Content-Type", "text/html; charset=utf-8")
        self.finish(HEALTH_PAGE_HTML)


class TelegramWebhookHandler(tornado.web.RequestHandler):
    """Receives Telegram webhook POSTs and enqueues updates for async processing."""

    def initialize(self, bot_app: Application, secret_token: Optional[str] = None) -> None:
        self.bot_app = bot_app
        self.secret_token = secret_token

    async def post(self) -> None:
        if self.secret_token:
            header_token = self.request.headers.get("X-Telegram-Bot-Api-Secret-Token", "")
            if not hmac.compare_digest(header_token, self.secret_token):
                self.set_status(HTTPStatus.FORBIDDEN)
                self.finish("Forbidden")
                return

        try:
            data = json.loads(self.request.body.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            self.set_status(HTTPStatus.BAD_REQUEST)
            self.finish("Invalid JSON")
            return

        update = Update.de_json(data, self.bot_app.bot)
        if update is not None:
            await self.bot_app.update_queue.put(update)

        self.set_status(HTTPStatus.OK)
        self.finish("OK")


def create_webhook_app(
    application: Application,
    secret_token: Optional[str] = None,
) -> tornado.web.Application:
    """Builds the Tornado app serving both Render health checks and Telegram webhooks."""
    return tornado.web.Application(
        [
            (r"/", HealthCheckHandler),
            (
                rf"{WEBHOOK_PATH}/?",
                TelegramWebhookHandler,
                {"bot_app": application, "secret_token": secret_token},
            ),
        ]
    )


async def run_webhook_server(
    application: Application,
    webhook_base_url: str,
    port: int,
    secret_token: Optional[str] = None,
) -> None:
    """Runs the bot in webhook mode with an integrated health-check endpoint."""
    stop_event = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, stop_event.set)
        except NotImplementedError:
            pass

    await application.initialize()
    await application.start()

    server = tornado.httpserver.HTTPServer(create_webhook_app(application, secret_token))
    server.listen(port, address="0.0.0.0")

    webhook_endpoint = f"{webhook_base_url.rstrip('/')}{WEBHOOK_PATH}"
    await application.bot.set_webhook(
        url=webhook_endpoint,
        secret_token=secret_token,
        drop_pending_updates=False,
    )
    logger.info("Telegram webhook registered at %s (listening on 0.0.0.0:%d)", webhook_endpoint, port)

    try:
        await stop_event.wait()
    finally:
        server.stop()
        await server.close_all_connections()
        await application.stop()
        await application.shutdown()

async def _with_network_retry(call, retries: int = 2, base_delay: float = 0.75):
    """Retries transient Telegram NetworkError calls with short exponential backoff."""
    for attempt in range(retries + 1):
        try:
            return await call()
        except NetworkError as e:
            if attempt >= retries:
                raise
            delay = base_delay * (2 ** attempt)
            logger.warning("Transient Telegram network error (retrying in %.2fs): %s", delay, e)
            await asyncio.sleep(delay)


async def error_handler(update: object, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Logs Telegram errors cleanly, suppressing noisy tracebacks for transient deploy Conflicts."""
    if isinstance(context.error, Conflict):
        logger.warning(
            "Telegram polling conflict (another instance active or deploy overlap): %s",
            context.error,
        )
        return
    if isinstance(context.error, NetworkError):
        logger.warning("Transient Telegram network error: %s", context.error)
        return
    logger.error("Unhandled Telegram bot error:", exc_info=context.error)

def main() -> None:
    token = Config.TELEGRAM_BOT_TOKEN
    if not token:
        logger.error("TELEGRAM_BOT_TOKEN is missing! Set it in .env or environment.")
        print("\nERROR: TELEGRAM_BOT_TOKEN is not configured.")
        print("Please configure your .env file. See .env.example for guidance.\n")
        return

    logger.info("Starting Finwatch Telegram Bot...")
    app = Application.builder().token(token).build()

    # Commands
    app.add_handler(CommandHandler("start", cmd_start))
    app.add_handler(CommandHandler("id", cmd_id))
    app.add_handler(CommandHandler("status", cmd_status))
    app.add_handler(CommandHandler("help", cmd_help))

    # Media and messages
    app.add_handler(MessageHandler(filters.PHOTO, handle_photo))
    app.add_handler(CallbackQueryHandler(handle_callback_query))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, handle_text))

    # Errors
    app.add_error_handler(error_handler)

    webhook_base_url = Config.get_webhook_url()
    if webhook_base_url:
        port = Config.get_port()
        secret_token = Config.get_webhook_secret()
        logger.info("Starting Finwatch in webhook mode on port %d...", port)
        asyncio.run(run_webhook_server(app, webhook_base_url, port, secret_token))
    else:
        # Local development fallback: long-polling without dropping queued updates
        logger.info("Bot is running in polling mode. Press Ctrl+C to stop.")
        app.run_polling(drop_pending_updates=False)

if __name__ == "__main__":
    main()
