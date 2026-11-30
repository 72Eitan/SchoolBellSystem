"""
audio_trim.py
חיתוך קטע מתוך קובץ שמע, בפייתון טהור - בלי ספריות חדשות ובלי קידוד מחדש.
תואם Python 3.8 ו-Windows 7 (כמו כל הקוד במחשב הצלצולים).

MP3: העתקת פריימים (frames) בלי לפענח ולקודד מחדש - אין אובדן איכות, הקובץ קטן,
     והדיוק הוא גודל פריים אחד (כ-26 מילישניות ב-44.1kHz).
WAV: חיתוך מדויק לדגימה דרך מודול wave שבספרייה התקנית.

ה-Fade לא נשרף לתוך הקובץ בכוונה: המנוע (main.py) עושה fade-in/fade-out בעצמו
לפי שדות fade_in_s / fade_out_s של האירוע, ושריפה הייתה יוצרת דעיכה כפולה.
"""

import os
import wave

# ============================================================
# MP3: טבלאות לפי התקן ISO/IEC 11172-3 ו-13818-3
# ============================================================
# [version_index][bitrate_index] -> kbps.  version_index: 0=MPEG1, 1=MPEG2, 2=MPEG2.5
_BITRATES_L3 = {
    0: [0, 32, 40, 48, 56, 64, 80, 96, 112, 128, 160, 192, 224, 256, 320, 0],
    1: [0, 8, 16, 24, 32, 40, 48, 56, 64, 80, 96, 112, 128, 144, 160, 0],
}
_BITRATES_L2 = {
    0: [0, 32, 48, 56, 64, 80, 96, 112, 128, 160, 192, 224, 256, 320, 384, 0],
    1: [0, 8, 16, 24, 32, 40, 48, 56, 64, 80, 96, 112, 128, 144, 160, 0],
}
_BITRATES_L1 = {
    0: [0, 32, 64, 96, 128, 160, 192, 224, 256, 288, 320, 352, 384, 416, 448, 0],
    1: [0, 32, 48, 56, 64, 80, 96, 112, 128, 144, 160, 176, 192, 224, 256, 0],
}
_SAMPLE_RATES = {0: [44100, 48000, 32000, 0],      # MPEG1
                 1: [22050, 24000, 16000, 0],      # MPEG2
                 2: [11025, 12000, 8000, 0]}       # MPEG2.5

MIN_CLIP_SECONDS = 0.5
MAX_CLIP_SECONDS = 15 * 60


class TrimError(Exception):
    """שגיאה שאפשר להציג למשתמש כמו שהיא (בעברית)."""


def _id3_size(data):
    """אורך תג ID3v2 בתחילת הקובץ (0 אם אין)."""
    if len(data) < 10 or data[0:3] != b"ID3":
        return 0
    flags = data[5]
    size = 0
    for b in data[6:10]:          # syncsafe: 7 ביט בכל בייט
        size = (size << 7) | (b & 0x7F)
    total = 10 + size
    if flags & 0x10:              # footer
        total += 10
    return total


