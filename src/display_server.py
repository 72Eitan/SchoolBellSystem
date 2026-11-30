"""
display_server.py  -  "עת רצון": לוח הצגה למסכי המסדרון (תוסף בתשלום, אב-טיפוס)

תהליך נפרד לגמרי ממנוע ההשמעה (main.py) ומשרת הניהול (web_server.py):
  * קורא את schedule.json לקריאה בלבד - אף פעם לא כותב אליו.
  * שומר את התוכן שלו בקובץ משלו (display_board.json) ואת התמונות / הסרטונים בתיקייה display_media.
  * באג או קריסה כאן לא משפיעים על הצלצולים.

כתובות:
  http://localhost:8510/         מסך ההצגה (לפתוח במסך מלא על הטלוויזיה במסדרון)
  http://localhost:8510/admin    ניהול התוכן (דורש מורשה עריכה, אותם משתמשים של מערכת הצלצולים)

הפעלת התוסף: מרכז הבקרה מסמן את התוסף ברישיון החתום (שדה ad). בלי זה הלוח פועל במצב הדגמה עם סימון.

Python רגיל + Flask בלבד, תואם 3.8 / Windows 7.
"""

import hashlib
import hmac
import json
import logging
import os
import re
import secrets
import socket
import sys
import tempfile
import threading
import time
import uuid
from datetime import date, datetime, timedelta

from flask import Flask, jsonify, request, send_from_directory, session, has_request_context

SRC_DIR = os.path.dirname(os.path.abspath(__file__))
if SRC_DIR not in sys.path:
    sys.path.insert(0, SRC_DIR)

BASE_DIR = os.environ.get("BELL_BASE_DIR") or os.path.dirname(SRC_DIR)     # BELL_BASE_DIR: לבדיקות על עותק
SCHEDULE_FILE = os.path.join(BASE_DIR, "schedule.json")
BOARD_FILE = os.path.join(BASE_DIR, "display_board.json")
MEDIA_DIR = os.path.join(BASE_DIR, "display_media")
LOGS_DIR = os.path.join(BASE_DIR, "logs")
LOG_FILE = os.path.join(LOGS_DIR, "display.log")
STATS_FILE = os.path.join(LOGS_DIR, "display_stats.json")
USERS_FILE = os.path.join(BASE_DIR, "users.json")
SESSION_SECRET_FILE = os.path.join(BASE_DIR, "session_secret.key")
STATIC_DIR = os.path.join(SRC_DIR, "display_static")

DISPLAY_VERSION = "2026.11.17-d1"
DISPLAY_PORT = 8510
ADDON_KEY = "display"                 # השם של התוסף ברישיון החתום (שדה ad)

DAY_ORDER = ["Sunday", "Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday"]
DAY_HEB = {"Sunday": "ראשון", "Monday": "שני", "Tuesday": "שלישי", "Wednesday": "רביעי",
           "Thursday": "חמישי", "Friday": "שישי", "Saturday": "שבת"}

IMAGE_EXT = (".jpg", ".jpeg", ".png", ".gif", ".webp")
VIDEO_EXT = (".mp4", ".webm")
MAX_IMAGE_BYTES = 15 * 1024 * 1024
MAX_VIDEO_BYTES = 400 * 1024 * 1024
MAX_ITEMS = 300
STATS_KEEP_DAYS = 30
SCREEN_ALIVE_SECONDS = 60

KINDS = ("message", "image", "video", "learning", "enrichment", "ticker")
KIND_HEB = {"message": "הודעה", "image": "תמונה", "video": "סרטון", "learning": "סרטון למידה",
            "enrichment": "העשרה", "ticker": "שורה רצה"}
THEMES = ("navy", "chalk", "light")

os.makedirs(LOGS_DIR, exist_ok=True)
logging.basicConfig(level=logging.INFO, format="%(asctime)s [display] %(levelname)s %(message)s",
                    handlers=[logging.FileHandler(LOG_FILE, encoding="utf-8"), logging.StreamHandler()])
logging.getLogger("werkzeug").setLevel(logging.WARNING)

app = Flask(__name__, static_folder=STATIC_DIR, static_url_path="/static")
app.config["MAX_CONTENT_LENGTH"] = MAX_VIDEO_BYTES + 1024 * 1024

_board_lock = threading.Lock()
_stats_lock = threading.Lock()
_screens = {}              # שם מסך -> זמן הבקשה האחרונה (בזיכרון בלבד)


# ============================================================ קבצים

def read_json(path, default=None):
    for _ in range(3):                      # הקובץ מוחלף בכתיבה אטומית; ניסיון חוזר קצר אם נתפס באמצע
        try:
            with open(path, "r", encoding="utf-8") as f:
                return json.load(f)
        except FileNotFoundError:
            return default
        except Exception:
            time.sleep(0.05)
    return default


