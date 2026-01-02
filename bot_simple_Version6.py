#!/usr/bin/env python3
# Простой Telegram-бот без внешних зависимостей (urllib + sqlite3)
# Полная версия с проверкой доставки сообщений (send_message_checked).
# Исправлена ошибка: добавлена функция answer_callback.
#
# ВАЖНО: если токен был публичным — регенерируйте его в BotFather и вставьте новый.
# Запуск: сохранить как bot_simple.py, подставить TOKEN и ADMIN_ID, запустить в Pydroid.

import json
import sqlite3
import time
import urllib.request
import urllib.parse
from datetime import datetime

# --- CONFIG ---
TOKEN = "8450883489:AAF_OcySce9lswEvv7cRrJbRDri26uXUAc4"  # замените при необходимости
ADMIN_ID = 8424610855
API_URL = f"https://api.telegram.org/bot{TOKEN}/"
DB = "voltage_simple.db"
POLL_INTERVAL = 0.5
# ---------------

# days with emoji
DAYS = [
    ("Понедельник", "🟥"),
    ("Вторник", "🟧"),
    ("Среда", "🟨"),
    ("Четверг", "🟩"),
    ("Пятница", "🟦"),
    ("Суббота", "🟪"),
    ("Воскресенье", "⚫️"),
]

# In-memory admin pending states (not persistent)
admin_pending_reply = {}          # admin_id -> feedback_id (waiting to type reply)
admin_pending_points_target = {}  # admin_id -> user_id (waiting to type "<delta> [reason]")

