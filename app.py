import os
import json
import time
import hmac
import hashlib
import logging
import secrets
import threading
from datetime import datetime, timedelta, timezone
from urllib.parse import parse_qsl

import psycopg2
from psycopg2.extras import RealDictCursor
from flask import Flask, jsonify, request, send_from_directory
from telegram import Update, InlineKeyboardButton, InlineKeyboardMarkup, WebAppInfo
from telegram.ext import Application, CommandHandler, CallbackQueryHandler, ContextTypes

logging.basicConfig(level=logging.INFO)
log = logging.getLogger("guess-arena-beta")

BOT_TOKEN = os.environ["BOT_TOKEN"]
DATABASE_URL = os.environ["DATABASE_URL"]
WEBAPP_URL = os.environ.get("WEBAPP_URL", "").rstrip("/")
OWNER_ID = int(os.environ.get("OWNER_TELEGRAM_ID", "0"))
PORT = int(os.environ.get("PORT", "10000"))
BOT_NAME = "GUESS ARENA BETA"

app = Flask(__name__, static_folder="webapp", static_url_path="/webapp")
DB_LOCK = threading.RLock()


def db():
    return psycopg2.connect(DATABASE_URL, cursor_factory=RealDictCursor, connect_timeout=15)


def init_db():
    statements = [
        """CREATE TABLE IF NOT EXISTS beta_profiles (
            telegram_id BIGINT PRIMARY KEY, username TEXT, display_name TEXT NOT NULL DEFAULT '',
            points INTEGER NOT NULL DEFAULT 0, xp INTEGER NOT NULL DEFAULT 0,
            created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(), is_banned BOOLEAN NOT NULL DEFAULT FALSE
        )""",
        "ALTER TABLE beta_profiles ADD COLUMN IF NOT EXISTS is_banned BOOLEAN NOT NULL DEFAULT FALSE",
        "ALTER TABLE beta_profiles ADD COLUMN IF NOT EXISTS username TEXT",
        "ALTER TABLE beta_profiles ADD COLUMN IF NOT EXISTS display_name TEXT NOT NULL DEFAULT ''",
        "ALTER TABLE beta_profiles ADD COLUMN IF NOT EXISTS points INTEGER NOT NULL DEFAULT 0",
        "ALTER TABLE beta_profiles ADD COLUMN IF NOT EXISTS xp INTEGER NOT NULL DEFAULT 0",
        """CREATE TABLE IF NOT EXISTS beta_matches (
            id BIGSERIAL PRIMARY KEY, player_one BIGINT, player_two BIGINT,
            status TEXT NOT NULL DEFAULT 'pending', created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
        )""",
        """CREATE TABLE IF NOT EXISTS beta_games (
            id BIGSERIAL PRIMARY KEY, telegram_id BIGINT, secret_number INTEGER,
            attempts INTEGER NOT NULL DEFAULT 0, status TEXT NOT NULL DEFAULT 'active',
            points_awarded INTEGER NOT NULL DEFAULT 0, xp_awarded INTEGER NOT NULL DEFAULT 0,
            created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(), finished_at TIMESTAMPTZ
        )""",
        "ALTER TABLE beta_games ADD COLUMN IF NOT EXISTS boost_points_x2 BOOLEAN NOT NULL DEFAULT FALSE",
        "ALTER TABLE beta_games ADD COLUMN IF NOT EXISTS boost_xp_x2 BOOLEAN NOT NULL DEFAULT FALSE",
        "ALTER TABLE beta_games ADD COLUMN IF NOT EXISTS hint_type TEXT",
        """CREATE TABLE IF NOT EXISTS beta_access (
            telegram_id BIGINT PRIMARY KEY, username TEXT, display_name TEXT,
            status TEXT NOT NULL DEFAULT 'pending', requested_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            reviewed_at TIMESTAMPTZ, reviewed_by BIGINT
        )""",
        """CREATE TABLE IF NOT EXISTS beta_friend_access (
            telegram_id BIGINT PRIMARY KEY, username TEXT, status TEXT DEFAULT 'pending',
            created_at TIMESTAMPTZ DEFAULT NOW()
        )""",
        """CREATE TABLE IF NOT EXISTS beta_challenges (
            id BIGSERIAL PRIMARY KEY, player_one BIGINT NOT NULL, player_two BIGINT NOT NULL,
            status TEXT NOT NULL DEFAULT 'pending', secret_number INTEGER,
            current_turn BIGINT, player_one_attempts INTEGER NOT NULL DEFAULT 0,
            player_two_attempts INTEGER NOT NULL DEFAULT 0, deadline TIMESTAMPTZ,
            winner BIGINT, created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(), finished_at TIMESTAMPTZ
        )""",
        """CREATE TABLE IF NOT EXISTS beta_daily_claims (
            telegram_id BIGINT NOT NULL, claim_date DATE NOT NULL DEFAULT CURRENT_DATE,
            PRIMARY KEY (telegram_id, claim_date)
        )""",
        """CREATE TABLE IF NOT EXISTS beta_teams (
            id BIGSERIAL PRIMARY KEY, name TEXT NOT NULL UNIQUE, leader_id BIGINT NOT NULL,
            created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
        )""",
        """CREATE TABLE IF NOT EXISTS beta_team_members (
            team_id BIGINT NOT NULL REFERENCES beta_teams(id) ON DELETE CASCADE,
            telegram_id BIGINT NOT NULL, joined_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            PRIMARY KEY(team_id, telegram_id), UNIQUE(telegram_id)
        )""",
        """CREATE TABLE IF NOT EXISTS beta_tournaments (
            id BIGSERIAL PRIMARY KEY, name TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'open',
            created_by BIGINT, created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            ended_at TIMESTAMPTZ
        )""",
        """CREATE TABLE IF NOT EXISTS beta_tournament_entries (
            tournament_id BIGINT NOT NULL REFERENCES beta_tournaments(id) ON DELETE CASCADE,
            telegram_id BIGINT NOT NULL, joined_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            PRIMARY KEY(tournament_id, telegram_id)
        )""",
        """CREATE TABLE IF NOT EXISTS beta_shop_items (
            id TEXT PRIMARY KEY, name TEXT NOT NULL, description TEXT NOT NULL,
            price INTEGER NOT NULL, duration_hours INTEGER NOT NULL DEFAULT 0,
            uses INTEGER NOT NULL DEFAULT 1, active BOOLEAN NOT NULL DEFAULT TRUE
        )""",
        """CREATE TABLE IF NOT EXISTS beta_inventory (
            id BIGSERIAL PRIMARY KEY, telegram_id BIGINT NOT NULL, item_id TEXT NOT NULL,
            quantity INTEGER NOT NULL DEFAULT 1, uses_remaining INTEGER NOT NULL DEFAULT 1,
            expires_at TIMESTAMPTZ, created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
        )""",
        """CREATE TABLE IF NOT EXISTS beta_seasons (
            id BIGSERIAL PRIMARY KEY, name TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'active',
            started_at TIMESTAMPTZ NOT NULL DEFAULT NOW(), ended_at TIMESTAMPTZ,
            deduction_applied BOOLEAN NOT NULL DEFAULT FALSE
        )""",
        """CREATE TABLE IF NOT EXISTS beta_season_deductions (
            season_id BIGINT NOT NULL REFERENCES beta_seasons(id),
            telegram_id BIGINT NOT NULL, old_points INTEGER NOT NULL,
            new_points INTEGER NOT NULL, created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            PRIMARY KEY(season_id, telegram_id)
        )""",
        """CREATE TABLE IF NOT EXISTS beta_match_history (
            id BIGSERIAL PRIMARY KEY, telegram_id BIGINT NOT NULL, match_type TEXT NOT NULL,
            opponent_id BIGINT, result TEXT NOT NULL, points_change INTEGER NOT NULL DEFAULT 0,
            xp_change INTEGER NOT NULL DEFAULT 0, details JSONB NOT NULL DEFAULT '{}'::jsonb,
            created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
        )""",
        "CREATE INDEX IF NOT EXISTS beta_history_player_idx ON beta_match_history(telegram_id, created_at DESC)",
    ]
    with DB_LOCK, db() as conn, conn.cursor() as cur:
        for sql in statements:
            cur.execute(sql)

        challenge_columns = [
            "player_one BIGINT",
            "player_two BIGINT",
            "status TEXT NOT NULL DEFAULT 'pending'",
            "secret_number INTEGER",
            "current_turn BIGINT",
            "player_one_attempts INTEGER NOT NULL DEFAULT 0",
            "player_two_attempts INTEGER NOT NULL DEFAULT 0",
            "deadline TIMESTAMPTZ",
            "winner BIGINT",
            "created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()",
            "finished_at TIMESTAMPTZ",
        ]
        for column in challenge_columns:
            cur.execute(f"ALTER TABLE beta_challenges ADD COLUMN IF NOT EXISTS {column}")
        cur.execute("""CREATE INDEX IF NOT EXISTS beta_challenges_players_idx
                       ON beta_challenges(player_one, player_two, created_at DESC)""")

        items = [
            ("points_x2", "مضاعفة النقاط", "مضاعفة نقاط الفوز في المباراة الفردية القادمة", 75, 0, 1),
            ("xp_x2", "مضاعفة الخبرة", "مضاعفة خبرة المباراة الفردية القادمة", 75, 0, 1),
            ("hint", "تلميح عادي", "تلميح زوجي/فردي للعبة القادمة", 150, 72, 1),
            ("smart_hint", "تلميح ذكي", "تلميح يحدد نصف مجال الرقم للعبة القادمة", 300, 24, 1),
        ]
        for item in items:
            cur.execute("""INSERT INTO beta_shop_items(id,name,description,price,duration_hours,uses)
                           VALUES(%s,%s,%s,%s,%s,%s) ON CONFLICT(id) DO NOTHING""", item)
        cur.execute("""INSERT INTO beta_access(telegram_id,username,status,requested_at)
                       SELECT telegram_id, username, COALESCE(status,'pending'), COALESCE(created_at,NOW())
                       FROM beta_friend_access
                       ON CONFLICT(telegram_id) DO NOTHING""")
        conn.commit()


