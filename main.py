#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
email-telegram-bot
ربات تلگرامی مدیریت ایمیل‌های دامنه‌های شخصی روی Cloudflare Email Routing.

- فقط کتابخانه استاندارد پایتون (بدون نیاز به pip install) — مناسب Wispbyte.
- همه رازها فقط از متغیرهای محیطی خوانده می‌شوند؛ هیچ توکنی در کد نیست.
- دریافت ایمیل: Cloudflare Email Worker -> D1 -> این ربات (poll) -> تلگرام.
- ساخت/حذف آدرس: Cloudflare Email Routing Rules API.
- پشتیبان خودکار: اگر این سرور (اصلی) از دسترس خارج شود، Worker پشتیبان
  (backup-worker/) با webhook تلگرام را می‌گیرد؛ با برگشت سرور اصلی،
  webhook حذف و کنترل به همین ربات برمی‌گردد. وضعیت مشترک در جدول
  bot_state دیتابیس D1 نگه داشته می‌شود.
"""
import atexit
import datetime
import hashlib
import hmac
import html
import http.client
from html.parser import HTMLParser
import json
import os
import random
import ssl
import re
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from email import policy
from email.parser import BytesParser

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
STATE_PATH = os.path.join(BASE_DIR, "state.json")
TELEGRAM_API = "https://api.telegram.org/bot{token}/{method}"
CLOUDFLARE_API = "https://api.cloudflare.com/client/v4"
MAX_TG_LEN = 3900  # safely under Telegram's 4096 limit

# ---------------------------------------------------------------- helpers

_ADJECTIVES = ["swift", "calm", "bright", "happy", "quiet", "brave", "clever",
               "gentle", "golden", "silver", "crystal", "solar", "lunar",
               "rapid", "mellow", "vivid", "amber", "coral", "ivory", "jade"]
_NOUNS = ["falcon", "river", "meadow", "harbor", "willow", "comet", "orbit",
          "garden", "bridge", "lantern", "breeze", "canyon", "harvest",
          "island", "jungle", "kitten", "lagoon", "mountain", "nectar", "ocean"]


def random_local_part(rng=None):
    """Readable random local part, e.g. 'swift-falcon-483' (lowercase, DNS/mail safe)."""
    rng = rng or random.SystemRandom()
    return "%s-%s-%03d" % (rng.choice(_ADJECTIVES), rng.choice(_NOUNS), rng.randrange(0, 1000))


def html_escape(text):
    return html.escape(str(text if text is not None else ""), quote=False)


def chunk_text(text, limit=MAX_TG_LEN):
    """Split text into chunks <= limit, preferring newline boundaries."""
    text = str(text or "")
    if len(text) <= limit:
        return [text] if text else [""]
    chunks, rest = [], text
    while len(rest) > limit:
        cut = rest.rfind("\n", 0, limit)
        if cut < limit // 3:
            cut = limit
            # Never cut inside an HTML entity (&amp; etc.): Telegram
            # would reject the whole message for bad parse.
            amp = rest.rfind("&", max(0, cut - 12), cut)
            if amp != -1 and ";" not in rest[amp:cut]:
                cut = amp
        chunks.append(rest[:cut])
        rest = rest[cut:].lstrip("\n") if cut != limit else rest[cut:]
    if rest:
        chunks.append(rest)
    return chunks


def strip_html(html_text):
    text = re.sub(r"(?is)<(script|style)[^>]*>.*?</\1>", " ", html_text or "")
    text = re.sub(r"(?i)<br\s*/?>", "\n", text)
    text = re.sub(r"(?i)</(p|div|tr|li|h[1-6])>", "\n", text)
    text = re.sub(r"(?s)<[^>]+>", " ", text)
    text = html.unescape(text)
    text = re.sub(r"[ \t]+", " ", text)
    text = re.sub(r"\n{3,}", "\n\n", text)
    return text.strip()

# ------------------------------------------------------- rich messages
# Bot API 10.1+ Rich Messages: email HTML is converted to the allowlisted
# Rich HTML tag set (no CSS, no scripts). External images are NOT embedded
# (they would auto-load from the sender's server = tracking); they become
# tappable links instead. Anything Telegram rejects falls back to the
# classic chunked message in show_email.

RICH_MAX_LEN = 30000
_RICH_SKIP = {"script", "style", "head", "title", "meta", "link", "noscript",
              "iframe", "form", "input", "button", "select", "textarea",
              "svg", "object", "embed", "video", "audio", "source"}
_RICH_INLINE = {"b", "strong", "i", "em", "u", "ins", "s", "strike", "del",
                "code", "mark", "sub", "sup"}
_RICH_BLOCK = {"p", "h1", "h2", "h3", "h4", "h5", "h6", "ul", "ol", "li",
               "blockquote", "pre", "table", "thead", "tbody", "tfoot",
               "tr", "th", "td", "caption", "details", "summary",
               "figure", "figcaption", "footer"}
_RICH_AS_P = {"div", "section", "article", "header", "main", "center",
              "address", "fieldset"}
_RICH_VOID = {"br", "hr", "img", "meta", "link", "input", "source",
              "embed", "area", "base", "col", "track", "wbr"}


def _rich_href(value):
    href = str(value or "").strip()
    if re.match(r"(?i)^(https?://|mailto:|tel:)", href):
        return href
    return ""


class _RichConverter(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.out = []
        self.stack = []
        self.skip_depth = 0
        self.blocks = 0

    def _close_to(self, tag):
        if tag not in self.stack:
            return
        while self.stack:
            top = self.stack.pop()
            self.out.append("</%s>" % top)
            if top == tag:
                break

    def _open(self, tag, attrs=""):
        # A block cannot live inside <p>: close an open paragraph first.
        if tag in _RICH_BLOCK and "p" in self.stack and tag != "li":
            self._close_to("p")
        if tag in _RICH_BLOCK:
            self.blocks += 1
        self.out.append("<%s%s>" % (tag, attrs))
        self.stack.append(tag)

    def handle_starttag(self, tag, attrs):
        tag = tag.lower()
        attr = {k.lower(): (v or "") for k, v in attrs}
        if self.skip_depth or tag in _RICH_SKIP:
            if tag not in _RICH_VOID:
                self.skip_depth += 1
            return
        if tag == "br":
            self.out.append("<br>")
        elif tag == "hr":
            self._close_to("p")
            self.out.append("<hr/>")
            self.blocks += 1
        elif tag == "img":
            src = _rich_href(attr.get("src"))
            alt = attr.get("alt", "").strip()
            label = "🖼️ " + (alt or "تصویر")
            if src:
                self.out.append('<a href="%s">%s</a>' % (
                    html.escape(src, quote=True), html_escape(label)))
            elif alt:
                self.out.append(html_escape(label))
        elif tag == "a":
            href = _rich_href(attr.get("href"))
            if href:
                self._open("a", ' href="%s"' % html.escape(href, quote=True))
            else:
                self.stack.append("a-unwrap")
        elif tag in _RICH_AS_P:
            self._open("p")
            self.stack[-1] = "p"
        elif tag in _RICH_INLINE or tag in _RICH_BLOCK:
            extra = ""
            if tag in ("td", "th"):
                for name in ("colspan", "rowspan"):
                    if attr.get(name, "").isdigit():
                        extra += ' %s="%s"' % (name, attr[name])
                if attr.get("align") in ("left", "center", "right"):
                    extra += ' align="%s"' % attr["align"]
            elif tag == "ol":
                if attr.get("start", "").isdigit():
                    extra += ' start="%s"' % attr["start"]
                if attr.get("type") in ("1", "a", "A", "i", "I"):
                    extra += ' type="%s"' % attr["type"]
                if "reversed" in attr:
                    extra += " reversed"
            elif tag == "li" and attr.get("value", "").lstrip("-").isdigit():
                extra += ' value="%s"' % attr["value"]
            self._open(tag, extra)
        # unknown tags (span, font, small, ...): unwrap, keep the text

    def handle_startendtag(self, tag, attrs):
        self.handle_starttag(tag, attrs)
        if tag.lower() not in _RICH_VOID and not self.skip_depth:
            self.handle_endtag(tag)

    def handle_endtag(self, tag):
        tag = tag.lower()
        if self.skip_depth:
            if tag not in _RICH_VOID:
                self.skip_depth -= 1
            return
        if tag in _RICH_AS_P:
            tag = "p"
        if tag == "a" and "a-unwrap" in self.stack:
            while self.stack:
                if self.stack.pop() == "a-unwrap":
                    break
            return
        if tag in _RICH_INLINE or tag in _RICH_BLOCK or tag == "a":
            self._close_to(tag)

    def handle_data(self, data):
        if self.skip_depth:
            return
        if "pre" not in self.stack:
            data = re.sub(r"\s+", " ", data)
        if data.strip() or ("pre" in self.stack and data):
            self.out.append(html_escape(data))

    def result(self):
        while self.stack:
            top = self.stack.pop()
            if top != "a-unwrap":
                self.out.append("</%s>" % top)
        text = "".join(self.out)
        text = re.sub(r"<p>\s*</p>", "", text)
        text = re.sub(r"(<br>\s*){3,}", "<br><br>", text)
        return text.strip()


def email_html_to_rich(html_text):
    """Convert an email's HTML body to Rich HTML; '' when nothing usable."""
    if not html_text:
        return ""
    conv = _RichConverter()
    try:
        conv.feed(str(html_text))
        conv.close()
    except Exception:
        return ""
    if conv.blocks > 450:
        return ""
    return conv.result()


def plain_text_to_rich(text):
    paras = []
    for para in re.split(r"\n\s*\n", str(text or "").strip()):
        para = para.strip()
        if para:
            paras.append("<p>%s</p>" % html_escape(para).replace("\n", "<br>"))
    return "".join(paras)


def _part_text(part):
    try:
        return part.get_content()
    except Exception:
        try:
            payload = part.get_payload(decode=True) or b""
            charset = part.get_content_charset() or "utf-8"
            return payload.decode(charset, errors="replace")
        except Exception:
            return ""


def parse_email(raw_text):
    """
    Parse raw MIME text -> dict(subject, sender, recipient, date, text,
    attachments=[{name,size,content_type}], preview). Never raises.
    """
    result = {"subject": "", "sender": "", "recipient": "", "date": "",
              "text": "", "html": "", "attachments": [], "preview": ""}
    if not raw_text:
        return result
    try:
        msg = BytesParser(policy=policy.default).parsebytes(
            raw_text.encode("utf-8", errors="replace"))
    except Exception:
        result["text"] = str(raw_text)[:20000]
        result["preview"] = result["text"][:200]
        return result
    for key, header in (("subject", "Subject"), ("sender", "From"),
                        ("recipient", "To"), ("date", "Date")):
        try:
            result[key] = str(msg[header]) if msg[header] else ""
        except Exception:
            result[key] = ""
    plain, html_body = [], []
    try:
        parts = list(msg.walk()) if msg.is_multipart() else [msg]
    except Exception:
        parts = [msg]
    for part in parts:
        try:
            ctype = part.get_content_type()
            disposition = str(part.get("Content-Disposition") or "").lower()
            filename = part.get_filename()
            if filename or "attachment" in disposition:
                size = 0
                payload = b""
                try:
                    payload = part.get_payload(decode=True) or b""
                    size = len(payload)
                except Exception:
                    size = 0
                result["attachments"].append({
                    "name": str(filename or "attachment"),
                    "size": size, "content_type": ctype,
                    "data": payload or b""})
            elif ctype == "text/plain":
                plain.append(_part_text(part))
            elif ctype == "text/html":
                html_body.append(_part_text(part))
        except Exception:
            continue
    result["html"] = "\n".join(html_body)
    body = "\n".join(p for p in plain if p).strip()
    if not body and html_body:
        body = strip_html("\n".join(html_body))
    result["text"] = body
    result["preview"] = re.sub(r"\s+", " ", body).strip()[:200]
    return result


def human_size(n):
    n = float(n or 0)
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1024 or unit == "GB":
            return ("%.0f %s" % (n, unit)) if unit == "B" else ("%.1f %s" % (n, unit))
        n /= 1024.0
    return "%s B" % n

# ------------------------------------------------------- callback encoding
# Telegram callback_data must be <= 64 bytes: short codes + indexes only.

def cb_domain(index):        return "d:%d" % int(index)
def cb_view(email_id):       return "v:%d" % int(email_id)
def cb_delete_ask(address):  return "x:%s" % str(address).strip().lower()
def cb_delete_yes(address):  return "y:%s" % str(address).strip().lower()
def cb_address(address):     return "a:%s" % str(address).strip().lower()
def cb_address_page(page, address):
    return "p:%d:%s" % (int(page), str(address).strip().lower())
def cb_delete_email(email_id): return "del:%d" % int(email_id)
def cb_star(email_id):         return "star:%d" % int(email_id)
def cb_attachments(email_id):  return "att:%d" % int(email_id)
def cb_block(email_id):        return "blk:%d" % int(email_id)
def cb_create_random(index):   return "cr:%d" % int(index)
def cb_create_custom(index):   return "cn:%d" % int(index)

INBOX_PAGE_SIZE = 5
_FA_DIGITS = str.maketrans("0123456789", "۰۱۲۳۴۵۶۷۸۹")

def fa_digits(value):
    """123 -> '۱۲۳' for page indicators and counts in the Persian UI."""
    return str(value).translate(_FA_DIGITS)

_JALALI_MONTHS = ("فروردین", "اردیبهشت", "خرداد", "تیر", "مرداد", "شهریور",
                  "مهر", "آبان", "آذر", "دی", "بهمن", "اسفند")
# datetime.weekday(): Monday=0 .. Sunday=6
_FA_WEEKDAYS = ("دوشنبه", "سه‌شنبه", "چهارشنبه", "پنجشنبه", "جمعه", "شنبه", "یکشنبه")

def _gregorian_to_jalali(gy, gm, gd):
    """Gregorian -> Jalali (jalaali algorithm, no dependencies)."""
    g_d_m = (0, 31, 59, 90, 120, 151, 181, 212, 243, 273, 304, 334)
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
        jm = 1 + days // 31
        jd = 1 + days % 31
    else:
        jm = 7 + (days - 186) // 30
        jd = 1 + (days - 186) % 30
    return jy, jm, jd

def fa_datetime_line(iso_text):
    """'2026-12-16T18:03:00Z' -> '📅 چهارشنبه ۲۶ آذر ۱۴۰۵ - ساعت ۲۱:۳۳ تهران'.

    Tehran is UTC+3:30 year-round (no DST since 2022). Returns '' when the
    timestamp cannot be parsed, so the caller can omit the line."""
    try:
        text = str(iso_text or "").strip()
        if text.endswith("Z"):
            text = text[:-1] + "+00:00"
        moment = datetime.datetime.fromisoformat(text)
        if moment.tzinfo is None:
            moment = moment.replace(tzinfo=datetime.timezone.utc)
        tehran = moment.astimezone(
            datetime.timezone(datetime.timedelta(hours=3, minutes=30)))
        jy, jm, jd = _gregorian_to_jalali(tehran.year, tehran.month, tehran.day)
        return ("📅 %s %s %s %s - ساعت %s تهران" % (
            _FA_WEEKDAYS[tehran.weekday()], fa_digits(jd), _JALALI_MONTHS[jm - 1],
            fa_digits(jy), fa_digits(tehran.strftime("%H:%M"))))
    except Exception:
        return ""

