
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
CHALLENGE_SECONDS = 120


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

            cur.execute("""
                CREATE TABLE IF NOT EXISTS beta_friend_access (
                    slot SMALLINT PRIMARY KEY DEFAULT 1 CHECK (slot = 1),
                    telegram_id BIGINT UNIQUE NOT NULL,
                    username TEXT,
                    display_name TEXT NOT NULL,
                    approved_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
                )
            """)

            cur.execute("""
                CREATE TABLE IF NOT EXISTS beta_access (
                    telegram_id BIGINT PRIMARY KEY,
                    username TEXT,
                    display_name TEXT NOT NULL,
                    status TEXT NOT NULL DEFAULT 'pending',
                    requested_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                    approved_at TIMESTAMPTZ
                )
            """)

            cur.execute("""
                INSERT INTO beta_access
                    (telegram_id, username, display_name, status, approved_at)
                SELECT telegram_id, username, display_name, 'approved', approved_at
                FROM beta_friend_access
                ON CONFLICT (telegram_id) DO NOTHING
            """)

            cur.execute("""
                CREATE INDEX IF NOT EXISTS beta_access_username_idx
                ON beta_access (LOWER(username))
            """)

            cur.execute("""
                CREATE TABLE IF NOT EXISTS beta_challenges (
                    id BIGSERIAL PRIMARY KEY,
                    owner_id BIGINT NOT NULL REFERENCES beta_profiles(telegram_id),
                    friend_id BIGINT NOT NULL REFERENCES beta_profiles(telegram_id),
                    secret_number INTEGER NOT NULL CHECK (secret_number BETWEEN 1 AND 100),
                    status TEXT NOT NULL DEFAULT 'pending',
                    current_turn BIGINT,
                    guesses INTEGER NOT NULL DEFAULT 0,
                    owner_guesses INTEGER NOT NULL DEFAULT 0,
                    friend_guesses INTEGER NOT NULL DEFAULT 0,
                    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                    accepted_at TIMESTAMPTZ,
                    expires_at TIMESTAMPTZ,
                    finished_at TIMESTAMPTZ,
                    winner_id BIGINT
                )
            """)

            cur.execute("""
                CREATE INDEX IF NOT EXISTS beta_challenges_players_idx
                ON beta_challenges (owner_id, friend_id, status, created_at DESC)
            """)

            cur.execute("""
                CREATE TABLE IF NOT EXISTS beta_daily_claims (
                    telegram_id BIGINT NOT NULL REFERENCES beta_profiles(telegram_id),
                    claim_date DATE NOT NULL DEFAULT CURRENT_DATE,
                    PRIMARY KEY (telegram_id, claim_date)
                )
            """)


def is_owner(user_id):
    return bool(OWNER_TELEGRAM_ID) and str(user_id) == OWNER_TELEGRAM_ID


def validate_init_data(init_data):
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
        f"{key}={value}" for key, value in sorted(values.items())
    )

    secret_key = hmac.new(
        b"WebAppData", BOT_TOKEN.encode(), hashlib.sha256
    ).digest()

    calculated = hmac.new(
        secret_key, data_check_string.encode(), hashlib.sha256
    ).hexdigest()

    if not hmac.compare_digest(calculated, received_hash):
        return None

    try:
        return json.loads(values["user"])
    except (KeyError, json.JSONDecodeError):
        return None


def user_display(user):
    name = " ".join(
        part for part in [
            user.get("first_name", ""),
            user.get("last_name", "")
        ] if part
    ).strip()

    return name or "Player"


def upsert_profile(cur, user):
    cur.execute("""
        INSERT INTO beta_profiles
            (telegram_id, username, display_name)
        VALUES (%s, %s, %s)
        ON CONFLICT (telegram_id) DO UPDATE SET
            username = EXCLUDED.username,
            display_name = EXCLUDED.display_name
        RETURNING telegram_id, username, display_name, points, xp
    """, (
        user["id"],
        user.get("username"),
        user_display(user)
    ))

    return dict(cur.fetchone())


