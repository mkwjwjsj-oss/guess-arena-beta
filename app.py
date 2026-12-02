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
    # Additive-only migrations. Existing beta profiles, games and scores are preserved.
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


def authorized_user():
    user = validate_init_data(request.headers.get("X-Telegram-Init-Data", ""))
    if not user:
        return None, None
    uid = str(user.get("id", ""))
    if is_owner(uid):
        return user, "owner"
    with db() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT telegram_id FROM beta_friend_access WHERE slot=1")
            row = cur.fetchone()
    if row and int(row["telegram_id"]) == int(user.get("id", 0)):
        return user, "friend"
    return None, None


def require_owner():
    user, role = authorized_user()
    return (user, role) if user and role == "owner" else (None, None)


def error(message, status=400):
    return jsonify({"error": message}), status


def user_display(user):
    return " ".join(p for p in [user.get("first_name", ""), user.get("last_name", "")] if p).strip() or "Player"


def upsert_profile(cur, user):
    name = user_display(user)
    cur.execute("""
        INSERT INTO beta_profiles (telegram_id, username, display_name)
        VALUES (%s, %s, %s)
        ON CONFLICT (telegram_id) DO UPDATE SET
            username=EXCLUDED.username, display_name=EXCLUDED.display_name
        RETURNING telegram_id, username, display_name, points, xp
    """, (user["id"], user.get("username"), name))
    return dict(cur.fetchone())


def profile_stats(uid):
    with db() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT telegram_id, username, display_name, points, xp FROM beta_profiles WHERE telegram_id=%s", (uid,))
            p = cur.fetchone()
            cur.execute("""
                SELECT COUNT(*) AS total,
                       COUNT(*) FILTER (WHERE status='won') AS wins,
                       COUNT(*) FILTER (WHERE status='lost') AS losses
                FROM beta_games WHERE telegram_id=%s
            """, (uid,))
            stats = dict(cur.fetchone())
            cur.execute("""
                SELECT id, status, points_awarded, xp_awarded, created_at
                FROM beta_games WHERE telegram_id=%s
                ORDER BY id DESC LIMIT 8
            """, (uid,))
            history = [dict(x) for x in cur.fetchall()]
    if not p:
        return None
    total = int(stats["total"] or 0)
    wins = int(stats["wins"] or 0)
    return {
        "profile": dict(p),
        "level": int(p["xp"]) // 500 + 1,
        "stats": {"total": total, "wins": wins, "losses": int(stats["losses"] or 0),
                  "win_rate": round(wins * 100 / total) if total else 0},
        "history": history
    }


@server.get("/")
def index():
    return send_from_directory("webapp", "index.html")


@server.get("/health")
def health():
    return jsonify({"status": "GUESS ARENA BETA OK"})


@server.post("/api/session")
def session():
    user, role = authorized_user()
    if not user:
        return error("هذا الحساب غير مصرح له بالدخول", 403)
    with db() as conn:
        with conn.cursor() as cur:
            profile = upsert_profile(cur, user)
    if role == "friend":
        return jsonify({"role": role, "profile": profile, "challenge_only": True})
    return jsonify({"role": role, "profile": profile, "challenge_only": False})


@server.post("/api/profile")
def get_profile():
    user, role = authorized_user()
    if not user:
        return error("انتهت الجلسة أو الحساب غير مصرح له", 403)
    if role != "owner":
        return error("هذه الصفحة لصاحب النسخة فقط", 403)
    data = profile_stats(user["id"])
    return jsonify(data)


@server.post("/api/game/start")
def game_start():
    user, role = require_owner()
    if not user:
        return error("هذه الميزة لصاحب النسخة فقط", 403)
    with db() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT id, attempts FROM beta_games WHERE telegram_id=%s AND status='active' ORDER BY id DESC LIMIT 1", (user["id"],))
            active = cur.fetchone()
            if active:
                return jsonify({"game_id": active["id"], "attempts": active["attempts"],
                                "remaining": 6-active["attempts"], "resumed": True})
            cur.execute("INSERT INTO beta_games (telegram_id, secret_number) VALUES (%s, %s) RETURNING id",
                        (user["id"], secrets.randbelow(100)+1))
            game_id = cur.fetchone()["id"]
    return jsonify({"game_id": game_id, "attempts": 0, "remaining": 6, "resumed": False})