def write_json_atomic(path, data):
    fd, tmp = tempfile.mkstemp(dir=os.path.dirname(path), prefix=".disp_", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
        os.replace(tmp, path)
    except Exception:
        if os.path.exists(tmp):
            os.remove(tmp)
        raise


def load_session_secret():
    """אותו מפתח של שרת הניהול (session_secret.key), כדי שמי שמחובר שם יזוהה גם כאן."""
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
    except OSError:
        return secrets.token_hex(32)


app.secret_key = load_session_secret()


# ============================================================ הרשאות (אותם מורשים של מערכת הצלצולים)

def request_is_local():
    return has_request_context() and request.remote_addr in ("127.0.0.1", "::1")


def load_users():
    data = read_json(USERS_FILE, {})
    users = data.get("users") if isinstance(data, dict) else None
    return [u for u in (users or []) if isinstance(u, dict) and u.get("id") and u.get("name")]


def license_state():
    try:
        import license_check
        return license_check.current_state()
    except Exception as e:
        return {"state": "error", "blocked": False, "message": str(e)}


def allowed_user_ids(users):
    try:
        limit = max(1, int(license_state().get("max_editors") or 5))
    except (TypeError, ValueError):
        limit = 5
    active = [u for u in users if u.get("active", True)]
    active.sort(key=lambda u: (0 if u.get("role") == "admin" else 1, u.get("created") or ""))
    return {u["id"] for u in active[:limit]}


def current_user():
    if not has_request_context() or not session.get("uid"):
        return None
    users = load_users()
    u = next((x for x in users if x["id"] == session.get("uid")), None)
    if not u or not u.get("active", True) or u.get("pw_ver", 1) != session.get("pw_ver"):
        return None
    if u["id"] not in allowed_user_ids(users):
        return None
    return u


def is_editor():
    if not load_users():
        return request_is_local()       # עוד לא הוגדרו מורשים: עורכים רק מהמחשב עצמו
    return current_user() is not None


def actor_name():
    u = current_user()
    if u:
        return u["name"]
    return "מחשב הצלצולים" if request_is_local() else ""


def require_editor():
    if not is_editor():
        return jsonify({"error": "פעולה זו דורשת התחברות של מורשה עריכה"}), 403
    return None


def verify_password(password, stored):
    if not stored:
        return False
    if stored.startswith("pbkdf2$"):
        try:
            _, iters, salt_hex, digest_hex = stored.split("$")
            digest = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), bytes.fromhex(salt_hex), int(iters))
            return hmac.compare_digest(digest.hex(), digest_hex)
        except (ValueError, TypeError):
            return False
    return hmac.compare_digest(hashlib.sha256(password.encode("utf-8")).hexdigest(), stored)


LOGIN_MAX_FAILURES, LOGIN_LOCK_SECONDS = 5, 600
_login_failures = {}


def login_locked_seconds(addr):
    now = time.time()
    recent = [t for t in _login_failures.get(addr, []) if now - t < LOGIN_LOCK_SECONDS]
    _login_failures[addr] = recent
    if len(recent) >= LOGIN_MAX_FAILURES:
        return int(LOGIN_LOCK_SECONDS - (now - recent[0])) + 1
    return 0


# ============================================================ התוסף ברישיון

def addon_state():
    """האם התוסף "לוח הצגה" הופעל ללקוח ממרכז הבקרה. לא הופעל = מצב הדגמה (הלוח עובד, עם סימון)."""
    st = license_state()
    addons = st.get("addons") or []
    if ADDON_KEY in addons and not st.get("blocked"):
        return {"active": True, "demo": False, "message": "התוסף פעיל"}
    if ADDON_KEY in addons:
        return {"active": False, "demo": True, "message": "הרישיון של מערכת הצלצולים חסום - הלוח במצב הדגמה"}
    return {"active": False, "demo": True,
            "message": "התוסף \"לוח הצגה\" עוד לא הופעל ברישיון. הלוח פועל במצב הדגמה. להפעלה יש לפנות לספק."}


# ============================================================ התוכן של הלוח

DEFAULT_SETTINGS = {
    "title": "",                    # ריק = שם המוסד ממערכת הצלצולים
    "theme": "navy",
    "default_duration": 14,         # שניות לשקף
    "show_today": True,             # סדר היום בצד
    "show_weekly": True,            # שקף "לוח השעות השבועי"
    "weekly_every": 6,              # אחרי כמה שקפי תוכן מוצג הלוח השבועי
    "weekly_duration": 25,
    "show_ticker": True,
    "ticker_from_schedule": True,   # הודעות "שורה רצה" ממערכת הצלצולים
    "messages_from_schedule": True,  # הודעות "קובייה בלוח" ממערכת הצלצולים כשקפים
    "show_music": True,             # להציג הפסקות מוסיקה בסדר היום
    "video_sound": False,           # ברירת מחדל: סרטונים בלי קול (כדי לא להתנגש בצלצולים)
}


