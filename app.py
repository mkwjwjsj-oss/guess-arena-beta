import os
import asyncio
import hmac
import hashlib
import json
import logging
import secrets
import threading
import time
from contextlib import contextmanager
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

server = Flask(__name__, static_folder="webapp")
POINTS_BY_ATTEMPT = [10, 8, 6, 4, 2, 1]
XP_BY_ATTEMPT = [100, 85, 70, 60, 50, 40]


@contextmanager
def db():
    conn = psycopg2.connect(DATABASE_URL, cursor_factory=RealDictCursor)
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def init_db():
    # Beta tables are isolated; existing bot tables are never altered.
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
            cur.execute("""
                CREATE TABLE IF NOT EXISTS beta_games (
                    id BIGSERIAL PRIMARY KEY,
                    telegram_id BIGINT NOT NULL REFERENCES beta_profiles(telegram_id),
                    secret_number INTEGER NOT NULL CHECK (secret_number BETWEEN 1 AND 100),
                    attempts INTEGER NOT NULL DEFAULT 0,
                    status TEXT NOT NULL DEFAULT 'active',
                    points_awarded INTEGER NOT NULL DEFAULT 0,
                    xp_awarded INTEGER NOT NULL DEFAULT 0,
                    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                    finished_at TIMESTAMPTZ
                )
            """)
            cur.execute("""
                CREATE INDEX IF NOT EXISTS beta_games_player_active_idx
                ON beta_games (telegram_id, status)
            """)


