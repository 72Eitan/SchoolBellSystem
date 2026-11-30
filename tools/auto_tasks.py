"""
auto_tasks.py  -  משימות אוטומטיות במחשב של היוצר (לא במחשב הצלצולים בבית הספר)

מופעל ע"י מתזמן המשימות של Windows (נרשם ב-auto_tasks_setup.bat), ברקע ובלי חלון:
  backup     גיבוי הפרויקט: commit ב-Git המקומי + העלאה ל-GitHub. רק אם יש שינויים.
             התיאור: logs\\next_backup_message.txt אם Claude השאיר שם תיאור לסבב, אחרת תיאור אוטומטי
             (תאריך, גרסה, הקבצים שהשתנו).
  extend     הארכת האתר במסלול החינמי של PythonAnywhere ("Run until 1 month from today"),
             ובדיקה שהאתר עונה. הסיסמה שמורה מוצפנת במחשב הזה בלבד (Windows DPAPI), מחוץ לפרויקט.
  check      בדיקה יומית: האתר, מרכז הבקרה וקישור הצפייה עונים. שולח מייל "בדיקה יומית" לתיבת Gmail
             של המערכת; מייל "תקין" נמחק אוטומטית (לאשפה) אחרי יום, מייל "תקלה" נשאר.
  ccbackup   גיבוי שבועי של נתוני מרכז הבקרה (מסד, מפתח חתימת הרישיונות, הגדרות) למחשב הזה,
             לתיקייה control_center_backups (לא נכנסת ל-Git). שומר את 8 האחרונים.
  setup      שמירת הפרטים (פעם אחת, בחלון): PythonAnywhere, כניסת יוצר למרכז הבקרה, Gmail. ובדיקה מיידית.
  status     הדפסת מצב ההרצות האחרונות.

כל הרצה נרשמת ב-logs\\auto_tasks.log ובמצב logs\\auto_tasks_state.json. בכישלון קופצת הודעה על המסך.
רק ספריות רגילות של Python (תואם 3.8).
"""

import ctypes
import getpass
import http.cookiejar
import io
import imaplib
import smtplib
import ssl
import zipfile
import json
import os
import re
import subprocess
import sys
import tempfile
import time
import urllib.parse
import urllib.request
from datetime import datetime, timedelta
from email.message import EmailMessage
from email.utils import formataddr

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
LOGS = os.path.join(ROOT, "logs")
LOG_FILE = os.path.join(LOGS, "auto_tasks.log")
STATE_FILE = os.path.join(LOGS, "auto_tasks_state.json")
NEXT_MESSAGE_FILE = os.path.join(LOGS, "next_backup_message.txt")
CRED_DIR = os.path.join(os.environ.get("LOCALAPPDATA") or os.path.expanduser("~"), "EtRatzon")
CRED_FILE = os.path.join(CRED_DIR, "pythonanywhere.bin")       # מוצפן ל-Windows של המשתמש הזה בלבד
CC_CRED_FILE = os.path.join(CRED_DIR, "control_center.bin")    # כניסת יוצר למרכז הבקרה (לגיבוי השבועי)
MAIL_CRED_FILE = os.path.join(CRED_DIR, "gmail.bin")           # Gmail + סיסמת אפליקציה (לבדיקה היומית)
SETTINGS_FILE = os.path.join(CRED_DIR, "settings.json")        # לא סודי: קישור הצפייה לבדיקה
CC_URL = os.environ.get("ETR_CC_URL", "https://etratzon.pythonanywhere.com")
VIEW_TOKEN_DEFAULT = "G9QyuRipVxxh"
CC_BACKUP_DIR = os.path.join(ROOT, "control_center_backups")
CC_BACKUP_KEEP = 8
DAILY_OK_TAG = "ERDAILYOK"        # מילה באנגלית בנושא, כדי למצוא את המיילים "תקין" ולמחוק אחרי יום
PA_HOST = os.environ.get("ETR_PA_HOST", "https://www.pythonanywhere.com")
PA_USER_DEFAULT = "etratzon"
MAX_FILE_BYTES = 50 * 1024 * 1024        # GitHub דוחה קבצים מעל 100MB; עוצרים הרבה לפני
UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) EtRatzonAutoTasks/1.0"
INTERACTIVE = sys.stdout is not None and hasattr(sys.stdout, "isatty") and sys.stdout.isatty()

os.makedirs(LOGS, exist_ok=True)