def _parse_frame_header(data, pos):
    """מחזיר (אורך הפריים בבתים, מספר דגימות, תדר דגימה) או None אם אין כאן כותרת תקינה."""
    if pos + 4 > len(data):
        return None
    h0, h1, h2, h3 = data[pos], data[pos + 1], data[pos + 2], data[pos + 3]
    if h0 != 0xFF or (h1 & 0xE0) != 0xE0:
        return None
    version_bits = (h1 >> 3) & 0x03      # 00=2.5, 01=reserved, 10=2, 11=1
    if version_bits == 1:
        return None
    version_index = {3: 0, 2: 1, 0: 2}[version_bits]
    layer_bits = (h1 >> 1) & 0x03        # 01=III, 10=II, 11=I
    if layer_bits == 0:
        return None
    layer = {1: 3, 2: 2, 3: 1}[layer_bits]
    bitrate_index = (h2 >> 4) & 0x0F
    rate_index = (h2 >> 2) & 0x03
    padding = (h2 >> 1) & 0x01
    if bitrate_index in (0, 15) or rate_index == 3:
        return None                       # free-format או ערך אסור - לא נתמך
    sample_rate = _SAMPLE_RATES[version_index][rate_index]
    if not sample_rate:
        return None
    table_key = 0 if version_index == 0 else 1
    if layer == 3:
        bitrate = _BITRATES_L3[table_key][bitrate_index]
        samples = 1152 if version_index == 0 else 576
        length = (144000 * bitrate) // sample_rate + padding
    elif layer == 2:
        bitrate = _BITRATES_L2[table_key][bitrate_index]
        samples = 1152
        length = (144000 * bitrate) // sample_rate + padding
    else:
        bitrate = _BITRATES_L1[table_key][bitrate_index]
        samples = 384
        length = ((12000 * bitrate) // sample_rate + padding) * 4
    if not bitrate or length < 24:
        return None
    return length, samples, sample_rate


def _is_vbr_header_frame(data, pos, length):
    """פריים שמכיל רק Xing / Info / VBRI (טבלת VBR) ולא שמע - לא מעתיקים אותו,
    כי ספירת הפריימים וה-TOC שבו לא נכונים לקטע מחותך."""
    chunk = data[pos:pos + min(length, 200)]
    return b"Xing" in chunk or b"Info" in chunk or b"VBRI" in chunk


def mp3_frames(data):
    """אינדקס פריימים: [(offset, length, seconds_duration), ...]. מדלג על ID3 ועל פריים VBR."""
    pos = _id3_size(data)
    frames = []
    misses = 0
    end = len(data)
    while pos + 4 <= end:
        parsed = _parse_frame_header(data, pos)
        if not parsed:
            if data[pos:pos + 3] == b"TAG" and end - pos <= 128 + 1:
                break                      # ID3v1 בסוף הקובץ
            pos += 1                       # סנכרון מחדש
            misses += 1
            if misses > 2 * 1024 * 1024:   # אין פריימים הגיוניים - לא MP3
                break
            continue
        length, samples, sample_rate = parsed
        if not frames and _is_vbr_header_frame(data, pos, length):
            pos += length
            continue
        frames.append((pos, length, samples / float(sample_rate)))
        pos += length
    return frames


def mp3_duration(path):
    with open(path, "rb") as f:
        data = f.read()
    return sum(fr[2] for fr in mp3_frames(data))


def _trim_mp3(src, dst, start_s, end_s):
    with open(src, "rb") as f:
        data = f.read()
    frames = mp3_frames(data)
    if not frames:
        raise TrimError("לא זוהו נתוני שמע בקובץ ה-MP3")
    # בונים ציר זמן: לכל פריים זמן התחלה
    times = []
    t = 0.0
    for _, _, dur in frames:
        times.append(t)
        t += dur
    total = t
    if start_s >= total:
        raise TrimError("נקודת ההתחלה מאוחרת מאורך הקובץ")
    first = 0
    for i, ft in enumerate(times):
        if ft + frames[i][2] > start_s + 1e-6:
            first = i
            break
    last = len(frames) - 1
    for i, ft in enumerate(times):
        if ft >= end_s - 1e-6:
            last = max(first, i - 1)
            break
    # פריים אחד לפני ההתחלה: מקטין "קליק" בתחילת הקטע (מאגר הביטים של MP3)
    copy_from = max(0, first - 1)
    out = bytearray()
    for i in range(copy_from, last + 1):
        off, length, _ = frames[i]
        out += data[off:off + length]
    seconds = sum(frames[i][2] for i in range(copy_from, last + 1))
    with open(dst, "wb") as f:
        f.write(bytes(out))
    return seconds


def _trim_wav(src, dst, start_s, end_s):
    with wave.open(src, "rb") as w:
        rate = w.getframerate()
        total_frames = w.getnframes()
        params = w.getparams()
        start_frame = max(0, min(total_frames, int(round(start_s * rate))))
        end_frame = max(start_frame, min(total_frames, int(round(end_s * rate))))
        if end_frame - start_frame < 1:
            raise TrimError("הקטע שנבחר ריק")
        w.setpos(start_frame)
        raw = w.readframes(end_frame - start_frame)
    with wave.open(dst, "wb") as out:
        out.setnchannels(params.nchannels)
        out.setsampwidth(params.sampwidth)
        out.setframerate(rate)
        out.writeframes(raw)
    return (end_frame - start_frame) / float(rate)


def probe(path):
    """מידע על קובץ שמע: {"seconds", "kind"}. מחזיר seconds=0 אם לא ניתן לקרוא."""
    ext = os.path.splitext(path)[1].lower()
    try:
        if ext == ".mp3":
            return {"seconds": round(mp3_duration(path), 3), "kind": "mp3"}
        if ext == ".wav":
            with wave.open(path, "rb") as w:
                return {"seconds": round(w.getnframes() / float(w.getframerate()), 3), "kind": "wav"}
    except Exception:
        pass
    return {"seconds": 0, "kind": ext[1:] if ext else ""}


def trim(src, dst, start_s, end_s):
    """חותך את [start_s, end_s] מתוך src לקובץ חדש dst. מחזיר את אורך הקטע בשניות בפועל.
    שומר על פורמט המקור (MP3 נשאר MP3, WAV נשאר WAV) ולא מקודד מחדש."""
    start_s = max(0.0, float(start_s))
    end_s = float(end_s)
    if end_s - start_s < MIN_CLIP_SECONDS:
        raise TrimError("הקטע קצר מדי (לפחות חצי שנייה)")
    if end_s - start_s > MAX_CLIP_SECONDS:
        raise TrimError("הקטע ארוך מדי (עד 15 דקות)")
    ext = os.path.splitext(src)[1].lower()
    if ext == ".mp3":
        return _trim_mp3(src, dst, start_s, end_s)
    if ext == ".wav":
        return _trim_wav(src, dst, start_s, end_s)
    raise TrimError("חיתוך נתמך לקובצי MP3 ו-WAV בלבד")
