"""
web_server.py
שרת ניהול למערכת הצלצולים: API על schedule.json (כולל ייבוא/ייצוא, הגדרות, הרשאות,
לוג פעולות בלתי-ניתן-למחיקה, היסטוריית Undo עם קפיצה לאחור, שכפול קוביות/ימים)
+ הגשת ממשק הניהול הסטטי.
לא נוגע במנוע ההשמעה (main.py) - קורא/כותב לאותו schedule.json בלבד, בכתיבה אטומית.

הרצה:  python src/web_server.py       (ברירת מחדל: http://localhost:8500)
"""

import json
import os
import io
import sys
import uuid
import socket
import copy
import tempfile
import threading
import subprocess
import hashlib
import hmac
import secrets
import time
import logging
import csv
import re
import wave
import base64
import math
from datetime import date, datetime, timedelta, time as dtime

import openpyxl
from flask import Flask, g, jsonify, request, send_from_directory, send_file, session, has_request_context

try:
    import audio_trim                       # חיתוך קטע מקובץ שמע (פייתון טהור, בלי ספריות חדשות)
except ImportError:                         # הרצה מתיקייה אחרת
    sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
    import audio_trim

# ============================================================
# נתיבים
# ============================================================
BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SCHEDULE_FILE = os.path.join(BASE_DIR, "schedule.json")
AUDIO_DIR = os.path.join(BASE_DIR, "audio")
LOGS_DIR = os.path.join(BASE_DIR, "logs")
LOG_FILE = os.path.join(LOGS_DIR, "app.log")
ACTIONS_LOG_FILE = os.path.join(LOGS_DIR, "actions_log.jsonl")   # לוג פעולות - קובץ מעקב, לא נמחק ע"י המערכת
UNDO_STACK_FILE = os.path.join(LOGS_DIR, "undo_stack.json")
# לוחות שמורים (רגיל / יום קצר / בחינות...) - בקובץ נפרד, כדי ש-schedule.json שהמנוע קורא כל שנייה יישאר קטן
SAVED_SCHEDULES_FILE = os.path.join(BASE_DIR, "saved_schedules.json")
# בקשת "בדיקת צליל" מהממשק: השרת כותב אותה, מנוע ההשמעה קורא, מנגן ברמקולים של מחשב הצלצולים ומוחק
TEST_REQUEST_FILE = os.path.join(BASE_DIR, "test_sound_request.json")
TEST_STATE_FILE = os.path.join(BASE_DIR, "test_sound_state.json")      # נכתב ע"י המנוע: האם צלצול ידני מתנגן
ENGINE_LOCK_PORT = 8599   # המנוע מחזיק את הפורט הזה כל זמן שהוא רץ (main.py)      # מצבים קודמים לצורך Undo עם קפיצה לאחור
STATIC_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "static")
DEFAULT_HISTORY_LIMIT = 10        # כמה פעולות אחרונות אפשר לבטל / להחזיר. ניתן לשינוי בהגדרות (history_limit)
MIN_HISTORY_LIMIT, MAX_HISTORY_LIMIT = 1, 100

os.makedirs(LOGS_DIR, exist_ok=True)
# FileHandler עם קידוד מפורש (ולא basicConfig(encoding=...)) - כדי לעבוד גם על Python 3.8 / Windows 7
_log_handler = logging.FileHandler(LOG_FILE, encoding='utf-8')
_log_handler.setFormatter(logging.Formatter('%(asctime)s - %(levelname)s - %(message)s'))
logging.basicConfig(level=logging.INFO, handlers=[_log_handler])

DAY_ORDER = ["Sunday", "Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday"]
DAY_HEB = {"Sunday": "ראשון", "Monday": "שני", "Tuesday": "שלישי", "Wednesday": "רביעי",
           "Thursday": "חמישי", "Friday": "שישי", "Saturday": "שבת"}
AUDIO_DEVICES_FILE = os.path.join(BASE_DIR, "audio_devices.json")  # נכתב ע"י main.py - רשימת התקנים אמיתית מהמחשב שמחובר לרמקולים
VALID_LICENSE_VALUE = "פעיל בתוקף"  # עקבי עם main.py - זהו הערך היחיד שנחשב "רישיון תקף"

THEME_PRESETS = {
    "classic": {"accent_color": "#1e3c72", "accent_2": "#2a5298", "bg": "#eef1f6"},
    "midnight": {"accent_color": "#4c1d95", "accent_2": "#6d28d9", "bg": "#1e1b2e"},
    "forest": {"accent_color": "#14532d", "accent_2": "#16a34a", "bg": "#eef7ef"},
    "sunset": {"accent_color": "#9a3412", "accent_2": "#ea580c", "bg": "#fff4ec"},
}

# גרסת השרת - הממשק (index.html) משווה אליה ומציג אזהרה אם רץ שרת ישן יותר
SERVER_VERSION = "2026.11.29-1"
SERVER_PORT = 8500

app = Flask(__name__, static_folder=STATIC_DIR, static_url_path="")


@app.route("/api/version", methods=["GET"])
def api_version():
    return jsonify({"version": SERVER_VERSION})
SESSION_SECRET_FILE = os.path.join(BASE_DIR, "session_secret.key")
USERS_FILE = os.path.join(BASE_DIR, "users.json")        # מורשי העריכה של המוסד. לא חלק מ-schedule.json, כדי ש-Undo לא ישנה הרשאות


def load_session_secret():
    """מפתח חתימה ל-session: אקראי וייחודי לכל התקנה, נוצר בהפעלה הראשונה ונשמר בקובץ (לא ב-Git).
    קודם היה מפתח קבוע בקוד - מי שהכיר אותו יכול היה לזייף התחברות כעורך."""
    env = os.environ.get("BELL_SECRET_KEY")
    if env:
        return env
    try:
        if os.path.exists(SESSION_SECRET_FILE):
            with open(SESSION_SECRET_FILE, "r", encoding="utf-8") as f:
                key = f.read().strip()
            if len(key) >= 32:
                return key
        key = secrets.token_hex(32)
        with open(SESSION_SECRET_FILE, "w", encoding="utf-8") as f:
            f.write(key)
        return key
    except OSError as e:
        logging.error(f"לא ניתן לשמור מפתח session ({e}) - משתמשים במפתח זמני עד ההפעלה הבאה")
        return secrets.token_hex(32)


app.secret_key = load_session_secret()


# ============================================================
# עזר: שעה, טעינה/שמירה אטומית
# ============================================================
def migrate_time(t):
    t = str(t).strip()
    parts = t.split(":")
    if len(parts) == 2:
        return f"{parts[0].zfill(2)}:{parts[1].zfill(2)}:00"
    if len(parts) == 3:
        return f"{parts[0].zfill(2)}:{parts[1].zfill(2)}:{parts[2].zfill(2)}"
    return "00:00:00"


DEFAULT_DATA = {
    "system_status": "enabled",
    "disabled_scope": None,
    "disabled_date": None,
    "institution_info": {
        "name": "בית ספר דוגמה", "contact": "", "phone": "", "email": "",
        "country": "ישראל", "state": "", "city": "", "region": "", "address": "",
        "interface_language": "he",
        "license_key": "", "license_status": VALID_LICENSE_VALUE,
        "payment_status": "", "audio_device": ""
    },
    "appearance": {"theme": "classic", "accent_color": "#1e3c72", "font_size": "normal"},
    "permissions": {"edit_password_hash": ""},
    "show_disabled_events": True,
    "active_schedule_name": None,
    "history_limit": DEFAULT_HISTORY_LIMIT,
    "special_dates": [],      # ימים ללא שמע (חופשות, חגים): [{id, label, date, end_date, mode: "silent"}]
    "weekly_schedule": {day: [] for day in DAY_ORDER}
}


DEFAULT_FADE_SECONDS = {"Music": 4.0, "Bell": 2.0, "Exercise": 2.0, "Voice": 0.0}  # עקבי עם main.py


def normalize_type(t):
    t = str(t or "Bell").strip().lower()
    return {"music": "Music", "exercise": "Exercise", "message": "Message", "הודעה": "Message",
            "מוסיקה": "Music", "תרגיל": "Exercise", "voice": "Voice", "קול": "Voice"}.get(t, "Bell")


# ---- אירוע "קול" (הודעה מוקלטת) חד-פעמי: once_date = התאריך היחיד שבו הוא מושמע (המנוע בודק אותו).
# אחרי שהשעה עברה האירוע עובר אוטומטית ל"לא פעיל" (load_data).
def next_occurrence_date(day, time_str):
    """התאריך הקרוב של היום הזה בשבוע, שבו השעה הזו עוד לא עברה."""
    now = datetime.now()
    target = (DAY_ORDER.index(day) + 6) % 7           # DAY_ORDER מתחיל בראשון; weekday() מתחיל בשני
    d = now.date() + timedelta(days=(target - now.weekday()) % 7)
    if d == now.date() and migrate_time(time_str) <= now.strftime("%H:%M:%S"):
        d += timedelta(days=7)
    return d.isoformat()


def apply_once(ev, day):
    """once (מהממשק): True = חד-פעמי, False = קבוע. לא נשלח = לא משנים."""
    if "once" not in ev:
        if ev.get("type") != "Voice":
            ev.pop("once_date", None)
        return
    once = bool(ev.pop("once"))
    if once and ev.get("type") == "Voice":
        ev["once_date"] = next_occurrence_date(day, ev.get("time", "00:00:00"))
    else:
        ev.pop("once_date", None)


def expire_once_events(data):
    """אירוע חד-פעמי שזמנו עבר -> לא פעיל. מחזיר את התיאורים של מה שהשתנה."""
    now = datetime.now()
    today, done = now.date().isoformat(), []
    for day in DAY_ORDER:
        for ev in data.get("weekly_schedule", {}).get(day, []):
            od = ev.get("once_date")
            if not od:
                continue
            try:
                h, m, sec = [int(x) for x in migrate_time(ev.get("time", "00:00:00")).split(":")]
                end = h * 3600 + m * 60 + sec + int(ev.get("duration_seconds") or 0)
            except Exception:
                end = 0
            if od < today or (od == today and now.hour * 3600 + now.minute * 60 + now.second >= end + 2):
                ev["enabled"] = False
                ev.pop("once_date", None)
                done.append(f"{short_time(ev.get('time'))} · {ev.get('label', '')}")
    return done


# ---- אירוע מסוג "הודעה": בלי צליל, מוצג בלוח (קובייה) או בשורה הרצה מעל הלוח ----
MSG_SIZES = ("small", "normal", "large", "xlarge")
MSG_DISPLAYS = ("board", "ticker")
_HEX_COLOR = re.compile(r"^#[0-9a-fA-F]{6}$")


def sanitize_message_fields(ev):
    if ev.get("type") != "Message":
        for k in ("msg_body", "msg_size", "msg_color", "msg_bg", "msg_display"):
            ev.pop(k, None)
        return ev
    ev["msg_body"] = str(ev.get("msg_body") or "")[:2000]
    ev["msg_size"] = ev.get("msg_size") if ev.get("msg_size") in MSG_SIZES else "normal"
    ev["msg_display"] = ev.get("msg_display") if ev.get("msg_display") in MSG_DISPLAYS else "board"
    ev["msg_color"] = ev.get("msg_color") if _HEX_COLOR.match(str(ev.get("msg_color") or "")) else "#1e2a3a"
    ev["msg_bg"] = ev.get("msg_bg") if _HEX_COLOR.match(str(ev.get("msg_bg") or "")) else "#fff8d6"
    ev["audio"] = ""
    return ev


def migrate_fades(ev):
    """מעבר משדות fade במילישניות לשדות בשניות. ערך 0 ישן היה ברירת מחדל ולא בחירה של
    המשתמש, ולכן מוחלף בברירת המחדל החדשה לפי סוג (צלצול 2 שנ', מוזיקה 4 שנ')."""
    default = DEFAULT_FADE_SECONDS.get(ev.get("type"), 2.0)
    for key in ("fade_in", "fade_out"):
        if ev.get(f"{key}_s") is None:
            ms = ev.get(f"{key}_ms") or 0
            try:
                ms = float(ms)
            except Exception:
                ms = 0
            ev[f"{key}_s"] = round(ms / 1000.0, 1) if ms > 0 else default
        ev.pop(f"{key}_ms", None)


def _deep_default_merge(data, defaults):
    for k, v in defaults.items():
        if k not in data:
            data[k] = v
        elif isinstance(v, dict) and isinstance(data.get(k), dict):
            _deep_default_merge(data[k], v)
    return data


def load_data():
    if not os.path.exists(SCHEDULE_FILE):
        save_data(json.loads(json.dumps(DEFAULT_DATA)), log_action=False)
        return json.loads(json.dumps(DEFAULT_DATA))

    with open(SCHEDULE_FILE, "r", encoding="utf-8") as f:
        data = json.load(f)

    data = _deep_default_merge(data, DEFAULT_DATA)
    weekly = data.get("weekly_schedule", {})
    uids_added, seen_uids = False, set()
    for day in DAY_ORDER:
        events = weekly.get(day, [])
        for ev in events:
            ev["time"] = migrate_time(ev.get("time", "00:00:00"))
            ev.setdefault("enabled", True)
            ev["type"] = normalize_type(ev.get("type"))
            ev.setdefault("volume", 85)
            ev.setdefault("duration_seconds", 30)
            ev.setdefault("loop", False)
            migrate_fades(ev)
            sanitize_message_fields(ev)
            if not ev.get("uid") or ev["uid"] in seen_uids:      # חסר או כפול -> מזהה חדש
                ev["uid"] = uuid.uuid4().hex[:12]
                uids_added = True
            seen_uids.add(ev["uid"])
        events.sort(key=lambda x: x.get("time", "00:00:00"))
        weekly[day] = events
    data["weekly_schedule"] = weekly
    if uids_added:
        # המזהה הקבוע (uid) של אירוע נשמר מיד. בלי זה הוא היה מתחלף בכל קריאה, ואי אפשר היה לזהות לפיו אירוע.
        try:
            save_data(data, log_action=False, action_name="assign_uids")
        except Exception as e:
            logging.error(f"לא ניתן היה לשמור מזהי אירועים: {e}")

    try:
        done = expire_once_events(data)
        if done:
            save_data(data, log_action=True, action_name="once_done",
                      action_details="אירוע חד-פעמי הושמע ועבר ללא פעיל: " + ", ".join(done))
    except Exception as e:
        logging.error(f"לא ניתן היה לעדכן אירוע חד-פעמי: {e}")

    # "השבת להיום בלבד" שהתאריך שלו כבר עבר: המנוע ממילא מנגן (הוא בודק את התאריך), אבל הקובץ
    # נשאר "מושבת" - ולכן הממשק (וכל מי שקורא את הקובץ) הציג השבתה בלי סוף. מחזירים לפעולה ושומרים.
    if (data.get("system_status") == "disabled" and data.get("disabled_scope") == "day"
            and data.get("disabled_date") != date.today().isoformat()):
        expired = data.get("disabled_date")
        data["system_status"] = "enabled"
        data["disabled_scope"] = None
        data["disabled_date"] = None
        try:
            save_data(data, log_action=True, action_name="system_status_auto",
                      action_details=f"ההשבתה להיום בלבד ({expired}) הסתיימה - המערכת חזרה לפעולה אוטומטית")
        except Exception as e:
            logging.error(f"לא ניתן היה לשמור חזרה אוטומטית לפעולה: {e}")
    return data


def save_data(data, log_action=True, action_name="update", action_details=""):
    """כתיבה אטומית + (אופציונלי) רישום ללוג פעולות."""
    dir_name = os.path.dirname(SCHEDULE_FILE)
    fd, tmp_path = tempfile.mkstemp(dir=dir_name, prefix=".schedule_", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=4)
        os.replace(tmp_path, SCHEDULE_FILE)
        logging.info(f"schedule.json עודכן ({action_name}).")
    except Exception as e:
        if os.path.exists(tmp_path):
            os.remove(tmp_path)
        logging.error(f"שגיאה בשמירת schedule.json: {e}")
        raise

    if log_action:
        append_action_log(action_name, action_details)


# ============================================================
# לוג פעולות (audit trail - לא ניתן למחיקה דרך ה-API) + היסטוריית Undo עם קפיצה לאחור
# ============================================================
def append_action_log(action_name, details=""):
    entry = {
        "id": uuid.uuid4().hex[:10],
        "timestamp": datetime.now().isoformat(timespec="seconds"),
        "action": action_name,
        "details": details,
        "user_role": session.get("role", "viewer") if has_request_context() else "system",
        "user": actor_name(),
    }
    try:
        with open(ACTIONS_LOG_FILE, "a", encoding="utf-8") as f:
            f.write(json.dumps(entry, ensure_ascii=False) + "\n")
    except Exception as e:
        logging.error(f"שגיאה בכתיבה ללוג הפעולות: {e}")
    return entry


def read_action_log(limit=300):
    if not os.path.exists(ACTIONS_LOG_FILE):
        return []
    with open(ACTIONS_LOG_FILE, "r", encoding="utf-8") as f:
        lines = f.readlines()
    entries = []
    for line in lines[-limit:]:
        try:
            entries.append(json.loads(line))
        except Exception:
            continue
    entries.reverse()
    return entries


def clamp_history_limit(value):
    try:
        n = int(value)
    except (TypeError, ValueError):
        n = DEFAULT_HISTORY_LIMIT
    return max(MIN_HISTORY_LIMIT, min(MAX_HISTORY_LIMIT, n))


def load_history():
    """{"undo": [...], "redo": [...]} - בכל רשימה האחרון הוא הקרוב ביותר למצב הנוכחי.
    קובץ בפורמט הישן (רשימה אחת) נקרא כרשימת undo."""
    if not os.path.exists(UNDO_STACK_FILE):
        return {"undo": [], "redo": []}
    try:
        with open(UNDO_STACK_FILE, "r", encoding="utf-8") as f:
            raw = json.load(f)
    except Exception:
        return {"undo": [], "redo": []}
    if isinstance(raw, list):
        return {"undo": raw, "redo": []}
    if isinstance(raw, dict):
        return {"undo": list(raw.get("undo") or []), "redo": list(raw.get("redo") or [])}
    return {"undo": [], "redo": []}