def _uid():
    return uuid.uuid4().hex[:10]


def default_items():
    """ברירת המחדל שהמפרט מבקש: תוכן העשרה מוכן, שאפשר לשנות או למחוק."""
    now = datetime.now().isoformat(timespec="seconds")
    rows = [
        ("message", "ברוכים הבאים", "לוח ההצגה של המוסד פועל. את התוכן מנהלים במסך \"ניהול לוח ההצגה\".", "", ""),
        ("enrichment", "הלב שלנו", "הלב של אדם פועם בערך 100,000 פעמים ביממה.", "הידעת?", ""),
        ("enrichment", "אור השמש", "אור השמש מגיע אלינו אחרי מסע של בערך 8 דקות.", "הידעת?", ""),
        ("enrichment", "Curiosity", "סקרנות. הרצון לדעת, לשאול ולגלות.", "מילה באנגלית", ""),
        ("enrichment", "Perseverance", "התמדה. להמשיך לנסות גם כשקשה.", "מילה באנגלית", ""),
        ("enrichment", "חידה", "יש לי מחוגים ואין לי ידיים, יש לי פנים ואין לי עיניים. מי אני?", "חידה", "שעון"),
        ("enrichment", "חידה", "מה עולה כל הזמן ואף פעם לא יורד?", "חידה", "הגיל"),
        ("enrichment", "פרקי אבות", "איזהו חכם? הלומד מכל אדם.", "פתגם", ""),
        ("enrichment", "פרקי אבות", "לא עליך המלאכה לגמור, ולא אתה בן חורין להיבטל ממנה.", "פתגם", ""),
        ("enrichment", "איך זוכרים?", "חזרה קצרה אחרי יום, אחרי שבוע ואחרי חודש עוזרת לזכור לאורך זמן.", "טיפ ללמידה", ""),
    ]
    out = []
    for i, (kind, title, body, cat, ans) in enumerate(rows):
        out.append(clean_item({"kind": kind, "title": title, "body": body, "category": cat, "answer": ans,
                               "enabled": True}, {"id": _uid(), "created": now, "order": i, "sample": True}))
    return out


_HEX_COLOR = re.compile(r"^#[0-9a-fA-F]{6}$")
_HHMM = re.compile(r"^([01]\d|2[0-3]):[0-5]\d$")
_ISO_DATE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_BAD_FILENAME_CHARS = re.compile(r'[\\/:*?"<>|\x00-\x1f]')


def _valid_iso(d):
    if not isinstance(d, str) or not _ISO_DATE.match(d):
        return False
    try:
        date(int(d[:4]), int(d[5:7]), int(d[8:10]))
        return True
    except ValueError:
        return False


def _int(v, default, lo, hi):
    try:
        return max(lo, min(hi, int(float(v))))
    except (TypeError, ValueError):
        return default


def media_kind(name):
    ext = os.path.splitext(name or "")[1].lower()
    return "image" if ext in IMAGE_EXT else ("video" if ext in VIDEO_EXT else "")


def media_exists(name):
    return bool(name) and name == os.path.basename(name) and os.path.isfile(os.path.join(MEDIA_DIR, name))


