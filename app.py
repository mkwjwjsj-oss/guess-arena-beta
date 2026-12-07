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
        
        
        # Upgrade legacy access tables safely.
        cur.execute("""
            ALTER TABLE beta_friend_access
            ADD COLUMN IF NOT EXISTS status TEXT DEFAULT 'pending'
        """)
        cur.execute("""
            ALTER TABLE beta_friend_access
            ADD COLUMN IF NOT EXISTS created_at TIMESTAMPTZ DEFAULT NOW()
        """)

        cur.execute("""
            ALTER TABLE beta_access
            ADD COLUMN IF NOT EXISTS display_name TEXT
        """)

        cur.execute("""
            UPDATE beta_access
            SET display_name = ''
            WHERE display_name IS NULL
        """)

        cur.execute("""
            ALTER TABLE beta_access
            ALTER COLUMN display_name SET DEFAULT ''
        """)

        cur.execute("""
            INSERT INTO beta_access
                (telegram_id, username, display_name, status, requested_at)
            SELECT
                fa.telegram_id,
                fa.username,
                COALESCE(
                    NULLIF(BTRIM(bp.display_name), ''),
                    NULLIF(BTRIM(fa.username), ''),
                    'Player ' || fa.telegram_id::TEXT
                ),
                COALESCE(fa.status, 'pending'),
                COALESCE(fa.created_at, NOW())
            FROM beta_friend_access AS fa
            LEFT JOIN beta_profiles AS bp
                ON bp.telegram_id = fa.telegram_id
            ON CONFLICT (telegram_id) DO NOTHING
        """)

        conn.commit()


        cur.execute("ALTER TABLE beta_friend_access ADD COLUMN IF NOT EXISTS status TEXT DEFAULT 'pending'")
        cur.execute("ALTER TABLE beta_friend_access ADD COLUMN IF NOT EXISTS created_at TIMESTAMPTZ DEFAULT NOW()")
        cur.execute("""INSERT INTO beta_access(telegram_id,username,status,requested_at)
                       SELECT fa.telegram_id, fa.username,
                              COALESCE(fa.status,'pending'),
                              COALESCE(fa.created_at,NOW())
                       FROM beta_friend_access AS fa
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
        return None, None, fail("هذا الحساب موقوف عن النسخة التجريبية.", 403)
    if uid != OWNER_ID and require_approved:
        with db() as conn, conn.cursor() as cur:
            cur.execute("SELECT status FROM beta_access WHERE telegram_id=%s", (uid,))
            access = cur.fetchone()
        if not access or access["status"] != "approved":
            return None, None, (jsonify({"ok": False, "error": "حسابك ينتظر موافقة المالك.", "needs_approval": True}), 403)
    return user, row, None


def owner_only():
    user, row, response = auth(False)
    if response:
        return None, response
    if int(user["id"]) != OWNER_ID:
        return None, fail("هذه الصلاحية للمالك فقط.", 403)
    return user, None


def record_history(cur, uid, kind, opponent, result, points, xp, details=None):
    cur.execute("""INSERT INTO beta_match_history
        (telegram_id,match_type,opponent_id,result,points_change,xp_change,details)
        VALUES(%s,%s,%s,%s,%s,%s,%s::jsonb)""",
        (uid, kind, opponent, result, points, xp, json.dumps(details or {}, ensure_ascii=False)))


def expire_challenge_if_due(cur, challenge_id, now_utc):
    cur.execute("SELECT * FROM beta_challenges WHERE id=%s FOR UPDATE", (challenge_id,))
    ch = cur.fetchone()
    if not ch or ch["status"] != "active" or not ch.get("deadline") or ch["deadline"] >= now_utc:
        return ch
    cur.execute("""UPDATE beta_challenges SET status='expired', finished_at=NOW()
                   WHERE id=%s AND status='active' RETURNING *""", (challenge_id,))
    updated = cur.fetchone()
    if updated:
        p1 = int(updated["player_one"])
        p2 = int(updated["player_two"])
        record_history(cur, p1, "friends", p2, "expired", 0, 0, {"challenge_id": int(challenge_id), "reason": "deadline_exceeded"})
        record_history(cur, p2, "friends", p1, "expired", 0, 0, {"challenge_id": int(challenge_id), "reason": "deadline_exceeded"})
    return updated


@app.get("/")
def home():
    return send_from_directory("webapp", "index.html")


@app.get("/health")
def health():
    return jsonify({"ok": True, "service": BOT_NAME})


@app.get("/api/session")
def session():
    user, row, response = auth()
    if response:
        raw_user, error = get_user()
        if error:
            return fail(error, 401)
        profile(raw_user)
        uid = int(raw_user["id"])
        if uid == OWNER_ID:
            row = profile(raw_user)
            return jsonify({"ok": True, "user": raw_user, "profile": dict(row), "owner": True})
        with db() as conn, conn.cursor() as cur:
            cur.execute("SELECT status FROM beta_access WHERE telegram_id=%s", (uid,))
            access = cur.fetchone()
        return jsonify({"ok": True, "user": raw_user, "needs_approval": True,
                        "status": access["status"] if access else "not_requested"})
    return jsonify({"ok": True, "user": user, "profile": dict(row), "owner": int(user["id"]) == OWNER_ID})


@app.post("/api/join/request")
def join_request():
    user, error = get_user()
    if error:
        return fail(error, 401)
    uid = int(user["id"])
    profile(user)
    with db() as conn, conn.cursor() as cur:
        cur.execute("""INSERT INTO beta_access(telegram_id,username,display_name,status)
            VALUES(%s,%s,%s,'pending')
            ON CONFLICT(telegram_id) DO UPDATE SET username=EXCLUDED.username,
            display_name=EXCLUDED.display_name,
            status=CASE WHEN beta_access.status='approved' THEN 'approved' ELSE 'pending' END""",
            (uid, user.get("username"), user.get("first_name", "")))
        conn.commit()
    return jsonify({"ok": True, "message": "تم إرسال طلب الانضمام."})


@app.get("/api/profile")
def get_profile():
    user, row, response = auth()
    if response:
        return response
    with db() as conn, conn.cursor() as cur:
        cur.execute("SELECT COUNT(*) n FROM beta_match_history WHERE telegram_id=%s", (int(user["id"]),))
        total = cur.fetchone()["n"]
        cur.execute("""SELECT COUNT(*) n FROM beta_match_history
                       WHERE telegram_id=%s AND result='win'""", (int(user["id"]),))
        wins = cur.fetchone()["n"]
    data = dict(row)
    data.update({"level": int(row["xp"] or 0) // 500 + 1, "matches": total, "wins": wins})
    return jsonify({"ok": True, "profile": data})


@app.post("/api/game/start")
def game_start():
    user, row, response = auth()
    if response:
        return response
    uid = int(user["id"])
    number = secrets.randbelow(100) + 1
    with db() as conn, conn.cursor() as cur:
        cur.execute("""UPDATE beta_games SET status='abandoned',finished_at=NOW()
                       WHERE telegram_id=%s AND status='active'""", (uid,))
        cur.execute("""CREATE TABLE IF NOT EXISTS beta_pending_boosts(
                       telegram_id BIGINT NOT NULL,item_id TEXT NOT NULL,created_at TIMESTAMPTZ DEFAULT NOW())""")
        cur.execute("SELECT item_id FROM beta_pending_boosts WHERE telegram_id=%s ORDER BY created_at", (uid,))
        boosts = [x["item_id"] for x in cur.fetchall()]
        cur.execute("DELETE FROM beta_pending_boosts WHERE telegram_id=%s", (uid,))
        points_x2 = "points_x2" in boosts
        xp_x2 = "xp_x2" in boosts
        hint_type = "smart_hint" if "smart_hint" in boosts else "hint" if "hint" in boosts else None
        cur.execute("""INSERT INTO beta_games(telegram_id,secret_number,attempts,status,boost_points_x2,boost_xp_x2,hint_type)
                       VALUES(%s,%s,0,'active',%s,%s,%s) RETURNING id""",
                    (uid, number, points_x2, xp_x2, hint_type))
        game_id = cur.fetchone()["id"]
        conn.commit()
    return jsonify({"ok": True, "game_id": game_id, "attempts_left": 6})


@app.post("/api/game/guess")
def game_guess():
    user, row, response = auth()
    if response:
        return response
    body = request.get_json(silent=True) or {}
    try:
        guess = int(body.get("guess"))
    except (TypeError, ValueError):
        return fail("اكتب رقمًا صحيحًا.")
    if not 1 <= guess <= 100:
        return fail("الرقم لازم يكون بين 1 و100.")
    uid = int(user["id"])
    with db() as conn, conn.cursor() as cur:
        cur.execute("""SELECT * FROM beta_games WHERE telegram_id=%s AND status='active'
                       ORDER BY created_at DESC LIMIT 1 FOR UPDATE""", (uid,))
        game = cur.fetchone()
        if not game:
            return fail("ابدأ لعبة جديدة أولًا.")
        attempt = int(game["attempts"]) + 1
        target = int(game["secret_number"])
        won = guess == target
        ended = won or attempt >= 6
        point_values = [10, 8, 6, 4, 2, 1]
        xp_values = [100, 85, 70, 60, 50, 40]
        points = point_values[attempt - 1] if won else 0
        xp = xp_values[attempt - 1] if won else 0
        if won and game.get("boost_points_x2"):
            points *= 2
        if won and game.get("boost_xp_x2"):
            xp *= 2
        hint = "أكبر" if guess < target else "أصغر" if guess > target else "صحيح"
        extra_hint = None
        if game.get("hint_type") == "hint":
            extra_hint = "الرقم زوجي" if target % 2 == 0 else "الرقم فردي"
        elif game.get("hint_type") == "smart_hint":
            extra_hint = "الرقم بين 1 و50" if target <= 50 else "الرقم بين 51 و100"
        cur.execute("""UPDATE beta_games SET attempts=%s,status=%s,points_awarded=%s,
                       xp_awarded=%s,finished_at=CASE WHEN %s THEN NOW() ELSE finished_at END
                       WHERE id=%s""",
                    (attempt, "won" if won else "lost" if ended else "active",
                     points, xp, ended, game["id"]))
        if ended:
            cur.execute("UPDATE beta_profiles SET points=points+%s,xp=xp+%s WHERE telegram_id=%s",
                        (points, xp, uid))
            record_history(cur, uid, "solo", None, "win" if won else "loss", points, xp,
                           {"game_id": int(game["id"]), "attempts": attempt})
        conn.commit()
    return jsonify({"ok": True, "hint": hint, "won": won, "ended": ended,
                    "number": target if ended else None, "attempts_left": max(0, 6 - attempt),
                    "points": points, "xp": xp, "extra_hint": extra_hint})


@app.post("/api/daily")
def daily():
    user, row, response = auth()
    if response:
        return response
    uid = int(user["id"])
    with db() as conn, conn.cursor() as cur:
        cur.execute("""INSERT INTO beta_daily_claims(telegram_id,claim_date)
                       VALUES(%s,CURRENT_DATE) ON CONFLICT DO NOTHING RETURNING telegram_id""", (uid,))
        claimed = cur.fetchone()
        if not claimed:
            return fail("استلمت المكافأة اليومية اليوم.", 409)
        cur.execute("UPDATE beta_profiles SET points=points+5,xp=xp+20 WHERE telegram_id=%s", (uid,))
        conn.commit()
    return jsonify({"ok": True, "points": 5, "xp": 20})


@app.get("/api/leaderboard")
def leaderboard():
    user, row, response = auth()
    if response:
        return response
    with db() as conn, conn.cursor() as cur:
        cur.execute("""SELECT telegram_id,username,display_name,points,xp
                       FROM beta_profiles WHERE is_banned=FALSE
                       ORDER BY points DESC,xp DESC LIMIT 50""")
        rows = cur.fetchall()
    return jsonify({"ok": True, "players": [dict(x) for x in rows]})


@app.get("/api/challenge/state")
def challenge_state():
    user, row, response = auth()
    if response:
        return response
    uid = int(user["id"])
    now_utc = datetime.now(timezone.utc)
    with db() as conn, conn.cursor() as cur:
        cur.execute("""SELECT id, status, deadline FROM beta_challenges
                       WHERE (player_one=%s OR player_two=%s)
                       AND status IN ('pending','active')
                       ORDER BY created_at DESC LIMIT 1""", (uid, uid))
        latest = cur.fetchone()
        if latest and latest["status"] == "active" and latest.get("deadline") and latest["deadline"] < now_utc:
            expire_challenge_if_due(cur, latest["id"], now_utc)
            conn.commit()

        cur.execute("""SELECT c.*,p1.display_name AS one_name,p2.display_name AS two_name,
                       p1.username AS one_username,p2.username AS two_username
                       FROM beta_challenges c
                       LEFT JOIN beta_profiles p1 ON p1.telegram_id=c.player_one
                       LEFT JOIN beta_profiles p2 ON p2.telegram_id=c.player_two
                       WHERE (c.player_one=%s OR c.player_two=%s)
                       AND c.status IN ('pending','active')
                       ORDER BY c.created_at DESC LIMIT 1""", (uid, uid))
        challenge = cur.fetchone()
        conn.commit()
    if not challenge:
        return jsonify({"ok": True, "challenge": None})
    data = dict(challenge)
    data["is_player_one"] = uid == int(data["player_one"])
    data["my_turn"] = data.get("current_turn") == uid
    if data.get("deadline"):
        data["seconds_left"] = max(0, int((data["deadline"] - now_utc).total_seconds()))
    return jsonify({"ok": True, "challenge": data})


@app.post("/api/challenge/create")
def challenge_create():
    user, row, response = auth()
    if response:
        return response
    body = request.get_json(silent=True) or {}
    target_name = str(body.get("username", "")).strip().lstrip("@").lower()
    if not target_name:
        return fail("اكتب اسم مستخدم صديقك.")
    uid = int(user["id"])
    now_utc = datetime.now(timezone.utc)
    with db() as conn, conn.cursor() as cur:
        cur.execute("""SELECT telegram_id FROM beta_profiles WHERE LOWER(username)=LOWER(%s)
                       AND telegram_id<>%s AND is_banned=FALSE LIMIT 1""", (target_name, uid))
        target = cur.fetchone()
        if not target:
            return fail("لم يتم العثور على اللاعب. يجب أن يكون قد فتح النسخة التجريبية.")
        opponent = int(target["telegram_id"])
        cur.execute("SELECT status FROM beta_access WHERE telegram_id=%s", (opponent,))
        access = cur.fetchone()
        if not access or access["status"] != "approved":
            return fail("صديقك لم يحصل على موافقة الدخول بعد.")

        cur.execute("""SELECT id, deadline FROM beta_challenges
                       WHERE (player_one IN (%s, %s) OR player_two IN (%s, %s))
                       AND status='active'""", (uid, opponent, uid, opponent))
        for active_ch in cur.fetchall():
            if active_ch.get("deadline") and active_ch["deadline"] < now_utc:
                expire_challenge_if_due(cur, active_ch["id"], now_utc)

        cur.execute("""SELECT id FROM beta_challenges WHERE
                       (player_one=%s OR player_two=%s OR player_one=%s OR player_two=%s)
                       AND status IN ('pending','active') LIMIT 1""", (uid, uid, opponent, opponent))
        if cur.fetchone():
            conn.commit()
            return fail("أحد اللاعبين لديه تحدٍ قائم بالفعل.")
        cur.execute("""INSERT INTO beta_challenges(player_one,player_two,status)
                       VALUES(%s,%s,'pending') RETURNING id""", (uid, opponent))
        challenge_id = cur.fetchone()["id"]
        conn.commit()
    return jsonify({"ok": True, "challenge_id": challenge_id})


@app.post("/api/challenge/accept")
def challenge_accept():
    user, row, response = auth()
    if response:
        return response
    uid = int(user["id"])
    with db() as conn, conn.cursor() as cur:
        cur.execute("""SELECT * FROM beta_challenges WHERE player_two=%s AND status='pending'
                       ORDER BY created_at DESC LIMIT 1 FOR UPDATE""", (uid,))
        ch = cur.fetchone()
        if not ch:
            return fail("لا يوجد تحدٍ بانتظار قبولك.")
        cur.execute("""UPDATE beta_challenges SET status='active',secret_number=%s,
                       current_turn=player_one,deadline=NOW()+INTERVAL '120 seconds'
                       WHERE id=%s""", (secrets.randbelow(100) + 1, ch["id"]))
        conn.commit()
    return jsonify({"ok": True})


@app.post("/api/challenge/decline")
def challenge_decline():
    user, row, response = auth()
    if response:
        return response
    uid = int(user["id"])
    with db() as conn, conn.cursor() as cur:
        cur.execute("""UPDATE beta_challenges SET status='declined',finished_at=NOW()
                       WHERE player_two=%s AND status='pending'""", (uid,))
        changed = cur.rowcount
        conn.commit()
    if not changed:
        return fail("لا يوجد تحدٍ لرفضه.")
    return jsonify({"ok": True})


@app.post("/api/challenge/guess")
def challenge_guess():
    user, row, response = auth()
    if response:
        return response
    body = request.get_json(silent=True) or {}
    try:
        guess = int(body.get("guess"))
    except (TypeError, ValueError):
        return fail("أدخل رقمًا صحيحًا.")
    if not 1 <= guess <= 100:
        return fail("الرقم يجب أن يكون بين 1 و100.")
    uid = int(user["id"])
    now_utc = datetime.now(timezone.utc)
    winner = None
    with db() as conn, conn.cursor() as cur:
        cur.execute("""SELECT * FROM beta_challenges WHERE
                       (player_one=%s OR player_two=%s) AND status='active'
                       ORDER BY created_at DESC LIMIT 1 FOR UPDATE""", (uid, uid))
        ch = cur.fetchone()
        if not ch:
            return fail("لا يوجد تحدٍ نشط.")
        if ch["deadline"] and ch["deadline"] < now_utc:
            expire_challenge_if_due(cur, ch["id"], now_utc)
            conn.commit()
            return fail("انتهى وقت التحدي (مهلة دقيقتين).")
        if ch["current_turn"] != uid:
            return fail("انتظر دور صديقك.")
        target = int(ch["secret_number"])
        attempts_col = "player_one_attempts" if uid == int(ch["player_one"]) else "player_two_attempts"
        attempts = int(ch.get(attempts_col) or 0) + 1
        won = guess == target
        other = int(ch["player_two"] if uid == int(ch["player_one"]) else ch["player_one"])
        if won:
            winner = uid
            cur.execute(
                f"""UPDATE beta_challenges SET status='finished',winner=%s,
                    finished_at=NOW(),{attempts_col}=%s WHERE id=%s""",
                (winner, attempts, ch["id"])
            )
            cur.execute("UPDATE beta_profiles SET points=points+13,xp=xp+100 WHERE telegram_id=%s", (winner,))
            record_history(cur, winner, "friends", other, "win", 13, 100, {"challenge_id": int(ch["id"]), "attempts": attempts})
            record_history(cur, other, "friends", winner, "loss", 0, 0, {"challenge_id": int(ch["id"]), "attempts": attempts})
        elif attempts >= 6:
            winner = other
            cur.execute(
                f"""UPDATE beta_challenges SET status='finished',winner=%s,
                    finished_at=NOW(),{attempts_col}=%s WHERE id=%s""",
                (winner, attempts, ch["id"])
            )
            cur.execute("UPDATE beta_profiles SET points=points+13,xp=xp+100 WHERE telegram_id=%s", (winner,))
            record_history(cur, winner, "friends", uid, "win", 13, 100, {"challenge_id": int(ch["id"]), "reason": "opponent_max_attempts"})
            record_history(cur, uid, "friends", winner, "loss", 0, 0, {"challenge_id": int(ch["id"]), "attempts": attempts})
        else:
            cur.execute(f"""UPDATE beta_challenges SET {attempts_col}=%s,current_turn=%s
                            WHERE id=%s""", (attempts, other, ch["id"]))
        conn.commit()
    return jsonify({
        "ok": True,
        "hint": "أكبر" if guess < target else "أصغر" if guess > target else "صحيح",
        "won": won,
        "ended": won or attempts >= 6,
        "winner": winner,
        "number": target if won or attempts >= 6 else None,
    })


@app.get("/api/admin/requests")
def admin_requests():
    user, response = owner_only()
    if response:
        return response
    with db() as conn, conn.cursor() as cur:
        cur.execute("SELECT * FROM beta_access WHERE status='pending' ORDER BY requested_at")
        rows = cur.fetchall()
    return jsonify({"ok": True, "requests": [dict(r) for r in rows]})


@app.post("/api/admin/review")
def admin_review():
    user, response = owner_only()
    if response:
        return response
    body = request.get_json(silent=True) or {}
    try:
        uid = int(body.get("telegram_id"))
    except (TypeError, ValueError):
        return fail("رقم الحساب غير صحيح.")
    status = "approved" if body.get("approve") else "rejected"
    with db() as conn, conn.cursor() as cur:
        cur.execute("""UPDATE beta_access SET status=%s,reviewed_at=NOW(),reviewed_by=%s
                       WHERE telegram_id=%s""", (status, int(user["id"]), uid))
        conn.commit()
    return jsonify({"ok": True})


@app.get("/api/teams")
def teams_list():
    user, row, response = auth()
    if response:
        return response
    with db() as conn, conn.cursor() as cur:
        cur.execute("""SELECT t.id,t.name,t.leader_id,COUNT(m.telegram_id) members
                       FROM beta_teams t LEFT JOIN beta_team_members m ON m.team_id=t.id
                       GROUP BY t.id ORDER BY t.created_at DESC""")
        teams = cur.fetchall()
        cur.execute("""SELECT t.id,t.name,t.leader_id FROM beta_team_members m
                       JOIN beta_teams t ON t.id=m.team_id WHERE m.telegram_id=%s""", (int(user["id"]),))
        mine = cur.fetchone()
    return jsonify({"ok": True, "teams": [dict(t) for t in teams], "my_team": dict(mine) if mine else None})


@app.post("/api/teams/create")
def teams_create():
    user, row, response = auth()
    if response:
        return response
    name = str((request.get_json(silent=True) or {}).get("name", "")).strip()[:32]
    if len(name) < 3:
        return fail("اسم الفريق يجب أن يكون 3 أحرف على الأقل.")
    uid = int(user["id"])
    try:
        with db() as conn, conn.cursor() as cur:
            cur.execute("SELECT 1 FROM beta_team_members WHERE telegram_id=%s", (uid,))
            if cur.fetchone():
                return fail("أنت عضو في فريق بالفعل.")
            cur.execute("INSERT INTO beta_teams(name,leader_id) VALUES(%s,%s) RETURNING id", (name, uid))
            tid = cur.fetchone()["id"]
            cur.execute("INSERT INTO beta_team_members(team_id,telegram_id) VALUES(%s,%s)", (tid, uid))
            conn.commit()
        return jsonify({"ok": True, "team_id": tid})
    except psycopg2.IntegrityError:
        return fail("اسم الفريق مستخدم أو أنك عضو بفريق آخر.")


@app.post("/api/teams/join")
def teams_join():
    user, row, response = auth()
    if response:
        return response
    body = request.get_json(silent=True) or {}
    uid = int(user["id"])
    raw_team_id = body.get("team_id")
    try:
        team_id = int(raw_team_id) if raw_team_id is not None and str(raw_team_id).strip() != "" else -1
    except (TypeError, ValueError):
        team_id = -1
    team_name = str(body.get("name") or "").strip()
    try:
        with db() as conn, conn.cursor() as cur:
            cur.execute("SELECT 1 FROM beta_team_members WHERE telegram_id=%s", (uid,))
            if cur.fetchone():
                return fail("أنت عضو في فريق بالفعل.")
            cur.execute("SELECT id FROM beta_teams WHERE id=%s OR LOWER(name)=LOWER(%s)",
                        (team_id, team_name))
            team = cur.fetchone()
            if not team:
                return fail("الفريق غير موجود.")
            cur.execute("SELECT COUNT(*) n FROM beta_team_members WHERE team_id=%s", (team["id"],))
            if cur.fetchone()["n"] >= 4:
                return fail("الفريق مكتمل؛ الحد الأقصى 4 أعضاء.")
            cur.execute("INSERT INTO beta_team_members(team_id,telegram_id) VALUES(%s,%s)", (team["id"], uid))
            conn.commit()
        return jsonify({"ok": True})
    except psycopg2.IntegrityError:
        return fail("تعذر الانضمام؛ تحقق من عضويتك الحالية.")


@app.post("/api/teams/leave")
def teams_leave():
    user, row, response = auth()
    if response:
        return response
    uid = int(user["id"])
    with db() as conn, conn.cursor() as cur:
        cur.execute("SELECT team_id FROM beta_team_members WHERE telegram_id=%s", (uid,))
        membership = cur.fetchone()
        if not membership:
            return fail("أنت لست في فريق.")
        cur.execute("DELETE FROM beta_team_members WHERE team_id=%s AND telegram_id=%s",
                    (membership["team_id"], uid))
        cur.execute("SELECT telegram_id FROM beta_team_members WHERE team_id=%s ORDER BY joined_at LIMIT 1",
                    (membership["team_id"],))
        next_leader = cur.fetchone()
        if next_leader:
            cur.execute("UPDATE beta_teams SET leader_id=%s WHERE id=%s",
                        (next_leader["telegram_id"], membership["team_id"]))
        else:
            cur.execute("DELETE FROM beta_teams WHERE id=%s", (membership["team_id"],))
        conn.commit()
    return jsonify({"ok": True})


@app.get("/api/tournaments")
def tournaments_list():
    user, row, response = auth()
    if response:
        return response
    with db() as conn, conn.cursor() as cur:
        cur.execute("""SELECT t.*,COUNT(e.telegram_id) entrants,
                       BOOL_OR(e.telegram_id=%s) joined
                       FROM beta_tournaments t LEFT JOIN beta_tournament_entries e
                       ON e.tournament_id=t.id GROUP BY t.id ORDER BY t.created_at DESC""", (int(user["id"]),))
        rows = cur.fetchall()
    return jsonify({"ok": True, "tournaments": [dict(r) for r in rows]})


@app.post("/api/tournaments/join")
def tournament_join():
    user, row, response = auth()
    if response:
        return response
    tid = (request.get_json(silent=True) or {}).get("tournament_id")
    uid = int(user["id"])
    with db() as conn, conn.cursor() as cur:
        cur.execute("SELECT status FROM beta_tournaments WHERE id=%s", (tid,))
        tournament = cur.fetchone()
        if not tournament or tournament["status"] != "open":
            return fail("التسجيل في هذه البطولة مغلق.")
        cur.execute("INSERT INTO beta_tournament_entries(tournament_id,telegram_id) VALUES(%s,%s) ON CONFLICT DO NOTHING",
                    (tid, uid))
        conn.commit()
    return jsonify({"ok": True})


@app.get("/api/tournaments/<int:tid>/ranking")
def tournament_ranking(tid):
    user, row, response = auth()
    if response:
        return response
    with db() as conn, conn.cursor() as cur:
        cur.execute("""SELECT p.telegram_id,p.username,p.display_name,p.points,p.xp
                       FROM beta_tournament_entries e JOIN beta_profiles p ON p.telegram_id=e.telegram_id
                       WHERE e.tournament_id=%s ORDER BY p.points DESC,p.xp DESC""", (tid,))
        rows = cur.fetchall()
    return jsonify({"ok": True, "ranking": [dict(r) for r in rows],
                    "ranking_basis": "ترتيب البطولة حسب نقاط اللاعبين الحالية"})


@app.get("/api/shop")
def shop():
    user, row, response = auth()
    if response:
        return response
    with db() as conn, conn.cursor() as cur:
        cur.execute("SELECT * FROM beta_shop_items WHERE active=TRUE ORDER BY price")
        rows = cur.fetchall()
    return jsonify({"ok": True, "items": [dict(r) for r in rows]})


@app.post("/api/shop/buy")
def shop_buy():
    user, row, response = auth()
    if response:
        return response
    item_id = str((request.get_json(silent=True) or {}).get("item_id", ""))
    uid = int(user["id"])
    with db() as conn, conn.cursor() as cur:
        cur.execute("SELECT * FROM beta_shop_items WHERE id=%s AND active=TRUE", (item_id,))
        item = cur.fetchone()
        if not item:
            return fail("العنصر غير متوفر.")
        cur.execute("SELECT points FROM beta_profiles WHERE telegram_id=%s FOR UPDATE", (uid,))
        player = cur.fetchone()
        if int(player["points"]) < int(item["price"]):
            return fail("نقاطك لا تكفي لشراء هذا العنصر.")
        cur.execute("UPDATE beta_profiles SET points=points-%s WHERE telegram_id=%s", (item["price"], uid))
        expiry = datetime.now(timezone.utc) + timedelta(hours=int(item["duration_hours"])) if item["duration_hours"] else None
        cur.execute("""INSERT INTO beta_inventory(telegram_id,item_id,quantity,uses_remaining,expires_at)
                       VALUES(%s,%s,1,%s,%s)""", (uid, item_id, item["uses"], expiry))
        conn.commit()
    return jsonify({"ok": True, "message": "تم الشراء بنجاح."})


@app.get("/api/inventory")
def inventory():
    user, row, response = auth()
    if response:
        return response
    with db() as conn, conn.cursor() as cur:
        cur.execute("""SELECT i.id,i.item_id,i.quantity,i.uses_remaining,i.expires_at,
                       s.name,s.description FROM beta_inventory i JOIN beta_shop_items s ON s.id=i.item_id
                       WHERE i.telegram_id=%s AND i.quantity>0 AND
                       (i.expires_at IS NULL OR i.expires_at>NOW()) ORDER BY i.created_at DESC""",
                    (int(user["id"]),))
        rows = cur.fetchall()
    return jsonify({"ok": True, "items": [dict(r) for r in rows]})


@app.post("/api/inventory/use")
def inventory_use():
    user, row, response = auth()
    if response:
        return response
    inv_id = (request.get_json(silent=True) or {}).get("inventory_id")
    uid = int(user["id"])
    with db() as conn, conn.cursor() as cur:
        cur.execute("""SELECT i.*,s.id item_key FROM beta_inventory i JOIN beta_shop_items s
                       ON s.id=i.item_id WHERE i.id=%s AND i.telegram_id=%s
                       AND i.quantity>0 AND (i.expires_at IS NULL OR i.expires_at>NOW())
                       FOR UPDATE""", (inv_id, uid))
        item = cur.fetchone()
        if not item:
            return fail("العنصر غير موجود أو انتهت صلاحيته.")
        if item["item_id"] not in ("points_x2", "xp_x2", "hint", "smart_hint"):
            return fail("هذا العنصر غير قابل للاستخدام حاليًا.")
        cur.execute("""UPDATE beta_inventory SET uses_remaining=GREATEST(uses_remaining-1,0),
                       quantity=CASE WHEN uses_remaining<=1 THEN 0 ELSE quantity END WHERE id=%s""", (inv_id,))
        cur.execute("""CREATE TABLE IF NOT EXISTS beta_pending_boosts(
                       telegram_id BIGINT NOT NULL,item_id TEXT NOT NULL,created_at TIMESTAMPTZ DEFAULT NOW())""")
        cur.execute("INSERT INTO beta_pending_boosts(telegram_id,item_id) VALUES(%s,%s)", (uid, item["item_id"]))
        conn.commit()
    return jsonify({"ok": True, "message": "تم تجهيز العنصر للعبة الفردية القادمة."})


@app.get("/api/seasons")
def seasons_list():
    user, row, response = auth()
    if response:
        return response
    with db() as conn, conn.cursor() as cur:
        cur.execute("SELECT * FROM beta_seasons ORDER BY started_at DESC LIMIT 20")
        rows = cur.fetchall()
    return jsonify({"ok": True, "seasons": [dict(r) for r in rows]})


@app.get("/api/history")
def history():
    user, row, response = auth()
    if response:
        return response
    with db() as conn, conn.cursor() as cur:
        cur.execute("""SELECT * FROM beta_match_history WHERE telegram_id=%s
                       ORDER BY created_at DESC LIMIT 50""", (int(user["id"]),))
        rows = cur.fetchall()
    return jsonify({"ok": True, "history": [dict(r) for r in rows]})


@app.get("/api/admin/stats")
def admin_stats():
    user, response = owner_only()
    if response:
        return response
    with db() as conn, conn.cursor() as cur:
        cur.execute("SELECT COUNT(*) players,COALESCE(SUM(points),0) points,COALESCE(SUM(xp),0) xp FROM beta_profiles")
        totals = cur.fetchone()
        cur.execute("SELECT status,COUNT(*) n FROM beta_access GROUP BY status")
        access = cur.fetchall()
        cur.execute("SELECT COUNT(*) n FROM beta_match_history")
        matches = cur.fetchone()["n"]
    return jsonify({"ok": True, "totals": dict(totals), "access": [dict(x) for x in access], "matches": matches})


@app.get("/api/admin/players")
def admin_players():
    user, response = owner_only()
    if response:
        return response
    with db() as conn, conn.cursor() as cur:
        cur.execute("""SELECT p.*,a.status access_status FROM beta_profiles p
                       LEFT JOIN beta_access a ON a.telegram_id=p.telegram_id
                       ORDER BY p.created_at DESC LIMIT 200""")
        rows = cur.fetchall()
    return jsonify({"ok": True, "players": [dict(r) for r in rows]})


@app.post("/api/admin/points")
def admin_points():
    user, response = owner_only()
    if response:
        return response
    body = request.get_json(silent=True) or {}
    try:
        uid, amount = int(body.get("telegram_id")), int(body.get("amount"))
    except (TypeError, ValueError):
        return fail("البيانات غير صحيحة.")
    if abs(amount) > 100000:
        return fail("المبلغ أكبر من الحد المسموح.")
    with db() as conn, conn.cursor() as cur:
        cur.execute("UPDATE beta_profiles SET points=GREATEST(0,points+%s) WHERE telegram_id=%s", (amount, uid))
        changed = cur.rowcount
        conn.commit()
    return jsonify({"ok": bool(changed)})


@app.post("/api/admin/ban")
def admin_ban():
    user, response = owner_only()
    if response:
        return response
    body = request.get_json(silent=True) or {}
    try:
        uid = int(body.get("telegram_id"))
    except (TypeError, ValueError):
        return fail("رقم الحساب غير صحيح.")
    if uid == OWNER_ID:
        return fail("لا يمكن إيقاف حساب المالك.")
    banned = bool(body.get("banned", True))
    with db() as conn, conn.cursor() as cur:
        cur.execute("UPDATE beta_profiles SET is_banned=%s WHERE telegram_id=%s", (banned, uid))
        changed = cur.rowcount
        conn.commit()
    return jsonify({"ok": bool(changed)})


@app.post("/api/admin/season/create")
def admin_season_create():
    user, response = owner_only()
    if response:
        return response
    name = str((request.get_json(silent=True) or {}).get("name", "")).strip()[:60]
    if not name:
        return fail("اكتب اسم الموسم.")
    with db() as conn, conn.cursor() as cur:
        cur.execute("INSERT INTO beta_seasons(name) VALUES(%s) RETURNING id", (name,))
        sid = cur.fetchone()["id"]
        conn.commit()
    return jsonify({"ok": True, "season_id": sid})


@app.post("/api/admin/season/end")
def admin_season_end():
    user, response = owner_only()
    if response:
        return response
    sid = (request.get_json(silent=True) or {}).get("season_id")
    with db() as conn, conn.cursor() as cur:
        cur.execute("SELECT * FROM beta_seasons WHERE id=%s FOR UPDATE", (sid,))
        season = cur.fetchone()
        if not season:
            return fail("الموسم غير موجود.")
        if season["deduction_applied"] or season["status"] == "ended":
            return fail("تم إنهاء هذا الموسم وتطبيق الخصم سابقًا.")
        cur.execute("""INSERT INTO beta_season_deductions(season_id,telegram_id,old_points,new_points)
                       SELECT %s,telegram_id,points,FLOOR(points*0.8)::INTEGER FROM beta_profiles
                       ON CONFLICT(season_id,telegram_id) DO NOTHING""", (sid,))
        cur.execute("""UPDATE beta_profiles SET points=FLOOR(points*0.8)::INTEGER
                       WHERE telegram_id IN (SELECT telegram_id FROM beta_season_deductions WHERE season_id=%s)""", (sid,))
        cur.execute("""UPDATE beta_seasons SET status='ended',ended_at=NOW(),deduction_applied=TRUE
                       WHERE id=%s AND deduction_applied=FALSE""", (sid,))
        conn.commit()
    return jsonify({"ok": True, "message": "انتهى الموسم وطُبّق خصم 20% مرة واحدة."})


@app.post("/api/admin/tournament/create")
def admin_tournament_create():
    user, response = owner_only()
    if response:
        return response
    name = str((request.get_json(silent=True) or {}).get("name", "")).strip()[:60]
    if not name:
        return fail("اكتب اسم البطولة.")
    with db() as conn, conn.cursor() as cur:
        cur.execute("INSERT INTO beta_tournaments(name,created_by) VALUES(%s,%s) RETURNING id",
                    (name, int(user["id"])))
        tid = cur.fetchone()["id"]
        conn.commit()
    return jsonify({"ok": True, "tournament_id": tid})


@app.post("/api/admin/tournament/end")
def admin_tournament_end():
    user, response = owner_only()
    if response:
        return response
    tid = (request.get_json(silent=True) or {}).get("tournament_id")
    with db() as conn, conn.cursor() as cur:
        cur.execute("""UPDATE beta_tournaments SET status='ended',ended_at=NOW()
                       WHERE id=%s AND status='open'""", (tid,))
        changed = cur.rowcount
        conn.commit()
    if not changed:
        return fail("البطولة غير موجودة أو منتهية.")
    return jsonify({"ok": True})


async def start_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    telegram_user = update.effective_user
    uid = telegram_user.id

    if not WEBAPP_URL:
        await update.message.reply_text(
            "رابط اللعبة غير مضبوط حاليًا. يرجى إبلاغ المالك بإضافة WEBAPP_URL في إعدادات الاستضافة."
        )
        return

    keyboard = InlineKeyboardMarkup([[
        InlineKeyboardButton(
            "فتح GUESS ARENA BETA",
            web_app=WebAppInfo(url=WEBAPP_URL)
        )
    ]])

    if uid == OWNER_ID:
        await update.message.reply_text(
            "لوحة GUESS ARENA BETA جاهزة.",
            reply_markup=keyboard
        )
        return

    with db() as conn, conn.cursor() as cur:
        cur.execute(
            """INSERT INTO beta_access(telegram_id, username, display_name, status)
               VALUES(%s, %s, %s, 'pending')
               ON CONFLICT(telegram_id) DO UPDATE SET
                   username=EXCLUDED.username,
                   display_name=EXCLUDED.display_name""",
            (uid, telegram_user.username, telegram_user.full_name)
        )
        cur.execute(
            "SELECT status FROM beta_access WHERE telegram_id=%s",
            (uid,)
        )
        access = cur.fetchone()
        conn.commit()

    status = access["status"] if access else "pending"

    if status == "approved":
        await update.message.reply_text(
            "تمت الموافقة على حسابك. تقدر تدخل اللعبة من الزر التالي:",
            reply_markup=keyboard
        )
    elif status == "rejected":
        await update.message.reply_text(
            "تم رفض طلب دخولك للنسخة التجريبية. تواصل مع المالك إذا كنت تعتقد أن هذا خطأ."
        )
    else:
        await update.message.reply_text(
            "تم تسجيل طلبك للنسخة التجريبية. انتظر موافقة المالك."
        )

async def requests_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.effective_user.id != OWNER_ID:
        await update.message.reply_text("هذه الميزة للمالك فقط.")
        return

    with db() as conn, conn.cursor() as cur:
        cur.execute("SELECT telegram_id, username, display_name FROM beta_access WHERE status = 'pending' ORDER BY requested_at")
        rows = cur.fetchall()

    if not rows:
        await update.message.reply_text("لا توجد طلبات معلقة.")
        return

    for r in rows:
        await update.message.reply_text(
            f"طلب جديد\nID: {r['telegram_id']}\n@{r.get('username') or 'بدون اسم'}\n{r.get('display_name') or ''}",
            reply_markup=InlineKeyboardMarkup([[
                InlineKeyboardButton("قبول", callback_data=f"approve:{r['telegram_id']}"),
                InlineKeyboardButton("رفض", callback_data=f"reject:{r['telegram_id']}")
            ]])
        )

# =========================
# معالجة قبول ورفض الطلبات
# =========================

async def review_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query

    if query is None:
        return

    if query.from_user.id != OWNER_ID:
        await query.answer("هذه الميزة للمالك فقط.", show_alert=True)
        return

    parts = (query.data or "").split(":", 1)

    if len(parts) != 2 or parts[0] not in ("approve", "reject"):
        await query.answer("الطلب غير صالح.", show_alert=True)
        return

    try:
        telegram_id = int(parts[1])
    except ValueError:
        await query.answer("رقم الحساب غير صالح.", show_alert=True)
        return

    new_status = "approved" if parts[0] == "approve" else "rejected"

    with db() as conn, conn.cursor() as cur:
        cur.execute(
            """
            UPDATE beta_access
            SET status = %s,
                reviewed_at = NOW(),
                reviewed_by = %s
            WHERE telegram_id = %s
            """,
            (new_status, OWNER_ID, telegram_id)
        )
        changed = cur.rowcount
        conn.commit()

    if changed == 0:
        await query.answer("لم يتم العثور على الطلب.", show_alert=True)
        return

    await query.answer("تم تحديث حالة الطلب.")

    try:
        if new_status == "approved":
            await context.bot.send_message(
                chat_id=telegram_id,
                text="تمت الموافقة على طلبك! أرسل /start لفتح اللعبة."
            )
        else:
            await context.bot.send_message(
                chat_id=telegram_id,
                text="تم رفض طلب دخولك للنسخة التجريبية."
            )
    except Exception:
        log.exception("Could not notify player %s", telegram_id)

    await query.edit_message_text(
        f"تم {'قبول' if new_status == 'approved' else 'رفض'} اللاعب {telegram_id}."
    )


# =========================
# تشغيل موقع اللعبة Flask
# =========================

def run_web():
    app.run(
        host="0.0.0.0",
        port=PORT,
        debug=False,
        use_reloader=False,
        threaded=True
    )


# =========================
# تشغيل GUESS ARENA BETA
# =========================

def main():
    log.info("Initializing database...")

    init_db()

    log.info("Starting web server...")

    web_thread = threading.Thread(
        target=run_web,
        name="guess-arena-web",
        daemon=True
    )
    web_thread.start()

    log.info("Building Telegram application...")

    telegram_app = Application.builder().token(BOT_TOKEN).build()

    telegram_app.add_handler(
        CommandHandler("start", start_cmd)
    )

    telegram_app.add_handler(
        CommandHandler("requests", requests_cmd)
    )

    telegram_app.add_handler(
        CallbackQueryHandler(review_callback)
    )

    log.info("GUESS ARENA BETA is starting...")

    telegram_app.run_polling(
        drop_pending_updates=False
    )


if __name__ == "__main__":
    main()