def log(msg):
    line = "%s  %s" % (datetime.now().strftime("%Y-%m-%d %H:%M:%S"), msg)
    try:
        with open(LOG_FILE, "a", encoding="utf-8") as f:
            f.write(line + "\n")
    except OSError:
        pass
    if INTERACTIVE:
        try:
            print(msg)
        except UnicodeEncodeError:
            pass


def set_state(task, ok, message):
    try:
        with open(STATE_FILE, "r", encoding="utf-8") as f:
            state = json.load(f)
    except Exception:
        state = {}
    state[task] = {"ok": bool(ok), "message": message, "at": datetime.now().isoformat(timespec="seconds")}
    tmp = STATE_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(state, f, ensure_ascii=False, indent=2)
    os.replace(tmp, STATE_FILE)


def alert(title, text):
    """הודעה על המסך (רק בכישלון). לא חוסם הרצה ידנית בחלון."""
    log("התראה: " + text)
    if INTERACTIVE or os.name != "nt":
        return
    try:
        ctypes.windll.user32.MessageBoxW(None, text, title, 0x30 | 0x40000)    # אזהרה + תמיד למעלה
    except Exception:
        pass


# ------------------------------------------------------------------ גיבוי
def git(*args):
    env = dict(os.environ, GIT_TERMINAL_PROMPT="0")          # בלי לחכות לסיסמה בחלון שאף אחד לא רואה
    kw = {"creationflags": 0x08000000} if os.name == "nt" else {}     # CREATE_NO_WINDOW
    return subprocess.run(["git"] + list(args), cwd=ROOT, capture_output=True, text=True,
                          encoding="utf-8", errors="replace", env=env, **kw)


def read_version(path, pattern):
    try:
        with open(os.path.join(ROOT, path), "r", encoding="utf-8") as f:
            m = re.search(pattern, f.read())
        return m.group(1) if m else ""
    except OSError:
        return ""


def auto_message(lines):
    ver = read_version("src/web_server.py", r'SERVER_VERSION\s*=\s*"([^"]+)"')
    cc = read_version("control_center/server.py", r'APP_VERSION\s*=\s*"([^"]+)"')
    names = [l[3:].strip().strip('"') for l in lines]
    shown = ", ".join(os.path.basename(n.rstrip("/")) or n for n in names[:8])
    more = " ועוד %d" % (len(names) - 8) if len(names) > 8 else ""
    head = "גיבוי אוטומטי %s" % datetime.now().strftime("%d/%m/%Y %H:%M")
    if ver:
        head += " (גרסה %s%s)" % (ver, ", מרכז בקרה " + cc if cc else "")
    return "%s\n\n%d קבצים: %s%s" % (head, len(names), shown, more)


def task_backup():
    try:
        r = git("rev-parse", "--abbrev-ref", "HEAD")
    except FileNotFoundError:
        return False, "Git לא מותקן במחשב"
    if r.returncode != 0:
        return False, "התיקייה אינה מאגר Git: " + r.stderr.strip()[:200]
    status = git("status", "--porcelain").stdout
    lines = [l for l in status.splitlines() if l.strip()]
    committed = ""
    if lines:
        big = []
        for l in lines:
            p = os.path.join(ROOT, l[3:].strip().strip('"'))
            if os.path.isfile(p) and os.path.getsize(p) > MAX_FILE_BYTES:
                big.append(l[3:].strip())
        if big:
            return False, "קבצים גדולים מדי לגיבוי (מעל 50MB): %s. יש להוסיף אותם ל-.gitignore." % ", ".join(big[:5])
        msg = ""
        try:
            with open(NEXT_MESSAGE_FILE, "r", encoding="utf-8") as f:
                msg = f.read().strip()
        except OSError:
            pass
        if not msg:
            msg = auto_message(lines)
        r = git("add", "-A")
        if r.returncode != 0:
            return False, "git add נכשל: " + r.stderr.strip()[:300]
        fd, path = tempfile.mkstemp(suffix=".txt")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                f.write(msg + "\n")
            r = git("commit", "-F", path)
        finally:
            os.remove(path)
        if r.returncode != 0:
            return False, "commit נכשל: " + (r.stdout + r.stderr).strip()[:300]
        committed = git("log", "-1", "--format=%h").stdout.strip()
        try:
            os.remove(NEXT_MESSAGE_FILE)
        except OSError:
            pass
        log("נשמר ב-Git המקומי: %s (%d קבצים) - %s" % (committed, len(lines), msg.splitlines()[0]))
    ahead = git("rev-list", "--count", "@{u}..HEAD")
    if not committed and ahead.returncode == 0 and ahead.stdout.strip() == "0":
        return True, "אין שינויים - אין צורך בגיבוי"
    r = git("push", "origin", "HEAD")
    if r.returncode != 0:
        err = (r.stderr or r.stdout).strip()
        hint = ""
        if "rejected" in err or "fetch first" in err:
            hint = " (ב-GitHub יש שינויים שאין כאן: להריץ git pull ואז שוב)"
        elif "Authentication" in err or "could not read Username" in err or "terminal prompts disabled" in err:
            hint = " (צריך להתחבר ל-GitHub פעם אחת: להריץ backup_git.bat בחלון)"
        return False, "ההעלאה ל-GitHub נכשלה%s. %s%s" % (" - הגיבוי המקומי נשמר" if committed else "", hint, err[-200:])
    return True, "גובה ל-GitHub" + (": " + committed if committed else " (commits שחיכו להעלאה)")


