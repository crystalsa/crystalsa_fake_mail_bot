#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
crystalsa AI chatbot — primary (Wispbyte) side.

Separate Telegram bot/process beside the email bot. Python stdlib only.
State lives in the shared Cloudflare D1 database (chat_* tables) so the
Cloudflare Worker backup (chatbot-backup-worker/) can take over by webhook
when this primary's heartbeat goes stale, and hand back when it returns.

Secrets come only from environment variables; provider API keys are stored
encrypted in D1 (ChaCha20 + HMAC-SHA256, see encrypt_secret) and are never
displayed or logged. Importing this module needs no env and no network.
"""
import base64
import concurrent.futures
import copy
import hashlib
import hmac
import html
import http.client
import io
import json
import os
import queue
import re
import socket
import ssl
import struct
import sys
import threading
import time
import traceback
import urllib.error
import urllib.parse
import urllib.request
import wave
import zlib

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
TELEGRAM_API = "https://api.telegram.org/bot{token}/{method}"
CLOUDFLARE_API = "https://api.cloudflare.com/client/v4"
MAX_TG_LEN = 3900
RICH_MAX_LEN = 28000
PROGRESS_DEADLINE = 60          # s: first token, then no-progress gap
OVERALL_CAP = 300               # s per model attempt (streaming)
NONSTREAM_CAP = 120             # s per model attempt (non-streaming)
CAP_TEST_PROGRESS = 60          # s no-progress gap in capability tests
CAP_TEST_OVERALL = 120          # s total per capability probe
CAP_TEST_MAX_TOKENS = 256       # room for reasoning before visible content
PENDING_TTL = 15 * 60
MAX_MEDIA_BYTES = 20 * 1024 * 1024
MAX_FILE_TEXT_CHARS = 60000
MAX_PDF_STREAM_BYTES = 2 * 1024 * 1024  # decompression output cap per stream
SUMMARY_FETCH_LIMIT = 200
SUMMARY_TRANSCRIPT_CHARS = 40000
SENSITIVE_PENDING_PREFIXES = ("add_provider_key", "edit_provider_key")
SYSTEM_PROMPT = ("تو یک دستیار هوش مصنوعی فارسی‌زبان هستی. دقیق، مفید و "
                 "روشن جواب بده؛ اگر سؤال فارسی است فارسی جواب بده.")
CAP_COLUMNS = {"tx": "cap_text", "im": "cap_image", "fi": "cap_file",
               "vo": "cap_voice", "se": "cap_search", "ig": "cap_image_gen"}
CAP_LABELS = {"tx": "متن", "im": "عکس", "fi": "فایل", "vo": "صوت",
              "se": "جست‌وجو", "ig": "ساخت عکس"}
MEDIA_CAP = {"photo": "cap_image", "document": "cap_file",
             "voice": "cap_voice", "audio": "cap_voice"}
MEDIA_LABEL = {"photo": "عکس", "document": "فایل", "voice": "پیام صوتی",
               "audio": "پیام صوتی"}
MEDIA_DEFAULT_PROMPT = {
    "photo": "این عکس را توضیح بده.",
    "document": "این فایل را بررسی کن و خلاصه‌اش را بگو.",
    "voice": "این پیام صوتی را گوش کن و به آن پاسخ بده.",
    "audio": "این پیام صوتی را گوش کن و به آن پاسخ بده.",
}
TEXT_EXTS = {".txt", ".md", ".csv", ".json", ".xml", ".html", ".htm", ".py",
             ".js", ".ts", ".java", ".c", ".cpp", ".h", ".css", ".log",
             ".yaml", ".yml", ".toml", ".ini", ".sh", ".sql", ".rtf"}
TEHRAN_OFFSET = 3 * 3600 + 30 * 60  # fixed UTC+3:30, no DST
PROFILE_CATEGORIES = {
    "language": "زبان و لحن",
    "detail": "سطح جزئیات",
    "topics": "موضوع‌ها و پروژه‌ها",
    "level": "سطح دانش",
    "address": "نحوه خطاب",
    "format": "قالب پاسخ",
    "other": "سایر",
}
PROFILE_LEARN_EVERY = 8       # user text messages between learning runs
PROFILE_MAX_ITEMS = 12
PROFILE_ITEM_MAX_CHARS = 120
CONTINUE_PROMPT = ("ادامه پاسخ قبلی را بنویس؛ از همان‌جا ادامه بده و "
                   "تکرار نکن.")
# 1x1 white PNG, used only for the image-capability test.
TINY_PNG_B64 = ("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8"
                "Xw8AAwMCAO+ip1sAAAAASUVORK5CYII=")


# ------------------------------------------------------------------ helpers

def esc(text):
    return html.escape(str(text if text is not None else ""), quote=False)


def fa_digits(value):
    return str(value).translate(str.maketrans("0123456789", "۰۱۲۳۴۵۶۷۸۹"))


def chunk_text(text, limit=MAX_TG_LEN):
    text = str(text or "")
    if len(text) <= limit:
        return [text] if text else []
    chunks, rest = [], text
    while len(rest) > limit:
        cut = rest.rfind("\n", 0, limit)
        if cut < limit // 2:
            cut = rest.rfind(" ", 0, limit)
        if cut < limit // 2:
            cut = limit
        chunks.append(rest[:cut].rstrip())
        rest = rest[cut:].lstrip("\n ")
    if rest:
        chunks.append(rest)
    return chunks


def chunk_escaped(text, limit=MAX_TG_LEN):
    """Escape first, then chunk so every chunk is within the limit and no
    HTML entity (&amp; etc.) is split across chunks."""
    escaped = esc(text)
    chunks = chunk_text(escaped, limit)
    fixed = []
    carry = ""
    for chunk in chunks:
        chunk = carry + chunk
        carry = ""
        # If chunk ends inside an entity, move the partial entity onward.
        amp = chunk.rfind("&")
        if amp > chunk.rfind(";") and len(chunk) - amp <= 10:
            carry = chunk[amp:]
            chunk = chunk[:amp].rstrip()
        if chunk:
            fixed.append(chunk)
    if carry:
        if fixed and len(fixed[-1]) + 1 + len(carry) <= limit:
            fixed[-1] = fixed[-1] + " " + carry
        else:
            fixed.append(carry)
    return fixed


def paginate(total, page, per_page):
    total_pages = max(1, (int(total) + per_page - 1) // per_page)
    page = min(max(0, int(page or 0)), total_pages - 1)
    return page, total_pages, page * per_page


def page_nav(page, total_pages, prefix):
    """Prev/next row; callback '<prefix><page>'. Empty when one page."""
    if total_pages <= 1:
        return []
    row = []
    if page > 0:
        row.append({"text": "⬅️ قبلی", "callback_data": "%s%d" % (prefix, page - 1)})
    row.append({"text": "%s از %s" % (fa_digits(page + 1), fa_digits(total_pages)),
                "callback_data": "noop"})
    if page < total_pages - 1:
        row.append({"text": "بعدی ➡️", "callback_data": "%s%d" % (prefix, page + 1)})
    return [row]


def _gregorian_to_jalali(gy, gm, gd):
    g_d_m = [0, 31, 59, 90, 120, 151, 181, 212, 243, 273, 304, 334]
    gy2 = gy + 1 if gm > 2 else gy
    days = (355666 + 365 * gy + (gy2 + 3) // 4 - (gy2 + 99) // 100
            + (gy2 + 399) // 400 + gd + g_d_m[gm - 1])
    jy = -1595 + 33 * (days // 12053)
    days %= 12053
    jy += 4 * (days // 1461)
    days %= 1461
    if days > 365:
        jy += (days - 1) // 365
        days = (days - 1) % 365
    if days < 186:
        jm, jd = 1 + days // 31, 1 + days % 31
    else:
        jm, jd = 7 + (days - 186) // 30, 1 + (days - 186) % 30
    return jy, jm, jd


def fa_date(unix_ts):
    try:
        t = time.gmtime(int(unix_ts) + TEHRAN_OFFSET)  # Tehran
        jy, jm, jd = _gregorian_to_jalali(t.tm_year, t.tm_mon, t.tm_mday)
        return fa_digits("%04d/%02d/%02d" % (jy, jm, jd))
    except Exception:
        return ""


def fa_datetime(unix_ts):
    try:
        t = time.gmtime(int(unix_ts) + TEHRAN_OFFSET)
        return "%s ساعت %s" % (fa_date(unix_ts),
                               fa_digits("%02d:%02d" % (t.tm_hour, t.tm_min)))
    except Exception:
        return ""


def tehran_day(ts=None):
    """Tehran calendar day 'YYYY-MM-DD' (fixed UTC+3:30) for a unix ts."""
    ts = int(time.time()) if ts is None else int(ts)
    t = time.gmtime(ts + TEHRAN_OFFSET)
    return "%04d-%02d-%02d" % (t.tm_year, t.tm_mon, t.tm_mday)


def seconds_until_tehran_midnight(ts=None):
    ts = int(time.time()) if ts is None else int(ts)
    return 86400 - ((ts + TEHRAN_OFFSET) % 86400)


def valid_base_url(url):
    url = str(url or "").strip().rstrip("/")
    parsed = urllib.parse.urlparse(url)
    if parsed.scheme in ("http", "https") and parsed.netloc:
        return url
    return ""


def short_error(text, limit=160):
    text = re.sub(r"(?i)(bearer|api[_-]?key|authorization)[^\s,;]*",
                  r"\1 …", str(text or ""))
    text = re.sub(r"sk-[A-Za-z0-9_\-]{8,}", "sk-…", text)
    return text.strip()[:limit]


# ------------------------------------------------------------------- crypto
# Shared with the backup Worker: key material = CHATBOT_ENCRYPTION_KEY or the
# bot token; enc_key=SHA256('chatbot-enc-v1:'+material),
# mac_key=SHA256('chatbot-mac-v1:'+material); ChaCha20, 12-byte nonce,
# counter 0; stored 'v1.<nonce_b64>.<ct_b64>.<tag_b64>' with
# tag=HMAC-SHA256(mac_key, nonce||ciphertext).

def _rotl(v, c):
    return ((v << c) | (v >> (32 - c))) & 0xFFFFFFFF


def _quarter_round(x, a, b, c, d):
    x[a] = (x[a] + x[b]) & 0xFFFFFFFF; x[d] = _rotl(x[d] ^ x[a], 16)
    x[c] = (x[c] + x[d]) & 0xFFFFFFFF; x[b] = _rotl(x[b] ^ x[c], 12)
    x[a] = (x[a] + x[b]) & 0xFFFFFFFF; x[d] = _rotl(x[d] ^ x[a], 8)
    x[c] = (x[c] + x[d]) & 0xFFFFFFFF; x[b] = _rotl(x[b] ^ x[c], 7)


def chacha20_block(key, nonce, counter=0):
    consts = b"expand 32-byte k"
    state = list(struct.unpack("<4I", consts) + struct.unpack("<8I", key)
                 + (counter,) + struct.unpack("<3I", nonce))
    work = list(state)
    for _ in range(10):
        _quarter_round(work, 0, 4, 8, 12)
        _quarter_round(work, 1, 5, 9, 13)
        _quarter_round(work, 2, 6, 10, 14)
        _quarter_round(work, 3, 7, 11, 15)
        _quarter_round(work, 0, 5, 10, 15)
        _quarter_round(work, 1, 6, 11, 12)
        _quarter_round(work, 2, 7, 8, 13)
        _quarter_round(work, 3, 4, 9, 14)
    out = [(work[i] + state[i]) & 0xFFFFFFFF for i in range(16)]
    return struct.pack("<16I", *out)


def chacha20_xor(key, nonce, data, counter=0):
    out = bytearray()
    for offset in range(0, len(data), 64):
        block = chacha20_block(key, nonce, counter)
        counter += 1
        chunk = data[offset:offset + 64]
        out.extend(b ^ block[i] for i, b in enumerate(chunk))
    return bytes(out)


def _secret_keys(material):
    material = str(material or "")
    enc = hashlib.sha256(("chatbot-enc-v1:" + material).encode()).digest()
    mac = hashlib.sha256(("chatbot-mac-v1:" + material).encode()).digest()
    return enc, mac


def encrypt_secret(material, plaintext, nonce=None):
    enc_key, mac_key = _secret_keys(material)
    nonce = nonce if nonce is not None else os.urandom(12)
    ct = chacha20_xor(enc_key, nonce, str(plaintext).encode("utf-8"))
    tag = hmac.new(mac_key, nonce + ct, hashlib.sha256).digest()
    b64 = lambda b: base64.b64encode(b).decode("ascii")  # noqa: E731
    return "v1.%s.%s.%s" % (b64(nonce), b64(ct), b64(tag))


def decrypt_secret(material, stored):
    parts = str(stored or "").split(".")
    if len(parts) != 4 or parts[0] != "v1":
        raise ValueError("bad stored secret format")
    nonce = base64.b64decode(parts[1])
    ct = base64.b64decode(parts[2])
    tag = base64.b64decode(parts[3])
    enc_key, mac_key = _secret_keys(material)
    expect = hmac.new(mac_key, nonce + ct, hashlib.sha256).digest()
    if not hmac.compare_digest(expect, tag):
        raise ValueError("secret tag mismatch")
    return chacha20_xor(enc_key, nonce, ct).decode("utf-8")


# ------------------------------------------------------- markdown -> rich

def _inline_rich(text):
    """Escape, then apply inline markdown (code first, then links/bold/em)."""
    placeholders = []

    def stash(html_text):
        placeholders.append(html_text)
        return "\x00%d\x00" % (len(placeholders) - 1)

    text = re.sub(r"`([^`\n]+)`",
                  lambda m: stash("<code>%s</code>" % esc(m.group(1))), text)
    text = esc(text)
    text = re.sub(r"\[([^\]]+)\]\((https?://[^\s)]+)\)",
                  lambda m: '<a href="%s">%s</a>' % (
                      m.group(2).replace('"', "&quot;"), m.group(1)), text)
    text = re.sub(r"\*\*([^*\n]+)\*\*", r"<b>\1</b>", text)
    text = re.sub(r"__([^_\n]+)__", r"<b>\1</b>", text)
    text = re.sub(r"(?<!\*)\*([^*\n]+)\*(?!\*)", r"<i>\1</i>", text)
    text = re.sub(r"(?<!_)_([^_\n]+)_(?!_)", r"<i>\1</i>", text)
    for i, html_text in enumerate(placeholders):
        text = text.replace("\x00%d\x00" % i, html_text)
    return text


def markdown_to_rich(text):
    """Markdown-lite -> Telegram Rich HTML. Everything else is escaped."""
    lines = str(text or "").replace("\r\n", "\n").split("\n")
    out, para, list_tag = [], [], None

    def flush_para():
        if para:
            out.append("<p>%s</p>" % "<br>".join(_inline_rich(l) for l in para))
            del para[:]

    def flush_list():
        nonlocal list_tag
        if list_tag:
            out.append("</%s>" % list_tag)
            list_tag = None

    i = 0
    while i < len(lines):
        line = lines[i]
        fence = re.match(r"^```(\w*)\s*$", line.strip())
        if fence:
            flush_para(); flush_list()
            code = []
            i += 1
            while i < len(lines) and not re.match(r"^```\s*$", lines[i].strip()):
                code.append(lines[i]); i += 1
            out.append("<pre>%s</pre>" % esc("\n".join(code)))
            i += 1
            continue
        heading = re.match(r"^(#{1,6})\s+(.*)$", line.strip())
        if heading:
            flush_para(); flush_list()
            level = min(len(heading.group(1)) + 1, 6)
            out.append("<h%d>%s</h%d>" % (level, _inline_rich(heading.group(2)),
                                          level))
            i += 1
            continue
        item = re.match(r"^\s*[-*+]\s+(.*)$", line)
        numbered = re.match(r"^\s*\d+[.)]\s+(.*)$", line)
        if item or numbered:
            flush_para()
            want = "ul" if item else "ol"
            if list_tag != want:
                flush_list()
                out.append("<%s>" % want)
                list_tag = want
            out.append("<li>%s</li>" % _inline_rich((item or numbered).group(1)))
            i += 1
            continue
        if not line.strip():
            flush_para(); flush_list()
            i += 1
            continue
        flush_list()
        para.append(line.strip())
        i += 1
    flush_para(); flush_list()
    return "".join(out)


def screen_to_rich(html_text):
    body = str(html_text or "").replace("\n", "<br>")
    return "<p>%s</p>" % body


# ------------------------------------------------------------ pure decisions

def classify_error(status, message="", retry_after=None):
    """-> (kind, cooldown_seconds, short_reason_fa)."""
    msg = str(message or "").lower()
    if status == 429 or "rate limit" in msg or "quota" in msg \
            or "insufficient_quota" in msg or "insufficient quota" in msg \
            or "balance" in msg or "insufficient credit" in msg:
        cooldown = int(retry_after) if retry_after else 1800
        return "quota", max(60, min(cooldown, 86400)), "سهمیه تمام شده"
    if status in (401, 403):
        # includes "insufficient permissions" with 401/403 -> auth
        return "auth", 86400, "کلید یا دسترسی رد شد"
    if status == 404:
        return "notfound", 86400, "مدل پیدا نشد"
    if status is None and ("timeout" in msg or "timed out" in msg):
        return "timeout", 300, "پاسخ نداد"
    return "server", 300, "خطای سرور یا شبکه"


def capability_outcome(status, message=""):
    """-> "unknown" (transient; keep previous cap) or "no" (definitive).

    Slow reasoning/free models often time out or 502 on a probe while the
    capability itself works, so only clear rejections may clear a cap.
    """
    msg = str(message or "").lower()
    if status == 429 or (status is not None and status >= 500):
        return "unknown"
    if any(x in msg for x in ("timeout", "timed out", "rate limit", "quota",
                              "empty response", "network", "connection",
                              "temporarily", "overloaded", "try again")):
        return "unknown"
    if status in (400, 401, 403, 404, 422):
        return "no"
    if any(x in msg for x in ("unsupported", "not supported",
                              "model not found", "invalid api key",
                              "unauthorized", "authentication")):
        return "no"
    return "unknown"


def candidate_order(models, user, capability=None, now=None, forced_id=None):
    """Order enabled models for an attempt.

    models: dicts with priority/enabled/provider_enabled/cooldown_until and
    cap_* flags. Returns (candidates, earliest_cooldown_until_or_None).
    When every otherwise-usable model is in cooldown, candidates is empty
    and the earliest expiry is returned (caller shows error + retry).
    """
    now = int(time.time()) if now is None else int(now)
    usable = [m for m in models
              if int(m.get("enabled") or 0) and int(m.get("provider_enabled", 1) or 0)]
    if capability:
        usable = [m for m in usable if int(m.get(capability) or 0)]
    usable.sort(key=lambda m: (int(m.get("priority") or 0), int(m.get("id") or 0)))
    if forced_id:
        forced = [m for m in usable if int(m["id"]) == int(forced_id)]
        usable = forced + [m for m in usable if int(m["id"]) != int(forced_id)]
    elif user and user.get("mode") == "manual" and user.get("selected_model_id"):
        sel = int(user["selected_model_id"])
        chosen = [m for m in usable if int(m["id"]) == sel]
        usable = chosen + [m for m in usable if int(m["id"]) != sel]
    ready = [m for m in usable if int(m.get("cooldown_until") or 0) <= now]
    if ready:
        return ready, None
    if usable:
        return [], min(int(m.get("cooldown_until") or 0) for m in usable)
    return [], None


def summary_needed(message_count, total_chars):
    return int(message_count) > 40 or int(total_chars) > 30000


def pending_expired(expires_at, now=None):
    now = int(time.time()) if now is None else int(now)
    return int(expires_at or 0) <= now


def estimate_pct(elapsed_ms, avg_latency_ms):
    avg = int(avg_latency_ms or 0) or 15000
    pct = int(100 * float(elapsed_ms) / float(avg))
    return max(1, min(95, pct))


def progress_bar(pct):
    filled = max(0, min(10, int(round(pct / 10.0))))
    return "█" * filled + "░" * (10 - filled)


def status_text(model_name, pct):
    return "🤖 <b>%s</b> در حال پاسخ…\n%s %s٪" % (
        esc(model_name), progress_bar(pct), fa_digits(pct))


def model_display(model):
    return str(model.get("display_name") or model.get("model_id") or "مدل")


# --------------------------------------------------------------- PDF (basic)

def pdf_extract_text(data, limit=MAX_FILE_TEXT_CHARS):
    """Best-effort text from FlateDecode streams (Tj / TJ operators)."""
    texts = []
    for match in re.finditer(rb"stream\r?\n(.*?)\r?\nendstream", data or b"",
                             re.S):
        raw = match.group(1)
        try:
            content = zlib.decompressobj().decompress(
                raw, MAX_PDF_STREAM_BYTES)
        except Exception:
            content = raw[:MAX_PDF_STREAM_BYTES]
        for s in re.findall(rb"\((?:\\.|[^()\\])*\)\s*Tj", content):
            texts.append(_pdf_unescape(s[1:s.rfind(b")")]))
        for arr in re.findall(rb"\[(.*?)\]\s*TJ", content, re.S):
            parts = re.findall(rb"\((?:\\.|[^()\\])*\)", arr)
            texts.append("".join(_pdf_unescape(p[1:-1]) for p in parts))
        if sum(len(t) for t in texts) > limit:
            break
    return "\n".join(t for t in texts if t.strip())[:limit]


def _pdf_unescape(raw):
    raw = raw.replace(b"\\(", b"(").replace(b"\\)", b")") \
             .replace(b"\\\\", b"\\").replace(b"\\n", b"\n")
    raw = re.sub(rb"\\([0-7]{1,3})",
                 lambda m: bytes([int(m.group(1), 8) & 0xFF]), raw)
    for enc in ("utf-8", "cp1256", "latin-1"):
        try:
            return raw.decode(enc)
        except Exception:
            continue
    return ""


def tiny_wav_b64():
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(8000)
        wf.writeframes(b"\x00\x00" * 800)  # 0.1s silence
    return base64.b64encode(buf.getvalue()).decode("ascii")


def document_is_extractable(file_name="", mime=""):
    """Text/PDF documents are extracted locally and sent as text, so they
    need cap_text, not cap_file."""
    ext = os.path.splitext(str(file_name or "").lower())[1]
    mime = str(mime or "").lower()
    return (ext == ".pdf" or mime == "application/pdf" or ext in TEXT_EXTS
            or mime.startswith("text/")
            or mime in ("application/json", "application/xml"))


def media_capability(media_kind, file_name="", mime=""):
    if media_kind == "document" and document_is_extractable(file_name, mime):
        return "cap_text"
    return MEDIA_CAP.get(media_kind)


def audio_format(mime="", file_name=""):
    mime = str(mime or "").lower()
    ext = os.path.splitext(str(file_name or "").lower())[1].lstrip(".")
    if ext in ("m4a", "aac", "webm", "wav", "mp3", "ogg", "flac"):
        return ext
    for needle, fmt in (("mp4", "m4a"), ("m4a", "m4a"), ("aac", "aac"),
                        ("webm", "webm"), ("wav", "wav"), ("mpeg", "mp3"),
                        ("mp3", "mp3"), ("flac", "flac"), ("ogg", "ogg")):
        if needle in mime:
            return fmt
    return "ogg"


def extract_content_text(content):
    """OpenAI content: plain string or list of parts -> text."""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = []
        for part in content:
            if isinstance(part, str):
                parts.append(part)
            elif isinstance(part, dict):
                text = part.get("text")
                if isinstance(text, dict):
                    text = text.get("value")
                if text:
                    parts.append(str(text))
        return "".join(parts)
    return ""


def usage_tokens(usage):
    usage = usage or {}
    total = int(usage.get("total_tokens") or 0)
    if total:
        return total
    return (int(usage.get("prompt_tokens") or usage.get("input_tokens") or 0)
            + int(usage.get("completion_tokens")
                  or usage.get("output_tokens") or 0))


def loads_payload(raw):
    """Guarded json.loads for stored request payloads -> dict or None."""
    try:
        payload = json.loads(raw or "{}")
    except Exception:
        return None
    return payload if isinstance(payload, dict) else None


def _est_tokens(chars):
    chars = int(chars or 0)
    return (chars + 3) // 4 if chars > 0 else 0


def messages_chars(messages):
    """Text chars in an OpenAI messages list (for token estimation)."""
    total = 0
    for msg in messages or []:
        content = (msg or {}).get("content")
        if isinstance(content, str):
            total += len(content)
        elif isinstance(content, list):
            for part in content:
                if isinstance(part, dict) and isinstance(
                        part.get("text"), str):
                    total += len(part["text"])
    return total


def usage_split(usage, prompt_chars=0, content=""):
    """-> (total, tokens_in, tokens_out, estimated_bool).

    Provider in/out split when present; total-only estimates the input
    share from prompt chars/4; no usage at all estimates both sides.
    """
    usage = usage if isinstance(usage, dict) else {}
    def _int(*keys):
        for key in keys:
            try:
                value = int(usage.get(key) or 0)
            except (TypeError, ValueError):
                value = 0
            if value:
                return value
        return 0
    tokens_in = _int("prompt_tokens", "input_tokens")
    tokens_out = _int("completion_tokens", "output_tokens")
    total = _int("total_tokens")
    if tokens_in and tokens_out:
        return (total or tokens_in + tokens_out), tokens_in, tokens_out, False
    if total and (tokens_in or tokens_out):
        # One side + total: the other side is exact by subtraction.
        if tokens_in:
            return total, tokens_in, max(0, total - tokens_in), False
        return total, max(0, total - tokens_out), tokens_out, False
    if total:
        est_in = min(total, _est_tokens(prompt_chars))
        return total, est_in, max(0, total - est_in), True
    if tokens_in or tokens_out:
        est = False
        if not tokens_in:
            tokens_in = _est_tokens(prompt_chars)
            est = True
        if not tokens_out:
            tokens_out = _est_tokens(len(content or ""))
            est = True
        return tokens_in + tokens_out, tokens_in, tokens_out, est
    tokens_in = _est_tokens(prompt_chars)
    tokens_out = _est_tokens(len(content or ""))
    return tokens_in + tokens_out, tokens_in, tokens_out, True


_DIGIT_TRANSLATE = str.maketrans(
    "۰۱۲۳۴۵۶۷۸۹٠١٢٣٤٥٦٧٨٩", "01234567890123456789")


def parse_cap_value(text):
    """Daily cap from user text (Persian/Arabic digits ok) -> int >= 0
    (0 = unlimited), or None when invalid."""
    cleaned = str(text or "").strip().translate(_DIGIT_TRANSLATE)
    cleaned = cleaned.replace(",", "").replace("٬", "").replace(" ", "")
    if not re.fullmatch(r"\d{1,13}", cleaned):
        return None
    return int(cleaned)


def learning_enabled(user):
    value = (user or {}).get("learning_enabled")
    if value is None:
        return True
    try:
        return bool(int(value))
    except (TypeError, ValueError):
        return True


def learning_due(msgs_since):
    return int(msgs_since or 0) >= PROFILE_LEARN_EVERY


_PROFILE_SENSITIVE = re.compile(
    r"(رمز عبور|پسورد|password|api[ _-]?key|کلید api|شماره کارت|کد ملی|"
    r"شماره شناسنامه|آدرس دقیق|شماره تلفن|ایمیل شخصی|حساب بانکی|"
    r"بیماری|دارو|مذهب|دین کاربر|گرایش سیاسی)", re.I)


def parse_profile_items(text):
    """Parse the learning model's reply into validated profile items.

    Accepts a bare JSON array or one inside code fences / prose. Keeps
    only known categories, short durable items, no sensitive content,
    deduplicated, at most PROFILE_MAX_ITEMS. Returns None when no JSON
    array can be found/parsed at all (caller keeps the old profile).
    """
    raw = str(text or "").strip()
    raw = re.sub(r"^```(?:json)?\s*", "", raw)
    raw = re.sub(r"\s*```$", "", raw)
    start, end = raw.find("["), raw.rfind("]")
    if start < 0 or end <= start:
        return None
    try:
        data = json.loads(raw[start:end + 1])
    except Exception:
        return None
    if not isinstance(data, list):
        return None
    items, seen = [], set()
    for entry in data:
        if not isinstance(entry, dict):
            continue
        category = str(entry.get("category") or "").strip()
        item = re.sub(r"\s+", " ", str(entry.get("item") or "")).strip()
        if category not in PROFILE_CATEGORIES or not item:
            continue
        if _PROFILE_SENSITIVE.search(item):
            continue
        item = item[:PROFILE_ITEM_MAX_CHARS].strip()
        key = (category, item)
        if key in seen:
            continue
        seen.add(key)
        items.append({"category": category, "item": item})
        if len(items) >= PROFILE_MAX_ITEMS:
            break
    return items


def answer_keyboard(content, request_id=None):
    """Buttons under a delivered answer. Short answers copy natively via
    Telegram copy_text; longer ones go through ans:copy:<rid>."""
    if not request_id:
        return [[{"text": "🆕 گفت‌وگوی جدید", "callback_data": cb_new_conv()},
                 {"text": "💬 گفت‌وگوها", "callback_data": cb_convs(0)},
                 {"text": "🏠 منو", "callback_data": cb_home()}]]
    content = str(content or "")
    if len(content) <= 256:
        copy_btn = {"text": "📋 کپی متن", "copy_text": {"text": content}}
    else:
        copy_btn = {"text": "📋 کپی متن",
                    "callback_data": cb_ans_copy(request_id)}
    return [
        [{"text": "🔁 پاسخ دوباره",
          "callback_data": cb_ans_regen(request_id)},
         {"text": "▶️ ادامه بده",
          "callback_data": cb_ans_cont(request_id)}],
        [copy_btn,
         {"text": "🤖 مدل دیگر جواب بده",
          "callback_data": cb_ans_models(request_id)}],
        [{"text": "🆕 گفت‌وگوی جدید", "callback_data": cb_new_conv()},
         {"text": "💬 گفت‌وگوها", "callback_data": cb_convs(0)},
         {"text": "🏠 منو", "callback_data": cb_home()}],
    ]


# ----------------------------------------------------------------- callbacks
# Short prefixes, numeric IDs only, always <= 64 bytes (tested).

def cb_home():            return "home"
def cb_new_conv():        return "newconv"
def cb_convs(page):       return "convs:%d" % int(page)
def cb_conv_open(cid):    return "conv:o:%d" % int(cid)
def cb_conv_rename(cid):  return "conv:r:%d" % int(cid)
def cb_conv_del(cid):     return "conv:d:%d" % int(cid)
def cb_conv_del_yes(cid): return "conv:dy:%d" % int(cid)
def cb_models(page):      return "models:%d" % int(page)
def cb_model(mid):        return "model:%d" % int(mid)
def cb_model_toggle(mid, state=None):
    return "model:t:%d" % int(mid) if state is None else \
        "model:t:%d:%d" % (int(mid), int(state))
def cb_model_up(mid):     return "model:up:%d" % int(mid)
def cb_model_down(mid):   return "model:dn:%d" % int(mid)
def cb_model_cap(mid, cap, state=None):
    return "model:cap:%d:%s" % (int(mid), cap) if state is None else \
        "model:cap:%d:%s:%d" % (int(mid), cap, int(state))
def cb_model_test(mid):   return "model:test:%d" % int(mid)
def cb_model_ig_test(mid): return "model:igt:%d" % int(mid)
def cb_model_ig_test_yes(mid): return "model:igty:%d" % int(mid)
def cb_model_rename(mid): return "model:ren:%d" % int(mid)
def cb_model_del(mid):    return "model:d:%d" % int(mid)
def cb_model_del_yes(mid): return "model:dy:%d" % int(mid)
def cb_providers(page):   return "providers:%d" % int(page)
def cb_provider(pid):     return "prov:%d" % int(pid)
def cb_provider_add():    return "prov:add"
def cb_provider_toggle(pid, state=None):
    return "prov:t:%d" % int(pid) if state is None else \
        "prov:t:%d:%d" % (int(pid), int(state))
def cb_provider_base(pid): return "prov:base:%d" % int(pid)
def cb_provider_key(pid): return "prov:key:%d" % int(pid)
def cb_provider_models(pid): return "prov:models:%d" % int(pid)
def cb_provider_manual(pid): return "prov:manual:%d" % int(pid)
def cb_provider_del(pid): return "prov:d:%d" % int(pid)
def cb_provider_del_yes(pid): return "prov:dy:%d" % int(pid)
def cb_pm_toggle(pid, idx, state=None):
    return "pm:t:%d:%d" % (int(pid), int(idx)) if state is None else \
        "pm:t:%d:%d:%d" % (int(pid), int(idx), int(state))
def cb_pm_page(pid, page): return "pm:p:%d:%d" % (int(pid), int(page))
def cb_pm_ok(pid):        return "pm:ok:%d" % int(pid)
def cb_users(page):       return "users:%d" % int(page)
def cb_user(uid):         return "user:%d" % int(uid)
def cb_user_add():        return "user:add"
def cb_user_toggle(uid, state=None):
    return "user:t:%d" % int(uid) if state is None else \
        "user:t:%d:%d" % (int(uid), int(state))
def cb_user_allow_manual(uid, state=None):
    return "user:am:%d" % int(uid) if state is None else \
        "user:am:%d:%d" % (int(uid), int(state))
def cb_user_del(uid):     return "user:d:%d" % int(uid)
def cb_user_del_yes(uid): return "user:dy:%d" % int(uid)
def cb_user_del_keep(uid): return "user:dyk:%d" % int(uid)
def cb_user_stats(uid):   return "ustats:%d" % int(uid)
def cb_user_cap_msg(uid): return "user:capm:%d" % int(uid)
def cb_user_cap_token(uid): return "user:capt:%d" % int(uid)
def cb_select_page(page): return "selmodel:%d" % int(page)
def cb_select_auto():     return "sel:auto"
def cb_select(mid):       return "sel:%d" % int(mid)
def cb_image_gen():       return "imggen"
def cb_retry(rid):        return "retry:%d" % int(rid)
def cb_media_go(rid):     return "media:go:%d" % int(rid)
def cb_media_cancel(rid): return "media:cancel:%d" % int(rid)
def cb_stats():           return "stats"
def cb_profile():         return "profile"
def cb_settings():        return "settings"
def cb_cancel():          return "cancel"
def cb_profile_del(item_id): return "pf:del:%d" % int(item_id)
def cb_profile_learn(state): return "pf:learn:%d" % int(state)
def cb_profile_now():     return "pf:now"
def cb_profile_clear():   return "pf:clear"
def cb_profile_clear_yes(): return "pf:cleary"
def cb_ans_regen(rid):    return "ans:regen:%d" % int(rid)
def cb_ans_cont(rid):     return "ans:cont:%d" % int(rid)
def cb_ans_copy(rid):     return "ans:copy:%d" % int(rid)
def cb_ans_models(rid):   return "ans:models:%d" % int(rid)
def cb_ans_model(rid, mid): return "ans:model:%d:%d" % (int(rid), int(mid))


# -------------------------------------------------------------------- config

def load_dotenv():
    """Read KEY=VALUE from ../.env (repo root) then ./.env; env vars win."""
    for path in (os.path.join(BASE_DIR, "..", ".env"),
                 os.path.join(BASE_DIR, ".env")):
        try:
            with open(path, "r", encoding="utf-8") as fh:
                for line in fh:
                    line = line.strip()
                    if not line or line.startswith("#") or "=" not in line:
                        continue
                    key, _, value = line.partition("=")
                    key, value = key.strip(), value.strip().strip('"').strip("'")
                    if key and key not in os.environ:
                        os.environ[key] = value
        except OSError:
            pass


class Config:
    def __init__(self, env=None):
        if env is None:
            load_dotenv()
            env = os.environ
        self.bot_token = (env.get("CHATBOT_BOT_TOKEN") or "").strip()
        self.owner_id = int(env.get("OWNER_ID") or 0)
        self.cf_api_token = (env.get("CF_API_TOKEN") or "").strip()
        self.cf_account_id = (env.get("CF_ACCOUNT_ID") or "").strip()
        self.cf_d1_database_id = (env.get("CF_D1_DATABASE_ID") or "").strip()
        self.encryption_key = (env.get("CHATBOT_ENCRYPTION_KEY") or "").strip()
        self.webhook_secret = (env.get("CHATBOT_WEBHOOK_SECRET") or "").strip()
        self.heartbeat_seconds = 30  # failover threshold is 90s stale
        self.failover_after_seconds = max(
            30, int(env.get("FAILOVER_AFTER_SECONDS") or 90))

    @property
    def key_material(self):
        return self.encryption_key or self.bot_token

    def missing(self):
        out = []
        if not self.bot_token: out.append("CHATBOT_BOT_TOKEN")
        if not self.owner_id: out.append("OWNER_ID")
        if not self.cf_api_token: out.append("CF_API_TOKEN")
        if not self.cf_account_id: out.append("CF_ACCOUNT_ID")
        if not self.cf_d1_database_id: out.append("CF_D1_DATABASE_ID")
        return out


class ApiError(Exception):
    def __init__(self, message, status=None):
        super().__init__(message)
        self.status = status


# Thread-local keep-alive connections: Telegram long-polling and the D1 REST
# API are called for every update, and a fresh TCP+TLS handshake per call was
# the dominant latency on the primary. Connections are reused per thread
# (http.client connections are not thread-safe) and dropped on any error.
_http_local = threading.local()
_SSL_CONTEXT = None


def _ssl_context():
    global _SSL_CONTEXT
    if _SSL_CONTEXT is None:
        _SSL_CONTEXT = ssl.create_default_context()
    return _SSL_CONTEXT


def _pooled_connection(scheme, host, port, timeout):
    pool = getattr(_http_local, "pool", None)
    if pool is None:
        pool = _http_local.pool = {}
    key = (scheme, host, port)
    conn = pool.get(key)
    if conn is not None:
        return conn, True
    if scheme == "https":
        conn = http.client.HTTPSConnection(host, port, timeout=timeout,
                                           context=_ssl_context())
    else:
        conn = http.client.HTTPConnection(host, port, timeout=timeout)
    pool[key] = conn
    return conn, False


def _drop_connection(scheme, host, port):
    pool = getattr(_http_local, "pool", None) or {}
    conn = pool.pop((scheme, host, port), None)
    if conn is not None:
        try:
            conn.close()
        except Exception:
            pass


def _http_raw(url, method, data, headers, timeout, redirects=3):
    """One HTTP request over a pooled connection -> (status, raw, headers).

    A reused connection that turns out to be stale is retried once on a
    fresh connection only when the request provably was not processed:
    an idempotent GET/HEAD, or a failure while still sending the request
    (the server closed the idle socket before this request). A POST that
    fails waiting for the response is ambiguous and is never retried.
    Redirects to another host strip Authorization.
    """
    parsed = urllib.parse.urlparse(url)
    scheme = parsed.scheme or "https"
    host = parsed.hostname
    port = parsed.port or (443 if scheme == "https" else 80)
    path = parsed.path or "/"
    if parsed.query:
        path += "?" + parsed.query
    hdrs = {"User-Agent": "crystalsa-chatbot/1.0",
            "Accept-Encoding": "identity",
            "Connection": "keep-alive"}
    hdrs.update(headers or {})
    if data is not None:
        hdrs["Content-Length"] = str(len(data))
    for attempt in (0, 1):
        conn, reused = _pooled_connection(scheme, host, port, timeout)
        phase = "request"
        try:
            if conn.sock is not None:
                conn.sock.settimeout(timeout)
            else:
                conn.timeout = timeout
            conn.request(method, path, body=data, headers=hdrs)
            phase = "response"
            resp = conn.getresponse()
            raw = resp.read()
            status = resp.status
            resp_headers = {k.lower(): v for k, v in resp.getheaders()}
            location = resp.getheader("Location") if status in (301, 302, 303, 307, 308) else None
            if resp.will_close:
                _drop_connection(scheme, host, port)
        except Exception:
            _drop_connection(scheme, host, port)
            if reused and attempt == 0 and (
                    method.upper() in ("GET", "HEAD") or phase == "request"):
                continue
            raise
        if location and redirects > 0:
            target = urllib.parse.urljoin(url, location)
            next_headers = dict(headers or {})
            target_parsed = urllib.parse.urlparse(target)
            if (target_parsed.hostname, target_parsed.port,
                    target_parsed.scheme) != (host, parsed.port, scheme):
                for key in list(next_headers):
                    if key.lower() in ("authorization", "cookie"):
                        del next_headers[key]
            return _http_raw(target, method, data, next_headers, timeout,
                             redirects - 1)
        return status, raw, resp_headers
    raise ApiError("unreachable")  # pragma: no cover


def http_json(url, method="GET", body=None, headers=None, timeout=35):
    data = json.dumps(body).encode("utf-8") if body is not None else None
    hdrs = {"Content-Type": "application/json"}
    hdrs.update(headers or {})
    try:
        status, raw, _ = _http_raw(url, method, data, hdrs, timeout)
    except ApiError:
        raise
    except Exception as e:
        raise ApiError(str(e))
    if status >= 400:
        detail = ""
        try:
            payload = json.loads(raw.decode("utf-8", "replace") or "{}")
            errs = payload.get("errors") or []
            detail = "; ".join(str(x.get("message", x)) for x in errs) or \
                str(payload.get("description") or "")
        except Exception:
            pass
        raise ApiError(detail or ("HTTP %s" % status), status=status)
    try:
        return json.loads(raw.decode("utf-8", "replace") or "{}")
    except Exception:
        raise ApiError("malformed JSON response", status=status)


# ------------------------------------------------------------------ telegram

class Telegram:
    def __init__(self, token):
        self.token = token
        self._rich_disabled_until = 0

    @property
    def rich_enabled(self):
        return time.time() >= self._rich_disabled_until

    def call(self, method, payload=None, timeout=35):
        url = TELEGRAM_API.format(token=self.token, method=method)
        data = http_json(url, method="POST", body=payload or {}, timeout=timeout)
        if not data.get("ok"):
            raise ApiError(str(data.get("description") or "Telegram API error"))
        return data.get("result")

    def send(self, chat_id, text, keyboard=None):
        payload = {"chat_id": chat_id, "text": text, "parse_mode": "HTML",
                   "disable_web_page_preview": True}
        if keyboard is not None:
            payload["reply_markup"] = {"inline_keyboard": keyboard}
        return self.call("sendMessage", payload)

    def send_rich(self, chat_id, rich_html, keyboard=None):
        payload = {"chat_id": chat_id,
                   "rich_message": {"html": rich_html, "is_rtl": True,
                                    "skip_entity_detection": True}}
        if keyboard is not None:
            payload["reply_markup"] = {"inline_keyboard": keyboard}
        return self.call("sendRichMessage", payload)

    def send_screen(self, chat_id, html_text, keyboard=None):
        """Rich first, classic fallback.

        If rich sending fails, skip it for a while instead of paying a
        doomed round trip before every single screen.
        """
        if self.rich_enabled:
            try:
                return self.send_rich(chat_id, screen_to_rich(html_text),
                                      keyboard)
            except Exception:
                self._rich_disabled_until = time.time() + 600
        return self.send(chat_id, html_text, keyboard)

    def edit(self, chat_id, message_id, text, keyboard=None, fallback=True):
        payload = {"chat_id": chat_id, "message_id": message_id, "text": text,
                   "parse_mode": "HTML", "disable_web_page_preview": True}
        if keyboard is not None:
            payload["reply_markup"] = {"inline_keyboard": keyboard}
        try:
            return self.call("editMessageText", payload)
        except ApiError as e:
            if "not modified" in str(e).lower():
                return None
            if not fallback:
                raise
            return self.send(chat_id, text, keyboard)

    def delete(self, chat_id, message_id):
        try:
            self.call("deleteMessage",
                      {"chat_id": chat_id, "message_id": message_id}, timeout=15)
        except Exception:
            pass

    def answer(self, callback_id, text=None):
        payload = {"callback_query_id": callback_id}
        if text:
            payload["text"] = text[:200]
        try:
            self.call("answerCallbackQuery", payload, timeout=15)
        except Exception:
            pass

    def send_photo_bytes(self, chat_id, data, caption=None):
        boundary = "----museChatBoundary7MA4YWxkTrZu0gW"
        parts = [("--%s\r\nContent-Disposition: form-data; name=\"chat_id\""
                  "\r\n\r\n%s\r\n" % (boundary, chat_id)).encode()]
        if caption:
            parts.append(("--%s\r\nContent-Disposition: form-data; "
                          "name=\"caption\"\r\n\r\n%s\r\n"
                          % (boundary, caption)).encode("utf-8"))
        parts.append(("--%s\r\nContent-Disposition: form-data; name=\"photo\"; "
                      "filename=\"image.png\"\r\nContent-Type: image/png\r\n\r\n"
                      % boundary).encode())
        body = b"".join(parts) + data + ("\r\n--%s--\r\n" % boundary).encode()
        url = TELEGRAM_API.format(token=self.token, method="sendPhoto")
        req = urllib.request.Request(url, data=body, method="POST", headers={
            "Content-Type": "multipart/form-data; boundary=%s" % boundary})
        with urllib.request.urlopen(req, timeout=120) as resp:
            payload = json.loads(resp.read().decode("utf-8", "replace"))
        if not payload.get("ok"):
            raise ApiError(str(payload.get("description") or "sendPhoto failed"))
        return payload.get("result")

    def send_photo_url(self, chat_id, url, caption=None):
        payload = {"chat_id": chat_id, "photo": url}
        if caption:
            payload["caption"] = caption
        return self.call("sendPhoto", payload, timeout=60)

    def download_file(self, file_id):
        info = self.call("getFile", {"file_id": file_id}, timeout=30) or {}
        path = info.get("file_path") or ""
        size = int(info.get("file_size") or 0)
        if not path:
            raise ApiError("file_path missing")
        if size > MAX_MEDIA_BYTES:
            raise ApiError("file too large")
        url = "https://api.telegram.org/file/bot%s/%s" % (self.token, path)
        with urllib.request.urlopen(url, timeout=120) as resp:
            data = resp.read(MAX_MEDIA_BYTES + 1)
        if len(data) > MAX_MEDIA_BYTES:
            raise ApiError("file too large")
        return data


# ------------------------------------------------------------------------ D1

class D1:
    def __init__(self, cfg):
        self.cfg = cfg
        self.headers = {"Authorization": "Bearer " + cfg.cf_api_token}

    def query(self, sql, params=None):
        path = "/accounts/%s/d1/database/%s/query" % (
            self.cfg.cf_account_id, self.cfg.cf_d1_database_id)
        # Read-only statements are retried on transient transport/API
        # failures: a single D1 hiccup on the cold get_user query used to
        # fail the whole update with «خطای داخلی» and lose the message
        # (2026-12-19, first message after phase-3 deploy). Writes are
        # never retried here — a retry could duplicate a non-idempotent
        # INSERT; the background writer already retries its own writes.
        head = sql.lstrip().split(None, 1)[0].upper() if sql.strip() else ""
        attempts = 3 if head in ("SELECT", "PRAGMA", "WITH") else 1
        for attempt in range(attempts):
            try:
                data = http_json(CLOUDFLARE_API + path, method="POST",
                                 body={"sql": sql, "params": params or []},
                                 headers=self.headers, timeout=35)
                break
            except ApiError as e:
                transient = e.status is None or e.status == 429 \
                    or e.status >= 500
                if not transient or attempt == attempts - 1:
                    raise
                time.sleep(0.4 * (attempt + 1))
        if not data.get("success", True):
            errs = data.get("errors") or []
            raise ApiError("; ".join(str(x.get("message", x)) for x in errs)
                           or "Cloudflare API error")
        result = data.get("result") or []
        if result and isinstance(result, list):
            return result[0].get("results") or []
        return []

    def one(self, sql, params=None):
        rows = self.query(sql, params)
        return rows[0] if rows else None

    def last_id(self, table):
        row = self.one("SELECT last_insert_rowid() AS id")
        return int(row["id"]) if row else 0


# ------------------------------------------------------------ provider client

class ModelError(Exception):
    def __init__(self, message, status=None, retry_after=None, got_tokens=False):
        super().__init__(message)
        self.status = status
        self.retry_after = retry_after
        self.got_tokens = got_tokens


def _provider_error_body(raw):
    try:
        payload = json.loads(raw.decode("utf-8", "replace") or "{}")
        err = payload.get("error") or {}
        if isinstance(err, dict):
            return str(err.get("message") or err.get("code") or "")
        return str(err or payload.get("message") or "")
    except Exception:
        return raw.decode("utf-8", "replace")[:300]


def _error_status(code):
    try:
        status = int(code)
    except (TypeError, ValueError):
        return None
    return status if 100 <= status <= 599 else None


class ProviderClient:
    """OpenAI-compatible chat/images calls for one provider."""

    def __init__(self, base_url, api_key):
        self.base_url = base_url.rstrip("/")
        self.api_key = api_key

    def _headers(self):
        return {"Authorization": "Bearer " + self.api_key,
                "Content-Type": "application/json",
                "User-Agent": "crystalsa-chatbot/1.0"}

    def _json_call(self, method, path, body=None, timeout=30):
        data = json.dumps(body).encode("utf-8") if body is not None else None
        try:
            status, raw, headers = _http_raw(
                self.base_url + path, method, data, self._headers(), timeout)
        except (socket.timeout, TimeoutError):
            raise ModelError("timeout")
        except Exception as e:
            raise ModelError(str(e))
        if status >= 400:
            raise ModelError(_provider_error_body(raw) or "HTTP %s" % status,
                             status=status,
                             retry_after=_retry_after(headers))
        try:
            payload = json.loads(raw.decode("utf-8", "replace") or "{}")
        except Exception:
            raise ModelError("malformed JSON response", status=status)
        if not isinstance(payload, dict):
            raise ModelError("malformed JSON response", status=status)
        return payload

    def list_models(self, timeout=30):
        payload = self._json_call("GET", "/models", timeout=timeout)
        ids = []
        for item in (payload.get("data") or []):
            mid = item.get("id") if isinstance(item, dict) else None
            if mid:
                ids.append(str(mid))
        return ids[:200]

    def chat_nonstream(self, payload, timeout=NONSTREAM_CAP):
        body = dict(payload)
        body["stream"] = False
        data = self._json_call("POST", "/chat/completions", body,
                               timeout=timeout)
        if data.get("error"):
            err = data["error"]
            msg = err.get("message") if isinstance(err, dict) else str(err)
            code = err.get("code") if isinstance(err, dict) else None
            raise ModelError(str(msg or code or "provider error"),
                             status=_error_status(code))
        choices = data.get("choices") or []
        content = ""
        if choices:
            message = choices[0].get("message") or {}
            content = extract_content_text(message.get("content"))
            if not content:
                content = extract_content_text(choices[0].get("text"))
        usage = data.get("usage")
        return (content, usage_tokens(usage), bool(choices),
                usage if isinstance(usage, dict) else {})

    def chat_stream(self, payload, on_progress=None,
                    progress_deadline=PROGRESS_DEADLINE,
                    overall_cap=OVERALL_CAP):
        """Collect a streamed completion.

        Progress deadline to first token and for no-progress gaps;
        overall cap bounds the attempt.
        Returns (content, total_tokens, usage_dict).
        """
        body = dict(payload)
        body["stream"] = True
        parsed = urllib.parse.urlparse(self.base_url + "/chat/completions")
        path = parsed.path or "/"
        if parsed.query:
            path += "?" + parsed.query
        conn_cls = (http.client.HTTPSConnection if parsed.scheme == "https"
                    else http.client.HTTPConnection)
        kwargs = {"timeout": progress_deadline}
        if parsed.scheme == "https":
            kwargs["context"] = ssl.create_default_context()
        conn = conn_cls(parsed.hostname, parsed.port, **kwargs)
        started = time.time()
        last_progress = started
        content_parts, tokens, got_tokens = [], 0, False
        usage = {}
        try:
            conn.request("POST", path, body=json.dumps(body).encode("utf-8"),
                         headers=self._headers())
            resp = conn.getresponse()
            if resp.status >= 400:
                raw = resp.read(65536)
                raise ModelError(_provider_error_body(raw)
                                 or "HTTP %s" % resp.status,
                                 status=resp.status,
                                 retry_after=_retry_after(resp.headers))
            sock = conn.sock
            buffer = b""
            done = False

            def process_line(raw_line):
                nonlocal tokens, got_tokens, last_progress, done, usage
                line = raw_line.strip()
                if not line:
                    return
                # Any provider activity (keepalive comment, role,
                # tool_calls, reasoning, ...) resets the progress clock.
                last_progress = time.time()
                if not line.startswith(b"data:"):
                    return
                data = line[5:].strip()
                if data == b"[DONE]":
                    done = True
                    return
                try:
                    obj = json.loads(data.decode("utf-8", "replace"))
                except Exception:
                    return
                if not isinstance(obj, dict):
                    return
                if obj.get("error"):
                    err = obj["error"]
                    if isinstance(err, dict):
                        msg = err.get("message") or err.get("code") or ""
                        status = _error_status(
                            err.get("status") or err.get("code"))
                    else:
                        msg, status = str(err), None
                    raise ModelError(str(msg or "provider error"),
                                     status=status, got_tokens=got_tokens)
                if isinstance(obj.get("usage"), dict) and obj["usage"]:
                    usage = obj["usage"]
                tokens = usage_tokens(obj.get("usage")) or tokens
                choices = obj.get("choices") or []
                if not choices:
                    return
                choice = choices[0]  # first choice only
                delta = choice.get("delta") or choice.get("message") or {}
                piece = extract_content_text(delta.get("content"))
                if not piece:
                    piece = extract_content_text(choice.get("text"))
                if piece:
                    content_parts.append(piece)
                    if piece.strip():
                        got_tokens = True
                    last_progress = time.time()
                    if on_progress:
                        on_progress()

            while not done:
                now = time.time()
                if now - started > overall_cap:
                    raise ModelError("timeout overall", got_tokens=got_tokens)
                wait = min(progress_deadline - (now - last_progress),
                           overall_cap - (now - started))
                if wait <= 0:
                    raise ModelError("timeout no progress",
                                     got_tokens=got_tokens)
                if sock is not None:
                    sock.settimeout(max(1.0, wait))
                try:
                    chunk = resp.read1(65536) if hasattr(resp, "read1") \
                        else resp.read(65536)
                except (socket.timeout, TimeoutError):
                    raise ModelError("timeout no progress",
                                     got_tokens=got_tokens)
                if not chunk:
                    break
                last_progress = time.time()  # any provider bytes = activity
                buffer += chunk
                while b"\n" in buffer and not done:
                    line, buffer = buffer.split(b"\n", 1)
                    process_line(line)
            if not done and buffer.strip():
                # Flush a final SSE line that arrived without a newline.
                for line in buffer.split(b"\n"):
                    process_line(line)
        except ModelError:
            raise
        except (socket.timeout, TimeoutError):
            raise ModelError("timeout", got_tokens=got_tokens)
        except Exception as e:
            raise ModelError(str(e), got_tokens=got_tokens)
        finally:
            try:
                conn.close()
            except Exception:
                pass
        content = "".join(content_parts)
        if not content.strip():
            raise ModelError("empty response", got_tokens=got_tokens)
        return content, tokens, usage

    def generate_image(self, model_id, prompt, timeout=180):
        body = {"model": model_id, "prompt": prompt, "n": 1}
        data = self._json_call("POST", "/images/generations", body,
                               timeout=timeout)
        items = data.get("data") or []
        if not items:
            raise ModelError("empty image response")
        first = items[0] or {}
        if first.get("b64_json"):
            return "b64", first["b64_json"]
        if first.get("url"):
            return "url", first["url"]
        raise ModelError("image response without data")


def _retry_after(headers):
    try:
        value = None
        if headers:
            value = headers.get("Retry-After") or headers.get("retry-after")
        return int(float(value)) if value else None
    except Exception:
        return None


# ----------------------------------------------------------------------- bot

SCHEMA = [
    "CREATE TABLE IF NOT EXISTS chat_state (key TEXT PRIMARY KEY, value TEXT)",
    """CREATE TABLE IF NOT EXISTS chat_users (
        telegram_id INTEGER PRIMARY KEY, is_owner INTEGER, enabled INTEGER,
        mode TEXT DEFAULT 'auto', selected_model_id INTEGER,
        allow_manual INTEGER DEFAULT 1, active_conversation_id INTEGER DEFAULT 0,
        daily_msg_cap INTEGER DEFAULT 0, daily_token_cap INTEGER DEFAULT 0,
        learning_enabled INTEGER DEFAULT 1,
        created_at INTEGER, last_seen_at INTEGER)""",
    """CREATE TABLE IF NOT EXISTS chat_providers (
        id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT, base_url TEXT,
        api_key_enc TEXT, enabled INTEGER DEFAULT 1, created_at INTEGER)""",
    """CREATE TABLE IF NOT EXISTS chat_models (
        id INTEGER PRIMARY KEY AUTOINCREMENT, provider_id INTEGER,
        model_id TEXT, display_name TEXT, priority INTEGER,
        enabled INTEGER DEFAULT 1, cap_text INTEGER DEFAULT 1,
        cap_image INTEGER DEFAULT 0, cap_file INTEGER DEFAULT 0,
        cap_voice INTEGER DEFAULT 0, cap_search INTEGER DEFAULT 0,
        cap_image_gen INTEGER DEFAULT 0, cooldown_until INTEGER DEFAULT 0,
        last_error TEXT, avg_latency_ms INTEGER DEFAULT 0,
        created_at INTEGER, UNIQUE(provider_id, model_id))""",
    """CREATE TABLE IF NOT EXISTS chat_conversations (
        id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER, title TEXT,
        summary TEXT DEFAULT '', summary_upto_id INTEGER DEFAULT 0,
        created_at INTEGER, updated_at INTEGER)""",
    """CREATE TABLE IF NOT EXISTS chat_messages (
        id INTEGER PRIMARY KEY AUTOINCREMENT, conversation_id INTEGER,
        user_id INTEGER, role TEXT, content TEXT, media_kind TEXT DEFAULT '',
        media_file_id TEXT DEFAULT '', media_name TEXT DEFAULT '',
        model_name TEXT DEFAULT '', tokens INTEGER DEFAULT 0,
        tokens_in INTEGER DEFAULT 0, tokens_out INTEGER DEFAULT 0,
        tokens_est INTEGER DEFAULT 0,
        created_at INTEGER)""",
    """CREATE TABLE IF NOT EXISTS chat_pending (
        user_id INTEGER PRIMARY KEY, kind TEXT, data TEXT, expires_at INTEGER)""",
    """CREATE TABLE IF NOT EXISTS chat_requests (
        id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER,
        conversation_id INTEGER, payload TEXT, status TEXT,
        created_at INTEGER, updated_at INTEGER)""",
    """CREATE TABLE IF NOT EXISTS chat_profile_items (
        id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER,
        category TEXT, item TEXT, created_at INTEGER, updated_at INTEGER,
        UNIQUE(user_id, category, item))""",
    """CREATE TABLE IF NOT EXISTS chat_profile_state (
        user_id INTEGER PRIMARY KEY, msgs_since INTEGER DEFAULT 0,
        last_learned_at INTEGER DEFAULT 0, last_msg_id INTEGER DEFAULT 0)""",
    """CREATE TABLE IF NOT EXISTS chat_usage (
        user_id INTEGER, day TEXT, messages INTEGER DEFAULT 0,
        tokens_in INTEGER DEFAULT 0, tokens_out INTEGER DEFAULT 0,
        tokens_est INTEGER DEFAULT 0, PRIMARY KEY(user_id, day))""",
    """CREATE TABLE IF NOT EXISTS chat_model_usage (
        user_id INTEGER, day TEXT, model_name TEXT,
        messages INTEGER DEFAULT 0, tokens INTEGER DEFAULT 0,
        PRIMARY KEY(user_id, day, model_name))""",
]

# Columns added after the first release; ensure_schema ALTERs them in.
SCHEMA_ALTERS = {
    "chat_users": {
        "active_conversation_id": "INTEGER DEFAULT 0",
        "daily_msg_cap": "INTEGER DEFAULT 0",
        "daily_token_cap": "INTEGER DEFAULT 0",
        "learning_enabled": "INTEGER DEFAULT 1",
    },
    "chat_messages": {
        "tokens_in": "INTEGER DEFAULT 0",
        "tokens_out": "INTEGER DEFAULT 0",
        "tokens_est": "INTEGER DEFAULT 0",
    },
}


USER_CACHE_TTL = 300        # s; invalidated earlier on local mutations
UNKNOWN_USER_TTL = 30       # s; owner adding the user invalidates it too
TOUCH_INTERVAL = 300        # s between last_seen_at writes per user


class Bot:
    """Primary bot.

    Latency design: while this process is the active primary it is the only
    writer, so the user row and pending-flow state are cached in memory and
    written through to D1 by a single ordered background writer. Simple
    menu/flow replies therefore need zero blocking D1 round trips once warm;
    the D1 copies still exist for failover to the backup Worker (a pending
    write lands within ~one D1 round trip of the reply being sent). Caches
    are dropped whenever control is (re)claimed, because the backup may have
    changed state while it was active.
    """

    def __init__(self, cfg):
        self.cfg = cfg
        self.tg = Telegram(cfg.bot_token)
        self.db = D1(cfg)
        self.offset = 0
        self._user_locks = {}
        self._locks_guard = threading.Lock()
        self._job_sem = threading.Semaphore(4)
        self._cache_lock = threading.Lock()
        self._user_cache = {}       # telegram_id -> (row_or_None, expires)
        self._pending_cache = {}    # telegram_id -> row_or_None (known)
        self._last_update_id = 0
        self._last_update_dirty = False
        self._active_mode = "primary"
        self._schema_ready = False
        self._write_queue = queue.Queue()
        self._cap_test_inflight = set()
        self._cap_test_lock = threading.Lock()
        self._learning_inflight = set()
        self._learning_lock = threading.Lock()
        self._bg_pool = concurrent.futures.ThreadPoolExecutor(
            max_workers=4, thread_name_prefix="chatbot-bg")
        threading.Thread(target=self._writer_loop, daemon=True,
                         name="chatbot-writer").start()

    # ----- ordered background D1 writer -----
    def _enqueue_write(self, label, fn, done=None):
        self._write_queue.put((label, fn, done))

    def _enqueue_write_sync(self, label, fn, timeout=20):
        """Ordered like write-behind, but the caller waits for persistence
        (sensitive key pending state must survive an immediate failover)."""
        done = threading.Event()
        self._enqueue_write(label, fn, done)
        if not done.wait(timeout):
            print("chatbot sync write %s timed out" % label)

    def _writer_loop(self):
        while True:
            # Block until work arrives (was a 0.25s poll = 4 wakeups/sec
            # forever). _persist_last_update enqueues a wake-up sentinel.
            label, fn, done = self._write_queue.get()
            if fn is not None:
                try:
                    self._run_write(label, fn)
                finally:
                    if done is not None:
                        done.set()
                    self._write_queue.task_done()
            # last_update_id is coalesced: only the newest value is written,
            # and only after queued pending/user writes, so a failover never
            # sees an update marked done before its pending state landed.
            with self._cache_lock:
                dirty = self._last_update_dirty
                value = self._last_update_id
                if dirty:
                    self._last_update_dirty = False
            if dirty:
                try:
                    self.set_state("last_update_id", value)
                except Exception as e:
                    print("chatbot last_update_id persist failed: %s" % e)
                    with self._cache_lock:
                        if self._last_update_id == value:
                            self._last_update_dirty = True
                    time.sleep(1)

    def _run_write(self, label, fn):
        for attempt in range(3):
            try:
                fn()
                return
            except Exception as e:
                if attempt == 2:
                    print("chatbot background write %s failed: %s"
                          % (label, short_error(str(e))))
                else:
                    time.sleep(0.3 * (attempt + 1))

    def _flush_writes(self, timeout=10):
        """Wait until queued writes and last_update_id are persisted (tests)."""
        deadline = time.time() + timeout
        while time.time() < deadline:
            with self._cache_lock:
                dirty = self._last_update_dirty
            if self._write_queue.empty() and not dirty:
                return True
            time.sleep(0.02)
        return False

    def _persist_last_update(self, update_id):
        with self._cache_lock:
            if update_id > self._last_update_id:
                self._last_update_id = int(update_id)
                wake = not self._last_update_dirty
                self._last_update_dirty = True
            else:
                wake = False
        if wake:
            self._write_queue.put((None, None, None))  # wake writer thread

    def _invalidate_caches(self):
        with self._cache_lock:
            self._user_cache.clear()
            self._pending_cache.clear()

    def invalidate_user(self, telegram_id):
        with self._cache_lock:
            self._user_cache.pop(int(telegram_id), None)

    # ----- schema / state -----
    def ensure_schema(self):
        for sql in SCHEMA:
            self.db.query(sql)
        for table, columns in SCHEMA_ALTERS.items():
            cols = {r.get("name") for r in
                    self.db.query("PRAGMA table_info(%s)" % table)}
            for column, decl in columns.items():
                if column not in cols:
                    self.db.query("ALTER TABLE %s ADD COLUMN %s %s"
                                  % (table, column, decl))
        now = int(time.time())
        self.db.query(
            "INSERT OR IGNORE INTO chat_users (telegram_id, is_owner, enabled,"
            " mode, allow_manual, created_at, last_seen_at)"
            " VALUES (?, 1, 1, 'auto', 1, ?, ?)",
            [self.cfg.owner_id, now, now])
        self.db.query("UPDATE chat_users SET is_owner=1, enabled=1"
                      " WHERE telegram_id=?", [self.cfg.owner_id])
        self._schema_ready = True

    def get_state(self):
        return {r["key"]: r["value"] for r in
                self.db.query("SELECT key, value FROM chat_state")}

    def set_state(self, key, value):
        self.db.query("INSERT INTO chat_state (key, value) VALUES (?, ?)"
                      " ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                      [key, str(value)])

    def write_heartbeat(self):
        self.set_state("heartbeat_at", int(time.time()))

    def reclaim_primary(self, reason=""):
        previous = None
        try:
            state = self.get_state()
            previous = state.get("active_mode")
            # The backup may have handled updates / changed users and
            # pending flows while it was active: resync the offset and drop
            # every cache before serving again.
            stored = int(state.get("last_update_id") or 0)
            with self._cache_lock:
                if stored > self._last_update_id:
                    self._last_update_id = stored
                self.offset = max(self.offset, self._last_update_id + 1
                                  if self._last_update_id else 0)
            self._invalidate_caches()
        except Exception:
            pass
        self.tg.call("deleteWebhook", {"drop_pending_updates": False}, timeout=20)
        self.set_state("active_mode", "primary")
        self._active_mode = "primary"
        self.write_heartbeat()
        print("chatbot failover: primary reclaimed control (%s)"
              % (reason or "startup"))
        if previous == "backup":
            try:
                self.tg.send(self.cfg.owner_id,
                             "✅ سرور اصلی برگشت؛ ربات چت‌بات دوباره روی "
                             "Wispbyte فعال شد و پشتیبان کنار رفت.",
                             self.main_keyboard(self.get_user(self.cfg.owner_id)))
            except Exception as e:
                print("chatbot handback message failed: %s" % e)

    def heartbeat_loop(self):
        while True:
            try:
                if not self._schema_ready:
                    self.ensure_schema()
                state = self.get_state()
                mode = state.get("active_mode")
                heartbeat = state.get("heartbeat_at")
                age = None
                try:
                    age = time.time() - float(heartbeat)
                except (TypeError, ValueError):
                    age = None
                self._active_mode = mode or "primary"
                if mode != "backup":
                    if mode != "primary":
                        self.set_state("active_mode", "primary")
                        self._active_mode = "primary"
                    self.write_heartbeat()
                elif age is None or age > self.cfg.failover_after_seconds:
                    # Backup active but our heartbeat is stale: we were down
                    # and are back — reclaim. Fresh heartbeat + backup mode
                    # means backup just took over; wait, do not fight it.
                    self.reclaim_primary("heartbeat stale while backup active")
            except Exception as e:
                print("chatbot heartbeat error: %s" % e)
            time.sleep(self.cfg.heartbeat_seconds)

    # ----- users -----
    def get_user(self, telegram_id):
        """Cached user row (shared dict; local mutations update the cache).

        A cold read also fetches the pending flow in the same D1 query and
        seeds the pending cache, so a first text message costs one round
        trip instead of two.
        """
        uid = int(telegram_id)
        now = time.time()
        with self._cache_lock:
            hit = self._user_cache.get(uid)
            if hit and hit[1] > now:
                return hit[0]
        row = self.db.one(
            "SELECT u.*, p.kind AS _p_kind, p.data AS _p_data,"
            " p.expires_at AS _p_expires FROM chat_users u"
            " LEFT JOIN chat_pending p ON p.user_id=u.telegram_id"
            " WHERE u.telegram_id=?", [uid])
        if row is None:
            with self._cache_lock:
                self._user_cache[uid] = (None, now + UNKNOWN_USER_TTL)
            return None
        p_kind = row.pop("_p_kind", None)
        p_data = row.pop("_p_data", None)
        p_expires = row.pop("_p_expires", None)
        with self._cache_lock:
            self._user_cache[uid] = (row, now + USER_CACHE_TTL)
            if uid not in self._pending_cache:
                if p_kind:
                    data = loads_payload(p_data) or {}
                    self._pending_cache[uid] = {
                        "user_id": uid, "kind": p_kind, "data": data,
                        "expires_at": p_expires}
                else:
                    self._pending_cache[uid] = None
        return row

    def touch_user(self, user):
        """Throttled, non-blocking last_seen_at update."""
        now = int(time.time())
        if now - int(user.get("last_seen_at") or 0) < TOUCH_INTERVAL:
            return
        user["last_seen_at"] = now
        uid = int(user["telegram_id"])
        self._enqueue_write("touch_user", lambda: self.db.query(
            "UPDATE chat_users SET last_seen_at=? WHERE telegram_id=?",
            [now, uid]))

    def is_owner(self, user):
        return bool(user and int(user.get("is_owner") or 0))

    # ----- usage / daily caps (Tehran day) -----
    def today_usage(self, user_id):
        row = None
        try:
            row = self.db.one(
                "SELECT * FROM chat_usage WHERE user_id=? AND day=?",
                [int(user_id), tehran_day()])
        except Exception as e:
            print("chatbot today_usage failed: %s" % short_error(str(e)))
        row = row or {}
        return {"messages": int(row.get("messages") or 0),
                "tokens_in": int(row.get("tokens_in") or 0),
                "tokens_out": int(row.get("tokens_out") or 0),
                "tokens_est": int(row.get("tokens_est") or 0)}

    def record_usage(self, user_id, model_name, tokens_in, tokens_out, est,
                     count_message=True):
        """Atomic upserts into chat_usage + chat_model_usage (Tehran
        today). tokens_est stores how many of the tokens are estimated.
        Best-effort: a usage write must never break answer delivery."""
        day = tehran_day()
        tin, tout = int(tokens_in or 0), int(tokens_out or 0)
        test = (tin + tout) if est else 0
        msgs = 1 if count_message else 0
        try:
            self.db.query(
                "INSERT INTO chat_usage (user_id, day, messages, tokens_in,"
                " tokens_out, tokens_est) VALUES (?, ?, ?, ?, ?, ?)"
                " ON CONFLICT(user_id, day) DO UPDATE SET"
                " messages=messages+excluded.messages,"
                " tokens_in=tokens_in+excluded.tokens_in,"
                " tokens_out=tokens_out+excluded.tokens_out,"
                " tokens_est=tokens_est+excluded.tokens_est",
                [int(user_id), day, msgs, tin, tout, test])
            self.db.query(
                "INSERT INTO chat_model_usage (user_id, day, model_name,"
                " messages, tokens) VALUES (?, ?, ?, ?, ?)"
                " ON CONFLICT(user_id, day, model_name) DO UPDATE SET"
                " messages=messages+excluded.messages,"
                " tokens=tokens+excluded.tokens",
                [int(user_id), day, str(model_name or "مدل"), msgs,
                 tin + tout])
        except Exception as e:
            print("chatbot record_usage failed: %s" % short_error(str(e)))

    @staticmethod
    def _cap_line(label, cap, used):
        cap = int(cap or 0)
        if cap <= 0:
            return "%s: <b>نامحدود</b> (امروز: %s)" % (label, fa_digits(used))
        return ("%s: <b>%s</b> (امروز: %s، باقی‌مانده: %s)"
                % (label, fa_digits(cap), fa_digits(used),
                   fa_digits(max(0, cap - used))))

    def caps_lines(self, user, usage=None):
        usage = usage if usage is not None else self.today_usage(
            user["telegram_id"])
        tokens_used = usage["tokens_in"] + usage["tokens_out"]
        return "\n".join([
            self._cap_line("✉️ سقف پیام روزانه",
                           user.get("daily_msg_cap"), usage["messages"]),
            self._cap_line("🔢 سقف توکن روزانه",
                           user.get("daily_token_cap"), tokens_used),
        ])

    def check_caps(self, user, chat_id=None, request_id=None, payload=None):
        """True when generation may proceed. When a daily cap is hit:
        send the Persian block message and mark the request failed
        (retryable after Tehran midnight); never calls a model."""
        msg_cap = int(user.get("daily_msg_cap") or 0)
        token_cap = int(user.get("daily_token_cap") or 0)
        if msg_cap <= 0 and token_cap <= 0:
            return True
        usage = self.today_usage(user["telegram_id"])
        tokens_used = usage["tokens_in"] + usage["tokens_out"]
        blocked = []
        if msg_cap > 0 and usage["messages"] >= msg_cap:
            blocked.append("✉️ پیام: سقف %s، استفاده‌شده %s، باقی‌مانده ۰"
                           % (fa_digits(msg_cap),
                              fa_digits(usage["messages"])))
        if token_cap > 0 and tokens_used >= token_cap:
            blocked.append("🔢 توکن: سقف %s، استفاده‌شده %s، باقی‌مانده ۰"
                           % (fa_digits(token_cap), fa_digits(tokens_used)))
        if not blocked:
            return True
        if request_id is not None:
            try:
                self.update_request(request_id, payload, "failed")
            except Exception:
                pass
        if chat_id is not None:
            hours = seconds_until_tehran_midnight() / 3600.0
            wait = ("کمتر از یک ساعت" if hours < 1 else
                    "حدود %s ساعت" % fa_digits(int(round(hours))))
            keyboard = None
            if request_id is not None:
                keyboard = [[{"text": "🔁 تلاش دوباره",
                              "callback_data": cb_retry(request_id)}],
                            self.back_row(cb_home())]
            try:
                self.tg.send(
                    chat_id,
                    "⛔ <b>سقف روزانه‌ات تمام شده است.</b>\n%s\n\n"
                    "سقف‌ها نیمه‌شب تهران (حدود %s دیگر) صفر می‌شوند؛ "
                    "بعد از آن با «تلاش دوباره» همین درخواست را بفرست."
                    % ("\n".join(blocked), wait), keyboard)
            except Exception:
                pass
        return False

    # ----- pending flows -----
    # Cache-first with ordered write-through: the reply never waits for D1,
    # and set/clear operations reach D1 in the order they happened, so the
    # backup sees a consistent flow state if it takes over.
    def set_pending(self, user_id, kind, data=None):
        uid = int(user_id)
        expires = int(time.time()) + PENDING_TTL
        row = {"user_id": uid, "kind": kind,
               "data": copy.deepcopy(data or {}), "expires_at": expires}
        with self._cache_lock:
            self._pending_cache[uid] = row
        payload = json.dumps(row["data"])
        write = lambda: self.db.query(  # noqa: E731
            "INSERT INTO chat_pending (user_id, kind, data, expires_at)"
            " VALUES (?, ?, ?, ?) ON CONFLICT(user_id) DO UPDATE SET"
            " kind=excluded.kind, data=excluded.data,"
            " expires_at=excluded.expires_at",
            [uid, kind, payload, expires])
        if str(kind).startswith(SENSITIVE_PENDING_PREFIXES):
            self._enqueue_write_sync("set_pending", write)
        else:
            self._enqueue_write("set_pending", write)

    def get_pending(self, user_id):
        uid = int(user_id)
        with self._cache_lock:
            known = uid in self._pending_cache
            row = self._pending_cache.get(uid)
        if not known:
            fetched = self.db.one(
                "SELECT * FROM chat_pending WHERE user_id=?", [uid])
            if fetched:
                fetched["data"] = loads_payload(fetched.get("data")) or {}
            with self._cache_lock:
                # A concurrent set_pending wins over this stale read.
                row = self._pending_cache.setdefault(uid, fetched)
        if not row:
            return None
        if pending_expired(row.get("expires_at")):
            self.clear_pending(uid)
            return None
        return {"user_id": uid, "kind": row["kind"],
                "data": copy.deepcopy(row.get("data") or {}),
                "expires_at": row.get("expires_at")}

    def clear_pending(self, user_id):
        uid = int(user_id)
        with self._cache_lock:
            if self._pending_cache.get(uid) is None and \
                    uid in self._pending_cache:
                return  # already known-empty; nothing to delete in D1
            known = uid in self._pending_cache
            current = self._pending_cache.get(uid)
            self._pending_cache[uid] = None
        write = lambda: self.db.query(  # noqa: E731
            "DELETE FROM chat_pending WHERE user_id=?", [uid])
        sensitive = (not known) or bool(
            current and str(current.get("kind") or "").startswith(
                SENSITIVE_PENDING_PREFIXES))
        if sensitive:
            self._enqueue_write_sync("clear_pending", write)
        else:
            self._enqueue_write("clear_pending", write)

    def sensitive_pending(self, user_id):
        pending = self.get_pending(user_id)
        if pending and str(pending.get("kind") or "").startswith(
                SENSITIVE_PENDING_PREFIXES):
            return pending
        return None

    # ----- models / providers -----
    def all_models(self):
        return self.db.query(
            "SELECT m.*, p.name AS provider_name, p.base_url AS base_url,"
            " p.api_key_enc AS api_key_enc, p.enabled AS provider_enabled"
            " FROM chat_models m JOIN chat_providers p ON p.id=m.provider_id"
            " ORDER BY m.priority, m.id")

    def get_model(self, model_id):
        return self.db.one(
            "SELECT m.*, p.name AS provider_name, p.base_url AS base_url,"
            " p.api_key_enc AS api_key_enc, p.enabled AS provider_enabled"
            " FROM chat_models m JOIN chat_providers p ON p.id=m.provider_id"
            " WHERE m.id=?", [int(model_id)])

    def provider_client(self, model):
        api_key = decrypt_secret(self.cfg.key_material, model["api_key_enc"])
        return ProviderClient(model["base_url"], api_key)

    def next_priority(self):
        row = self.db.one("SELECT MAX(priority) AS p FROM chat_models")
        return int((row or {}).get("p") or 0) + 1

    def add_model(self, provider_id, model_id):
        model_id = str(model_id).strip()
        if not model_id:
            return None
        # One round trip: priority computed in SQL, id via RETURNING.
        # NB: SQLite rejects ON CONFLICT after INSERT...SELECT, so guard
        # with WHERE NOT EXISTS instead (duplicate -> no row -> SELECT).
        row = self.db.one(
            "INSERT INTO chat_models (provider_id, model_id, display_name,"
            " priority, created_at) SELECT ?, ?, ?,"
            " (SELECT COALESCE(MAX(priority), 0) + 1 FROM chat_models), ?"
            " WHERE NOT EXISTS (SELECT 1 FROM chat_models"
            " WHERE provider_id=? AND model_id=?) RETURNING id",
            [int(provider_id), model_id, model_id[:80], int(time.time()),
             int(provider_id), model_id])
        if row:
            return int(row["id"])
        existing = self.db.one(
            "SELECT id FROM chat_models WHERE provider_id=? AND model_id=?",
            [int(provider_id), model_id])
        return int(existing["id"]) if existing else None

    # ----- conversations -----
    def _set_active_conversation(self, user, cid):
        user["active_conversation_id"] = int(cid)
        uid = int(user["telegram_id"])
        self._enqueue_write("active_conversation", lambda: self.db.query(
            "UPDATE chat_users SET active_conversation_id=?"
            " WHERE telegram_id=?", [int(cid), uid]))

    def active_conversation(self, user, create=True):
        cid = int(user.get("active_conversation_id") or 0)
        conv = None
        if cid:
            conv = self.db.one(
                "SELECT * FROM chat_conversations WHERE id=? AND user_id=?",
                [cid, int(user["telegram_id"])])
        if not conv and create:
            now = int(time.time())
            conv = self.db.one(
                "INSERT INTO chat_conversations (user_id, title, created_at,"
                " updated_at) VALUES (?, ?, ?, ?) RETURNING *",
                [int(user["telegram_id"]), "گفت‌وگوی جدید", now, now])
            self._set_active_conversation(user, conv["id"])
        return conv

    def new_conversation(self, user):
        now = int(time.time())
        row = self.db.one(
            "INSERT INTO chat_conversations (user_id, title, created_at,"
            " updated_at) VALUES (?, ?, ?, ?) RETURNING id",
            [int(user["telegram_id"]), "گفت‌وگوی جدید", now, now])
        cid = int(row["id"])
        self._set_active_conversation(user, cid)
        return cid

    # ----- keyboards / screens -----
    def main_keyboard(self, user):
        if self.is_owner(user):
            return [
                [{"text": "🆕 گفت‌وگوی جدید", "callback_data": cb_new_conv()},
                 {"text": "💬 گفت‌وگوهای من", "callback_data": cb_convs(0)}],
                [{"text": "🤖 مدل‌ها", "callback_data": cb_models(0)},
                 {"text": "👥 کاربرهای مجاز", "callback_data": cb_users(0)}],
                [{"text": "📊 آمار کلی", "callback_data": cb_stats()},
                 {"text": "⚙️ تنظیمات", "callback_data": cb_settings()}],
                [{"text": "🎨 ساخت عکس", "callback_data": cb_image_gen()},
                 {"text": "🤖 انتخاب مدل", "callback_data": cb_select_page(0)}],
                [{"text": "🧠 پروفایل من", "callback_data": cb_profile()}],
            ]
        rows = [
            [{"text": "🆕 گفت‌وگوی جدید", "callback_data": cb_new_conv()},
             {"text": "💬 گفت‌وگوهای من", "callback_data": cb_convs(0)}],
        ]
        if int(user.get("allow_manual") or 0):
            rows.append([{"text": "🎨 ساخت عکس", "callback_data": cb_image_gen()},
                         {"text": "🤖 انتخاب مدل",
                          "callback_data": cb_select_page(0)}])
        else:
            rows.append([{"text": "🎨 ساخت عکس", "callback_data": cb_image_gen()}])
        rows.append([{"text": "📊 آمار من", "callback_data": cb_stats()},
                     {"text": "🧠 پروفایل من", "callback_data": cb_profile()}])
        return rows

    def home_text(self, user):
        mode = "دستی" if user.get("mode") == "manual" else "اتوماتیک"
        return ("سلام 👋\nبه ربات چت‌بات هوش مصنوعی خوش آمدی.\n"
                "حالت انتخاب مدل: <b>%s</b>\n\n"
                "پیامت را همین‌جا بنویس یا یکی را انتخاب کن:" % mode)

    def show_home(self, chat_id, user, message_id=None):
        text = self.home_text(user)
        keyboard = self.main_keyboard(user)
        if message_id:
            self.tg.edit(chat_id, message_id, text, keyboard)
        else:
            self.tg.send_screen(chat_id, text, keyboard)

    def show_screen(self, chat_id, text, keyboard, message_id=None):
        if message_id:
            self.tg.edit(chat_id, message_id, text, keyboard)
        else:
            self.tg.send_screen(chat_id, text, keyboard)

    @staticmethod
    def back_row(callback):
        return [{"text": "⬅️ برگشت", "callback_data": callback},
                {"text": "🏠 منوی اصلی", "callback_data": cb_home()}]

    def show_conversations(self, chat_id, user, page, message_id=None):
        rows = self.db.query(
            "SELECT *, (SELECT COUNT(*) FROM chat_conversations"
            " WHERE user_id=?) AS _total FROM chat_conversations"
            " WHERE user_id=? ORDER BY updated_at DESC LIMIT 8 OFFSET ?",
            [int(user["telegram_id"]), int(user["telegram_id"]),
             max(0, int(page or 0)) * 8])
        total = int(rows[0].get("_total") or 0) if rows else 0
        if not rows and int(page or 0) > 0:
            # Page past the end: fall back to a count + first page.
            total = int((self.db.one(
                "SELECT COUNT(*) AS c FROM chat_conversations WHERE user_id=?",
                [int(user["telegram_id"])]) or {}).get("c") or 0)
            page, total_pages, offset = paginate(total, page, 8)
            rows = self.db.query(
                "SELECT * FROM chat_conversations WHERE user_id=?"
                " ORDER BY updated_at DESC LIMIT 8 OFFSET ?",
                [int(user["telegram_id"]), offset])
        else:
            page, total_pages, offset = paginate(total, page, 8)
        active = int(user.get("active_conversation_id") or 0)
        keyboard = []
        for conv in rows:
            mark = "✅ " if int(conv["id"]) == active else ""
            label = "%s%s — %s" % (mark, str(conv.get("title") or "گفت‌وگو")[:40],
                                   fa_date(conv.get("updated_at")))
            keyboard.append([{"text": label,
                              "callback_data": cb_conv_open(conv["id"])}])
        keyboard += page_nav(page, total_pages, "convs:")
        keyboard.append([{"text": "🆕 گفت‌وگوی جدید",
                          "callback_data": cb_new_conv()}])
        keyboard.append(self.back_row(cb_home()))
        text = "💬 <b>گفت‌وگوهای من</b>" if rows else \
            "💬 هنوز گفت‌وگویی نداری. یک پیام بنویس تا شروع شود."
        self.show_screen(chat_id, text, keyboard, message_id)

    def show_conversation(self, chat_id, user, conv_id, message_id=None):
        conv = self.db.one(
            "SELECT c.*, (SELECT COUNT(*) FROM chat_messages m"
            " WHERE m.conversation_id=c.id) AS _count"
            " FROM chat_conversations c WHERE c.id=? AND c.user_id=?",
            [int(conv_id), int(user["telegram_id"])])
        if not conv:
            self.show_conversations(chat_id, user, 0, message_id)
            return
        self._set_active_conversation(user, conv_id)
        count = int(conv.get("_count") or 0)
        text = ("💬 <b>%s</b>\nتاریخ: %s | پیام‌ها: %s\n\n"
                "این گفت‌وگو فعال شد؛ پیام بعدی‌ات همین‌جا ادامه پیدا می‌کند."
                % (esc(conv.get("title") or "گفت‌وگو"),
                   fa_date(conv.get("updated_at")), fa_digits(count)))
        keyboard = [
            [{"text": "✏️ تغییر نام", "callback_data": cb_conv_rename(conv_id)},
             {"text": "🗑️ حذف", "callback_data": cb_conv_del(conv_id)}],
            self.back_row(cb_convs(0)),
        ]
        self.show_screen(chat_id, text, keyboard, message_id)

    def show_select_model(self, chat_id, user, page, message_id=None):
        models = [m for m in self.all_models()
                  if int(m.get("enabled") or 0)
                  and int(m.get("provider_enabled") or 0)
                  and int(m.get("cap_text") or 0)]
        page, total_pages, offset = paginate(len(models), page, 10)
        mode = user.get("mode") or "auto"
        selected = int(user.get("selected_model_id") or 0)
        keyboard = [[{"text": ("✅ " if mode == "auto" else "")
                       + "🔄 اتوماتیک (قوی‌ترین مدل موجود)",
                      "callback_data": cb_select_auto()}]]
        for m in models[offset:offset + 10]:
            mark = "✅ " if mode == "manual" and int(m["id"]) == selected else ""
            keyboard.append([{
                "text": "%s%s. %s" % (mark, fa_digits(m["priority"]),
                                      model_display(m)[:45]),
                "callback_data": cb_select(m["id"])}])
        keyboard += page_nav(page, total_pages, "selmodel:")
        keyboard.append(self.back_row(cb_home()))
        text = ("🤖 <b>انتخاب مدل</b>\nحالت فعلی: <b>%s</b>\n"
                "در حالت دستی اگر مدل خراب شود، خودکار به مدل بعدی می‌رویم "
                "و خبرت می‌کنیم."
                % ("دستی" if mode == "manual" else "اتوماتیک"))
        if not models:
            text += "\n\nهنوز مدلی اضافه نشده است."
        self.show_screen(chat_id, text, keyboard, message_id)

    def show_settings(self, chat_id, user, message_id=None):
        mode = self._active_mode or "primary"
        text = ("⚙️ <b>تنظیمات</b>\n\n"
                "سرور فعال: <b>%s</b>\n"
                "مهلت پاسخ ندادن مدل: <b>%s ثانیه</b>\n"
                "رمزنگاری کلیدها: <b>%s</b>\n"
                "🧠 یادگیری پروفایل من: <b>%s</b>\n\n"
                "<b>سقف‌های روزانه من</b> (روز تهران)\n%s"
                % ("Wispbyte (اصلی)" if mode == "primary" else "Worker (پشتیبان)",
                   fa_digits(PROGRESS_DEADLINE),
                   "کلید جدا" if self.cfg.encryption_key else "توکن ربات",
                   "روشن ✅" if learning_enabled(user) else "خاموش ⛔",
                   self.caps_lines(user)))
        keyboard = [
            [{"text": "🧠 پروفایل من", "callback_data": cb_profile()},
             {"text": "📊 آمار کلی", "callback_data": cb_stats()}],
            self.back_row(cb_home()),
        ]
        self.show_screen(chat_id, text, keyboard, message_id)

    # ----- stats -----
    def _usage_sums(self, user_id=None):
        """(today_dict, week_dict) from chat_usage; user_id None = all."""
        today = tehran_day()
        week_start = tehran_day(int(time.time()) - 6 * 86400)
        where, params = "", []
        if user_id is not None:
            where, params = "user_id=? AND ", [int(user_id)]
        def agg(day_clause, extra):
            row = self.db.one(
                "SELECT COALESCE(SUM(messages),0) AS messages,"
                " COALESCE(SUM(tokens_in),0) AS tokens_in,"
                " COALESCE(SUM(tokens_out),0) AS tokens_out,"
                " COALESCE(SUM(tokens_est),0) AS tokens_est"
                " FROM chat_usage WHERE %s%s" % (where, day_clause),
                params + extra) or {}
            return {k: int(row.get(k) or 0) for k in
                    ("messages", "tokens_in", "tokens_out", "tokens_est")}
        return agg("day=?", [today]), agg("day>=?", [week_start])

    def _top_models(self, user_id=None, limit=5):
        week_start = tehran_day(int(time.time()) - 6 * 86400)
        where, params = "", [week_start]
        if user_id is not None:
            where, params = "user_id=? AND ", [int(user_id), week_start]
        rows = self.db.query(
            "SELECT model_name, SUM(messages) AS messages,"
            " SUM(tokens) AS tokens FROM chat_model_usage"
            " WHERE %sday>=? GROUP BY model_name"
            " ORDER BY messages DESC, tokens DESC LIMIT ?" % where,
            params + [int(limit)])
        if rows:
            return rows
        # Pre-phase-3 history has no usage rows; fall back to messages.
        where, params = "", []
        if user_id is not None:
            where, params = "user_id=? AND ", [int(user_id)]
        return self.db.query(
            "SELECT model_name, COUNT(*) AS messages,"
            " COALESCE(SUM(tokens),0) AS tokens FROM chat_messages"
            " WHERE %srole='assistant' AND model_name<>''"
            " GROUP BY model_name ORDER BY messages DESC LIMIT ?" % where,
            params + [int(limit)])

    @staticmethod
    def _top_models_text(rows):
        if not rows:
            return "—"
        return "\n".join(
            "• %s — %s پیام، %s توکن"
            % (esc(r.get("model_name") or "مدل"),
               fa_digits(r.get("messages") or 0),
               fa_digits(r.get("tokens") or 0)) for r in rows)

    def show_stats(self, chat_id, user, message_id=None, target_id=None):
        """stats callback: owner=overall, authorized=own;
        ustats:<uid> (owner-only) = that user."""
        if target_id is not None:
            target = self.get_user(target_id)
            if not target:
                self.show_users(chat_id, 0, message_id)
                return
            self._show_user_stats(chat_id, target, message_id,
                                  back=cb_user(target_id))
        elif self.is_owner(user):
            self._show_overall_stats(chat_id, message_id)
        else:
            self._show_user_stats(chat_id, user, message_id, back=cb_home())

    def _show_user_stats(self, chat_id, target, message_id=None, back=None):
        uid = int(target["telegram_id"])
        today, week = self._usage_sums(uid)
        totals = self.db.one(
            "SELECT SUM(CASE WHEN role='user' THEN 1 ELSE 0 END) AS user_msgs,"
            " COALESCE(SUM(tokens),0) AS tokens,"
            " MAX(created_at) AS last_msg FROM chat_messages WHERE user_id=?",
            [uid]) or {}
        last_activity = max(int(target.get("last_seen_at") or 0),
                            int(totals.get("last_msg") or 0))
        est_mark = " (بخشی تخمینی)" if today["tokens_est"] else ""
        text = (
            "📊 <b>آمار %s</b>%s\n\n"
            "✉️ پیام‌های تولیدشده: امروز <b>%s</b> | ۷ روز اخیر <b>%s</b>\n"
            "💬 کل پیام‌های کاربر در تاریخچه: <b>%s</b>\n"
            "🔢 توکن امروز: ورودی <b>%s</b> + خروجی <b>%s</b> = <b>%s</b>%s\n"
            "🔢 توکن ۷ روز اخیر: <b>%s</b>\n"
            "🔢 کل توکن پاسخ‌ها در تاریخچه: <b>%s</b>\n\n"
            "<b>سقف‌های روزانه</b> (روز تهران)\n%s\n\n"
            "🤖 <b>مدل‌های پرکاربرد (۷ روز)</b>\n%s\n\n"
            "🕐 آخرین فعالیت: %s"
            % (fa_digits(uid),
               " (مالک 👑)" if int(target.get("is_owner") or 0) else "",
               fa_digits(today["messages"]), fa_digits(week["messages"]),
               fa_digits(totals.get("user_msgs") or 0),
               fa_digits(today["tokens_in"]), fa_digits(today["tokens_out"]),
               fa_digits(today["tokens_in"] + today["tokens_out"]), est_mark,
               fa_digits(week["tokens_in"] + week["tokens_out"]),
               fa_digits(totals.get("tokens") or 0),
               self.caps_lines(target, today),
               self._top_models_text(self._top_models(uid)),
               fa_datetime(last_activity) if last_activity else "—"))
        keyboard = [self.back_row(back or cb_home())]
        self.show_screen(chat_id, text, keyboard, message_id)

    def _show_overall_stats(self, chat_id, message_id=None):
        today, week = self._usage_sums()
        users = self.db.one(
            "SELECT COUNT(*) AS total,"
            " COALESCE(SUM(enabled),0) AS enabled FROM chat_users") or {}
        convs = self.db.one(
            "SELECT COUNT(*) AS c FROM chat_conversations") or {}
        totals = self.db.one(
            "SELECT SUM(CASE WHEN role='user' THEN 1 ELSE 0 END) AS user_msgs,"
            " COALESCE(SUM(tokens),0) AS tokens FROM chat_messages") or {}
        top_users = self.db.query(
            "SELECT user_id, messages, tokens_in+tokens_out AS tokens"
            " FROM chat_usage WHERE day=? ORDER BY messages DESC,"
            " tokens DESC LIMIT 5", [tehran_day()])
        top_users_text = "\n".join(
            "• %s — %s پیام، %s توکن"
            % (fa_digits(r.get("user_id") or 0),
               fa_digits(r.get("messages") or 0),
               fa_digits(r.get("tokens") or 0)) for r in top_users) or "—"
        est_mark = " (بخشی تخمینی)" if today["tokens_est"] else ""
        text = (
            "📊 <b>آمار کلی</b>\n\n"
            "👥 کاربرها: <b>%s</b> فعال از <b>%s</b>\n"
            "💬 گفت‌وگوها: <b>%s</b>\n"
            "✉️ پیام‌های تولیدشده: امروز <b>%s</b> | ۷ روز اخیر <b>%s</b>"
            " | کل تاریخچه <b>%s</b>\n"
            "🔢 توکن: امروز <b>%s</b>%s | ۷ روز اخیر <b>%s</b>"
            " | کل تاریخچه <b>%s</b>\n\n"
            "🤖 <b>مدل‌های پرکاربرد (۷ روز)</b>\n%s\n\n"
            "👤 <b>کاربرهای پرکاربرد امروز</b>\n%s"
            % (fa_digits(users.get("enabled") or 0),
               fa_digits(users.get("total") or 0),
               fa_digits(convs.get("c") or 0),
               fa_digits(today["messages"]), fa_digits(week["messages"]),
               fa_digits(totals.get("user_msgs") or 0),
               fa_digits(today["tokens_in"] + today["tokens_out"]), est_mark,
               fa_digits(week["tokens_in"] + week["tokens_out"]),
               fa_digits(totals.get("tokens") or 0),
               self._top_models_text(self._top_models()),
               top_users_text))
        self.show_screen(chat_id, text, [self.back_row(cb_home())],
                         message_id)

    # ----- profile -----
    def profile_items(self, user_id):
        return self.db.query(
            "SELECT * FROM chat_profile_items WHERE user_id=?"
            " ORDER BY category, id", [int(user_id)])

    def show_profile(self, chat_id, user, message_id=None):
        uid = int(user["telegram_id"])
        items = self.profile_items(uid)
        state = self.db.one(
            "SELECT * FROM chat_profile_state WHERE user_id=?", [uid]) or {}
        enabled = learning_enabled(user)
        lines = ["🧠 <b>پروفایل من</b>",
                 "یادگیری خودکار: <b>%s</b>"
                 % ("روشن ✅" if enabled else "خاموش ⛔")]
        if state.get("last_learned_at"):
            lines.append("آخرین یادگیری: %s"
                         % fa_datetime(state["last_learned_at"]))
        if enabled:
            lines.append("تا یادگیری بعدی: %s از %s پیام"
                         % (fa_digits(min(int(state.get("msgs_since") or 0),
                                           PROFILE_LEARN_EVERY)),
                            fa_digits(PROFILE_LEARN_EVERY)))
        lines.append("")
        if items:
            grouped = {}
            for row in items:
                cat = row.get("category")
                if cat not in PROFILE_CATEGORIES:
                    cat = "other"
                grouped.setdefault(cat, []).append(row)
            for cat, label in PROFILE_CATEGORIES.items():
                if cat not in grouped:
                    continue
                lines.append("<b>%s</b>" % label)
                for row in grouped[cat]:
                    lines.append("• %s" % esc(row.get("item") or ""))
                lines.append("")
            lines.append("هر نکته را می‌توانی جدا حذف کنی؛ نکته‌های حساس "
                         "(سلامت، مذهب، سیاست، نشانی دقیق، رمزها و امور "
                         "مالی) هرگز یاد گرفته نمی‌شوند.")
        else:
            lines.append(
                "هنوز چیزی یاد نگرفته‌ام. هر %s پیام متنی، از پیام‌هایت "
                "ترجیح‌های ماندگار را یاد می‌گیرم (زبان و لحن، سطح جزئیات، "
                "موضوع‌های همیشگی و قالب پاسخ) تا جواب‌ها را با سلیقه‌ات "
                "تنظیم کنم. نکته‌های حساس هرگز ذخیره نمی‌شوند و هر وقت "
                "بخواهی می‌توانی یادگیری را خاموش یا همه را پاک کنی."
                % fa_digits(PROFILE_LEARN_EVERY))
        keyboard = []
        for row in items:
            short = str(row.get("item") or "")[:30]
            keyboard.append([{
                "text": "🗑️ حذف: %s" % short,
                "callback_data": cb_profile_del(row["id"])}])
        keyboard.append([
            {"text": "⏸️ خاموش کردن یادگیری" if enabled
             else "▶️ روشن کردن یادگیری",
             "callback_data": cb_profile_learn(0 if enabled else 1)},
            {"text": "🧠 یادگیری الان", "callback_data": cb_profile_now()}])
        if items:
            keyboard.append([{"text": "🗑️ پاک کردن همه نکته‌ها",
                              "callback_data": cb_profile_clear()}])
        keyboard.append(self.back_row(cb_home()))
        self.show_screen(chat_id, "\n".join(lines), keyboard, message_id)


    # ----- owner: models -----
    def show_models(self, chat_id, page, message_id=None):
        models = self.all_models()
        page, total_pages, offset = paginate(len(models), page, 10)
        keyboard = []
        for m in models[offset:offset + 10]:
            state = "" if int(m.get("enabled") or 0) else " ⛔"
            keyboard.append([{
                "text": "%s. %s%s" % (fa_digits(m["priority"]),
                                      model_display(m)[:45], state),
                "callback_data": cb_model(m["id"])}])
        keyboard += page_nav(page, total_pages, "models:")
        keyboard.append([{"text": "➕ افزودن ارائه‌دهنده",
                          "callback_data": cb_provider_add()},
                         {"text": "🏢 ارائه‌دهنده‌ها",
                          "callback_data": cb_providers(0)}])
        keyboard.append(self.back_row(cb_home()))
        text = ("🤖 <b>مدل‌ها</b> (شماره ۱ قوی‌ترین است)"
                if models else
                "🤖 هنوز مدلی نیست. اول یک ارائه‌دهنده اضافه کن.")
        self.show_screen(chat_id, text, keyboard, message_id)

    def show_model(self, chat_id, model_id, message_id=None):
        m = self.get_model(model_id)
        if not m:
            self.show_models(chat_id, 0, message_id)
            return
        caps = " | ".join("%s %s" % ("✅" if int(m.get(col) or 0) else "❌",
                                     CAP_LABELS[key])
                          for key, col in CAP_COLUMNS.items())
        cooldown = int(m.get("cooldown_until") or 0)
        cool_text = ""
        if cooldown > int(time.time()):
            mins = max(1, (cooldown - int(time.time())) // 60)
            cool_text = "\n⏸️ در استراحت تا %s دقیقه دیگر" % fa_digits(mins)
        err = ("\nآخرین خطا: <code>%s</code>" % esc(short_error(m["last_error"]))) \
            if m.get("last_error") else ""
        text = ("🤖 <b>%s. %s</b>\nارائه‌دهنده: %s\nمدل: <code>%s</code>\n"
                "وضعیت: %s%s%s\nقابلیت‌ها: %s"
                % (fa_digits(m["priority"]), esc(model_display(m)),
                   esc(m.get("provider_name") or ""), esc(m["model_id"]),
                   "فعال ✅" if int(m.get("enabled") or 0) else "غیرفعال ⛔",
                   cool_text, err, caps))
        def cap_btn(k):
            on = int(m.get(CAP_COLUMNS[k]) or 0)
            return {"text": "%s %s" % ("✅" if on else "❌", CAP_LABELS[k]),
                    "callback_data": cb_model_cap(model_id, k, 0 if on else 1)}
        cap_row1 = [cap_btn(k) for k in ("tx", "im", "fi")]
        cap_row2 = [cap_btn(k) for k in ("vo", "se", "ig")]
        keyboard = [
            [{"text": "⛔ غیرفعال کن" if int(m.get("enabled") or 0)
              else "✅ فعال کن",
              "callback_data": cb_model_toggle(
                  model_id, 0 if int(m.get("enabled") or 0) else 1)},
             {"text": "⬆️ بالاتر", "callback_data": cb_model_up(model_id)},
             {"text": "⬇️ پایین‌تر", "callback_data": cb_model_down(model_id)}],
            cap_row1, cap_row2,
            [{"text": "🧪 تست قابلیت‌ها",
              "callback_data": cb_model_test(model_id)},
             {"text": "🎨 تست ساخت عکس",
              "callback_data": cb_model_ig_test(model_id)}],
            [{"text": "✏️ تغییر نام", "callback_data": cb_model_rename(model_id)},
             {"text": "🗑️ حذف", "callback_data": cb_model_del(model_id)}],
            self.back_row(cb_models(0)),
        ]
        self.show_screen(chat_id, text, keyboard, message_id)

    def move_model(self, model_id, direction):
        models = self.all_models()
        idx = next((i for i, m in enumerate(models)
                    if int(m["id"]) == int(model_id)), None)
        if idx is None:
            return
        j = idx + direction
        if j < 0 or j >= len(models):
            return
        a, b = models[idx], models[j]
        self.db.query("UPDATE chat_models SET priority=? WHERE id=?",
                      [int(b["priority"]), int(a["id"])])
        self.db.query("UPDATE chat_models SET priority=? WHERE id=?",
                      [int(a["priority"]), int(b["id"])])

    # ----- owner: providers -----
    def show_providers(self, chat_id, page, message_id=None):
        providers = self.db.query(
            "SELECT p.*, (SELECT COUNT(*) FROM chat_models m"
            " WHERE m.provider_id=p.id) AS model_count FROM chat_providers p"
            " ORDER BY p.id")
        page, total_pages, offset = paginate(len(providers), page, 10)
        keyboard = []
        for p in providers[offset:offset + 10]:
            state = "" if int(p.get("enabled") or 0) else " ⛔"
            keyboard.append([{
                "text": "🏢 %s (%s مدل)%s" % (str(p.get("name") or "")[:35],
                                              fa_digits(p.get("model_count") or 0),
                                              state),
                "callback_data": cb_provider(p["id"])}])
        keyboard += page_nav(page, total_pages, "providers:")
        keyboard.append([{"text": "➕ افزودن ارائه‌دهنده",
                          "callback_data": cb_provider_add()}])
        keyboard.append(self.back_row(cb_models(0)))
        self.show_screen(chat_id, "🏢 <b>ارائه‌دهنده‌ها</b>", keyboard, message_id)

    def show_provider(self, chat_id, provider_id, message_id=None):
        p = self.db.one(
            "SELECT p.*, (SELECT COUNT(*) FROM chat_models m"
            " WHERE m.provider_id=p.id) AS _count FROM chat_providers p"
            " WHERE p.id=?", [int(provider_id)])
        if not p:
            self.show_providers(chat_id, 0, message_id)
            return
        count = int(p.get("_count") or 0)
        text = ("🏢 <b>%s</b>\nآدرس: <code>%s</code>\nمدل‌ها: %s\nوضعیت: %s"
                % (esc(p.get("name") or ""), esc(p.get("base_url") or ""),
                   fa_digits(count),
                   "فعال ✅" if int(p.get("enabled") or 0) else "غیرفعال ⛔"))
        keyboard = [
            [{"text": "➕ افزودن مدل از فهرست",
              "callback_data": cb_provider_models(provider_id)},
             {"text": "✍️ افزودن مدل دستی",
              "callback_data": cb_provider_manual(provider_id)}],
            [{"text": "🔗 تغییر آدرس", "callback_data": cb_provider_base(provider_id)},
             {"text": "🔑 تعویض کلید", "callback_data": cb_provider_key(provider_id)}],
            [{"text": "⛔ غیرفعال کن" if int(p.get("enabled") or 0)
              else "✅ فعال کن",
              "callback_data": cb_provider_toggle(
                  provider_id, 0 if int(p.get("enabled") or 0) else 1)},
             {"text": "🗑️ حذف", "callback_data": cb_provider_del(provider_id)}],
            self.back_row(cb_providers(0)),
        ]
        self.show_screen(chat_id, text, keyboard, message_id)

    def start_provider_models(self, chat_id, user, provider_id, message_id=None):
        if self.sensitive_pending(user["telegram_id"]):
            self.tg.send(chat_id,
                         "🔑 اول کلید API را بفرست یا با «لغو» این مرحله را "
                         "تمام کن؛ بعد سراغ کار دیگری می‌رویم.")
            return
        p = self.db.one("SELECT * FROM chat_providers WHERE id=?",
                        [int(provider_id)])
        if not p:
            self.show_providers(chat_id, 0, message_id)
            return
        try:
            client = ProviderClient(
                p["base_url"],
                decrypt_secret(self.cfg.key_material, p["api_key_enc"]))
            ids = client.list_models()
        except Exception as e:
            ids = []
            self.tg.send(chat_id,
                         "⚠️ فهرست مدل‌ها گرفته نشد (%s). مدل را دستی وارد کن."
                         % esc(short_error(str(e))))
        if not ids:
            self.set_pending(user["telegram_id"],
                             "add_model_manual:%d" % int(provider_id))
            self.show_screen(
                chat_id,
                "✍️ <b>model_id</b> را بفرست (مثلاً <code>gpt-4o</code>):",
                [[{"text": "✖️ لغو", "callback_data": cb_cancel()}]],
                message_id)
            return
        self.set_pending(user["telegram_id"],
                         "provider_models:%d" % int(provider_id),
                         {"models": ids, "selected": [], "page": 0})
        self.show_provider_models(chat_id, user, provider_id, message_id)

    def show_provider_models(self, chat_id, user, provider_id, message_id=None):
        pending = self.get_pending(user["telegram_id"])
        if not pending or pending["kind"] != "provider_models:%d" % int(provider_id):
            self.show_provider(chat_id, provider_id, message_id)
            return
        data = pending["data"]
        ids = data.get("models") or []
        selected = set(data.get("selected") or [])
        page, total_pages, offset = paginate(len(ids), data.get("page") or 0, 10)
        keyboard = []
        for idx in range(offset, min(offset + 10, len(ids))):
            mark = "✅ " if idx in selected else "⬜ "
            keyboard.append([{"text": mark + str(ids[idx])[:50],
                              "callback_data": cb_pm_toggle(
                                  provider_id, idx,
                                  0 if idx in selected else 1)}])
        keyboard += page_nav(page, total_pages, "pm:p:%d:" % int(provider_id))
        keyboard.append([
            {"text": "✅ افزودن انتخاب‌شده‌ها (%s)" % fa_digits(len(selected)),
             "callback_data": cb_pm_ok(provider_id)},
            {"text": "✍️ مدل دستی", "callback_data": cb_provider_manual(provider_id)}])
        keyboard.append(self.back_row(cb_provider(provider_id)))
        self.show_screen(
            chat_id,
            "🤖 مدل‌هایی را که می‌خواهی انتخاب کن، بعد «افزودن» را بزن:",
            keyboard, message_id)

    # ----- owner: users -----
    def show_users(self, chat_id, page, message_id=None):
        users = self.db.query("SELECT * FROM chat_users ORDER BY is_owner DESC,"
                              " telegram_id")
        page, total_pages, offset = paginate(len(users), page, 10)
        keyboard = []
        for u in users[offset:offset + 10]:
            label = "👑 مالک" if int(u.get("is_owner") or 0) else "👤 کاربر"
            state = "" if int(u.get("enabled") or 0) else " ⛔"
            keyboard.append([{
                "text": "%s %s%s" % (label, fa_digits(u["telegram_id"]), state),
                "callback_data": cb_user(u["telegram_id"])}])
        keyboard += page_nav(page, total_pages, "users:")
        keyboard.append([{"text": "➕ افزودن کاربر با آیدی عددی",
                          "callback_data": cb_user_add()}])
        keyboard.append(self.back_row(cb_home()))
        self.show_screen(chat_id, "👥 <b>کاربرهای مجاز</b>", keyboard, message_id)

    def show_user(self, chat_id, telegram_id, message_id=None):
        u = self.get_user(telegram_id)
        if not u:
            self.show_users(chat_id, 0, message_id)
            return
        text = ("👤 <b>%s</b>%s\nوضعیت: %s\nحالت مدل: %s\n"
                "اجازه انتخاب دستی مدل: %s\n"
                "🧠 یادگیری پروفایل: %s\n\n"
                "<b>سقف‌های روزانه</b> (روز تهران)\n%s"
                % (fa_digits(u["telegram_id"]),
                   " (مالک 👑)" if int(u.get("is_owner") or 0) else "",
                   "فعال ✅" if int(u.get("enabled") or 0) else "غیرفعال ⛔",
                   "دستی" if u.get("mode") == "manual" else "اتوماتیک",
                   "دارد ✅" if int(u.get("allow_manual") or 0) else "ندارد ❌",
                   "روشن ✅" if learning_enabled(u) else "خاموش ⛔",
                   self.caps_lines(u)))
        keyboard = []
        if not int(u.get("is_owner") or 0):
            keyboard.append([
                {"text": "⛔ غیرفعال کن" if int(u.get("enabled") or 0)
                 else "✅ فعال کن",
                 "callback_data": cb_user_toggle(
                     telegram_id, 0 if int(u.get("enabled") or 0) else 1)},
                {"text": "🤖 انتخاب دستی: %s"
                 % ("روشن" if int(u.get("allow_manual") or 0) else "خاموش"),
                 "callback_data": cb_user_allow_manual(
                     telegram_id,
                     0 if int(u.get("allow_manual") or 0) else 1)}])
        keyboard.append([
            {"text": "📊 آمار کاربر",
             "callback_data": cb_user_stats(telegram_id)}])
        keyboard.append([
            {"text": "✉️ سقف پیام روزانه",
             "callback_data": cb_user_cap_msg(telegram_id)},
            {"text": "🔢 سقف توکن روزانه",
             "callback_data": cb_user_cap_token(telegram_id)}])
        if not int(u.get("is_owner") or 0):
            keyboard.append([{"text": "🗑️ حذف کاربر",
                              "callback_data": cb_user_del(telegram_id)}])
        keyboard.append(self.back_row(cb_users(0)))
        self.show_screen(chat_id, text, keyboard, message_id)

    def confirm_screen(self, chat_id, text, yes_cb, back_cb, message_id=None,
                       yes_label="✅ بله، حذف کن"):
        keyboard = [[{"text": yes_label, "callback_data": yes_cb},
                     {"text": "✖️ نه", "callback_data": back_cb}]]
        self.show_screen(chat_id, text, keyboard, message_id)

    def ask_text(self, chat_id, user, kind, prompt, data=None):
        existing = self.sensitive_pending(user["telegram_id"])
        if existing and existing["kind"] != kind:
            # Never replace a pending API-key prompt: the next text the
            # user sends must not be captured by a different flow.
            self.tg.send(chat_id,
                         "🔑 اول کلید API را بفرست یا با «لغو» این مرحله را "
                         "تمام کن؛ بعد سراغ کار دیگری می‌رویم.")
            return False
        self.set_pending(user["telegram_id"], kind, data)
        self.tg.send_screen(chat_id, prompt,
                            [[{"text": "✖️ لغو", "callback_data": cb_cancel()}]])
        return True


    # ----- chat engine -----
    def save_request(self, user, conversation_id, payload, status="pending"):
        now = int(time.time())
        row = self.db.one(
            "INSERT INTO chat_requests (user_id, conversation_id, payload,"
            " status, created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?)"
            " RETURNING id",
            [int(user["telegram_id"]), int(conversation_id or 0),
             json.dumps(payload), status, now, now])
        return int(row["id"])

    def update_request(self, request_id, payload=None, status=None):
        if payload is not None:
            self.db.query("UPDATE chat_requests SET payload=?, updated_at=?"
                          " WHERE id=?",
                          [json.dumps(payload), int(time.time()), int(request_id)])
        if status is not None:
            self.db.query("UPDATE chat_requests SET status=?, updated_at=?"
                          " WHERE id=?",
                          [status, int(time.time()), int(request_id)])

    def user_lock(self, user_id):
        with self._locks_guard:
            return self._user_locks.setdefault(int(user_id), threading.Lock())

    def run_job(self, fn, *args):
        def target():
            with self._job_sem:
                try:
                    fn(*args)
                except Exception as e:
                    print("chatbot job error: %s" % short_error(str(e)))
                    traceback.print_exc()
                    # Never fail silently in a background job either.
                    try:
                        chat_id = args[1] if len(args) > 1 else None
                        if isinstance(chat_id, int):
                            self.tg.send(
                                chat_id,
                                "⚠️ یک خطای داخلی پیش آمد و درخواستت انجام "
                                "نشد. دوباره تلاش کن؛ اگر تکرار شد به مالک "
                                "ربات خبر بده.")
                    except Exception:
                        pass
        threading.Thread(target=target, daemon=True).start()

    def _profile_system_message(self, user):
        """Compact learned-profile system message for this user only,
        or None when learning is off / nothing learned yet."""
        if not user or not learning_enabled(user):
            return None
        try:
            items = self.profile_items(user["telegram_id"])
        except Exception as e:
            print("chatbot profile read failed: %s" % short_error(str(e)))
            return None
        if not items:
            return None
        header = ("پروفایل یادگرفته‌شده کاربر (برای تنظیم لحن و سطح پاسخ؛ "
                  "بی‌دلیل به آن اشاره نکن):")
        lines, size = [header], len(header)
        for row in items:
            label = PROFILE_CATEGORIES.get(row.get("category"), "سایر")
            line = "- %s: %s" % (label, str(row.get("item") or "")[:120])
            if size + len(line) + 1 > 1200:
                break
            lines.append(line)
            size += len(line) + 1
        if len(lines) == 1:
            return None
        return {"role": "system", "content": "\n".join(lines)}

    def build_context(self, conv, user=None, exclude_ids=None):
        rows = self.db.query(
            "SELECT * FROM chat_messages WHERE conversation_id=? AND id>?"
            " ORDER BY id DESC LIMIT 60",
            [int(conv["id"]), int(conv.get("summary_upto_id") or 0)])
        rows = list(reversed(rows))
        if exclude_ids:
            if isinstance(exclude_ids, (int, str)):
                exclude_ids = [exclude_ids]
            excluded = {int(x) for x in exclude_ids if x}
            rows = [r for r in rows if int(r["id"]) not in excluded]
        rows = rows[-30:]
        total, kept = 0, []
        for row in reversed(rows):
            total += len(row.get("content") or "")
            if total > 30000 and kept:
                break
            kept.append(row)
        messages = [{"role": "system", "content": SYSTEM_PROMPT}]
        profile_msg = self._profile_system_message(user)
        if profile_msg:
            messages.append(profile_msg)
        if conv.get("summary"):
            messages.append({"role": "system",
                             "content": "خلاصه گفت‌وگوی قبلی:\n" + conv["summary"]})
        for row in reversed(kept):
            role = row.get("role") if row.get("role") in ("user", "assistant") \
                else "user"
            content = row.get("content") or ""
            if row.get("media_kind"):
                content = "[%s] %s" % (MEDIA_LABEL.get(row["media_kind"], "رسانه"),
                                       content)
            messages.append({"role": role, "content": content})
        return messages

    def maybe_summarize(self, conv, candidates):
        rows = self.db.query(
            "SELECT * FROM chat_messages WHERE conversation_id=? AND id>?"
            " ORDER BY id LIMIT ?",
            [int(conv["id"]), int(conv.get("summary_upto_id") or 0),
             SUMMARY_FETCH_LIMIT])
        total_chars = sum(len(r.get("content") or "") for r in rows)
        if not summary_needed(len(rows), total_chars) or len(rows) <= 20:
            return conv
        # Bounded batch: only messages actually included in the transcript
        # may be marked summarized; the rest wait for the next round.
        included, lines, size = [], [], 0
        for r in rows[:-20]:
            line = "%s: %s" % ("کاربر" if r.get("role") == "user" else "دستیار",
                               (r.get("content") or "")[:2000])
            if included and size + len(line) > SUMMARY_TRANSCRIPT_CHARS:
                break
            included.append(r)
            lines.append(line)
            size += len(line)
        if not included:
            return conv
        older = included
        transcript = "\n".join(lines)
        prompt = ("گفت‌وگوی زیر را به فارسی خلاصه کن؛ نکته‌های مهم، تصمیم‌ها و "
                  "ترجیح‌های کاربر را نگه دار و کوتاه بنویس:\n\n" + transcript)
        if conv.get("summary"):
            prompt = "خلاصه قبلی:\n%s\n\n%s" % (conv["summary"], prompt)
        for model in candidates[:2]:
            try:
                client = self.provider_client(model)
                content, _, ok, _usage = client.chat_nonstream(
                    {"model": model["model_id"],
                     "messages": [{"role": "user", "content": prompt}],
                     "max_tokens": 800}, timeout=90)
                if ok and content.strip():
                    upto = int(older[-1]["id"])
                    self.db.query(
                        "UPDATE chat_conversations SET summary=?,"
                        " summary_upto_id=? WHERE id=?",
                        [content.strip()[:8000], upto, int(conv["id"])])
                    conv = dict(conv)
                    conv["summary"] = content.strip()[:8000]
                    conv["summary_upto_id"] = upto
                    return conv
            except Exception:
                continue
        return conv  # summary failure: context builder caps to last 30

    def media_content_part(self, payload):
        """Download media and build the OpenAI content part (+extra text)."""
        kind = payload.get("media_kind")
        data = self.tg.download_file(payload["file_id"])
        mime = payload.get("mime") or ""
        name = payload.get("file_name") or ""
        if kind == "photo":
            b64 = base64.b64encode(data).decode("ascii")
            return {"type": "image_url",
                    "image_url": {"url": "data:%s;base64,%s"
                                  % (mime or "image/jpeg", b64)}}, ""
        if kind in ("voice", "audio"):
            fmt = audio_format(mime, name)
            return {"type": "input_audio",
                    "input_audio": {"data": base64.b64encode(data).decode("ascii"),
                                    "format": fmt}}, ""
        # document
        ext = os.path.splitext(name.lower())[1]
        text = ""
        if ext == ".pdf" or mime == "application/pdf":
            text = pdf_extract_text(data)
        elif ext in TEXT_EXTS or mime.startswith("text/") or \
                mime in ("application/json", "application/xml"):
            text = data.decode("utf-8", "replace")[:MAX_FILE_TEXT_CHARS]
        if text.strip():
            return None, "\n\n--- متن فایل %s ---\n%s" % (name or "فایل", text)
        b64 = base64.b64encode(data).decode("ascii")
        return {"type": "file",
                "file": {"filename": name or "file",
                         "file_data": "data:%s;base64,%s"
                         % (mime or "application/octet-stream", b64)}}, ""

    def attempt_model(self, model, messages):
        """One model, with variant retries.
        Returns (content, tokens, tokens_in, tokens_out, estimated)."""
        client = self.provider_client(model)
        base = {"model": model["model_id"], "messages": messages}
        use_search = bool(int(model.get("cap_search") or 0))
        use_stream_options = True
        stream = True
        for _ in range(4):
            payload = dict(base)
            if use_search:
                payload["web_search_options"] = {}
            try:
                if stream:
                    if use_stream_options:
                        payload["stream_options"] = {"include_usage": True}
                    content, _tokens, usage = client.chat_stream(payload)
                else:
                    content, _tokens, ok, usage = \
                        client.chat_nonstream(payload)
                    if not ok or not content.strip():
                        raise ModelError("empty response")
                total, tin, tout, est = usage_split(
                    usage, messages_chars(messages), content)
                return content, total, tin, tout, est
            except ModelError as e:
                msg = str(e).lower()
                if use_search and e.status in (400, 422) and \
                        ("web_search" in msg or "search" in msg):
                    use_search = False
                    self.db.query("UPDATE chat_models SET cap_search=0"
                                  " WHERE id=?", [int(model["id"])])
                    continue
                if stream and use_stream_options and e.status in (400, 422) \
                        and ("stream_options" in msg or "include_usage" in msg):
                    use_stream_options = False
                    continue
                if stream and not e.got_tokens and e.status in (400, 404, 422):
                    # Stream unsupported or immediate pre-token error:
                    # retry the same model once, non-streaming.
                    stream = False
                    continue
                raise
        raise ModelError("variant retries exhausted")

    def mark_model_failure(self, model, error):
        kind, cooldown, reason = classify_error(
            getattr(error, "status", None), str(error),
            getattr(error, "retry_after", None))
        try:
            self.db.query(
                "UPDATE chat_models SET cooldown_until=?, last_error=?"
                " WHERE id=?",
                [int(time.time()) + cooldown,
                 short_error("%s: %s" % (kind, error)), int(model["id"])])
        except Exception as e:
            print("chatbot mark failure write failed: %s" % short_error(str(e)))
        return kind, reason

    def mark_model_success(self, model, latency_ms):
        old = int(model.get("avg_latency_ms") or 0)
        avg = int(old * 0.7 + latency_ms * 0.3) if old else int(latency_ms)
        try:
            self.db.query(
                "UPDATE chat_models SET avg_latency_ms=?, last_error='',"
                " cooldown_until=0 WHERE id=?", [avg, int(model["id"])])
        except Exception as e:
            print("chatbot mark success write failed: %s" % short_error(str(e)))

    def notify_owner_failure(self, user, failures):
        if int(user["telegram_id"]) == self.cfg.owner_id:
            return
        lines = "\n".join("• %s — %s" % (esc(name), esc(reason))
                          for name, reason in failures)
        try:
            self.tg.send(self.cfg.owner_id,
                         "⚠️ همه مدل‌ها برای کاربر %s خراب شدند:\n%s"
                         % (fa_digits(user["telegram_id"]), lines))
        except Exception:
            pass

    # ----- profile learning -----
    def _try_acquire_learning(self, user_id):
        lock = getattr(self, "_learning_lock", None)
        if lock is None:
            lock = self._learning_lock = threading.Lock()
            self._learning_inflight = set()
        with lock:
            if int(user_id) in self._learning_inflight:
                return False
            self._learning_inflight.add(int(user_id))
            return True

    def _release_learning(self, user_id):
        lock = getattr(self, "_learning_lock", None)
        if lock is None:
            return
        with lock:
            self._learning_inflight.discard(int(user_id))

    def maybe_trigger_learning(self, user, preferred_model=None):
        """Count one answered user text message; every 8th submits a
        background learning run (never blocks answer delivery)."""
        if not learning_enabled(user):
            return
        uid = int(user["telegram_id"])
        try:
            row = self.db.one(
                "INSERT INTO chat_profile_state (user_id, msgs_since)"
                " VALUES (?, 1) ON CONFLICT(user_id) DO UPDATE SET"
                " msgs_since=msgs_since+1 RETURNING msgs_since", [uid])
        except Exception as e:
            print("chatbot learning counter failed: %s"
                  % short_error(str(e)))
            return
        if row and learning_due(row.get("msgs_since")):
            self._bg_pool.submit(self.learn_profile, dict(user),
                                 preferred_model)

    def _learning_failed(self, uid, manual=False, chat_id=None):
        try:
            self.db.query(
                "INSERT INTO chat_profile_state (user_id, msgs_since)"
                " VALUES (?, 4) ON CONFLICT(user_id) DO UPDATE SET"
                " msgs_since=4", [int(uid)])
        except Exception:
            pass
        if manual and chat_id is not None:
            try:
                self.tg.send(
                    chat_id,
                    "⚠️ یادگیری پروفایل این بار انجام نشد؛ نکته‌های قبلی "
                    "سر جایشان ماندند و بعداً دوباره تلاش می‌کنم.",
                    [[{"text": "🧠 پروفایل من",
                       "callback_data": cb_profile()}]])
            except Exception:
                pass
        return False

    def learn_profile(self, user, preferred_model=None, manual=False,
                      chat_id=None):
        """One learning run: latest user text messages -> durable profile
        items (replacing the old set). Failures keep the old items and
        retry sooner (msgs_since=4); no user-facing error unless manual."""
        uid = int(user["telegram_id"])
        if not manual and not learning_enabled(user):
            return False
        if not self._try_acquire_learning(uid):
            if manual and chat_id is not None:
                try:
                    self.tg.send(chat_id,
                                 "🧠 یادگیری پروفایل در حال انجام است…")
                except Exception:
                    pass
            return False
        try:
            state = self.db.one(
                "SELECT * FROM chat_profile_state WHERE user_id=?",
                [uid]) or {}
            last_msg_id = int(state.get("last_msg_id") or 0)
            rows = self.db.query(
                "SELECT * FROM chat_messages WHERE user_id=? AND role='user'"
                " AND (media_kind='' OR media_kind IS NULL) AND id>?"
                " ORDER BY id DESC LIMIT 16", [uid, last_msg_id])
            if not rows and manual:
                rows = self.db.query(
                    "SELECT * FROM chat_messages WHERE user_id=?"
                    " AND role='user'"
                    " AND (media_kind='' OR media_kind IS NULL)"
                    " ORDER BY id DESC LIMIT 16", [uid])
            if not rows:
                if manual:
                    if chat_id is not None:
                        try:
                            self.tg.send(
                                chat_id,
                                "🧠 پیام متنی تازه‌ای برای یادگیری نیست؛ "
                                "چند پیام بفرست و دوباره تلاش کن.")
                        except Exception:
                            pass
                    return False
                # Nothing new to learn from; do not retrigger every time.
                self.db.query(
                    "INSERT INTO chat_profile_state (user_id, msgs_since)"
                    " VALUES (?, 0) ON CONFLICT(user_id) DO UPDATE SET"
                    " msgs_since=0", [uid])
                return False
            rows = list(reversed(rows))
            existing = self.profile_items(uid)
            model = preferred_model
            if not model:
                candidates, _ = candidate_order(
                    self.all_models(), user, capability="cap_text")
                model = candidates[0] if candidates else None
            if not model:
                return self._learning_failed(uid, manual, chat_id)
            existing_text = "\n".join(
                "- [%s] %s" % (row.get("category"), row.get("item"))
                for row in existing) or "(خالی)"
            transcript = "\n".join(
                "کاربر: %s" % str(row.get("content") or "")[:1000]
                for row in rows)
            categories = ", ".join(PROFILE_CATEGORIES)
            prompt = (
                "از پیام‌های زیر فقط ترجیح‌های ماندگار کاربر را استخراج کن "
                "و با نکته‌های قبلی ادغام کن (نکته معتبر قبلی را نگه دار، "
                "نکته نقض‌شده را حذف یا اصلاح کن).\n"
                "فقط و فقط یک آرایه JSON برگردان، بدون هیچ متن اضافه: "
                '[{"category":"...","item":"..."}]\n'
                "دسته‌ها فقط این‌ها باشند: %s\n"
                "حداکثر %s نکته؛ هر نکته فارسی و حداکثر %s نویسه.\n"
                "فقط این‌ها: زبان و لحن، سطح جزئیات، موضوع‌ها و پروژه‌های "
                "همیشگی، سطح دانش، نحوه خطاب، قالب پاسخ.\n"
                "هرگز نکته حساس ذخیره نکن: سلامت، مذهب، سیاست، نشانی یا "
                "موقعیت دقیق، رمز و کلید، امور مالی، مدارک هویتی. "
                "واقعیت‌های یک‌باره و موقت را هم ذخیره نکن.\n\n"
                "نکته‌های قبلی:\n%s\n\nپیام‌های تازه کاربر:\n%s"
                % (categories, PROFILE_MAX_ITEMS, PROFILE_ITEM_MAX_CHARS,
                   existing_text, transcript))
            messages = [{"role": "user", "content": prompt}]
            client = self.provider_client(model)
            content, _tokens, ok, usage = client.chat_nonstream(
                {"model": model["model_id"], "messages": messages,
                 "max_tokens": 600}, timeout=90)
            _total, tin, tout, est = usage_split(
                usage, messages_chars(messages), content)
            self.record_usage(uid, model_display(model), tin, tout, est,
                              count_message=False)
            if not ok or not (content or "").strip():
                return self._learning_failed(uid, manual, chat_id)
            items = parse_profile_items(content)
            if items is None or (not items and existing):
                # Unparseable, or an empty set that would wipe a real
                # profile: keep the old items and retry sooner.
                return self._learning_failed(uid, manual, chat_id)
            now = int(time.time())
            self.db.query("DELETE FROM chat_profile_items WHERE user_id=?",
                          [uid])
            for entry in items:
                self.db.query(
                    "INSERT OR IGNORE INTO chat_profile_items"
                    " (user_id, category, item, created_at, updated_at)"
                    " VALUES (?, ?, ?, ?, ?)",
                    [uid, entry["category"], entry["item"], now, now])
            self.db.query(
                "INSERT INTO chat_profile_state"
                " (user_id, msgs_since, last_learned_at, last_msg_id)"
                " VALUES (?, 0, ?, ?) ON CONFLICT(user_id) DO UPDATE SET"
                " msgs_since=0, last_learned_at=excluded.last_learned_at,"
                " last_msg_id=excluded.last_msg_id",
                [uid, now, max(int(r["id"]) for r in rows)])
            if manual and chat_id is not None:
                try:
                    self.tg.send(
                        chat_id,
                        "🧠 یادگیری انجام شد؛ %s نکته در پروفایلت هست."
                        % fa_digits(len(items)),
                        [[{"text": "🧠 پروفایل من",
                           "callback_data": cb_profile()}]])
                except Exception:
                    pass
            return True
        except Exception as e:
            print("chatbot learn_profile failed: %s" % short_error(str(e)))
            return self._learning_failed(uid, manual, chat_id)
        finally:
            self._release_learning(uid)

    def run_chat(self, user, chat_id, payload, request_id=None):
        with self.user_lock(user["telegram_id"]):
            self._run_chat_locked(user, chat_id, payload, request_id)

    def deliver_answer(self, chat_id, answer, request_id=None):
        """Send a generated answer. Rich first (length checked on the
        escaped rich HTML), classic chunks escaped before chunking.
        Raises only if classic delivery also fails."""
        content = answer.get("content") or ""
        est_mark = " (تخمینی)" if (answer.get("est")
                                   or answer.get("tokens_est")) else ""
        footer = "\n\n🤖 %s | ⏱ %s ثانیه | 🔢 %s توکن%s" % (
            answer.get("model_name") or "مدل",
            fa_digits(max(1, int(answer.get("latency_ms") or 0) // 1000)),
            fa_digits(answer.get("tokens") or 0), est_mark)
        keyboard = answer_keyboard(content, request_id)
        rich = markdown_to_rich(content) + \
            "<footer>%s</footer>" % esc(footer.strip())
        if len(rich) <= RICH_MAX_LEN:
            try:
                self.tg.send_rich(chat_id, rich, keyboard)
                return
            except Exception:
                pass
        chunks = chunk_escaped(content + footer)
        for i, chunk in enumerate(chunks):
            self.tg.send(chat_id, chunk,
                         keyboard if i == len(chunks) - 1 else None)

    def _finish_delivery(self, user, chat_id, payload, request_id):
        """Deliver payload['answer']; done only after delivery succeeds.
        Delivery failure -> failed + retry that redelivers, never
        regenerates."""
        try:
            self.deliver_answer(chat_id, payload["answer"], request_id)
        except Exception as e:
            print("chatbot answer delivery failed: %s" % short_error(str(e)))
            try:
                self.update_request(request_id, payload, "failed")
            except Exception:
                pass
            try:
                self.tg.send(
                    chat_id,
                    "⚠️ پاسخ آماده شد ولی ارسالش خراب شد؛ با «تلاش دوباره» "
                    "همان پاسخ را دوباره می‌فرستم.",
                    [[{"text": "🔁 تلاش دوباره",
                       "callback_data": cb_retry(request_id)}]])
            except Exception:
                pass
            return False
        try:
            self.update_request(request_id, payload, "done")
        except Exception:
            pass
        return True

    def _run_chat_locked(self, user, chat_id, payload, request_id=None):
        conv = None
        if payload.get("conversation_id"):
            conv = self.db.one(
                "SELECT * FROM chat_conversations WHERE id=? AND user_id=?",
                [int(payload["conversation_id"]), int(user["telegram_id"])])
        if not conv:
            conv = self.active_conversation(user)
        payload["conversation_id"] = int(conv["id"])
        # A stored answer means generation already happened; a retry only
        # redelivers it (no caps check, no regeneration).
        if payload.get("answer") and request_id is not None:
            self._finish_delivery(user, chat_id, payload, request_id)
            return
        action = payload.get("action")  # None | "regen" | "continue"
        if request_id is None:
            request_id = self.save_request(user, conv["id"], payload,
                                           status="processing")
        # Daily caps gate every generation (chat/retry/regen/continue/
        # other-model), before summarization or any model call.
        if not self.check_caps(user, chat_id, request_id, payload):
            return
        media_kind = payload.get("media_kind") or ""
        capability = "cap_text" if action == "continue" else (
            media_capability(media_kind, payload.get("file_name"),
                             payload.get("mime")) or "cap_text")
        models = self.all_models()
        candidates, earliest = candidate_order(
            models, user, capability=capability,
            forced_id=payload.get("forced_model_id"))
        if not candidates:
            self.update_request(request_id, payload, "failed")
            if earliest:
                wait_min = max(1, (earliest - int(time.time()) + 59) // 60)
                text = ("⏸️ همه مدل‌ها در استراحت‌اند؛ حدود %s دقیقه دیگر "
                        "دوباره تلاش کن." % fa_digits(wait_min))
            elif capability == "cap_text":
                text = ("❌ هیچ مدل فعالِ متن‌پشتیبانی اضافه نشده است؛ "
                        "مالک ربات باید یک مدل متنی فعال کند.")
            else:
                text = ("❌ هیچ مدل فعالی %s را پشتیبانی نمی‌کند."
                        % MEDIA_LABEL.get(media_kind, "این رسانه"))
            self.tg.send(chat_id, text,
                         [[{"text": "🔁 تلاش دوباره",
                            "callback_data": cb_retry(request_id)}],
                          self.back_row(cb_home())])
            return

        # Save the user message once (retries/regen reuse it; a continue
        # instruction is never saved as a user message).
        text_prompt = (payload.get("text") or "").strip() or \
            MEDIA_DEFAULT_PROMPT.get(media_kind, "")
        saved_id = payload.get("saved_user_msg_id")
        if not saved_id and action != "continue":
            now = int(time.time())
            saved_id = int(self.db.one(
                "INSERT INTO chat_messages (conversation_id, user_id, role,"
                " content, media_kind, media_file_id, media_name, created_at)"
                " VALUES (?, ?, 'user', ?, ?, ?, ?, ?) RETURNING id",
                [int(conv["id"]), int(user["telegram_id"]), text_prompt,
                 media_kind, payload.get("file_id") or "",
                 payload.get("file_name") or "", now])["id"])
            payload["saved_user_msg_id"] = saved_id
            count = int((self.db.one(
                "SELECT COUNT(*) AS c FROM chat_messages"
                " WHERE conversation_id=?", [int(conv["id"])]) or {}).get("c") or 0)
            title = conv.get("title") or ""
            if count <= 1 or title in ("", "گفت‌وگوی جدید"):
                title = (text_prompt or MEDIA_LABEL.get(media_kind, "گفت‌وگو"))[:40]
            self.db.query("UPDATE chat_conversations SET title=?, updated_at=?"
                          " WHERE id=?", [title, now, int(conv["id"])])
            conv["title"] = title
        self.update_request(request_id, payload, "processing")

        if action not in ("regen", "continue"):
            conv = self.maybe_summarize(conv, candidates)
        exclude_ids = [saved_id] if saved_id else []
        if action == "regen" and payload.get("answer_msg_id"):
            # Regenerate from the original prompt, old answer hidden.
            exclude_ids.append(payload["answer_msg_id"])
        messages = self.build_context(conv, user=user,
                                      exclude_ids=exclude_ids)
        if action == "continue":
            # Previous answer stays in context; only the continuation
            # instruction is appended (not saved as a user message).
            messages.append({"role": "user", "content": CONTINUE_PROMPT})
        elif media_kind:
            try:
                part, extra = self.media_content_part(payload)
            except Exception as e:
                self.update_request(request_id, payload, "failed")
                self.tg.send(chat_id,
                             "❌ فایل گرفته نشد (%s). اگر بزرگ‌تر از ۲۰ مگابایت "
                             "است، کوچک‌ترش کن." % esc(short_error(str(e))),
                             [[{"text": "🔁 تلاش دوباره",
                                "callback_data": cb_retry(request_id)}]])
                return
            content = [{"type": "text", "text": text_prompt + extra}]
            if part:
                content.append(part)
            messages.append({"role": "user", "content": content})
        else:
            messages.append({"role": "user", "content": text_prompt})

        status = StatusMessage(self.tg, chat_id, candidates[0])
        failures = []
        answer = None
        try:
            for idx, model in enumerate(candidates):
                status.set_model(model)
                started = time.time()
                try:
                    content, tokens, tin, tout, est = \
                        self.attempt_model(model, messages)
                    latency_ms = int((time.time() - started) * 1000)
                    self.mark_model_success(model, latency_ms)
                    answer = (model, content, tokens, tin, tout, est,
                              latency_ms)
                    break
                except Exception as e:
                    # Generic errors (decrypt/config/...) get the same
                    # cooldown + last_error + switch notice as ModelError.
                    error = e if isinstance(e, ModelError) else ModelError(str(e))
                    kind, reason = self.mark_model_failure(model, error)
                    failures.append((model_display(model), reason))
                    if idx + 1 < len(candidates):
                        nxt = candidates[idx + 1]
                        try:
                            self.tg.send(
                                chat_id,
                                "⚠️ مدل «%s» کار نکرد (%s)؛ ادامه چت به مدل "
                                "«%s» منتقل شد."
                                % (esc(model_display(model)), esc(reason),
                                   esc(model_display(nxt))))
                        except Exception:
                            pass
        finally:
            status.delete()

        if not answer:
            self.update_request(request_id, payload, "failed")
            self.tg.send(
                chat_id,
                "❌ همه مدل‌ها خراب شدند. پیامت ذخیره شده؛ کمی بعد دوباره "
                "تلاش کن.",
                [[{"text": "🔁 تلاش دوباره",
                   "callback_data": cb_retry(request_id)}],
                 self.back_row(cb_home())])
            self.notify_owner_failure(user, failures)
            return

        model, content, tokens, tin, tout, est, latency_ms = answer
        tokens = int(tokens or 0)
        # For continue, payload answer holds only the continuation (copy
        # button copies that); the stored row gets the full appended text.
        payload["answer"] = {"content": content,
                             "model_name": model_display(model),
                             "tokens": tokens,
                             "tokens_in": int(tin or 0),
                             "tokens_out": int(tout or 0),
                             "tokens_est": tokens if est else 0,
                             "est": bool(est),
                             "latency_ms": int(latency_ms)}
        now = int(time.time())
        try:
            answer_msg_id = payload.get("answer_msg_id")
            updated = None
            if action == "regen" and answer_msg_id:
                updated = self.db.one(
                    "UPDATE chat_messages SET content=?, model_name=?,"
                    " tokens=?, tokens_in=?, tokens_out=?, tokens_est=?"
                    " WHERE id=? AND user_id=? RETURNING id",
                    [content, model_display(model), tokens, int(tin or 0),
                     int(tout or 0), tokens if est else 0,
                     int(answer_msg_id), int(user["telegram_id"])])
            elif action == "continue" and answer_msg_id:
                updated = self.db.one(
                    "UPDATE chat_messages"
                    " SET content=content || char(10) || ?, model_name=?,"
                    " tokens=tokens+?, tokens_in=tokens_in+?,"
                    " tokens_out=tokens_out+?, tokens_est=tokens_est+?"
                    " WHERE id=? AND user_id=? RETURNING id",
                    [content, model_display(model), tokens, int(tin or 0),
                     int(tout or 0), tokens if est else 0,
                     int(answer_msg_id), int(user["telegram_id"])])
            if not updated:
                row = self.db.one(
                    "INSERT INTO chat_messages (conversation_id, user_id,"
                    " role, content, model_name, tokens, tokens_in,"
                    " tokens_out, tokens_est, created_at)"
                    " VALUES (?, ?, 'assistant', ?, ?, ?, ?, ?, ?, ?)"
                    " RETURNING id",
                    [int(conv["id"]), int(user["telegram_id"]), content,
                     model_display(model), tokens, int(tin or 0),
                     int(tout or 0), tokens if est else 0, now])
                if row:
                    payload["answer_msg_id"] = int(row["id"])
            self.db.query(
                "UPDATE chat_conversations SET updated_at=? WHERE id=?",
                [now, int(conv["id"])])
            # Persist the answer before delivery so a retry redelivers it.
            self.update_request(request_id, payload, "processing")
        except Exception as e:
            print("chatbot answer persist failed: %s" % short_error(str(e)))
        # Successful generation counts 1 message + its tokens, even if
        # delivery then fails (redelivery does not recount).
        self.record_usage(user["telegram_id"], model_display(model),
                          tin, tout, est, count_message=True)
        self._finish_delivery(user, chat_id, payload, request_id)
        if action not in ("regen", "continue") and not media_kind:
            self.maybe_trigger_learning(user, preferred_model=model)

    def run_image_gen(self, user, chat_id, prompt, request_id=None):
        with self.user_lock(user["telegram_id"]):
            payload = {"kind": "image_gen", "prompt": prompt}
            if request_id is None:
                request_id = self.save_request(user, 0, payload,
                                               status="processing")
            if not self.check_caps(user, chat_id, request_id, payload):
                return
            candidates, earliest = candidate_order(
                self.all_models(), user, capability="cap_image_gen")
            if not candidates:
                self.update_request(request_id, payload, "failed")
                text = ("⏸️ مدل‌های ساخت عکس در استراحت‌اند؛ کمی بعد تلاش کن."
                        if earliest else
                        "❌ هیچ مدل فعالی ساخت عکس را پشتیبانی نمی‌کند.")
                self.tg.send(chat_id, text,
                             [[{"text": "🔁 تلاش دوباره",
                                "callback_data": cb_retry(request_id)}]])
                return
            status = StatusMessage(self.tg, chat_id, candidates[0],
                                   verb="در حال ساخت عکس")
            failures = []
            try:
                for idx, model in enumerate(candidates):
                    status.set_model(model)
                    started = time.time()
                    try:
                        client = self.provider_client(model)
                        kind, data = client.generate_image(
                            model["model_id"], prompt)
                    except Exception as e:
                        error = e if isinstance(e, ModelError) \
                            else ModelError(str(e))
                        kind_err, reason = self.mark_model_failure(model, error)
                        failures.append((model_display(model), reason))
                        if idx + 1 < len(candidates):
                            try:
                                self.tg.send(
                                    chat_id,
                                    "⚠️ مدل «%s» عکس نساخت (%s)؛ ادامه با مدل "
                                    "«%s»." % (esc(model_display(model)),
                                               esc(reason),
                                               esc(model_display(
                                                   candidates[idx + 1]))))
                            except Exception:
                                pass
                        continue
                    # Generation succeeded: delivery failure must not
                    # regenerate on the next model. Counts 1 message,
                    # 0 tokens toward the daily caps.
                    self.record_usage(user["telegram_id"],
                                      model_display(model), 0, 0, False,
                                      count_message=True)
                    self.mark_model_success(
                        model, int((time.time() - started) * 1000))
                    status.delete()
                    caption = "🎨 %s" % model_display(model)
                    try:
                        if kind == "b64":
                            self.tg.send_photo_bytes(
                                chat_id, base64.b64decode(data), caption)
                        else:
                            self.tg.send_photo_url(chat_id, data, caption)
                    except Exception as e:
                        print("chatbot image delivery failed: %s"
                              % short_error(str(e)))
                        try:
                            self.update_request(request_id, payload, "failed")
                        except Exception:
                            pass
                        try:
                            self.tg.send(
                                chat_id,
                                "⚠️ عکس ساخته شد ولی ارسالش خراب شد؛ دوباره "
                                "تلاش کن.",
                                [[{"text": "🔁 تلاش دوباره",
                                   "callback_data": cb_retry(request_id)}]])
                        except Exception:
                            pass
                        return
                    try:
                        self.update_request(request_id, payload, "done")
                    except Exception:
                        pass
                    return
            finally:
                status.delete()
            self.update_request(request_id, payload, "failed")
            self.tg.send(chat_id, "❌ ساخت عکس با همه مدل‌ها خراب شد.",
                         [[{"text": "🔁 تلاش دوباره",
                            "callback_data": cb_retry(request_id)}]])
            self.notify_owner_failure(user, failures)

    def _try_acquire_cap_test(self, model_id):
        lock = getattr(self, "_cap_test_lock", None)
        if lock is None:
            lock = self._cap_test_lock = threading.Lock()
            self._cap_test_inflight = set()
        with lock:
            if int(model_id) in self._cap_test_inflight:
                return False
            self._cap_test_inflight.add(int(model_id))
            return True

    def _release_cap_test(self, model_id):
        lock = getattr(self, "_cap_test_lock", None)
        if lock is None:
            return
        with lock:
            self._cap_test_inflight.discard(int(model_id))

    def run_capability_test(self, chat_id, model_id, image_gen_only=False,
                            _acquired=False):
        if not _acquired and not self._try_acquire_cap_test(model_id):
            return  # double-tap: a test for this model is already running
        try:
            self._run_capability_test(chat_id, model_id, image_gen_only)
        finally:
            self._release_cap_test(model_id)

    def _run_capability_test(self, chat_id, model_id, image_gen_only=False):
        model = self.get_model(model_id)
        if not model:
            self.tg.send(chat_id, "❌ مدل پیدا نشد؛ تست انجام نشد.")
            return
        try:
            client = self.provider_client(model)
        except Exception as e:
            self.tg.send(chat_id,
                         "❌ تست شروع نشد (%s). کلید ارائه‌دهنده را بررسی کن."
                         % esc(short_error(str(e))))
            return
        results = []  # (label, "yes"|"no"|"unknown", detail)

        def record(cap_key, outcome, detail=""):
            if outcome == "yes":
                self.db.query(
                    "UPDATE chat_models SET %s=1, cooldown_until=0,"
                    " last_error='' WHERE id=?" % CAP_COLUMNS[cap_key],
                    [int(model_id)])
            elif outcome == "no":
                self.db.query("UPDATE chat_models SET %s=0 WHERE id=?"
                              % CAP_COLUMNS[cap_key], [int(model_id)])
            # unknown (transient): keep previous cap value
            results.append((CAP_LABELS[cap_key], outcome, detail))

        def check(cap_key, messages, stream=False):
            payload = {"model": model["model_id"], "messages": messages,
                       "max_tokens": CAP_TEST_MAX_TOKENS}
            try:
                if stream:
                    try:
                        content, _, _usage = client.chat_stream(
                            payload, progress_deadline=CAP_TEST_PROGRESS,
                            overall_cap=CAP_TEST_OVERALL)
                    except ModelError as e:
                        if e.status in (400, 404, 422) and not e.got_tokens:
                            # Stream rejected: retry same probe non-streaming.
                            content, _, _, _usage = client.chat_nonstream(
                                payload, timeout=CAP_TEST_OVERALL)
                        else:
                            raise
                else:
                    content, _, _, _usage = client.chat_nonstream(
                        payload, timeout=CAP_TEST_PROGRESS)
                if content and content.strip():
                    record(cap_key, "yes")
                else:
                    record(cap_key, "unknown", "پاسخ خالی")
            except ModelError as e:
                record(cap_key, capability_outcome(e.status, str(e)),
                       short_error(str(e), 80))
            except Exception as e:
                record(cap_key, "unknown", short_error(str(e), 80))

        if image_gen_only:
            try:
                client.generate_image(model["model_id"],
                                      "a tiny red circle on white background")
                record("ig", "yes")
            except ModelError as e:
                record("ig", capability_outcome(e.status, str(e)),
                       short_error(str(e), 80))
            except Exception as e:
                record("ig", "unknown", short_error(str(e), 80))
        else:
            check("tx", [{"role": "user", "content": "فقط بنویس: سلام"}],
                  stream=True)
            check("im", [{"role": "user", "content": [
                {"type": "text", "text": "در این عکس چه می‌بینی؟ کوتاه بگو."},
                {"type": "image_url", "image_url": {
                    "url": "data:image/png;base64," + TINY_PNG_B64}}]}],
                  stream=True)
            file_b64 = base64.b64encode("سلام دنیا".encode()).decode()
            check("fi", [{"role": "user", "content": [
                {"type": "text", "text": "متن این فایل چیست؟"},
                {"type": "file", "file": {
                    "filename": "test.txt",
                    "file_data": "data:text/plain;base64," + file_b64}}]}])
            check("vo", [{"role": "user", "content": [
                {"type": "text", "text": "این صوت را گوش کن و کوتاه جواب بده."},
                {"type": "input_audio", "input_audio": {
                    "data": tiny_wav_b64(), "format": "wav"}}]}])
        icons = {"yes": "✅", "no": "❌", "unknown": "⚠️"}
        lines = "\n".join(
            "%s %s%s%s" % (icons[outcome], label,
                           " نامشخص/موقت" if outcome == "unknown" else "",
                           (" — " + esc(detail)) if detail else "")
            for label, outcome, detail in results)
        self.tg.send(chat_id,
                     "🧪 نتیجه تست «%s»:\n%s\n\n⚠️ یعنی خطای موقت (کندی/شلوغی "
                     "مدل)؛ مقدار قبلی آن قابلیت دست‌نخورده ماند و بعداً "
                     "دوباره تست کن.\nجست‌وجو خودکار تست نمی‌شود؛ دستی "
                     "روشن/خاموشش کن." % (esc(model_display(model)), lines),
                     [[{"text": "🤖 برگشت به مدل",
                        "callback_data": cb_model(model_id)}]])



    # ----- update handling -----
    def handle_update(self, update):
        if "callback_query" in update:
            self.handle_callback(update["callback_query"])
        elif "message" in update:
            self.handle_message(update["message"])

    def authorized_user(self, telegram_id, chat_id):
        user = self.get_user(telegram_id)
        if not user or not int(user.get("enabled") or 0):
            self.tg.send(
                chat_id,
                "سلام 👋 این ربات خصوصی است و هنوز برای تو فعال نشده.\n"
                "آیدی عددی تلگرامت: <code>%s</code>\n"
                "این آیدی را برای مالک ربات بفرست تا اضافه‌ات کند."
                % fa_digits(telegram_id))
            return None
        self.touch_user(user)
        return user

    def handle_message(self, msg):
        chat = msg.get("chat") or {}
        chat_id = chat.get("id")
        sender = msg.get("from") or {}
        if not chat_id or not sender.get("id"):
            return
        if chat.get("type") and chat.get("type") != "private":
            return  # private chats only
        user = self.authorized_user(sender["id"], chat_id)
        if not user:
            return
        text = (msg.get("text") or "").strip()
        if text.startswith("/start") or text.startswith("/menu"):
            self.clear_pending(user["telegram_id"])
            self.show_home(chat_id, user)
            return
        if text.startswith("/cancel"):
            self.clear_pending(user["telegram_id"])
            self.tg.send(chat_id, "✖️ لغو شد.", self.main_keyboard(user))
            return
        if text.startswith("/new"):
            self.clear_pending(user["telegram_id"])
            self.new_conversation(user)
            self.tg.send(chat_id, "🆕 گفت‌وگوی جدید شروع شد. پیامت را بنویس.",
                         self.main_keyboard(user))
            return
        media = self.extract_media(msg)
        if media:
            self.clear_pending(user["telegram_id"])
            self.handle_media(user, chat_id, media)
            return
        if not text:
            self.tg.send(chat_id, "این نوع پیام را نمی‌شناسم؛ متن، عکس، فایل "
                                  "یا پیام صوتی بفرست.")
            return
        pending = self.get_pending(user["telegram_id"])
        if pending and self.handle_pending_text(user, chat_id, msg, text, pending):
            return
        self.run_job(self.run_chat, user, chat_id, {"kind": "chat", "text": text})

    @staticmethod
    def extract_media(msg):
        caption = (msg.get("caption") or "").strip()
        if msg.get("photo"):
            photo = max(msg["photo"], key=lambda p: (
                int(p.get("width") or 0) * int(p.get("height") or 0),
                int(p.get("file_size") or 0)))
            return {"media_kind": "photo", "file_id": photo["file_id"],
                    "file_size": int(photo.get("file_size") or 0),
                    "mime": "image/jpeg", "file_name": "", "text": caption}
        if msg.get("document"):
            doc = msg["document"]
            return {"media_kind": "document", "file_id": doc["file_id"],
                    "file_size": int(doc.get("file_size") or 0),
                    "mime": doc.get("mime_type") or "",
                    "file_name": doc.get("file_name") or "", "text": caption}
        for kind in ("voice", "audio"):
            if msg.get(kind):
                item = msg[kind]
                return {"media_kind": kind, "file_id": item["file_id"],
                        "file_size": int(item.get("file_size") or 0),
                        "mime": item.get("mime_type") or "audio/ogg",
                        "file_name": item.get("file_name") or "",
                        "text": caption}
        return None

    def handle_media(self, user, chat_id, media):
        if int(media.get("file_size") or 0) > MAX_MEDIA_BYTES:
            self.tg.send(chat_id, "❌ حجم فایل بیشتر از ۲۰ مگابایت است.")
            return
        payload = {"kind": "chat", "text": media.get("text") or "",
                   "media_kind": media["media_kind"],
                   "file_id": media["file_id"],
                   "file_name": media.get("file_name") or "",
                   "mime": media.get("mime") or ""}
        capability = media_capability(media["media_kind"],
                                      media.get("file_name"),
                                      media.get("mime"))
        label = ("متن این فایل" if capability == "cap_text"
                 and media["media_kind"] == "document"
                 else MEDIA_LABEL[media["media_kind"]])
        models = self.all_models()
        first_candidates, _ = candidate_order(models, user,
                                              capability="cap_text")
        capable, earliest = candidate_order(models, user,
                                            capability=capability)
        if not capable:
            if earliest:
                request_id = self.save_request(user, 0, payload,
                                               status="failed")
                wait_min = max(1, (earliest - int(time.time()) + 59) // 60)
                self.tg.send(
                    chat_id,
                    "⏸️ مدل پشتیبانی‌کننده %s در استراحت است؛ حدود %s دقیقه "
                    "دیگر با «تلاش دوباره» همین را بفرست."
                    % (label, fa_digits(wait_min)),
                    [[{"text": "🔁 تلاش دوباره",
                       "callback_data": cb_retry(request_id)}],
                     self.back_row(cb_home())])
            else:
                self.tg.send(chat_id,
                             "❌ هیچ مدل فعالی %s را پشتیبانی نمی‌کند." % label,
                             self.main_keyboard(user))
            return
        first = first_candidates[0] if first_candidates else None
        if first and not int(first.get(capability) or 0):
            request_id = self.save_request(user, 0, payload,
                                           status="awaiting_media_choice")
            self.tg.send(
                chat_id,
                "مدل فعلی «%s» %s را پشتیبانی نمی‌کند."
                % (esc(model_display(first)), label),
                [[{"text": "🔄 تغییر مدل و ارسال",
                   "callback_data": cb_media_go(request_id)}],
                 [{"text": "✖️ لغو و نوشتن متن",
                   "callback_data": cb_media_cancel(request_id)}]])
            return
        self.run_job(self.run_chat, user, chat_id, payload)

    def handle_pending_text(self, user, chat_id, msg, text, pending):
        kind = pending["kind"]
        data = pending.get("data") or {}
        uid = user["telegram_id"]
        owner_only = kind.startswith(("add_provider", "add_model_manual",
                                      "add_user", "edit_provider",
                                      "edit_model_name", "provider_models",
                                      "set_msg_cap", "set_token_cap"))
        if owner_only and not self.is_owner(user):
            self.clear_pending(uid)
            return True
        if kind == "add_provider_name":
            self.ask_text(chat_id, user, "add_provider_base",
                          "🔗 حالا <b>base_url</b> ارائه‌دهنده را بفرست "
                          "(مثلاً <code>https://api.example.com/v1</code>):",
                          {"name": text[:80]})
            return True
        if kind == "add_provider_base":
            base = valid_base_url(text)
            if not base:
                self.tg.send(chat_id, "❌ آدرس معتبر نیست؛ با http یا https "
                                      "شروع شود. دوباره بفرست:")
                return True
            self.ask_text(chat_id, user, "add_provider_key",
                          "🔑 حالا <b>کلید API</b> را بفرست. پیامت بلافاصله "
                          "حذف و کلید رمزنگاری‌شده ذخیره می‌شود:",
                          {"name": data.get("name") or "ارائه‌دهنده",
                           "base_url": base})
            return True
        if kind == "add_provider_key":
            self._bg_pool.submit(self.tg.delete, chat_id,
                                 msg.get("message_id"))
            self.clear_pending(uid)
            if not valid_base_url(data.get("base_url") or ""):
                self.tg.send(chat_id,
                             "❌ آدرس ارائه‌دهنده معتبر نیست؛ ارائه‌دهنده "
                             "اضافه نشد. از اول شروع کن.")
                self.show_providers(chat_id, 0)
                return True
            provider_id = int(self.db.one(
                "INSERT INTO chat_providers (name, base_url, api_key_enc,"
                " created_at) VALUES (?, ?, ?, ?) RETURNING id",
                [data.get("name") or "ارائه‌دهنده", data.get("base_url") or "",
                 encrypt_secret(self.cfg.key_material, text.strip()),
                 int(time.time())])["id"])
            self.tg.send(chat_id, "✅ ارائه‌دهنده «%s» اضافه شد. در حال گرفتن "
                                  "فهرست مدل‌ها…" % esc(data.get("name") or ""))
            self.start_provider_models(chat_id, user, provider_id)
            return True
        if kind.startswith("add_model_manual:"):
            provider_id = int(kind.split(":", 1)[1])
            if not text.strip():
                self.tg.send(chat_id, "❌ model_id خالی است؛ دوباره بفرست:")
                return True
            if not self.db.one("SELECT id FROM chat_providers WHERE id=?",
                               [provider_id]):
                self.clear_pending(uid)
                self.tg.send(chat_id,
                             "❌ این ارائه‌دهنده دیگر وجود ندارد؛ مدل اضافه "
                             "نشد.")
                self.show_providers(chat_id, 0)
                return True
            model_db_id = self.add_model(provider_id, text)
            self.clear_pending(uid)
            if model_db_id:
                self.tg.send(chat_id, "✅ مدل اضافه شد.")
                self.show_model(chat_id, model_db_id)
            else:
                self.tg.send(chat_id, "❌ مدل اضافه نشد؛ دوباره تلاش کن.")
            return True
        if kind == "add_user":
            self.clear_pending(uid)
            if not re.fullmatch(r"\d{3,20}", text):
                self.tg.send(chat_id, "❌ فقط آیدی عددی تلگرام را بفرست.")
                self.show_users(chat_id, 0)
                return True
            now = int(time.time())
            self.db.query(
                "INSERT INTO chat_users (telegram_id, is_owner, enabled, mode,"
                " allow_manual, created_at, last_seen_at)"
                " VALUES (?, 0, 1, 'auto', 1, ?, ?)"
                " ON CONFLICT(telegram_id) DO UPDATE SET enabled=1",
                [int(text), now, now])
            self.invalidate_user(int(text))
            self.tg.send(chat_id, "✅ کاربر %s اضافه شد." % fa_digits(text))
            self.show_user(chat_id, int(text))
            return True
        if kind.startswith(("set_msg_cap:", "set_token_cap:")):
            is_msg = kind.startswith("set_msg_cap:")
            target_id = int(kind.split(":", 1)[1])
            value = parse_cap_value(text)
            if value is None:
                self.tg.send(
                    chat_id,
                    "❌ فقط یک عدد صحیح نامنفی بفرست (۰ یعنی نامحدود). "
                    "دوباره بفرست:")
                return True  # keep pending, re-ask
            self.clear_pending(uid)
            if not self.get_user(target_id):
                self.tg.send(chat_id, "❌ این کاربر دیگر وجود ندارد.")
                self.show_users(chat_id, 0)
                return True
            column = "daily_msg_cap" if is_msg else "daily_token_cap"
            self.db.query(
                "UPDATE chat_users SET %s=? WHERE telegram_id=?" % column,
                [value, target_id])
            self.invalidate_user(target_id)
            if target_id == int(uid):
                user[column] = value
            self.tg.send(
                chat_id,
                "✅ %s کاربر %s شد: <b>%s</b>"
                % ("سقف پیام روزانه" if is_msg else "سقف توکن روزانه",
                   fa_digits(target_id),
                   "نامحدود" if value == 0 else fa_digits(value)))
            self.show_user(chat_id, target_id)
            return True
        if kind.startswith("rename_conv:"):
            conv_id = int(kind.split(":", 1)[1])
            self.clear_pending(uid)
            self.db.query("UPDATE chat_conversations SET title=? WHERE id=?"
                          " AND user_id=?", [text[:80], conv_id, int(uid)])
            self.show_conversation(chat_id, user, conv_id)
            return True
        if kind == "image_prompt":
            self.clear_pending(uid)
            self.run_job(self.run_image_gen, user, chat_id, text)
            return True
        if kind.startswith("edit_provider_key:"):
            provider_id = int(kind.split(":", 1)[1])
            self._bg_pool.submit(self.tg.delete, chat_id,
                                 msg.get("message_id"))
            self.clear_pending(uid)
            if not self.db.one("SELECT id FROM chat_providers WHERE id=?",
                               [provider_id]):
                self.tg.send(chat_id,
                             "❌ این ارائه‌دهنده دیگر وجود ندارد؛ کلید ذخیره "
                             "نشد.")
                self.show_providers(chat_id, 0)
                return True
            self.db.query("UPDATE chat_providers SET api_key_enc=? WHERE id=?",
                          [encrypt_secret(self.cfg.key_material, text.strip()),
                           provider_id])
            self.tg.send(chat_id, "✅ کلید عوض شد.")
            self.show_provider(chat_id, provider_id)
            return True
        if kind.startswith("edit_provider_base:"):
            provider_id = int(kind.split(":", 1)[1])
            base = valid_base_url(text)
            if not base:
                self.tg.send(chat_id, "❌ آدرس معتبر نیست. دوباره بفرست:")
                return True
            self.clear_pending(uid)
            if not self.db.one("SELECT id FROM chat_providers WHERE id=?",
                               [provider_id]):
                self.tg.send(chat_id,
                             "❌ این ارائه‌دهنده دیگر وجود ندارد؛ آدرس عوض "
                             "نشد.")
                self.show_providers(chat_id, 0)
                return True
            self.db.query("UPDATE chat_providers SET base_url=? WHERE id=?",
                          [base, provider_id])
            self.show_provider(chat_id, provider_id)
            return True
        if kind.startswith("edit_model_name:"):
            model_id = int(kind.split(":", 1)[1])
            self.clear_pending(uid)
            if not self.get_model(model_id):
                self.tg.send(chat_id,
                             "❌ این مدل دیگر وجود ندارد؛ نام عوض نشد.")
                self.show_models(chat_id, 0)
                return True
            self.db.query("UPDATE chat_models SET display_name=? WHERE id=?",
                          [text[:80], model_id])
            self.show_model(chat_id, model_id)
            return True
        return False

    def handle_callback(self, cb):
        chat = (cb.get("message") or {}).get("chat") or {}
        chat_id = chat.get("id")
        if chat.get("type") and chat.get("type") != "private":
            self.tg.answer(cb.get("id"))
            return
        message_id = (cb.get("message") or {}).get("message_id")
        sender = cb.get("from") or {}
        data = cb.get("data") or ""
        if not chat_id or not sender.get("id"):
            self.tg.answer(cb.get("id"))
            return
        # Answer immediately in parallel so the button spinner stops while
        # the screen is being built, instead of after it.
        self._bg_pool.submit(self.tg.answer, cb.get("id"))
        user = self.authorized_user(sender["id"], chat_id)
        if not user:
            return
        self.dispatch_callback(user, chat_id, message_id, data)

    def dispatch_callback(self, user, chat_id, message_id, data):
        uid = int(user["telegram_id"])
        owner = self.is_owner(user)
        parts = data.split(":")

        def num(index, default=0):
            try:
                return int(parts[index])
            except (IndexError, ValueError):
                return default

        def desired(index):
            """Absolute toggle state from callback, or None (old format)."""
            if len(parts) > index and parts[index] in ("0", "1"):
                return int(parts[index])
            return None

        if data == "noop":
            return
        # Any navigation callback that is not part of the pending flow
        # abandons that flow (pm:* keeps provider-models selection;
        # flow-starting callbacks go through ask_text, which protects a
        # pending API-key prompt instead of replacing it).
        flow_start = (
            parts[:2] in (["conv", "r"], ["model", "ren"], ["prov", "base"],
                          ["prov", "key"], ["prov", "manual"],
                          ["prov", "models"], ["user", "capm"],
                          ["user", "capt"])
            or data in (cb_image_gen(), cb_provider_add(), cb_user_add()))
        if parts[0] != "pm" and not flow_start:
            self.clear_pending(uid)
        if data == cb_home():
            self.clear_pending(uid)
            self.show_home(chat_id, user, message_id)
        elif data == cb_new_conv():
            self.clear_pending(uid)
            self.new_conversation(user)
            self.show_screen(chat_id,
                             "🆕 گفت‌وگوی جدید شروع شد. پیامت را بنویس.",
                             self.main_keyboard(user), message_id)
        elif parts[0] == "convs":
            self.show_conversations(chat_id, user, num(1), message_id)
        elif parts[:2] == ["conv", "o"]:
            self.show_conversation(chat_id, user, num(2), message_id)
        elif parts[:2] == ["conv", "r"]:
            self.ask_text(chat_id, user, "rename_conv:%d" % num(2),
                          "✏️ نام جدید گفت‌وگو را بفرست:")
        elif parts[:2] == ["conv", "d"]:
            self.confirm_screen(chat_id, "🗑️ این گفت‌وگو و پیام‌هایش حذف شود؟",
                                cb_conv_del_yes(num(2)), cb_convs(0), message_id)
        elif parts[:2] == ["conv", "dy"]:
            self.db.query("DELETE FROM chat_messages WHERE conversation_id=?"
                          " AND user_id=?", [num(2), uid])
            self.db.query("DELETE FROM chat_conversations WHERE id=?"
                          " AND user_id=?", [num(2), uid])
            if int(user.get("active_conversation_id") or 0) == num(2):
                self._set_active_conversation(user, 0)
            self.show_conversations(chat_id, user, 0, message_id)
        elif data == cb_stats():
            self.show_stats(chat_id, user, message_id)
        elif data == cb_profile():
            self.show_profile(chat_id, user, message_id)
        elif parts[:2] == ["pf", "del"]:
            self.db.query(
                "DELETE FROM chat_profile_items WHERE id=? AND user_id=?",
                [num(2), uid])
            self.show_profile(chat_id, user, message_id)
        elif parts[:2] == ["pf", "learn"]:
            state = desired(2)
            if state is not None:
                self.db.query(
                    "UPDATE chat_users SET learning_enabled=?"
                    " WHERE telegram_id=?", [state, uid])
                user["learning_enabled"] = state
            self.show_profile(chat_id, user, message_id)
        elif data == cb_profile_now():
            self.profile_learn_now(user, chat_id)
        elif data == cb_profile_clear():
            self.confirm_screen(
                chat_id,
                "🗑️ همه نکته‌های پروفایلت پاک شود؟ این کار برگشت ندارد.",
                cb_profile_clear_yes(), cb_profile(), message_id)
        elif data == cb_profile_clear_yes():
            self.db.query("DELETE FROM chat_profile_items WHERE user_id=?",
                          [uid])
            self.show_profile(chat_id, user, message_id)
        elif parts[:2] == ["ans", "regen"]:
            self.answer_action(user, chat_id, num(2), "regen")
        elif parts[:2] == ["ans", "cont"]:
            self.answer_action(user, chat_id, num(2), "continue")
        elif parts[:2] == ["ans", "copy"]:
            self.answer_copy(user, chat_id, num(2))
        elif parts[:2] == ["ans", "models"]:
            self.show_answer_models(user, chat_id, num(2), message_id)
        elif parts[:2] == ["ans", "model"]:
            self.answer_action(user, chat_id, num(2), "regen",
                               forced_model_id=num(3))
        elif data == cb_settings():
            if owner:
                self.show_settings(chat_id, user, message_id)
            else:
                self.show_home(chat_id, user, message_id)
        elif data == cb_cancel():
            self.clear_pending(uid)
            self.show_home(chat_id, user, message_id)
        elif data == cb_image_gen():
            self.ask_text(chat_id, user, "image_prompt",
                          "🎨 توضیح عکسی را که می‌خواهی بفرست:")
        elif parts[0] == "selmodel":
            if owner or int(user.get("allow_manual") or 0):
                self.show_select_model(chat_id, user, num(1), message_id)
            else:
                self.show_home(chat_id, user, message_id)
        elif data == cb_select_auto():
            if owner or int(user.get("allow_manual") or 0):
                self.db.query(
                    "UPDATE chat_users SET mode='auto' WHERE telegram_id=?",
                    [uid])
                user["mode"] = "auto"
                self.show_select_model(chat_id, user, 0, message_id)
            else:
                self.show_home(chat_id, user, message_id)
        elif parts[0] == "sel" and len(parts) == 2:
            if owner or int(user.get("allow_manual") or 0):
                model = self.get_model(num(1))
                if model and int(model.get("enabled") or 0) \
                        and int(model.get("provider_enabled") or 0) \
                        and int(model.get("cap_text") or 0):
                    self.db.query("UPDATE chat_users SET mode='manual',"
                                  " selected_model_id=? WHERE telegram_id=?",
                                  [num(1), uid])
                    user["mode"] = "manual"
                    user["selected_model_id"] = num(1)
                else:
                    self.tg.send(chat_id,
                                 "⚠️ این مدل فعال نیست یا متن را پشتیبانی "
                                 "نمی‌کند؛ مدل دیگری انتخاب کن.")
                self.show_select_model(chat_id, user, 0, message_id)
            else:
                self.show_home(chat_id, user, message_id)
        elif parts[0] == "retry":
            self.retry_request(user, chat_id, num(1))
        elif parts[:2] == ["media", "go"]:
            self.media_go(user, chat_id, num(2), message_id)
        elif parts[:2] == ["media", "cancel"]:
            row = self.db.one(
                "UPDATE chat_requests SET status='cancelled', updated_at=?"
                " WHERE id=? AND user_id=?"
                " AND status='awaiting_media_choice' RETURNING id",
                [int(time.time()), num(2), uid])
            if row:
                self.show_screen(chat_id, "✖️ لغو شد. پیام متنی‌ات را بنویس.",
                                 self.main_keyboard(user), message_id)
            else:
                self.tg.send(chat_id, "⚠️ این درخواست دیگر قابل لغو نیست.")
        elif not owner:
            self.show_home(chat_id, user, message_id)
        elif parts[0] == "models":
            self.show_models(chat_id, num(1), message_id)
        elif parts[0] == "model" and len(parts) == 2:
            self.show_model(chat_id, num(1), message_id)
        elif parts[:2] == ["model", "t"]:
            state = desired(3)
            if state is None:  # old format: toggle; enabling clears cooldown
                self.db.query(
                    "UPDATE chat_models SET enabled=1-enabled,"
                    " cooldown_until=CASE WHEN enabled=0 THEN 0"
                    " ELSE cooldown_until END WHERE id=?", [num(2)])
            elif state == 1:
                self.db.query("UPDATE chat_models SET enabled=1,"
                              " cooldown_until=0 WHERE id=?", [num(2)])
            else:
                self.db.query("UPDATE chat_models SET enabled=0 WHERE id=?",
                              [num(2)])
            self.show_model(chat_id, num(2), message_id)
        elif parts[:2] == ["model", "up"]:
            self.move_model(num(2), -1)
            self.show_model(chat_id, num(2), message_id)
        elif parts[:2] == ["model", "dn"]:
            self.move_model(num(2), 1)
            self.show_model(chat_id, num(2), message_id)
        elif parts[:2] == ["model", "cap"]:
            if len(parts) >= 4 and parts[3] in CAP_COLUMNS:
                col = CAP_COLUMNS[parts[3]]
                state = desired(4)
                if state is None:
                    self.db.query("UPDATE chat_models SET %s=1-%s WHERE id=?"
                                  % (col, col), [num(2)])
                else:
                    self.db.query("UPDATE chat_models SET %s=? WHERE id=?"
                                  % col, [state, num(2)])
            self.show_model(chat_id, num(2), message_id)
        elif parts[:2] == ["model", "test"]:
            if self._try_acquire_cap_test(num(2)):
                self.tg.send(chat_id, "🧪 تست قابلیت‌ها شروع شد؛ کمی صبر کن…")
                self.run_job(self.run_capability_test, chat_id, num(2),
                             False, True)
            else:
                self.tg.send(chat_id, "🧪 تست این مدل در حال انجام است…")
        elif parts[:2] == ["model", "igt"]:
            self.confirm_screen(
                chat_id,
                "🎨 تست ساخت عکس یک عکس واقعی می‌سازد و ممکن است از سهمیه‌ات "
                "کم کند. ادامه بدهم؟",
                cb_model_ig_test_yes(num(2)), cb_model(num(2)), message_id,
                yes_label="✅ بله، تست کن")
        elif parts[:2] == ["model", "igty"]:
            if self._try_acquire_cap_test(num(2)):
                self.tg.send(chat_id, "🎨 تست ساخت عکس شروع شد…")
                self.run_job(self.run_capability_test, chat_id, num(2),
                             True, True)
            else:
                self.tg.send(chat_id, "🎨 تست این مدل در حال انجام است…")
        elif parts[:2] == ["model", "ren"]:
            self.ask_text(chat_id, user, "edit_model_name:%d" % num(2),
                          "✏️ نام نمایشی جدید مدل را بفرست:")
        elif parts[:2] == ["model", "d"]:
            self.confirm_screen(chat_id, "🗑️ این مدل حذف شود؟",
                                cb_model_del_yes(num(2)), cb_model(num(2)),
                                message_id)
        elif parts[:2] == ["model", "dy"]:
            self.db.query("DELETE FROM chat_models WHERE id=?", [num(2)])
            self.show_models(chat_id, 0, message_id)
        elif parts[0] == "providers":
            self.show_providers(chat_id, num(1), message_id)
        elif data == cb_provider_add():
            self.ask_text(chat_id, user, "add_provider_name",
                          "🏢 اسم ارائه‌دهنده را بفرست (مثلاً OpenRouter):")
        elif parts[0] == "prov" and len(parts) == 2:
            self.show_provider(chat_id, num(1), message_id)
        elif parts[:2] == ["prov", "t"]:
            state = desired(3)
            if state is None:
                self.db.query("UPDATE chat_providers SET enabled=1-enabled"
                              " WHERE id=?", [num(2)])
            else:
                self.db.query("UPDATE chat_providers SET enabled=?"
                              " WHERE id=?", [state, num(2)])
            self.show_provider(chat_id, num(2), message_id)
        elif parts[:2] == ["prov", "base"]:
            self.ask_text(chat_id, user, "edit_provider_base:%d" % num(2),
                          "🔗 base_url جدید را بفرست:")
        elif parts[:2] == ["prov", "key"]:
            self.ask_text(chat_id, user, "edit_provider_key:%d" % num(2),
                          "🔑 کلید API جدید را بفرست؛ پیامت بلافاصله حذف "
                          "می‌شود:")
        elif parts[:2] == ["prov", "models"]:
            self.start_provider_models(chat_id, user, num(2), message_id)
        elif parts[:2] == ["prov", "manual"]:
            self.ask_text(chat_id, user, "add_model_manual:%d" % num(2),
                          "✍️ <b>model_id</b> را بفرست:")
        elif parts[:2] == ["prov", "d"]:
            self.confirm_screen(
                chat_id, "🗑️ ارائه‌دهنده و همه مدل‌هایش حذف شود؟",
                cb_provider_del_yes(num(2)), cb_provider(num(2)), message_id)
        elif parts[:2] == ["prov", "dy"]:
            self.db.query("DELETE FROM chat_models WHERE provider_id=?", [num(2)])
            self.db.query("DELETE FROM chat_providers WHERE id=?", [num(2)])
            self.show_providers(chat_id, 0, message_id)
        elif parts[:2] == ["pm", "t"]:
            self.pm_toggle(user, chat_id, num(2), num(3), message_id,
                           desired(4))
        elif parts[:2] == ["pm", "p"]:
            pending = self.get_pending(uid)
            if pending and pending["kind"] == "provider_models:%d" % num(2):
                data_json = pending["data"]
                data_json["page"] = num(3)
                self.set_pending(uid, pending["kind"], data_json)
                self.show_provider_models(chat_id, user, num(2), message_id)
        elif parts[:2] == ["pm", "ok"]:
            self.pm_confirm(user, chat_id, num(2), message_id)
        elif parts[0] == "users":
            self.show_users(chat_id, num(1), message_id)
        elif data == cb_user_add():
            self.ask_text(chat_id, user, "add_user",
                          "👤 آیدی عددی تلگرام کاربر را بفرست:")
        elif parts[0] == "user" and len(parts) == 2:
            self.show_user(chat_id, num(1), message_id)
        elif parts[:2] == ["user", "t"]:
            state = desired(3)
            if state is None:
                self.db.query("UPDATE chat_users SET enabled=1-enabled"
                              " WHERE telegram_id=? AND is_owner=0", [num(2)])
            else:
                self.db.query("UPDATE chat_users SET enabled=?"
                              " WHERE telegram_id=? AND is_owner=0",
                              [state, num(2)])
            self.invalidate_user(num(2))
            self.show_user(chat_id, num(2), message_id)
        elif parts[:2] == ["user", "am"]:
            state = desired(3)
            if state is None:
                self.db.query(
                    "UPDATE chat_users SET allow_manual=1-allow_manual"
                    " WHERE telegram_id=?", [num(2)])
            else:
                self.db.query("UPDATE chat_users SET allow_manual=?"
                              " WHERE telegram_id=?", [state, num(2)])
            self.invalidate_user(num(2))
            self.show_user(chat_id, num(2), message_id)
        elif parts[0] == "ustats":
            self.show_stats(chat_id, user, message_id, target_id=num(1))
        elif parts[:2] in (["user", "capm"], ["user", "capt"]):
            is_msg = parts[1] == "capm"
            target = self.get_user(num(2))
            if not target:
                self.show_users(chat_id, 0, message_id)
            else:
                current = int(target.get(
                    "daily_msg_cap" if is_msg else "daily_token_cap") or 0)
                self.ask_text(
                    chat_id, user,
                    "%s:%d" % ("set_msg_cap" if is_msg else "set_token_cap",
                               num(2)),
                    "%s سقف %s روزانه کاربر %s را بفرست.\n"
                    "مقدار فعلی: <b>%s</b> — عدد ۰ یعنی <b>نامحدود</b>."
                    % ("✉️" if is_msg else "🔢",
                       "پیام" if is_msg else "توکن", fa_digits(num(2)),
                       "نامحدود" if current == 0 else fa_digits(current)))
        elif parts[:2] == ["user", "d"]:
            target = self.get_user(num(2))
            if not target or int(target.get("is_owner") or 0):
                self.show_user(chat_id, num(2), message_id)
            else:
                keyboard = [
                    [{"text": "🗑️ حذف کاربر و گفت‌وگوها",
                      "callback_data": cb_user_del_yes(num(2))}],
                    [{"text": "حذف فقط کاربر",
                      "callback_data": cb_user_del_keep(num(2))}],
                    [{"text": "✖️ نه", "callback_data": cb_user(num(2))}],
                ]
                self.show_screen(
                    chat_id,
                    "🗑️ کاربر %s چطور حذف شود؟\n\n"
                    "«حذف کاربر و گفت‌وگوها» پیام‌ها، گفت‌وگوها، پروفایل "
                    "و درخواست‌هایش را هم پاک می‌کند (آمار مصرف کلی برای "
                    "آمار کلی می‌ماند).\n"
                    "«حذف فقط کاربر» فقط دسترسی‌اش را قطع می‌کند و "
                    "داده‌هایش می‌ماند." % fa_digits(num(2)),
                    keyboard, message_id)
        elif parts[:2] in (["user", "dy"], ["user", "dyk"]):
            self.delete_user(chat_id, num(2),
                             wipe=(parts[1] == "dy"), message_id=message_id)
        else:
            self.show_home(chat_id, user, message_id)

    def pm_toggle(self, user, chat_id, provider_id, idx, message_id,
                  state=None):
        pending = self.get_pending(user["telegram_id"])
        if not pending or pending["kind"] != "provider_models:%d" % provider_id:
            self.show_provider(chat_id, provider_id, message_id)
            return
        data = pending["data"]
        selected = set(data.get("selected") or [])
        if state is None:
            if idx in selected:
                selected.discard(idx)
            else:
                selected.add(idx)
        elif state:
            selected.add(idx)
        else:
            selected.discard(idx)
        data["selected"] = sorted(selected)
        self.set_pending(user["telegram_id"], pending["kind"], data)
        self.show_provider_models(chat_id, user, provider_id, message_id)

    def pm_confirm(self, user, chat_id, provider_id, message_id):
        pending = self.get_pending(user["telegram_id"])
        if not pending or pending["kind"] != "provider_models:%d" % provider_id:
            self.show_provider(chat_id, provider_id, message_id)
            return
        data = pending["data"]
        ids = data.get("models") or []
        selected = [i for i in sorted(data.get("selected") or [])
                    if 0 <= i < len(ids)]
        if not selected:
            self.tg.send(chat_id, "⚠️ اول حداقل یک مدل را انتخاب کن.")
            self.show_provider_models(chat_id, user, provider_id, message_id)
            return
        if not self.db.one("SELECT id FROM chat_providers WHERE id=?",
                           [int(provider_id)]):
            self.clear_pending(user["telegram_id"])
            self.tg.send(chat_id,
                         "❌ این ارائه‌دهنده دیگر وجود ندارد؛ مدلی اضافه نشد.")
            self.show_providers(chat_id, 0, message_id)
            return
        added = 0
        for idx in selected:
            if self.add_model(provider_id, ids[idx]):
                added += 1
        if not added:
            self.tg.send(chat_id, "⚠️ هیچ مدلی اضافه نشد؛ دوباره انتخاب کن.")
            self.show_provider_models(chat_id, user, provider_id, message_id)
            return
        self.clear_pending(user["telegram_id"])
        self.show_screen(chat_id, "✅ %s مدل اضافه شد." % fa_digits(added),
                         [[{"text": "🤖 مدل‌ها", "callback_data": cb_models(0)}],
                          self.back_row(cb_provider(provider_id))], message_id)

    def _claim_request(self, user, request_id):
        """Atomically claim a failed/awaiting request for (re)processing.
        Returns the payload dict, or None if another tap already claimed
        it (or it is done/cancelled/gone)."""
        row = self.db.one(
            "UPDATE chat_requests SET status='processing', updated_at=?"
            " WHERE id=? AND user_id=?"
            " AND status IN ('failed', 'awaiting_media_choice')"
            " RETURNING id, payload",
            [int(time.time()), int(request_id), int(user["telegram_id"])])
        if not row:
            return None
        payload = loads_payload(row.get("payload"))
        if payload is None:
            self.update_request(request_id, {}, "failed")
            return {}
        return payload

    def delete_user(self, chat_id, telegram_id, wipe, message_id=None):
        target = self.get_user(telegram_id)
        if not target or int(target.get("is_owner") or 0):
            self.show_users(chat_id, 0, message_id)
            return
        uid = int(telegram_id)
        if wipe:
            # Usage rows stay so overall stats keep their history.
            for sql in (
                    "DELETE FROM chat_messages WHERE user_id=?",
                    "DELETE FROM chat_conversations WHERE user_id=?",
                    "DELETE FROM chat_profile_items WHERE user_id=?",
                    "DELETE FROM chat_profile_state WHERE user_id=?",
                    "DELETE FROM chat_requests WHERE user_id=?"):
                self.db.query(sql, [uid])
        self.db.query("DELETE FROM chat_pending WHERE user_id=?", [uid])
        self.db.query("DELETE FROM chat_users WHERE telegram_id=?"
                      " AND is_owner=0", [uid])
        self.invalidate_user(uid)
        with self._cache_lock:
            self._pending_cache[uid] = None
        self.show_users(chat_id, 0, message_id)

    def profile_learn_now(self, user, chat_id):
        uid = int(user["telegram_id"])
        if not learning_enabled(user):
            self.tg.send(chat_id,
                         "🧠 یادگیری پروفایل خاموش است؛ اول از صفحه "
                         "پروفایل روشنش کن.",
                         [[{"text": "🧠 پروفایل من",
                            "callback_data": cb_profile()}]])
            return
        state = self.db.one(
            "SELECT * FROM chat_profile_state WHERE user_id=?", [uid]) or {}
        fresh = self.db.one(
            "SELECT COUNT(*) AS c FROM chat_messages WHERE user_id=?"
            " AND role='user' AND (media_kind='' OR media_kind IS NULL)"
            " AND id>?", [uid, int(state.get("last_msg_id") or 0)]) or {}
        if not int(fresh.get("c") or 0):
            self.tg.send(chat_id,
                         "🧠 پیام متنی تازه‌ای از آخرین یادگیری نیست؛ "
                         "چند پیام بفرست و دوباره تلاش کن.",
                         [[{"text": "🧠 پروفایل من",
                            "callback_data": cb_profile()}]])
            return
        self.tg.send(chat_id, "🧠 یادگیری پروفایل شروع شد…")
        self.run_job(self.learn_profile, dict(user), None, True, chat_id)

    def _claim_done_request(self, user, request_id):
        """Atomically claim a done request for regen/continue/other-model.
        Returns payload, or None when already claimed/stale (double-tap)."""
        row = self.db.one(
            "UPDATE chat_requests SET status='processing', updated_at=?"
            " WHERE id=? AND user_id=? AND status='done'"
            " RETURNING id, payload",
            [int(time.time()), int(request_id), int(user["telegram_id"])])
        if not row:
            return None
        payload = loads_payload(row.get("payload"))
        if payload is None:
            self.update_request(request_id, {}, "failed")
            return {}
        return payload

    def answer_action(self, user, chat_id, request_id, action,
                      forced_model_id=None):
        if forced_model_id:
            model = self.get_model(forced_model_id)
            if not model or not int(model.get("enabled") or 0) \
                    or not int(model.get("provider_enabled") or 0) \
                    or not int(model.get("cap_text") or 0):
                self.tg.send(chat_id,
                             "⚠️ این مدل فعال نیست یا متن را پشتیبانی "
                             "نمی‌کند؛ مدل دیگری انتخاب کن.")
                return
        payload = self._claim_done_request(user, request_id)
        if payload is None:
            self.tg.send(chat_id,
                         "⚠️ این پاسخ دیگر قابل تغییر نیست؛ شاید همین "
                         "الآن در حال انجام است.")
            return
        if not payload:
            self.tg.send(chat_id, "❌ این درخواست خراب شده و قابل انجام نیست.")
            return
        payload.pop("answer", None)
        payload["action"] = action
        if forced_model_id:
            payload["forced_model_id"] = int(forced_model_id)
        else:
            payload.pop("forced_model_id", None)
        self.update_request(request_id, payload, "processing")
        self.run_job(self.run_chat, user, chat_id, payload, request_id)

    def answer_copy(self, user, chat_id, request_id):
        row = self.db.one(
            "SELECT * FROM chat_requests WHERE id=? AND user_id=?",
            [int(request_id), int(user["telegram_id"])])
        payload = loads_payload((row or {}).get("payload")) if row else None
        content = ((payload or {}).get("answer") or {}).get("content") or ""
        if not content:
            self.tg.send(chat_id, "⚠️ متنی برای کپی پیدا نشد.")
            return
        for chunk in chunk_escaped(content, MAX_TG_LEN - len("<code></code>")):
            self.tg.send(chat_id, "<code>%s</code>" % chunk)

    def show_answer_models(self, user, chat_id, request_id, message_id=None):
        row = self.db.one(
            "SELECT * FROM chat_requests WHERE id=? AND user_id=?",
            [int(request_id), int(user["telegram_id"])])
        payload = loads_payload((row or {}).get("payload")) if row else None
        if not row or row.get("status") != "done" \
                or not (payload or {}).get("answer"):
            self.tg.send(chat_id,
                         "⚠️ این پاسخ دیگر قابل تغییر نیست؛ شاید همین "
                         "الآن در حال انجام است.")
            return
        models = [m for m in self.all_models()
                  if int(m.get("enabled") or 0)
                  and int(m.get("provider_enabled") or 0)
                  and int(m.get("cap_text") or 0)]
        if not models:
            self.tg.send(chat_id, "❌ هیچ مدل فعالِ متن‌پشتیبانی نیست.")
            return
        keyboard = [[{
            "text": "%s. %s" % (fa_digits(m["priority"]),
                                model_display(m)[:45]),
            "callback_data": cb_ans_model(request_id, m["id"])}]
            for m in models[:20]]
        keyboard.append(self.back_row(cb_home()))
        self.show_screen(
            chat_id,
            "🤖 <b>کدام مدل دوباره جواب بدهد؟</b>\n"
            "اگر آن مدل خراب شود، خودکار به مدل‌های بعدی می‌رویم.",
            keyboard, message_id)

    def media_go(self, user, chat_id, request_id, message_id):
        # Peek first so a cooldown/no-model outcome keeps the request
        # awaiting a choice instead of consuming the claim.
        row = self.db.one("SELECT * FROM chat_requests WHERE id=? AND user_id=?",
                          [int(request_id), int(user["telegram_id"])])
        if not row:
            self.show_home(chat_id, user, message_id)
            return
        peek = loads_payload(row.get("payload"))
        if peek is None:
            self.tg.send(chat_id, "❌ این درخواست خراب شده و قابل ارسال نیست.")
            return
        capability = media_capability(peek.get("media_kind") or "",
                                      peek.get("file_name"), peek.get("mime"))
        capable, earliest = candidate_order(self.all_models(), user,
                                            capability=capability)
        if not capable:
            if earliest:
                wait_min = max(1, (earliest - int(time.time()) + 59) // 60)
                self.tg.send(
                    chat_id,
                    "⏸️ مدل پشتیبانی‌کننده در استراحت است؛ حدود %s دقیقه "
                    "دیگر دوباره تلاش کن." % fa_digits(wait_min),
                    [[{"text": "🔁 تلاش دوباره",
                       "callback_data": cb_media_go(request_id)}],
                     [{"text": "✖️ لغو",
                       "callback_data": cb_media_cancel(request_id)}]])
            else:
                self.tg.send(chat_id, "❌ مدل پشتیبانی‌کننده‌ای پیدا نشد.")
            return
        payload = self._claim_request(user, request_id)
        if payload is None:
            return  # double-tap: already claimed
        if not payload:
            self.tg.send(chat_id, "❌ این درخواست خراب شده و قابل ارسال نیست.")
            return
        payload["forced_model_id"] = int(capable[0]["id"])  # this message only
        self.update_request(request_id, payload, "processing")
        self.run_job(self.run_chat, user, chat_id, payload, request_id)

    def retry_request(self, user, chat_id, request_id):
        payload = self._claim_request(user, request_id)
        if payload is None:
            self.tg.send(chat_id,
                         "⚠️ این درخواست در حال انجام است یا دیگر قابل تلاش "
                         "نیست.")
            return
        if not payload:
            self.tg.send(chat_id, "❌ این درخواست خراب شده و قابل تلاش نیست.")
            return
        if payload.get("kind") == "image_gen":
            self.run_job(self.run_image_gen, user, chat_id,
                         payload.get("prompt") or "", request_id)
        else:
            self.run_job(self.run_chat, user, chat_id, payload, request_id)

    # ----- polling -----
    def run(self):
        print("chatbot starting; owner=%s" % self.cfg.owner_id)
        try:
            self.ensure_schema()
            state = self.get_state()
            last = int(state.get("last_update_id") or 0)
            self._last_update_id = last
            self.offset = last + 1 if last else 0
            self.reclaim_primary("startup")
        except Exception as e:
            print("chatbot startup setup failed (will retry): %s" % e)
        threading.Thread(target=self.heartbeat_loop, daemon=True).start()
        backoff = 2
        while True:
            try:
                updates = self.tg.call(
                    "getUpdates",
                    {"offset": self.offset, "timeout": 30,
                     "allowed_updates": ["message", "callback_query"]},
                    timeout=45) or []
                backoff = 2
                for update in updates:
                    update_id = int(update.get("update_id", 0))
                    self.offset = max(self.offset, update_id + 1)
                    # In-memory dedupe (seeded from D1 at startup and on
                    # reclaim); persistence is coalesced in the background
                    # writer, after any pending-state writes from handling.
                    if update_id <= self._last_update_id:
                        continue
                    try:
                        self.handle_update(update)
                    except Exception as e:
                        print("chatbot update error: %s" % short_error(str(e)))
                        traceback.print_exc()
                        # Never fail silently: tell the user something
                        # went wrong (no internals), best-effort.
                        try:
                            src = (update.get("message")
                                   or (update.get("callback_query") or {})
                                   .get("message") or {})
                            chat_id = (src.get("chat") or {}).get("id")
                            if chat_id:
                                self.tg.send(
                                    chat_id,
                                    "⚠️ یک خطای داخلی پیش آمد و درخواستت "
                                    "انجام نشد. دوباره تلاش کن؛ اگر تکرار "
                                    "شد به مالک ربات خبر بده.")
                        except Exception:
                            pass
                    self._persist_last_update(update_id)
            except KeyboardInterrupt:
                print("chatbot stopped")
                return
            except Exception as e:
                if getattr(e, "status", None) == 409 or "409" in str(e):
                    print("chatbot polling conflict 409; reclaiming in 10s")
                    time.sleep(10)
                    try:
                        self.ensure_schema()
                        self.reclaim_primary("409 conflict")
                        backoff = 2
                    except Exception as reclaim_error:
                        print("chatbot reclaim failed: %s" % reclaim_error)
                        time.sleep(backoff)
                        backoff = min(backoff * 2, 60)
                    continue
                print("chatbot polling error: %s (retry in %ss)" % (e, backoff))
                time.sleep(backoff)
                backoff = min(backoff * 2, 60)


class StatusMessage:
    """'model is answering' message with estimated progress; deleted at end.

    Edits never fall back to sending a new message, stop permanently on a
    permanent Telegram error, and are serialized with delete() so an edit
    can never resurrect/race the deletion.
    """

    def __init__(self, tg, chat_id, model, verb="در حال پاسخ"):
        self.tg = tg
        self.chat_id = chat_id
        self.model = model
        self.verb = verb
        self.started = time.time()
        self.message_id = None
        self._stop = threading.Event()
        self._lock = threading.Lock()
        self._deleted = False
        try:
            sent = tg.send(chat_id, self._text(1))
            self.message_id = (sent or {}).get("message_id")
        except Exception:
            pass
        if self.message_id:
            threading.Thread(target=self._loop, daemon=True).start()

    def _text(self, pct):
        return "🤖 <b>%s</b> %s…\n%s %s٪" % (
            esc(model_display(self.model)), self.verb,
            progress_bar(pct), fa_digits(pct))

    def set_model(self, model):
        with self._lock:
            if self._deleted or self._stop.is_set():
                return
            changed = int(model["id"]) != int(self.model["id"])
            if changed:
                self.model = model
                self.started = time.time()
        if changed:
            self._edit()

    @staticmethod
    def _is_permanent(error):
        if getattr(error, "status", None) in (400, 403):
            return True
        msg = str(error).lower()
        return any(x in msg for x in (
            "message to edit not found", "message_id_invalid",
            "chat not found", "bot was blocked", "message can't be edited",
            "message can not be edited"))

    def _edit(self):
        with self._lock:
            if self._deleted or self._stop.is_set() or not self.message_id:
                return
            pct = estimate_pct((time.time() - self.started) * 1000,
                               self.model.get("avg_latency_ms"))
            try:
                self.tg.edit(self.chat_id, self.message_id, self._text(pct),
                             fallback=False)
            except TypeError:
                # Minimal fake/older edit() without the fallback kwarg.
                try:
                    self.tg.edit(self.chat_id, self.message_id,
                                 self._text(pct))
                except Exception as e:
                    if self._is_permanent(e):
                        self._stop.set()
                        self.message_id = None
            except Exception as e:
                if self._is_permanent(e):
                    self._stop.set()
                    self.message_id = None

    def _loop(self):
        while not self._stop.wait(5):
            self._edit()

    def delete(self):
        with self._lock:
            if self._deleted:
                return
            self._deleted = True
            self._stop.set()
            message_id = self.message_id
            self.message_id = None
        if message_id:
            self.tg.delete(self.chat_id, message_id)

def main():
    cfg = Config()
    missing = cfg.missing()
    if missing:
        print("chatbot disabled; missing env: %s" % ", ".join(missing))
        return 1
    Bot(cfg).run()
    return 0


if __name__ == "__main__":
    sys.exit(main())