def save_history(history, limit):
    """כתיבה אטומית. נשמרות רק `limit` הפעולות האחרונות בכל רשימה - כדי שהקובץ לא יתנפח."""
    limit = clamp_history_limit(limit)
    out = {"undo": history.get("undo", [])[-limit:], "redo": history.get("redo", [])[-limit:]}
    os.makedirs(LOGS_DIR, exist_ok=True)
    fd, tmp_path = tempfile.mkstemp(dir=LOGS_DIR, prefix=".undo_", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(out, f, ensure_ascii=False)
        os.replace(tmp_path, UNDO_STACK_FILE)
    except Exception as e:
        if os.path.exists(tmp_path):
            os.remove(tmp_path)
        logging.error(f"שגיאה בשמירת היסטוריית הפעולות: {e}")


def push_undo_snapshot(pre_change_data, action_name, log_entry_id, details="", limit=DEFAULT_HISTORY_LIMIT):
    """שומר עותק של המצב *לפני* שינוי. פעולה חדשה מבטלת את האפשרות "להחזיר" (Redo), כמו בכל עורך."""
    history = load_history()
    history["undo"].append({
        "snapshot": pre_change_data,
        "action_name": action_name,
        "details": details,
        "log_entry_id": log_entry_id,
        "timestamp": datetime.now().isoformat(timespec="seconds"),
    })
    history["redo"] = []
    save_history(history, limit)


def _history_rows(entries, key):
    out = []
    for i, entry in enumerate(reversed(entries)):
        name = entry.get("action_name", "")
        out.append({
            key: i + 1,
            "action_name": name,
            "title": ACTION_TITLES.get(name, name),
            "details": entry.get("details", ""),
            "timestamp": entry.get("timestamp", ""),
        })
    return out


def list_history():
    """פעולות שאפשר לבטל (undo) ופעולות שבוטלו ואפשר להחזיר (redo), מהקרובה לרחוקה, + נתוני נפח."""
    history = load_history()
    try:
        file_bytes = os.path.getsize(UNDO_STACK_FILE)
    except OSError:
        file_bytes = 0
    try:
        step_bytes = os.path.getsize(SCHEDULE_FILE)
    except OSError:
        step_bytes = 0
    return {
        "undo": _history_rows(history["undo"], "steps_back"),
        "redo": _history_rows(history["redo"], "steps_forward"),
        "limit": clamp_history_limit(load_data().get("history_limit")),
        "default_limit": DEFAULT_HISTORY_LIMIT, "min_limit": MIN_HISTORY_LIMIT, "max_limit": MAX_HISTORY_LIMIT,
        "file_bytes": file_bytes, "step_bytes": step_bytes,
    }


def step_history(direction, steps, current_data):
    """זז `steps` צעדים אחורה ("undo") או קדימה ("redo") ומחזיר את המצב שצריך לשחזר (None אם אין).
    כל צעד מעביר רשומה מרשימה אחת לשנייה, עם המצב שהיה לפניו - כך אפשר ללכת הלוך ושוב."""
    history = load_history()
    src, dst = ("undo", "redo") if direction == "undo" else ("redo", "undo")
    if steps < 1 or steps > len(history[src]):
        return None
    state = current_data
    for _ in range(steps):
        entry = history[src].pop()
        history[dst].append({
            "snapshot": state,
            "action_name": entry.get("action_name", ""),
            "details": entry.get("details", ""),
            "log_entry_id": entry.get("log_entry_id"),
            "timestamp": entry.get("timestamp", ""),
        })
        state = entry["snapshot"]
    # ההגדרה "כמה פעולות לשמור" לא משתנה בעקבות ביטול/החזרה של פעולה אחרת
    limit = clamp_history_limit(current_data.get("history_limit"))
    state["history_limit"] = limit
    save_history(history, limit)
    return state


class StaleEvent(Exception):
    """האירוע שהבקשה מתייחסת אליו (לפי uid) כבר לא קיים ביום הזה - מישהו אחר שינה את הלוח בינתיים."""


def resolve_item(weekly, it):
    """האינדקס העדכני של אירוע ביום שלו. מזהים לפי uid (קבוע) כשהוא נשלח; index לבדו - רק לתאימות לאחור.
    כך עריכה משני מקומות (או של סוכן) לא פוגעת באירוע הלא נכון גם אם הסדר ברשימה השתנה."""
    events = weekly.get(it.get("day"), [])
    uid = it.get("uid")
    if uid:
        for i, ev in enumerate(events):
            if ev.get("uid") == uid:
                return i
        raise StaleEvent()
    idx = it.get("index")
    if not isinstance(idx, int) or isinstance(idx, bool) or idx < 0 or idx >= len(events):
        raise IndexError("אינדקס לא תקין")
    return idx


# ============================================================
# שינוי "רק להיום": האירוע שומר today_only = {"date": היום, "fields": {שדה: ערך}}. המנוע (main.py) והממשק
# משתמשים בערכים האלה רק בתאריך הזה; למחרת האירוע חוזר לערכים הקבועים, והרשומה נמחקת בשינוי הבא.
# הדפדפן מקבל את אירועי היום כבר עם הערכים של היום, ועם "_base" = הערכים הקבועים של השדות ששונו.
# ============================================================
TODAY_ONLY_FIELDS = ("time", "label", "type", "audio", "volume", "duration_seconds", "loop", "fade_in_s", "fade_out_s",
                     "shuffle", "msg_body", "msg_display", "msg_size", "msg_color", "msg_bg")
TODAY_ONLY_PREFIX = "להיום בלבד: "
TODAY_ONLY_DEFAULTS = {"loop": False, "shuffle": True, "volume": 85}


def today_day_key():
    return date.today().strftime("%A")


def today_only_active(ev):
    """השדות ששונו להיום בלבד (אם השינוי עדיין בתוקף), או {}."""
    ov = ev.get("today_only")
    if isinstance(ov, dict) and ov.get("date") == date.today().isoformat() and isinstance(ov.get("fields"), dict):
        return {k: v for k, v in ov["fields"].items() if k in TODAY_ONLY_FIELDS}
    return {}


def set_today_only(ev, fields):
    if fields:
        ev["today_only"] = {"date": date.today().isoformat(), "fields": fields}
    else:
        ev.pop("today_only", None)


def effective_event(ev):
    """האירוע כפי שהוא היום (עם השינוי להיום בלבד, אם יש)."""
    out = copy.deepcopy(ev)
    out.update(today_only_active(ev))
    return out


def comparable_event(ev):
    out = copy.deepcopy(ev)
    out["time"] = migrate_time(out.get("time", "00:00:00"))
    migrate_fades(out)
    return out


def purge_stale_today_only(data):
    for day in DAY_ORDER:
        for ev in data.get("weekly_schedule", {}).get(day, []):
            if "today_only" in ev and not (day == today_day_key() and today_only_active(ev)):
                ev.pop("today_only", None)
            ev.pop("_base", None)


def apply_today_scope(ev, incoming):
    """שינוי "רק להיום": הערכים הקבועים לא משתנים; מה ששונה מהם נשמר לתאריך של היום."""
    base = comparable_event(ev)
    fields = today_only_active(ev)
    for k in TODAY_ONLY_FIELDS:
        if k in incoming:
            if incoming[k] != base.get(k, TODAY_ONLY_DEFAULTS.get(k)):
                fields[k] = incoming[k]
            else:
                fields.pop(k, None)
    set_today_only(ev, fields)


def keep_today_only_on_permanent(old_ev, new_ev, explicit=None):
    """שינוי קבוע באירוע שיש לו גם שינוי להיום: שדה שהמשתמש לא נגע בו (הגיע עם הערך של היום) נשאר
    עם הערך הקבוע שלו וממשיך להיות "להיום בלבד"; שדה שהמשתמש שינה - נהיה קבוע, והשינוי להיום שלו מתבטל.
    explicit: רשימת השדות שנשלחו במפורש (עדכון מהיר) - אלה תמיד נחשבים שינוי של המשתמש."""
    active = today_only_active(old_ev)
    keep = {}
    for k, v in active.items():
        if explicit is not None:
            if k not in explicit:
                keep[k] = v
        elif k in new_ev and new_ev[k] == v:
            new_ev[k] = old_ev.get(k)
            if new_ev[k] is None:
                new_ev.pop(k, None)
            keep[k] = v
    new_ev.pop("_base", None)
    set_today_only(new_ev, keep)


def public_data(data):
    """עותק של הנתונים לשליחה לדפדפן - בלי ה-hash של סיסמת העריכה, ועם אירועי היום כפי שהם היום."""
    safe = json.loads(json.dumps(data))
    safe.get("permissions", {}).pop("edit_password_hash", None)
    try:
        today = today_day_key()
        for day in DAY_ORDER:
            events = safe.get("weekly_schedule", {}).get(day, [])
            for ev in events:
                active = today_only_active(ev) if day == today else {}
                if active:
                    ev["_base"] = {k: ev.get(k) for k in active}
                    ev.update(active)
                else:
                    ev.pop("today_only", None)
            if day == today:
                events.sort(key=lambda x: x.get("time", ""))
    except Exception as e:
        logging.error(f"שגיאה בהצגת שינוי 'רק להיום': {e}")
    return safe


# ---- תיאור פעולות בעברית להיסטוריה וללוג: "הנמכת עוצמה (85%→60%), שלישי, 09:40 · שיעור 2" ----
ACTION_TITLES = {
    "add_event": "הוספת אירוע", "edit_event": "עריכת אירוע", "quick_edit_event": "עדכון אירוע",
    "quick_edit_events": "עדכון אירוע", "delete_event": "מחיקת אירוע", "duplicate_event": "שכפול אירוע",
    "duplicate_day": "שכפול יום", "replace_audio_all": "החלפת קובץ שמע", "system_status": "מצב מערכת",
    "update_settings": "עדכון הגדרות", "import_excel": "ייבוא Excel", "schedule_save": "שמירת לוח",
    "schedule_load": "טעינת לוח", "undo": "ביטול פעולה", "redo": "החזרת פעולה", "bulk_edit": "שינוי גורף",
    "special_dates": "ימים ללא שמע", "login": "התחברות", "announce": "כריזה", "once_done": "אירוע חד-פעמי", "recording": "הקלטה", "recording_delete": "מחיקת הקלטה", "recording_rename": "שינוי שם הקלטה",
    "view_link_rotate": "החלפת קישור צפייה", "user_import": "ייבוא מורשים", "user_add": "הוספת מורשה", "user_update": "עדכון מורשה", "user_delete": "מחיקת מורשה", "license_activate": "הפעלת רישיון",
    "audio_cut": "חיתוך קטע", "audio_cut_delete": "מחיקת קטע",
}
FIELD_NAMES = {"label": "תיאור", "type": "סוג", "duration_seconds": "משך", "loop": "השמעה חוזרת",
               "fade_in_s": "Fade In", "fade_out_s": "Fade Out", "shuffle": "השמעה אקראית",
               "msg_body": "תוכן ההודעה", "msg_display": "אופן הצגה", "msg_size": "גודל טקסט",
               "msg_color": "צבע טקסט", "msg_bg": "צבע רקע"}


def short_time(t):
    t = str(t or "")
    return t[:5] if t.endswith(":00") else t


def ddmm(iso):
    try:
        y, m, d = str(iso).split("-")
        return f"{d}/{m}"
    except ValueError:
        return str(iso)


def describe_changes(old, new):
    """רשימת שינויים קריאה בין שתי גרסאות של אירוע."""
    out = []
    if old.get("enabled", True) is not False and new.get("enabled", True) is False:
        out.append("השבתת אירוע")
    elif old.get("enabled", True) is False and new.get("enabled", True) is not False:
        out.append("הפעלת אירוע")
    if old.get("skip_date") != new.get("skip_date"):
        out.append(f"השבתה חד-פעמית ({ddmm(new['skip_date'])})" if new.get("skip_date") else "ביטול השבתה חד-פעמית")
    ov, nv = old.get("volume", 85), new.get("volume", 85)
    if ov != nv:
        out.append(f"{'הנמכת' if nv < ov else 'הגברת'} עוצמה ({ov}%→{nv}%)")
    if old.get("time") != new.get("time"):
        out.append(f"שינוי שעה ({short_time(old.get('time'))}→{short_time(new.get('time'))})")
    if str(old.get("audio") or "") != str(new.get("audio") or ""):
        name = os.path.basename(str(new.get("audio") or "").replace("\\", "/").rstrip("/")) or "—"
        out.append(f"החלפת קובץ שמע ({name})")
    other = [FIELD_NAMES[k] for k in FIELD_NAMES if old.get(k) != new.get(k) and not (k == "shuffle" and old.get(k) is None and new.get(k) is True)]
    if other:
        out.append("עדכון " + ", ".join(other))
    return out


def event_ref(days, ev):
    """", שלישי, 09:40 · שיעור 2" """
    names = ", ".join(DAY_HEB[d] for d in DAY_ORDER if d in days)
    return f"{names}, {short_time(ev.get('time'))} · {ev.get('label', '')}"


def mutate(action_name, details, mutator_fn):
    """עוטף כל שינוי: שומר snapshot לפני, מפעיל את השינוי, שומר + רושם ללוג + דוחף להיסטוריית Undo."""
    data = load_data()
    pre_snapshot = json.loads(json.dumps(data))
    purge_stale_today_only(data)        # שינויים "רק להיום" מימים קודמים כבר לא בתוקף - מנקים
    result = mutator_fn(data)
    if callable(details):          # תיאור שמחושב אחרי השינוי (למשל "הנמכת עוצמה 85%→60%")
        details = details()
    save_data(data, log_action=True, action_name=action_name, action_details=details)
    log_entries = read_action_log(limit=1)
    log_id = log_entries[0]["id"] if log_entries else None
    push_undo_snapshot(pre_snapshot, action_name, log_id, details, data.get("history_limit"))
    return result if result is not None else public_data(data)


# ============================================================
# הרשאות (עריכה / צפייה בלבד)
# ============================================================
def request_is_local():
    """הבקשה הגיעה מהמחשב עצמו (חלון הניהול במחשב הצלצולים) ולא ממחשב אחר / טלפון ברשת."""
    return has_request_context() and request.remote_addr in ("127.0.0.1", "::1")


# ============================================================
# מורשי עריכה: לכל אחד שם וסיסמה משלו. "מנהל" מוסיף/מסיר מורשים; "עורך" עורך את הלוח.
# המכסה (ברירת מחדל 5, כולל המנהלים) נקבעת ממרכז הבקרה ומגיעה ברישיון החתום (שדה me), ולכן אי אפשר לשנות אותה במחשב.
# כל השאר - צפייה בלבד, בלי הגבלה.
# כל עוד לא הוגדר אף משתמש: עורכים רק ממחשב הצלצולים עצמו (ומשם יוצרים את חשבון המנהל הראשון).
# ============================================================
DEFAULT_MAX_EDITORS = 5
USER_ROLES = {"admin": "מנהל", "editor": "עורך"}
_users_lock = threading.Lock()


def max_editors():
    try:
        import license_check
        n = int(license_check.current_state().get("max_editors") or DEFAULT_MAX_EDITORS)
        return max(1, n)
    except Exception:
        return DEFAULT_MAX_EDITORS


def load_users():
    try:
        with open(USERS_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)
        users = data.get("users") if isinstance(data, dict) else None
        return [u for u in (users or []) if isinstance(u, dict) and u.get("id") and u.get("name")]
    except FileNotFoundError:
        return []
    except Exception as e:
        logging.error(f"users.json לא קריא ({e})")
        return []


def save_users(users):
    fd, tmp_path = tempfile.mkstemp(dir=BASE_DIR, prefix=".users_", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump({"users": users}, f, ensure_ascii=False, indent=2)
        os.replace(tmp_path, USERS_FILE)
    except Exception:
        if os.path.exists(tmp_path):
            os.remove(tmp_path)
        raise


def migrate_legacy_password():
    """סיסמת עריכה אחת מהגרסה הקודמת -> חשבון "מנהל" עם אותה סיסמה (פעם אחת, בהפעלה)."""
    if os.path.exists(USERS_FILE):
        return
    try:
        data = load_data()
        pw_hash = data.get("permissions", {}).get("edit_password_hash", "")
        if not pw_hash:
            return
        save_users([{"id": uuid.uuid4().hex[:10], "name": "מנהל", "role": "admin", "pw_hash": pw_hash,
                     "pw_ver": 1, "active": True, "created": datetime.now().isoformat(timespec="seconds"),
                     "last_login": None}])
        data["permissions"]["edit_password_hash"] = ""
        save_data(data, log_action=False, action_name="migrate_password")
        append_action_log("user_add", "סיסמת העריכה הקודמת הועברה לחשבון 'מנהל' (שם משתמש: מנהל)")
        logging.info("סיסמת העריכה הקודמת הועברה לחשבון משתמש 'מנהל'")
    except Exception as e:
        logging.error(f"העברת סיסמת העריכה לחשבון משתמש נכשלה: {e}")


def allowed_user_ids(users, limit=None):
    """אילו חשבונות פעילים נכנסים במכסה. אם המכסה ירדה ממרכז הבקרה - קודם המנהלים, ואז לפי ותק."""
    limit = limit or max_editors()
    active = [u for u in users if u.get("active", True)]
    active.sort(key=lambda u: (0 if u.get("role") == "admin" else 1, u.get("created") or ""))
    return {u["id"] for u in active[:limit]}


def current_user():
    if has_request_context() and getattr(g, "remote_user", None):
        return g.remote_user              # פעולה מהאפליקציה: המורשה כבר נבדק ב-api_remote_execute
    if not has_request_context() or not session.get("uid"):
        return None
    users = load_users()
    u = next((x for x in users if x["id"] == session.get("uid")), None)
    if not u or not u.get("active", True) or u.get("pw_ver", 1) != session.get("pw_ver"):
        return None
    if u["id"] not in allowed_user_ids(users):
        return None
    return u


def actor_name():
    if not has_request_context():
        return "מערכת"
    if getattr(g, "remote_actor", None):      # פעולה שהגיעה מהאפליקציה דרך מרכז הבקרה (api_remote_execute)
        return g.remote_actor
    u = current_user()
    if u:
        return u["name"]
    return "מחשב הצלצולים" if request_is_local() else ""


def is_editor():
    if not load_users():
        # עוד לא הוגדרו מורשים: עורכים רק ממחשב הצלצולים עצמו. ממחשב אחר / מטלפון - צפייה בלבד.
        return request_is_local()
    return current_user() is not None


def is_admin():
    if not load_users():
        return request_is_local()
    u = current_user()
    return bool(u and u.get("role") == "admin")


def require_editor():
    if not is_editor():
        return jsonify({"error": "פעולה זו דורשת התחברות של מורשה עריכה"}), 403
    return None


def require_admin():
    if not is_admin():
        return jsonify({"error": "רק מנהל יכול לנהל את מורשי העריכה"}), 403
    return None


# ---- סיסמת עריכה: PBKDF2 עם salt (במקום SHA-256 פשוט). סיסמה ישנה ממשיכה לעבוד ומשודרגת בהתחברות הבאה ----
PBKDF2_ITERATIONS = 120000


def hash_password(password):
    salt = secrets.token_bytes(16)
    digest = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, PBKDF2_ITERATIONS)
    return "pbkdf2$%d$%s$%s" % (PBKDF2_ITERATIONS, salt.hex(), digest.hex())


def verify_password(password, stored):
    """(תקין?, צריך שדרוג לפורמט החדש?)"""
    if not stored:
        return False, False
    if stored.startswith("pbkdf2$"):
        try:
            _, iters, salt_hex, digest_hex = stored.split("$")
            digest = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), bytes.fromhex(salt_hex), int(iters))
            return hmac.compare_digest(digest.hex(), digest_hex), False
        except (ValueError, TypeError):
            return False, False
    legacy = hashlib.sha256(password.encode("utf-8")).hexdigest()
    return hmac.compare_digest(legacy, stored), True