# ------------------------------------------------------------------ סיסמה מוצפנת (Windows DPAPI)
class _Blob(ctypes.Structure):
    _fields_ = [("cbData", ctypes.c_uint32), ("pbData", ctypes.POINTER(ctypes.c_char))]


def _dpapi(data, protect):
    if os.name != "nt":
        raise RuntimeError("שמירת סיסמה מוצפנת זמינה רק ב-Windows")
    buf = ctypes.create_string_buffer(data, len(data))
    src = _Blob(len(data), ctypes.cast(buf, ctypes.POINTER(ctypes.c_char)))
    out = _Blob()
    fn = ctypes.windll.crypt32.CryptProtectData if protect else ctypes.windll.crypt32.CryptUnprotectData
    ok = fn(ctypes.byref(src), None, None, None, None, 0x1, ctypes.byref(out))      # 0x1 = בלי חלון
    if not ok:
        raise RuntimeError("ההצפנה של Windows נכשלה")
    try:
        return ctypes.string_at(out.pbData, out.cbData)
    finally:
        ctypes.windll.kernel32.LocalFree(out.pbData)


def save_secret(path, data):
    os.makedirs(CRED_DIR, exist_ok=True)
    blob = _dpapi(json.dumps(data).encode("utf-8"), True)
    with open(path, "wb") as f:
        f.write(blob)


def load_secret(path):
    with open(path, "rb") as f:
        return json.loads(_dpapi(f.read(), False).decode("utf-8"))


def save_cred(user, password):
    save_secret(CRED_FILE, {"u": user, "p": password})


def load_cred():
    d = load_secret(CRED_FILE)
    return d["u"], d["p"]


def load_settings():
    try:
        with open(SETTINGS_FILE, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {}


def save_settings(d):
    os.makedirs(CRED_DIR, exist_ok=True)
    with open(SETTINGS_FILE, "w", encoding="utf-8") as f:
        json.dump(d, f, ensure_ascii=False, indent=2)


# ------------------------------------------------------------------ הארכת האתר ב-PythonAnywhere
def _opener():
    jar = http.cookiejar.CookieJar()
    op = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(jar))
    op.addheaders = [("User-Agent", UA)]
    return op, jar


def _csrf(html):
    m = re.search(r'name=["\']csrfmiddlewaretoken["\']\s+value=["\']([^"\']+)', html) or \
        re.search(r'value=["\']([^"\']+)["\']\s+name=["\']csrfmiddlewaretoken', html)
    return m.group(1) if m else ""


def _post(op, url, fields, referer):
    data = urllib.parse.urlencode(fields).encode("utf-8")
    req = urllib.request.Request(url, data=data, headers={"Referer": referer, "Content-Type": "application/x-www-form-urlencoded"})
    with op.open(req, timeout=40) as r:
        return r.geturl(), r.read().decode("utf-8", "replace")


def _get(op, url):
    with op.open(url, timeout=40) as r:
        return r.geturl(), r.read().decode("utf-8", "replace")


def _expiry_text(html):
    text = re.sub(r"<[^>]+>", " ", html)
    text = re.sub(r"\s+", " ", text)
    m = re.search(r"(?:disabled|expire[sd]?) on ([A-Z][a-z]+day,? \d{1,2} [A-Z][a-z]+ \d{4}|[A-Z][a-z]+ \d{1,2}(?:st|nd|rd|th)?,? \d{4}|\d{4}-\d{2}-\d{2})", text)
    return m.group(1) if m else ""