def authorized_user():
    user = validate_init_data(
        request.headers.get("X-Telegram-Init-Data", "")
    )

    if not user:
        return None, None

    uid = int(user["id"])

    if is_owner(uid):
        return user, "owner"

    with db() as conn:
        with conn.cursor() as cur:
            cur.execute("""
                SELECT status
                FROM beta_access
                WHERE telegram_id = %s
            """, (uid,))
            row = cur.fetchone()

    if row and row["status"] == "approved":
        return user, "player"

    return None, None


def require_player():
    user, role = authorized_user()
    return (user, role) if user else (None, None)


def require_owner():
    user, role = authorized_user()
    return (user, role) if user and role == "owner" else (None, None)


def error(message, status=400):
    return jsonify({"ok": False, "error": message}), status


def profile_stats(uid):
    with db() as conn:
        with conn.cursor() as cur:
            cur.execute("""
                SELECT telegram_id, username, display_name, points, xp
                FROM beta_profiles
                WHERE telegram_id = %s
            """, (uid,))
            profile = cur.fetchone()

            if not profile:
                return None

            cur.execute("""
                SELECT
                    COUNT(*) AS total,
                    COUNT(*) FILTER (WHERE status = 'won') AS wins,
                    COUNT(*) FILTER (WHERE status = 'lost') AS losses
                FROM beta_games
                WHERE telegram_id = %s
            """, (uid,))
            stats = dict(cur.fetchone())

            cur.execute("""
                SELECT id, status, points_awarded, xp_awarded, created_at
                FROM beta_games
                WHERE telegram_id = %s
                ORDER BY id DESC
                LIMIT 8
            """, (uid,))
            history = [dict(row) for row in cur.fetchall()]

    total = int(stats["total"] or 0)
    wins = int(stats["wins"] or 0)

    return {
        "profile": dict(profile),
        "level": int(profile["xp"]) // 500 + 1,
        "stats": {
            "total": total,
            "wins": wins,
            "losses": int(stats["losses"] or 0),
            "win_rate": round(wins * 100 / total) if total else 0
        },
        "history": history
    }


@server.get("/")
def index():
    return send_from_directory("webapp", "index.html")


@server.get("/health")
def health():
    return jsonify({"status": "GUESS ARENA BETA OK"})


@server.post("/api/join/request")
def join_request():
    user = validate_init_data(
        request.headers.get("X-Telegram-Init-Data", "")
    )

    if not user:
        return error("افتح التطبيق من داخل تيليجرام", 403)

    uid = int(user["id"])

    if is_owner(uid):
        return jsonify({"ok": True, "status": "approved"})

    with db() as conn:
        with conn.cursor() as cur:
            cur.execute("""
                INSERT INTO beta_access
                    (telegram_id, username, display_name, status)
                VALUES (%s, %s, %s, 'pending')
                ON CONFLICT (telegram_id) DO UPDATE SET
                    username = EXCLUDED.username,
                    display_name = EXCLUDED.display_name
                RETURNING status
            """, (
                uid,
                user.get("username"),
                user_display(user)
            ))
            row = cur.fetchone()

    return jsonify({
        "ok": True,
        "status": row["status"],
        "message": (
            "تم إرسال طلب الدخول. انتظر موافقة صاحب النسخة."
            if row["status"] == "pending"
            else "حسابك معتمد."
        )
    })


@server.post("/api/session")
def session():
    user = validate_init_data(
        request.headers.get("X-Telegram-Init-Data", "")
    )

    if not user:
        return error("تعذر التحقق من حساب تيليجرام", 403)

    uid = int(user["id"])

    if not is_owner(uid):
        with db() as conn:
            with conn.cursor() as cur:
                cur.execute("""
                    SELECT status FROM beta_access
                    WHERE telegram_id = %s
                """, (uid,))
                access = cur.fetchone()

        if not access or access["status"] != "approved":
            return jsonify({
                "ok": False,
                "error": "حسابك ينتظر موافقة صاحب النسخة",
                "pending": True
            }), 403

    with db() as conn:
        with conn.cursor() as cur:
            profile = upsert_profile(cur, user)

    return jsonify({
        "ok": True,
        "role": "owner" if is_owner(uid) else "player",
        "profile": profile,
        "challenge_only": False
    })