@server.post("/api/game/guess")
def game_guess():
    user, role = require_owner()
    if not user:
        return error("هذه الميزة لصاحب النسخة فقط", 403)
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
                SELECT id, secret_number, attempts FROM beta_games
                WHERE telegram_id=%s AND status='active'
                ORDER BY id DESC LIMIT 1 FOR UPDATE
            """, (user["id"],))
            game = cur.fetchone()
            if not game:
                return error("ما عندك جولة نشطة. ابدأ جولة جديدة.", 409)
            attempt = game["attempts"] + 1
            secret = game["secret_number"]
            won = guess == secret
            lost = not won and attempt >= 6
            status = "won" if won else ("lost" if lost else "active")
            points = POINTS_BY_ATTEMPT[attempt-1] if won else 0
            xp = XP_BY_ATTEMPT[attempt-1] if won else (5 if lost else 0)
            cur.execute("""
                UPDATE beta_games SET attempts=%s, status=%s, points_awarded=%s,
                xp_awarded=%s, finished_at=CASE WHEN %s THEN NOW() ELSE finished_at END
                WHERE id=%s
            """, (attempt, status, points, xp, won or lost, game["id"]))
            if won or lost:
                cur.execute("UPDATE beta_profiles SET points=points+%s, xp=xp+%s WHERE telegram_id=%s RETURNING points,xp",
                            (points, xp, user["id"]))
            else:
                cur.execute("SELECT points,xp FROM beta_profiles WHERE telegram_id=%s", (user["id"],))
            p = dict(cur.fetchone())
    if won:
        message = "ممتاز! خمنت الرقم الصحيح 🎉"
    elif lost:
        message = f"انتهت المحاولات! الرقم كان {secret}."
    else:
        message = "الرقم السري أكبر من تخمينك ⬆️" if guess < secret else "الرقم السري أصغر من تخمينك ⬇️"
    return jsonify({"message": message, "attempts": attempt, "remaining": 6-attempt,
                    "status": status, "won": won, "lost": lost, "points_earned": points,
                    "xp_earned": xp, "points": p["points"], "xp": p["xp"]})


@server.post("/api/daily")
def daily_reward():
    user, role = require_owner()
    if not user:
        return error("المكافأة اليومية لصاحب النسخة فقط", 403)
    with db() as conn:
        with conn.cursor() as cur:
            cur.execute("""
                INSERT INTO beta_daily_claims (telegram_id) VALUES (%s)
                ON CONFLICT DO NOTHING RETURNING telegram_id
            """, (user["id"],))
            claimed = cur.fetchone()
            if not claimed:
                cur.execute("SELECT points,xp FROM beta_profiles WHERE telegram_id=%s", (user["id"],))
                p = dict(cur.fetchone())
                return jsonify({"claimed": False, "message": "استلمت مكافأتك اليوم بالفعل", **p})
            cur.execute("UPDATE beta_profiles SET points=points+5,xp=xp+20 WHERE telegram_id=%s RETURNING points,xp", (user["id"],))
            p = dict(cur.fetchone())
    return jsonify({"claimed": True, "message": "حصلت على 5 نقاط و20 خبرة 🎁", **p})


@server.post("/api/leaderboard")
def leaderboard():
    user, role = require_owner()
    if not user:
        return error("هذه الصفحة لصاحب النسخة فقط", 403)
    with db() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT display_name,points,xp FROM beta_profiles ORDER BY points DESC,xp DESC LIMIT 20")
            rows = [dict(r) for r in cur.fetchall()]
    return jsonify({"players": rows})


def challenge_for_user(cur, cid, uid):
    cur.execute("""
        SELECT * FROM beta_challenges
        WHERE id=%s AND (owner_id=%s OR friend_id=%s) FOR UPDATE
    """, (cid, uid, uid))
    return cur.fetchone()


def challenge_payload(ch):
    return {
        "id": ch["id"], "status": ch["status"], "turn": ch["current_turn"],
        "owner_id": ch["owner_id"], "friend_id": ch["friend_id"],
        "guesses": ch["guesses"], "owner_guesses": ch["owner_guesses"],
        "friend_guesses": ch["friend_guesses"],
        "expires_at": ch["expires_at"].isoformat() if ch["expires_at"] else None,
        "winner_id": ch["winner_id"]
    }


@server.post("/api/challenge/create")
def challenge_create():
    user, role = require_owner()
    if not user:
        return error("إنشاء التحدي متاح لصاحب النسخة فقط", 403)
    with db() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT telegram_id FROM beta_friend_access WHERE slot=1")
            friend = cur.fetchone()
            if not friend:
                return error("لم تتم الموافقة على صديق بعد. استخدم /approvefriend في البوت.", 409)
            friend_id = int(friend["telegram_id"])
            if friend_id == int(user["id"]):
                return error("لا يمكن تحدي حسابك نفسه")
            cur.execute("""
                SELECT id FROM beta_challenges
                WHERE status IN ('pending','active')
                  AND ((owner_id=%s AND friend_id=%s) OR (owner_id=%s AND friend_id=%s))
                ORDER BY id DESC LIMIT 1
            """, (user["id"], friend_id, friend_id, user["id"]))
            existing = cur.fetchone()
            if existing:
                return error("لديك تحدٍ مفتوح بالفعل", 409)
            cur.execute("""
                INSERT INTO beta_challenges (owner_id,friend_id,secret_number)
                VALUES (%s,%s,%s) RETURNING id
            """, (user["id"], friend_id, secrets.randbelow(100)+1))
            cid = cur.fetchone()["id"]
    return jsonify({"created": True, "challenge_id": cid, "message": "تم إرسال التحدي. ينتظر قبول صديقك."})


@server.post("/api/challenge/accept")
def challenge_accept():
    user, role = authorized_user()
    if not user:
        return error("الحساب غير مصرح له", 403)
    payload = request.get_json(silent=True) or {}
    try:
        cid = int(payload.get("challenge_id"))
    except (TypeError, ValueError):
        return error("رقم التحدي غير صحيح")
    with db() as conn:
        with conn.cursor() as cur:
            ch = challenge_for_user(cur, cid, user["id"])
            if not ch or int(ch["friend_id"]) != int(user["id"]):
                return error("هذا التحدي غير مخصص لك", 403)
            if ch["status"] != "pending":
                return error("هذا التحدي لم يعد بانتظار القبول", 409)
            cur.execute("""
                UPDATE beta_challenges SET status='active', current_turn=owner_id,
                accepted_at=NOW(), expires_at=NOW() + INTERVAL '120 seconds'
                WHERE id=%s RETURNING *
            """, (cid,))
            ch = cur.fetchone()
    return jsonify({"challenge": challenge_payload(ch)})


@server.post("/api/challenge/state")
def challenge_state():
    user, role = authorized_user()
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
                ch = challenge_for_user(cur, cid, user["id"])
            else:
                cur.execute("""
                    SELECT * FROM beta_challenges
                    WHERE (owner_id=%s OR friend_id=%s)
                    ORDER BY id DESC LIMIT 1
                """, (user["id"], user["id"]))
                ch = cur.fetchone()
            if not ch:
                return jsonify({"challenge": None})
            if ch["status"] == "pending" and int(ch["friend_id"]) == int(user["id"]):
                pending = True
            else:
                pending = False
            if ch["status"] == "active":
                cur.execute("""
                    UPDATE beta_challenges SET status='expired', finished_at=NOW()
                    WHERE id=%s AND status='active' AND expires_at < NOW()
                    RETURNING id
                """, (ch["id"],))
                if cur.fetchone():
                    ch = dict(ch)
                    ch["status"] = "expired"
            payload_out = challenge_payload(ch)
            payload_out["pending_for_me"] = pending
            payload_out["my_turn"] = ch["status"] == "active" and int(ch["current_turn"] or 0) == int(user["id"])
    return jsonify({"challenge": payload_out})


@server.post("/api/challenge/guess")
def challenge_guess():
    user, role = authorized_user()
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
            ch = challenge_for_user(cur, cid, user["id"])
            if not ch or ch["status"] != "active":
                return error("التحدي غير نشط", 409)
            cur.execute("SELECT NOW() AS now")
            now = cur.fetchone()["now"]
            if ch["expires_at"] and ch["expires_at"] <= now:
                cur.execute("UPDATE beta_challenges SET status='expired',finished_at=NOW() WHERE id=%s", (cid,))
                return error("انتهى وقت التحدي", 409)
            if int(ch["current_turn"] or 0) != int(user["id"]):
                return error("انتظر دورك", 409)
            attempt = int(ch["guesses"]) + 1
            secret = int(ch["secret_number"])
            won = guess == secret
            finished = won or attempt >= 6
            if won:
                winner = int(user["id"])
                cur.execute("UPDATE beta_profiles SET points=points+13,xp=xp+100 WHERE telegram_id=%s", (winner,))
                status = "won"
            elif finished:
                winner = None
                status = "draw"
            else:
                winner = None
                status = "active"
            next_turn = None if finished else (ch["friend_id"] if int(user["id"]) == int(ch["owner_id"]) else ch["owner_id"])
            if int(user["id"]) == int(ch["owner_id"]):
                cur.execute("""
                    UPDATE beta_challenges SET guesses=%s,owner_guesses=owner_guesses+1,
                    current_turn=%s,status=%s,winner_id=%s,finished_at=CASE WHEN %s THEN NOW() ELSE finished_at END
                    WHERE id=%s RETURNING *
                """, (attempt,next_turn,status,winner,finished,cid))
            else:
                cur.execute("""
                    UPDATE beta_challenges SET guesses=%s,friend_guesses=friend_guesses+1,
                    current_turn=%s,status=%s,winner_id=%s,finished_at=CASE WHEN %s THEN NOW() ELSE finished_at END
                    WHERE id=%s RETURNING *
                """, (attempt,next_turn,status,winner,finished,cid))
            updated = cur.fetchone()
    hint = "صحيح! فزت بالتحدي 🏆 +13 نقطة" if won else ("انتهت المحاولات بالتعادل" if finished else ("الرقم أكبر ⬆️" if guess < secret else "الرقم أصغر ⬇️"))
    return jsonify({"message": hint, "challenge": challenge_payload(updated), "won": won, "finished": finished})


async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not update.effective_user or not update.message:
        return
    tg_user = update.effective_user
    uid = tg_user.id
    if not OWNER_TELEGRAM_ID:
        await update.message.reply_text(
            "تم تشغيل GUESS ARENA BETA.\n"
            f"رقم حسابك في تلجرام: {uid}\n\n"
            "ضع هذا الرقم في Render كمتغير OWNER_TELEGRAM_ID ثم أعد النشر."
        )
        return
    if is_owner(uid):
        keyboard = [[InlineKeyboardButton("🎮 دخول GUESS ARENA BETA", web_app=WebAppInfo(url=WEBAPP_URL))]]
        await update.message.reply_text(
            "أهلًا بك! النسخة التجريبية جاهزة.",
            reply_markup=InlineKeyboardMarkup(keyboard)
        )
        return
    with db() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT telegram_id FROM beta_friend_access WHERE slot=1")
            approved = cur.fetchone()
    if approved and int(approved["telegram_id"]) == uid:
        keyboard = [[InlineKeyboardButton("⚔️ دخول تحدي الأصدقاء", web_app=WebAppInfo(url=WEBAPP_URL))]]
        await update.message.reply_text(
            f"أهلًا {tg_user.first_name}! تم منحك صلاحية التحديات فقط.",
            reply_markup=InlineKeyboardMarkup(keyboard)
        )
    else:
        await update.message.reply_text(
            "هذه النسخة خاصة. إذا كنت الصديق المختار، أرسل رقم حسابك لصاحب النسخة ليوافق على دخولك.\n"
            f"رقم حسابك: {uid}"
        )


async def approvefriend(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not update.effective_user or not update.message:
        return
    if not is_owner(update.effective_user.id):
        await update.message.reply_text("هذا الأمر لصاحب النسخة فقط.")
        return
    if not context.args or not context.args[0].isdigit():
        await update.message.reply_text("الاستخدام: /approvefriend رقم_حساب_الصديق")
        return
    friend_id = int(context.args[0])
    if friend_id == int(OWNER_TELEGRAM_ID):
        await update.message.reply_text("هذا رقم حسابك أنت.")
        return
    with db() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT telegram_id FROM beta_friend_access WHERE slot=1")
            old = cur.fetchone()
            if old and int(old["telegram_id"]) != friend_id:
                await update.message.reply_text("يوجد صديق معتمد بالفعل. أزل اعتماده أولًا من قاعدة البيانات أو اطلب مني تجهيز أمر تبديل آمن.")
                return
            cur.execute("""
                INSERT INTO beta_profiles (telegram_id,username,display_name)
                VALUES (%s,NULL,%s) ON CONFLICT (telegram_id) DO NOTHING
            """, (friend_id, "Friend"))
            cur.execute("""
                INSERT INTO beta_friend_access (slot,telegram_id,display_name)
                VALUES (1,%s,'Friend')
                ON CONFLICT (slot) DO UPDATE SET telegram_id=EXCLUDED.telegram_id
            """, (friend_id,))
    await update.message.reply_text("تم اعتماد الصديق. يستطيع الآن فتح البوت والدخول إلى التحديات فقط.")


def run_web_server():
    port = int(os.environ.get("PORT", "10000"))
    server.run(host="0.0.0.0", port=port, use_reloader=False)


def main():
    # Keep the same polling startup pattern as the currently working beta build.
    loop = asyncio.new_event_loop()
    asyncio.set_event_loop(loop)
    init_db()
    threading.Thread(target=run_web_server, daemon=True).start()
    bot_app = Application.builder().token(BOT_TOKEN).build()
    bot_app.add_handler(CommandHandler("start", start))
    bot_app.add_handler(CommandHandler("approvefriend", approvefriend))
    log.info("Starting GUESS ARENA BETA bot polling")
    bot_app.run_polling(drop_pending_updates=True)


if __name__ == "__main__":
    main()