def site_ok(user):
    url = os.environ.get("ETR_SITE_URL") or "https://%s.pythonanywhere.com/" % user
    try:
        req = urllib.request.Request(url, headers={"User-Agent": UA})
        with urllib.request.urlopen(req, timeout=40) as r:
            body = r.read(20000).decode("utf-8", "replace")
        return "Coming Soon" not in body and "coming soon" not in body.lower()[:3000]
    except urllib.error.HTTPError as e:
        return e.code < 500 and e.code != 404      # מסך כניסה של מרכז הבקרה = האתר חי
    except Exception:
        return False


def task_extend():
    try:
        user, password = load_cred()
    except FileNotFoundError:
        return False, "לא נשמרו פרטי PythonAnywhere. להריץ פעם אחת: auto_tasks_setup.bat"
    except Exception as e:
        return False, "לא ניתן לקרוא את הפרטים השמורים (%s). להריץ שוב auto_tasks_setup.bat" % e
    op, _ = _opener()
    login = PA_HOST + "/login/"
    try:
        _, html = _get(op, login)
        token = _csrf(html)
        if not token:
            return False, "דף הכניסה של PythonAnywhere השתנה (אין csrf). צריך לעדכן את הסקריפט."
        final, html = _post(op, login, {"csrfmiddlewaretoken": token, "auth-username": user, "auth-password": password,
                                        "login_view-current_step": "auth"}, login)
        if "/login" in urllib.parse.urlparse(final).path:
            if "token" in html.lower() and ("two" in html.lower() or "2fa" in html.lower()):
                return False, "בחשבון מופעל אימות דו-שלבי - הארכה אוטומטית לא אפשרית. להאריך ידנית."
            return False, "הכניסה ל-PythonAnywhere נכשלה (שם משתמש או סיסמה). להריץ שוב auto_tasks_setup.bat"
        webapps = "%s/user/%s/webapps/" % (PA_HOST, user)
        _, html = _get(op, webapps)
        before = _expiry_text(html)
        m = re.search(r'<form[^>]+action=["\']([^"\']*/extend/?)["\'][^>]*>(.*?)</form>', html, re.S | re.I)
        if not m:
            try:
                with open(os.path.join(LOGS, "pa_webapps_page.html"), "w", encoding="utf-8") as f:
                    f.write(html)
            except OSError:
                pass
            if before:
                return site_ok(user), "לא נמצא כפתור הארכה (אולי כבר מוארך / חשבון בתשלום). פג תוקף: %s" % before
            return False, "לא נמצא כפתור ההארכה בדף Web של PythonAnywhere (נשמר logs\\pa_webapps_page.html)"
        action = urllib.parse.urljoin(webapps, m.group(1))
        token = _csrf(m.group(2)) or _csrf(html)
        _, html2 = _post(op, action, {"csrfmiddlewaretoken": token}, webapps)
        _, html3 = _get(op, webapps)
        after = _expiry_text(html3) or _expiry_text(html2)
        try:
            _get(op, PA_HOST + "/logout/")
        except Exception:
            pass
    except urllib.error.HTTPError as e:
        return False, "PythonAnywhere החזיר שגיאה %s" % e.code
    except Exception as e:
        return False, "אין חיבור ל-PythonAnywhere (%s)" % e
    up = site_ok(user)
    msg = "האתר הוארך" + (" עד %s" % after if after else "") + ("" if before == after or not before else " (היה: %s)" % before)
    if not up:
        return False, msg + ", אבל https://%s.pythonanywhere.com לא עונה. לבדוק ב-Web ← Reload." % user
    return True, msg + ". האתר עונה."


# ------------------------------------------------------------------ בדיקה יומית + מייל שנמחק אחרי יום
def _fetch(url, limit=200000):
    req = urllib.request.Request(url, headers={"User-Agent": UA})
    try:
        with urllib.request.urlopen(req, timeout=40) as r:
            return r.getcode(), r.read(limit).decode("utf-8", "replace")
    except urllib.error.HTTPError as e:
        return e.code, ""