# ---- הגנה מניחוש סיסמה: 5 ניסיונות שגויים מאותה כתובת = נעילה ל-10 דקות ----
LOGIN_MAX_FAILURES, LOGIN_LOCK_SECONDS = 5, 600
_login_failures = {}      # כתובת -> [זמני ניסיונות שגויים]


def login_locked_seconds(addr):
    now = time.time()
    recent = [t for t in _login_failures.get(addr, []) if now - t < LOGIN_LOCK_SECONDS]
    _login_failures[addr] = recent
    if len(recent) >= LOGIN_MAX_FAILURES:
        return int(LOGIN_LOCK_SECONDS - (now - recent[0])) + 1
    return 0


# ============================================================
# קבצי שמע
# ============================================================
def get_audio_files():
    if not os.path.exists(AUDIO_DIR):
        os.makedirs(AUDIO_DIR, exist_ok=True)
    files = [f for f in os.listdir(AUDIO_DIR) if f.lower().endswith((".mp3", ".wav", ".ogg"))]
    return files if files else ["Tune 4.mp3", "Ring 1.mp3"]


def get_audio_output_devices():
    """רשימת התקני פלט שמע אמיתית. המקור הראשי הוא audio_devices.json שנכתב ע"י
    main.py. אם main.py לא רץ עדיין, ננסה sounddevice אם מותקן, ואם לא - רשימת ברירת מחדל."""
    if os.path.exists(AUDIO_DEVICES_FILE):
        try:
            with open(AUDIO_DEVICES_FILE, "r", encoding="utf-8") as f:
                devices = json.load(f)
            if devices:
                return devices
        except Exception as e:
            logging.info(f"שגיאה בקריאת audio_devices.json ({e}).")

    try:
        import sounddevice as sd
        devices = sd.query_devices()
        names = []
        for d in devices:
            if d.get("max_output_channels", 0) > 0:
                name = d.get("name")
                if name and name not in names:
                    names.append(name)
        if names:
            return names
    except Exception as e:
        logging.info(f"לא ניתן לאתר התקני שמע בפועל ({e}) - מציג רשימת ברירת מחדל.")
    return ["ברירת מחדל של המערכת"]


# ============================================================
# ייבוא / ייצוא Excel
# ============================================================
# סדר העמודות בקובץ הייצוא. בייבוא העמודות נקראות לפי השם, כך שהסדר בקובץ המיובא לא משנה
LOOP_COLUMN = "השמעה חוזרת"
# לפי המבנה של Ex_Import\Schedule_Import.xlsx (04/10/2026)
IMPORT_COLUMNS = ["מספר", "תיאור הארוע", "שעת התחלה", "סוג ארוע", "קובץ שמע", "משך השמעה בשניות",
                  LOOP_COLUMN, "עוצמת שמע", 1, 2, 3, 4, 5, 6, 7, "פעיל",
                  "תוכן הודעה", "תצוגת הודעה", "גודל טקסט", "צבע טקסט", "צבע רקע", "השמעה אקראית"]
# עמודות ההודעה (סוג ארוע = Message) - בסוף, כך שקובץ ייבוא ישן בלי העמודות האלה עדיין עובד
# שורת תיאור באנגלית מתחת לכותרות (כמו בקובץ הייבוא). בייבוא היא מזוהה ומדולגת
EXPORT_SUBHEADERS = ["ID", "Text", "(HH:MM:SS)", "Event_type", "file_audio", "duration_seconds",
                     "Loop", "volume", "Sun", "Mon", "Tur", "Wed", "Thur", "Fri", "Sat", "Active",
                     "Message", "board / ticker", "small/normal/large/xlarge", "#RRGGBB", "#RRGGBB", "Shuffle"]
MSG_DISPLAY_IMPORT = {"board": "board", "לוח": "board", "קובייה": "board",
                      "ticker": "ticker", "שורה רצה": "ticker", "רצה": "ticker"}


def _cell_text(v):
    """ערך תא כטקסט. שעה ב-Excel יכולה להגיע כ-time או datetime - ממירים ל-HH:MM:SS."""
    if v is None:
        return ""
    if isinstance(v, datetime):
        return v.strftime("%H:%M:%S")
    if isinstance(v, dtime):
        return v.strftime("%H:%M:%S")
    if isinstance(v, float) and v.is_integer():
        return str(int(v))
    return str(v).strip()


def _cell_bool(v, default=False):
    t = _cell_text(v).lower()
    if t in ("1", "true", "כן", "v", "✓", "yes"):
        return True
    if t in ("0", "false", "לא", "no", ""):
        return default if t == "" else False
    return default


def _cell_int(v, default):
    try:
        return int(float(v)) if v not in (None, "") else default
    except (TypeError, ValueError):
        return default


def _read_rows(file_stream, filename=""):
    """מחזיר רשימת שורות כמילונים לפי שורת הכותרת. xlsx דרך openpyxl (בלי pandas/numpy - חבילה קטנה
    שעובדת גם ב-Windows 7), ו-csv דרך המודול המובנה."""
    if str(filename).lower().endswith(".csv"):
        text = file_stream.read()
        if isinstance(text, bytes):
            text = text.decode("utf-8-sig", errors="replace")
        grid = list(csv.reader(io.StringIO(text)))
    else:
        wb = openpyxl.load_workbook(file_stream, read_only=True, data_only=True)
        grid = [list(r) for r in wb.worksheets[0].iter_rows(values_only=True)]
    if not grid:
        return []
    # כותרות: עמודות הימים הן 1..7 (מספר או טקסט "1"/"1.0")
    headers = [_cell_text(h) for h in grid[0]]
    rows = []
    for raw in grid[1:]:
        if raw is None or all(c in (None, "") for c in raw):
            continue
        rows.append({headers[i]: raw[i] for i in range(min(len(headers), len(raw))) if headers[i]})
    return rows


def parse_import_excel(file_stream, filename=""):
    rows = _read_rows(file_stream, filename)
    # שורה ראשונה שמתארת סוגי נתונים (Text / HH:MM:SS) - מדלגים
    if rows and (_cell_text(rows[0].get('תיאור הארוע')) == 'Text' or
                 'HH:MM:SS' in _cell_text(rows[0].get('שעת התחלה'))):
        rows = rows[1:]

    weekly_schedule = {day: [] for day in DAY_ORDER}
    for row in rows:
        label, start = _cell_text(row.get('תיאור הארוע')), _cell_text(row.get('שעת התחלה'))
        if not label or not start:
            continue
        event = {
            "label": label,
            "time": migrate_time(start),
            "duration_seconds": _cell_int(row.get('משך השמעה בשניות'), 30),
            "audio": _cell_text(row.get('קובץ שמע')) or 'Tune 4.mp3',
            "type": _cell_text(row.get('סוג ארוע')) or 'Bell',
            "volume": _cell_int(row.get('עוצמת שמע'), 85),
            "enabled": bool(_cell_int(row.get('פעיל'), 1)),
            "loop": _cell_bool(row.get(LOOP_COLUMN), False),
            "shuffle": _cell_bool(row.get("השמעה אקראית"), True),
            "uid": uuid.uuid4().hex[:12]
        }
        event["type"] = normalize_type(event["type"])
        if event["type"] == "Message":
            event.update({
                "audio": "",
                "msg_body": _cell_text(row.get("תוכן הודעה")),
                "msg_display": MSG_DISPLAY_IMPORT.get(_cell_text(row.get("תצוגת הודעה")).lower(), "board"),
                "msg_size": _cell_text(row.get("גודל טקסט")).lower(),
                "msg_color": _cell_text(row.get("צבע טקסט")),
                "msg_bg": _cell_text(row.get("צבע רקע")),
            })
            sanitize_message_fields(event)
        for d_idx in range(7):
            if _cell_text(row.get(str(d_idx + 1))) in ['1', '1.0', 'True', 'true']:
                weekly_schedule[DAY_ORDER[d_idx]].append(event.copy())

    for day in DAY_ORDER:
        weekly_schedule[day].sort(key=lambda x: x["time"])
    return weekly_schedule


def build_export_excel(data):
    weekly = data.get("weekly_schedule", {})
    # שורה אחת לכל צירוף זהה של כל השדות, עם סימון הימים שבהם הוא מופיע. אירועים שנבדלים
    # בשדה כלשהו (עוצמה, משך, פעיל וכו') ביום מסוים - מקבלים שורה נפרדת, כדי שלא יאבדו בייבוא חוזר
    all_events = {}
    for day in DAY_ORDER:
        for ev in weekly.get(day, []):
            row = {
                "label": ev.get('label'), "time": ev.get('time'),
                "duration_seconds": ev.get('duration_seconds', 30),
                "audio": ev.get('audio', 'Tune 4.mp3'), "type": ev.get('type', 'Bell'),
                "volume": ev.get('volume', 85), "enabled": ev.get('enabled', True) is not False,
                "loop": bool(ev.get('loop', False)),
                "shuffle": ev.get('shuffle', True) is not False,
            }
            if ev.get("type") == "Message":
                row.update({"audio": "", "msg_body": ev.get("msg_body", ""), "msg_display": ev.get("msg_display", "board"),
                            "msg_size": ev.get("msg_size", "normal"), "msg_color": ev.get("msg_color", ""),
                            "msg_bg": ev.get("msg_bg", "")})
            key = tuple(sorted((k, str(v)) for k, v in row.items()))
            if key not in all_events:
                all_events[key] = dict(row, days={d: 0 for d in range(1, 8)})
            all_events[key]["days"][DAY_ORDER.index(day) + 1] = 1
    all_events = dict(sorted(all_events.items(), key=lambda kv: (kv[1]["time"] or "", str(kv[1]["label"]))))

    wb = openpyxl.Workbook()
    sheet = wb.active
    sheet.title = 'גיליון1'
    sheet.sheet_view.rightToLeft = True
    sheet.append(IMPORT_COLUMNS)
    sheet.append(EXPORT_SUBHEADERS)
    for cell in sheet[1]:
        cell.font = openpyxl.styles.Font(bold=True)
    for cell in sheet[2]:
        cell.font = openpyxl.styles.Font(italic=True, color="666666")
    for idx, ev in enumerate(all_events.values(), 1):
        values = {"מספר": idx, "תיאור הארוע": ev['label'], "שעת התחלה": ev['time'],
                  "משך השמעה בשניות": ev['duration_seconds'], "קובץ שמע": ev['audio'], "סוג ארוע": ev['type'],
                  "עוצמת שמע": ev['volume'], "פעיל": 1 if ev['enabled'] else 0, LOOP_COLUMN: 1 if ev['loop'] else 0,
                  "תוכן הודעה": ev.get("msg_body", ""), "תצוגת הודעה": ev.get("msg_display", ""),
                  "גודל טקסט": ev.get("msg_size", ""), "צבע טקסט": ev.get("msg_color", ""), "צבע רקע": ev.get("msg_bg", ""),
                  "השמעה אקראית": 1 if ev.get("shuffle", True) else 0}
        values.update({d: ev['days'][d] for d in range(1, 8)})
        sheet.append([values[c] for c in IMPORT_COLUMNS])
    output = io.BytesIO()
    wb.save(output)
    output.seek(0)
    return output


# ============================================================
# Static
# ============================================================
@app.route("/")
def index():
    resp = send_from_directory(STATIC_DIR, "index.html")
    resp.headers["Cache-Control"] = "no-store"   # שהחלון תמיד יטען את הגרסה העדכנית של הממשק
    return resp


# ============================================================
# API: סטטוס תצוגה כללי
# ============================================================
@app.route("/api/schedule", methods=["GET"])
def api_get_schedule():
    data = public_data(load_data())
    data["license"] = license_state_public()
    return jsonify(data)


# ============================================================
# API: רישיון (טוקן חתום ממרכז הבקרה - license_check.py)
# ============================================================
def license_state_public():
    try:
        import license_check
        st = license_check.current_state()
        st["customer_code"] = st.get("customer_code") or license_check.configured_customer_code()
        st["has_public_key"] = bool(license_check.public_key())
        st["max_editors"] = int(st.get("max_editors") or DEFAULT_MAX_EDITORS)
        return st
    except Exception as e:
        return {"state": "error", "blocked": False, "level": "warning", "message": "בדיקת הרישיון נכשלה: %s" % e}


@app.route("/api/license", methods=["GET"])
def api_license():
    return jsonify(license_state_public())


@app.route("/api/license/activate", methods=["POST"])
def api_license_activate():
    """קוד הפעלה ידני מהספק - למחשב שלא מגיע למרכז הבקרה."""
    guard = require_editor()
    if guard:
        return guard
    body = request.get_json(force=True, silent=True) or {}
    import license_check
    ok, msg, _ = license_check.install_token(body.get("code") or "", "manual")
    if not ok:
        logging.warning(f"קוד הפעלה נדחה: {msg}")
        return jsonify({"ok": False, "error": msg}), 400
    st = license_state_public()
    append_action_log("license_activate", "הוזן קוד הפעלה: " + st.get("message", ""))
    logging.info(f"קוד הפעלה הותקן: {st.get('message', '')}")
    return jsonify({"ok": True, "license": st})


@app.route("/api/audio-files", methods=["GET"])
def api_audio_files():
    return jsonify(get_audio_files())


@app.route("/api/audio-devices", methods=["GET"])
def api_audio_devices():
    return jsonify(get_audio_output_devices())


@app.route("/api/themes", methods=["GET"])
def api_themes():
    return jsonify(THEME_PRESETS)


# ============================================================
# API: הרשאות
# ============================================================
@app.route("/api/session", methods=["GET"])
def api_session():
    users = load_users()
    u = current_user()
    return jsonify({"role": "editor" if is_editor() else "viewer", "admin": is_admin(),
                    "user": {"id": u["id"], "name": u["name"], "role": u["role"]} if u else None,
                    "users_exist": bool(users), "password_set": bool(users),
                    "local": request_is_local(), "max_editors": max_editors()})


@app.route("/api/login", methods=["POST"])
def api_login():
    body = request.get_json(force=True)
    name = str(body.get("name") or "").strip()
    password = body.get("password", "")
    users = load_users()
    if not users:
        if request_is_local():
            session["role"] = "editor"
            return jsonify({"ok": True, "role": "editor"})
        return jsonify({"ok": False, "error": "עוד לא הוגדרו מורשי עריכה. אפשר לערוך רק ממחשב הצלצולים, "
                                              "ושם יוצרים את חשבון המנהל (הגדרות ← מורשי עריכה)."}), 403
    addr = request.remote_addr or "?"
    wait = login_locked_seconds(addr)
    if wait:
        return jsonify({"ok": False, "error": f"יותר מדי ניסיונות שגויים. נסו שוב בעוד {wait // 60 + 1} דקות."}), 429
    u = next((x for x in users if x["name"].strip().lower() == name.lower()), None)
    good, needs_upgrade = verify_password(password, u["pw_hash"]) if u and u.get("pw_hash") else (False, False)
    if not good:
        _login_failures.setdefault(addr, []).append(time.time())
        logging.warning(f"ניסיון התחברות שגוי מהכתובת {addr} (שם: {name[:40]})")
        return jsonify({"ok": False, "error": "שם משתמש או סיסמה שגויים"}), 401
    if not u.get("active", True):
        return jsonify({"ok": False, "error": "החשבון הושבת. יש לפנות למנהל המערכת במוסד."}), 403
    if u["id"] not in allowed_user_ids(users):
        return jsonify({"ok": False, "error": "מספר מורשי העריכה במוסד גדול מהמכסה ברישיון, והחשבון הזה מעבר לה. "
                                              "יש לפנות למנהל המערכת במוסד."}), 403
    _login_failures.pop(addr, None)
    with _users_lock:
        users = load_users()
        for x in users:
            if x["id"] == u["id"]:
                if needs_upgrade:
                    x["pw_hash"] = hash_password(password)
                x["last_login"] = datetime.now().isoformat(timespec="seconds")
        try:
            save_users(users)
        except Exception as e:
            logging.error(f"עדכון פרטי ההתחברות נכשל: {e}")
    session["role"] = "editor"
    session["uid"], session["pw_ver"] = u["id"], u.get("pw_ver", 1)
    append_action_log("login", f"התחברות: {u['name']} ({USER_ROLES.get(u['role'], u['role'])})")
    return jsonify({"ok": True, "role": "editor", "user": {"name": u["name"], "role": u["role"]}})


@app.route("/api/logout", methods=["POST"])
def api_logout():
    session.pop("uid", None)
    session.pop("pw_ver", None)
    session["role"] = "viewer"
    return jsonify({"ok": True, "role": "viewer"})


# ============================================================
# API: מורשי עריכה
# ============================================================
def _public_user(u, allowed):
    return {"id": u["id"], "name": u["name"], "role": u["role"], "role_name": USER_ROLES.get(u["role"], u["role"]),
            "active": u.get("active", True), "in_quota": u["id"] in allowed,
            "email": u.get("email", ""), "phone": u.get("phone", ""), "has_password": bool(u.get("pw_hash")),
            "created": u.get("created"), "last_login": u.get("last_login")}


# ---- פרטי קשר של מורשה: המייל משמש להתחברות לאפליקציה (קוד חד-פעמי במייל), הטלפון לשימוש עתידי (SMS) ----
_EMAIL_RE = re.compile(r"^[^@\s]{1,64}@[^@\s]{1,190}\.[A-Za-z]{2,24}$")


def _validate_contact(body, users, skip_id=None):
    """(email, phone, error). מייל ייחודי במוסד. טלפון: ספרות בלבד (מותר + בהתחלה)."""
    email = str(body.get("email") or "").strip().lower()
    if email and not _EMAIL_RE.match(email):
        return None, None, "כתובת מייל לא תקינה"
    if email and any((u.get("email") or "").lower() == email and u["id"] != skip_id for u in users):
        return None, None, "כבר קיים מורשה עם המייל הזה"
    raw = str(body.get("phone") or "").strip()
    phone = re.sub(r"[\s\-()]", "", raw)
    if phone and not re.match(r"^\+?\d{7,15}$", phone):
        return None, None, "מספר טלפון לא תקין"
    return email, phone, None


def _users_payload(users):
    allowed = allowed_user_ids(users)
    me = current_user()
    return {"users": [_public_user(u, allowed) for u in users], "max_editors": max_editors(),
            "active_count": sum(1 for u in users if u.get("active", True)), "me": me["id"] if me else None}


def _validate_name(name, users, skip_id=None):
    name = str(name or "").strip()
    if not (2 <= len(name) <= 40):
        return None, "שם משתמש: 2 עד 40 תווים"
    if any(u["name"].strip().lower() == name.lower() and u["id"] != skip_id for u in users):
        return None, "כבר קיים משתמש בשם הזה"
    return name, None