def clean_item(body, keep=None):
    """מנקה פריט שהגיע מהדפדפן. זורק ValueError עם הסבר בעברית."""
    kind = body.get("kind")
    if kind not in KINDS:
        raise ValueError("סוג פריט לא מוכר")
    it = dict(keep or {})
    it["kind"] = kind
    it["title"] = str(body.get("title") or "").strip()[:120]
    it["body"] = str(body.get("body") or "").strip()[:1500]
    it["category"] = str(body.get("category") or "").strip()[:40]
    it["answer"] = str(body.get("answer") or "").strip()[:300]
    media = str(body.get("media") or "").strip()
    if media and not media_exists(media):
        raise ValueError("קובץ המדיה לא נמצא: %s" % media)
    mk = media_kind(media)
    if kind == "image" and mk != "image":
        raise ValueError("לפריט מסוג תמונה צריך לבחור קובץ תמונה")
    if kind == "video" and mk != "video":
        raise ValueError("לפריט מסוג סרטון צריך לבחור קובץ וידאו (mp4 / webm)")
    if kind == "learning" and not media and not it["body"]:
        raise ValueError("לפריט למידה צריך סרטון, תמונה או טקסט")
    if kind in ("message", "enrichment", "ticker") and not (it["title"] or it["body"]):
        raise ValueError("צריך לכתוב כותרת או תוכן")
    if kind == "ticker":
        media = ""
    it["media"] = media
    it["bg"] = body.get("bg") if _HEX_COLOR.match(str(body.get("bg") or "")) else ""
    it["color"] = body.get("color") if _HEX_COLOR.match(str(body.get("color") or "")) else ""
    it["fit"] = "cover" if body.get("fit") == "cover" else "contain"
    it["duration"] = _int(body.get("duration"), 0, 0, 3600)        # 0 = ברירת המחדל / אורך הסרטון
    if 0 < it["duration"] < 3:
        it["duration"] = 3
    it["sound"] = bool(body.get("sound"))
    days = body.get("days") or []
    it["days"] = sorted({int(d) for d in days if str(d).isdigit() and 0 <= int(d) <= 6}) if isinstance(days, list) else []
    for k in ("time_from", "time_to"):
        v = str(body.get(k) or "").strip()[:5]
        it[k] = v if _HHMM.match(v) else ""
    for k in ("date_from", "date_to"):
        v = str(body.get(k) or "").strip()
        it[k] = v if _valid_iso(v) else ""
    if it["date_from"] and it["date_to"] and it["date_to"] < it["date_from"]:
        raise ValueError("תאריך הסיום לפני תאריך ההתחלה")
    it["max_per_day"] = _int(body.get("max_per_day"), 0, 0, 500)   # 0 = בלי הגבלה
    it["enabled"] = bool(body.get("enabled", True))
    return it


def clean_settings(body, current):
    s = dict(current)
    if "title" in body:
        s["title"] = str(body.get("title") or "").strip()[:80]
    if body.get("theme") in THEMES:
        s["theme"] = body["theme"]
    if "default_duration" in body:
        s["default_duration"] = _int(body["default_duration"], s["default_duration"], 4, 600)
    if "weekly_every" in body:
        s["weekly_every"] = _int(body["weekly_every"], s["weekly_every"], 1, 50)
    if "weekly_duration" in body:
        s["weekly_duration"] = _int(body["weekly_duration"], s["weekly_duration"], 8, 600)
    for k in ("show_today", "show_weekly", "show_ticker", "ticker_from_schedule", "messages_from_schedule",
              "show_music", "video_sound"):
        if k in body:
            s[k] = bool(body[k])
    return s


def load_board():
    data = read_json(BOARD_FILE)
    if not isinstance(data, dict):
        data = {"version": 1, "settings": dict(DEFAULT_SETTINGS), "items": default_items(), "ai_requests": []}
        try:
            write_json_atomic(BOARD_FILE, data)
            logging.info("נוצר display_board.json עם תוכן ברירת מחדל")
        except Exception as e:
            logging.error("יצירת display_board.json נכשלה: %s", e)
    settings = dict(DEFAULT_SETTINGS)
    settings.update({k: v for k, v in (data.get("settings") or {}).items() if k in DEFAULT_SETTINGS})
    data["settings"] = settings
    data["items"] = [i for i in (data.get("items") or []) if isinstance(i, dict) and i.get("id")]
    data["items"].sort(key=lambda i: i.get("order", 0))
    data["ai_requests"] = [r for r in (data.get("ai_requests") or []) if isinstance(r, dict)]
    return data


def mutate_board(fn, what):
    with _board_lock:
        data = load_board()
        result = fn(data)
        for n, it in enumerate(data["items"]):
            it["order"] = n
        write_json_atomic(BOARD_FILE, data)
    logging.info("%s (%s)", what, actor_name() or "?")
    return result


# ============================================================ לוח הצלצולים (קריאה בלבד)

def migrate_time(t):
    t = str(t or "00:00:00").strip()
    parts = t.split(":")
    try:
        parts = [int(p) for p in parts[:3]]
    except ValueError:
        return "00:00:00"
    while len(parts) < 3:
        parts.append(0)
    return "%02d:%02d:%02d" % tuple(parts)


def normalize_type(t):
    t = str(t or "Bell").strip().lower()
    return {"bell": "Bell", "music": "Music", "exercise": "Exercise", "voice": "Voice",
            "message": "Message"}.get(t, "Bell")