def site_checks():
    """רשימת (שם, תקין?, פרטים)."""
    token = load_settings().get("view_token") or VIEW_TOKEN_DEFAULT
    out = []
    try:
        code, body = _fetch(CC_URL + "/")
        out.append(("האתר עונה", code == 200 and "coming soon" not in body.lower()[:5000],
                    "קוד %s%s" % (code, ", מציג Coming Soon (פג תוקף)" if "coming soon" in body.lower()[:5000] else "")))
    except Exception as e:
        out.append(("האתר עונה", False, "אין חיבור: %s" % e))
    try:
        code, body = _fetch(CC_URL + "/api/version")
        ver = json.loads(body).get("version", "") if code == 200 else ""
        out.append(("מרכז הבקרה", bool(ver), ("גרסה " + ver) if ver else "קוד %s" % code))
    except Exception as e:
        out.append(("מרכז הבקרה", False, str(e)[:120]))
    try:
        code, body = _fetch(CC_URL + "/api/view/" + token)
        ok = code == 200 and json.loads(body).get("ok") is not False
        out.append(("קישור הצפייה", ok, "קוד %s" % code))
    except Exception as e:
        out.append(("קישור הצפייה", False, str(e)[:120]))
    return out


def mail_cred():
    d = load_secret(MAIL_CRED_FILE)
    return d["user"], d["app_password"]


def smtp_send(user, pw, subject, text):
    msg = EmailMessage()
    msg["Subject"] = subject
    msg["From"] = formataddr(("עת רצון - בדיקה אוטומטית", user))
    msg["To"] = user
    msg.set_content(text)
    with smtplib.SMTP("smtp.gmail.com", 587, timeout=40) as s:
        s.starttls(context=ssl.create_default_context())
        s.login(user, pw)
        s.send_message(msg)


def _special_folder(imap, flag):
    """שם התיקייה עם הדגל (\\All, \\Trash) - בעברית / אנגלית לפי שפת Gmail."""
    typ, data = imap.list()
    for line in data or []:
        line = line.decode("utf-8", "replace") if isinstance(line, bytes) else str(line)
        if flag in line:
            m = re.search(r'"([^"]+)"\s*$', line) or re.search(r"\s(\S+)\s*$", line)
            if m:
                return m.group(1)
    return None


def delete_old_ok_mails(user, pw, imap_factory=None):
    """מעביר לאשפה את מיילי "בדיקה יומית - תקין" שנשלחו לפני יותר מיום. מחזיר כמה נמחקו."""
    imap = (imap_factory or (lambda: imaplib.IMAP4_SSL("imap.gmail.com", 993)))()
    try:
        imap.login(user, pw)
        all_box = _special_folder(imap, "\\All") or "INBOX"
        trash = _special_folder(imap, "\\Trash")
        imap.select('"%s"' % all_box)
        typ, data = imap.uid("SEARCH", "X-GM-RAW", '"subject:%s older_than:1d"' % DAILY_OK_TAG)
        if typ != "OK":       # לא Gmail: לפי תאריך
            before = (datetime.now() - timedelta(days=1)).strftime("%d-%b-%Y")
            typ, data = imap.uid("SEARCH", None, "SUBJECT", DAILY_OK_TAG, "SENTBEFORE", before)
        uids = (data[0] or b"").split() if data else []
        if not uids:
            return 0
        seq = b",".join(uids).decode()
        if trash:
            typ, _ = imap.uid("MOVE", seq, '"%s"' % trash)
            if typ != "OK":
                imap.uid("COPY", seq, '"%s"' % trash)
                imap.uid("STORE", seq, "+FLAGS", "(\\Deleted)")
                imap.expunge()
        else:
            imap.uid("STORE", seq, "+FLAGS", "(\\Deleted)")
            imap.expunge()
        return len(uids)
    finally:
        try:
            imap.logout()
        except Exception:
            pass


