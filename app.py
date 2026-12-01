
import os
import asyncio
import hmac
import hashlib
import json
import logging
import threading
import time
from contextlib import contextmanager
from urllib.parse import parse_qsl

import psycopg2
from psycopg2.extras import RealDictCursor
from flask import Flask, jsonify, request, send_from_directory
from telegram import (
    Update,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    WebAppInfo,
)
from telegram.ext import Application, CommandHandler, ContextTypes

logging.basicConfig(level=logging.INFO)
log = logging.getLogger("guess-arena-beta")

BOT_TOKEN = os.environ["BOT_TOKEN"]
DATABASE_URL = os.environ["DATABASE_URL"]
WEBAPP_URL = os.environ["WEBAPP_URL"].rstrip("/")
OWNER_TELEGRAM_ID = os.environ.get("OWNER_TELEGRAM_ID", "").strip()

server = Flask(__name__, static_folder="webapp")


@contextmanager
def db():
    conn = psycopg2.connect(
        DATABASE_URL,
        cursor_factory=RealDictCursor
    )
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def init_db():
    # جداول مستقلة للبيتا، لا تعدّل جداول البوت القديم.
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
                    player_one BIGINT NOT NULL
                        REFERENCES beta_profiles(telegram_id),
                    player_two BIGINT NOT NULL
                        REFERENCES beta_profiles(telegram_id),
                    status TEXT NOT NULL DEFAULT 'waiting',
                    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
                )
            """)


def is_owner(user_id):
    return (
        bool(OWNER_TELEGRAM_ID)
        and str(user_id) == OWNER_TELEGRAM_ID
    )


def validate_init_data(init_data: str):
    if not init_data:
        return None

    values = dict(parse_qsl(init_data, keep_blank_values=True))
    received_hash = values.pop("hash", None)

    if not received_hash or not values.get("auth_date"):
        return None

    try:
        if abs(time.time() - int(values["auth_date"])) > 86400:
            return None
    except (TypeError, ValueError):
        return None

    data_check_string = "\n".join(
        f"{key}={value}"
        for key, value in sorted(values.items())
    )

    secret_key = hmac.new(
        b"WebAppData",
        BOT_TOKEN.encode(),
        hashlib.sha256
    ).digest()

    calculated = hmac.new(
        secret_key,
        data_check_string.encode(),
        hashlib.sha256
    ).hexdigest()

    if not hmac.compare_digest(calculated, received_hash):
        return None

    try:
        return json.loads(values["user"])
    except (KeyError, json.JSONDecodeError):
        return None


def owner_from_request():
    user = validate_init_data(
        request.headers.get("X-Telegram-Init-Data", "")
    )

    if not user or not is_owner(user.get("id")):
        return None

    return user


@server.get("/")
def index():
    return send_from_directory("webapp", "index.html")


@server.get("/health")
def health():
    return jsonify({
        "status": "GUESS ARENA BETA OK"
    })


@server.post("/api/session")
def session():
    user = owner_from_request()

    if not user:
        return jsonify({
            "error": "هذه النسخة التجريبية خاصة بصاحبها فقط"
        }), 403

    display_name = " ".join(
        part
        for part in [
            user.get("first_name", ""),
            user.get("last_name", "")
        ]
        if part
    ).strip() or "Player"

    with db() as conn:
        with conn.cursor() as cur:
            cur.execute("""
                INSERT INTO beta_profiles (
                    telegram_id,
                    username,
                    display_name
                )
                VALUES (%s, %s, %s)
                ON CONFLICT (telegram_id) DO UPDATE SET
                    username = EXCLUDED.username,
                    display_name = EXCLUDED.display_name
                RETURNING
                    telegram_id,
                    username,
                    display_name,
                    points,
                    xp
            """, (
                user["id"],
                user.get("username"),
                display_name
            ))

            profile = cur.fetchone()

    return jsonify({
        "profile": dict(profile)
    })


async def start(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE
):
    if not update.effective_user or not update.message:
        return

    uid = update.effective_user.id

    if not OWNER_TELEGRAM_ID:
        await update.message.reply_text(
            "تم تشغيل GUESS ARENA BETA.\n"
            f"رقم حسابك في تلجرام: {uid}\n\n"
            "ضع هذا الرقم في Render كمتغير "
            "OWNER_TELEGRAM_ID ثم أعد النشر."
        )
        return

    if not is_owner(uid):
        await update.message.reply_text(
            "هذه النسخة التجريبية خاصة بصاحبها فقط."
        )
        return

    keyboard = [[
        InlineKeyboardButton(
            "🎮 دخول GUESS ARENA BETA",
            web_app=WebAppInfo(url=WEBAPP_URL)
        )
    ]]

    await update.message.reply_text(
        "أهلًا بك في النسخة التجريبية الخاصة! "
        "اضغط للدخول إلى الساحة.",
        reply_markup=InlineKeyboardMarkup(keyboard)
    )


def run_web_server():
    port = int(os.environ.get("PORT", "10000"))

    server.run(
        host="0.0.0.0",
        port=port,
        use_reloader=False
    )


def main():
    # إنشاء Event Loop صراحةً لتوافق Python 3.14
    loop = asyncio.new_event_loop()
    asyncio.set_event_loop(loop)

    init_db()

    # تشغيل Flask في Thread منفصل
    threading.Thread(
        target=run_web_server,
        daemon=True
    ).start()

    bot_app = (
        Application.builder()
        .token(BOT_TOKEN)
        .build()
    )

    bot_app.add_handler(
        CommandHandler("start", start)
    )

    log.info("Starting GUESS ARENA BETA bot polling")

    bot_app.run_polling(
        drop_pending_updates=True
    )


if __name__ == "__main__":
    main()