def schedule_view(settings):
    """מה שהמסך צריך מ-schedule.json: שם המוסד, אירועי כל יום, הודעות היום, יום ללא שמע."""
    data = read_json(SCHEDULE_FILE, {}) or {}
    today = date.today()
    today_iso = today.isoformat()
    today_key = today.strftime("%A")
    week, messages, ticker = {}, [], []
    weekly = data.get("weekly_schedule") or {}
    for day in DAY_ORDER:
        is_today = day == today_key
        rows = []
        for ev in weekly.get(day) or []:
            if not isinstance(ev, dict):
                continue
            e = dict(ev)
            ov = e.get("today_only")
            if is_today and isinstance(ov, dict) and ov.get("date") == today_iso and isinstance(ov.get("fields"), dict):
                e.update(ov["fields"])
            if not e.get("enabled", True):
                continue
            if is_today and e.get("skip_date") == today_iso:
                continue
            once = e.get("once_date")
            if once and not (is_today and once == today_iso):
                continue                                      # אירוע חד-פעמי מוצג רק בתאריך שלו
            etype = normalize_type(e.get("type"))
            t = migrate_time(e.get("time"))
            if etype == "Message":
                if is_today:
                    m = {"time": t, "title": str(e.get("label") or "")[:120], "body": str(e.get("msg_body") or "")[:1500],
                         "bg": e.get("msg_bg") if _HEX_COLOR.match(str(e.get("msg_bg") or "")) else "",
                         "color": e.get("msg_color") if _HEX_COLOR.match(str(e.get("msg_color") or "")) else ""}
                    (ticker if e.get("msg_display") == "ticker" else messages).append(m)
                continue
            if etype == "Voice":
                continue                                      # הודעה מוקלטת - לא חלק מסדר היום של התלמידים
            if etype == "Music" and not settings.get("show_music", True):
                continue
            rows.append({"time": t, "label": str(e.get("label") or "")[:80], "type": etype,
                         "duration": _int(e.get("duration_seconds"), 0, 0, 86400)})
        rows.sort(key=lambda r: r["time"])
        week[day] = rows
    silent = ""
    for sd in data.get("special_dates") or []:
        try:
            if sd.get("date") <= today_iso <= (sd.get("end_date") or sd.get("date")):
                silent = str(sd.get("label") or "יום ללא צלצולים")[:80]
                break
        except TypeError:
            continue
    status = data.get("system_status", "enabled")
    info = data.get("institution_info") or {}
    messages.sort(key=lambda m: m["time"])
    ticker.sort(key=lambda m: m["time"])
    return {"institution": str(info.get("name") or "")[:80], "today_key": today_key, "today_iso": today_iso,
            "week": week, "messages": messages, "ticker": ticker, "silent_label": silent,
            "bells_off": status != "enabled"}


# ============================================================ סטטיסטיקת הצגות (לניהול החזרות)

def load_stats():
    data = read_json(STATS_FILE, {})
    return data if isinstance(data, dict) else {}


def record_play(item_id, screen):
    today_iso = date.today().isoformat()
    with _stats_lock:
        stats = load_stats()
        day = stats.setdefault(today_iso, {})
        row = day.setdefault(item_id, {"total": 0, "screens": {}})
        row["total"] += 1
        row["screens"][screen] = row["screens"].get(screen, 0) + 1
        cutoff = (date.today() - timedelta(days=STATS_KEEP_DAYS)).isoformat()
        for k in [k for k in stats if k < cutoff]:
            stats.pop(k, None)
        write_json_atomic(STATS_FILE, stats)


def plays_today(screen=None):
    day = load_stats().get(date.today().isoformat(), {})
    if screen is None:
        return {k: v.get("total", 0) for k, v in day.items()}
    return {k: v.get("screens", {}).get(screen, 0) for k, v in day.items()}


def clean_screen_name(name):
    return (_BAD_FILENAME_CHARS.sub("", str(name or "")).strip() or "מסך ראשי")[:40]


# ============================================================ דפים

@app.after_request
def no_cache(resp):
    if request.path.startswith("/api/") or request.path in ("/", "/admin"):
        resp.headers["Cache-Control"] = "no-store"
    return resp


@app.route("/")
def page_board():
    return send_from_directory(STATIC_DIR, "board.html")


@app.route("/admin")
def page_admin():
    return send_from_directory(STATIC_DIR, "admin.html")


@app.route("/media/<path:name>")
def media_file(name):
    return send_from_directory(MEDIA_DIR, name, conditional=True)


@app.route("/api/display/version")
def api_version():
    return jsonify({"version": DISPLAY_VERSION})


# ============================================================ API למסך

def _mtime(path):
    try:
        return os.path.getmtime(path)
    except OSError:
        return 0