def _validate_password(pw):
    pw = str(pw or "")
    if len(pw) < 6:
        return None, "סיסמה: לפחות 6 תווים"
    if len(pw) > 128:
        return None, "סיסמה ארוכה מדי"
    return pw, None


def _active_admins(users, skip_id=None):
    return [u for u in users if u.get("role") == "admin" and u.get("active", True) and u["id"] != skip_id]


@app.route("/api/users", methods=["GET"])
def api_list_users():
    guard = require_admin()
    if guard:
        return guard
    return jsonify(_users_payload(load_users()))


@app.route("/api/users", methods=["POST"])
def api_add_user():
    """הוספת מורשה. המשתמש הראשון נוצר רק ממחשב הצלצולים, והוא תמיד מנהל."""
    guard = require_admin()
    if guard:
        return guard
    body = request.get_json(force=True)
    with _users_lock:
        users = load_users()
        first = not users
        name, err = _validate_name(body.get("name"), users)
        email, phone, err3 = _validate_contact(body, users)
        pw, err2 = (None, None)
        if body.get("password") or first or not email:
            pw, err2 = _validate_password(body.get("password"))
        if err or err3 or err2:
            return jsonify({"error": err or err3 or err2}), 400
        role = "admin" if first else (body.get("role") if body.get("role") in USER_ROLES else "editor")
        limit = max_editors()
        if sum(1 for u in users if u.get("active", True)) >= limit:
            return jsonify({"error": f"הגעתם למכסת מורשי העריכה ({limit}). כדי להוסיף מורשה יש להשבית או למחוק מורשה קיים, "
                                     f"או לפנות לספק להגדלת המכסה."}), 403
        u = {"id": uuid.uuid4().hex[:10], "name": name, "role": role, "pw_hash": hash_password(pw) if pw else "",
             "pw_ver": 1, "active": True, "email": email, "phone": phone,
             "created": datetime.now().isoformat(timespec="seconds"), "last_login": None}
        users.append(u)
        save_users(users)
    append_action_log("user_add", f"נוסף מורשה עריכה: {name} ({USER_ROLES[role]})")
    if first:          # מי שיצר את החשבון הראשון נשאר מחובר אליו
        session["role"], session["uid"], session["pw_ver"] = "editor", u["id"], 1
    return jsonify(_users_payload(users))


@app.route("/api/users/<uid>", methods=["PATCH"])
def api_update_user(uid):
    """שינוי שם / תפקיד / פעיל / איפוס סיסמה. איפוס סיסמה או השבתה מנתקים את המשתמש מכל המכשירים."""
    guard = require_admin()
    if guard:
        return guard
    body = request.get_json(force=True)
    with _users_lock:
        users = load_users()
        u = next((x for x in users if x["id"] == uid), None)
        if not u:
            return jsonify({"error": "המשתמש לא נמצא"}), 404
        changes = []
        if "name" in body and str(body["name"]).strip() != u["name"]:
            name, err = _validate_name(body["name"], users, skip_id=uid)
            if err:
                return jsonify({"error": err}), 400
            changes.append(f"שם: {u['name']} → {name}")
            u["name"] = name
        if "email" in body or "phone" in body:
            email, phone, err = _validate_contact({"email": body.get("email", u.get("email")),
                                                   "phone": body.get("phone", u.get("phone"))}, users, skip_id=uid)
            if err:
                return jsonify({"error": err}), 400
            if email != (u.get("email") or ""):
                changes.append("מייל")
            if phone != (u.get("phone") or ""):
                changes.append("טלפון")
            if not email and not u.get("pw_hash"):
                return jsonify({"error": "למורשה בלי סיסמה חייב להיות מייל (כדי שיוכל להתחבר מהאפליקציה)"}), 400
            u["email"], u["phone"] = email, phone
        if "role" in body and body["role"] in USER_ROLES and body["role"] != u["role"]:
            if u["role"] == "admin" and not _active_admins(users, skip_id=uid):
                return jsonify({"error": "חייב להישאר לפחות מנהל פעיל אחד"}), 400
            changes.append(f"תפקיד: {USER_ROLES[u['role']]} → {USER_ROLES[body['role']]}")
            u["role"] = body["role"]
        if "active" in body and bool(body["active"]) != u.get("active", True):
            if body["active"]:
                if sum(1 for x in users if x.get("active", True)) >= max_editors():
                    return jsonify({"error": f"הגעתם למכסת מורשי העריכה ({max_editors()})"}), 403
            elif u["role"] == "admin" and not _active_admins(users, skip_id=uid):
                return jsonify({"error": "חייב להישאר לפחות מנהל פעיל אחד"}), 400
            u["active"] = bool(body["active"])
            u["pw_ver"] = u.get("pw_ver", 1) + 1
            changes.append("הופעל" if u["active"] else "הושבת")
        if body.get("password"):
            pw, err = _validate_password(body["password"])
            if err:
                return jsonify({"error": err}), 400
            u["pw_hash"], u["pw_ver"] = hash_password(pw), u.get("pw_ver", 1) + 1
            changes.append("איפוס סיסמה")
        save_users(users)
        me = current_user() is None and session.get("uid") == uid      # שיניתי את הסיסמה של עצמי -> נשארים מחוברים
        if me and not body.get("active") is False:
            session["pw_ver"] = u["pw_ver"]
    if changes:
        append_action_log("user_update", f"עדכון מורשה {u['name']}: " + ", ".join(changes))
    return jsonify(_users_payload(users))


USER_IMPORT_HEADERS = ["שם", "מייל", "טלפון", "הרשאה"]
_ROLE_WORDS = {"מנהל": "admin", "admin": "admin", "עורך": "editor", "editor": "editor", "": "editor"}