@server.post("/api/admin/requests")
def admin_requests():
    user, role = require_owner()

    if not user:
        return error("هذه الميزة لصاحب النسخة فقط", 403)

    with db() as conn:
        with conn.cursor() as cur:
            cur.execute("""
                SELECT telegram_id, username, display_name, requested_at
                FROM beta_access
                WHERE status = 'pending'
                ORDER BY requested_at ASC
            """)
            rows = [dict(row) for row in cur.fetchall()]

    return jsonify({"ok": True, "requests": rows})


@server.post("/api/admin/review")
def admin_review():
    user, role = require_owner()

    if not user:
        return error("هذه الميزة لصاحب النسخة فقط", 403)

    payload = request.get_json(silent=True) or {}

    try:
        target_id = int(payload.get("telegram_id"))
    except (TypeError, ValueError):
        return error("رقم الحساب غير صحيح")

    action = payload.get("action")

    if action not in ("approve", "reject"):
        return error("الإجراء غير صحيح")

    status = "approved" if action == "approve" else "rejected"

    with db() as conn:
        with conn.cursor() as cur:
            cur.execute("""
                UPDATE beta_access
                SET status = %s,
                    approved_at = CASE
                        WHEN %s = 'approved' THEN NOW()
                        ELSE NULL
                    END
                WHERE telegram_id = %s
                RETURNING telegram_id
            """, (status, status, target_id))

            if not cur.fetchone():
                return error("طلب اللاعب غير موجود", 404)

    return jsonify({
        "ok": True,
        "message": "تم تحديث حالة اللاعب"
    })


@server.post("/api/profile")
def get_profile():
    user, role = require_player()

    if not user:
        return error("الحساب غير مصرح له", 403)

    data = profile_stats(user["id"])

    if not data:
        return error("الملف الشخصي غير موجود", 404)

    return jsonify(data)


@server.post("/api/game/start")
def game_start():
    user, role = require_player()

    if not user:
        return error("الحساب غير مصرح له", 403)

    with db() as conn:
        with conn.cursor() as cur:
            cur.execute("""
                SELECT id, attempts
                FROM beta_games
                WHERE telegram_id = %s AND status = 'active'
                ORDER BY id DESC
                LIMIT 1
            """, (user["id"],))

            active = cur.fetchone()

            if active:
                return jsonify({
                    "game_id": active["id"],
                    "attempts": active["attempts"],
                    "remaining": 6 - active["attempts"],
                    "resumed": True
                })

            cur.execute("""
                INSERT INTO beta_games (telegram_id, secret_number)
                VALUES (%s, %s)
                RETURNING id
            """, (user["id"], secrets.randbelow(100) + 1))

            game_id = cur.fetchone()["id"]

    return jsonify({
        "game_id": game_id,
        "attempts": 0,
        "remaining": 6,
        "resumed": False
    })