# --- DB ---
def get_conn():
    conn = sqlite3.connect(DB, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    return conn

def init_db():
    c = get_conn()
    cur = c.cursor()
    cur.executescript("""
    CREATE TABLE IF NOT EXISTS users (
        id INTEGER PRIMARY KEY,
        tg_id INTEGER UNIQUE,
        first_name TEXT,
        username TEXT,
        points INTEGER DEFAULT 0,
        trainings_attended INTEGER DEFAULT 0,
        created_at TEXT
    );
    CREATE TABLE IF NOT EXISTS signups (
        id INTEGER PRIMARY KEY,
        user_id INTEGER,
        day TEXT,
        status TEXT,
        created_at TEXT,
        admin_response_at TEXT,
        admin_msg TEXT
    );
    CREATE TABLE IF NOT EXISTS points_log (
        id INTEGER PRIMARY KEY,
        user_id INTEGER,
        delta INTEGER,
        reason TEXT,
        created_at TEXT
    );
    CREATE TABLE IF NOT EXISTS feedbacks (
        id INTEGER PRIMARY KEY,
        user_id INTEGER,
        message TEXT,
        created_at TEXT,
        admin_reply TEXT,
        replied_at TEXT
    );
    CREATE TABLE IF NOT EXISTS news (
        id INTEGER PRIMARY KEY,
        title TEXT,
        body TEXT,
        created_at TEXT
    );
    """)
    c.commit()
    c.close()

# --- users / signups / points / feedback / news helpers ---
def ensure_user_from_message(msg):
    tg = msg.get("from", {})
    tg_id = tg.get("id")
    first_name = tg.get("first_name")
    username = tg.get("username")
    if not tg_id:
        return None
    conn = get_conn()
    cur = conn.cursor()
    cur.execute("SELECT id FROM users WHERE tg_id = ?", (tg_id,))
    r = cur.fetchone()
    if r:
        uid = r["id"]
        cur.execute("UPDATE users SET first_name = ?, username = ? WHERE id = ?", (first_name, username, uid))
        conn.commit()
        conn.close()
        return uid
    cur.execute("INSERT INTO users (tg_id, first_name, username, created_at) VALUES (?,?,?,?)",
                (tg_id, first_name, username, datetime.utcnow().isoformat()))
    conn.commit()
    uid = cur.lastrowid
    conn.close()
    return uid

def add_signup(user_id, day):
    conn = get_conn()
    cur = conn.cursor()
    cur.execute("INSERT INTO signups (user_id, day, status, created_at) VALUES (?,?,?,?)",
                (user_id, day, "pending", datetime.utcnow().isoformat()))
    conn.commit()
    sid = cur.lastrowid
    conn.close()
    return sid

def update_signup_status(signup_id, status, admin_msg=None):
    conn = get_conn()
    cur = conn.cursor()
    cur.execute("UPDATE signups SET status = ?, admin_response_at = ?, admin_msg = ? WHERE id = ?",
                (status, datetime.utcnow().isoformat(), admin_msg, signup_id))
    conn.commit()
    # if confirmed -> increment trainings_attended
    if status == "confirmed":
        cur.execute("SELECT user_id FROM signups WHERE id = ?", (signup_id,))
        row = cur.fetchone()
        if row:
            uid = row["user_id"]
            cur.execute("UPDATE users SET trainings_attended = trainings_attended + 1 WHERE id = ?", (uid,))
            conn.commit()
    conn.close()

def get_signup(signup_id):
    conn = get_conn()
    cur = conn.cursor()
    cur.execute("SELECT s.*, u.tg_id, u.first_name FROM signups s JOIN users u ON u.id = s.user_id WHERE s.id = ?", (signup_id,))
    r = cur.fetchone()
    conn.close()
    return r

def get_signups_by_day(day):
    conn = get_conn()
    cur = conn.cursor()
    cur.execute("SELECT s.id, s.status, s.created_at, u.first_name, u.tg_id FROM signups s JOIN users u ON u.id = s.user_id WHERE s.day = ? ORDER BY s.created_at", (day,))
    rows = cur.fetchall()
    conn.close()
    return rows

def find_user_by_identifier(identifier):
    conn = get_conn()
    cur = conn.cursor()
    # try tg_id numeric
    try:
        tg_id = int(identifier)
        cur.execute("SELECT * FROM users WHERE tg_id = ?", (tg_id,))
        row = cur.fetchone()
        if row:
            conn.close()
            return row
        # try getChat and insert
        info = get_chat(tg_id)
        if info and info.get("ok"):
            user = info["result"]
            first_name = user.get("first_name")
            username = user.get("username")
            cur.execute("INSERT OR IGNORE INTO users (tg_id, first_name, username, created_at) VALUES (?,?,?,?)",
                        (tg_id, first_name, username, datetime.utcnow().isoformat()))
            conn.commit()
            cur.execute("SELECT * FROM users WHERE tg_id = ?", (tg_id,))
            row = cur.fetchone()
            conn.close()
            return row
    except Exception:
        pass
    uname = identifier.lstrip("@")
    cur.execute("SELECT * FROM users WHERE LOWER(username) = LOWER(?)", (uname,))
    row = cur.fetchone()
    if row:
        conn.close()
        return row
    cur.execute("SELECT * FROM users WHERE LOWER(first_name) = LOWER(?)", (identifier.lower(),))
    row = cur.fetchone()
    conn.close()
    return row

def change_user_points_by_id(user_id, delta, reason):
    conn = get_conn()
    cur = conn.cursor()
    cur.execute("UPDATE users SET points = points + ? WHERE id = ?", (delta, user_id))
    cur.execute("INSERT INTO points_log (user_id, delta, reason, created_at) VALUES (?,?,?,?)",
                (user_id, delta, reason, datetime.utcnow().isoformat()))
    conn.commit()
    cur.execute("SELECT points FROM users WHERE id = ?", (user_id,))
    row = cur.fetchone()
    conn.close()
    return row["points"] if row else None

def get_points_log(limit=20, user_id=None):
    conn = get_conn()
    cur = conn.cursor()
    if user_id:
        cur.execute("SELECT p.*, u.first_name, u.tg_id FROM points_log p JOIN users u ON u.id = p.user_id WHERE p.user_id = ? ORDER BY p.created_at DESC LIMIT ?", (user_id, limit))
    else:
        cur.execute("SELECT p.*, u.first_name, u.tg_id FROM points_log p JOIN users u ON u.id = p.user_id ORDER BY p.created_at DESC LIMIT ?", (limit,))
    rows = cur.fetchall()
    conn.close()
    return rows

def save_feedback(user_id, text):
    conn = get_conn()
    cur = conn.cursor()
    cur.execute("INSERT INTO feedbacks (user_id, message, created_at) VALUES (?,?,?)", (user_id, text, datetime.utcnow().isoformat()))
    conn.commit()
    fid = cur.lastrowid
    conn.close()
    return fid

def get_feedback(fid):
    conn = get_conn()
    cur = conn.cursor()
    cur.execute("SELECT f.*, u.tg_id, u.first_name FROM feedbacks f JOIN users u ON u.id = f.user_id WHERE f.id = ?", (fid,))
    row = cur.fetchone()
    conn.close()
    return row

def update_feedback_reply(fid, reply_text):
    conn = get_conn()
    cur = conn.cursor()
    cur.execute("UPDATE feedbacks SET admin_reply = ?, replied_at = ? WHERE id = ?", (reply_text, datetime.utcnow().isoformat(), fid))
    conn.commit()
    conn.close()

def add_news(title, body):
    conn = get_conn()
    cur = conn.cursor()
    cur.execute("INSERT INTO news (title, body, created_at) VALUES (?,?,?)", (title, body, datetime.utcnow().isoformat()))
    conn.commit()
    nid = cur.lastrowid
    conn.close()
    return nid

def list_news(limit=20):
    conn = get_conn()
    cur = conn.cursor()
    cur.execute("SELECT * FROM news ORDER BY created_at DESC LIMIT ?", (limit,))
    rows = cur.fetchall()
    conn.close()
    return rows

def get_news(nid):
    conn = get_conn()
    cur = conn.cursor()
    cur.execute("SELECT * FROM news WHERE id = ?", (nid,))
    row = cur.fetchone()
    conn.close()
    return row

# --- HTTP helpers with checked send ---
def api(method, data=None):
    url = API_URL + method
    if data is None:
        data = {}
    encoded = json.dumps(data).encode("utf-8")
    req = urllib.request.Request(url, data=encoded, headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=60) as resp:
            return json.load(resp)
    except Exception as e:
        return {"ok": False, "error": str(e)}

def get_chat(chat_id):
    return api("getChat", {"chat_id": chat_id})

def send_message_raw(chat_id, text, reply_markup=None, parse_mode=None):
    """Низкоуровневый вызов для отправки сообщений (возвращает ответ API словарём)."""
    payload = {"chat_id": chat_id, "text": text}
    if reply_markup is not None:
        payload["reply_markup"] = reply_markup
    if parse_mode:
        payload["parse_mode"] = parse_mode
    return api("sendMessage", payload)

def send_message_checked(chat_id, text, reply_markup=None, parse_mode=None, notify_admin_on_fail=True):
    """
    Безопасная отправка: возвращает (ok, result_or_error).
    При ошибке — отправляет админу диагностическое сообщение (если notify_admin_on_fail=True).
    """
    resp = send_message_raw(chat_id, text, reply_markup=reply_markup, parse_mode=parse_mode)
    if not isinstance(resp, dict):
        err = f"Unexpected API response: {resp!r}"
        if notify_admin_on_fail and chat_id != ADMIN_ID:
            try:
                send_message_raw(ADMIN_ID, f"[ERROR] Ошибка отправки пользователю {chat_id}: {err}")
            except Exception:
                pass
        return False, err
    if resp.get("ok"):
        return True, resp.get("result")
    description = resp.get("description") or resp.get("error") or str(resp)
    if notify_admin_on_fail and chat_id != ADMIN_ID:
        try:
            send_message_raw(ADMIN_ID, f"[ERROR] Не удалось отправить сообщение пользователю {chat_id}. Ошибка: {description}")
        except Exception:
            pass
    return False, description

# answer callback query helper (was missing)
def answer_callback(callback_id, text=None):
    payload = {"callback_query_id": callback_id}
    if text:
        payload["text"] = text
    return api("answerCallbackQuery", payload)

# Convenience: use checked send for most user-targeted messages, raw for admin internal messages.
def notify_user(chat_id, text, reply_markup=None, parse_mode=None):
    return send_message_checked(chat_id, text, reply_markup=reply_markup, parse_mode=parse_mode, notify_admin_on_fail=True)

def notify_admin(text, reply_markup=None):
    # use raw so we don't generate admin-failure notifications about admin
    return send_message_raw(ADMIN_ID, text, reply_markup=reply_markup)

# --- keyboards ---
def user_main_menu_kb():
    kb = [
        [{"text":"🏋️ Тренировки","callback_data":"menu_train"}],
        [{"text":"✉️ Обратная связь","callback_data":"menu_feedback"}],
        [{"text":"📰 Новости","callback_data":"menu_news"}],
        [{"text":"👤 Профиль","callback_data":"menu_profile"}],
    ]
    return {"inline_keyboard": kb}

def admin_main_menu_kb():
    kb = [
        [{"text":"📋 Просмотр записей по дням","callback_data":"admin_view_days"}],
        [{"text":"👥 Управление очками","callback_data":"admin_manage_points"}],
        [{"text":"📝 Создать новость (/createnews)","callback_data":"admin_create_news"}],
        [{"text":"🔔 Разослать напоминание (/remind <День>)","callback_data":"admin_send_reminder"}],
        [{"text":"📜 Лог очков (/pointslog)","callback_data":"admin_points_log"}],
        [{"text":"👥 Обычное меню (вернуться)","callback_data":"back_menu"}],
    ]
    return {"inline_keyboard": kb}

def days_kb():
    kb = []
    for name, emoji in DAYS:
        kb.append([{"text": f"{emoji} {name}", "callback_data": f"day:{name}"}])
    kb.append([{"text":"↩️ В меню","callback_data":"back_menu"}])
    return {"inline_keyboard": kb}

# --- handlers ---
def handle_message(msg):
    text = msg.get("text","")
    chat_id = msg["chat"]["id"]
    user_from = msg.get("from", {})
    if text is None:
        return

    # Admin replying to a feedback (interactive)
    if user_from.get("id") == ADMIN_ID and admin_pending_reply.get(ADMIN_ID):
        fid = admin_pending_reply.pop(ADMIN_ID)
        reply_text = text.strip()
        fb = get_feedback(fid)
        if not fb:
            notify_admin("Ошибка: сообщение обратной связи не найдено.")
            return
        update_feedback_reply(fid, reply_text)
        try:
            ok, err = notify_user(fb["tg_id"], f"Ответ главы клана на вашу обратную связь:\n\n{reply_text}")
            if not ok:
                notify_admin(f"Не удалось отправить ответ пользователю (id={fb['tg_id']}): {err}")
                notify_admin("Ответ сохранён в БД.")
            else:
                notify_admin("Ответ отправлен пользователю.")
        except Exception:
            notify_admin("Ошибка при отправке ответа пользователю, но ответ сохранён в БД.")
        return

    # Admin interactive manage-points: awaiting delta+reason
    if user_from.get("id") == ADMIN_ID and admin_pending_points_target.get(ADMIN_ID):
        target_uid = admin_pending_points_target.pop(ADMIN_ID)
        parts = text.strip().split(maxsplit=1)
        try:
            delta = int(parts[0])
        except Exception:
            try:
                delta = int(parts[0].replace("+",""))
            except Exception:
                notify_admin("Ошибка: укажите сумму в виде целого числа, например: 10 или -5 или +10.")
                return
        reason = parts[1] if len(parts) > 1 else "Ручное изменение админом (интерактивно)"
        newpts = change_user_points_by_id(target_uid, delta, reason)
        conn = get_conn()
        cur = conn.cursor()
        cur.execute("SELECT tg_id, first_name FROM users WHERE id = ?", (target_uid,))
        row = cur.fetchone()
        conn.close()
        notify_admin(f"Очки пользователя {row['first_name']} изменены на {delta}. Текущий баланс: {newpts}.")
        ok, err = notify_user(row["tg_id"], f"Вам {'начислено' if delta>=0 else 'списано'} {abs(delta)} очков.\nПричина: {reason}\nТекущий баланс: {newpts} очков.")
        if not ok:
            notify_admin(f"Не удалось уведомить {row['first_name']} (tg:{row['tg_id']}): {err}")
        return

    # /addpoints command (admin)
    if text.startswith("/addpoints"):
        if user_from.get("id") != ADMIN_ID:
            notify_user(chat_id, "Только глава клана может использовать эту команду.")
            return
        parts = text.split()
        if len(parts) < 3:
            notify_admin("Использование: /addpoints <tg_id_or_username_or_name> <delta> [причина]")
            return
        identifier = parts[1]
        try:
            delta = int(parts[2])
        except ValueError:
            notify_admin("Ошибка: <delta> должен быть целым числом.")
            return
        reason = " ".join(parts[3:]) if len(parts) > 3 else "Ручное изменение админом"
        row = find_user_by_identifier(identifier)
        if not row:
            notify_admin(f"Пользователь '{identifier}' не найден.")
            return
        uid = row["id"]
        new_points = change_user_points_by_id(uid, delta, reason)
        notify_admin(f"Очки пользователя {row['first_name']} изменены на {delta}. Текущий баланс: {new_points} очков.")
        ok, err = notify_user(row["tg_id"], f"Вам {'начислено' if delta>=0 else 'списано'} {abs(delta)} очков.\nПричина: {reason}\nТекущий баланс: {new_points} очков.")
        if not ok:
            notify_admin(f"Не удалось уведомить {row['first_name']} (tg:{row['tg_id']}): {err}")
        return

    # /pointslog (admin)
    if text.startswith("/pointslog"):
        if user_from.get("id") != ADMIN_ID:
            notify_user(chat_id, "Только админ.")
            return
        parts = text.split()
        if len(parts) == 2:
            ident = parts[1]
            row = find_user_by_identifier(ident)
            if not row:
                notify_admin("Пользователь не найден.")
                return
            logs = get_points_log(limit=20, user_id=row["id"])
        else:
            logs = get_points_log(limit=20)
        if not logs:
            notify_admin("Логов нет.")
            return
        lines = []
        for l in logs:
            ts = l["created_at"]
            lines.append(f"{ts} | {l['first_name']} (tg:{l['tg_id']}) | {l['delta']} | {l['reason']}")
        notify_admin("Последние записи лога очков:\n" + "\n".join(lines))
        return

    # /createnews
    if text.startswith("/createnews"):
        if user_from.get("id") != ADMIN_ID:
            notify_user(chat_id, "Только админ.")
            return
        payload = text[len("/createnews"):].strip()
        if "|" not in payload:
            notify_admin("Использование: /createnews Заголовок|Текст")
            return
        title, body = payload.split("|",1)
        nid = add_news(title.strip(), body.strip())
        notify_admin(f"Новость создана с ID {nid}. Для рассылки используйте: /broadcast {nid}")
        return

    # /listnews
    if text.startswith("/listnews"):
        rows = list_news(limit=20)
        if not rows:
            notify_user(chat_id, "Нет новостей.")
            return
        lines = [f"{r['id']}: {r['title']} ({r['created_at']})" for r in rows]
        notify_user(chat_id, "Новости:\n" + "\n".join(lines))
        return

    # /broadcast
    if text.startswith("/broadcast"):
        if user_from.get("id") != ADMIN_ID:
            notify_user(chat_id, "Только админ.")
            return
        parts = text.split()
        if len(parts) < 2:
            notify_admin("Использование: /broadcast <news_id>")
            return
        try:
            nid = int(parts[1])
        except Exception:
            notify_admin("news_id должен быть числом.")
            return
        news = get_news(nid)
        if not news:
            notify_admin("Новость не найдена.")
            return
        conn = get_conn()
        cur = conn.cursor()
        cur.execute("SELECT tg_id FROM users")
        rows = cur.fetchall()
        conn.close()
        sent = 0
        failed = []
        for r in rows:
            ok, res = notify_user(r["tg_id"], f"*{news['title']}*\n\n{news['body']}", parse_mode="Markdown")
            if ok:
                sent += 1
            else:
                failed.append((r["tg_id"], res))
        notify_admin(f"Рассылка: отправлено {sent}, не доставлено {len(failed)}.")
        if failed:
            snippet = "\n".join([f"{fid}: {err}" for fid, err in failed[:8]])
            notify_admin("Первые ошибки:\n" + snippet)
        return

    # /remind
    if text.startswith("/remind"):
        if user_from.get("id") != ADMIN_ID:
            notify_user(chat_id, "Только админ.")
            return
        parts = text.split(maxsplit=1)
        if len(parts) < 2:
            notify_admin("Использование: /remind <День>")
            return
        day = parts[1].strip()
        rows = get_signups_by_day(day)
        cnt = 0
        failed = []
        for r in rows:
            if r["status"] == "confirmed":
                ok, res = notify_user(r["tg_id"], f"Напоминание: тренировка в {day} — не забудьте прийти! ⚡️")
                if ok:
                    cnt += 1
                else:
                    failed.append((r["tg_id"], res))
        notify_admin(f"Отправлено {cnt} напоминаний. Не доставлено: {len(failed)}")
        if failed:
            notify_admin("Примеры ошибок:\n" + "\n".join([f"{fid}: {err}" for fid, err in failed[:8]]))
        return

    # /start
    if text.startswith("/start"):
        name = user_from.get("first_name","")
        ensure_user_from_message(msg)
        if user_from.get("id") == ADMIN_ID:
            notify_admin(f"Привет, {name}! Вы в админ-меню Voltage ⚡️", reply_markup=admin_main_menu_kb())
        else:
            notify_user(chat_id, f"Привет, {name}! Добро пожаловать в клан Voltage ⚡️\nВыберите действие:", reply_markup=user_main_menu_kb())
        return

    # Non-command text -> feedback (users)
    if not text.startswith("/"):
        uid = ensure_user_from_message(msg)
        fid = save_feedback(uid, text)
        notify_user(chat_id, "Спасибо! Ваше сообщение отправлено главе клана.", reply_markup=user_main_menu_kb())
        kb = {"inline_keyboard":[[{"text":"Ответить","callback_data":f"admin_reply_feedback:{fid}"}]]}
        send_message_raw(ADMIN_ID, f"Новая обратная связь #{fid} от {user_from.get('first_name','')} (tg_id={user_from.get('id')}):\n\n{text}", reply_markup=kb)
        return

def handle_callback(cb):
    data = cb.get("data","")
    from_user = cb["from"]
    chat_id = cb["message"]["chat"]["id"]
    callback_id = cb["id"]

    # MENU (user)
    if data == "menu_train":
        notify_user(chat_id, "Выберите день для тренировки:", reply_markup=days_kb())
        answer_callback(callback_id)
        return
    if data == "menu_feedback":
        notify_user(chat_id, "Напишите ваше сообщение — оно будет отправлено главе клана.", reply_markup={"inline_keyboard":[[{"text":"↩️ В меню","callback_data":"back_menu"}]]})
        answer_callback(callback_id)
        return
    if data == "menu_news":
        rows = list_news(limit=10)
        if not rows:
            notify_user(chat_id, "Пока нет новостей.", reply_markup=user_main_menu_kb())
            answer_callback(callback_id)
            return
        for n in rows:
            notify_user(chat_id, f"*{n['title']}*\n{n['body']}\n_{n['created_at']}_", parse_mode="Markdown")
        notify_user(chat_id, "↩️", reply_markup=user_main_menu_kb())
        answer_callback(callback_id)
        return
    if data == "menu_profile":
        conn = get_conn()
        cur = conn.cursor()
        cur.execute("SELECT points, trainings_attended FROM users WHERE tg_id = ?", (from_user.get("id"),))
        row = cur.fetchone()
        pts = row["points"] if row else 0
        ta = row["trainings_attended"] if row else 0
        cur.execute("SELECT first_name, points FROM users ORDER BY points DESC LIMIT 5")
        top = cur.fetchall()
        conn.close()
        rank_text = "Топ по очкам:\n" + "\n".join([f"{i+1}. {r['first_name']} — {r['points']}" for i,r in enumerate(top)])
        notify_user(chat_id, f"Профиль {from_user.get('first_name')}\nОчки: {pts}\nПосещено: {ta}\n\n{rank_text}", reply_markup=user_main_menu_kb())
        answer_callback(callback_id)
        return

    # Day selection (user)
    if data.startswith("day:"):
        _, day = data.split(":",1)
        kb = {"inline_keyboard":[[{"text":"✅ Подтвердить запись","callback_data":f"confirm_signup:{day}"}, {"text":"↩️ В меню","callback_data":"back_menu"}]]}
        notify_user(chat_id, f"Вы выбрали: {day}. Подтвердите запись:", reply_markup=kb)
        answer_callback(callback_id)
        return
    if data.startswith("confirm_signup:"):
        _, day = data.split(":",1)
        fake_msg = {"from": from_user}
        uid = ensure_user_from_message(fake_msg)
        sid = add_signup(uid, day)
        notify_user(chat_id, "Ваша заявка отправлена главе клана и ожидает подтверждения.", reply_markup=user_main_menu_kb())
        answer_callback(callback_id, text="Заявка отправлена админу")
        admin_kb = {"inline_keyboard":[[{"text":"✅ Подтвердить","callback_data":f"admin_confirm:{sid}"}, {"text":"❌ Отклонить","callback_data":f"admin_reject:{sid}"}]]}
        signup = get_signup(sid)
        send_message_raw(ADMIN_ID, f"Новая заявка ID:{sid}\nИгрок: {signup['first_name']} (tg_id={signup['tg_id']})\nДень: {day}\nПодача: {signup['created_at']}", reply_markup=admin_kb)
        return

    # back to menu
    if data == "back_menu":
        if from_user.get("id") == ADMIN_ID:
            notify_admin("Вернулись в админ-меню.", reply_markup=admin_main_menu_kb())
        else:
            notify_user(chat_id, "Возвращаю в меню.", reply_markup=user_main_menu_kb())
        answer_callback(callback_id)
        return

    # ADMIN callbacks
    if data == "admin_view_days":
        if from_user.get("id") != ADMIN_ID:
            answer_callback(callback_id, text="Только админ.")
            return
        kb = []
        for name, _ in DAYS:
            kb.append([{"text": name, "callback_data": f"admin_day_list:{name}"}])
        kb.append([{"text":"↩️ В меню","callback_data":"back_menu"}])
        send_message_raw(ADMIN_ID, "Выберите день для просмотра записавшихся:", reply_markup={"inline_keyboard": kb})
        answer_callback(callback_id)
        return

    if data.startswith("admin_day_list:"):
        if from_user.get("id") != ADMIN_ID:
            answer_callback(callback_id, text="Только админ.")
            return
        _, day = data.split(":",1)
        rows = get_signups_by_day(day)
        if not rows:
            send_message_raw(ADMIN_ID, f"Нет записей на {day}.", reply_markup=admin_main_menu_kb())
            answer_callback(callback_id)
            return
        summary = [f"Записи на {day}:"]
        for r in rows:
            summary.append(f"- ID {r['id']} | {r['first_name']} | статус: {r['status']} | подана: {r['created_at']}")
        send_message_raw(ADMIN_ID, "\n".join(summary))
        for r in rows:
            if r['status'] == 'pending':
                kb = {"inline_keyboard":[[{"text":"✅ Подтвердить","callback_data":f"admin_confirm_signup:{r['id']}"},{"text":"❌ Отклонить","callback_data":f"admin_reject_signup:{r['id']}"}]]}
                send_message_raw(ADMIN_ID, f"Действия для ID {r['id']} — {r['first_name']}", reply_markup=kb)
        answer_callback(callback_id)
        return

    if data.startswith("admin_confirm_signup:") or data.startswith("admin_reject_signup:"):
        sid = int(data.split(":",1)[1])
        actor_id = from_user.get("id")
        if actor_id != ADMIN_ID:
            answer_callback(callback_id, text="Только глава клана может принимать решения.")
            return
        if data.startswith("admin_confirm_signup:"):
            update_signup_status(sid, "confirmed", admin_msg="Одобрено админом")
            s = get_signup(sid)
            ok, err = notify_user(s["tg_id"], f"Ваша заявка на тренировку ({s['day']}) подтверждена. Удачной тренировки! ⚡️")
            if not ok:
                notify_admin(f"Не удалось уведомить {s['first_name']} (tg:{s['tg_id']}): {err}")
            send_message_raw(ADMIN_ID, f"Заявка {sid} подтверждена.")
            answer_callback(callback_id, text="Подтверждено")
            return
        else:
            update_signup_status(sid, "rejected", admin_msg="Отклонено админом")
            s = get_signup(sid)
            ok, err = notify_user(s["tg_id"], f"К сожалению, ваша заявка на тренировку ({s['day']}) отклонена.")
            if not ok:
                notify_admin(f"Не удалось уведомить {s['first_name']} (tg:{s['tg_id']}): {err}")
            send_message_raw(ADMIN_ID, f"Заявка {sid} отклонена.")
            answer_callback(callback_id, text="Отклонено")
            return

    if data == "admin_manage_points":
        if from_user.get("id") != ADMIN_ID:
            answer_callback(callback_id, text="Только админ.")
            return
        conn = get_conn()
        cur = conn.cursor()
        cur.execute("SELECT id, first_name, tg_id, points FROM users ORDER BY points DESC LIMIT 20")
        rows = cur.fetchall()
        conn.close()
        if not rows:
            send_message_raw(ADMIN_ID, "Пользователей ещё нет.")
            answer_callback(callback_id)
            return
        kb = []
        for r in rows:
            kb.append([{"text": f"{r['first_name']} ({r['points']})", "callback_data": f"mp_user:{r['id']}"}])
        kb.append([{"text":"↩️ В меню","callback_data":"back_menu"}])
        send_message_raw(ADMIN_ID, "Выберите пользователя для изменения очков (интерактивно):", reply_markup={"inline_keyboard": kb})
        answer_callback(callback_id)
        return

    if data.startswith("mp_user:"):
        if from_user.get("id") != ADMIN_ID:
            answer_callback(callback_id, text="Только админ.")
            return
        uid = int(data.split(":",1)[1])
        admin_pending_points_target[ADMIN_ID] = uid
        send_message_raw(ADMIN_ID, "Введите изменение в формате: <delta> [причина]\nПримеры:\n+10 Победа в игре\n-5 Штраф за опоздание\n(число без + тоже работает)")
        answer_callback(callback_id)
        return

    if data == "admin_create_news":
        if from_user.get("id") != ADMIN_ID:
            answer_callback(callback_id, text="Только админ.")
            return
        send_message_raw(ADMIN_ID, "Создать новость: используйте команду\n/createnews Заголовок|Текст")
        answer_callback(callback_id)
        return

    if data == "admin_send_reminder":
        if from_user.get("id") != ADMIN_ID:
            answer_callback(callback_id, text="Только админ.")
            return
        send_message_raw(ADMIN_ID, "Для отправки напоминания используйте команду:\n/remind <День>")
        answer_callback(callback_id)
        return

    if data == "admin_points_log":
        if from_user.get("id") != ADMIN_ID:
            answer_callback(callback_id, text="Только админ.")
            return
        logs = get_points_log(limit=20)
        if not logs:
            send_message_raw(ADMIN_ID, "Логов очков нет.")
            answer_callback(callback_id)
            return
        lines = []
        for l in logs:
            lines.append(f"{l['created_at']} | {l['first_name']} (tg:{l['tg_id']}) | {l['delta']} | {l['reason']}")
        send_message_raw(ADMIN_ID, "Последние записи лога очков:\n" + "\n".join(lines))
        answer_callback(callback_id)
        return

    # Feedback reply button (from admin notification)
    if data.startswith("admin_reply_feedback:"):
        if from_user.get("id") != ADMIN_ID:
            answer_callback(callback_id, text="Только админ.")
            return
        fid = int(data.split(":",1)[1])
        admin_pending_reply[ADMIN_ID] = fid
        send_message_raw(ADMIN_ID, "Введите ответ для автора обратной связи (после отправки ответ будет переслан пользователю).")
        answer_callback(callback_id)
        return

    # Admin confirm/reject from simple notify (not day list)
    if data.startswith("admin_confirm:") or data.startswith("admin_reject:"):
        sid = int(data.split(":",1)[1])
        if from_user.get("id") != ADMIN_ID:
            answer_callback(callback_id, text="Только админ.")
            return
        if data.startswith("admin_confirm:"):
            update_signup_status(sid, "confirmed", admin_msg="Одобрено админом")
            s = get_signup(sid)
            ok, err = notify_user(s["tg_id"], f"Ваша заявка на тренировку ({s['day']}) подтверждена. Удачной тренировки! ⚡️")
            if not ok:
                notify_admin(f"Не удалось уведомить {s['first_name']} (tg:{s['tg_id']}): {err}")
            send_message_raw(ADMIN_ID, f"Заявка {sid} подтверждена.")
            answer_callback(callback_id, text="Подтверждено")
            return
        else:
            update_signup_status(sid, "rejected", admin_msg="Отклонено админом")
            s = get_signup(sid)
            ok, err = notify_user(s["tg_id"], f"К сожалению, ваша заявка на тренировку ({s['day']}) отклонена.")
            if not ok:
                notify_admin(f"Не удалось уведомить {s['first_name']} (tg:{s['tg_id']}): {err}")
            send_message_raw(ADMIN_ID, f"Заявка {sid} отклонена.")
            answer_callback(callback_id, text="Отклонено")
            return

    # Unknown callback
    answer_callback(callback_id, text="Неизвестная кнопка.")

# --- polling loop ---
def run():
    init_db()
    offset = None
    print("Bot started (simple HTTP). Polling...")
    while True:
        params = {"timeout": 30}
        if offset:
            params["offset"] = offset
        query = urllib.parse.urlencode(params)
        try:
            with urllib.request.urlopen(API_URL + "getUpdates?" + query, timeout=60) as resp:
                updates = json.load(resp).get("result", [])
        except Exception as e:
            print("getUpdates error:", e)
            time.sleep(POLL_INTERVAL)
            continue
        for upd in updates:
            offset = max(offset or 0, upd["update_id"] + 1)
            if "message" in upd:
                msg = upd["message"]
                if msg.get("from",{}).get("is_bot"):
                    continue
                ensure_user_from_message(msg)
                handle_message(msg)
            if "callback_query" in upd:
                cb = upd["callback_query"]
                if cb.get("from",{}).get("is_bot"):
                    continue
                handle_callback(cb)
        time.sleep(POLL_INTERVAL)

if __name__ == "__main__":
    run()