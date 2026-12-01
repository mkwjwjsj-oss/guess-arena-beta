import os
import hmac
import hashlib
import json
import logging
import threading
from urllib.parse import parse_qsl

import psycopg2
from psycopg2.extras import RealDictCursor
from flask import Flask, jsonify, request, send_from_directory
from telegram import Update, InlineKeyboardButton, InlineKeyboardMarkup, WebAppInfo
from telegram.ext import Application, CommandHandler, ContextTypes

logging.basicConfig(level=logging.INFO)
log = logging.getLogger("guess-arena-beta")

BOT_TOKEN = os.environ["BOT_TOKEN"]
DATABASE_URL = os.environ["DATABASE_URL"]
WEBAPP_URL = os.environ["WEBAPP_URL"].rstrip("/")
OWNER_TELEGRAM_ID = os.environ.get("OWNER_TELEGRAM_ID", "").strip()

app = Flask(__name__, static_folder="webapp")

def db():
    return psycopg2.connect(DATABASE_URL, cursor_factory=RealDictCursor)

def init_db():
    # Beta tables are deliberately isolated; no old tables are modified or deleted.
    with db() as conn:
        with conn.cursor() as cur:
            cur.execute("""
                CREATE TABLE IF NOT EXISTS beta_profiles (
                    telegram_id BIGINT PRIMARY KEY,
                    username TEXT,
                    display_name TEXT NOT NULL,
                    points INTEGER NOT NULL DEFAULT 0,
                    xp INTEGER NOT NULL DEFAULT 0,
                    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
                )
            """)
            cur.execute("""
                CREATE TABLE IF NOT EXISTS beta_matches (
                    id BIGSERIAL PRIMARY KEY,
                    player_one BIGINT NOT NULL REFERENCES beta_profiles(telegram_id),
                    player_two BIGINT NOT NULL REFERENCES beta_profiles(telegram_id),
                    status TEXT NOT NULL DEFAULT 'waiting',
                    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
                )
            """)

def is_owner(user_id):
    return bool(OWNER_TELEGRAM_ID) and str(user_id) == OWNER_TELEGRAM_ID

def validate_init_data(init_data: str):
    if not init_data:
        return None
    values = dict(parse_qsl(init_data, keep_blank_values=True))
    received_hash = values.pop("hash", None)
    if not received_hash:
        return None
    auth_date = values.get("auth_date")
    if not auth_date:
        return None
    try:
        import time
        if abs(time.time() - int(auth_date)) > 86400:
            return None
    except (TypeError, ValueError):
        return None

    data_check_string = "\n".join(f"{k}={v}" for k, v in sorted(values.items()))
    secret_key = hmac.new(b"WebAppData", BOT_TOKEN.encode(), hashlib.sha256).digest()
    calculated = hmac.new(secret_key, data_check_string.encode(), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(calculated, received_hash):
        return None
    try:
        user = json.loads(values["user"])
    except (KeyError, json.JSONDecodeError):
        return None
    return user

def owner_from_request():
    user = validate_init_data(request.headers.get("X-Telegram-Init-Data", ""))
    if not user or not is_owner(user.get("id")):
        return None
    return user

@app.get("/")
def index():
    return send_from_directory("webapp", "index.html")

@app.get("/health")
def health():
    return jsonify({"status": "GUESS ARENA BETA OK"})

@app.post("/api/session")
def session():
    user = owner_from_request()
    if not user:
        return jsonify({"error": "هذا الإصدار التجريبي خاص بصاحبه فقط"}), 403
    first = (user.get("first_name") or "").strip()
    last = (user.get("last_name") or "").strip()
    display_name = (first + " " + last).strip() or "Player"
    with db() as conn:
        with conn.cursor() as cur:
            cur.execute("""
                INSERT INTO beta_profiles (telegram_id, username, display_name)
                VALUES (%s, %s, %s)
                ON CONFLICT (telegram_id) DO UPDATE SET
                    username = EXCLUDED.username,
                    display_name = EXCLUDED.display_name
                RETURNING telegram_id, username, display_name, points, xp
            """, (user["id"], user.get("username"), display_name))
            profile = cur.fetchone()
    return jsonify({"profile": dict(profile)})

async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    uid = update.effective_user.id
    if not OWNER_TELEGRAM_ID:
        await update.message.reply_text(
            f"تم تشغيل بوت GUESS ARENA BETA.\nرقم حسابك في تلجرام: {uid}\n"
            "انسخ الرقم وضعه في Render داخل متغير OWNER_TELEGRAM_ID، ثم أعد النشر."
        )
        return
    if not is_owner(uid):
        await update.message.reply_text("هذه نسخة تجريبية خاصة ومغلقة حاليًا.")
        return
    keyboard = [[InlineKeyboardButton(
        "🎮 دخول GUESS ARENA BETA",
        web_app=WebAppInfo(url=WEBAPP_URL)
    )]]
    await update.message.reply_text(
        "أهلًا بك في النسخة التجريبية الخاصة! جاهز تدخل الساحة؟",
        reply_markup=InlineKeyboardMarkup(keyboard)
    )

def run_bot():
    bot_app = Application.builder().token(BOT_TOKEN).build()
    bot_app.add_handler(CommandHandler("start", start))
    log.info("Starting Telegram polling")
    bot_app.run_polling(drop_pending_updates=True)

if __name__ == "__main__":
    init_db()
    threading.Thread(target=run_bot, daemon=True).start()
    port = int(os.environ.get("PORT", "10000"))
    app.run(host="0.0.0.0", port=port)