@app.route("/api/display/state")
def api_state():
    screen = clean_screen_name(request.args.get("screen"))
    _screens[screen] = time.time()
    board = load_board()
    settings = board["settings"]
    sched = schedule_view(settings)
    items = [dict(i, media_kind=media_kind(i.get("media")), media_ok=(not i.get("media")) or media_exists(i.get("media")))
             for i in board["items"] if i.get("enabled", True)]
    if not settings.get("messages_from_schedule", True):
        sched["messages"] = []
    if not settings.get("ticker_from_schedule", True):
        sched["ticker"] = []
    now = datetime.now()
    rev = "%s-%s-%s-%s" % (_mtime(BOARD_FILE), _mtime(SCHEDULE_FILE), sched["today_iso"], DISPLAY_VERSION)
    return jsonify({"version": DISPLAY_VERSION, "rev": rev, "screen": screen,
                    "now_ms": int(time.time() * 1000), "now_local": now.strftime("%Y-%m-%dT%H:%M:%S"),
                    "tz_offset_min": int(round((now - datetime.utcnow()).total_seconds() / 60.0)),
                    "addon": addon_state(), "settings": settings, "schedule": sched,
                    "day_names": DAY_HEB, "day_order": DAY_ORDER,
                    "items": items, "plays": plays_today(screen)})


@app.route("/api/display/played", methods=["POST"])
def api_played():
    body = request.get_json(force=True, silent=True) or {}
    item_id = str(body.get("id") or "")[:20]
    if not item_id or not any(i["id"] == item_id for i in load_board()["items"]):
        return jsonify({"ok": False}), 404
    try:
        record_play(item_id, clean_screen_name(body.get("screen")))
    except Exception as e:
        logging.error("רישום הצגה נכשל: %s", e)
    return jsonify({"ok": True})


# ============================================================ API: התחברות

@app.route("/api/session")
def api_session():
    u = current_user()
    return jsonify({"editor": is_editor(), "user": {"name": u["name"], "role": u["role"]} if u else None,
                    "users_exist": bool(load_users()), "local": request_is_local()})