def is_owner(user_id):
    return bool(OWNER_TELEGRAM_ID) and str(user_id) == OWNER_TELEGRAM_ID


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

    data_check_string = "\n".join(f"{k}={v}" for k, v in sorted(values.items()))
    secret_key = hmac.new(b"WebAppData", BOT_TOKEN.encode(), hashlib.sha256).digest()
    calculated = hmac.new(secret_key, data_check_string.encode(), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(calculated, received_hash):
        return None
    try:
        return json.loads(values["user"])
    except (KeyError, json.JSONDecodeError):
        return None


def owner_from_request():
    user = validate_init_data(request.headers.get("X-Telegram-Init-Data", ""))
    if not user or not is_owner(user.get("id")):
        return None
    return user


def error(message, status=400):
    return jsonify({"error": message}), status


@server.get("/")
def index():
    return send_from_directory("webapp", "index.html")


@server.get("/health")
def health():
    return jsonify({"status": "GUESS ARENA BETA OK"})


@server.post("/api/session")
def session():
    user = owner_from_request()
    if not user:
        return error("هذه النسخة التجريبية خاصة بصاحبها فقط", 403)
    display_name = " ".join(
        part for part in [user.get("first_name", ""), user.get("last_name", "")] if part
    ).strip() or "Player"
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


@server.post("/api/game/start")
def game_start():
    user = owner_from_request()
    if not user:
        return error("انتهت الجلسة أو الحساب غير مصرح له", 403)
    with db() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT id FROM beta_games WHERE telegram_id=%s AND status='active' ORDER BY id DESC LIMIT 1", (user["id"],))
            active = cur.fetchone()
            if active:
                cur.execute("SELECT attempts FROM beta_games WHERE id=%s", (active["id"],))
                row = cur.fetchone()
                return jsonify({"game_id": active["id"], "attempts": row["attempts"], "remaining": 6-row["attempts"], "resumed": True})
            cur.execute("INSERT INTO beta_games (telegram_id, secret_number) VALUES (%s, %s) RETURNING id", (user["id"], secrets.randbelow(100)+1))
            game_id = cur.fetchone()["id"]
    return jsonify({"game_id": game_id, "attempts": 0, "remaining": 6, "resumed": False})


@server.post("/api/game/guess")
def game_guess():
    user = owner_from_request()
    if not user:
        return error("انتهت الجلسة أو الحساب غير مصرح له", 403)
    payload = request.get_json(silent=True) or {}
    try:
        guess = int(payload.get("guess"))
    except (TypeError, ValueError):
        return error("اكتب رقمًا صحيحًا من 1 إلى 100")
    if not 1 <= guess <= 100:
        return error("الرقم لازم يكون بين 1 و100")

    with db() as conn:
        with conn.cursor() as cur:
            cur.execute("""
                SELECT id, secret_number, attempts, status
                FROM beta_games
                WHERE telegram_id=%s AND status='active'
                ORDER BY id DESC LIMIT 1 FOR UPDATE
            """, (user["id"],))
            game = cur.fetchone()
            if not game:
                return error("ما عندك جولة نشطة. ابدأ جولة جديدة.", 409)

            attempt = game["attempts"] + 1
            secret = game["secret_number"]
            won = guess == secret
            lost = (not won and attempt >= 6)
            status = "won" if won else ("lost" if lost else "active")
            points = POINTS_BY_ATTEMPT[attempt-1] if won else 0
            xp = XP_BY_ATTEMPT[attempt-1] if won else (5 if lost else 0)

            cur.execute("""
                UPDATE beta_games SET attempts=%s, status=%s,
                    points_awarded=%s, xp_awarded=%s,
                    finished_at=CASE WHEN %s THEN NOW() ELSE finished_at END
                WHERE id=%s
            """, (attempt, status, points, xp, won or lost, game["id"]))

            if won or lost:
                cur.execute("UPDATE beta_profiles SET points=points+%s, xp=xp+%s WHERE telegram_id=%s RETURNING points, xp", (points, xp, user["id"]))
                profile = cur.fetchone()
            else:
                cur.execute("SELECT points, xp FROM beta_profiles WHERE telegram_id=%s", (user["id"],))
                profile = cur.fetchone()

    if won:
        message = "ممتاز! خمنت الرقم الصحيح 🎉"
    elif lost:
        message = f"انتهت المحاولات! الرقم كان {secret}. جولة جديدة؟"
    elif guess < secret:
        message = "الرقم السري أكبر من تخمينك ⬆️"
    else:
        message = "الرقم السري أصغر من تخمينك ⬇️"

    return jsonify({
        "message": message,
        "attempts": attempt,
        "remaining": 6-attempt,
        "status": status,
        "won": won,
        "lost": lost,
        "points_earned": points,
        "xp_earned": xp,
        "points": profile["points"],
        "xp": profile["xp"],
    })


async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not update.effective_user or not update.message:
        return
    uid = update.effective_user.id
    if not OWNER_TELEGRAM_ID:
        await update.message.reply_text(
            "تم تشغيل GUESS ARENA BETA.\n"
            f"رقم حسابك في تلجرام: {uid}\n\n"
            "ضع هذا الرقم في Render كمتغير OWNER_TELEGRAM_ID ثم أعد النشر."
        )
        return
    if not is_owner(uid):
        await update.message.reply_text("هذه النسخة التجريبية خاصة بصاحبها فقط.")
        return
    keyboard = [[InlineKeyboardButton("🎮 دخول GUESS ARENA BETA", web_app=WebAppInfo(url=WEBAPP_URL))]]
    await update.message.reply_text(
        "أهلًا بك في النسخة التجريبية الخاصة! اضغط للدخول إلى الساحة.",
        reply_markup=InlineKeyboardMarkup(keyboard)
    )


def run_web_server():
    port = int(os.environ.get("PORT", "10000"))
    server.run(host="0.0.0.0", port=port, use_reloader=False)


def main():
    # Create an explicit event loop for compatibility with newer Python versions.
    loop = asyncio.new_event_loop()
    asyncio.set_event_loop(loop)
    init_db()
    threading.Thread(target=run_web_server, daemon=True).start()
    bot_app = Application.builder().token(BOT_TOKEN).build()
    bot_app.add_handler(CommandHandler("start", start))
    log.info("Starting GUESS ARENA BETA bot polling")
    bot_app.run_polling(drop_pending_updates=True)


if __name__ == "__main__":
    main()