def task_check():
    checks = site_checks()
    ok = all(c[1] for c in checks)
    lines = ["%s %s - %s" % ("✔" if c[1] else "✖", c[0], c[2]) for c in checks]
    state = {}
    try:
        with open(STATE_FILE, "r", encoding="utf-8") as f:
            state = json.load(f)
    except Exception:
        pass
    for key, title in (("backup", "גיבוי אחרון ל-GitHub"), ("extend", "הארכת האתר"), ("ccbackup", "גיבוי מרכז הבקרה")):
        st = state.get(key)
        if st:
            lines.append("%s %s (%s): %s" % ("✔" if st.get("ok") else "✖", title, st.get("at", "")[:16].replace("T", " "),
                                             st.get("message", "")))
    summary = "; ".join("%s: %s" % (c[0], "תקין" if c[1] else "תקלה - " + c[2]) for c in checks)
    try:
        user, pw = mail_cred()
    except FileNotFoundError:
        return ok, summary + " (לא נשלח מייל: Gmail לא הוגדר - להריץ auto_tasks_setup.bat)"
    except Exception as e:
        return False, summary + " (לא ניתן לקרוא את פרטי Gmail: %s)" % e
    day = datetime.now().strftime("%d/%m/%Y")
    if ok:
        subject = "עת רצון - בדיקה יומית %s: הכל תקין %s" % (day, DAILY_OK_TAG)
        note = "\n\n(מייל זה יימחק אוטומטית אחרי יום.)"
    else:
        subject = "עת רצון - בדיקה יומית %s: תקלה!" % day
        note = "\n\nמה לעשות: אם האתר מציג Coming Soon - להיכנס ל-PythonAnywhere ← Web ← Run until 1 month from today ← Reload."
    try:
        smtp_send(user, pw, subject, "\n".join(lines) + note)
    except smtplib.SMTPAuthenticationError:
        return False, summary + ". שליחת המייל נכשלה: Gmail דחה את הסיסמה (להריץ שוב auto_tasks_setup.bat)"
    except Exception as e:
        return False, summary + ". שליחת המייל נכשלה: %s" % e
    deleted = ""
    try:
        n = delete_old_ok_mails(user, pw)
        if n:
            deleted = " נמחקו %d מיילי בדיקה ישנים." % n
    except Exception as e:
        log("מחיקת מיילי בדיקה ישנים נכשלה: %s" % e)
    return ok, summary + ". נשלח מייל." + deleted