@server.post("/api/game/guess")
def game_guess():
    user, role = require_player()

    if not user:
        return error("الحساب غير مصرح له", 403)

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
                SELECT id, secret_number, attempts
                FROM beta_games
                WHERE telegram_id = %s AND status = 'active'
                ORDER BY id DESC
                LIMIT 1
                FOR UPDATE
            """, (user["id"],))

            game = cur.fetchone()

            if not game:
                return error("ما عندك جولة نشطة. ابدأ جولة جديدة.", 409)

            attempt = game["attempts"] + 1
            secret = game["secret_number"]

            won = guess == secret
            lost = not won and attempt >= 6
            status = "won" if won else ("lost" if lost else "active")

            points = POINTS_BY_ATTEMPT[attempt - 1] if won else 0
            xp = XP_BY_ATTEMPT[attempt - 1] if won else (5 if lost else 0)

            cur.execute("""
                UPDATE beta_games
                SET attempts = %s,
                    status = %s,
                    points_awarded = %s,
                    xp_awarded = %s,
                    finished_at = CASE
                        WHEN %s THEN NOW()
                        ELSE finished_at
                    END
                WHERE id = %s
            """, (attempt, status, points, xp, won or lost, game["id"]))

            if won or lost:
                cur.execute("""
                    UPDATE beta_profiles
                    SET points = points + %s,
                        xp = xp + %s
                    WHERE telegram_id = %s
                    RETURNING points, xp
                """, (points, xp, user["id"]))
            else:
                cur.execute("""
                    SELECT points, xp
                    FROM beta_profiles
                    WHERE telegram_id = %s
                """, (user["id"],))

            profile = dict(cur.fetchone())

    if won:
        message = "ممتاز! خمنت الرقم الصحيح 🎉"
    elif lost:
        message = f"انتهت المحاولات! الرقم كان {secret}."
    else:
        message = (
            "الرقم السري أكبر من تخمينك ⬆️"
            if guess < secret
            else "الرقم السري أصغر من تخمينك ⬇️"
        )

    return jsonify({
        "message": message,
        "attempts": attempt,
        "remaining": 6 - attempt,
        "status": status,
        "won": won,
        "lost": lost,
        "points_earned": points,
        "xp_earned": xp,
        "profile": profile
    })


@server.post("/api/daily")
def daily_reward():
    user, role = require_player()

    if not user:
        return error("الحساب غير مصرح له", 403)

    with db() as conn:
        with conn.cursor() as cur:
            cur.execute("""
                INSERT INTO beta_daily_claims (telegram_id)
                VALUES (%s)
                ON CONFLICT DO NOTHING
                RETURNING telegram_id
            """, (user["id"],))

            claimed = cur.fetchone()

            if not claimed:
                cur.execute("""
                    SELECT points, xp FROM beta_profiles
                    WHERE telegram_id = %s
                """, (user["id"],))
                profile = dict(cur.fetchone())

                return jsonify({
                    "claimed": False,
                    "message": "استلمت مكافأتك اليوم بالفعل",
                    "profile": profile
                })

            cur.execute("""
                UPDATE beta_profiles
                SET points = points + 5,
                    xp = xp + 20
                WHERE telegram_id = %s
                RETURNING points, xp
            """, (user["id"],))

            profile = dict(cur.fetchone())

    return jsonify({
        "claimed": True,
        "message": "حصلت على 5 نقاط و20 خبرة 🎁",
        "profile": profile
    })


@server.post("/api/leaderboard")
def leaderboard():
    user, role = require_player()

    if not user:
        return error("الحساب غير مصرح له", 403)

    with db() as conn:
        with conn.cursor() as cur:
            cur.execute("""
                SELECT display_name, username, points, xp
                FROM beta_profiles
                ORDER BY points DESC, xp DESC
                LIMIT 20
            """)
            rows = [dict(row) for row in cur.fetchall()]

    return jsonify({"players": rows})


def challenge_for_user(cur, cid, uid):
    cur.execute("""
        SELECT *
        FROM beta_challenges
        WHERE id = %s AND (owner_id = %s OR friend_id = %s)
        FOR UPDATE
    """, (cid, uid, uid))

    return cur.fetchone()


def challenge_payload(challenge):
    return {
        "id": challenge["id"],
        "status": challenge["status"],
        "turn": challenge["current_turn"],
        "current_turn_id": challenge["current_turn"],
        "turn_user_id": challenge["current_turn"],
        "owner_id": challenge["owner_id"],
        "friend_id": challenge["friend_id"],
        "guesses": challenge["guesses"],
        "owner_guesses": challenge["owner_guesses"],
        "friend_guesses": challenge["friend_guesses"],
        "expires_at": (
            challenge["expires_at"].isoformat()
            if challenge["expires_at"] else None
        ),
        "winner_id": challenge["winner_id"]
    }


@server.post("/api/challenge/create")
def challenge_create():
    user, role = require_player()

    if not user:
        return error("الحساب غير مصرح له", 403)

    payload = request.get_json(silent=True) or {}
    username = str(payload.get("username", "")).strip().lstrip("@")

    if not username:
        return error("اكتب اسم مستخدم صديقك")

    with db() as conn:
        with conn.cursor() as cur:
            cur.execute("""
                SELECT p.telegram_id, p.username, p.display_name
                FROM beta_profiles p
                JOIN beta_access a ON a.telegram_id = p.telegram_id
                WHERE LOWER(p.username) = LOWER(%s)
                  AND a.status = 'approved'
                LIMIT 1
            """, (username,))

            friend = cur.fetchone()

            if not friend:
                return error(
                    "لم نجد هذا اللاعب المعتمد. يجب أن يفتح البوت ويطلب الانضمام أولًا.",
                    404
                )

            friend_id = int(friend["telegram_id"])

            if friend_id == int(user["id"]):
                return error("لا يمكنك تحدي حسابك نفسه")

            cur.execute("""
                SELECT id
                FROM beta_challenges
                WHERE status IN ('pending', 'active')
                  AND (
                    (owner_id = %s AND friend_id = %s)
                    OR
                    (owner_id = %s AND friend_id = %s)
                  )
                ORDER BY id DESC
                LIMIT 1
            """, (user["id"], friend_id, friend_id, user["id"]))

            if cur.fetchone():
                return error("يوجد تحدٍ مفتوح بينكما بالفعل", 409)

            cur.execute("""
                INSERT INTO beta_challenges
                    (owner_id, friend_id, secret_number)
                VALUES (%s, %s, %s)
                RETURNING id
            """, (
                user["id"],
                friend_id,
                secrets.randbelow(100) + 1
            ))

            challenge_id = cur.fetchone()["id"]

    return jsonify({
        "created": True,
        "challenge_id": challenge_id,
        "message": "تم إرسال التحدي. ينتظر قبول صديقك."
    })


@server.post("/api/challenge/accept")
def challenge_accept():
    user, role = require_player()

    if not user:
        return error("الحساب غير مصرح له", 403)

    payload = request.get_json(silent=True) or {}

    try:
        cid = int(payload.get("challenge_id"))
    except (TypeError, ValueError):
        return error("رقم التحدي غير صحيح")

    with db() as conn:
        with conn.cursor() as cur:
            challenge = challenge_for_user(cur, cid, user["id"])

            if not challenge or int(challenge["friend_id"]) != int(user["id"]):
                return error("هذا التحدي غير مخصص لك", 403)

            if challenge["status"] != "pending":
                return error("هذا التحدي لم يعد بانتظار القبول", 409)

            cur.execute("""
                UPDATE beta_challenges
                SET status = 'active',
                    current_turn = owner_id,
                    accepted_at = NOW(),
                    expires_at = NOW() + INTERVAL '120 seconds'
                WHERE id = %s
                RETURNING *
            """, (cid,))

            challenge = cur.fetchone()

    return jsonify({
        "ok": True,
        "challenge": challenge_payload(challenge)
    })


@server.post("/api/challenge/decline")
def challenge_decline():
    user, role = require_player()

    if not user:
        return error("الحساب غير مصرح له", 403)

    payload = request.get_json(silent=True) or {}

    try:
        cid = int(payload.get("challenge_id"))
    except (TypeError, ValueError):
        return error("رقم التحدي غير صحيح")

    with db() as conn:
        with conn.cursor() as cur:
            challenge = challenge_for_user(cur, cid, user["id"])

            if not challenge or int(challenge["friend_id"]) != int(user["id"]):
                return error("هذا التحدي غير مخصص لك", 403)

            if challenge["status"] != "pending":
                return error("لا يمكن رفض هذا التحدي الآن", 409)

            cur.execute("""
                UPDATE beta_challenges
                SET status = 'declined', finished_at = NOW()
                WHERE id = %s
            """, (cid,))

    return jsonify({"ok": True, "message": "تم رفض التحدي"})


@server.post("/api/challenge/state")
def challenge_state():
    user, role = require_player()

    if not user:
        return error("الحساب غير مصرح له", 403)

    payload = request.get_json(silent=True) or {}

    try:
        cid = int(payload.get("challenge_id"))
    except (TypeError, ValueError):
        cid = None

    with db() as conn:
        with conn.cursor() as cur:
            if cid:
                challenge = challenge_for_user(cur, cid, user["id"])
            else:
                cur.execute("""
                    SELECT *
                    FROM beta_challenges
                    WHERE owner_id = %s OR friend_id = %s
                    ORDER BY id DESC
                    LIMIT 1
                """, (user["id"], user["id"]))
                challenge = cur.fetchone()

            if not challenge:
                return jsonify({"challenge": None})

            if challenge["status"] == "active":
                cur.execute("""
                    UPDATE beta_challenges
                    SET status = 'expired', finished_at = NOW()
                    WHERE id = %s
                      AND status = 'active'
                      AND expires_at < NOW()
                    RETURNING id
                """, (challenge["id"],))

                if cur.fetchone():
                    challenge = dict(challenge)
                    challenge["status"] = "expired"

            output = challenge_payload(challenge)

            output["pending_for_me"] = (
                challenge["status"] == "pending"
                and int(challenge["friend_id"]) == int(user["id"])
            )

            output["my_turn"] = (
                challenge["status"] == "active"
                and int(challenge["current_turn"] or 0) == int(user["id"])
            )

    return jsonify({"challenge": output})


@server.post("/api/challenge/guess")
def challenge_guess():
    user, role = require_player()

    if not user:
        return error("الحساب غير مصرح له", 403)

    payload = request.get_json(silent=True) or {}

    try:
        cid = int(payload.get("challenge_id"))
        guess = int(payload.get("guess"))
    except (TypeError, ValueError):
        return error("أدخل رقمًا صحيحًا")

    if not 1 <= guess <= 100:
        return error("الرقم لازم يكون بين 1 و100")

    with db() as conn:
        with conn.cursor() as cur:
            challenge = challenge_for_user(cur, cid, user["id"])

            if not challenge or challenge["status"] != "active":
                return error("التحدي غير نشط", 409)

            cur.execute("SELECT NOW() AS now")
            now = cur.fetchone()["now"]

            if challenge["expires_at"] and challenge["expires_at"] <= now:
                cur.execute("""
                    UPDATE beta_challenges
                    SET status = 'expired', finished_at = NOW()
                    WHERE id = %s
                """, (cid,))
                return error("انتهى وقت التحدي", 409)

            if int(challenge["current_turn"] or 0) != int(user["id"]):
                return error("انتظر دورك", 409)

            attempt = int(challenge["guesses"]) + 1
            secret = int(challenge["secret_number"])

            won = guess == secret
            finished = won or attempt >= 6

            if won:
                winner = int(user["id"])
                status = "won"

                cur.execute("""
                    UPDATE beta_profiles
                    SET points = points + 13,
                        xp = xp + 100
                    WHERE telegram_id = %s
                """, (winner,))
            elif finished:
                winner = None
                status = "draw"
            else:
                winner = None
                status = "active"

            next_turn = None

            if not finished:
                next_turn = (
                    challenge["friend_id"]
                    if int(user["id"]) == int(challenge["owner_id"])
                    else challenge["owner_id"]
                )

            if int(user["id"]) == int(challenge["owner_id"]):
                cur.execute("""
                    UPDATE beta_challenges
                    SET guesses = %s,
                        owner_guesses = owner_guesses + 1,
                        current_turn = %s,
                        status = %s,
                        winner_id = %s,
                        finished_at = CASE
                            WHEN %s THEN NOW()
                            ELSE finished_at
                        END
                    WHERE id = %s
                    RETURNING *
                """, (
                    attempt, next_turn, status, winner, finished, cid
                ))
            else:
                cur.execute("""
                    UPDATE beta_challenges
                    SET guesses = %s,
                        friend_guesses = friend_guesses + 1,
                        current_turn = %s,
                        status = %s,
                        winner_id = %s,
                        finished_at = CASE
                            WHEN %s THEN NOW()
                            ELSE finished_at
                        END
                    WHERE id = %s
                    RETURNING *
                """, (
                    attempt, next_turn, status, winner, finished, cid
                ))

            updated = cur.fetchone()

    if won:
        message = "صحيح! فزت بالتحدي 🏆 +13 نقطة و100 XP"
    elif finished:
        message = f"انتهت المحاولات بالتعادل. الرقم كان {secret}"
    else:
        message = (
            "الرقم أكبر ⬆️"
            if guess < secret
            else "الرقم أصغر ⬇️"
        )

    return jsonify({
        "message": message,
        "challenge": challenge_payload(updated),
        "won": won,
        "finished": finished
    })


async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not update.effective_user or not update.message:
        return

    tg_user = update.effective_user
    uid = tg_user.id

    if not OWNER_TELEGRAM_ID:
        await update.message.reply_text(
            "GUESS ARENA BETA يعمل.\n"
            f"رقم حسابك: {uid}\n"
            "ضع رقم المالك في OWNER_TELEGRAM_ID داخل Render."
        )
        return

    if is_owner(uid):
        keyboard = [[
            InlineKeyboardButton(
                "🎮 دخول GUESS ARENA BETA",
                web_app=WebAppInfo(url=WEBAPP_URL)
            )
        ]]

        await update.message.reply_text(
            "أهلًا بك! النسخة التجريبية جاهزة.",
            reply_markup=InlineKeyboardMarkup(keyboard)
        )
        return

    with db() as conn:
        with conn.cursor() as cur:
            cur.execute("""
                INSERT INTO beta_access
                    (telegram_id, username, display_name, status)
                VALUES (%s, %s, %s, 'pending')
                ON CONFLICT (telegram_id) DO UPDATE SET
                    username = EXCLUDED.username,
                    display_name = EXCLUDED.display_name
                RETURNING status
            """, (uid, tg_user.username, user_display({
                "first_name": tg_user.first_name,
                "last_name": tg_user.last_name
            })))

            status = cur.fetchone()["status"]

            if status == "approved":
                cur.execute("""
                    INSERT INTO beta_profiles
                        (telegram_id, username, display_name)
                    VALUES (%s, %s, %s)
                    ON CONFLICT (telegram_id) DO UPDATE SET
                        username = EXCLUDED.username,
                        display_name = EXCLUDED.display_name
                """, (
                    uid,
                    tg_user.username,
                    user_display({
                        "first_name": tg_user.first_name,
                        "last_name": tg_user.last_name
                    })
                ))

    if status == "approved":
        keyboard = [[
            InlineKeyboardButton(
                "🎮 دخول GUESS ARENA BETA",
                web_app=WebAppInfo(url=WEBAPP_URL)
            )
        ]]

        await update.message.reply_text(
            "تمت الموافقة على حسابك! ادخل إلى الساحة.",
            reply_markup=InlineKeyboardMarkup(keyboard)
        )
    elif status == "rejected":
        await update.message.reply_text(
            "طلب دخولك مرفوض حاليًا."
        )
    else:
        await update.message.reply_text(
            "تم إرسال طلب الانضمام إلى صاحب النسخة. انتظر الموافقة."
        )


async def approve(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not update.effective_user or not update.message:
        return

    if not is_owner(update.effective_user.id):
        await update.message.reply_text("هذا الأمر لصاحب النسخة فقط.")
        return

    if not context.args or not context.args[0].isdigit():
        await update.message.reply_text(
            "الاستخدام: /approve رقم_حساب_اللاعب"
        )
        return

    target_id = int(context.args[0])

    if target_id == int(OWNER_TELEGRAM_ID):
        await update.message.reply_text("هذا حسابك أنت.")
        return

    with db() as conn:
        with conn.cursor() as cur:
            cur.execute("""
                SELECT telegram_id, username, display_name
                FROM beta_access
                WHERE telegram_id = %s
            """, (target_id,))

            requested = cur.fetchone()

            if not requested:
                await update.message.reply_text(
                    "لم أجد طلبًا لهذا الحساب. يجب أن يرسل /start للبوت أولًا."
                )
                return

            cur.execute("""
                UPDATE beta_access
                SET status = 'approved', approved_at = NOW()
                WHERE telegram_id = %s
            """, (target_id,))

            cur.execute("""
                INSERT INTO beta_profiles
                    (telegram_id, username, display_name)
                VALUES (%s, %s, %s)
                ON CONFLICT (telegram_id) DO UPDATE SET
                    username = EXCLUDED.username,
                    display_name = EXCLUDED.display_name
            """, (
                target_id,
                requested["username"],
                requested["display_name"]
            ))

    await update.message.reply_text(
        f"تم اعتماد اللاعب {target_id}. يستطيع الآن دخول النسخة."
    )


async def reject(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not update.effective_user or not update.message:
        return

    if not is_owner(update.effective_user.id):
        await update.message.reply_text("هذا الأمر لصاحب النسخة فقط.")
        return

    if not context.args or not context.args[0].isdigit():
        await update.message.reply_text(
            "الاستخدام: /reject رقم_حساب_اللاعب"
        )
        return

    target_id = int(context.args[0])

    with db() as conn:
        with conn.cursor() as cur:
            cur.execute("""
                UPDATE beta_access
                SET status = 'rejected', approved_at = NULL
                WHERE telegram_id = %s
                RETURNING telegram_id
            """, (target_id,))

            if not cur.fetchone():
                await update.message.reply_text("اللاعب غير موجود.")
                return

    await update.message.reply_text("تم رفض طلب اللاعب.")


async def requests_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not update.effective_user or not update.message:
        return

    if not is_owner(update.effective_user.id):
        await update.message.reply_text("هذا الأمر لصاحب النسخة فقط.")
        return

    with db() as conn:
        with conn.cursor() as cur:
            cur.execute("""
                SELECT telegram_id, username, display_name
                FROM beta_access
                WHERE status = 'pending'
                ORDER BY requested_at ASC
                LIMIT 30
            """)
            rows = cur.fetchall()

    if not rows:
        await update.message.reply_text("لا توجد طلبات انضمام معلقة.")
        return

    lines = ["طلبات الانضمام:\n"]

    for row in rows:
        username = (
            "@" + row["username"]
            if row["username"]
            else "بدون username"
        )

        lines.append(
            f"{row['display_name']} — {username}\n"
            f"ID: {row['telegram_id']}\n"
            f"للموافقة: /approve {row['telegram_id']}\n"
            f"للرفض: /reject {row['telegram_id']}\n"
        )

    await update.message.reply_text("\n".join(lines))


def run_web_server():
    port = int(os.environ.get("PORT", "10000"))
    server.run(
        host="0.0.0.0",
        port=port,
        use_reloader=False
    )


def main():
    init_db()

    threading.Thread(
        target=run_web_server,
        daemon=True
    ).start()

    bot_app = Application.builder().token(BOT_TOKEN).build()

    bot_app.add_handler(CommandHandler("start", start))
    bot_app.add_handler(CommandHandler("approve", approve))
    bot_app.add_handler(CommandHandler("reject", reject))
    bot_app.add_handler(CommandHandler("requests", requests_command))

    log.info("Starting GUESS ARENA BETA")
    bot_app.run_polling(drop_pending_updates=True)


if __name__ == "__main__":
    main()