def paginate(total, page, per_page=INBOX_PAGE_SIZE):
    """-> (page, total_pages, offset) with page clamped to range.
    Empty inbox still reports page 1 of 1 so the indicator can show."""
    try:
        total = max(0, int(total))
    except (TypeError, ValueError):
        total = 0
    per_page = max(1, int(per_page))
    total_pages = max(1, -(-total // per_page))
    try:
        page = int(page)
    except (TypeError, ValueError):
        page = 1
    page = min(max(1, page), total_pages)
    return page, total_pages, (page - 1) * per_page

def is_delete_word(text):
    """Reply text that asks to delete the replied-to email."""
    return str(text or "").strip() in ("حذف", "حذف کن")

_ADDRESS_RE = re.compile(r"^[^@\s:'\"]+@[^@\s:'\"]+$")

def valid_address(address):
    """Shape check before an address from callback_data reaches SQL."""
    return bool(_ADDRESS_RE.match(str(address or "").strip()))


def merge_inbox_addresses(rule_addresses, recipient_rows):
    """Union of bot-created addresses and D1 recipients, for the inbox
    first level. Pure helper (tested): mail addresses first by latest
    email id desc, then zero-mail addresses alphabetically. Recipients
    whose rule was deleted still appear if they have mail."""
    merged = {}
    for address in rule_addresses or []:
        address = str(address or "").strip()
        if valid_address(address):
            merged.setdefault(address.lower(),
                              {"address": address, "count": 0, "latest": 0,
                               "unread": 0})
    for row in recipient_rows or []:
        address = str((row or {}).get("recipient") or "").strip()
        if not valid_address(address):
            continue
        entry = merged.setdefault(address.lower(),
                                  {"address": address, "count": 0, "latest": 0,
                                   "unread": 0})
        try:
            entry["count"] = int(row.get("c") or 0)
        except (TypeError, ValueError):
            entry["count"] = 0
        try:
            entry["latest"] = int(row.get("m") or 0)
        except (TypeError, ValueError):
            entry["latest"] = 0
        try:
            entry["unread"] = int(row.get("u") or 0)
        except (TypeError, ValueError):
            entry["unread"] = 0
    return sorted(merged.values(),
                  key=lambda e: (0, -e["latest"], e["address"].lower())
                  if e["count"] > 0 else (1, 0, e["address"].lower()))

CB_HOME, CB_CREATE, CB_LIST, CB_INBOX, CB_CANCEL, CB_NOOP = \
    "home", "create", "list", "inbox", "cancel", "noop"
CB_SEARCH, CB_STARRED, CB_STATS, CB_AI, CB_AI_ADD = \
    "search", "starred", "stats", "ai", "aiadd"
EXPIRY_HOURS = (0, 1, 24, 720)
CB_WISP_OK = "wisp_ok"
WISPBYTE_PANEL_URL = "https://wispbyte.com/client"
WISPBYTE_CYCLE_DAYS = 14

def wispbyte_days_left(anchor, now):
    """Days left before the free host sleeps, or None outside the
    reminder window. Cycle is 14 days from anchor; reminders fire
    with 2, 1 and 0 days left (cycle days 12, 13, 14)."""
    try:
        anchor = float(anchor); now = float(now)
    except (TypeError, ValueError):
        return None
    if anchor <= 0 or now < anchor:
        return None
    elapsed_days = int((now - anchor) // 86400)
    pos = elapsed_days % WISPBYTE_CYCLE_DAYS
    if pos == 12:
        return 2
    if pos == 13:
        return 1
    if pos == 0 and elapsed_days > 0:
        return 0
    return None

def tehran_date_str(now=None):
    tz = datetime.timezone(datetime.timedelta(hours=3, minutes=30))
    dt = datetime.datetime.fromtimestamp(now or time.time(), tz)
    return dt.strftime("%Y-%m-%d")

_RESERVED_LOCAL = {"postmaster", "abuse", "admin", "webmaster", "hostmaster"}
_LOCAL_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{0,28}[a-z0-9]$")

def valid_local_part(name):
    """Custom address name: 2-30 chars, lowercase letters/digits/._-"""
    name = str(name or "").strip().lower()
    return bool(_LOCAL_RE.match(name)) and name not in _RESERVED_LOCAL

def like_pattern(query):
    """Escape a user query for SQL LIKE ... ESCAPE '\\'."""
    q = str(query or "").replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    return "%" + q + "%"


def decode_callback(data):
    """-> (action, args tuple). Unknown/malformed -> ('unknown', ())."""
    try:
        parts = str(data or "").split(":")
        head = parts[0]
        if head in (CB_HOME, CB_CREATE, CB_LIST, CB_INBOX, CB_CANCEL, CB_NOOP,
                    CB_SEARCH, CB_STARRED, CB_STATS, CB_AI, CB_AI_ADD,
                    CB_WISP_OK) \
                and len(parts) == 1:
            return head, ()
        if head == "lp" and len(parts) == 2 and int(parts[1]) >= 1:
            return "list_page", (int(parts[1]),)
        if head == "ip" and len(parts) == 2 and int(parts[1]) >= 1:
            return "inbox_page", (int(parts[1]),)
        if head == "sp" and len(parts) == 2 and int(parts[1]) >= 1:
            return "starred_page", (int(parts[1]),)
        if head == "qp" and len(parts) == 2 and int(parts[1]) >= 1:
            return "search_page", (int(parts[1]),)
        if head == "star" and len(parts) == 2:
            return "toggle_star", (int(parts[1]),)
        if head == "att" and len(parts) == 2:
            return "attachments", (int(parts[1]),)
        if head == "blk" and len(parts) == 2:
            return "toggle_block", (int(parts[1]),)
        if head in ("exp", "expc") and len(parts) == 3 \
                and int(parts[1]) >= 0 and int(parts[2]) in EXPIRY_HOURS:
            return ("create_expiry" if head == "exp"
                    else "create_custom_expiry"), (int(parts[1]), int(parts[2]))
        if head in ("bulkdel", "bulkdely", "readall") and len(parts) == 2 \
                and valid_address(parts[1]):
            return head, (parts[1].strip().lower(),)
        if head == "cr" and len(parts) == 2 and int(parts[1]) >= 0:
            return "create_random", (int(parts[1]),)
        if head == "cn" and len(parts) == 2 and int(parts[1]) >= 0:
            return "create_custom", (int(parts[1]),)
        if head == "d" and len(parts) == 2 and int(parts[1]) >= 0:
            return "domain", (int(parts[1]),)
        if head == "v" and len(parts) == 2:
            return "view", (int(parts[1]),)
        if head in ("x", "y") and len(parts) == 2 and valid_address(parts[1]):
            return ("delete_ask" if head == "x" else "delete_yes"), \
                (parts[1].strip().lower(),)
        if head == "a" and len(parts) == 2 and valid_address(parts[1]):
            return "address_inbox", (parts[1].strip().lower(), 1)
        if head == "p" and len(parts) == 3 and valid_address(parts[2]):
            page = int(parts[1])
            if page >= 1:
                return "address_inbox", (parts[2].strip().lower(), page)
        if head == "del" and len(parts) == 2:
            return "delete_email", (int(parts[1]),)
        if head in ("aimodel", "aidflt", "aitest", "aidel", "aidely", "tr") \
                and len(parts) == 2 and int(parts[1]) >= 1:
            return head, (int(parts[1]),)
        if head == "aipick" and len(parts) == 2 and int(parts[1]) >= 0:
            return "aipick", (int(parts[1]),)
        if head == "aiman" and len(parts) == 1:
            return "aiman", ()
    except Exception:
        pass
    return "unknown", ()


def callback_ok(data):
    return len(str(data).encode("utf-8")) <= 64


# ------------------------------------------------- failover (pure logic)
# Shared state lives in D1 table bot_state(key, value):
#   heartbeat_at     unix seconds of the primary's last heartbeat
#   active_mode      'primary' | 'worker'
#   last_notified_id last email id already notified to the owner

_OTP_DIGIT_MAP = str.maketrans("۰۱۲۳۴۵۶۷۸۹٠١٢٣٤٥٦٧٨٩", "01234567890123456789")
_OTP_KEYWORDS = ("code", "otp", "verification", "verify", "passcode",
                 "کد", "تایید", "تأیید", "رمز یکبار", "رمز یک‌بار")

def extract_otp_code(subject, text):
    """Verification code from subject/body, or ''. Keyword-nearby
    4-8 digit numbers first, then a standalone 6-digit number."""
    hay = ("%s\n%s" % (subject or "", (text or "")[:2000])).translate(_OTP_DIGIT_MAP)
    low = hay.lower()
    for kw in _OTP_KEYWORDS:
        start = 0
        while True:
            i = low.find(kw, start)
            if i == -1:
                break
            window = hay[max(0, i - 30):i + len(kw) + 40]
            for m in re.finditer(r"(?<!\d)(\d{4,8})(?!\d)", window):
                code = m.group(1)
                if len(code) == 4 and 1900 <= int(code) <= 2099:
                    continue
                return code
            start = i + len(kw)
    for m in re.finditer(r"(?<!\d)(\d{6})(?!\d)", hay[:500]):
        return m.group(1)
    return ""

def heartbeat_age(heartbeat_at, now):
    """Seconds since heartbeat; None/invalid heartbeat -> infinity (stale)."""
    try:
        return max(0.0, float(now) - float(heartbeat_at))
    except (TypeError, ValueError):
        return float("inf")


def is_heartbeat_stale(heartbeat_at, now, threshold):
    return heartbeat_age(heartbeat_at, now) > float(threshold)


def heartbeat_action(mode, heartbeat_at, now, threshold):
    """What the primary's heartbeat thread should do this tick.

    - 'write'   : we are the active primary -> refresh heartbeat.
    - 'reclaim' : backup is active but heartbeat is stale, meaning the
                  backup took over while we were unreachable and we are
                  back now -> delete webhook, take control again.
    - 'wait'    : backup is active and heartbeat is still fresh (it may
                  have just taken over, or our last write is recent);
                  do not fight it — if we stay alive, the heartbeat ages
                  out and a later tick reclaims. This prevents flapping
                  during a brief network blip.
    """
    if mode != "worker":
        return "write"
    if is_heartbeat_stale(heartbeat_at, now, threshold):
        return "reclaim"
    return "wait"


def should_notify(mode):
    """Only the active instance sends inbox notifications."""
    return mode != "worker"


def merge_last_notified(shared, local, max_email_id=None):
    """Merge shared (D1) and local (state.json) last-notified ids.

    First ever run (no shared key): start at MAX(emails.id) so old mail
    is skipped, but never go below a higher local value (migration from
    the pre-failover version, which only had state.json).
    Later runs: take the max of both so neither side re-notifies mail
    the other already sent.
    """
    values = []
    shared_valid = False
    for v in (shared, local):
        try:
            if v is not None:
                values.append(int(v))
                if v is shared:
                    shared_valid = True
        except (TypeError, ValueError):
            pass
    if not shared_valid and max_email_id is not None:
        try:
            values.append(int(max_email_id))
        except (TypeError, ValueError):
            pass
    return max(values) if values else 0

# ------------------------------------------------------------------ config

def load_dotenv(path=None):
    """Fallback for hosts without an environment-variables panel (e.g. some
    free panels): read KEY=VALUE lines from a .env file next to main.py.
    Real environment variables always win; the .env file is never in git."""
    if path is None:
        path = os.path.join(os.path.dirname(os.path.abspath(__file__)), ".env")
    try:
        with open(path, "r", encoding="utf-8") as fh:
            for line in fh:
                line = line.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                key, _, value = line.partition("=")
                key = key.strip()
                value = value.strip().strip('"').strip("'")
                if key and key not in os.environ:
                    os.environ[key] = value
    except OSError:
        pass


class Config:
    def __init__(self, env=None):
        if env is None:
            load_dotenv()
            env = os.environ
        self.bot_token = (env.get("BOT_TOKEN") or "").strip()
        self.owner_id = int(env.get("OWNER_ID") or 0)
        self.cf_api_token = (env.get("CF_API_TOKEN") or "").strip()
        self.cf_account_id = (env.get("CF_ACCOUNT_ID") or "").strip()
        self.cf_d1_database_id = (env.get("CF_D1_DATABASE_ID") or "").strip()
        self.worker_name = (env.get("WORKER_NAME") or "mail-bridge").strip()
        # Browser view page lives on the backup Worker; links are HMAC-signed
        # with the bot token (both sides have it, the token itself never
        # appears in the URL) and expire after 30 days.
        self.view_base_url = (env.get("VIEW_BASE_URL") or
            "https://mail-bot-backup.YOUR_SUBDOMAIN.workers.dev").strip().rstrip("/")
        # Idle-CPU guard: Wispbyte free tier stops servers for high average
        # CPU, so never poll faster than these floors even if .env says so.
        self.poll_seconds = max(30, int(env.get("POLL_SECONDS") or 30))
        # Failover (primary side). INSTANCE_NAME only labels logs/messages.
        self.instance_name = (env.get("INSTANCE_NAME") or "wispbyte").strip()
        self.heartbeat_seconds = max(30, int(env.get("HEARTBEAT_SECONDS") or 30))
        self.failover_after_seconds = max(
            30, int(env.get("FAILOVER_AFTER_SECONDS") or 90))
        raw_domains = (env.get("DOMAINS_JSON") or "{}").strip()
        try:
            parsed = json.loads(raw_domains)
        except Exception:
            parsed = {}
        # Preserve order; keep only string domain -> string zone_id pairs.
        self.domains = [(str(k).strip().lower(), str(v).strip())
                        for k, v in parsed.items() if str(k).strip() and str(v).strip()] \
            if isinstance(parsed, dict) else []

    def missing(self):
        out = []
        if not self.bot_token: out.append("BOT_TOKEN")
        if not self.owner_id: out.append("OWNER_ID")
        if not self.cf_api_token: out.append("CF_API_TOKEN")
        if not self.cf_account_id: out.append("CF_ACCOUNT_ID")
        if not self.cf_d1_database_id: out.append("CF_D1_DATABASE_ID")
        if not self.domains: out.append("DOMAINS_JSON")
        return out

# ------------------------------------------------------------- HTTP clients

class ApiError(Exception):
    def __init__(self, message, status=None):
        super().__init__(message)
        self.status = status


# Thread-local keep-alive connections (same approach as chatbot/main.py):
# every D1/Telegram call used to pay a fresh TCP+TLS handshake via urllib,
# which dominated idle CPU on the tiny free-tier vCPU. Connections are
# reused per thread and dropped on any error; a stale reused connection is
# retried once on a fresh socket, a fresh-connection failure is raised as-is
# so requests are never silently duplicated.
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
    parsed = urllib.parse.urlparse(url)
    scheme = parsed.scheme or "https"
    host = parsed.hostname
    port = parsed.port or (443 if scheme == "https" else 80)
    path = parsed.path or "/"
    if parsed.query:
        path += "?" + parsed.query
    hdrs = {"User-Agent": "email-telegram-bot/1.0",
            "Accept-Encoding": "identity",
            "Connection": "keep-alive"}
    hdrs.update(headers or {})
    if data is not None:
        hdrs["Content-Length"] = str(len(data))
    for attempt in (0, 1):
        conn, reused = _pooled_connection(scheme, host, port, timeout)
        try:
            if conn.sock is not None:
                conn.sock.settimeout(timeout)
            else:
                conn.timeout = timeout
            conn.request(method, path, body=data, headers=hdrs)
            resp = conn.getresponse()
            raw = resp.read()
            status = resp.status
            location = resp.getheader("Location") if status in (301, 302, 303, 307, 308) else None
            if resp.will_close:
                _drop_connection(scheme, host, port)
        except Exception:
            _drop_connection(scheme, host, port)
            if reused and attempt == 0:
                continue
            raise
        if location and redirects > 0:
            return _http_raw(urllib.parse.urljoin(url, location), method,
                             data, headers, timeout, redirects - 1)
        return status, raw
    raise ApiError("unreachable")  # pragma: no cover


def http_json(url, method="GET", body=None, headers=None, timeout=35):
    data = json.dumps(body).encode("utf-8") if body is not None else None
    hdrs = {"Content-Type": "application/json"}
    hdrs.update(headers or {})
    try:
        status, raw = _http_raw(url, method, data, hdrs, timeout)
    except ApiError:
        raise
    except Exception as e:
        raise ApiError(str(e))
    if status >= 400:
        detail = ""
        try:
            payload = json.loads(raw.decode("utf-8", errors="replace") or "{}")
            errs = payload.get("errors") or []
            detail = "; ".join(str(x.get("message", x)) for x in errs) or \
                str(payload.get("description") or "")
        except Exception:
            pass
        raise ApiError(detail or ("HTTP %s" % status), status=status)
    return json.loads(raw.decode("utf-8", errors="replace") or "{}")


class Telegram:
    def __init__(self, token):
        self.token = token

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

    def edit(self, chat_id, message_id, text, keyboard=None):
        payload = {"chat_id": chat_id, "message_id": message_id, "text": text,
                   "parse_mode": "HTML", "disable_web_page_preview": True}
        if keyboard is not None:
            payload["reply_markup"] = {"inline_keyboard": keyboard}
        try:
            return self.call("editMessageText", payload)
        except ApiError as e:
            if "not modified" in str(e).lower():
                return None  # double-tap: screen already shows this
            return self.send(chat_id, text, keyboard)

    def send_document(self, chat_id, filename, data, content_type=None):
        """Multipart sendDocument (stdlib only)."""
        boundary = "----museBoundary7MA4YWxkTrZu0gW"
        safe_name = re.sub(r'[\x00-\x1f\x7f"\\/]', "_",
                           str(filename or "attachment"))[:120] or "attachment"
        head = ("--%s\r\nContent-Disposition: form-data; name=\"chat_id\"\r\n\r\n%s\r\n"
                "--%s\r\nContent-Disposition: form-data; name=\"document\"; filename=\"%s\"\r\n"
                "Content-Type: %s\r\n\r\n"
                % (boundary, chat_id, boundary, safe_name,
                   content_type or "application/octet-stream")).encode("utf-8")
        body = head + (data or b"") + ("\r\n--%s--\r\n" % boundary).encode("utf-8")
        url = TELEGRAM_API.format(token=self.token, method="sendDocument")
        _status, raw = _http_raw(
            url, "POST", body,
            {"Content-Type": "multipart/form-data; boundary=%s" % boundary}, 60)
        payload = json.loads(raw.decode("utf-8", "replace"))
        if not payload.get("ok"):
            raise ApiError(str(payload.get("description") or "Telegram API error"))
        return payload.get("result")

    def answer(self, callback_id, text=None):
        payload = {"callback_query_id": callback_id}
        if text:
            payload["text"] = text[:200]
        try:
            self.call("answerCallbackQuery", payload, timeout=15)
        except Exception:
            pass


class Cloudflare:
    def __init__(self, cfg):
        self.cfg = cfg
        self.headers = {"Authorization": "Bearer " + cfg.cf_api_token}

    def call(self, path, method="GET", body=None):
        data = http_json(CLOUDFLARE_API + path, method=method, body=body,
                         headers=self.headers)
        if not data.get("success", True):
            errs = data.get("errors") or []
            raise ApiError("; ".join(str(x.get("message", x)) for x in errs)
                           or "Cloudflare API error")
        return data

    # --- Email Routing rules ---
    def list_rules(self, zone_id):
        rules, page = [], 1
        while True:
            q = urllib.parse.urlencode({"page": page, "per_page": 50})
            data = self.call("/zones/%s/email/routing/rules?%s" % (zone_id, q))
            batch = data.get("result") or []
            rules.extend(batch)
            info = data.get("result_info") or {}
            total_pages = int(info.get("total_pages") or 1)
            if page >= total_pages or not batch:
                return rules
            page += 1

    def create_rule(self, zone_id, address):
        body = {"name": "tg-bot:" + address, "enabled": True,
                "matchers": [{"type": "literal", "field": "to", "value": address}],
                "actions": [{"type": "worker", "value": [self.cfg.worker_name]}]}
        return self.call("/zones/%s/email/routing/rules" % zone_id,
                         method="POST", body=body).get("result") or {}

    def delete_rule(self, zone_id, rule_id):
        return self.call("/zones/%s/email/routing/rules/%s" % (zone_id, rule_id),
                         method="DELETE")

    # --- D1 ---
    def d1_query(self, sql, params=None):
        path = "/accounts/%s/d1/database/%s/query" % (
            self.cfg.cf_account_id, self.cfg.cf_d1_database_id)
        data = self.call(path, method="POST",
                         body={"sql": sql, "params": params or []})
        result = data.get("result") or []
        if result and isinstance(result, list):
            return result[0].get("results") or []
        return []


# --------------------------------------------------------------------- bot

def main_keyboard():
    return [
        [{"text": "📥 صندوق ورودی", "callback_data": CB_INBOX}],
        [{"text": "📧 ساخت ایمیل جدید", "callback_data": CB_CREATE}],
        [{"text": "🗑️ ایمیل‌های من (حذف)", "callback_data": CB_LIST}],
        [{"text": "🔎 جست‌وجو", "callback_data": CB_SEARCH},
         {"text": "⭐ ستاره‌دارها", "callback_data": CB_STARRED}],
        [{"text": "📊 آمار", "callback_data": CB_STATS},
         {"text": "🤖 هوش مصنوعی", "callback_data": CB_AI}],
    ]


def back_keyboard():
    return [[{"text": "⬅️ بازگشت", "callback_data": CB_HOME}]]


VIEW_LINK_TTL = 30 * 86400

def view_url(cfg, email_id, exp=None):
    exp = int(exp if exp is not None else time.time() + VIEW_LINK_TTL)
    sig = hmac.new(cfg.bot_token.encode("utf-8"),
                   ("view:%d:%d" % (int(email_id), exp)).encode("utf-8"),
                   hashlib.sha256).hexdigest()
    return "%s/view/%d?exp=%d&sig=%s" % (cfg.view_base_url, int(email_id), exp, sig)


def rule_address(rule):
    for m in rule.get("matchers") or []:
        if m.get("field") == "to" and m.get("value"):
            return str(m["value"])
    name = str(rule.get("name") or "")
    return name[len("tg-bot:"):] if name.startswith("tg-bot:") else name


def is_bot_rule(rule, worker_name):
    if str(rule.get("name") or "").startswith("tg-bot:"):
        return True
    for a in rule.get("actions") or []:
        if a.get("type") == "worker" and worker_name in (a.get("value") or []):
            return True
    return False


def _clip(text, limit):
    text = str(text or "")
    return text if len(text) <= limit else text[:limit - 1] + "…"

ADDRESS_PAGE_SIZE = 10

def page_nav_rows(page, total_pages, prefix):
    """Disabled page indicator + prev/next, shared by address lists."""
    rows = [[{"text": "%s از %s" % (fa_digits(page), fa_digits(total_pages)),
              "disabled": {}}]]
    nav = []
    if page > 1:
        nav.append({"text": "⬅️ صفحه قبل",
                    "callback_data": "%s:%d" % (prefix, page - 1)})
    if page < total_pages:
        nav.append({"text": "صفحه بعد ➡️",
                    "callback_data": "%s:%d" % (prefix, page + 1)})
    if nav:
        rows.append(nav)
    return rows


def email_list_label(row):
    subject = _clip(row.get("subject") or "(بدون موضوع)", 32)
    sender = _clip(row.get("sender") or "", 22)
    icon = "✉️" if row.get("is_read") else "🔵"
    star = "⭐ " if row.get("is_starred") else ""
    return "%s %s%s — %s" % (icon, star, subject, sender)


class Bot:
    def __init__(self, cfg):
        self.cfg = cfg
        self.tg = Telegram(cfg.bot_token)
        self.cf = Cloudflare(cfg)
        self.offset = 0
        self.state_lock = threading.Lock()
        self.last_seen_id = self._load_state()
        # Schema ensures run once per process (they used to fire on every
        # heartbeat/inbox cycle: several extra D1 calls a minute, forever).
        self._ensured = set()
        self._ensure_lock = threading.Lock()

    # ----- state (last_seen_id) -----
    def _load_state(self):
        try:
            with open(STATE_PATH, "r", encoding="utf-8") as f:
                return int(json.load(f).get("last_seen_id"))
        except Exception:
            return None  # first run / read-only / reset -> set to MAX(id)

    def _save_state(self):
        try:
            with open(STATE_PATH, "w", encoding="utf-8") as f:
                json.dump({"last_seen_id": self.last_seen_id}, f)
        except Exception:
            pass  # tolerate read-only filesystems (Wispbyte resets anyway)

    # ----- shared failover state (D1 bot_state) -----
    def _ensure_once(self, name, fn):
        with self._ensure_lock:
            if name in self._ensured:
                return
            fn()  # only marked done on success, so failures retry next cycle
            self._ensured.add(name)

    def ensure_bot_state_table(self):
        self._ensure_once("bot_state", lambda: self.cf.d1_query(
            "CREATE TABLE IF NOT EXISTS bot_state "
            "(key TEXT PRIMARY KEY, value TEXT NOT NULL)"))

    def get_bot_state(self):
        rows = self.cf.d1_query("SELECT key, value FROM bot_state")
        return {str(r.get("key")): r.get("value") for r in rows}

    def set_bot_state(self, key, value):
        self.cf.d1_query(
            "INSERT INTO bot_state (key, value) VALUES (?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            [str(key), str(value)])

    def ensure_bot_messages_table(self):
        self._ensure_once("bot_messages", lambda: self.cf.d1_query(
            "CREATE TABLE IF NOT EXISTS bot_messages ("
            "chat_id INTEGER NOT NULL, message_id INTEGER NOT NULL, "
            "email_id INTEGER NOT NULL, created_at TEXT NOT NULL DEFAULT '', "
            "PRIMARY KEY (chat_id, message_id))"))

    def ensure_email_columns(self):
        self._ensure_once("email_columns", self._ensure_email_columns)

    def _ensure_email_columns(self):
        """Add is_read/is_starred if missing (once per process)."""
        try:
            cols = {str(r.get("name")) for r in
                    self.cf.d1_query("PRAGMA table_info(emails)")}
            for col in ("is_read", "is_starred"):
                if col not in cols:
                    self.cf.d1_query(
                        "ALTER TABLE emails ADD COLUMN %s "
                        "INTEGER NOT NULL DEFAULT 0" % col)
        except Exception as e:
            print("ensure_email_columns failed: %s" % e)

    def ensure_addresses(self):
        self._ensure_once("addresses", self._ensure_addresses)

    def _ensure_addresses(self):
        """Address registry (catch-all mode: unlimited addresses).

        Cloudflare caps routing rules at 200 per domain, so addresses
        live in D1 instead: catch-all sends every address to the email
        Worker, which only accepts registered ones. First run imports
        existing rule addresses + past recipients."""
        self.cf.d1_query(
            "CREATE TABLE IF NOT EXISTS addresses "
            "(address TEXT PRIMARY KEY, created_at TEXT NOT NULL DEFAULT '')")
        cols = {str(r.get("name")) for r in
                self.cf.d1_query("PRAGMA table_info(addresses)")}
        if "expires_at" not in cols:
            self.cf.d1_query(
                "ALTER TABLE addresses ADD COLUMN expires_at INTEGER")
        if self.get_bot_state().get("addresses_imported"):
            return
        rows = self.cf.d1_query("SELECT COUNT(*) AS c FROM addresses")
        if rows and int(rows[0].get("c") or 0) > 0:
            self.set_bot_state("addresses_imported", "1")
            return
        found = set()
        try:
            for _zi, _d, rule in self.collect_my_rules():
                addr = rule_address(rule).strip().lower()
                if valid_address(addr):
                    found.add(addr)
        except Exception as e:
            print("address migration from rules failed: %s" % e)
        try:
            for r in self.cf.d1_query(
                    "SELECT DISTINCT recipient FROM emails"):
                addr = str(r.get("recipient") or "").strip().lower()
                if valid_address(addr):
                    found.add(addr)
        except Exception:
            pass
        for addr in sorted(found):
            self.cf.d1_query(
                "INSERT OR IGNORE INTO addresses (address, created_at) "
                "VALUES (?, ?)",
                [addr, time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())])
        self.set_bot_state("addresses_imported", "1")

    def address_exists(self, address):
        rows = self.cf.d1_query(
            "SELECT 1 AS x FROM addresses WHERE lower(address) = lower(?)",
            [address])
        return bool(rows)

    # ----- pending input (search query / custom name), shared via D1
    # so it survives failover to the backup Worker and back. -----
    def set_pending(self, action):
        self.ensure_bot_state_table()
        self.set_bot_state("pending_action", action)
        self.set_bot_state("pending_at", int(time.time()))

    def take_pending(self):
        try:
            state = self.get_bot_state()
            action = state.get("pending_action") or ""
            at = float(state.get("pending_at") or 0)
            if action and time.time() - at <= 600:
                self.set_bot_state("pending_action", "")
                return action
        except Exception as e:
            print("take_pending failed: %s" % e)
        return ""

    def record_bot_message(self, chat_id, sent, email_id):
        """Map a sent Telegram message to its email, so replying «حذف»
        to that message can delete the email. Best-effort: a failure
        here must never break sending/notifying."""
        try:
            message_id = int((sent or {}).get("message_id"))
            self.ensure_bot_messages_table()
            self.cf.d1_query(
                "INSERT OR REPLACE INTO bot_messages "
                "(chat_id, message_id, email_id, created_at) VALUES (?, ?, ?, ?)",
                [int(chat_id), message_id, int(email_id),
                 time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())])
        except Exception as e:
            print("record_bot_message failed: %s" % e)

    def write_heartbeat(self):
        self.set_bot_state("heartbeat_at", int(time.time()))

    def reclaim_primary(self, reason=""):
        """Take control back from the backup Worker.

        Order matters: delete the webhook first (so getUpdates polling
        works again), then mark ourselves active and heartbeat. Pending
        updates are kept (drop_pending_updates=false) so commands sent
        during the outage are not lost.
        """
        previous_mode = None
        try:
            previous_mode = self.get_bot_state().get("active_mode")
        except Exception:
            pass
        self.tg.call("deleteWebhook", {"drop_pending_updates": False}, timeout=20)
        self.set_bot_state("active_mode", "primary")
        self.write_heartbeat()
        print("failover: primary (%s) reclaimed control (%s)"
              % (self.cfg.instance_name, reason or "startup"))
        if previous_mode == "worker":
            try:
                self.tg.send(self.cfg.owner_id,
                             "✅ سرور اصلی برگشت؛ ربات دوباره روی سرور اصلی "
                             "(%s) فعال شد و ربات پشتیبان کنار رفت."
                             % html_escape(self.cfg.instance_name),
                             main_keyboard())
            except Exception as e:
                print("handback message failed: %s" % e)

    def heartbeat_loop(self):
        while True:
            try:
                self.ensure_bot_state_table()
                state = self.get_bot_state()
                action = heartbeat_action(
                    state.get("active_mode"), state.get("heartbeat_at"),
                    time.time(), self.cfg.failover_after_seconds)
                if action == "write":
                    if state.get("active_mode") != "primary":
                        self.set_bot_state("active_mode", "primary")
                    self.write_heartbeat()
                elif action == "reclaim":
                    self.reclaim_primary("heartbeat stale while backup active")
                # 'wait': backup legitimately active; do not fight it.
            except Exception as e:
                print("heartbeat error: %s" % e)
            time.sleep(self.cfg.heartbeat_seconds)

    # ----- screens -----
    def show_home(self, chat_id, message_id=None):
        text = ("سلام 👋\nبه ربات ایمیل دامنه‌هایت خوش آمدی.\n"
                "ایمیل‌های ورودی همین‌جا به تو اطلاع داده می‌شوند.\n\nیکی را انتخاب کن:")
        if message_id:
            self.tg.edit(chat_id, message_id, text, main_keyboard())
        else:
            self.tg.send(chat_id, text, main_keyboard())

    def show_domains(self, chat_id, message_id):
        rows = [[{"text": "🌐 " + d, "callback_data": cb_domain(i)}]
                for i, (d, _z) in enumerate(self.cfg.domains)]
        rows.append([{"text": "⬅️ بازگشت", "callback_data": CB_HOME}])
        self.tg.edit(chat_id, message_id,
                     "یکی را برای ساخت ایمیل انتخاب کن:", rows)

    def show_create_choice(self, chat_id, message_id, domain_index):
        if not (0 <= domain_index < len(self.cfg.domains)):
            self.tg.send(chat_id, "⚠️ دامنه نامعتبر است.", back_keyboard())
            return
        domain = self.cfg.domains[domain_index][0]
        rows = [[{"text": "🎲 اسم تصادفی",
                  "callback_data": cb_create_random(domain_index)}],
                [{"text": "✏️ اسم دلخواه",
                  "callback_data": cb_create_custom(domain_index)}],
                [{"text": "⬅️ بازگشت", "callback_data": CB_CREATE}]]
        self.tg.edit(chat_id, message_id,
                     "برای دامنه <code>%s</code> اسم آدرس چطور باشد؟"
                     % html_escape(domain), rows)

    def ask_custom_name(self, chat_id, message_id, domain_index):
        if not (0 <= domain_index < len(self.cfg.domains)):
            self.tg.send(chat_id, "⚠️ دامنه نامعتبر است.", back_keyboard())
            return
        domain = self.cfg.domains[domain_index][0]
        self.set_pending("custom:%d" % domain_index)
        self.tg.edit(chat_id, message_id,
                     "✏️ اسم دلخواه را بفرست تا آدرس ساخته شود:\n"
                     "<code>اسم@%s</code>\n\n"
                     "قوانین: حروف کوچک انگلیسی، عدد، نقطه، خط تیره و "
                     "آندرلاین؛ بین ۲ تا ۳۰ کاراکتر.\nمثال: <code>shop</code>"
                     % html_escape(domain), back_keyboard())

    def show_expiry_choice(self, chat_id, message_id, domain_index, custom):
        prefix = "expc" if custom else "exp"
        rows = [
            [{"text": "♾️ بدون انقضا",
              "callback_data": "%s:%d:0" % (prefix, domain_index)}],
            [{"text": "⏳ یک ساعت",
              "callback_data": "%s:%d:1" % (prefix, domain_index)},
             {"text": "📅 یک روز",
              "callback_data": "%s:%d:24" % (prefix, domain_index)},
             {"text": "🗓️ یک ماه",
              "callback_data": "%s:%d:720" % (prefix, domain_index)}],
            [{"text": "⬅️ بازگشت", "callback_data": CB_CREATE}],
        ]
        text = "⏳ انقضای آدرس چقدر باشد؟\nپیش‌فرض: بدون انقضا ♾️"
        if message_id:
            self.tg.edit(chat_id, message_id, text, rows)
        else:
            self.tg.send(chat_id, text, rows)

    def create_custom_email(self, chat_id, domain_index, name):
        domain, zone_id = self.cfg.domains[domain_index]
        name = str(name or "").strip().lower()
        if not valid_local_part(name):
            self.set_pending("custom:%d" % domain_index)
            self.tg.send(chat_id,
                         "⚠️ این اسم معتبر نیست. فقط حروف کوچک انگلیسی، عدد، "
                         "نقطه، خط تیره و آندرلاین، بین ۲ تا ۳۰ کاراکتر.\n"
                         "دوباره بفرست:", back_keyboard())
            return
        address = "%s@%s" % (name, domain)
        self.ensure_addresses()
        if self.address_exists(address):
            self.set_pending("custom:%d" % domain_index)
            self.tg.send(chat_id,
                         "⚠️ آدرس <code>%s</code> قبلاً ساخته شده است.\n"
                         "اسم دیگری بفرست:" % html_escape(address),
                         back_keyboard())
            return
        self.set_bot_state("pending_custom_name",
                           "%s|%d|%d" % (name, domain_index, int(time.time())))
        self.show_expiry_choice(chat_id, None, domain_index, custom=True)

    def create_email(self, chat_id, domain_index, fixed_address=None,
                     expiry_hours=0):
        if not (0 <= domain_index < len(self.cfg.domains)):
            self.tg.send(chat_id, "⚠️ دامنه نامعتبر است.", back_keyboard())
            return
        domain, _zone_id = self.cfg.domains[domain_index]
        last_error = None
        for _attempt in range(5):
            address = fixed_address or "%s@%s" % (random_local_part(), domain)
            try:
                self.ensure_addresses()
                if self.address_exists(address):
                    if fixed_address:
                        raise ApiError("این آدرس قبلاً ساخته شده است")
                    continue  # random name taken -> try another
                expires_at = (int(time.time()) + expiry_hours * 3600
                              if expiry_hours else None)
                self.cf.d1_query(
                    "INSERT INTO addresses (address, created_at, expires_at) "
                    "VALUES (?, ?, ?)",
                    [address,
                     time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                     expires_at])
            except Exception as e:
                last_error = e
                break
            keyboard = [
                [{"text": "📋 کپی ایمیل", "copy_text": {"text": address}}],
                [{"text": "📧 ساخت یکی دیگر", "callback_data": CB_CREATE},
                 {"text": "⬅️ بازگشت", "callback_data": CB_HOME}],
            ]
            expiry_line = ""
            if expiry_hours:
                iso = time.strftime(
                    "%Y-%m-%dT%H:%M:%SZ",
                    time.gmtime(time.time() + expiry_hours * 3600))
                expiry_line = "\n⏳ انقضا: %s" % fa_datetime_line(iso)
            self.tg.send(chat_id,
                         "✅ ایمیل جدید ساخته شد:\n\n<code>%s</code>%s\n\n"
                         "روی آدرس بزن تا کپی شود. هر ایمیلی به این آدرس بیاید، "
                         "همین‌جا در تلگرام به تو اطلاع داده می‌شود."
                         % (html_escape(address), expiry_line), keyboard)
            return
        self.tg.send(chat_id,
                     "⚠️ ساخت ایمیل ناموفق بود.\n<code>%s</code>\n"
                     "دسترسی توکن کلادفلر به دیتابیس را بررسی کن."
                     % html_escape(str(last_error or "خطای نامشخص")), back_keyboard())

    def collect_my_rules(self):
        """-> [(zone_index, domain, rule)] for bot-created rules across zones."""
        out = []
        for zi, (domain, zone_id) in enumerate(self.cfg.domains):
            for rule in self.cf.list_rules(zone_id):
                if is_bot_rule(rule, self.cfg.worker_name) and rule.get("id"):
                    out.append((zi, domain, rule))
        return out

    def show_my_emails(self, chat_id, message_id, page=1):
        try:
            self.ensure_addresses()
            count_rows = self.cf.d1_query(
                "SELECT COUNT(*) AS c FROM addresses")
            total = int(count_rows[0].get("c") or 0) if count_rows else 0
            page, total_pages, offset = paginate(total, page, ADDRESS_PAGE_SIZE)
            items = self.cf.d1_query(
                "SELECT address, expires_at FROM addresses ORDER BY address "
                "LIMIT ? OFFSET ?", [ADDRESS_PAGE_SIZE, offset])
        except Exception as e:
            self.tg.edit(chat_id, message_id,
                         "⚠️ گرفتن فهرست ایمیل‌ها ناموفق بود:\n<code>%s</code>"
                         % html_escape(str(e)), back_keyboard())
            return
        if not total:
            self.tg.edit(chat_id, message_id,
                         "هنوز ایمیلی نساخته‌ای.\nاز «📧 ساخت ایمیل جدید» شروع کن.",
                         back_keyboard())
            return
        rows = []
        for item in items:
            address = str(item.get("address") or "")
            data = cb_delete_ask(address)
            if callback_ok(data):
                label = "🗑️ " + address
                if item.get("expires_at"):
                    label += " ⏳"
                rows.append([{"text": label, "callback_data": data}])
        rows.extend(page_nav_rows(page, total_pages, "lp"))
        rows.append([{"text": "⬅️ بازگشت", "callback_data": CB_HOME}])
        self.tg.edit(chat_id, message_id,
                     "ایمیل‌های تو (%s آدرس):\nبرای حذف، روی هرکدام بزن:"
                     % fa_digits(total), rows)

    def ask_delete(self, chat_id, message_id, address):
        rows = [[{"text": "✅ بله، حذف شود", "callback_data": cb_delete_yes(address)},
                 {"text": "❌ نه", "callback_data": CB_LIST}]]
        self.tg.edit(chat_id, message_id,
                     "<code>%s</code> حذف شود؟\n"
                     "ایمیل‌های قبلی این آدرس در صندوق می‌مانند، ولی ایمیل "
                     "جدیدی به آن نمی‌رسد." % html_escape(address), rows)

    def do_delete(self, chat_id, message_id, address):
        try:
            self.ensure_addresses()
            self.cf.d1_query(
                "DELETE FROM addresses WHERE lower(address) = lower(?)",
                [address])
            self.tg.edit(chat_id, message_id, "✅ ایمیل حذف شد.", back_keyboard())
        except Exception as e:
            self.tg.edit(chat_id, message_id,
                         "⚠️ حذف ناموفق بود:\n<code>%s</code>" % html_escape(str(e)),
                         back_keyboard())

    # ----- inbox -----
    def show_inbox(self, chat_id, message_id, page=1):
        """First level: one button per address, so mail is not mixed."""
        warnings = []
        rule_addresses = []
        try:
            self.ensure_addresses()
            rule_addresses = [str(r.get("address") or "") for r in
                              self.cf.d1_query("SELECT address FROM addresses")]
        except Exception as e:
            warnings.append("⚠️ گرفتن فهرست آدرس‌های ساخته‌شده ناموفق بود: %s" % e)
        recipient_rows = []
        try:
            recipient_rows = self.cf.d1_query(
                "SELECT recipient, COUNT(*) AS c, MAX(id) AS m, "
                "SUM(CASE WHEN is_read = 0 THEN 1 ELSE 0 END) AS u "
                "FROM emails GROUP BY recipient")
        except Exception as e:
            warnings.append("⚠️ خواندن ایمیل‌های دریافتی ناموفق بود: %s" % e)
        entries = merge_inbox_addresses(rule_addresses, recipient_rows)
        page, total_pages, offset = paginate(len(entries), page,
                                             ADDRESS_PAGE_SIZE)
        rows = []
        for entry in entries[offset:offset + ADDRESS_PAGE_SIZE]:
            data = cb_address(entry["address"])
            if callback_ok(data):
                label = "📬 %s (%d)" % (entry["address"], entry["count"])
                if entry.get("unread"):
                    label += " 🔵%d" % entry["unread"]
                rows.append([{"text": label, "callback_data": data}])
        if entries:
            rows.extend(page_nav_rows(page, total_pages, "ip"))
        rows.append([{"text": "⬅️ بازگشت", "callback_data": CB_HOME}])
        if not entries:
            text = ("📥 صندوق ورودی\nهنوز آدرسی نداری؛ اول از "
                    "«📧 ساخت ایمیل جدید» یک آدرس بساز.")
        else:
            text = ("📥 صندوق ورودی (%s آدرس)\n"
                    "یک آدرس را انتخاب کن تا ایمیل‌هایش را ببینی:"
                    % fa_digits(len(entries)))
        if warnings:
            text += "\n\n" + "\n".join(html_escape(w) for w in warnings)
        self.tg.edit(chat_id, message_id, text, rows)

    def show_address_inbox(self, chat_id, message_id, address, page=1):
        """Second level: one address's emails, 5 per page."""
        back_rows = [[{"text": "⬅️ بازگشت", "callback_data": CB_INBOX},
                      {"text": "🏠 منوی اصلی", "callback_data": CB_HOME}]]
        if not valid_address(address):
            self.tg.edit(chat_id, message_id, "⚠️ آدرس نامعتبر است.", back_rows)
            return
        address = address.strip().lower()
        try:
            count_rows = self.cf.d1_query(
                "SELECT COUNT(*) AS c FROM emails "
                "WHERE lower(recipient) = lower(?)", [address])
            total = int(count_rows[0].get("c") or 0) if count_rows else 0
            page, total_pages, offset = paginate(total, page)
            rows_db = self.cf.d1_query(
                "SELECT id, received_at, sender, recipient, subject, "
                "is_read, is_starred FROM emails "
                "WHERE lower(recipient) = lower(?) ORDER BY id DESC "
                "LIMIT ? OFFSET ?", [address, INBOX_PAGE_SIZE, offset])
        except ApiError as e:
            self.tg.edit(chat_id, message_id,
                         "⚠️ خواندن صندوق این آدرس ناموفق بود:\n<code>%s</code>"
                         % html_escape(str(e)), back_rows)
            return
        rows = []
        for r in rows_db:
            rows.append([{"text": email_list_label(r),
                          "callback_data": cb_view(r["id"])}])
        # Disabled-looking page indicator: alone in its own row, centered.
        # Bot API 10.3+ DisabledButton: truly disabled, no callback.
        rows.append([{"text": "%s از %s" % (fa_digits(page), fa_digits(total_pages)),
                          "disabled": {}}])
        nav = []
        if page > 1:
            data = cb_address_page(page - 1, address)
            if callback_ok(data):
                nav.append({"text": "⬅️ صفحه قبل", "callback_data": data})
        if page < total_pages:
            data = cb_address_page(page + 1, address)
            if callback_ok(data):
                nav.append({"text": "صفحه بعد ➡️", "callback_data": data})
        if nav:
            rows.append(nav)
        if total and callback_ok("bulkdel:" + address):
            rows.append([
                {"text": "🧺 حذف همه ایمیل‌ها",
                 "callback_data": "bulkdel:" + address},
                {"text": "✉️ خوانده‌شده همه",
                 "callback_data": "readall:" + address}])
        rows.extend(back_rows)
        if not rows_db:
            text = ("📬 <code>%s</code>\nبرای این آدرس هنوز ایمیلی نیامده است."
                    % html_escape(address))
        else:
            text = ("📬 <code>%s</code>\n%s ایمیل — برای خواندن روی هرکدام بزن:"
                    % (html_escape(address), fa_digits(total)))
        self.tg.edit(chat_id, message_id, text, rows)

    def show_email_list(self, chat_id, message_id, title, where, params,
                        page, page_prefix, empty_text):
        """Paged email list (search results / starred), 5 per page."""
        try:
            count_rows = self.cf.d1_query(
                "SELECT COUNT(*) AS c FROM emails WHERE " + where, params)
            total = int(count_rows[0].get("c") or 0) if count_rows else 0
            page, total_pages, offset = paginate(total, page)
            rows_db = self.cf.d1_query(
                "SELECT id, received_at, sender, recipient, subject, "
                "is_read, is_starred FROM emails WHERE " + where +
                " ORDER BY id DESC LIMIT ? OFFSET ?",
                list(params) + [INBOX_PAGE_SIZE, offset])
        except ApiError as e:
            self.tg.edit(chat_id, message_id,
                         "⚠️ خواندن ایمیل‌ها ناموفق بود:\n<code>%s</code>"
                         % html_escape(str(e)), back_keyboard())
            return
        rows = [[{"text": email_list_label(r),
                  "callback_data": cb_view(r["id"])}] for r in rows_db]
        rows.append([{"text": "%s از %s" % (fa_digits(page), fa_digits(total_pages)),
                      "disabled": {}}])
        nav = []
        if page > 1:
            nav.append({"text": "⬅️ صفحه قبل",
                        "callback_data": "%s:%d" % (page_prefix, page - 1)})
        if page < total_pages:
            nav.append({"text": "صفحه بعد ➡️",
                        "callback_data": "%s:%d" % (page_prefix, page + 1)})
        if nav:
            rows.append(nav)
        rows.append([{"text": "⬅️ بازگشت", "callback_data": CB_HOME}])
        text = (title + "\n%s ایمیل — برای خواندن روی هرکدام بزن:"
                % fa_digits(total)) if rows_db else empty_text
        if message_id:
            self.tg.edit(chat_id, message_id, text, rows)
        else:
            self.tg.send(chat_id, text, rows)

    def ask_search(self, chat_id, message_id):
        self.set_pending("search")
        self.tg.edit(chat_id, message_id,
                     "🔎 کلمه یا عبارت جست‌وجو را بفرست:\n"
                     "(در موضوع، فرستنده، آدرس و متن ایمیل‌ها می‌گردد)",
                     back_keyboard())

    def run_search(self, chat_id, query, page=1, message_id=None):
        query = str(query or "").strip()[:100]
        if not query:
            self.tg.send(chat_id, "⚠️ عبارت جست‌وجو خالی است.", back_keyboard())
            return
        self.set_bot_state("last_search", query)
        pat = like_pattern(query)
        where = ("(subject LIKE ? ESCAPE '\\' OR sender LIKE ? ESCAPE '\\' "
                 "OR recipient LIKE ? ESCAPE '\\' "
                 "OR raw_text LIKE ? ESCAPE '\\')")
        self.show_email_list(
            chat_id, message_id,
            "🔎 نتایج جست‌وجو برای «%s»" % html_escape(query),
            where, [pat, pat, pat, pat], page, "qp",
            "🔎 برای «%s» ایمیلی پیدا نشد." % html_escape(query))

    def show_starred(self, chat_id, message_id, page=1):
        self.show_email_list(
            chat_id, message_id, "⭐ ایمیل‌های ستاره‌دار",
            "is_starred = 1", [], page, "sp",
            "⭐ هنوز ایمیل ستاره‌داری نداری.\n"
            "از داخل هر ایمیل با دکمه «ستاره‌دار کن» اضافه کن.")

    def toggle_star(self, chat_id, email_id):
        try:
            rows_db = self.cf.d1_query(
                "SELECT is_starred FROM emails WHERE id = ?", [int(email_id)])
            if not rows_db:
                self.tg.send(chat_id, "⚠️ این ایمیل پیدا نشد.", back_keyboard())
                return
            new_value = 0 if rows_db[0].get("is_starred") else 1
            self.cf.d1_query("UPDATE emails SET is_starred = ? WHERE id = ?",
                             [new_value, int(email_id)])
        except Exception as e:
            self.tg.send(chat_id, "⚠️ ناموفق بود:\n<code>%s</code>"
                         % html_escape(str(e)), back_keyboard())
            return
        self.tg.send(chat_id,
                     "⭐ ستاره‌دار شد." if new_value else "☆ ستاره برداشته شد.",
                     [[{"text": "⭐ ستاره‌دارها", "callback_data": CB_STARRED},
                       {"text": "⬅️ بازگشت", "callback_data": CB_HOME}]])

    def send_attachments(self, chat_id, email_id):
        try:
            rows_db = self.cf.d1_query(
                "SELECT raw_text FROM emails WHERE id = ?", [int(email_id)])
        except ApiError as e:
            self.tg.send(chat_id, "⚠️ خواندن ایمیل ناموفق بود:\n<code>%s</code>"
                         % html_escape(str(e)), back_keyboard())
            return
        if not rows_db:
            self.tg.send(chat_id, "⚠️ این ایمیل پیدا نشد.", back_keyboard())
            return
        attachments = parse_email(rows_db[0].get("raw_text") or "")["attachments"]
        sent = 0
        for a in attachments[:10]:
            data = a.get("data") or b""
            if not data or len(data) > 20 * 1024 * 1024:
                continue
            try:
                self.tg.send_document(chat_id, a["name"], data,
                                      a.get("content_type"))
                sent += 1
            except Exception as e:
                print("send_document failed: %s" % e)
        if not sent:
            self.tg.send(chat_id,
                         "📎 پیوست قابل دانلودی در این ایمیل نیست.\n"
                         "نسخه کامل در جیمیلِ فورواردشده است.",
                         back_keyboard())

    def format_email(self, row):
        parsed = parse_email(row.get("raw_text") or "")
        subject = parsed["subject"] or row.get("subject") or "(بدون موضوع)"
        sender = parsed["sender"] or row.get("sender") or ""
        recipient = parsed["recipient"] or row.get("recipient") or ""
        fa_line = fa_datetime_line(row.get("received_at"))
        head = ("✉️ <b>%s</b>\nاز: <code>%s</code>\nبه: <code>%s</code>\nزمان: %s\n%s"
                % (html_escape(subject), html_escape(sender),
                   html_escape(recipient), html_escape(row.get("received_at") or ""),
                   (fa_line + "\n") if fa_line else ""))
        body = parsed["text"] or "(متن قابل خواندنی در این ایمیل پیدا نشد)"
        text = head + "\n" + html_escape(body)
        if parsed["attachments"]:
            lines = ["\n\n📎 پیوست‌ها:"]
            for a in parsed["attachments"]:
                lines.append("• %s (%s, %s)" % (html_escape(a["name"]),
                                                 human_size(a["size"]),
                                                 html_escape(a["content_type"])))
            lines.append("(برای دانلود، دکمه «📎 دانلود پیوست‌ها» را بزن.)")
            text += "\n".join(lines)
        return text

    def format_email_rich(self, row):
        """Rich HTML for sendRichMessage, or '' to fall back to plain chunks."""
        parsed = parse_email(row.get("raw_text") or "")
        subject = parsed["subject"] or row.get("subject") or "(بدون موضوع)"
        sender = parsed["sender"] or row.get("sender") or ""
        recipient = parsed["recipient"] or row.get("recipient") or ""
        fa_line = fa_datetime_line(row.get("received_at"))
        meta = ["از: <code>%s</code>" % html_escape(sender),
                "به: <code>%s</code>" % html_escape(recipient),
                "زمان: %s" % html_escape(row.get("received_at") or "")]
        if fa_line:
            meta.append(html_escape(fa_line))
        parts = ["<h2>✉️ %s</h2>" % html_escape(subject),
                 "<p>%s</p>" % "<br>".join(meta), "<hr/>"]
        body = email_html_to_rich(parsed.get("html"))
        if not body:
            body = plain_text_to_rich(
                parsed["text"] or "(متن قابل خواندنی در این ایمیل پیدا نشد)")
        parts.append(body)
        if parsed["attachments"]:
            items = "".join(
                "<li>%s (%s, %s)</li>" % (html_escape(a["name"]),
                                          human_size(a["size"]),
                                          html_escape(a["content_type"]))
                for a in parsed["attachments"])
            parts.append("<hr/><p>📎 <b>پیوست‌ها:</b></p><ul>%s</ul>"
                         "<footer>برای دانلود، دکمه «📎 دانلود پیوست‌ها» "
                         "را بزن.</footer>" % items)
        rich = "".join(parts)
        return rich if len(rich) <= RICH_MAX_LEN else ""

    def email_keyboard(self, email_id, starred=False, has_attachments=False,
                       recipient="", otp="", blocked=False):
        rows = [[{"text": "🌐 مشاهده در مرورگر",
                  "url": view_url(self.cfg, email_id)}]]
        if otp:
            rows.append([{"text": "📋 کپی کد تایید",
                          "copy_text": {"text": otp}}])
        if recipient:
            rows.append([{"text": "📋 کپی آدرس من",
                          "copy_text": {"text": recipient}}])
        rows.append([{"text": "🌐 ترجمه به فارسی",
                      "callback_data": "tr:%d" % int(email_id)}])
        rows.append([{"text": "☆ حذف ستاره" if starred else "⭐ ستاره‌دار کن",
                      "callback_data": cb_star(email_id)},
                     {"text": "✅ رفع مسدودی فرستنده" if blocked
                              else "🚫 مسدود کردن فرستنده",
                      "callback_data": cb_block(email_id)}])
        if has_attachments:
            rows.append([{"text": "📎 دانلود پیوست‌ها",
                          "callback_data": cb_attachments(email_id)}])
        rows.append([{"text": "⬅️ بازگشت", "callback_data": CB_HOME}])
        return rows

    def show_email(self, chat_id, email_id):
        try:
            rows_db = self.cf.d1_query(
                "SELECT id, received_at, sender, recipient, subject, raw_text, "
                "is_starred FROM emails WHERE id = ?", [int(email_id)])
        except ApiError as e:
            self.tg.send(chat_id, "⚠️ خواندن ایمیل ناموفق بود:\n<code>%s</code>"
                         % html_escape(str(e)), back_keyboard())
            return
        if not rows_db:
            self.tg.send(chat_id, "⚠️ این ایمیل پیدا نشد (ممکن است پاک شده باشد).",
                         back_keyboard())
            return
        try:
            self.cf.d1_query("UPDATE emails SET is_read = 1 WHERE id = ?",
                             [int(email_id)])
        except Exception:
            pass
        parsed = parse_email(rows_db[0].get("raw_text") or "")
        has_att = bool(parsed["attachments"])
        recipient = str(rows_db[0].get("recipient") or parsed["recipient"] or "")
        otp = extract_otp_code(parsed["subject"] or rows_db[0].get("subject"),
                               parsed["text"])
        keyboard = self.email_keyboard(
            email_id, bool(rows_db[0].get("is_starred")), has_att,
            recipient=recipient, otp=otp,
            blocked=self.is_sender_blocked(rows_db[0].get("sender")))
        rich = self.format_email_rich(rows_db[0])
        if rich:
            try:
                sent = self.tg.send_rich(chat_id, rich, keyboard)
                self.record_bot_message(chat_id, sent, email_id)
                return
            except Exception:
                pass  # fall back to the classic chunked message below
        chunks = chunk_text(self.format_email(rows_db[0]))
        if len(chunks) > 10:
            chunks = chunks[:10]
            chunks[-1] += ("\n\n… ادامه ایمیل طولانی است؛ "
                           "نسخه کامل را با «🌐 مشاهده در مرورگر» ببین.")
        for i, chunk in enumerate(chunks):
            kb = keyboard if i == len(chunks) - 1 else None
            sent = self.tg.send(chat_id, chunk, kb)
            self.record_bot_message(chat_id, sent, email_id)

    def notify_new_email(self, row):
        parsed = parse_email(row.get("raw_text") or "")
        subject = parsed["subject"] or row.get("subject") or "(بدون موضوع)"
        text = ("📩 <b>ایمیل جدید</b>\n"
                "از: <code>%s</code>\nبه: <code>%s</code>\nموضوع: <b>%s</b>\n\n%s"
                % (html_escape(_clip(row.get("sender") or parsed["sender"], 100)),
                   html_escape(_clip(row.get("recipient") or parsed["recipient"], 100)),
                   html_escape(_clip(subject, 200)),
                   html_escape(_clip(parsed["preview"], 500))))
        otp = extract_otp_code(subject, parsed["text"])
        if otp:
            text += "\n\n🔢 کد تایید: <code>%s</code>" % otp
        keyboard = [[{"text": "👁️ مشاهده محتوا", "callback_data": cb_view(row["id"])}],
                    [{"text": "🌐 مشاهده در مرورگر",
                      "url": view_url(self.cfg, row["id"])},
                     {"text": "🌐 ترجمه به فارسی",
                      "callback_data": "tr:%d" % int(row["id"])}]]
        if otp:
            keyboard.append([{"text": "📋 کپی کد تایید",
                              "copy_text": {"text": otp}}])
        recipient_addr = str(row.get("recipient") or parsed["recipient"] or "")
        if recipient_addr:
            keyboard.append([{"text": "📋 کپی آدرس من",
                              "copy_text": {"text": recipient_addr}}])
        if parsed["attachments"]:
            keyboard.append([{"text": "📎 دانلود پیوست‌ها",
                              "callback_data": cb_attachments(row["id"])}])
        recipient = str(row.get("recipient") or parsed["recipient"] or "").strip()
        if valid_address(recipient) and callback_ok(cb_address(recipient)):
            keyboard.append([{"text": "📥 صندوق این آدرس",
                              "callback_data": cb_address(recipient)}])
        sent = self.tg.send(self.cfg.owner_id, text, keyboard)
        self.record_bot_message(self.cfg.owner_id, sent, row["id"])

    # ----- delete email by replying «حذف» -----
    def ask_delete_email_by_reply(self, chat_id, reply_message_id):
        row = None
        try:
            self.ensure_bot_messages_table()
            rows_db = self.cf.d1_query(
                "SELECT e.id AS id, e.subject AS subject, e.sender AS sender "
                "FROM bot_messages b JOIN emails e ON e.id = b.email_id "
                "WHERE b.chat_id = ? AND b.message_id = ?",
                [int(chat_id), int(reply_message_id)])
            row = rows_db[0] if rows_db else None
        except Exception as e:
            print("delete-by-reply lookup failed: %s" % e)
        if not row:
            self.tg.send(chat_id,
                         "برای حذف، روی پیام ایمیل ریپلای کن و بنویس: حذف",
                         back_keyboard())
            return
        text = ("🗑️ این ایمیل حذف شود؟\nموضوع: <b>%s</b>\nاز: <code>%s</code>"
                % (html_escape(_clip(row.get("subject") or "(بدون موضوع)", 200)),
                   html_escape(_clip(row.get("sender") or "", 100))))
        keyboard = [[{"text": "✅ بله، حذف شود",
                      "callback_data": cb_delete_email(row["id"])},
                     {"text": "❌ نه", "callback_data": CB_CANCEL}]]
        self.tg.send(chat_id, text, keyboard)

    def delete_email(self, chat_id, message_id, email_id):
        try:
            self.ensure_bot_messages_table()
            rows_db = self.cf.d1_query(
                "SELECT id FROM emails WHERE id = ?", [int(email_id)])
            if not rows_db:
                self.tg.edit(chat_id, message_id,
                             "این ایمیل قبلاً حذف شده است.", back_keyboard())
                return
            self.cf.d1_query("DELETE FROM emails WHERE id = ?", [int(email_id)])
            self.cf.d1_query("DELETE FROM bot_messages WHERE email_id = ?",
                             [int(email_id)])
        except Exception as e:
            self.tg.edit(chat_id, message_id,
                         "⚠️ حذف ایمیل ناموفق بود:\n<code>%s</code>"
                         % html_escape(str(e)), back_keyboard())
            return
        self.tg.edit(chat_id, message_id,
                     "✅ ایمیل حذف شد.\n"
                     "نسخه فورواردشده در جیمیل باقی می‌ماند.",
                     back_keyboard())

    def ensure_blocked_table(self):
        self.cf.d1_query(
            "CREATE TABLE IF NOT EXISTS blocked_senders "
            "(sender TEXT PRIMARY KEY, created_at TEXT NOT NULL DEFAULT '')")

    def is_sender_blocked(self, sender):
        try:
            self.ensure_blocked_table()
            rows = self.cf.d1_query(
                "SELECT 1 AS x FROM blocked_senders "
                "WHERE lower(sender) = lower(?)", [str(sender or "")])
            return bool(rows)
        except Exception:
            return False

    def toggle_block(self, chat_id, email_id):
        try:
            self.ensure_blocked_table()
            rows = self.cf.d1_query(
                "SELECT sender FROM emails WHERE id = ?", [int(email_id)])
            if not rows:
                self.tg.send(chat_id, "⚠️ این ایمیل پیدا نشد.", back_keyboard())
                return
            sender = str(rows[0].get("sender") or "").strip()
            m = re.search(r"<([^>]+)>", sender)
            if m:
                sender = m.group(1).strip()  # bare address, matches mail worker
            if self.is_sender_blocked(sender):
                self.cf.d1_query(
                    "DELETE FROM blocked_senders WHERE lower(sender) = lower(?)",
                    [sender])
                text = ("✅ مسدودی برداشته شد؛ ایمیل‌های <code>%s</code> "
                        "دوباره می‌رسند." % html_escape(_clip(sender, 100)))
            else:
                self.cf.d1_query(
                    "INSERT OR IGNORE INTO blocked_senders (sender, created_at) "
                    "VALUES (?, ?)",
                    [sender.lower(),
                     time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())])
                text = ("🚫 فرستنده <code>%s</code> مسدود شد؛ ایمیل‌های "
                        "بعدی‌اش دیگر نمی‌رسند." % html_escape(_clip(sender, 100)))
            self.tg.send(chat_id, text, back_keyboard())
        except Exception as e:
            self.tg.send(chat_id, "⚠️ ناموفق بود:\n<code>%s</code>"
                         % html_escape(str(e)), back_keyboard())

    def check_auto_cleanup(self, state):
        """Daily: drop non-starred mail older than 30 days."""
        try:
            today = tehran_date_str()
            if state.get("last_cleanup") == today:
                return
            self.cf.d1_query(
                "DELETE FROM emails WHERE is_starred = 0 "
                "AND date(received_at) < date('now', '-30 days')")
            self.cf.d1_query(
                "DELETE FROM bot_messages WHERE email_id NOT IN "
                "(SELECT id FROM emails)")
            self.set_bot_state("last_cleanup", today)
        except Exception as e:
            print("auto cleanup failed: %s" % e)

    def ask_bulk_delete(self, chat_id, message_id, address):
        rows_db = self.cf.d1_query(
            "SELECT COUNT(*) AS c FROM emails "
            "WHERE lower(recipient) = lower(?)", [address])
        total = int(rows_db[0].get("c") or 0) if rows_db else 0
        keyboard = [[{"text": "✅ بله، همه حذف شوند",
                      "callback_data": "bulkdely:" + address},
                     {"text": "❌ نه", "callback_data": CB_INBOX}]]
        self.tg.edit(chat_id, message_id,
                     "🧺 هر %s ایمیل <code>%s</code> حذف شود؟\n"
                     "این کار برگشت ندارد."
                     % (fa_digits(total), html_escape(address)), keyboard)

    def do_bulk_delete(self, chat_id, message_id, address):
        try:
            self.cf.d1_query(
                "DELETE FROM bot_messages WHERE email_id IN "
                "(SELECT id FROM emails WHERE lower(recipient) = lower(?))",
                [address])
            self.cf.d1_query(
                "DELETE FROM emails WHERE lower(recipient) = lower(?)",
                [address])
            self.tg.edit(chat_id, message_id,
                         "✅ همه ایمیل‌های <code>%s</code> حذف شدند. 🧺"
                         % html_escape(address), back_keyboard())
        except Exception as e:
            self.tg.edit(chat_id, message_id,
                         "⚠️ حذف ناموفق بود:\n<code>%s</code>"
                         % html_escape(str(e)), back_keyboard())

    def mark_all_read(self, chat_id, message_id, address):
        try:
            self.cf.d1_query(
                "UPDATE emails SET is_read = 1 "
                "WHERE lower(recipient) = lower(?)", [address])
            self.tg.edit(chat_id, message_id,
                         "✅ همه ایمیل‌های <code>%s</code> خوانده‌شده شدند. ✉️"
                         % html_escape(address), back_keyboard())
        except Exception as e:
            self.tg.edit(chat_id, message_id,
                         "⚠️ ناموفق بود:\n<code>%s</code>"
                         % html_escape(str(e)), back_keyboard())

    def show_stats(self, chat_id, message_id):
        try:
            self.ensure_addresses()
            one = lambda sql, p=None: int(
                (self.cf.d1_query(sql, p or []) or [{}])[0].get("c") or 0)
            total = one("SELECT COUNT(*) AS c FROM emails")
            unread = one("SELECT COUNT(*) AS c FROM emails WHERE is_read = 0")
            starred = one("SELECT COUNT(*) AS c FROM emails WHERE is_starred = 1")
            addrs = one("SELECT COUNT(*) AS c FROM addresses")
            today = one("SELECT COUNT(*) AS c FROM emails WHERE "
                        "received_at >= datetime('now', '-1 day')")
            week = one("SELECT COUNT(*) AS c FROM emails WHERE "
                       "received_at >= datetime('now', '-7 days')")
            month = one("SELECT COUNT(*) AS c FROM emails WHERE "
                        "received_at >= datetime('now', '-30 days')")
            domains = self.cf.d1_query(
                "SELECT substr(recipient, instr(recipient, '@') + 1) AS d, "
                "COUNT(*) AS c FROM emails GROUP BY d ORDER BY c DESC LIMIT 10")
            senders = self.cf.d1_query(
                "SELECT lower(sender) AS sender, COUNT(*) AS c FROM emails "
                "GROUP BY lower(sender) ORDER BY c DESC LIMIT 5")
        except Exception as e:
            self.tg.edit(chat_id, message_id,
                         "⚠️ گرفتن آمار ناموفق بود:\n<code>%s</code>"
                         % html_escape(str(e)), back_keyboard())
            return
        lines = ["📊 <b>آمار ربات ایمیل</b>", "",
                 "✉️ کل ایمیل‌ها: %s" % fa_digits(total),
                 "🔵 خوانده‌نشده: %s" % fa_digits(unread),
                 "⭐ ستاره‌دار: %s" % fa_digits(starred),
                 "📬 آدرس‌های فعال: %s" % fa_digits(addrs), "",
                 "📅 ۲۴ ساعت اخیر: %s | ۷ روز اخیر: %s | ۳۰ روز اخیر: %s"
                 % (fa_digits(today), fa_digits(week), fa_digits(month))]
        if domains:
            lines += ["", "🌐 به تفکیک دامنه:"]
            lines += ["• <code>%s</code>: %s"
                      % (html_escape(r.get("d") or ""), fa_digits(r.get("c") or 0))
                      for r in domains]
        if senders:
            lines += ["", "👤 فرستنده‌های برتر:"]
            lines += ["• <code>%s</code>: %s"
                      % (html_escape(_clip(r.get("sender") or "", 40)),
                         fa_digits(r.get("c") or 0)) for r in senders]
        # Rich Message first (user rule: rich always has priority);
        # classic edit only as fallback.
        rows_html = "".join(
            "<tr><td>%s</td><td>%s</td></tr>" % (label, fa_digits(value))
            for label, value in [
                ("✉️ کل ایمیل‌ها", total), ("🔵 خوانده‌نشده", unread),
                ("⭐ ستاره‌دار", starred), ("📬 آدرس‌های فعال", addrs),
                ("📅 ۲۴ ساعت اخیر", today), ("📅 ۷ روز اخیر", week),
                ("📅 ۳۰ روز اخیر", month)])
        rich = ("<h2>📊 آمار ربات ایمیل</h2>"
                "<table><tr><th>شاخص</th><th>تعداد</th></tr>%s</table>"
                % rows_html)
        if domains:
            rich += ("<h3>🌐 به تفکیک دامنه</h3><table>"
                     "<tr><th>دامنه</th><th>ایمیل</th></tr>%s</table>"
                     % "".join(
                         "<tr><td><code>%s</code></td><td>%s</td></tr>"
                         % (html_escape(r.get("d") or ""),
                            fa_digits(r.get("c") or 0)) for r in domains))
        if senders:
            rich += ("<h3>👤 فرستنده‌های برتر</h3><ul>%s</ul>"
                     % "".join(
                         "<li><code>%s</code>: %s</li>"
                         % (html_escape(_clip(r.get("sender") or "", 40)),
                            fa_digits(r.get("c") or 0)) for r in senders))
        try:
            self.tg.send_rich(chat_id, rich, back_keyboard())
        except Exception:
            self.tg.edit(chat_id, message_id, "\n".join(lines),
                         back_keyboard())


    # ----- AI models (owner-added, OpenAI-compatible) -----
    def ensure_ai_models(self):
        self.cf.d1_query(
            "CREATE TABLE IF NOT EXISTS ai_models ("
            "id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT NOT NULL, "
            "base_url TEXT NOT NULL, model_id TEXT NOT NULL, "
            "api_key TEXT NOT NULL, is_default INTEGER NOT NULL DEFAULT 0, "
            "created_at TEXT NOT NULL DEFAULT '')")

    def ai_models(self):
        self.ensure_ai_models()
        return self.cf.d1_query(
            "SELECT id, name, base_url, model_id, api_key, is_default "
            "FROM ai_models ORDER BY is_default DESC, id ASC LIMIT 20")

    def ai_call(self, system, user):
        """-> (answer, model_name) or raise ApiError. Default model
        first, then the rest; 60s per model."""
        models = self.ai_models()
        if not models:
            raise ApiError("no_model")
        last_error = None
        for m in models:
            try:
                req = urllib.request.Request(
                    str(m["base_url"]).rstrip("/") + "/chat/completions",
                    data=json.dumps({
                        "model": m["model_id"], "temperature": 0.3,
                        "messages": [{"role": "system", "content": system},
                                     {"role": "user", "content": user}],
                    }).encode("utf-8"),
                    headers={"Content-Type": "application/json",
                             "User-Agent": "email-telegram-bot/1.0",
                             "Authorization": "Bearer " + str(m["api_key"])},
                    method="POST")
                with urllib.request.urlopen(req, timeout=60) as resp:
                    data = json.loads(resp.read().decode("utf-8"))
                content = ((data.get("choices") or [{}])[0]
                           .get("message") or {}).get("content")
                if isinstance(content, list):
                    content = "".join(
                        str(part.get("text") or "") for part in content
                        if isinstance(part, dict))
                content = str(content or "").strip()
                if content:
                    return content, str(m.get("name") or m.get("model_id"))
                last_error = ApiError("empty_answer")
            except Exception as e:
                last_error = e
        raise ApiError(str(last_error or "ai_failed")[:200])

    def show_ai(self, chat_id, message_id=None):
        try:
            models = self.ai_models()
        except Exception as e:
            self.tg.send(chat_id, "⚠️ خواندن مدل‌ها ناموفق بود:\n<code>%s</code>"
                         % html_escape(str(e)[:200]), back_keyboard())
            return
        rows = [[{"text": ("⭐ " if m.get("is_default") else "🤖 ")
                           + _clip(str(m.get("name") or ""), 30),
                  "callback_data": "aimodel:%d" % int(m["id"])}]
                for m in models]
        rows.append([{"text": "➕ افزودن مدل", "callback_data": CB_AI_ADD}])
        rows.append([{"text": "⬅️ بازگشت", "callback_data": CB_HOME}])
        if models:
            items = "".join(
                "<li>%s <b>%s</b> — <code>%s</code></li>"
                % ("⭐" if m.get("is_default") else "🤖",
                   html_escape(str(m.get("name") or "")),
                   html_escape(str(m.get("model_id") or "")))
                for m in models)
            rich = ("<h2>🤖 هوش مصنوعی</h2><p>مدل‌های اضافه‌شده "
                    "(⭐ یعنی پیش‌فرض):</p><ul>%s</ul>"
                    "<footer>زیر هر ایمیل دکمه ترجمه هست و با ریپلای "
                    "روی ایمیل می‌توانی درباره‌اش سؤال بپرسی.</footer>"
                    % items)
            classic = "🤖 <b>هوش مصنوعی</b>\nمدلی را انتخاب کن یا مدل تازه اضافه کن."
        else:
            rich = ("<h2>🤖 هوش مصنوعی</h2><p>هنوز مدلی اضافه نشده است.</p>"
                    "<p>با دکمه «➕ افزودن مدل» یک مدل سازگار با OpenAI "
                    "اضافه کن: نام، آدرس پایه (base_url)، شناسه مدل "
                    "(model_id) و کلید API.</p>")
            classic = "🤖 <b>هوش مصنوعی</b>\nهنوز مدلی اضافه نشده است."
        try:
            self.tg.send_rich(chat_id, rich, rows)
        except Exception:
            if message_id:
                self.tg.edit(chat_id, message_id, classic, rows)
            else:
                self.tg.send(chat_id, classic, rows)

    def show_ai_model(self, chat_id, message_id, model_id):
        models = [m for m in self.ai_models() if int(m["id"]) == int(model_id)]
        if not models:
            self.tg.send(chat_id, "⚠️ این مدل پیدا نشد.", back_keyboard())
            return
        m = models[0]
        rows = [[{"text": "⭐ پیش‌فرض کن",
                  "callback_data": "aidflt:%d" % int(m["id"])},
                 {"text": "🧪 تست مدل",
                  "callback_data": "aitest:%d" % int(m["id"])}],
                [{"text": "🗑️ حذف مدل",
                  "callback_data": "aidel:%d" % int(m["id"])}],
                [{"text": "⬅️ بازگشت", "callback_data": CB_AI}]]
        rich = ("<h2>🤖 %s</h2><table>"
                "<tr><td>آدرس پایه</td><td><code>%s</code></td></tr>"
                "<tr><td>شناسه مدل</td><td><code>%s</code></td></tr>"
                "<tr><td>پیش‌فرض</td><td>%s</td></tr></table>"
                % (html_escape(str(m.get("name") or "")),
                   html_escape(str(m.get("base_url") or "")),
                   html_escape(str(m.get("model_id") or "")),
                   "⭐ بله" if m.get("is_default") else "نه"))
        try:
            self.tg.send_rich(chat_id, rich, rows)
        except Exception:
            self.tg.edit(chat_id, message_id,
                         "🤖 <b>%s</b>\n<code>%s</code>\n<code>%s</code>"
                         % (html_escape(str(m.get("name") or "")),
                            html_escape(str(m.get("base_url") or "")),
                            html_escape(str(m.get("model_id") or ""))), rows)

    def ai_save_model(self, chat_id, draft, model_id):
        try:
            self.ensure_ai_models()
            existing = self.cf.d1_query("SELECT COUNT(*) AS c FROM ai_models")
            is_first = not existing or int(existing[0].get("c") or 0) == 0
            self.cf.d1_query(
                "INSERT INTO ai_models (name, base_url, model_id, "
                "api_key, is_default, created_at) VALUES (?, ?, ?, ?, ?, ?)",
                [_clip(model_id, 60), draft["base_url"], model_id,
                 draft["api_key"], 1 if is_first else 0,
                 time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())])
            self.set_bot_state("ai_draft", "")
            self.tg.send(chat_id,
                         "✅ مدل <b>%s</b> اضافه شد.%s\n"
                         "حالا زیر هر ایمیل دکمه ترجمه هست و با ریپلای "
                         "روی ایمیل می‌توانی سؤال بپرسی. 🤖"
                         % (html_escape(_clip(model_id, 60)),
                            " ⭐ پیش‌فرض شد." if is_first else ""),
                         back_keyboard())
        except Exception as e:
            self.tg.send(chat_id,
                         "⚠️ ذخیره مدل ناموفق بود:\n<code>%s</code>"
                         % html_escape(str(e)[:200]), back_keyboard())

    def ai_add_step(self, chat_id, pending, text):
        """Add-model flow: base_url, then API key, then load the model
        list from {base}/models; manual model_id if that fails."""
        try:
            draft = json.loads(self.get_bot_state().get("ai_draft") or "{}")
        except Exception:
            draft = {}
        if pending == "ai_base":
            base = text.strip().rstrip("/")
            if not base.startswith("https://"):
                self.set_pending("ai_base")
                self.tg.send(chat_id,
                             "⚠️ آدرس باید با <code>https://</code> شروع شود. "
                             "دوباره بفرست:", back_keyboard())
                return True
            draft = {"base_url": base}
            self.set_bot_state("ai_draft", json.dumps(draft))
            self.set_pending("ai_key")
            self.tg.send(chat_id,
                         "کلید API را بفرست:\n"
                         "فقط داخل همین ربات ذخیره می‌شود و هیچ‌جا نمایش "
                         "داده نمی‌شود.", back_keyboard())
            return True
        if pending == "ai_key":
            if not text or not draft.get("base_url"):
                self.tg.send(chat_id,
                             "⚠️ افزودن مدل کامل نشد؛ از منوی 🤖 دوباره شروع کن.",
                             back_keyboard())
                return True
            draft["api_key"] = text.strip()
            self.tg.send(chat_id, "⏳ در حال گرفتن فهرست مدل‌ها…")
            model_ids = []
            try:
                req = urllib.request.Request(
                    draft["base_url"] + "/models",
                    headers={"Authorization": "Bearer " + draft["api_key"],
                             "User-Agent": "email-telegram-bot/1.0"},
                    method="GET")
                with urllib.request.urlopen(req, timeout=30) as resp:
                    data = json.loads(resp.read().decode("utf-8"))
                for item in (data.get("data") or []):
                    mid = str((item or {}).get("id") or "").strip()
                    if mid and mid not in model_ids:
                        model_ids.append(mid)
            except Exception:
                model_ids = []
            if model_ids:
                draft["models"] = model_ids[:30]
                self.set_bot_state("ai_draft", json.dumps(draft))
                rows = [[{"text": "🤖 " + _clip(mid, 40),
                          "callback_data": "aipick:%d" % i}]
                        for i, mid in enumerate(draft["models"])]
                rows.append([{"text": "✏️ وارد کردن دستی",
                              "callback_data": "aiman"}])
                rows.append([{"text": "⬅️ بازگشت", "callback_data": CB_AI}])
                note = ""
                if len(model_ids) > 30:
                    note = "\n(فقط ۳۰ مدل اول نشان داده شده؛ بقیه را دستی وارد کن.)"
                self.tg.send(chat_id,
                             "✅ %s مدل پیدا شد. یکی را انتخاب کن:%s"
                             % (fa_digits(len(model_ids)), note), rows)
            else:
                self.set_bot_state("ai_draft", json.dumps(draft))
                self.set_pending("ai_model")
                self.tg.send(chat_id,
                             "⚠️ فهرست مدل‌ها لود نشد.\n"
                             "شناسه مدل (model_id) را دستی بفرست:",
                             back_keyboard())
            return True
        if pending == "ai_model":
            if not text or not draft.get("base_url") or not draft.get("api_key"):
                self.tg.send(chat_id,
                             "⚠️ افزودن مدل کامل نشد؛ از منوی 🤖 دوباره شروع کن.",
                             back_keyboard())
                return True
            self.ai_save_model(chat_id, draft, text.strip()[:200])
            return True
        return False

    def email_context(self, email_id):
        rows_db = self.cf.d1_query(
            "SELECT id, received_at, sender, recipient, subject, raw_text "
            "FROM emails WHERE id = ?", [int(email_id)])
        if not rows_db:
            return None, None
        row = rows_db[0]
        parsed = parse_email(row.get("raw_text") or "")
        body = (parsed["text"] or "")[:12000]
        context = ("موضوع: %s\nاز: %s\nبه: %s\nتاریخ: %s\n\n%s"
                   % (parsed["subject"] or row.get("subject") or "",
                      parsed["sender"] or row.get("sender") or "",
                      parsed["recipient"] or row.get("recipient") or "",
                      row.get("received_at") or "", body))
        return row, context

    def send_ai_answer(self, chat_id, title, answer, email_id):
        rich = "<h2>%s</h2>%s" % (html_escape(title),
                                  plain_text_to_rich(answer))
        if len(rich) <= RICH_MAX_LEN:
            try:
                sent = self.tg.send_rich(chat_id, rich, back_keyboard())
                self.record_bot_message(chat_id, sent, email_id)
                return
            except Exception:
                pass
        chunks = chunk_text("<b>%s</b>\n\n%s"
                            % (html_escape(title), html_escape(answer)))
        for i, chunk in enumerate(chunks[:10]):
            kb = back_keyboard() if i == min(len(chunks), 10) - 1 else None
            sent = self.tg.send(chat_id, chunk, kb)
            self.record_bot_message(chat_id, sent, email_id)

    def ai_no_model(self, chat_id):
        self.tg.send(chat_id,
                     "🤖 هنوز مدلی اضافه نشده است.\n"
                     "از منوی اصلی «🤖 هوش مصنوعی» ← «➕ افزودن مدل» "
                     "یک مدل اضافه کن.", back_keyboard())

    def translate_email(self, chat_id, email_id):
        row, context = self.email_context(email_id)
        if row is None:
            self.tg.send(chat_id, "⚠️ این ایمیل پیدا نشد.", back_keyboard())
            return
        self.tg.send(chat_id, "⏳ در حال ترجمه…")
        try:
            answer, _name = self.ai_call(
                "تو مترجم حرفه‌ای هستی. ایمیل زیر را کامل و دقیق به فارسی "
                "ترجمه کن. لینک‌ها، کدها، اعداد و آدرس‌های ایمیل را دست‌نخورده "
                "نگه دار. فقط ترجمه را بنویس، بدون توضیح اضافه.",
                context)
        except ApiError as e:
            if str(e) == "no_model":
                self.ai_no_model(chat_id)
            else:
                self.tg.send(chat_id,
                             "⚠️ ترجمه ناموفق بود:\n<code>%s</code>"
                             % html_escape(str(e)[:200]), back_keyboard())
            return
        self.send_ai_answer(chat_id, "🌐 ترجمه ایمیل", answer, email_id)

    def ask_about_email(self, chat_id, email_id, question):
        row, context = self.email_context(email_id)
        if row is None:
            self.tg.send(chat_id, "⚠️ این ایمیل پیدا نشد.", back_keyboard())
            return
        self.tg.send(chat_id, "⏳ در حال فکر کردن…")
        try:
            answer, _name = self.ai_call(
                "تو دستیار ایمیل هستی. به فارسی و کوتاه جواب بده و فقط بر "
                "اساس متن ایمیل زیر پاسخ بده. اگر جواب در ایمیل نیست، "
                "صریح بگو در ایمیل نیست.",
                "ایمیل:\n%s\n\nسؤال کاربر: %s" % (context, question[:2000]))
        except ApiError as e:
            if str(e) == "no_model":
                self.ai_no_model(chat_id)
            else:
                self.tg.send(chat_id,
                             "⚠️ جواب گرفتن ناموفق بود:\n<code>%s</code>"
                             % html_escape(str(e)[:200]), back_keyboard())
            return
        self.send_ai_answer(chat_id, "🤖 جواب", answer, email_id)

    def check_expired_addresses(self, state):
        """Hourly: delete expired addresses and tell the owner."""
        try:
            last = float(state.get("last_expiry_check") or 0)
            if time.time() - last < 3600:
                return
            self.ensure_addresses()
            rows = self.cf.d1_query(
                "SELECT address FROM addresses WHERE expires_at IS NOT NULL "
                "AND expires_at <= ? LIMIT 50", [int(time.time())])
            self.set_bot_state("last_expiry_check", int(time.time()))
            if not rows:
                return
            for r in rows:
                self.cf.d1_query(
                    "DELETE FROM addresses WHERE address = ?",
                    [r.get("address")])
            listing = "\n".join("• <code>%s</code>"
                                 % html_escape(r.get("address") or "")
                                 for r in rows)
            self.tg.send(self.cfg.owner_id,
                         "⏳ آدرس‌های منقضی‌شده حذف شدند:\n%s" % listing,
                         back_keyboard())
        except Exception as e:
            print("expiry check failed: %s" % e)

    def check_wispbyte_reminder(self, state):
        """Remind inside the bot 2 days, 1 day and on the last day
        before the free Wispbyte server sleeps (14-day panel login).
        Shared dedupe key so primary/backup never double-send."""
        try:
            days_left = wispbyte_days_left(state.get("wispbyte_anchor"),
                                           time.time())
            if days_left is None:
                return
            today = tehran_date_str()
            if state.get("wispbyte_last_reminder") == today:
                return
            link_line = "\n🔗 لینک پنل: %s" % WISPBYTE_PANEL_URL
            texts = {
                2: ("⏰ یادآوری Wispbyte\n"
                    "دو روز تا خوابیدن سرور اصلی مانده است.\n"
                    "برای روشن ماندنش یک بار وارد پنل شو 👇" + link_line),
                1: ("⚠️ یادآوری Wispbyte\n"
                    "یک روز تا خوابیدن سرور اصلی مانده است.\n"
                    "امروز یا فردا حتماً وارد پنل شو 👇" + link_line),
                0: ("🚨 یادآوری Wispbyte\n"
                    "امروز آخرین روز است؛ اگر وارد پنل نشوی سرور اصلی "
                    "می‌خوابد و ربات روی پشتیبان می‌رود.\n"
                    "همین حالا وارد پنل شو 👇" + link_line),
            }
            keyboard = [
                [{"text": "🌐 ورود به پنل Wispbyte",
                  "url": WISPBYTE_PANEL_URL}],
                [{"text": "✅ وارد پنل شدم", "callback_data": CB_WISP_OK}],
            ]
            try:
                self.tg.send_rich(self.cfg.owner_id,
                                  plain_text_to_rich(texts[days_left]),
                                  keyboard)
            except Exception:
                self.tg.send(self.cfg.owner_id, texts[days_left], keyboard)
            self.set_bot_state("wispbyte_last_reminder", today)
        except Exception as e:
            print("wispbyte reminder failed: %s" % e)

    def wispbyte_logged_in(self, chat_id):
        self.set_bot_state("wispbyte_anchor", int(time.time()))
        self.set_bot_state("wispbyte_last_reminder", "")
        self.tg.send(chat_id,
                     "✅ ثبت شد؛ چرخه ۱۴ روزه از امروز دوباره شروع شد و "
                     "یادآوری بعدی ۱۲ روز دیگر می‌آید. 😴➡️🔔",
                     back_keyboard())

    def poll_inbox_once(self):
        self.ensure_bot_state_table()
        state = self.get_bot_state()
        shared = state.get("last_notified_id")
        if shared is None:
            # First ever run with shared state: skip old mail, but respect
            # a higher local state.json value from before failover existed.
            rows_db = self.cf.d1_query("SELECT COALESCE(MAX(id), 0) AS m FROM emails")
            max_id = int(rows_db[0]["m"]) if rows_db else 0
            self.last_seen_id = merge_last_notified(None, self.last_seen_id, max_id)
            self.set_bot_state("last_notified_id", self.last_seen_id)
            self._save_state()
            print("inbox: shared last_notified_id initialized to %d "
                  "(old mail skipped)" % self.last_seen_id)
            return
        merged = merge_last_notified(shared, self.last_seen_id)
        if merged != self.last_seen_id:
            self.last_seen_id = merged
            self._save_state()
        if merged > int(shared):
            # Local cache was ahead (pre-failover notifications); publish
            # it so the backup does not re-notify the same mail.
            self.set_bot_state("last_notified_id", merged)
        if not should_notify(state.get("active_mode")):
            return  # backup Worker is active and responsible for notifying
        self.check_wispbyte_reminder(state)
        self.check_auto_cleanup(state)
        self.check_expired_addresses(state)
        rows_db = self.cf.d1_query(
            "SELECT id, received_at, sender, recipient, subject, raw_text "
            "FROM emails WHERE id > ? ORDER BY id ASC LIMIT 20", [self.last_seen_id])
        for row in rows_db:
            try:
                self.notify_new_email(row)
            except Exception as e:
                # Do not advance past a failed notification; retry next poll.
                print("notify failed for id=%s: %s" % (row.get("id"), e))
                break
            with self.state_lock:
                self.last_seen_id = max(self.last_seen_id, int(row["id"]))
                self._save_state()
            self.set_bot_state("last_notified_id", self.last_seen_id)

    def inbox_loop(self):
        while True:
            try:
                self.poll_inbox_once()
            except Exception as e:
                print("inbox poll error: %s" % e)
            time.sleep(self.cfg.poll_seconds)

    # ----- update handling -----
    def handle_message(self, msg):
        chat_id = (msg.get("chat") or {}).get("id")
        text = (msg.get("text") or "").strip()
        if not text:
            return  # photo/sticker/etc: keep any pending input alive
        if is_delete_word(text):
            try:
                self.set_bot_state("pending_action", "")
            except Exception:
                pass
            reply = msg.get("reply_to_message") or {}
            if reply.get("message_id"):
                self.ask_delete_email_by_reply(chat_id, reply["message_id"])
            else:
                self.tg.send(chat_id,
                             "برای حذف، روی پیام ایمیل ریپلای کن و بنویس: حذف",
                             back_keyboard())
            return
        pending = self.take_pending()
        if pending.startswith("ai_"):
            self.ai_add_step(chat_id, pending, text)
            return
        if pending == "search":
            self.run_search(chat_id, text)
            return
        if pending.startswith("custom:"):
            try:
                index = int(pending.split(":", 1)[1])
            except ValueError:
                index = -1
            if 0 <= index < len(self.cfg.domains):
                self.create_custom_email(chat_id, index, text)
                return
        reply = msg.get("reply_to_message") or {}
        if reply.get("message_id") and not text.startswith("/"):
            email_id = None
            try:
                self.ensure_bot_messages_table()
                rows_db = self.cf.d1_query(
                    "SELECT email_id FROM bot_messages "
                    "WHERE chat_id = ? AND message_id = ?",
                    [int(chat_id), int(reply["message_id"])])
                if rows_db:
                    email_id = int(rows_db[0]["email_id"])
            except Exception:
                pass
            if email_id:
                self.ask_about_email(chat_id, email_id, text)
                return
            if (reply.get("from") or {}).get("is_bot"):
                self.tg.send(chat_id,
                             "🤖 برای سؤال درباره ایمیل، روی پیام همان ایمیل "
                             "(اعلان یا متن ایمیل) ریپلای کن.",
                             back_keyboard())
                return
        self.show_home(chat_id)

    def handle_callback(self, cb):
        chat_id = ((cb.get("message") or {}).get("chat") or {}).get("id")
        message_id = (cb.get("message") or {}).get("message_id")
        action, args = decode_callback(cb.get("data"))
        if action == CB_HOME or action == CB_CANCEL:
            try:
                self.set_bot_state("pending_action", "")
            except Exception:
                pass
            self.show_home(chat_id, message_id)
        elif action == CB_CREATE:
            self.show_domains(chat_id, message_id)
        elif action == "domain":
            self.show_create_choice(chat_id, message_id, args[0])
        elif action == "create_random":
            self.show_expiry_choice(chat_id, message_id, args[0], custom=False)
        elif action == "create_expiry":
            self.create_email(chat_id, args[0], expiry_hours=args[1])
        elif action == "create_custom_expiry":
            raw = self.get_bot_state().get("pending_custom_name") or ""
            parts = raw.split("|")
            name = parts[0] if parts else ""
            fresh = len(parts) == 3 and parts[1].isdigit() \
                and int(parts[1]) == args[0] and parts[2].isdigit() \
                and time.time() - int(parts[2]) < 600
            domain = self.cfg.domains[args[0]][0] \
                if 0 <= args[0] < len(self.cfg.domains) else ""
            self.set_bot_state("pending_custom_name", "")
            if name and domain and fresh and valid_local_part(name):
                self.create_email(chat_id, args[0],
                                  fixed_address="%s@%s" % (name, domain),
                                  expiry_hours=args[1])
            else:
                self.tg.send(chat_id, "⚠️ اسم دلخواه پیدا نشد؛ دوباره بساز.",
                             back_keyboard())
        elif action == "bulkdel":
            self.ask_bulk_delete(chat_id, message_id, args[0])
        elif action == "bulkdely":
            self.do_bulk_delete(chat_id, message_id, args[0])
        elif action == "readall":
            self.mark_all_read(chat_id, message_id, args[0])
        elif action == CB_STATS:
            self.show_stats(chat_id, message_id)
        elif action == CB_AI:
            self.show_ai(chat_id, message_id)
        elif action == CB_AI_ADD:
            self.set_bot_state("ai_draft", "{}")
            self.set_pending("ai_base")
            self.tg.send(chat_id,
                         "➕ افزودن مدل هوش مصنوعی\n"
                         "اول آدرس پایه (base_url) را بفرست:\n"
                         "مثال: <code>https://api.example.com/v1</code>",
                         back_keyboard())
        elif action == "aipick":
            try:
                draft = json.loads(self.get_bot_state().get("ai_draft") or "{}")
            except Exception:
                draft = {}
            models = draft.get("models") or []
            if 0 <= args[0] < len(models) and draft.get("api_key"):
                self.ai_save_model(chat_id, draft, str(models[args[0]]))
            else:
                self.tg.send(chat_id,
                             "⚠️ انتخاب مدل کامل نشد؛ از منوی 🤖 دوباره شروع کن.",
                             back_keyboard())
        elif action == "aiman":
            self.set_pending("ai_model")
            self.tg.send(chat_id, "شناسه مدل (model_id) را دستی بفرست:",
                         back_keyboard())
        elif action == "aimodel":
            self.show_ai_model(chat_id, message_id, args[0])
        elif action == "aidflt":
            try:
                self.ensure_ai_models()
                self.cf.d1_query("UPDATE ai_models SET is_default = 0")
                self.cf.d1_query(
                    "UPDATE ai_models SET is_default = 1 WHERE id = ?",
                    [args[0]])
                self.tg.send(chat_id, "⭐ مدل پیش‌فرض شد.", back_keyboard())
            except Exception as e:
                self.tg.send(chat_id, "⚠️ ناموفق بود:\n<code>%s</code>"
                             % html_escape(str(e)[:200]), back_keyboard())
        elif action == "aitest":
            models = [m for m in self.ai_models()
                      if int(m["id"]) == int(args[0])]
            if not models:
                self.tg.send(chat_id, "⚠️ این مدل پیدا نشد.", back_keyboard())
            else:
                self.tg.send(chat_id, "🧪 در حال تست مدل…")
                m = models[0]
                try:
                    req = urllib.request.Request(
                        str(m["base_url"]).rstrip("/") + "/chat/completions",
                        data=json.dumps({
                            "model": m["model_id"], "temperature": 0,
                            "messages": [{"role": "user",
                                          "content": "فقط بگو: سلام"}],
                        }).encode("utf-8"),
                        headers={"Content-Type": "application/json",
                                 "User-Agent": "email-telegram-bot/1.0",
                                 "Authorization": "Bearer " + str(m["api_key"])},
                        method="POST")
                    with urllib.request.urlopen(req, timeout=60) as resp:
                        data = json.loads(resp.read().decode("utf-8"))
                    content = ((data.get("choices") or [{}])[0]
                               .get("message") or {}).get("content") or ""
                    self.tg.send(chat_id,
                                 "✅ مدل جواب داد:\n%s"
                                 % html_escape(str(content)[:300]),
                                 back_keyboard())
                except Exception as e:
                    self.tg.send(chat_id,
                                 "⚠️ تست ناموفق بود:\n<code>%s</code>"
                                 % html_escape(str(e)[:200]), back_keyboard())
        elif action == "aidel":
            keyboard = [[{"text": "✅ بله، حذف شود",
                          "callback_data": "aidely:%d" % args[0]},
                         {"text": "❌ نه", "callback_data": CB_AI}]]
            self.tg.edit(chat_id, message_id,
                         "🗑️ این مدل حذف شود؟", keyboard)
        elif action == "aidely":
            try:
                self.ensure_ai_models()
                self.cf.d1_query("DELETE FROM ai_models WHERE id = ?",
                                 [args[0]])
                self.cf.d1_query(
                    "UPDATE ai_models SET is_default = 1 WHERE id = "
                    "(SELECT MIN(id) FROM ai_models) AND NOT EXISTS "
                    "(SELECT 1 FROM ai_models WHERE is_default = 1)")
                self.tg.edit(chat_id, message_id, "✅ مدل حذف شد.",
                             back_keyboard())
            except Exception as e:
                self.tg.send(chat_id, "⚠️ حذف ناموفق بود:\n<code>%s</code>"
                             % html_escape(str(e)[:200]), back_keyboard())
        elif action == "tr":
            self.translate_email(chat_id, args[0])
        elif action == "create_custom":
            self.ask_custom_name(chat_id, message_id, args[0])
        elif action == CB_SEARCH:
            self.ask_search(chat_id, message_id)
        elif action == "search_page":
            query = self.get_bot_state().get("last_search") or ""
            self.run_search(chat_id, query, args[0], message_id)
        elif action == CB_STARRED:
            self.show_starred(chat_id, message_id, 1)
        elif action == "starred_page":
            self.show_starred(chat_id, message_id, args[0])
        elif action == "toggle_star":
            self.toggle_star(chat_id, args[0])
        elif action == "attachments":
            self.send_attachments(chat_id, args[0])
        elif action == "toggle_block":
            self.toggle_block(chat_id, args[0])
        elif action == CB_LIST:
            self.show_my_emails(chat_id, message_id)
        elif action == "list_page":
            self.show_my_emails(chat_id, message_id, args[0])
        elif action == "inbox_page":
            self.show_inbox(chat_id, message_id, args[0])
        elif action == "delete_ask":
            self.ask_delete(chat_id, message_id, args[0])
        elif action == "delete_yes":
            self.do_delete(chat_id, message_id, args[0])
        elif action == CB_INBOX:
            self.show_inbox(chat_id, message_id)
        elif action == "address_inbox":
            self.show_address_inbox(chat_id, message_id, args[0], args[1])
        elif action == "view":
            self.show_email(chat_id, args[0])
        elif action == "delete_email":
            self.delete_email(chat_id, message_id, args[0])
        elif action == CB_WISP_OK:
            self.wispbyte_logged_in(chat_id)
        elif action == CB_NOOP:
            pass  # page indicator: answer only, change nothing

    def handle_update(self, update):
        try:
            if "message" in update:
                msg = update["message"]
                if int((msg.get("from") or {}).get("id") or 0) != self.cfg.owner_id:
                    return  # owner only; ignore everyone else silently
                self.handle_message(msg)
            elif "callback_query" in update:
                cb = update["callback_query"]
                if int((cb.get("from") or {}).get("id") or 0) != self.cfg.owner_id:
                    self.tg.answer(cb.get("id"))
                    return
                try:
                    self.handle_callback(cb)
                finally:
                    self.tg.answer(cb.get("id"))
        except Exception as e:
            print("update handling error: %s" % e)
            try:
                self.tg.send(self.cfg.owner_id,
                             "⚠️ خطایی رخ داد:\n<code>%s</code>" % html_escape(str(e)[:500]))
            except Exception:
                pass

    def run(self):
        print("bot starting; instance=%s domains=%s worker=%s poll=%ss "
              "heartbeat=%ss failover_after=%ss"
              % (self.cfg.instance_name, [d for d, _ in self.cfg.domains],
                 self.cfg.worker_name, self.cfg.poll_seconds,
                 self.cfg.heartbeat_seconds, self.cfg.failover_after_seconds))
        # Upgrade path: create shared-state table if missing, then reclaim
        # control (the backup may have set a webhook while we were down).
        # Failures here must not stop the bot: heartbeat/inbox loops retry.
        try:
            self.ensure_bot_state_table()
            self.ensure_bot_messages_table()
            self.ensure_email_columns()
            self.ensure_addresses()
            self.reclaim_primary("startup")
        except Exception as e:
            print("failover startup setup failed (will retry in loops): %s" % e)
        threading.Thread(target=self.heartbeat_loop, daemon=True).start()
        threading.Thread(target=self.inbox_loop, daemon=True).start()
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
                    self.offset = max(self.offset, int(update.get("update_id", 0)) + 1)
                    self.handle_update(update)
            except KeyboardInterrupt:
                print("stopped")
                return
            except Exception as e:
                if getattr(e, "status", None) == 409 or "409" in str(e):
                    # Webhook is set (backup took over) or another poller
                    # exists. We are alive, so reclaim after a short wait.
                    print("polling conflict 409: webhook/another poller active; "
                          "reclaiming primary in 10s (%s)" % e)
                    time.sleep(10)
                    try:
                        self.ensure_bot_state_table()
                        self.reclaim_primary("409 conflict")
                        backoff = 2
                    except Exception as reclaim_error:
                        print("reclaim after 409 failed: %s" % reclaim_error)
                        time.sleep(backoff)
                        backoff = min(backoff * 2, 60)
                    continue
                print("polling error: %s (retry in %ss)" % (e, backoff))
                time.sleep(backoff)
                backoff = min(backoff * 2, 60)