# ------------------------------------------------------------------ גיבוי שבועי של נתוני מרכז הבקרה
def task_ccbackup():
    try:
        d = load_secret(CC_CRED_FILE)
    except FileNotFoundError:
        return False, "לא נשמרה כניסה למרכז הבקרה. להריץ auto_tasks_setup.bat"
    except Exception as e:
        return False, "לא ניתן לקרוא את פרטי מרכז הבקרה (%s)" % e
    op, _ = _opener()
    try:
        req = urllib.request.Request(CC_URL + "/api/login", data=json.dumps({"username": d["u"], "password": d["p"]}).encode("utf-8"),
                                     headers={"Content-Type": "application/json"})
        try:
            with op.open(req, timeout=40) as r:
                r.read()
        except urllib.error.HTTPError as e:
            if e.code == 401:
                return False, "הכניסה למרכז הבקרה נכשלה (שם משתמש או סיסמה). להריץ auto_tasks_setup.bat"
            return False, "מרכז הבקרה החזיר שגיאה %s בכניסה" % e.code
        try:
            with op.open(CC_URL + "/api/backup/full", timeout=120) as r:
                data = r.read()
        except urllib.error.HTTPError as e:
            if e.code == 404:
                return False, "מרכז הבקרה עוד בגרסה ישנה (אין גיבוי מלא). להעלות את cc14 ל-PythonAnywhere"
            return False, "הורדת הגיבוי נכשלה (שגיאה %s)" % e.code
        try:
            req = urllib.request.Request(CC_URL + "/api/logout", data=b"{}", headers={"Content-Type": "application/json"})
            op.open(req, timeout=20).read()
        except Exception:
            pass
    except Exception as e:
        return False, "אין חיבור למרכז הבקרה (%s)" % e
    try:
        z = zipfile.ZipFile(io.BytesIO(data))
        names = z.namelist()
        if z.testzip() is not None or "data/control_center.db" not in names:
            return False, "הגיבוי שהתקבל פגום"
    except zipfile.BadZipFile:
        return False, "הגיבוי שהתקבל אינו קובץ zip"
    os.makedirs(CC_BACKUP_DIR, exist_ok=True)
    path = os.path.join(CC_BACKUP_DIR, "etratzon-cc-%s.zip" % datetime.now().strftime("%Y%m%d-%H%M"))
    with open(path + ".tmp", "wb") as f:
        f.write(data)
    os.replace(path + ".tmp", path)
    old = sorted(f for f in os.listdir(CC_BACKUP_DIR) if f.startswith("etratzon-cc-") and f.endswith(".zip"))
    for f in old[:-CC_BACKUP_KEEP]:
        try:
            os.remove(os.path.join(CC_BACKUP_DIR, f))
        except OSError:
            pass
    key = "" if "data/license_signing.key" in names else " (שימו לב: אין בו מפתח חתימת רישיונות)"
    return True, "נשמר %s (%d KB)%s" % (os.path.basename(path), len(data) // 1024, key)


def _ask_secret(title, path, fields, default_user=""):
    """מבקש פרטים ושומר מוצפן. Enter ריק בשם = לדלג (משאיר את מה ששמור)."""
    have = os.path.exists(path)
    print("\n--- %s %s" % (title, "(saved already - press Enter to keep)" if have else ""))
    user = input("%s%s: " % (fields[0], " [%s]" % default_user if default_user else "")).strip() or default_user
    if not user:
        print("Skipped.")
        return False
    pw = getpass.getpass("%s (not shown while typing): " % fields[1])
    if not pw:
        print("Skipped." if have else "Skipped (no password).")
        return False
    return user, re.sub(r"\s+", "", pw) if "app" in fields[1].lower() else pw


def task_setup():
    print("Et Ratzon automatic tasks - one time setup. Everything is saved encrypted on this computer only")
    print("(this Windows user). Not in the project and not on GitHub. Press Enter to skip a part.")
    results = []
    r = _ask_secret("1/3 PythonAnywhere (automatic site extension)", CRED_FILE, ("User name", "Password"), PA_USER_DEFAULT)
    if r:
        save_cred(*r)
    r = _ask_secret("2/3 Control center owner login (weekly backup of its data)", CC_CRED_FILE, ("Owner user name", "Owner password"))
    if r:
        save_secret(CC_CRED_FILE, {"u": r[0], "p": r[1]})
    print("Gmail of the system: the same address as in the control center mail settings, with a 16 letter app password")
    r = _ask_secret("3/3 Gmail (daily check e-mail)", MAIL_CRED_FILE, ("Gmail address", "App password"))
    if r:
        save_secret(MAIL_CRED_FILE, {"user": r[0], "app_password": r[1]})
    st = load_settings()
    tok = input("\nView link code to check [%s]: " % (st.get("view_token") or VIEW_TOKEN_DEFAULT)).strip()
    st["view_token"] = tok or st.get("view_token") or VIEW_TOKEN_DEFAULT
    save_settings(st)
    print("\nRunning everything once now...")
    all_ok = True
    for name, fn in (("extend", task_extend), ("ccbackup", task_ccbackup), ("check", task_check)):
        ok, msg = fn()
        set_state(name, ok, msg)
        log("%s: %s - %s" % (name, "הצליח" if ok else "נכשל", msg))
        all_ok = all_ok and ok
        results.append("%s: %s" % (name, "OK" if ok else "FAILED"))
        print(name + ": " + ("OK" if ok else "FAILED (see logs\\auto_tasks.log)"))
    return all_ok, "הגדרה הסתיימה: " + ", ".join(results)


TASK_XML = """<?xml version="1.0" encoding="UTF-16"?>
<Task version="1.2" xmlns="http://schemas.microsoft.com/windows/2004/02/mit/task">
  <RegistrationInfo><Description>{desc}</Description></RegistrationInfo>
  <Triggers><CalendarTrigger><StartBoundary>{start}</StartBoundary><Enabled>true</Enabled>{sched}</CalendarTrigger></Triggers>
  <Principals><Principal id="Author"><LogonType>InteractiveToken</LogonType><RunLevel>LeastPrivilege</RunLevel></Principal></Principals>
  <Settings>
    <MultipleInstancesPolicy>IgnoreNew</MultipleInstancesPolicy>
    <DisallowStartIfOnBatteries>false</DisallowStartIfOnBatteries><StopIfGoingOnBatteries>false</StopIfGoingOnBatteries>
    <StartWhenAvailable>true</StartWhenAvailable><RunOnlyIfNetworkAvailable>true</RunOnlyIfNetworkAvailable>
    <ExecutionTimeLimit>PT30M</ExecutionTimeLimit><Enabled>true</Enabled><Hidden>false</Hidden>
  </Settings>
  <Actions Context="Author"><Exec><Command>{cmd}</Command><Arguments>{args}</Arguments><WorkingDirectory>{cwd}</WorkingDirectory></Exec></Actions>
</Task>
"""
SCHEDULES = {
    # גיבוי: כל ערב 22:30. אם המחשב היה כבוי - בהדלקה הבאה (StartWhenAvailable)
    "EtRatzon Backup": ("backup", "T22:30:00", "<ScheduleByDay><DaysInterval>1</DaysInterval></ScheduleByDay>",
                        "Et Ratzon: automatic Git + GitHub backup (only when something changed)"),
    # הארכת האתר: פעמיים בשבוע (ראשון ורביעי 10:00) - התפוגה היא חודש, כך שיש מרווח גדול גם אם המחשב כבוי כמה ימים
    "EtRatzon Site Extend": ("extend", "T10:00:00",
                             "<ScheduleByWeek><WeeksInterval>1</WeeksInterval><DaysOfWeek><Sunday/><Wednesday/></DaysOfWeek></ScheduleByWeek>",
                             "Et Ratzon: extend the free PythonAnywhere site and check that it answers"),
    # בדיקה יומית ומייל: כל בוקר 07:40 (לפני תחילת היום בבתי הספר)
    "EtRatzon Daily Check": ("check", "T07:40:00", "<ScheduleByDay><DaysInterval>1</DaysInterval></ScheduleByDay>",
                             "Et Ratzon: daily check of the site, control center and view link, with an e-mail"),
    # גיבוי נתוני מרכז הבקרה: כל חמישי 21:30
    "EtRatzon CC Backup": ("ccbackup", "T21:30:00",
                           "<ScheduleByWeek><WeeksInterval>1</WeeksInterval><DaysOfWeek><Thursday/></DaysOfWeek></ScheduleByWeek>",
                           "Et Ratzon: weekly backup of the control center data to this computer"),
}


def task_install():
    from xml.sax.saxutils import escape
    exe = os.path.join(os.path.dirname(sys.executable), "pythonw.exe")
    if not os.path.exists(exe):
        exe = sys.executable
    script = os.path.abspath(__file__)
    start = datetime.now().strftime("%Y-%m-%d")
    done = []
    for name, (task, at, sched, desc) in SCHEDULES.items():
        xml = TASK_XML.format(desc=escape(desc), start=start + at, sched=sched, cmd=escape(exe),
                              args=escape('"%s" %s' % (script, task)), cwd=escape(ROOT))
        fd, path = tempfile.mkstemp(suffix=".xml")
        with os.fdopen(fd, "w", encoding="utf-16") as f:
            f.write(xml)
        try:
            r = subprocess.run(["schtasks", "/Create", "/TN", name, "/XML", path, "/F"], capture_output=True, text=True)
        finally:
            os.remove(path)
        if r.returncode != 0:
            return False, "רישום המשימה %s נכשל: %s" % (name, (r.stderr or r.stdout).strip()[:300])
        done.append(name)
        print("Scheduled: " + name)
    return True, "נרשמו במתזמן המשימות של Windows: " + ", ".join(done)


TASKS = {"backup": task_backup, "extend": task_extend, "check": task_check, "ccbackup": task_ccbackup,
         "setup": task_setup, "install": task_install}
TITLES = {"backup": "עת רצון - גיבוי אוטומטי", "extend": "עת רצון - הארכת האתר", "check": "עת רצון - בדיקה יומית",
          "ccbackup": "עת רצון - גיבוי מרכז הבקרה", "setup": "עת רצון - הגדרה", "install": "עת רצון - התקנת משימות"}


def main():
    name = sys.argv[1] if len(sys.argv) > 1 else ""
    if name == "status":
        try:
            with open(STATE_FILE, "r", encoding="utf-8") as f:
                print(f.read())
        except OSError:
            print("עוד לא רצו משימות.")
        return 0
    if name not in TASKS:
        print(__doc__)
        return 2
    try:
        ok, message = TASKS[name]()
    except Exception as e:
        ok, message = False, "שגיאה לא צפויה: %s" % e
    log("%s: %s - %s" % (name, "הצליח" if ok else "נכשל", message))
    if name not in ("install", "setup"):
        set_state(name, ok, message)
    if not ok:
        alert(TITLES[name], message)
    if INTERACTIVE:
        try:
            print(("\nOK: " if ok else "\nFAILED: ") + message)
        except UnicodeEncodeError:
            print("\nOK" if ok else "\nFAILED - details in logs\\auto_tasks.log")
    return 0 if ok else 1


if __name__ == "__main__":
    code = main()
    if INTERACTIVE and "--no-pause" not in sys.argv and (len(sys.argv) < 2 or sys.argv[1] != "install"):
        try:
            input("\nPress Enter to close...")
        except EOFError:
            pass
    sys.exit(code)