def fail(message, code=400):
    return jsonify({"ok": False, "error": message}), code


def get_user():
    init_data = request.headers.get("X-Telegram-Init-Data", "")
    if not init_data:
        return None, "افتح اللعبة من خلال البوت."
    try:
        values = dict(parse_qsl(init_data, keep_blank_values=True))
        received_hash = values.pop("hash", "")
        if not received_hash:
            return None, "بيانات تسجيل الدخول غير صالحة."
        data_check = "\n".join(f"{k}={v}" for k, v in sorted(values.items()))
        secret = hmac.new(b"WebAppData", BOT_TOKEN.encode(), hashlib.sha256).digest()
        calculated = hmac.new(secret, data_check.encode(), hashlib.sha256).hexdigest()
        if not hmac.compare_digest(calculated, received_hash):
            return None, "تعذر التحقق من جلسة تيليجرام."
        auth_date = int(values.get("auth_date", "0"))
        if abs(time.time() - auth_date) > 86400:
            return None, "انتهت صلاحية الجلسة. افتح اللعبة من البوت مجددًا."
        user = json.loads(values.get("user", "{}"))
        if not user.get("id"):
            return None, "لم يتم العثور على حساب تيليجرام."
        return user, None
    except Exception:
        log.exception("Telegram initData validation failed")
        return None, "بيانات تسجيل الدخول غير مكتملة."


def profile(user, create=True):
    uid = int(user["id"])
    username = user.get("username") or ""
    display = " ".join(x for x in [user.get("first_name", ""), user.get("last_name", "")] if x).strip()
    with db() as conn, conn.cursor() as cur:
        if create:
            cur.execute("""INSERT INTO beta_profiles(telegram_id,username,display_name)
                           VALUES(%s,%s,%s)
                           ON CONFLICT(telegram_id) DO UPDATE SET username=EXCLUDED.username,
                           display_name=EXCLUDED.display_name""", (uid, username, display))
        cur.execute("SELECT * FROM beta_profiles WHERE telegram_id=%s", (uid,))
        row = cur.fetchone()
        conn.commit()
    return row


def auth(require_approved=True):
    user, error = get_user()
    if error:
        return None, None, fail(error, 401)
    row = profile(user)
    uid = int(user["id"])
    if row and row.get("is_banned") and uid != OWNER_ID:
        return None, None,