_chatbot_child = None


def _chatbot_missing_env():
    """Full chatbot env validation (mirrors chatbot/main.py Config)."""
    missing = []
    for key in ("CHATBOT_BOT_TOKEN", "CF_API_TOKEN", "CF_ACCOUNT_ID",
                "CF_D1_DATABASE_ID"):
        if not (os.environ.get(key) or "").strip():
            missing.append(key)
    try:
        if int(os.environ.get("OWNER_ID") or 0) <= 0:
            missing.append("OWNER_ID")
    except ValueError:
        missing.append("OWNER_ID")
    return missing


def _terminate_chatbot_child():
    proc = _chatbot_child
    if proc is not None and proc.poll() is None:
        try:
            proc.terminate()
            proc.wait(timeout=5)
        except Exception:
            try:
                proc.kill()
            except Exception:
                pass


def _chatbot_supervisor():
    """Run the separate AI chatbot (chatbot/main.py) beside the email bot.

    Isolated in its own process: a chatbot crash/restart never takes the
    email bot down. Disabled until the full chatbot env is set in .env,
    so deploying this code before the new bot exists changes nothing.
    """
    global _chatbot_child
    missing = _chatbot_missing_env()
    if missing:
        print("chatbot: missing env %s; chatbot disabled (email bot "
              "unaffected)" % ", ".join(missing))
        return
    script = os.path.join(BASE_DIR, "chatbot", "main.py")
    if not os.path.isfile(script):
        print("chatbot: chatbot/main.py not found; chatbot disabled")
        return
    atexit.register(_terminate_chatbot_child)
    backoff = 15
    while True:
        started = time.time()
        try:
            proc = subprocess.Popen([sys.executable, "-u", "-B", script],
                                    cwd=BASE_DIR)
            _chatbot_child = proc
            rc = proc.wait()
            _chatbot_child = None
            if time.time() - started > 300:
                backoff = 15  # healthy run: forget old crash backoff
            print("chatbot process exited rc=%s; restarting in %ss"
                  % (rc, backoff))
        except Exception as e:
            print("chatbot supervisor error: %s; retrying in %ss" % (e, backoff))
        time.sleep(backoff)
        backoff = min(backoff * 2, 120)


def start_chatbot_if_configured():
    load_dotenv()
    missing = _chatbot_missing_env()
    if missing:
        print("chatbot: missing env %s; chatbot disabled "
              "(email bot unaffected)" % ", ".join(missing))
        return False
    threading.Thread(target=_chatbot_supervisor, daemon=True,
                     name="chatbot-supervisor").start()
    print("chatbot: supervisor started beside email bot")
    return True


def main():
    cfg = Config()
    missing = cfg.missing()
    if missing:
        print("متغیرهای محیطی زیر تنظیم نشده‌اند: %s" % ", ".join(missing),
              file=sys.stderr)
        print("راهنما: README.md و .env.example را ببین.", file=sys.stderr)
        return 2
    start_chatbot_if_configured()
    Bot(cfg).run()
    return 0


if __name__ == "__main__":
    sys.exit(main())