@app.route("/api/users/template", methods=["GET"])
def api_users_template():
    """קובץ Excel לדוגמה לייבוא מורשים."""
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "מורשים"
    ws.sheet_view.rightToLeft = True
    ws.append(USER_IMPORT_HEADERS)
    ws.append(["ישראל ישראלי", "israel@example.com", "0501234567", "עורך"])
    for col, w in zip("ABCD", (22, 30, 16, 10)):
        ws.column_dimensions[col].width = w
    out = io.BytesIO()
    wb.save(out)
    out.seek(0)
    return send_file(out, as_attachment=True, download_name="מורשי_עריכה.xlsx",
                     mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")


@app.route("/api/users/import", methods=["POST"])
def api_import_users():
    """ייבוא מורשים מ-Excel / CSV: שם, מייל, טלפון, הרשאה (מנהל/עורך). קיים לפי מייל או שם = עדכון פרטים;
    חדש = נוסף בלי סיסמה (מתחבר מהאפליקציה בקוד במייל). המכסה נשמרת: מעבר לה - לא נוסף, ומדווח."""
    guard = require_admin()
    if guard:
        return guard
    f = request.files.get("file")
    if not f:
        return jsonify({"error": "לא נבחר קובץ"}), 400
    try:
        rows = _read_rows(f.stream, f.filename or "")
    except Exception as e:
        return jsonify({"error": f"לא ניתן לקרוא את הקובץ: {e}"}), 400
    if not rows:
        return jsonify({"error": "הקובץ ריק"}), 400
    head = list(rows[0].keys())
    def col(*names):
        for n in names:
            for h in head:
                if str(h).strip() == n:
                    return h
        return None
    ci = {"name": col("שם", "שם מלא", "name"), "email": col("מייל", "דוא\"ל", "דואל", "email"),
          "phone": col("טלפון", "נייד", "phone"), "role": col("הרשאה", "תפקיד", "role")}
    if ci["name"] is None:
        return jsonify({"error": "חסרה עמודת 'שם' בשורה הראשונה"}), 400
    added, updated, skipped = [], [], []
    with _users_lock:
        users = load_users()
        limit = max_editors()
        for r in rows:
            get = lambda k: (_cell_text(r.get(ci[k])).strip() if ci[k] is not None else "")
            name = get("name")
            if not name:
                continue
            role = _ROLE_WORDS.get(get("role").lower(), "editor")
            email_in = get("email").lower()
            u = next((x for x in users if (email_in and (x.get("email") or "").lower() == email_in)
                      or x["name"].strip().lower() == name.lower()), None)
            ph = get("phone")
            if re.match(r"^[5-9]\d{7,8}$", ph):     # Excel שומר טלפון כמספר ומוחק את ה-0 בהתחלה
                ph = "0" + ph
            email, phone, err = _validate_contact({"email": email_in, "phone": ph}, users,
                                                  skip_id=u["id"] if u else None)
            if err:
                skipped.append(f"{name}: {err}")
                continue
            if u:
                u["email"] = email or u.get("email", "")
                u["phone"] = phone or u.get("phone", "")
                updated.append(name)
                continue
            if not email:
                skipped.append(f"{name}: חסר מייל (בלי מייל אי אפשר להתחבר מהאפליקציה)")
                continue
            nm, err = _validate_name(name, users)
            if err:
                skipped.append(f"{name}: {err}")
                continue
            if sum(1 for x in users if x.get("active", True)) >= limit:
                skipped.append(f"{name}: מעבר למכסת מורשי העריכה ({limit})")
                continue
            users.append({"id": uuid.uuid4().hex[:10], "name": nm, "role": role, "pw_hash": "", "pw_ver": 1,
                          "active": True, "email": email, "phone": phone,
                          "created": datetime.now().isoformat(timespec="seconds"), "last_login": None})
            added.append(nm)
        if not any(u.get("role") == "admin" and u.get("active", True) and u.get("pw_hash") for u in users) and not request_is_local():
            return jsonify({"error": "חייב להישאר מנהל עם סיסמה"}), 400
        save_users(users)
    append_action_log("user_import", f"ייבוא מורשים: נוספו {len(added)}, עודכנו {len(updated)}, דולגו {len(skipped)}")
    out = _users_payload(users)
    out.update(added=added, updated=updated, skipped=skipped)
    return jsonify(out)


@app.route("/api/users/<uid>", methods=["DELETE"])
def api_delete_user(uid):
    guard = require_admin()
    if guard:
        return guard
    with _users_lock:
        users = load_users()
        u = next((x for x in users if x["id"] == uid), None)
        if not u:
            return jsonify({"error": "המשתמש לא נמצא"}), 404
        if u["role"] == "admin" and not _active_admins(users, skip_id=uid):
            return jsonify({"error": "חייב להישאר לפחות מנהל פעיל אחד"}), 400
        users = [x for x in users if x["id"] != uid]
        save_users(users)
    append_action_log("user_delete", f"נמחק מורשה עריכה: {u['name']}")
    return jsonify(_users_payload(users))


@app.route("/api/me/password", methods=["POST"])
def api_change_my_password():
    """כל מורשה יכול להחליף את הסיסמה של עצמו (עם הסיסמה הנוכחית)."""
    u = current_user()
    if not u:
        return jsonify({"error": "יש להתחבר קודם"}), 403
    body = request.get_json(force=True)
    good, _ = verify_password(str(body.get("old") or ""), u["pw_hash"]) if u.get("pw_hash") else (True, False)
    if not good:
        return jsonify({"error": "הסיסמה הנוכחית שגויה"}), 400
    pw, err = _validate_password(body.get("new"))
    if err:
        return jsonify({"error": err}), 400
    with _users_lock:
        users = load_users()
        for x in users:
            if x["id"] == u["id"]:
                x["pw_hash"], x["pw_ver"] = hash_password(pw), x.get("pw_ver", 1) + 1
                session["pw_ver"] = x["pw_ver"]
        save_users(users)
    append_action_log("user_update", f"{u['name']} החליף/ה את הסיסמה שלו/ה")
    return jsonify({"ok": True})


# ============================================================
# API: קישור הצפייה בענן (מורים, תלמידים, הורים). cloud_reporter.py שולח את הלוח וכותב את הקישור ל-logs/board_state.json
# ============================================================
BOARD_STATE_FILE = os.path.join(LOGS_DIR, "board_state.json")
CLOUD_REQUEST_FILE = os.path.join(LOGS_DIR, "cloud_request.json")


@app.route("/api/cloud/view-link", methods=["GET"])
def api_cloud_view_link():
    try:
        with open(BOARD_STATE_FILE, "r", encoding="utf-8") as f:
            st = json.load(f)
    except (OSError, ValueError):
        st = {}
    connected = os.path.exists(os.path.join(BASE_DIR, "cloud_config.json"))
    return jsonify({"view_url": st.get("view_url"), "pushed_at": st.get("pushed_at"), "connected": connected,
                    "rotate_pending": os.path.exists(CLOUD_REQUEST_FILE)})


@app.route("/api/cloud/view-link/rotate", methods=["POST"])
def api_cloud_view_link_rotate():
    """החלפת קישור הצפייה (אם דלף). מתבצע בדיווח הבא למרכז הבקרה, תוך שניות."""
    guard = require_admin()
    if guard:
        return guard
    with open(CLOUD_REQUEST_FILE, "w", encoding="utf-8") as f:
        json.dump({"rotate_view": True, "at": datetime.now().isoformat(timespec="seconds")}, f)
    append_action_log("view_link_rotate", "בקשה להחלפת קישור הצפייה")
    return jsonify({"ok": True})


# ============================================================
# API: אירועים (מוגן בהרשאת עריכה)
# ============================================================
@app.route("/api/event", methods=["POST"])
def api_add_event():
    guard = require_editor()
    if guard:
        return guard
    body = request.get_json(force=True)
    day, event = body.get("day"), body.get("event")
    if day not in DAY_ORDER or not event:
        return jsonify({"error": "בקשה לא תקינה"}), 400
    # days: אפשר להוסיף את אותו אירוע לכמה ימים בבת אחת (פעולה אחת ב-Undo)
    days = [d for d in DAY_ORDER if d in (body.get("days") or [day])]
    if day not in days:
        days.insert(0, day)
    event["time"] = migrate_time(event.get("time", "00:00:00"))
    event["type"] = normalize_type(event.get("type"))
    migrate_fades(event)
    sanitize_message_fields(event)
    event.pop("uid", None)

    event.pop("_base", None)
    event.pop("today_only", None)

    def do(data):
        for d in days:
            ev = copy.deepcopy(event)
            ev["uid"] = uuid.uuid4().hex[:12]
            apply_once(ev, d)
            data["weekly_schedule"][d].append(ev)
            data["weekly_schedule"][d].sort(key=lambda x: x["time"])

    kind = "הוספת הודעה" if event.get("type") == "Message" else "הוספת אירוע"
    if event.get("type") == "Voice":
        kind = "הוספת אירוע קול חד-פעמי" if event.get("once") else "הוספת אירוע קול"
    data = mutate("add_event", f"{kind}, {event_ref(days, event)}", do)
    return jsonify(data)


@app.route("/api/event", methods=["PUT"])
def api_update_event():
    """עריכת אירוע. אפשר גם להחיל את העריכה על אותו אירוע בימים אחרים, בפעולה אחת (וב-Undo אחד):
    also:   [{day, index}] - אותו אירוע בימים אחרים, שיקבל את אותם ערכים (שומר על ה-uid שלו)
    add_days: [day]        - ימים שבהם האירוע עוד לא קיים - יתווסף אליהם עותק
    remove: [{day, index}] - ימים שהוסרו מהסימון - האירוע יימחק מהם
    האינדקסים לפי הלוח לפני השינוי."""
    guard = require_editor()
    if guard:
        return guard
    body = request.get_json(force=True)
    day, index, event = body.get("day"), body.get("index"), body.get("event")
    if day not in DAY_ORDER or (index is None and not body.get("uid")) or not event:
        return jsonify({"error": "בקשה לא תקינה"}), 400
    event["time"] = migrate_time(event.get("time", "00:00:00"))
    event["type"] = normalize_type(event.get("type"))
    migrate_fades(event)
    sanitize_message_fields(event)
    event.pop("_base", None)
    event.pop("today_only", None)
    today_scope = body.get("scope") == "today"
    if today_scope and day != today_day_key():
        return jsonify({"error": "שינוי להיום בלבד אפשרי רק באירועים של היום"}), 400
    also = [] if today_scope else [it for it in (body.get("also") or []) if it.get("day") in DAY_ORDER and it.get("day") != day]
    remove = [] if today_scope else [it for it in (body.get("remove") or []) if it.get("day") in DAY_ORDER and it.get("day") != day]
    add_days = [] if today_scope else [d for d in DAY_ORDER if d in (body.get("add_days") or []) and d != day]

    before = {}

    def do(data):
        weekly = data["weekly_schedule"]
        index = resolve_item(weekly, {"day": day, "index": body.get("index"), "uid": body.get("uid")})
        for it in also + remove:
            it["index"] = resolve_item(weekly, it)
        stored = weekly[day][index]
        before["ev"] = effective_event(stored)
        if today_scope:
            event.pop("once", None)
            apply_today_scope(stored, event)
            before["after"] = effective_event(stored)
            return
        event["uid"] = stored.get("uid") or uuid.uuid4().hex[:12]     # המזהה של אירוע לא משתנה בעריכה
        keep_today_only_on_permanent(stored, event)
        twin_event = copy.deepcopy(event)        # לימים אחרים: הערכים הקבועים, בלי השינוי "להיום בלבד"
        twin_event.pop("today_only", None)
        apply_once(event, day)
        weekly[day][index] = event
        before["after"] = effective_event(event)
        for it in also:
            twin = weekly[it["day"]][it["index"]]
            ev = copy.deepcopy(twin_event)
            apply_once(ev, it["day"])
            ev["uid"] = twin.get("uid") or uuid.uuid4().hex[:12]
            ev.pop("skip_date", None)          # השבתה חד-פעמית שייכת לתאריך של כל יום בנפרד
            if twin.get("skip_date") and ev.get("enabled", True):
                ev["skip_date"] = twin["skip_date"]
            weekly[it["day"]][it["index"]] = ev
        for d in add_days:
            ev = copy.deepcopy(twin_event)
            apply_once(ev, d)
            ev["uid"] = uuid.uuid4().hex[:12]
            ev.pop("skip_date", None)
            weekly[d].append(ev)
        for it in sorted(remove, key=lambda x: -x["index"]):
            del weekly[it["day"]][it["index"]]
        for d in DAY_ORDER:
            weekly[d].sort(key=lambda x: x["time"])

    touched = [day] + [it["day"] for it in also]

    def details():
        changes = describe_changes(before.get("ev", {}), before.get("after", event)) or ["עריכת אירוע"]
        text = f"{TODAY_ONLY_PREFIX if today_scope else ''}{', '.join(changes)}, {event_ref(touched, before.get('ev') or event)}"
        if add_days:
            text += f" · נוסף ל: {', '.join(DAY_HEB[d] for d in DAY_ORDER if d in add_days)}"
        if remove:
            text += f" · נמחק מ: {', '.join(DAY_HEB[it['day']] for it in remove)}"
        return text
    try:
        data = mutate("edit_event", details, do)
    except IndexError:
        return jsonify({"error": "אינדקס לא תקין"}), 404
    return jsonify(data)


@app.route("/api/event/quick", methods=["PATCH"])
def api_quick_update_event():
    """עדכון מהיר בשדה בודד (פעיל/עוצמה/שעה) ישירות מהקובייה - שמירה אוטומטית, ללא מודל."""
    guard = require_editor()
    if guard:
        return guard
    body = request.get_json(force=True)
    day, index, fields = body.get("day"), body.get("index"), body.get("fields", {})
    if day not in DAY_ORDER or (index is None and not body.get("uid")) or not fields:
        return jsonify({"error": "בקשה לא תקינה"}), 400

    desc = {}

    def do(data):
        events = data["weekly_schedule"].get(day, [])
        index = resolve_item(data["weekly_schedule"], {"day": day, "index": body.get("index"), "uid": body.get("uid")})
        old = effective_event(events[index])
        today_scope = body.get("scope") == "today"
        if today_scope and day != today_day_key():
            raise ValueError("שינוי להיום בלבד אפשרי רק באירועים של היום")
        apply_quick_fields(events[index], fields, today_scope)
        changes = describe_changes(old, effective_event(events[index])) or ["ביטול השינוי להיום" if "today_only" in fields else "עדכון"]
        desc["text"] = f"{TODAY_ONLY_PREFIX if today_scope else ''}{', '.join(changes)}, {event_ref([day], old)}"
        events.sort(key=lambda x: x["time"])
        data["weekly_schedule"][day] = events

    try:
        data = mutate("quick_edit_event", lambda: desc.get("text", ""), do)
    except IndexError:
        return jsonify({"error": "אינדקס לא תקין"}), 404
    except ValueError as e:
        return jsonify({"error": str(e)}), 400
    return jsonify(data)


def apply_quick_fields(ev, fields, today_scope=False):
    if "today_only" in fields and not fields["today_only"]:
        ev.pop("today_only", None)             # ביטול השינוי להיום - חזרה לערכים הקבועים
    values = {}
    if "label" in fields:
        values["label"] = str(fields["label"]).strip()[:80]
    if "volume" in fields:
        values["volume"] = max(0, min(100, int(fields["volume"])))
    if "time" in fields:
        values["time"] = migrate_time(fields["time"])
    if "audio" in fields:
        values["audio"] = str(fields["audio"])
    if today_scope:
        apply_today_scope(ev, values)
    elif values:
        keep = {k: v for k, v in today_only_active(ev).items() if k not in values}
        ev.update(values)
        set_today_only(ev, keep)
    if "enabled" in fields:
        ev["enabled"] = bool(fields["enabled"])
    if "skip_date" in fields:
        # השבתה חד-פעמית (להיום / להופעה הקרובה בלבד). None = ביטול ההשבתה החד-פעמית.
        if fields["skip_date"]:
            ev["skip_date"] = str(fields["skip_date"])
        else:
            ev.pop("skip_date", None)


@app.route("/api/events/quick", methods=["PATCH"])
def api_quick_update_many():
    """עדכון מהיר של כמה אירועים בבת אחת (למשל השבתת אותו אירוע בכל ימי השבוע) - פעולה אחת ב-Undo.
    items: [{day, index, fields}] - האינדקסים לפי הלוח לפני השינוי."""
    guard = require_editor()
    if guard:
        return guard
    body = request.get_json(force=True)
    items = body.get("items") or []
    if not items or any(it.get("day") not in DAY_ORDER or (it.get("index") is None and not it.get("uid")) or not it.get("fields") for it in items):
        return jsonify({"error": "בקשה לא תקינה"}), 400
    current = load_data()["weekly_schedule"]
    try:
        first = current[items[0]["day"]][resolve_item(current, items[0])]
    except (IndexError, KeyError, TypeError):
        return jsonify({"error": "אינדקס לא תקין"}), 404
    desc = {}

    def do(data):
        for it in items:
            it["index"] = resolve_item(data["weekly_schedule"], it)
        groups = {}      # אותו שינוי בכמה ימים -> שורה אחת
        for it in items:
            ev = data["weekly_schedule"][it["day"]][it["index"]]
            old = effective_event(ev)
            apply_quick_fields(ev, it["fields"])
            key = ", ".join(describe_changes(old, effective_event(ev)) or ["עדכון"])
            groups.setdefault(key, []).append(it["day"])
        desc["text"] = " | ".join(f"{k}, {event_ref(ds, first)}" for k, ds in groups.items())
        for d in {it["day"] for it in items}:
            data["weekly_schedule"][d].sort(key=lambda x: x["time"])

    try:
        data = mutate("quick_edit_events", lambda: desc.get("text", ""), do)
    except IndexError:
        return jsonify({"error": "אינדקס לא תקין"}), 404
    return jsonify(data)


@app.route("/api/event", methods=["DELETE"])
def api_delete_event():
    """מחיקת אירוע. items: [{day, index}] מוחק את אותו אירוע בכמה ימים בפעולה אחת (וב-Undo אחד)."""
    guard = require_editor()
    if guard:
        return guard
    body = request.get_json(force=True)
    items = body.get("items") or [{"day": body.get("day"), "index": body.get("index"), "uid": body.get("uid")}]
    if any(it.get("day") not in DAY_ORDER or (not isinstance(it.get("index"), int) and not it.get("uid")) for it in items):
        return jsonify({"error": "בקשה לא תקינה"}), 400
    desc = {}

    def do(data):
        weekly = data["weekly_schedule"]
        for it in items:
            it["index"] = resolve_item(weekly, it)
        first = copy.deepcopy(weekly[items[0]["day"]][items[0]["index"]])
        for it in sorted(items, key=lambda x: -x["index"]):
            del weekly[it["day"]][it["index"]]
        kind = "מחיקת הודעה" if first.get("type") == "Message" else "מחיקת אירוע"
        desc["text"] = f"{kind}, {event_ref([it['day'] for it in items], first)}"

    try:
        data = mutate("delete_event", lambda: desc.get("text", ""), do)
    except IndexError:
        return jsonify({"error": "אינדקס לא תקין"}), 404
    return jsonify(data)


@app.route("/api/event/duplicate", methods=["POST"])
def api_duplicate_event():
    """שכפול קוביה בודדת - לאותו יום (ברירת מחדל) או ליום אחר שנבחר."""
    guard = require_editor()
    if guard:
        return guard
    body = request.get_json(force=True)
    day, index = body.get("day"), body.get("index")
    target_day = body.get("target_day", day)
    if day not in DAY_ORDER or target_day not in DAY_ORDER or (index is None and not body.get("uid")):
        return jsonify({"error": "בקשה לא תקינה"}), 400

    def do(data):
        events = data["weekly_schedule"].get(day, [])
        index = resolve_item(data["weekly_schedule"], {"day": day, "index": body.get("index"), "uid": body.get("uid")})
        clone = copy.deepcopy(events[index])
        clone["uid"] = uuid.uuid4().hex[:12]
        clone["label"] = clone.get("label", "") + " (עותק)"
        data["weekly_schedule"][target_day].append(clone)
        data["weekly_schedule"][target_day].sort(key=lambda x: x["time"])
        desc["text"] = f"שכפול אירוע, {event_ref([day], events[index])} → {DAY_HEB[target_day]}"

    desc = {}
    try:
        data = mutate("duplicate_event", lambda: desc.get("text", ""), do)
    except IndexError:
        return jsonify({"error": "אינדקס לא תקין"}), 404
    return jsonify(data)


@app.route("/api/day/duplicate", methods=["POST"])
def api_duplicate_day():
    """שכפול יום שלם אל יום יעד (מחליף את כל האירועים של יום היעד)."""
    guard = require_editor()
    if guard:
        return guard
    body = request.get_json(force=True)
    source_day, target_day = body.get("source_day"), body.get("target_day")
    if source_day not in DAY_ORDER or target_day not in DAY_ORDER:
        return jsonify({"error": "בקשה לא תקינה"}), 400

    def do(data):
        source_events = data["weekly_schedule"].get(source_day, [])
        cloned = []
        for ev in source_events:
            c = copy.deepcopy(ev)
            c["uid"] = uuid.uuid4().hex[:12]
            cloned.append(c)
        cloned.sort(key=lambda x: x["time"])
        data["weekly_schedule"][target_day] = cloned

    data = mutate("duplicate_day", f"שכפול יום, {DAY_HEB[source_day]} → {DAY_HEB[target_day]} (כל האירועים ביום היעד הוחלפו)", do)
    return jsonify(data)


# ============================================================
# API: שינוי גורף - אותו שינוי לכל האירועים / לכל האירועים מסוג מסוים / לכל מי שמנגן קובץ מסוים
# ============================================================
BULK_SCOPES = ("all", "type", "audio")


def _bulk_matches(ev, scope, value):
    if normalize_type(ev.get("type")) == "Message":      # הודעה היא בלי צליל - שינוי גורף חל על אירועי שמע בלבד
        return False
    if scope == "type":
        return normalize_type(ev.get("type")) == normalize_type(value)
    if scope == "audio":
        return str(ev.get("audio") or "") == str(value or "")
    return True


@app.route("/api/events/bulk", methods=["POST"])
def api_bulk_update():
    """scope: "all" | "type" | "audio" (+ value), days: [יום] (ברירת מחדל - כל השבוע),
    fields: volume / enabled / audio / fade_in_s / fade_out_s.  dry_run: true מחזיר רק כמה אירועים יושפעו.
    כל השינוי הוא פעולה אחת ב-Undo."""
    guard = require_editor()
    if guard:
        return guard
    body = request.get_json(force=True)
    scope, value = body.get("scope", "all"), body.get("value")
    days = [d for d in DAY_ORDER if d in (body.get("days") or DAY_ORDER)]
    raw = body.get("fields") or {}
    fields = {}
    try:
        if raw.get("volume") is not None:
            fields["volume"] = max(0, min(100, int(raw["volume"])))
        if raw.get("enabled") is not None:
            fields["enabled"] = bool(raw["enabled"])
        if raw.get("audio"):
            fields["audio"] = str(raw["audio"])
        for k in ("fade_in_s", "fade_out_s"):
            if raw.get(k) is not None:
                fields[k] = max(0.0, min(30.0, float(raw[k])))
    except (TypeError, ValueError):
        return jsonify({"error": "ערך לא תקין"}), 400
    if scope not in BULK_SCOPES or not days or not fields or (scope != "all" and not value):
        return jsonify({"error": "בקשה לא תקינה"}), 400

    weekly_now = load_data()["weekly_schedule"]
    count = sum(1 for d in days for ev in weekly_now[d] if _bulk_matches(ev, scope, value))
    if body.get("dry_run"):
        return jsonify({"count": count})
    if not count:
        return jsonify({"error": "אין אירועים מתאימים"}), 400

    def do(data):
        for d in days:
            for ev in data["weekly_schedule"][d]:
                if _bulk_matches(ev, scope, value):
                    ev.update(fields)

    what = []
    if "volume" in fields:
        what.append(f"עוצמה {fields['volume']}%")
    if "enabled" in fields:
        what.append("הפעלה" if fields["enabled"] else "השבתה")
    if "audio" in fields:
        what.append("קובץ שמע " + (os.path.basename(fields["audio"].replace("\\", "/").rstrip("/")) or fields["audio"]))
    if "fade_in_s" in fields or "fade_out_s" in fields:
        what.append("Fade")
    type_names = {"Bell": "הצלצולים", "Music": "המוסיקה", "Exercise": "התרגילים", "Voice": "אירועי הקול"}
    who = {"all": "כל האירועים", "type": "כל " + type_names.get(normalize_type(value), str(value)),
           "audio": f"כל האירועים עם '{os.path.basename(str(value).replace(chr(92), '/').rstrip('/'))}'"}[scope]
    where = "" if len(days) == 7 else " בימים " + ", ".join(DAY_HEB[d] for d in days)
    data = mutate("bulk_edit", f"שינוי גורף ({', '.join(what)}) ל{who}{where} - {count} אירועים", do)
    return jsonify({"count": count, "data": data})


# ============================================================
# API: ימים ללא שמע (חופשות, חגים, ימים מיוחדים). המנוע לא מנגן בהם את הלוח; צלצול ידני ממשיך לעבוד.
# ============================================================
_ISO_DATE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
MAX_SPECIAL_DATES = 400


def _valid_iso(d):
    if not isinstance(d, str) or not _ISO_DATE.match(d):
        return False
    try:
        date(int(d[:4]), int(d[5:7]), int(d[8:10]))
        return True
    except ValueError:
        return False


@app.route("/api/special-dates", methods=["POST"])
def api_set_special_dates():
    """מחליף את כל הרשימה. items: [{id?, label, date, end_date?}] - טווח כולל משני הצדדים."""
    guard = require_editor()
    if guard:
        return guard
    body = request.get_json(force=True)
    items = body.get("items")
    if not isinstance(items, list) or len(items) > MAX_SPECIAL_DATES:
        return jsonify({"error": "בקשה לא תקינה"}), 400
    clean = []
    for it in items:
        start, end = it.get("date"), it.get("end_date") or it.get("date")
        if not _valid_iso(start) or not _valid_iso(end):
            return jsonify({"error": "תאריך לא תקין"}), 400
        if end < start:
            return jsonify({"error": "תאריך הסיום לפני תאריך ההתחלה"}), 400
        clean.append({"id": str(it.get("id") or uuid.uuid4().hex[:10])[:20],
                      "label": str(it.get("label") or "").strip()[:80] or "יום ללא שמע",
                      "date": start, "end_date": end, "mode": "silent"})
    clean.sort(key=lambda x: (x["date"], x["end_date"]))

    def do(data):
        data["special_dates"] = clean

    data = mutate("special_dates", f"עדכון ימים ללא שמע ({len(clean)} רשומות)", do)
    return jsonify(data)


# ============================================================
# API: החלפת קובץ שמע בכל האירועים שמשתמשים בו (כל השבוע)
# ============================================================
@app.route("/api/audio/usage", methods=["GET"])
def api_audio_usage():
    audio = request.args.get("audio", "")
    data = load_data()
    count = sum(1 for day in DAY_ORDER for ev in data["weekly_schedule"].get(day, []) if ev.get("audio") == audio)
    return jsonify({"audio": audio, "count": count})


def audio_value_exists(value):
    """אותה בדיקה שהמנוע (main.py: resolve_audio_target) עושה: שם קובץ -> תיקיית audio;
    נתיב מלא -> הנתיב עצמו, ואם הוא לא קיים - קובץ/תיקייה באותו שם בתיקיית audio."""
    value = str(value or "").strip()
    if not value:
        return False
    if os.path.isabs(value) or (len(value) > 1 and value[1] == ":"):
        if os.path.exists(value):
            return True
        return os.path.exists(os.path.join(AUDIO_DIR, os.path.basename(value.replace("\\", "/").rstrip("/"))))
    return os.path.exists(os.path.join(AUDIO_DIR, value))


@app.route("/api/audio/missing", methods=["GET"])
def api_audio_missing():
    """ערכי audio בלוח שהמנוע לא ימצא - הממשק מסמן את הקוביות האלה באדום."""
    data = load_data()
    values = {str(ev.get("audio") or "") for day in DAY_ORDER for ev in data["weekly_schedule"].get(day, [])
              if ev.get("type") != "Message"}
    return jsonify({"missing": sorted(v for v in values if not audio_value_exists(v))})


def standard_bell_audio():
    """"הצלצול הסטנדרטי": הקובץ שהכי הרבה אירועי צלצול בלוח משתמשים בו (ושקיים במחשב)."""
    data = load_data()
    counts = {}
    for day in DAY_ORDER:
        for ev in data["weekly_schedule"].get(day, []):
            a = str(ev.get("audio") or "")
            if ev.get("type") == "Bell" and a and audio_value_exists(a):
                counts[a] = counts.get(a, 0) + 1
    if counts:
        return max(counts, key=counts.get)
    files = [f for f in os.listdir(AUDIO_DIR) if f.lower().endswith((".mp3", ".wav", ".ogg"))] if os.path.isdir(AUDIO_DIR) else []
    return "bell_standard.mp3" if "bell_standard.mp3" in files else (files[0] if files else "")


def engine_running():
    try:
        socket.create_connection(("127.0.0.1", ENGINE_LOCK_PORT), timeout=0.5).close()
        return True
    except OSError:
        return False


def test_sound_playing(key="playing"):
    try:
        with open(TEST_STATE_FILE, "r", encoding="utf-8") as f:
            return bool(json.load(f).get(key))
    except Exception:
        return False


def write_test_request(req):
    fd, tmp_path = tempfile.mkstemp(dir=BASE_DIR, prefix=".test_", suffix=".tmp")
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        json.dump(req, f, ensure_ascii=False)
    os.replace(tmp_path, TEST_REQUEST_FILE)


@app.route("/api/test-sound", methods=["GET"])
def api_test_sound_info():
    running = engine_running()
    return jsonify({"standard": standard_bell_audio(), "engine_running": running,
                    "playing": running and test_sound_playing()})


@app.route("/api/test-sound", methods=["POST"])
def api_test_sound():
    """בדיקת צליל: מושמע ע"י מנוע ההשמעה ברמקולים של מחשב הצלצולים (גם כשלוחצים מטלפון)."""
    guard = require_editor()
    if guard:
        return guard
    body = request.get_json(silent=True) or {}
    if body.get("action") == "stop":
        # עצירת הצלצול הידני / הבדיקה שמתנגנים כרגע
        write_test_request({"action": "stop", "ts": datetime.now().timestamp()})
        logging.info("בקשת עצירה לצלצול ידני / בדיקה")
        return jsonify({"ok": True, "stopped": True})
    audio = str(body.get("audio") or "").strip() or standard_bell_audio()
    if not audio:
        return jsonify({"error": "אין קובץ צלצול לבדיקה"}), 404
    if not audio_value_exists(audio):
        return jsonify({"error": f"הקובץ לא נמצא במחשב: {audio}"}), 404
    if not engine_running():
        return jsonify({"error": "מנוע ההשמעה לא פועל - אין מי שינגן. הפעילו את המערכת (start_all.bat)."}), 409
    data = load_data()
    if license_state_public().get("blocked"):
        return jsonify({"error": "הרישיון לא בתוקף - המערכת לא משמיעה צלילים."}), 409
    try:
        volume = max(0, min(100, int(body.get("volume", 85))))
    except (TypeError, ValueError):
        volume = 85
    # גם כשהמערכת מושבתת: ההשבתה עוצרת את הלוח, וצלצול ידני הוא פעולה יזומה
    write_test_request({"action": "play", "audio": audio, "volume": volume, "ts": datetime.now().timestamp()})
    logging.info(f"בקשת בדיקת צליל: {audio} (עוצמה {volume}%)")
    return jsonify({"ok": True, "audio": audio})


# ============================================================
# כריזה: הודעה שמוקלטת מהמיקרופון (בדפדפן) ומושמעת מיד ברמקולים ע"י מנוע ההשמעה, בעדיפות העליונה.
# שני מקורות: חלון הניהול במחשב הצלצולים (POST /api/announce), והאפליקציה דרך מרכז הבקרה (api_remote_execute).
# המבנה מוכן לשידור חי בעתיד: לכל כריזה יש "source" ("clip" = הקלטה; "live" = שידור חי, כשיהיה שרת מתאים),
# וכל המקורות עוברים דרך start_announcement() ואותה בקשה למנוע - כך שחוקי העדיפות וההרשאות נשארים במקום אחד.
# ============================================================
ANNOUNCE_DIR = os.path.join(LOGS_DIR, "announce")
ANNOUNCE_MAX_SECONDS = 30
ANNOUNCE_MIN_SECONDS = 0.5
ANNOUNCE_MAX_BYTES = 3 * 1024 * 1024
ANNOUNCE_DEFAULT_VOLUME = 90
ANNOUNCE_KEEP_SECONDS = 3600          # ההקלטות נמחקות מהמחשב אחרי שעה
ANNOUNCE_SOURCES = ("clip",)          # בעתיד: "live"


def wav_seconds(raw):
    """בודק שזה קובץ WAV תקין (PCM 16 ביט) ומחזיר את אורכו בשניות. None = לא תקין."""
    try:
        with wave.open(io.BytesIO(raw), "rb") as w:
            if w.getsampwidth() != 2 or w.getnchannels() not in (1, 2) or not 8000 <= w.getframerate() <= 48000:
                return None
            return w.getnframes() / float(w.getframerate())
    except Exception:
        return None


def clean_old_announcements():
    try:
        limit = time.time() - ANNOUNCE_KEEP_SECONDS
        for name in os.listdir(ANNOUNCE_DIR):
            path = os.path.join(ANNOUNCE_DIR, name)
            if name.endswith(".wav") and os.path.getmtime(path) < limit:
                os.remove(path)
    except OSError:
        pass


def start_announcement(raw, source="clip"):
    """מקבל הקלטה, בודק, ומבקש מהמנוע להשמיע. מחזיר (תשובה, קוד HTTP). השם שנרשם בלוג: actor_name()."""
    if source not in ANNOUNCE_SOURCES:
        return {"error": "סוג הכריזה הזה עדיין לא נתמך"}, 400
    if not raw or len(raw) > ANNOUNCE_MAX_BYTES:
        return {"error": "ההקלטה ריקה או ארוכה מדי"}, 400
    seconds = wav_seconds(raw)
    if seconds is None:
        return {"error": "ההקלטה לא תקינה"}, 400
    if seconds < ANNOUNCE_MIN_SECONDS:
        return {"error": "ההקלטה קצרה מדי"}, 400
    if seconds > ANNOUNCE_MAX_SECONDS + 2:
        return {"error": f"כריזה מוגבלת ל-{ANNOUNCE_MAX_SECONDS} שניות"}, 400
    if not engine_running():
        return {"error": "מנוע ההשמעה לא פועל - אין מי שישמיע את הכריזה."}, 409
    if license_state_public().get("blocked"):
        return {"error": "הרישיון לא בתוקף - המערכת לא משמיעה צלילים."}, 409
    os.makedirs(ANNOUNCE_DIR, exist_ok=True)
    clean_old_announcements()
    path = os.path.join(ANNOUNCE_DIR, "announce_%s_%s.wav" % (datetime.now().strftime("%Y%m%d_%H%M%S"), uuid.uuid4().hex[:6]))
    with open(path, "wb") as f:
        f.write(raw)
    who = actor_name()
    LAST_ANNOUNCE.update(path=path, seconds=round(seconds, 1), ts=time.time())
    # גם כשהמערכת מושבתת: כריזה היא פעולה יזומה, כמו צלצול ידני
    write_test_request({"action": "announce", "source": source, "audio": path, "volume": ANNOUNCE_DEFAULT_VOLUME,
                        "by": who, "ts": datetime.now().timestamp()})
    append_action_log("announce", f"כריזה ({seconds:.0f} שניות)")
    logging.info(f"בקשת כריזה: {seconds:.1f} שניות, מאת: {who}")
    return {"ok": True, "seconds": round(seconds, 1)}, 200


LAST_ANNOUNCE = {}                   # הכריזה האחרונה - להשמעה חוזרת (כפתור הפליי הירוק, 20 שניות אחרי הכריזה)
ANNOUNCE_REPLAY_WINDOW = 120


def replay_announcement():
    path = LAST_ANNOUNCE.get("path")
    if not path or time.time() - LAST_ANNOUNCE.get("ts", 0) > ANNOUNCE_REPLAY_WINDOW or not os.path.isfile(path):
        return {"error": "אין כריזה אחרונה להשמעה חוזרת"}, 404
    if not engine_running():
        return {"error": "מנוע ההשמעה לא פועל - אין מי שישמיע את הכריזה."}, 409
    if license_state_public().get("blocked"):
        return {"error": "הרישיון לא בתוקף - המערכת לא משמיעה צלילים."}, 409
    who = actor_name()
    LAST_ANNOUNCE["ts"] = time.time()
    write_test_request({"action": "announce", "source": "clip", "audio": path, "volume": ANNOUNCE_DEFAULT_VOLUME,
                        "by": who, "ts": datetime.now().timestamp()})
    append_action_log("announce", f"השמעה חוזרת של הכריזה האחרונה ({LAST_ANNOUNCE.get('seconds', 0):.0f} שניות)")
    logging.info(f"השמעה חוזרת של הכריזה האחרונה, מאת: {who}")
    return {"ok": True, "seconds": LAST_ANNOUNCE.get("seconds", 0)}, 200


def stop_announcement():
    write_test_request({"action": "stop_announce", "ts": datetime.now().timestamp()})
    logging.info("בקשת עצירת כריזה")
    return {"ok": True, "stopped": True}, 200


# ============================================================
# הקלטות שמורות (לאירוע מסוג "קול"): מוקלטות בחלון האירוע ונשמרות בתיקייה audio/Recordings כקובצי WAV,
# כך שאפשר לבחור הקלטה קיימת שוב. באירוע נשמר הנתיב היחסי ("Recordings/שם.wav").
# ============================================================
RECORDINGS_SUBDIR = "Recordings"
RECORDINGS_DIR = os.path.join(AUDIO_DIR, RECORDINGS_SUBDIR)
RECORDING_MAX_SECONDS = 120
RECORDING_MAX_BYTES = 6 * 1024 * 1024
_BAD_FILENAME_CHARS = re.compile(r'[\\/:*?"<>|\x00-\x1f]')


def list_recordings():
    out = []
    try:
        for name in os.listdir(RECORDINGS_DIR):
            path = os.path.join(RECORDINGS_DIR, name)
            if not name.lower().endswith(".wav") or not os.path.isfile(path):
                continue
            try:
                with wave.open(path, "rb") as w:
                    seconds = w.getnframes() / float(w.getframerate())
            except Exception:
                seconds = 0
            out.append({"name": name[:-4], "value": RECORDINGS_SUBDIR + "/" + name, "seconds": round(seconds, 1),
                        "modified": datetime.fromtimestamp(os.path.getmtime(path)).isoformat(timespec="seconds")})
    except OSError:
        pass
    out.sort(key=lambda r: r["modified"], reverse=True)
    return out


@app.route("/api/recordings", methods=["GET"])
def api_recordings():
    return jsonify({"recordings": list_recordings(), "max_seconds": RECORDING_MAX_SECONDS})


@app.route("/api/recordings", methods=["POST"])
def api_save_recording():
    """שמירת הקלטה מהמיקרופון. גוף הבקשה: קובץ WAV. name (בכתובת): שם להקלטה (לא חובה)."""
    guard = require_editor()
    if guard:
        return guard
    if (request.content_length or 0) > RECORDING_MAX_BYTES:
        return jsonify({"error": "ההקלטה ארוכה מדי"}), 413
    resp, code = save_recording_bytes(request.get_data(cache=False), request.args.get("name"))
    return jsonify(resp), code


def save_recording_bytes(raw, name):
    """שומר הקלטה (WAV) בתיקיית ההקלטות. מחזיר (תשובה, קוד). משמש גם את האפליקציה (הודעה מוקלטת מרחוק)."""
    if not raw or len(raw) > RECORDING_MAX_BYTES:
        return {"error": "ההקלטה ריקה או ארוכה מדי"}, 400
    seconds = wav_seconds(raw)
    if seconds is None or seconds < ANNOUNCE_MIN_SECONDS:
        return {"error": "ההקלטה לא תקינה או קצרה מדי"}, 400
    if seconds > RECORDING_MAX_SECONDS + 2:
        return {"error": f"הקלטה מוגבלת ל-{RECORDING_MAX_SECONDS} שניות"}, 400
    base = _BAD_FILENAME_CHARS.sub(" ", str(name or "")).strip(" .")[:50]
    base = (base + " " if base else "הקלטה ") + datetime.now().strftime("%d-%m-%Y %H-%M-%S")
    os.makedirs(RECORDINGS_DIR, exist_ok=True)
    name, n = base + ".wav", 1
    while os.path.exists(os.path.join(RECORDINGS_DIR, name)):
        n += 1
        name = f"{base} ({n}).wav"
    with open(os.path.join(RECORDINGS_DIR, name), "wb") as f:
        f.write(raw)
    append_action_log("recording", f"הקלטה חדשה נשמרה: {name} ({seconds:.0f} שניות)")
    return {"ok": True, "name": name[:-4], "value": RECORDINGS_SUBDIR + "/" + name, "seconds": round(seconds, 1)}, 200


@app.route("/api/recordings/delete", methods=["POST"])
def api_delete_recording():
    """מחיקת הקלטה שמורה. לא מוחקים הקלטה שמשמשת אירוע פעיל (כדי שלא יישאר אירוע בלי צליל)."""
    guard = require_editor()
    if guard:
        return guard
    value = str((request.get_json(silent=True) or {}).get("value") or "").replace("\\", "/")
    name = value[len(RECORDINGS_SUBDIR) + 1:] if value.startswith(RECORDINGS_SUBDIR + "/") else ""
    if not name or "/" in name or name.startswith(".") or not name.lower().endswith(".wav") or _BAD_FILENAME_CHARS.search(name):
        return jsonify({"error": "הקלטה לא תקינה"}), 400
    path = os.path.join(RECORDINGS_DIR, name)
    if not os.path.isfile(path):
        return jsonify({"error": "ההקלטה כבר לא קיימת"}), 404
    data = load_data()
    active = []
    for day in DAY_ORDER:
        for ev in data["weekly_schedule"].get(day, []):
            if os.path.basename(str(ev.get("audio") or "").replace("\\", "/")) == name and ev.get("enabled", True) is not False:
                active.append(f"{DAY_HEB[day]} {short_time(ev.get('time'))} · {ev.get('label', '')}")
    if active:
        more = f" ועוד {len(active) - 3}" if len(active) > 3 else ""
        return jsonify({"error": f"ההקלטה משמשת ב-{len(active)} אירועים פעילים ({', '.join(active[:3])}{more}). "
                                 f"החליפו בהם את ההקלטה, או השביתו / מחקו אותם, ואז אפשר למחוק.", "in_use": len(active)}), 409
    try:
        os.remove(path)
    except OSError as e:
        return jsonify({"error": f"לא ניתן למחוק את הקובץ ({e})"}), 500
    append_action_log("recording_delete", f"הקלטה נמחקה: {name}")
    return jsonify({"ok": True, "recordings": list_recordings()})


@app.route("/api/recordings/rename", methods=["POST"])
def api_rename_recording():
    """שינוי שם של הקלטה שמורה. האירועים שמשתמשים בה מתעדכנים לשם החדש (גם בהיסטוריית הביטול)."""
    guard = require_editor()
    if guard:
        return guard
    body = request.get_json(silent=True) or {}
    value = str(body.get("value") or "").replace("\\", "/")
    old = value[len(RECORDINGS_SUBDIR) + 1:] if value.startswith(RECORDINGS_SUBDIR + "/") else ""
    if not old or "/" in old or old.startswith(".") or not old.lower().endswith(".wav") or _BAD_FILENAME_CHARS.search(old):
        return jsonify({"error": "הקלטה לא תקינה"}), 400
    if not os.path.isfile(os.path.join(RECORDINGS_DIR, old)):
        return jsonify({"error": "ההקלטה כבר לא קיימת"}), 404
    base = _BAD_FILENAME_CHARS.sub(" ", str(body.get("name") or "")).strip(" .")
    base = re.sub(r"\s+", " ", base)[:60]
    if base.lower().endswith(".wav"):
        base = base[:-4].strip(" .")
    if not base:
        return jsonify({"error": "יש להזין שם"}), 400
    new = base + ".wav"
    if new == old:
        return jsonify({"ok": True, "value": value, "name": base, "updated": 0, "recordings": list_recordings()})
    if os.path.exists(os.path.join(RECORDINGS_DIR, new)):
        return jsonify({"error": "כבר קיימת הקלטה בשם הזה"}), 409
    try:
        os.rename(os.path.join(RECORDINGS_DIR, old), os.path.join(RECORDINGS_DIR, new))
    except OSError as e:
        return jsonify({"error": f"לא ניתן לשנות את השם ({e})"}), 500
    new_value = RECORDINGS_SUBDIR + "/" + new

    def uses(a):
        a = str(a or "").replace("\\", "/")
        return os.path.basename(a) == old and "/" + RECORDINGS_SUBDIR + "/" in "/" + a
    data = load_data()
    count = 0
    for day in DAY_ORDER:
        for ev in data["weekly_schedule"].get(day, []):
            if uses(ev.get("audio")):
                ev["audio"] = new_value
                count += 1
            ov = ev.get("today_only")
            if isinstance(ov, dict) and isinstance(ov.get("fields"), dict) and uses(ov["fields"].get("audio")):
                ov["fields"]["audio"] = new_value
                count += 1
    if count:
        save_data(data, log_action=False)
    try:      # גם בהיסטוריה, כדי שביטול פעולה לא יחזיר שם של קובץ שכבר לא קיים
        with open(UNDO_STACK_FILE, "r", encoding="utf-8") as f:
            raw = f.read()
        fixed = raw.replace(json.dumps(value, ensure_ascii=False)[1:-1], json.dumps(new_value, ensure_ascii=False)[1:-1])
        if fixed != raw:
            with open(UNDO_STACK_FILE, "w", encoding="utf-8") as f:
                f.write(fixed)
    except OSError:
        pass
    append_action_log("recording_rename", f"שינוי שם הקלטה: {old[:-4]} ← {base}" + (f" (עודכן ב-{count} אירועים)" if count else ""))
    return jsonify({"ok": True, "value": new_value, "name": base, "updated": count, "recordings": list_recordings()})


@app.route("/api/audio-device/state", methods=["GET"])
def api_audio_device_state():
    """מה מנוע ההשמעה משמיע בפועל (main.py כותב: ההתקן שנבחר, ההתקן בשימוש, והסבר אם עבר אוטומטית)."""
    try:
        with open(os.path.join(BASE_DIR, "audio_device_state.json"), "r", encoding="utf-8") as f:
            return jsonify(json.load(f))
    except Exception:
        return jsonify({})


@app.route("/api/announce", methods=["GET"])
def api_announce_info():
    running = engine_running()
    return jsonify({"engine_running": running, "announcing": running and test_sound_playing("announcing"),
                    "max_seconds": ANNOUNCE_MAX_SECONDS, "sources": list(ANNOUNCE_SOURCES)})


@app.route("/api/announce", methods=["POST"])
def api_announce():
    """גוף הבקשה: קובץ WAV (audio/wav). או JSON {"action": "stop"} לעצירת כריזה שמתנגנת."""
    guard = require_editor()
    if guard:
        return guard
    if request.is_json:
        action = (request.get_json(silent=True) or {}).get("action")
        if action in ("stop", "replay"):
            resp, code = stop_announcement() if action == "stop" else replay_announcement()
            return jsonify(resp), code
        return jsonify({"error": "בקשה לא תקינה"}), 400
    if (request.content_length or 0) > ANNOUNCE_MAX_BYTES:
        return jsonify({"error": "ההקלטה ארוכה מדי"}), 413
    resp, code = start_announcement(request.get_data(cache=False))
    return jsonify(resp), code


# ============================================================
# פעולות מהאפליקציה (דרך מרכז הבקרה): cloud_reporter.py אוסף את הבקשה מהאתר ומעביר אותה לכאן.
# מתקבל רק מהמחשב עצמו ועם מפתח מקומי (נגזר מ-session_secret.key), ובודקים שוב שהמורשה עדיין מורשה:
# קיים, פעיל, בתוך המכסה, ובאותה גרסה (pw_ver) שהאתר מכיר - כך שהשבתה או מחיקה כאן חוסמות מיד גם את האפליקציה.
# ============================================================
def remote_execute_key():
    return hmac.new(str(app.secret_key).encode("utf-8"), b"etratzon-remote-execute", hashlib.sha256).hexdigest()


def remote_editor(info):
    info = info if isinstance(info, dict) else {}
    users = load_users()
    u = next((x for x in users if x["id"] == str(info.get("id") or "")), None)
    if not u or not u.get("active", True) or not u.get("email"):
        return None
    if u["id"] not in allowed_user_ids(users) or str(u.get("pw_ver", 1)) != str(info.get("v", 1)):
        return None
    return u


def _call_view(view, method, path, body):
    """מפעיל את אותה נקודת קצה שמשמשת את חלון הניהול (אותן בדיקות, אותו Undo ואותו לוג), בשם המורשה מהאפליקציה."""
    with app.test_request_context(path, method=method, json=body, environ_base={"REMOTE_ADDR": "127.0.0.1"}):
        try:
            rv = view()
        except StaleEvent:
            return {"error": "האירוע השתנה או נמחק בינתיים במחשב בית הספר. הלוח יתרענן - נסו שוב."}, 409
        except (IndexError, KeyError, ValueError, TypeError):
            return {"error": "הבקשה לא תקינה"}, 400
        resp = app.make_response(rv)
        data = resp.get_json(silent=True) or {}
        if resp.status_code >= 400:
            return {"error": data.get("error") or "הפעולה נכשלה במחשב בית הספר"}, resp.status_code
        return {"ok": True}, resp.status_code


_TIME_RE = re.compile(r"^\d{1,2}:\d{2}(:\d{2})?$")
REMOTE_EVENT_FIELDS = ("time", "enabled", "skip_date", "today_only", "label", "audio", "volume")


def _remote_audio_value(v):
    """קובץ / תיקייה מתוך תיקיית audio בלבד (שם יחסי, בלי נתיב מלא ובלי יציאה מהתיקייה), שקיים במחשב."""
    v = str(v or "").replace("\\", "/").strip()
    parts = v.split("/")
    if not v or v.startswith("/") or ":" in v or ".." in parts or any(not x for x in parts) or not audio_value_exists(v):
        return None
    return v


def _remote_fields(fields):
    """רק השדות שמותר לשנות מהאפליקציה. skip_date: "today" = היום (לפי השעון של מחשב בית הספר), או ריק = ביטול."""
    fields = fields if isinstance(fields, dict) else {}
    out = {}
    for k in REMOTE_EVENT_FIELDS:
        if k not in fields:
            continue
        v = fields[k]
        if k == "time":
            if not _TIME_RE.match(str(v or "")):
                raise ValueError("שעה לא תקינה")
            v = migrate_time(str(v))
        elif k == "enabled":
            v = bool(v)
        elif k == "skip_date":
            if v not in ("today", None, ""):
                raise ValueError("בקשה לא תקינה")
            v = date.today().isoformat() if v == "today" else None
        elif k == "today_only":
            v = None
        elif k == "label":
            v = str(v or "").strip()
            if not v or len(v) > 80:
                raise ValueError("תיאור לא תקין (עד 80 תווים)")
        elif k == "audio":
            v = _remote_audio_value(v)
            if not v:
                raise ValueError("הקובץ לא נמצא במחשב בית הספר")
        elif k == "volume":
            try:
                v = int(v)
            except (TypeError, ValueError):
                raise ValueError("עוצמה לא תקינה")
            if not 0 <= v <= 100:
                raise ValueError("עוצמה לא תקינה")
        out[k] = v
    if not out:
        raise ValueError("בקשה לא תקינה")
    return out


def _remote_event_quick(body):
    try:
        fields = _remote_fields(body.get("fields"))
    except ValueError as e:
        return {"error": str(e)}, 400
    req = {"day": body.get("day"), "uid": str(body.get("uid") or ""), "fields": fields}
    if body.get("scope") == "today":
        req["scope"] = "today"
    if not req["uid"]:
        return {"error": "בקשה לא תקינה"}, 400
    return _call_view(api_quick_update_event, "PATCH", "/api/event/quick", req)


def _remote_events_quick(body):
    items = body.get("items")
    if not isinstance(items, list) or not 1 <= len(items) <= 7:
        return {"error": "בקשה לא תקינה"}, 400
    try:
        clean = [{"day": it.get("day"), "uid": str(it.get("uid") or ""), "fields": _remote_fields(it.get("fields"))}
                 for it in items if isinstance(it, dict)]
    except ValueError as e:
        return {"error": str(e)}, 400
    if len(clean) != len(items) or any(not c["uid"] for c in clean):
        return {"error": "בקשה לא תקינה"}, 400
    return _call_view(api_quick_update_many, "PATCH", "/api/events/quick", {"items": clean})


def _remote_system(body):
    if body.get("mode") not in ("enabled", "today", "indefinite"):
        return {"error": "בקשה לא תקינה"}, 400
    return _call_view(api_set_system, "POST", "/api/system", {"mode": body["mode"]})


def _remote_silent_add(body):
    start = str(body.get("date") or "")
    if start == "today":
        start = date.today().isoformat()
    elif start == "tomorrow":
        start = (date.today() + timedelta(days=1)).isoformat()
    end = str(body.get("end_date") or start)
    if not _valid_iso(start) or not _valid_iso(end):
        return {"error": "תאריך לא תקין"}, 400
    items = list(load_data().get("special_dates") or [])
    items.append({"label": str(body.get("label") or "").strip()[:80] or "יום ללא צלצולים", "date": start, "end_date": end})
    return _call_view(api_set_special_dates, "POST", "/api/special-dates", {"items": items})


def _remote_silent_remove(body):
    items = list(load_data().get("special_dates") or [])
    keep = [it for it in items if str(it.get("id")) != str(body.get("sid") or "")]
    if len(keep) == len(items):
        return {"error": "היום הזה כבר לא ברשימה"}, 404
    return _call_view(api_set_special_dates, "POST", "/api/special-dates", {"items": keep})


def _remote_voice_add(body):
    """הודעה מוקלטת מהאפליקציה: שומרים את ההקלטה (כמו בחלון האירוע) ומוסיפים אירוע "קול"."""
    days = [d for d in DAY_ORDER if d in (body.get("days") or [])]
    t = str(body.get("time") or "")
    if not days or not _TIME_RE.match(t):
        return {"error": "יש לבחור יום ושעה"}, 400
    label = str(body.get("label") or "").strip()[:80] or "הודעה מוקלטת"
    if body.get("audio") and not body.get("audio_b64"):
        # הקלטה שמורה (נבחרה ברשימה באפליקציה)
        value = _remote_audio_value(body.get("audio"))
        if not value or not value.startswith(RECORDINGS_SUBDIR + "/") or not value.lower().endswith(".wav"):
            return {"error": "ההקלטה השמורה כבר לא קיימת במחשב בית הספר"}, 404
        try:
            with wave.open(os.path.join(AUDIO_DIR, *value.split("/")), "rb") as w:
                seconds = w.getnframes() / float(w.getframerate())
        except Exception:
            return {"error": "ההקלטה השמורה לא תקינה"}, 400
        saved = {"value": value, "seconds": seconds}
    else:
        try:
            raw = base64.b64decode(body.get("audio_b64") or "", validate=True)
        except Exception:
            return {"error": "ההקלטה לא תקינה"}, 400
        saved, code = save_recording_bytes(raw, label)
        if code != 200:
            return saved, code
    event = {"time": migrate_time(t), "label": label, "type": "Voice", "audio": saved["value"],
             "volume": max(0, min(100, int(body.get("volume") or 90))), "duration_seconds": int(math.ceil(saved["seconds"])) + 1,
             "enabled": True, "loop": False, "fade_in_s": 0, "fade_out_s": 0, "once": bool(body.get("once"))}
    return _call_view(api_add_event, "POST", "/api/event", {"day": days[0], "days": days, "event": event})


REMOTE_ADD_TYPES = ("Bell", "Music", "Exercise", "Message")


def _remote_event_add(body):
    """הוספת אירוע מהאפליקציה (צלצול, מוסיקה, תרגיל, הודעה כתובה). אירוע קול: voice_add."""
    t = str(body.get("type") or "")
    days = [d for d in DAY_ORDER if d in (body.get("days") or [])]
    tm = str(body.get("time") or "")
    if t not in REMOTE_ADD_TYPES or not days or not _TIME_RE.match(tm):
        return {"error": "יש לבחור סוג, יום ושעה"}, 400
    label = str(body.get("label") or "").strip()[:80] or {"Bell": "צלצול", "Music": "מוסיקה", "Exercise": "תרגיל", "Message": "הודעה"}[t]
    ev = {"time": migrate_time(tm), "label": label, "type": t, "enabled": True}
    if t == "Message":
        ev.update(duration_seconds=60, msg_body=str(body.get("msg_body") or "")[:2000],
                  msg_display="ticker" if body.get("msg_display") == "ticker" else "board")
    else:
        audio = _remote_audio_value(body.get("audio"))
        if not audio:
            return {"error": "יש לבחור קובץ שמע שקיים במחשב בית הספר"}, 400
        try:
            vol = int(body.get("volume", 85))
            dur = int(body.get("duration_seconds") or 0)
        except (TypeError, ValueError):
            return {"error": "בקשה לא תקינה"}, 400
        if not 0 <= vol <= 100 or not 1 <= dur <= 4 * 3600:
            return {"error": "עוצמה או משך לא תקינים"}, 400
        ev.update(audio=audio, volume=vol, duration_seconds=dur, loop=t == "Music", shuffle=True)
    return _call_view(api_add_event, "POST", "/api/event", {"day": days[0], "days": days, "event": ev})


def _remote_announce(body):
    try:
        raw = base64.b64decode(body.get("audio_b64") or "", validate=True)
    except Exception:
        return {"error": "ההקלטה לא תקינה"}, 400
    return start_announcement(raw, source=str(body.get("source") or "clip"))


REMOTE_ACTIONS = {
    "announce": _remote_announce,
    "announce_stop": lambda body: stop_announcement(),
    "announce_replay": lambda body: replay_announcement(),
    "event_add": _remote_event_add,
    "system": _remote_system,
    "event_quick": _remote_event_quick,
    "events_quick": _remote_events_quick,
    "silent_day_add": _remote_silent_add,
    "silent_day_remove": _remote_silent_remove,
    "test_sound": lambda body: _call_view(api_test_sound, "POST", "/api/test-sound", {}),
    "test_sound_stop": lambda body: _call_view(api_test_sound, "POST", "/api/test-sound", {"action": "stop"}),
    "voice_add": _remote_voice_add,
}


@app.route("/api/remote/execute", methods=["POST"])
def api_remote_execute():
    if not request_is_local() or not hmac.compare_digest(request.headers.get("X-Remote-Key", ""), remote_execute_key()):
        return jsonify({"error": "לא מורשה"}), 403
    body = request.get_json(force=True, silent=True) or {}
    user = remote_editor(body.get("editor"))
    if not user:
        return jsonify({"error": "המורשה כבר לא רשום כמורשה עריכה פעיל במחשב בית הספר"}), 403
    handler = REMOTE_ACTIONS.get(str(body.get("action") or ""))
    if not handler:
        return jsonify({"error": "הפעולה לא נתמכת בגרסה שמותקנת במחשב בית הספר"}), 400
    g.remote_actor = "%s (מהאפליקציה)" % user["name"]
    g.remote_user = user
    try:
        resp, code = handler(body)
    except Exception as e:
        logging.exception(f"פעולה מהאפליקציה נכשלה: {e}")
        resp, code = {"error": "הפעולה נכשלה במחשב בית הספר"}, 500
    return jsonify(resp), code


@app.route("/api/audio/replace", methods=["POST"])
def api_audio_replace():
    guard = require_editor()
    if guard:
        return guard
    body = request.get_json(force=True)
    old, new = body.get("old", ""), body.get("new", "")
    if not new:
        return jsonify({"error": "לא נבחר קובץ חדש"}), 400
    counter = {"n": 0}

    def do(data):
        for day in DAY_ORDER:
            for ev in data["weekly_schedule"].get(day, []):
                if ev.get("audio") == old:
                    ev["audio"] = new
                    counter["n"] += 1

    data = mutate("replace_audio_all", f"'{old}' הוחלף ב-'{new}' בכל האירועים", do)
    return jsonify({"replaced": counter["n"], "data": data})


# ============================================================
# API: עיון בקבצים ותיקיות במחשב שמריץ את השרת (כפתור Browse)
# דפדפן לא יכול להחזיר נתיב אמיתי, ולכן השרת מציג את מבנה התיקיות בעצמו.
# ============================================================
AUDIO_EXTENSIONS = (".mp3", ".wav", ".ogg")


def list_roots():
    if os.name == "nt":
        # GetLogicalDrives מחזיר את הכוננים בלי לגשת אליהם (בלי השהיות של כונן ריק / כונן רשת מנותק)
        try:
            import ctypes
            import string
            mask = ctypes.windll.kernel32.GetLogicalDrives()
            return [f"{letter}:\\" for i, letter in enumerate(string.ascii_uppercase) if mask & (1 << i)]
        except Exception:
            return ["C:\\", "D:\\"]
    return ["/"]


def to_stored_audio_value(path):
    """קובץ שנמצא ישירות בתיקיית audio נשמר בשמו בלבד (כמו עד היום); כל נתיב אחר נשמר מלא."""
    abs_path = os.path.abspath(path)
    same_dir = os.path.normcase(os.path.dirname(abs_path)) == os.path.normcase(os.path.abspath(AUDIO_DIR))
    if os.path.isfile(abs_path) and same_dir:
        return os.path.basename(abs_path)
    return abs_path


@app.route("/api/browse", methods=["GET"])
def api_browse():
    guard = require_editor()
    if guard:
        return guard
    path = request.args.get("path") or os.path.abspath(AUDIO_DIR)
    path = os.path.abspath(path)
    if not os.path.isdir(path):
        return jsonify({"error": f"התיקייה לא נמצאה: {path}"}), 404
    dirs, files = [], []
    try:
        names = sorted(os.listdir(path), key=str.lower)
    except PermissionError:
        return jsonify({"error": "אין הרשאת גישה לתיקייה זו"}), 403
    except OSError as e:
        return jsonify({"error": f"לא ניתן לקרוא את התיקייה: {e}"}), 400
    for name in names:
        if name.startswith(".") or name.startswith("$") or name == "System Volume Information":
            continue
        full = os.path.join(path, name)
        try:
            if os.path.isdir(full):
                dirs.append(name)
            elif name.lower().endswith(AUDIO_EXTENSIONS):
                files.append(name)
        except OSError:
            continue
    parent = os.path.dirname(path)
    return jsonify({
        "path": path,
        "parent": parent if parent != path else None,
        "dirs": dirs,
        "files": files,
        "roots": list_roots(),
        "audio_dir": os.path.abspath(AUDIO_DIR),
    })


@app.route("/api/browse/resolve", methods=["POST"])
def api_browse_resolve():
    """ממיר נתיב שנבחר לערך שנשמר בשדה audio."""
    guard = require_editor()
    if guard:
        return guard
    body = request.get_json(force=True)
    return jsonify({"value": to_stored_audio_value(body.get("path", ""))})


# ============================================================
# עורך השיר: חיתוך קטע מתוך קובץ שמע (audio/Clips)
# הדפדפן מציג את גרף הגלים, מסמן התחלה וסיום ומשמיע את הקטע; השרת מבצע את החיתוך עצמו
# בהעתקת פריימים (MP3) או דגימות (WAV) - בלי קידוד מחדש, בלי ספריות חדשות ובלי לגעת במנוע.
# ה-Fade לא נשרף לקובץ: המנוע עושה אותו לפי fade_in_s / fade_out_s של האירוע.
# ============================================================
CLIPS_SUBDIR = "Clips"
CLIPS_DIR = os.path.join(AUDIO_DIR, CLIPS_SUBDIR)


def audio_value_path(value):
    """נתיב מלא לקובץ שמע לפי ערך שדה audio - אותו פענוח שהמנוע עושה. None אם אינו קובץ קיים."""
    value = str(value or "").strip()
    if not value:
        return None
    if os.path.isabs(value) or (len(value) > 1 and value[1] == ":"):
        if os.path.isfile(value):
            return os.path.abspath(value)
        local = os.path.join(AUDIO_DIR, os.path.basename(value.replace("\\", "/").rstrip("/")))
        return os.path.abspath(local) if os.path.isfile(local) else None
    if ".." in value.replace("\\", "/").split("/"):
        return None                        # לא יוצאים מתיקיית audio דרך נתיב יחסי
    path = os.path.join(AUDIO_DIR, value)
    return os.path.abspath(path) if os.path.isfile(path) else None


def list_clips():
    out = []
    try:
        for name in sorted(os.listdir(CLIPS_DIR), key=str.lower):
            path = os.path.join(CLIPS_DIR, name)
            if not name.lower().endswith(AUDIO_EXTENSIONS) or not os.path.isfile(path):
                continue
            out.append({"name": os.path.splitext(name)[0], "value": CLIPS_SUBDIR + "/" + name,
                        "seconds": audio_trim.probe(path)["seconds"],
                        "modified": datetime.fromtimestamp(os.path.getmtime(path)).isoformat(timespec="seconds")})
    except OSError:
        pass
    out.sort(key=lambda c: c["modified"], reverse=True)
    return out


@app.route("/api/audio/raw", methods=["GET"])
def api_audio_raw():
    """הגשת קובץ שמע לדפדפן (לגרף הגלים ולהאזנה בעורך). עורכים בלבד."""
    guard = require_editor()
    if guard:
        return guard
    path = audio_value_path(request.args.get("v"))
    if not path or not path.lower().endswith(AUDIO_EXTENSIONS):
        return jsonify({"error": "הקובץ לא נמצא במחשב"}), 404
    return send_file(path, conditional=True)


@app.route("/api/audio/probe", methods=["GET"])
def api_audio_probe():
    """אורך קובץ השמע בשניות - גם כשהדפדפן לא מצליח לפענח אותו."""
    guard = require_editor()
    if guard:
        return guard
    path = audio_value_path(request.args.get("v"))
    if not path:
        return jsonify({"error": "הקובץ לא נמצא במחשב"}), 404
    info = audio_trim.probe(path)
    info["name"] = os.path.basename(path)
    info["bytes"] = os.path.getsize(path)
    info["trimmable"] = path.lower().endswith((".mp3", ".wav"))
    return jsonify(info)


@app.route("/api/audio/clips", methods=["GET"])
def api_audio_clips():
    return jsonify({"clips": list_clips(), "max_seconds": audio_trim.MAX_CLIP_SECONDS})


@app.route("/api/audio/cut", methods=["POST"])
def api_audio_cut():
    """חיתוך קטע: {source, start, end, name}. הקטע נשמר כקובץ חדש ב-audio/Clips והמקור לא משתנה."""
    guard = require_editor()
    if guard:
        return guard
    body = request.get_json(silent=True) or {}
    src = audio_value_path(body.get("source"))
    if not src:
        return jsonify({"error": "קובץ המקור לא נמצא במחשב"}), 404
    try:
        start = float(body.get("start") or 0)
        end = float(body.get("end") or 0)
    except (TypeError, ValueError):
        return jsonify({"error": "נקודות ההתחלה והסיום לא תקינות"}), 400
    ext = os.path.splitext(src)[1].lower()
    base = _BAD_FILENAME_CHARS.sub(" ", str(body.get("name") or "")).strip(" .")
    base = re.sub(r"\s+", " ", base)[:60]
    if base.lower().endswith(ext):
        base = base[:-len(ext)].strip(" .")
    if not base:
        base = "%s (%s עד %s)" % (os.path.splitext(os.path.basename(src))[0][:30],
                                  clip_stamp(start), clip_stamp(end))
    os.makedirs(CLIPS_DIR, exist_ok=True)
    name, n = base + ext, 1
    while os.path.exists(os.path.join(CLIPS_DIR, name)):
        n += 1
        name = "%s (%d)%s" % (base, n, ext)
    dst = os.path.join(CLIPS_DIR, name)
    try:
        seconds = audio_trim.trim(src, dst, start, end)
    except audio_trim.TrimError as e:
        return jsonify({"error": str(e)}), 400
    except Exception as e:
        logging.info("שגיאה בחיתוך קטע מ-%s: %s" % (src, e))
        try:
            os.remove(dst)
        except OSError:
            pass
        return jsonify({"error": "החיתוך נכשל (%s)" % e}), 500
    value = CLIPS_SUBDIR + "/" + name
    append_action_log("audio_cut", "קטע חדש נחתך מ-'%s' (%s עד %s, %.1f שניות) ונשמר כ-'%s'"
                      % (os.path.basename(src), clip_stamp(start), clip_stamp(end), seconds, name))
    logging.info("חיתוך קטע: %s [%s-%s] -> %s (%.1f שנ'), מאת: %s"
                 % (src, clip_stamp(start), clip_stamp(end), value, seconds, actor_name()))
    return jsonify({"ok": True, "value": value, "name": os.path.splitext(name)[0],
                    "seconds": round(seconds, 2), "clips": list_clips()})


def clip_stamp(seconds):
    """0.00 / 1.12 - חותמת זמן לשם קובץ (בלי נקודתיים, שאסורות בשם קובץ ב-Windows)."""
    seconds = max(0, int(round(float(seconds or 0))))
    return "%d.%02d" % (seconds // 60, seconds % 60)


@app.route("/api/audio/clips/delete", methods=["POST"])
def api_delete_clip():
    """מחיקת קטע שנחתך. לא מוחקים קטע שמשמש אירוע פעיל."""
    guard = require_editor()
    if guard:
        return guard
    value = str((request.get_json(silent=True) or {}).get("value") or "").replace("\\", "/")
    name = value[len(CLIPS_SUBDIR) + 1:] if value.startswith(CLIPS_SUBDIR + "/") else ""
    if not name or "/" in name or name.startswith(".") or not name.lower().endswith(AUDIO_EXTENSIONS) \
            or _BAD_FILENAME_CHARS.search(name):
        return jsonify({"error": "קטע לא תקין"}), 400
    path = os.path.join(CLIPS_DIR, name)
    if not os.path.isfile(path):
        return jsonify({"error": "הקטע כבר לא קיים"}), 404
    data = load_data()
    active = []
    for day in DAY_ORDER:
        for ev in data["weekly_schedule"].get(day, []):
            if os.path.basename(str(ev.get("audio") or "").replace("\\", "/")) == name and ev.get("enabled", True) is not False:
                active.append("%s %s · %s" % (DAY_HEB[day], short_time(ev.get("time")), ev.get("label", "")))
    if active:
        more = " ועוד %d" % (len(active) - 3) if len(active) > 3 else ""
        return jsonify({"error": "הקטע משמש ב-%d אירועים פעילים (%s%s). החליפו בהם את הקובץ, "
                                 "או השביתו / מחקו אותם, ואז אפשר למחוק." % (len(active), ", ".join(active[:3]), more),
                        "in_use": len(active)}), 409
    try:
        os.remove(path)
    except OSError as e:
        return jsonify({"error": "לא ניתן למחוק את הקובץ (%s)" % e}), 500
    append_action_log("audio_cut_delete", "קטע נמחק: %s" % name)
    return jsonify({"ok": True, "clips": list_clips()})


# ============================================================
# API: סטטוס מערכת
# ============================================================
@app.route("/api/system", methods=["POST"])
def api_set_system():
    guard = require_editor()
    if guard:
        return guard
    body = request.get_json(force=True)
    mode = body.get("mode")

    def do(data):
        if mode == "enabled":
            data["system_status"] = "enabled"
            data["disabled_scope"] = None
            data["disabled_date"] = None
        elif mode == "today":
            data["system_status"] = "disabled"
            data["disabled_scope"] = "day"
            data["disabled_date"] = date.today().isoformat()
        elif mode == "indefinite":
            data["system_status"] = "disabled"
            data["disabled_scope"] = "indefinite"
            data["disabled_date"] = None
        else:
            raise ValueError("מצב לא מוכר")

    try:
        data = mutate("system_status", {"enabled": "הפעלת המערכת (ירוק)", "today": f"השבתה להיום בלבד (צהוב), חוזר ב-{ddmm((date.today() + timedelta(days=1)).isoformat())}",
                                        "indefinite": "השבתה עד הפעלה ידנית (אדום)"}.get(mode, str(mode)), do)
    except ValueError as e:
        return jsonify({"error": str(e)}), 400
    return jsonify(data)


# ============================================================
# API: הגדרות (מוסד, שפה, מראה/ערכת נושא, התקן שמע, רישיון, הרשאות, הצגת אירועים לא פעילים)
# ============================================================
@app.route("/api/settings", methods=["POST"])
def api_set_settings():
    guard = require_editor()
    if guard:
        return guard
    body = request.get_json(force=True)

    def do(data):
        if "institution_info" in body:
            inst = dict(body["institution_info"] or {})
            for k in ("license_status", "payment_status", "license_key"):   # הרישיון מגיע רק ממרכז הבקרה (חתום)
                inst.pop(k, None)
            data["institution_info"].update(inst)
        if "audio_device" in body:
            data["institution_info"]["audio_device"] = body["audio_device"]
        if "appearance" in body:
            data["appearance"].update(body["appearance"])
        if "show_disabled_events" in body:
            data["show_disabled_events"] = bool(body["show_disabled_events"])
        if body.get("history_limit") is not None:
            data["history_limit"] = clamp_history_limit(body["history_limit"])

    parts = [{"institution_info": "פרטי מוסד", "audio_device": "התקן שמע", "appearance": "מראה",
               "show_disabled_events": "הצגת לא-פעילים",
               "history_limit": "מספר פעולות לביטול"}[k] for k in
             ("institution_info", "audio_device", "appearance", "show_disabled_events", "history_limit")
             if body.get(k) is not None]
    data = mutate("update_settings", "עדכון הגדרות: " + (", ".join(parts) or "—"), do)
    return jsonify(public_data(data))


# ============================================================
# API: ייבוא / ייצוא
# ============================================================
@app.route("/api/import", methods=["POST"])
def api_import():
    guard = require_editor()
    if guard:
        return guard
    if "file" not in request.files:
        return jsonify({"error": "לא נשלח קובץ"}), 400
    file = request.files["file"]
    try:
        new_weekly = parse_import_excel(file, file.filename)
    except Exception as e:
        logging.error(f"שגיאה בייבוא Excel: {e}")
        return jsonify({"error": f"שגיאה בקריאת הקובץ: {e}"}), 400

    def do(data):
        data["weekly_schedule"] = new_weekly
        data["active_schedule_name"] = None   # הלוח הפעיל כבר לא אחד הלוחות השמורים

    data = mutate("import_excel", f"ייבוא לוח מקובץ {file.filename} (הלוח הקודם הוחלף)", do)
    return jsonify(data)


def schedule_summary(weekly):
    """ספירות לחלון האישור: כמה אירועים, כמה בכל יום, וכמה עם קובץ שמע שהמנוע לא ימצא."""
    events = [ev for day in DAY_ORDER for ev in weekly.get(day, [])]
    return {
        "total": len(events),
        "per_day": {day: len(weekly.get(day, [])) for day in DAY_ORDER},
        "missing_audio": sum(1 for ev in events if not audio_value_exists(ev.get("audio"))),
    }


@app.route("/api/import/preview", methods=["POST"])
def api_import_preview():
    """קורא את הקובץ בלי לשנות כלום - לחלון האישור שלפני הייבוא."""
    guard = require_editor()
    if guard:
        return guard
    if "file" not in request.files:
        return jsonify({"error": "לא נשלח קובץ"}), 400
    file = request.files["file"]
    try:
        new_weekly = parse_import_excel(file, file.filename)
    except Exception as e:
        return jsonify({"error": f"שגיאה בקריאת הקובץ: {e}"}), 400
    return jsonify({"current": schedule_summary(load_data()["weekly_schedule"]),
                    "incoming": schedule_summary(new_weekly)})


# ============================================================
# לוחות שמורים: שמירת הלוח הנוכחי בשם, טעינה (מחליפה את הלוח הפעיל, ניתנת לביטול ב-Undo), מחיקה
# ============================================================
def load_saved_schedules():
    if not os.path.exists(SAVED_SCHEDULES_FILE):
        return {}
    try:
        with open(SAVED_SCHEDULES_FILE, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception as e:
        logging.error(f"שגיאה בקריאת saved_schedules.json: {e}")
        return {}


def write_saved_schedules(saved):
    fd, tmp_path = tempfile.mkstemp(dir=BASE_DIR, prefix=".saved_", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(saved, f, ensure_ascii=False, indent=2)
        os.replace(tmp_path, SAVED_SCHEDULES_FILE)
    except Exception:
        if os.path.exists(tmp_path):
            os.remove(tmp_path)
        raise


def _clean_name(name):
    return " ".join(str(name or "").split())[:60]


@app.route("/api/schedules", methods=["GET"])
def api_list_schedules():
    saved = load_saved_schedules()
    out = [{"name": n, "saved_at": v.get("saved_at", ""), "total": schedule_summary(v.get("weekly_schedule", {}))["total"]}
           for n, v in saved.items()]
    out.sort(key=lambda x: x["name"])
    data = load_data()
    active = data.get("active_schedule_name")
    modified = None
    if active in saved:
        def norm(weekly):
            w = copy.deepcopy(weekly)
            for day in DAY_ORDER:
                for ev in w.get(day, []):
                    ev.pop("skip_date", None)
            return json.dumps({day: w.get(day, []) for day in DAY_ORDER}, sort_keys=True, ensure_ascii=False)
        modified = norm(data["weekly_schedule"]) != norm(saved[active]["weekly_schedule"])
    return jsonify({"schedules": out, "active": active if active in saved else None, "active_modified": modified})


@app.route("/api/schedules/save", methods=["POST"])
def api_save_schedule():
    guard = require_editor()
    if guard:
        return guard
    name = _clean_name((request.get_json(force=True) or {}).get("name"))
    if not name:
        return jsonify({"error": "יש לתת שם ללוח"}), 400
    data = load_data()
    weekly = copy.deepcopy(data["weekly_schedule"])
    for day in DAY_ORDER:                      # השבתה חד-פעמית שייכת לתאריך מסוים, לא ללוח
        for ev in weekly.get(day, []):
            ev.pop("skip_date", None)
    saved = load_saved_schedules()
    existed = name in saved
    saved[name] = {"saved_at": datetime.now().isoformat(timespec="seconds"), "weekly_schedule": weekly}
    write_saved_schedules(saved)

    def do(d):
        d["active_schedule_name"] = name
    mutate("schedule_save", f"{'עודכן' if existed else 'נשמר'} לוח בשם '{name}'", do)
    return jsonify({"ok": True, "name": name, "replaced": existed})


@app.route("/api/schedules/load", methods=["POST"])
def api_load_schedule():
    guard = require_editor()
    if guard:
        return guard
    name = _clean_name((request.get_json(force=True) or {}).get("name"))
    saved = load_saved_schedules()
    if name not in saved:
        return jsonify({"error": "הלוח לא נמצא"}), 404
    weekly = copy.deepcopy(saved[name]["weekly_schedule"])

    def do(d):
        d["weekly_schedule"] = {day: weekly.get(day, []) for day in DAY_ORDER}
        d["active_schedule_name"] = name
    data = mutate("schedule_load", f"נטען הלוח '{name}'", do)
    return jsonify(data)


@app.route("/api/schedules/delete", methods=["POST"])
def api_delete_schedule():
    guard = require_editor()
    if guard:
        return guard
    name = _clean_name((request.get_json(force=True) or {}).get("name"))
    saved = load_saved_schedules()
    if name not in saved:
        return jsonify({"error": "הלוח לא נמצא"}), 404
    del saved[name]
    write_saved_schedules(saved)
    append_action_log("schedule_delete", f"נמחק הלוח השמור '{name}'")
    data = load_data()
    if data.get("active_schedule_name") == name:   # הלוח הפעיל כבר לא קשור ללוח שמור
        data["active_schedule_name"] = None
        save_data(data, log_action=False)
    return jsonify({"ok": True})


@app.route("/api/export", methods=["GET"])
def api_export():
    data = load_data()
    output = build_export_excel(data)
    return send_file(
        output, as_attachment=True,
        download_name=f"Schedule_Export_{datetime.now().strftime('%Y%m%d')}.xlsx",
        mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
    )


# ============================================================
# API: לוג פעולות + Undo (כולל קפיצה לאחור בהיסטוריה, כמו בכרום)
# ============================================================
@app.route("/api/log", methods=["GET"])
def api_log():
    return jsonify(read_action_log())


@app.route("/api/undo/history", methods=["GET"])
def api_undo_history():
    return jsonify(list_history())


def _history_step(direction):
    guard = require_editor()
    if guard:
        return guard
    body = request.get_json(silent=True) or {}
    key = "steps_back" if direction == "undo" else "steps_forward"
    try:
        steps = int(body.get(key, 1))
    except (TypeError, ValueError):
        steps = 1
    state = step_history(direction, steps, load_data())
    if state is None:
        return jsonify({"error": "אין פעולות לביטול" if direction == "undo" else "אין פעולות להחזרה"}), 400
    text = (f"בוטלו {steps} פעולות אחרונות" if steps > 1 else "בוטלה הפעולה האחרונה") if direction == "undo" \
        else (f"הוחזרו {steps} פעולות" if steps > 1 else "הוחזרה פעולה שבוטלה")
    save_data(state, log_action=True, action_name=direction, action_details=text)
    return jsonify(public_data(state))


@app.route("/api/undo", methods=["POST"])
def api_undo():
    """ביטול פעולה (Undo). steps_back: כמה צעדים אחורה (ברירת מחדל 1)."""
    return _history_step("undo")


@app.route("/api/redo", methods=["POST"])
def api_redo():
    """החזרת פעולה שבוטלה (Redo). steps_forward: כמה צעדים קדימה (ברירת מחדל 1)."""
    return _history_step("redo")


@app.errorhandler(StaleEvent)
def handle_stale_event(e):
    return jsonify({"error": "הלוח השתנה בינתיים ממקום אחר. הלוח רוענן - נסו שוב.", "stale": True}), 409


# ============================================================
# סגירת חלון הניהול הראשי (X) = עצירת כל המערכת, כמו STOP
# רק החלון ש-start_all.bat פותח במחשב הצלצולים (‎?main=1, מ-localhost) - לא דפדפן בטלפון או במחשב אחר.
# בדרך כלל window_guard.py חוסם את ה-X (החלון נשאר) ומקפיץ את השאלה בעצמו. לכאן מגיעים רק אם החלון
# בכל זאת נסגר (למשל "סגור חלון" משורת המשימות): מיד חלון Windows "סגירת המערכת תשבית את הצלצולים. האם להמשיך?"
# (close_confirm.py). עד שעונים - המערכת ממשיכה לפעול. כן -> stop_all. לא -> חלון הניהול נפתח מחדש.
# רענון (F5) לא נחשב סגירה: הדף מסמן אותו, והשאלה מוצגת רק אם החלון לא חזר תוך כמה שניות.
# ============================================================
RELOAD_GRACE_SECONDS = 8          # רק לרענון; סגירה ב-X - מיד
STOP_SCRIPT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "stop_all.py")
_window_close_timer = None
_window_lock = threading.Lock()


def _request_is_local():
    return request_is_local()


def _stop_whole_system():
    logging.warning("=== חלון הניהול הראשי נסגר והמשתמש אישר - עוצר את כל המערכת (כמו STOP) ===")
    append_action_log("system_stop", "חלון הניהול הראשי נסגר והעצירה אושרה - המערכת נעצרה (מנוע + שרת)")
    if os.name != "nt":
        return
    try:
        # בלי חלון; stop_all סוגר את השומר (ואיתו המנוע והשרת) ואת חלון הניהול
        subprocess.Popen([sys.executable, STOP_SCRIPT], cwd=BASE_DIR, creationflags=0x08000000)
    except Exception as e:
        logging.error(f"לא ניתן היה להפעיל את stop_all.py: {e}")


def _ask_before_stop():
    """חלון הניהול נסגר: חלון Windows שואל אם להשבית. עד שעונים - המערכת ממשיכה לפעול."""
    logging.warning("=== חלון הניהול הראשי נסגר - מוצגת שאלה אם להשבית את המערכת ===")
    if os.name != "nt":
        return
    try:
        # תהליך עצמאי (לא נסגר יחד עם המערכת), pythonw - בלי חלון שחור
        confirm = os.path.join(os.path.dirname(os.path.abspath(__file__)), "close_confirm.py")
        pyw = os.path.join(os.path.dirname(sys.executable), "pythonw.exe")
        subprocess.Popen([pyw if os.path.exists(pyw) else sys.executable, confirm], cwd=BASE_DIR,
                         creationflags=0x00000008 | 0x00000200 | 0x08000000)   # DETACHED | NEW_GROUP | NO_WINDOW
    except Exception as e:
        logging.error(f"לא ניתן היה להציג את שאלת הסגירה: {e}")


@app.route("/api/window/stop-confirmed", methods=["POST"])
def api_window_stop_confirmed():
    """המשתמש ענה "כן" בחלון השאלה (close_confirm.py) - עוצרים."""
    if not _request_is_local():
        return jsonify({"error": "רק מהמחשב עצמו"}), 403
    threading.Timer(0.3, _stop_whole_system).start()
    return ("", 204)


@app.route("/api/window/closing", methods=["POST"])
def api_window_closing():
    global _window_close_timer
    if not _request_is_local():
        return jsonify({"error": "רק מהמחשב עצמו"}), 403
    kind = request.get_data(as_text=True).strip().lower()
    with _window_lock:
        if _window_close_timer:
            _window_close_timer.cancel()
            _window_close_timer = None
        if kind == "reload":
            _window_close_timer = threading.Timer(RELOAD_GRACE_SECONDS, _ask_before_stop)
            _window_close_timer.daemon = True
            _window_close_timer.start()
    if kind == "reload":
        logging.info(f"חלון הניהול הראשי מתרענן - אם הוא לא יחזור תוך {RELOAD_GRACE_SECONDS} שניות תוצג שאלה אם להשבית.")
    else:
        _ask_before_stop()
    return ("", 204)


@app.route("/api/window/opened", methods=["POST"])
def api_window_opened():
    global _window_close_timer
    with _window_lock:
        if _window_close_timer:
            _window_close_timer.cancel()
            _window_close_timer = None
            logging.info("חלון הניהול חזר (רענון) - העצירה בוטלה.")
    return ("", 204)


def port_in_use(port):
    try:
        socket.create_connection(("127.0.0.1", port), timeout=1).close()
        return True
    except OSError:
        return False


if __name__ == "__main__":
    # ב-Windows שרת שני יכול "להצטרף" לפורט של שרת קיים בלי שגיאה, והבקשות מתחלקות ביניהם
    # (כך שרת ישן המשיך לענות אחרי עדכון). לכן: אם הפורט כבר תפוס - לא עולים בכלל.
    if port_in_use(SERVER_PORT):
        msg = (f"שרת ניהול אחר כבר פועל על פורט {SERVER_PORT}. העותק הזה לא יעלה.\n"
               f"כדי להפעיל מחדש: הריצו stop_all.bat ואז start_all.bat (או את start_all.bat בלבד - הוא עוצר עותקים ישנים).")
        logging.error(msg)
        print(msg)
        sys.exit(1)
    load_data()
    migrate_legacy_password()
    try:
        import license_check
        if license_check.ensure_first_run():
            logging.info("license.json נוצר - מתחילים 30 יום ניסיון עד שיתקבל רישיון ממרכז הבקרה")
    except Exception as e:
        logging.error(f"license.json: {e}")
    logging.info(f"=== שרת הניהול מופעל (גרסה {SERVER_VERSION}) ===")
    app.run(host="0.0.0.0", port=SERVER_PORT, debug=False)