@app.route("/api/login", methods=["POST"])
def api_login():
    body = request.get_json(force=True, silent=True) or {}
    name = str(body.get("name") or "").strip()
    users = load_users()
    if not users:
        return jsonify({"ok": request_is_local(), "error": "עוד לא הוגדרו מורשי עריכה. אפשר לנהל את הלוח רק ממחשב הצלצולים."}), \
            (200 if request_is_local() else 403)
    addr = request.remote_addr or "?"
    wait = login_locked_seconds(addr)
    if wait:
        return jsonify({"ok": False, "error": "יותר מדי ניסיונות שגויים. נסו שוב בעוד %d דקות." % (wait // 60 + 1)}), 429
    u = next((x for x in users if x["name"].strip().lower() == name.lower()), None)
    if not (u and verify_password(str(body.get("password") or ""), u.get("pw_hash"))):
        _login_failures.setdefault(addr, []).append(time.time())
        logging.warning("ניסיון התחברות שגוי מהכתובת %s", addr)
        return jsonify({"ok": False, "error": "שם משתמש או סיסמה שגויים"}), 401
    if not u.get("active", True) or u["id"] not in allowed_user_ids(users):
        return jsonify({"ok": False, "error": "החשבון לא פעיל. יש לפנות למנהל המערכת במוסד."}), 403
    _login_failures.pop(addr, None)
    session["role"] = "editor"
    session["uid"], session["pw_ver"] = u["id"], u.get("pw_ver", 1)
    logging.info("התחברות: %s", u["name"])
    return jsonify({"ok": True, "user": {"name": u["name"], "role": u["role"]}})


@app.route("/api/logout", methods=["POST"])
def api_logout():
    session.pop("uid", None)
    session.pop("pw_ver", None)
    session["role"] = "viewer"
    return jsonify({"ok": True})


# ============================================================ API: ניהול

def list_media():
    out = []
    try:
        names = sorted(os.listdir(MEDIA_DIR), key=lambda n: n.lower())
    except OSError:
        names = []
    for n in names:
        k = media_kind(n)
        p = os.path.join(MEDIA_DIR, n)
        if k and os.path.isfile(p):
            out.append({"name": n, "kind": k, "bytes": os.path.getsize(p)})
    return out


def admin_payload():
    board = load_board()
    now = time.time()
    used = {}
    for i in board["items"]:
        if i.get("media"):
            used[i["media"]] = used.get(i["media"], 0) + 1
    media = list_media()
    for m in media:
        m["used"] = used.get(m["name"], 0)
    return {"version": DISPLAY_VERSION, "addon": addon_state(), "settings": board["settings"],
            "items": [dict(i, media_ok=(not i.get("media")) or media_exists(i.get("media"))) for i in board["items"]],
            "ai_requests": board["ai_requests"], "media": media, "plays": plays_today(),
            "screens": sorted([{"name": n, "seconds_ago": int(now - t)} for n, t in _screens.items()
                               if now - t < 24 * 3600], key=lambda s: s["seconds_ago"]),
            "screen_alive_seconds": SCREEN_ALIVE_SECONDS, "kinds": KIND_HEB, "themes": list(THEMES),
            "institution": schedule_view(board["settings"])["institution"]}


@app.route("/api/display/admin")
def api_admin():
    guard = require_editor()
    if guard:
        return guard
    return jsonify(admin_payload())


@app.route("/api/display/item", methods=["POST"])
def api_save_item():
    """יצירה (בלי id) או עדכון (עם id)."""
    guard = require_editor()
    if guard:
        return guard
    body = request.get_json(force=True, silent=True) or {}
    item_id = str(body.get("id") or "")

    def do(data):
        if item_id:
            old = next((i for i in data["items"] if i["id"] == item_id), None)
            if not old:
                raise LookupError("הפריט כבר לא קיים")
            keep = {k: old[k] for k in ("id", "created", "order") if k in old}
            new = clean_item(body, keep)
            data["items"][data["items"].index(old)] = new
            return new
        if len(data["items"]) >= MAX_ITEMS:
            raise ValueError("הגעתם למספר הפריטים המרבי (%d)" % MAX_ITEMS)
        new = clean_item(body, {"id": _uid(), "created": datetime.now().isoformat(timespec="seconds")})
        data["items"].append(new)
        return new

    try:
        item = mutate_board(do, "שמירת פריט בלוח ההצגה")
    except ValueError as e:
        return jsonify({"error": str(e)}), 400
    except LookupError as e:
        return jsonify({"error": str(e)}), 404
    return jsonify({"ok": True, "item": item, "data": admin_payload()})


@app.route("/api/display/item/<item_id>", methods=["DELETE"])
def api_delete_item(item_id):
    guard = require_editor()
    if guard:
        return guard

    def do(data):
        data["items"] = [i for i in data["items"] if i["id"] != item_id]

    mutate_board(do, "מחיקת פריט מלוח ההצגה")
    return jsonify({"ok": True, "data": admin_payload()})


@app.route("/api/display/item/<item_id>/toggle", methods=["POST"])
def api_toggle_item(item_id):
    guard = require_editor()
    if guard:
        return guard
    body = request.get_json(force=True, silent=True) or {}

    def do(data):
        for i in data["items"]:
            if i["id"] == item_id:
                i["enabled"] = bool(body.get("enabled"))

    mutate_board(do, "הפעלה / השבתה של פריט בלוח ההצגה")
    return jsonify({"ok": True, "data": admin_payload()})


@app.route("/api/display/reorder", methods=["POST"])
def api_reorder():
    guard = require_editor()
    if guard:
        return guard
    ids = (request.get_json(force=True, silent=True) or {}).get("ids")
    if not isinstance(ids, list):
        return jsonify({"error": "בקשה לא תקינה"}), 400

    def do(data):
        pos = {str(i): n for n, i in enumerate(ids)}
        data["items"].sort(key=lambda i: pos.get(i["id"], len(pos) + i.get("order", 0)))

    mutate_board(do, "שינוי סדר הפריטים בלוח ההצגה")
    return jsonify({"ok": True, "data": admin_payload()})


@app.route("/api/display/settings", methods=["POST"])
def api_settings():
    guard = require_editor()
    if guard:
        return guard
    body = request.get_json(force=True, silent=True) or {}

    def do(data):
        data["settings"] = clean_settings(body, data["settings"])

    mutate_board(do, "עדכון הגדרות לוח ההצגה")
    return jsonify({"ok": True, "data": admin_payload()})


@app.route("/api/display/upload", methods=["POST"])
def api_upload():
    guard = require_editor()
    if guard:
        return guard
    f = request.files.get("file")
    if not f or not f.filename:
        return jsonify({"error": "לא נבחר קובץ"}), 400
    base = _BAD_FILENAME_CHARS.sub("", os.path.basename(f.filename.replace("\\", "/"))).strip(" .")
    stem, ext = os.path.splitext(base)
    ext = ext.lower()
    kind = media_kind("x" + ext)
    if not kind:
        return jsonify({"error": "סוג קובץ לא נתמך. תמונות: jpg, png, gif, webp. סרטונים: mp4, webm."}), 400
    os.makedirs(MEDIA_DIR, exist_ok=True)
    name = "%s%s" % ((stem or "media")[:60], ext)
    if os.path.exists(os.path.join(MEDIA_DIR, name)):
        name = "%s_%s%s" % ((stem or "media")[:60], uuid.uuid4().hex[:5], ext)
    path = os.path.join(MEDIA_DIR, name)
    limit = MAX_IMAGE_BYTES if kind == "image" else MAX_VIDEO_BYTES
    tmp = path + ".part"
    size = 0
    try:
        with open(tmp, "wb") as out:
            while True:
                chunk = f.stream.read(1024 * 1024)
                if not chunk:
                    break
                size += len(chunk)
                if size > limit:
                    raise ValueError("הקובץ גדול מדי (עד %d MB ל%s)" % (limit // (1024 * 1024),
                                                                     "תמונה" if kind == "image" else "סרטון"))
                out.write(chunk)
        if size == 0:
            raise ValueError("הקובץ ריק")
        os.replace(tmp, path)
    except ValueError as e:
        if os.path.exists(tmp):
            os.remove(tmp)
        return jsonify({"error": str(e)}), 400
    logging.info("הועלה קובץ מדיה %s (%d KB) (%s)", name, size // 1024, actor_name() or "?")
    return jsonify({"ok": True, "name": name, "kind": kind, "data": admin_payload()})


@app.route("/api/display/media/<path:name>", methods=["DELETE"])
def api_delete_media(name):
    guard = require_editor()
    if guard:
        return guard
    if not media_exists(name):
        return jsonify({"error": "הקובץ לא נמצא"}), 404
    if any(i.get("media") == name for i in load_board()["items"]):
        return jsonify({"error": "הקובץ בשימוש בפריט בלוח. קודם מסירים אותו מהפריט."}), 400
    os.remove(os.path.join(MEDIA_DIR, name))
    logging.info("נמחק קובץ מדיה %s (%s)", name, actor_name() or "?")
    return jsonify({"ok": True, "data": admin_payload()})


AI_TARGETS = ("screen", "pa")


@app.route("/api/display/ai-request", methods=["POST"])
def api_ai_request():
    """בקשה ליצירת תוכן לימודי ע"י AI לפי קריטריונים. באב-הטיפוס הבקשה רק נשמרת (אין עדיין יצירה אוטומטית)."""
    guard = require_editor()
    if guard:
        return guard
    body = request.get_json(force=True, silent=True) or {}
    topic = str(body.get("topic") or "").strip()[:200]
    if not topic:
        return jsonify({"error": "צריך לכתוב נושא"}), 400
    req = {"id": _uid(), "topic": topic, "audience": str(body.get("audience") or "").strip()[:80],
           "goal": str(body.get("goal") or "").strip()[:400], "length": str(body.get("length") or "").strip()[:40],
           "target": body.get("target") if body.get("target") in AI_TARGETS else "screen",
           "status": "pending", "by": actor_name(), "created": datetime.now().isoformat(timespec="seconds")}

    def do(data):
        data["ai_requests"].append(req)
        data["ai_requests"] = data["ai_requests"][-50:]

    mutate_board(do, "בקשת תוכן AI ללוח ההצגה")
    return jsonify({"ok": True, "data": admin_payload()})


@app.route("/api/display/ai-request/<req_id>", methods=["DELETE"])
def api_ai_request_delete(req_id):
    guard = require_editor()
    if guard:
        return guard

    def do(data):
        data["ai_requests"] = [r for r in data["ai_requests"] if r.get("id") != req_id]

    mutate_board(do, "מחיקת בקשת תוכן AI")
    return jsonify({"ok": True, "data": admin_payload()})


@app.route("/api/display/shutdown", methods=["POST"])
def api_shutdown():
    """עצירת שרת הלוח (stop_display.bat). רק מהמחשב עצמו. לא נוגע במנוע הצלצולים."""
    if not request_is_local():
        return jsonify({"error": "רק מהמחשב עצמו"}), 403
    logging.info("שרת לוח ההצגה נעצר לפי בקשה")
    threading.Timer(0.3, lambda: os._exit(0)).start()
    return jsonify({"ok": True})


@app.errorhandler(413)
def too_large(_e):
    return jsonify({"error": "הקובץ גדול מדי"}), 413


def port_in_use(port):
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    s.settimeout(0.5)
    try:
        return s.connect_ex(("127.0.0.1", port)) == 0
    finally:
        s.close()


if __name__ == "__main__":
    port = int(os.environ.get("DISPLAY_PORT") or DISPLAY_PORT)
    if port_in_use(port):
        logging.error("פורט %d תפוס - כנראה שרת לוח ההצגה כבר רץ. יוצא.", port)
        sys.exit(1)
    os.makedirs(MEDIA_DIR, exist_ok=True)
    load_board()
    logging.info("שרת לוח ההצגה %s עולה על פורט %d (תיקייה: %s)", DISPLAY_VERSION, port, BASE_DIR)
    app.run(host="0.0.0.0", port=port, threaded=True, debug=False, use_reloader=False)
