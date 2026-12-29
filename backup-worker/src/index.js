// mail-backup-bot — Cloudflare Worker backup for the email bot.
//
// Primary bot: main.py on Wispbyte (Telegram long polling).
// This backup stays idle while the primary heartbeat (D1 bot_state) is
// fresh. If the heartbeat goes stale, the cron trigger takes over:
// it sets a Telegram webhook to this Worker and serves the same UI
// (create/list/delete addresses, inbox, view) plus new-mail alerts.
// When the primary returns it deletes the webhook and reclaims control.
//
// No dependencies. Secrets (BOT_TOKEN, CF_API_TOKEN, WEBHOOK_SECRET)
// are Worker secrets — never put them in code or wrangler.toml.

const TELEGRAM_API = "https://api.telegram.org/bot";
const CLOUDFLARE_API = "https://api.cloudflare.com/client/v4";
const MAX_TG_LEN = 3900;

// ------------------------------------------------------------ pure helpers

const ADJECTIVES = ["swift", "calm", "bright", "happy", "quiet", "brave", "clever",
  "gentle", "golden", "silver", "crystal", "solar", "lunar",
  "rapid", "mellow", "vivid", "amber", "coral", "ivory", "jade"];
const NOUNS = ["falcon", "river", "meadow", "harbor", "willow", "comet", "orbit",
  "garden", "bridge", "lantern", "breeze", "canyon", "harvest",
  "island", "jungle", "kitten", "lagoon", "mountain", "nectar", "ocean"];

export function randomLocalPart(rand = Math.random) {
  const pick = (arr) => arr[Math.floor(rand() * arr.length) % arr.length];
  const num = String(Math.floor(rand() * 1000)).padStart(3, "0");
  return `${pick(ADJECTIVES)}-${pick(NOUNS)}-${num}`;
}

export function htmlEscape(text) {
  return String(text ?? "")
    .replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;");
}

/** Surrogate-safe truncation with … when cut. */
export function truncateText(text, max) {
  let s = String(text ?? "");
  if (s.length <= max) return s;
  s = s.slice(0, max);
  const last = s.charCodeAt(s.length - 1);
  if (last >= 0xd800 && last <= 0xdbff) s = s.slice(0, -1);
  return s + "…";
}

function safeCut(text, cut) {
  // Never split a surrogate pair or an HTML entity (&...;).
  if (cut > 0) {
    const last = text.charCodeAt(cut - 1);
    if (last >= 0xd800 && last <= 0xdbff) cut -= 1;
  }
  const amp = text.lastIndexOf("&", cut - 1);
  const semi = text.lastIndexOf(";", cut - 1);
  if (amp > semi && cut - amp <= 12 && amp > 0) cut = amp;
  return Math.max(1, cut);
}

export function chunkText(text, limit = MAX_TG_LEN) {
  text = String(text ?? "");
  if (text.length <= limit) return [text];
  const chunks = [];
  let rest = text;
  while (rest.length > limit) {
    let cut = rest.lastIndexOf("\n", limit);
    const atNewline = cut >= limit / 3;
    if (!atNewline) cut = limit;
    cut = safeCut(rest, cut);
    chunks.push(rest.slice(0, cut));
    rest = rest.slice(cut).replace(/^\n+/, "");
  }
  if (rest) chunks.push(rest);
  return chunks;
}

export function stripHtml(htmlText) {
  let text = String(htmlText ?? "");
  text = text.replace(/<(script|style)[^>]*>[\s\S]*?<\/\1>/gi, " ");
  text = text.replace(/<br\s*\/?>/gi, "\n");
  text = text.replace(/<\/(p|div|tr|li|h[1-6])>/gi, "\n");
  text = text.replace(/<[^>]+>/g, " ");
  text = text
    .replace(/&nbsp;/gi, " ").replace(/&lt;/gi, "<").replace(/&gt;/gi, ">")
    .replace(/&quot;/gi, '"').replace(/&#39;|&apos;/gi, "'")
    .replace(/&#(\d+);/g, (_, n) => safeCodePoint(Number(n)))
    .replace(/&amp;/gi, "&");
  return text.replace(/[ \t]+/g, " ").replace(/\n{3,}/g, "\n\n").trim();
}

// ------------------------------------------------------- rich messages
// Bot API 10.1+ Rich Messages: email HTML is converted to the allowlisted
// Rich HTML tag set (no CSS, no scripts). External images are NOT embedded
// (they would auto-load from the sender's server = tracking); they become
// tappable links instead. Anything Telegram rejects falls back to the
// classic chunked message in showEmail. Mirrors main.py.

export const RICH_MAX_LEN = 30000;
const RICH_SKIP = new Set(["script", "style", "head", "title", "meta", "link",
  "noscript", "iframe", "form", "input", "button", "select", "textarea",
  "svg", "object", "embed", "video", "audio", "source"]);
const RICH_INLINE = new Set(["b", "strong", "i", "em", "u", "ins", "s",
  "strike", "del", "code", "mark", "sub", "sup"]);
const RICH_BLOCK = new Set(["p", "h1", "h2", "h3", "h4", "h5", "h6", "ul",
  "ol", "li", "blockquote", "pre", "table", "thead", "tbody", "tfoot", "tr",
  "th", "td", "caption", "details", "summary", "figure", "figcaption", "footer"]);
const RICH_AS_P = new Set(["div", "section", "article", "header", "main",
  "center", "address", "fieldset"]);
const RICH_VOID = new Set(["br", "hr", "img", "meta", "link", "input", "source"]);

function richHref(value) {
  const href = String(value || "").trim();
  return /^(https?:\/\/|mailto:|tel:)/i.test(href) ? href : "";
}

function safeCodePoint(n) {
  // Invalid code points (out of range / surrogates) are dropped, never crash.
  return Number.isInteger(n) && n >= 0 && n <= 0x10ffff &&
    !(n >= 0xd800 && n <= 0xdfff) ? String.fromCodePoint(n) : "";
}

function decodeEntities(text) {
  return String(text)
    .replace(/&nbsp;/gi, " ").replace(/&lt;/gi, "<").replace(/&gt;/gi, ">")
    .replace(/&quot;/gi, '"').replace(/&#39;|&apos;/gi, "'")
    .replace(/&#x([0-9a-f]+);/gi, (_, n) => safeCodePoint(parseInt(n, 16)))
    .replace(/&#(\d+);/g, (_, n) => safeCodePoint(Number(n)))
    .replace(/&amp;/gi, "&");
}

export function emailHtmlToRich(htmlText) {
  if (!htmlText) return "";
  const out = [];
  const stack = [];
  let skipDepth = 0;
  let blocks = 0;
  const closeTo = (tag) => {
    if (!stack.includes(tag)) return;
    while (stack.length) {
      const top = stack.pop();
      out.push(`</${top}>`);
      if (top === tag) break;
    }
  };
  const open = (tag, attrs = "") => {
    if (RICH_BLOCK.has(tag) && tag !== "li") closeTo("p");
    if (RICH_BLOCK.has(tag)) blocks++;
    out.push(`<${tag}${attrs}>`);
    stack.push(tag);
  };
  const tokenRe = /<!--[\s\S]*?-->|<\/?[a-zA-Z][^>]*>|[^<]+|</g;
  let m;
  while ((m = tokenRe.exec(String(htmlText))) !== null) {
    const tok = m[0];
    if (tok.startsWith("<!--")) continue;
    if (!tok.startsWith("<") || tok === "<") {
      if (skipDepth) continue;
      let data = decodeEntities(tok);
      if (!stack.includes("pre")) data = data.replace(/\s+/g, " ");
      if (data.trim() || (stack.includes("pre") && data)) out.push(htmlEscape(data));
      continue;
    }
    const tagMatch = tok.match(/^<(\/?)([a-zA-Z0-9]+)([\s\S]*?)\/?>$/);
    if (!tagMatch) continue;
    const closing = tagMatch[1] === "/";
    let tag = tagMatch[2].toLowerCase();
    const attrText = tagMatch[3] || "";
    const attr = {};
    for (const am of attrText.matchAll(/([a-zA-Z-]+)(?:\s*=\s*(?:"([^"]*)"|'([^']*)'|([^\s>]+)))?/g)) {
      attr[am[1].toLowerCase()] = decodeEntities(am[2] ?? am[3] ?? am[4] ?? "");
    }
    if (closing) {
      if (skipDepth) {
        if (!RICH_VOID.has(tag)) skipDepth--;
        continue;
      }
      if (RICH_AS_P.has(tag)) tag = "p";
      if (tag === "a" && stack.includes("a-unwrap")) {
        while (stack.length && stack.pop() !== "a-unwrap") { /* pop */ }
        continue;
      }
      if (RICH_INLINE.has(tag) || RICH_BLOCK.has(tag) || tag === "a") closeTo(tag);
      continue;
    }
    if (skipDepth || RICH_SKIP.has(tag)) {
      if (!RICH_VOID.has(tag)) skipDepth++;
      continue;
    }
    if (tag === "br") out.push("<br>");
    else if (tag === "hr") { closeTo("p"); out.push("<hr/>"); blocks++; }
    else if (tag === "img") {
      const src = richHref(attr.src);
      const alt = String(attr.alt || "").trim();
      const label = "🖼️ " + (alt || "تصویر");
      if (src) out.push(`<a href="${htmlEscape(src).replace(/"/g, "&quot;")}">${htmlEscape(label)}</a>`);
      else if (alt) out.push(htmlEscape(label));
    } else if (tag === "a") {
      const href = richHref(attr.href);
      if (href) open("a", ` href="${htmlEscape(href).replace(/"/g, "&quot;")}"`);
      else stack.push("a-unwrap");
    } else if (RICH_AS_P.has(tag)) {
      open("p");
    } else if (RICH_INLINE.has(tag) || RICH_BLOCK.has(tag)) {
      let extra = "";
      if (tag === "td" || tag === "th") {
        for (const name of ["colspan", "rowspan"]) {
          if (/^\d+$/.test(attr[name] || "")) extra += ` ${name}="${attr[name]}"`;
        }
        if (["left", "center", "right"].includes(attr.align)) extra += ` align="${attr.align}"`;
      } else if (tag === "ol") {
        if (/^\d+$/.test(attr.start || "")) extra += ` start="${attr.start}"`;
        if (["1", "a", "A", "i", "I"].includes(attr.type)) extra += ` type="${attr.type}"`;
        if ("reversed" in attr) extra += " reversed";
      } else if (tag === "li" && /^-?\d+$/.test(attr.value || "")) {
        extra += ` value="${attr.value}"`;
      }
      open(tag, extra);
    }
    // unknown tags (span, font, small, ...): unwrap, keep the text
  }
  while (stack.length) {
    const top = stack.pop();
    if (top !== "a-unwrap") out.push(`</${top}>`);
  }
  if (blocks > 450) return "";
  return out.join("")
    .replace(/<p>\s*<\/p>/g, "")
    .replace(/(<br>\s*){3,}/g, "<br><br>")
    .trim();
}

export function plainTextToRich(text) {
  return String(text || "").trim().split(/\n\s*\n/)
    .map((para) => para.trim())
    .filter(Boolean)
    .map((para) => `<p>${htmlEscape(para).replace(/\n/g, "<br>")}</p>`)
    .join("");
}

export function humanSize(n) {
  n = Number(n) || 0;
  for (const unit of ["B", "KB", "MB", "GB"]) {
    if (n < 1024 || unit === "GB") {
      return unit === "B" ? `${Math.round(n)} B` : `${n.toFixed(1)} ${unit}`;
    }
    n /= 1024;
  }
  return `${n} B`;
}

// Callback data format is identical to main.py so buttons sent by either
// instance keep working on the other.
export const CB = { HOME: "home", CREATE: "create", LIST: "list", INBOX: "inbox",
  CANCEL: "cancel", NOOP: "noop", SEARCH: "search", STARRED: "starred",
  STATS: "stats", AI: "ai", AI_ADD: "aiadd" };
export const cbDomain = (i) => `d:${Number(i)}`;
export const cbView = (id) => `v:${Number(id)}`;
export const cbDeleteAsk = (address) => `x:${String(address).trim().toLowerCase()}`;
export const cbDeleteYes = (address) => `y:${String(address).trim().toLowerCase()}`;
export const cbAddress = (address) => `a:${String(address).trim().toLowerCase()}`;
export const cbAddressPage = (page, address) =>
  `p:${Number(page)}:${String(address).trim().toLowerCase()}`;
export const cbDeleteEmail = (id) => `del:${Number(id)}`;
export const cbCreateRandom = (i) => `cr:${Number(i)}`;
export const cbCreateCustom = (i) => `cn:${Number(i)}`;
export const cbStar = (id) => `star:${Number(id)}`;
export const cbAttachments = (id) => `att:${Number(id)}`;
export const cbStarredPage = (page) => `sp:${Number(page)}`;
export const cbSearchPage = (page) => `qp:${Number(page)}`;
export const cbListPage = (page) => `lp:${Number(page)}`;
export const cbInboxPage = (page) => `ip:${Number(page)}`;
export const cbBlock = (id) => `blk:${Number(id)}`;
export const EXPIRY_HOURS = [0, 1, 24, 720];
export const cbExpiry = (i, hours) => `exp:${Number(i)}:${Number(hours)}`;
export const cbExpiryCustom = (i, hours) => `expc:${Number(i)}:${Number(hours)}`;

export const INBOX_PAGE_SIZE = 5;
export const ADDRESS_PAGE_SIZE = 10;

export function faDigits(value) {
  return String(value).replace(/[0-9]/g, (d) => "۰۱۲۳۴۵۶۷۸۹"[Number(d)]);
}

/** Extract a verification code from subject/body, or "" if none.
 * Persian/Arabic digits are normalized. A 4-8 digit number near a
 * keyword (code/otp/verification/کد/تایید/...) wins; otherwise a
 * standalone 6-digit number in the subject or start of the body.
 * Year-like numbers (1900-2099 alone) and long phone-like runs are
 * rejected. Pure helper, mirrored in main.py. */
export function extractOtpCode(subject, text) {
  const norm = (s) => String(s ?? "")
    .replace(/[۰-۹]/g, (d) => String("۰۱۲۳۴۵۶۷۸۹".indexOf(d)))
    .replace(/[٠-٩]/g, (d) => String("٠١٢٣٤٥٦٧٨٩".indexOf(d)));
  const subj = norm(subject);
  const body = norm(text);
  const isYear = (code) => code.length === 4 &&
    Number(code) >= 1900 && Number(code) <= 2099;
  const keywords = ["code", "otp", "verification", "verify", "passcode",
    "کد", "تایید", "تأیید", "رمز یکبار", "رمز یک‌بار"];
  for (const hay of [subj, body]) {
    const lower = hay.toLowerCase();
    for (const kw of keywords) {
      let idx = lower.indexOf(kw);
      while (idx !== -1) {
        const window = hay.slice(Math.max(0, idx - 40), idx + kw.length + 40);
        for (const m of window.matchAll(/(?<!\d)(\d{4,8})(?!\d)/g)) {
          if (!isYear(m[1])) return m[1];
        }
        idx = lower.indexOf(kw, idx + kw.length);
      }
    }
  }
  for (const hay of [subj, body.slice(0, 500)]) {
    for (const m of hay.matchAll(/(?<!\d)(\d{6})(?!\d)/g)) {
      return m[1];
    }
  }
  return "";
}

/** Normalize a sender header to the bare lowercase address used as the
 * blocked_senders key (message.from in the email Worker is bare). */
export function senderKey(sender) {
  const s = String(sender ?? "").trim();
  const m = s.match(/<([^<>\s]+@[^<>\s]+)>/);
  return (m ? m[1] : s).trim().toLowerCase();
}

/** '2026-12-16T18:03:00Z' -> '📅 چهارشنبه ۲۶ آذر ۱۴۰۵ - ساعت ۲۱:۳۳ تهران' ('' if unparsable). */
export function faDatetimeLine(isoText) {
  try {
    const date = new Date(String(isoText || ""));
    if (Number.isNaN(date.getTime())) return "";
    const parts = new Intl.DateTimeFormat("fa-IR-u-ca-persian", {
      timeZone: "Asia/Tehran", weekday: "long", day: "numeric",
      month: "long", year: "numeric", hour: "2-digit", minute: "2-digit",
      hour12: false,
    }).formatToParts(date);
    const get = (type) => (parts.find((p) => p.type === type) || {}).value || "";
    const year = get("year").replace(/\s*هجری شمسی\s*$/, "").trim();
    return `📅 ${get("weekday")} ${get("day")} ${get("month")} ${year} - ساعت ${get("hour")}:${get("minute")} تهران`;
  } catch (_) {
    return "";
  }
}

/** -> {page, totalPages, offset} with page clamped; empty inbox is 1/1. */
export function paginate(total, page, perPage = INBOX_PAGE_SIZE) {
  total = Math.max(0, Math.floor(Number(total) || 0));
  perPage = Math.max(1, Math.floor(Number(perPage) || INBOX_PAGE_SIZE));
  const totalPages = Math.max(1, Math.ceil(total / perPage));
  let p = Math.floor(Number(page));
  if (!Number.isFinite(p)) p = 1;
  p = Math.min(Math.max(1, p), totalPages);
  return { page: p, totalPages, offset: (p - 1) * perPage };
}

export function isDeleteWord(text) {
  const t = String(text ?? "").trim();
  return t === "حذف" || t === "حذف کن";
}

const ADDRESS_RE = /^[^@\s:'"]+@[^@\s:'"]+$/;
export function validAddress(address) {
  return ADDRESS_RE.test(String(address ?? "").trim());
}

const RESERVED_LOCAL_PARTS = new Set(
  ["postmaster", "abuse", "admin", "webmaster", "hostmaster"]);
const LOCAL_PART_RE = /^[a-z0-9][a-z0-9._-]{0,28}[a-z0-9]$/;
/** Custom address name: 2-30 chars, lowercase letters/digits/./-/_,
 * must start and end alphanumeric, reserved names rejected. */
export function validLocalPart(name) {
  const n = String(name ?? "");
  return n.length >= 2 && n.length <= 30 && LOCAL_PART_RE.test(n) &&
    !RESERVED_LOCAL_PARTS.has(n);
}

/** Union of bot-created addresses and D1 recipients for the inbox first
 * level. Pure helper (tested): mail addresses first by latest email id
 * desc, then zero-mail addresses alphabetically. Recipients whose rule
 * was deleted still appear if they have mail. */
export function mergeInboxAddresses(ruleAddresses, recipientRows) {
  const merged = new Map();
  for (const raw of ruleAddresses || []) {
    const address = String(raw ?? "").trim();
    if (validAddress(address) && !merged.has(address.toLowerCase())) {
      merged.set(address.toLowerCase(), { address, count: 0, latest: 0, unread: 0 });
    }
  }
  for (const row of recipientRows || []) {
    const address = String(row?.recipient ?? "").trim();
    if (!validAddress(address)) continue;
    const key = address.toLowerCase();
    const entry = merged.get(key) || { address, count: 0, latest: 0, unread: 0 };
    entry.count = Number(row.c) || 0;
    entry.latest = Number(row.m) || 0;
    entry.unread = Number(row.u) || 0;
    merged.set(key, entry);
  }
  return [...merged.values()].sort((a, b) => {
    const aMail = a.count > 0, bMail = b.count > 0;
    if (aMail !== bMail) return aMail ? -1 : 1;
    if (aMail && b.latest !== a.latest) return b.latest - a.latest;
    return a.address.toLowerCase().localeCompare(b.address.toLowerCase());
  });
}

export function decodeCallback(data) {
  try {
    const parts = String(data ?? "").split(":");
    const head = parts[0];
    if ([CB.HOME, CB.CREATE, CB.LIST, CB.INBOX, CB.CANCEL, CB.NOOP,
         CB.SEARCH, CB.STARRED, CB.STATS, CB.AI, CB.AI_ADD,
         "wisp_ok"].includes(head) && parts.length === 1) {
      return { action: head, args: [] };
    }
    if (head === "d" && parts.length === 2 && /^\d+$/.test(parts[1])) {
      return { action: "domain", args: [Number(parts[1])] };
    }
    if (head === "v" && parts.length === 2 && /^\d+$/.test(parts[1])) {
      return { action: "view", args: [Number(parts[1])] };
    }
    if ((head === "x" || head === "y") && parts.length === 2 && validAddress(parts[1])) {
      return { action: head === "x" ? "delete_ask" : "delete_yes",
               args: [parts[1].trim().toLowerCase()] };
    }
    if (head === "a" && parts.length === 2 && validAddress(parts[1])) {
      return { action: "address_inbox", args: [parts[1].trim().toLowerCase(), 1] };
    }
    if (head === "p" && parts.length === 3 && /^\d+$/.test(parts[1]) &&
        Number(parts[1]) >= 1 && validAddress(parts[2])) {
      return { action: "address_inbox", args: [parts[2].trim().toLowerCase(), Number(parts[1])] };
    }
    if (head === "del" && parts.length === 2 && /^\d+$/.test(parts[1])) {
      return { action: "delete_email", args: [Number(parts[1])] };
    }
    if ((head === "sp" || head === "qp") && parts.length === 2 &&
        /^\d+$/.test(parts[1]) && Number(parts[1]) >= 1) {
      return { action: head === "sp" ? "starred_page" : "search_page",
               args: [Number(parts[1])] };
    }
    if ((head === "lp" || head === "ip") && parts.length === 2 &&
        /^\d+$/.test(parts[1]) && Number(parts[1]) >= 1) {
      return { action: head === "lp" ? "list_page" : "inbox_page",
               args: [Number(parts[1])] };
    }
    if (head === "star" && parts.length === 2 && /^\d+$/.test(parts[1])) {
      return { action: "toggle_star", args: [Number(parts[1])] };
    }
    if (head === "att" && parts.length === 2 && /^\d+$/.test(parts[1])) {
      return { action: "attachments", args: [Number(parts[1])] };
    }
    if (head === "blk" && parts.length === 2 && /^\d+$/.test(parts[1])) {
      return { action: "toggle_block", args: [Number(parts[1])] };
    }
    if ((head === "cr" || head === "cn") && parts.length === 2 && /^\d+$/.test(parts[1])) {
      return { action: head === "cr" ? "create_random" : "create_custom",
               args: [Number(parts[1])] };
    }
    if ((head === "exp" || head === "expc") && parts.length === 3 &&
        /^\d+$/.test(parts[1]) && EXPIRY_HOURS.includes(Number(parts[2]))) {
      return { action: head === "exp" ? "expiry_random" : "expiry_custom",
               args: [Number(parts[1]), Number(parts[2])] };
    }
    if (["aimodel", "aidflt", "aitest", "aidel", "aidely", "tr"].includes(head) &&
        parts.length === 2 && /^\d+$/.test(parts[1]) && Number(parts[1]) >= 1) {
      const actions = { aimodel: "ai_model", aidflt: "ai_default",
        aitest: "ai_test", aidel: "ai_delete_ask",
        aidely: "ai_delete_yes", tr: "translate" };
      return { action: actions[head], args: [Number(parts[1])] };
    }
    if (head === "aipick" && parts.length === 2 && /^\d+$/.test(parts[1])) {
      return { action: "ai_pick", args: [Number(parts[1])] };
    }
    if (head === "aiman" && parts.length === 1) {
      return { action: "ai_manual", args: [] };
    }
    if ((head === "bulkdel" || head === "bulkdely" || head === "readall") &&
        parts.length === 2 && validAddress(parts[1])) {
      return { action: head === "bulkdel" ? "bulk_delete_ask"
               : head === "bulkdely" ? "bulk_delete_yes" : "read_all",
               args: [parts[1].trim().toLowerCase()] };
    }
  } catch (_) { /* fall through */ }
  return { action: "unknown", args: [] };
}

export function callbackOk(data) {
  return new TextEncoder().encode(String(data)).length <= 64;
}

/**
 * Failover decision for the cron tick.
 * - 'takeover'      primary heartbeat stale, backup not active yet
 * - 'notify'        backup active, heartbeat still stale (expected)
 * - 'handback_state' backup active but heartbeat fresh again: primary is
 *                   back (it deletes the webhook itself); just fix mode
 * - 'idle'          primary active and healthy
 */
export function failoverDecision({ now, heartbeatAt, mode, threshold }) {
  const hb = Number(heartbeatAt);
  const age = Number.isFinite(hb) && hb > 0 ? Math.max(0, now - hb) : Infinity;
  const stale = age > Number(threshold || 90);
  if (mode === "worker") return stale ? "notify" : "handback_state";
  return stale ? "takeover" : "idle";
}

export function mergeLastNotified(shared, maxEmailId) {
  if (shared !== null && shared !== undefined && shared !== "") {
    const v = Number(shared);
    if (Number.isFinite(v)) return v;
  }
  const m = Number(maxEmailId);
  return Number.isFinite(m) ? m : 0;
}

// ------------------------------------------------------- MIME extraction
// Pragmatic, dependency-free extractor: headers, RFC2047 encoded-words,
// multipart splitting, base64 / quoted-printable bodies, HTML fallback,
// attachment name+size. Not a full MIME library (nested message/rfc822
// and exotic charsets may degrade; the Gmail forward keeps the original).

function base64ToBytes(b64) {
  const clean = String(b64).replace(/[^A-Za-z0-9+/=]/g, "");
  const bin = atob(clean);
  const bytes = new Uint8Array(bin.length);
  for (let i = 0; i < bin.length; i++) bytes[i] = bin.charCodeAt(i);
  return bytes;
}

function decodeBytes(bytes, charset) {
  try {
    return new TextDecoder(charset || "utf-8", { fatal: false }).decode(bytes);
  } catch (_) {
    return new TextDecoder("utf-8", { fatal: false }).decode(bytes);
  }
}

function quotedPrintableToBytes(text) {
  const bytes = [];
  const s = String(text).replace(/=\r?\n/g, ""); // soft line breaks
  for (let i = 0; i < s.length; i++) {
    if (s[i] === "=" && /^[0-9A-Fa-f]{2}$/.test(s.slice(i + 1, i + 3))) {
      bytes.push(parseInt(s.slice(i + 1, i + 3), 16));
      i += 2;
    } else {
      bytes.push(s.charCodeAt(i) & 0xff);
    }
  }
  return new Uint8Array(bytes);
}

function decodeQuotedPrintable(text, charset) {
  return decodeBytes(quotedPrintableToBytes(text), charset);
}

export function decodeEncodedWords(text) {
  return String(text ?? "").replace(
    /=\?([^?]+)\?([bBqQ])\?([^?]*)\?=/g,
    (_, charset, encoding, payload) => {
      try {
        if (encoding.toLowerCase() === "b") {
          return decodeBytes(base64ToBytes(payload), charset);
        }
        return decodeQuotedPrintable(payload.replace(/_/g, " "), charset);
      } catch (_) {
        return payload;
      }
    });
}

function splitHeadersBody(raw) {
  const text = String(raw ?? "");
  const match = text.match(/\r?\n\r?\n/);
  if (!match) return { headers: {}, body: text };
  const headText = text.slice(0, match.index).replace(/\r?\n[ \t]+/g, " ");
  const body = text.slice(match.index + match[0].length);
  const headers = {};
  for (const line of headText.split(/\r?\n/)) {
    const idx = line.indexOf(":");
    if (idx > 0) headers[line.slice(0, idx).trim().toLowerCase()] = line.slice(idx + 1).trim();
  }
  return { headers, body };
}

function headerParams(value) {
  const params = {};
  const parts = String(value ?? "").split(";");
  const main = (parts.shift() || "").trim().toLowerCase();
  for (const part of parts) {
    const idx = part.indexOf("=");
    if (idx < 0) continue;
    const key = part.slice(0, idx).trim().toLowerCase();
    let val = part.slice(idx + 1).trim().replace(/^"|"$/g, "");
    if (key.endsWith("*")) { // RFC 5987: charset''percent-encoded
      const pieces = val.split("'");
      if (pieces.length >= 3) {
        try { val = decodeURIComponent(pieces.slice(2).join("'")); } catch (_) { /* keep raw */ }
      }
      params[key.slice(0, -1)] = val;
    } else {
      params[key] = val;
    }
  }
  return { main, params };
}

function decodePartBody(body, encoding, charset) {
  const enc = String(encoding || "").toLowerCase();
  try {
    if (enc === "base64") return decodeBytes(base64ToBytes(body), charset);
    if (enc === "quoted-printable") return decodeQuotedPrintable(body, charset);
  } catch (_) { /* fall through to raw */ }
  return String(body ?? "");
}

/** Raw bytes of a MIME part body (for attachment download). */
function partBytes(body, encoding) {
  const enc = String(encoding || "").toLowerCase();
  try {
    if (enc === "base64") return base64ToBytes(body);
    if (enc === "quoted-printable") return quotedPrintableToBytes(body);
  } catch (_) { /* fall through to UTF-8 */ }
  return new TextEncoder().encode(String(body ?? ""));
}

function walkParts(headers, body, out) {
  const { main: ctype, params } = headerParams(headers["content-type"] || "text/plain");
  const disposition = headerParams(headers["content-disposition"] || "");
  const filename = disposition.params.filename || params.name || "";
  if (ctype.startsWith("multipart/") && params.boundary) {
    const boundary = params.boundary;
    const segments = String(body).split("--" + boundary);
    for (const segment of segments.slice(1)) {
      if (segment.startsWith("--")) break; // closing boundary
      const cleaned = segment.replace(/^\r?\n/, "").replace(/\r?\n$/, "");
      const sub = splitHeadersBody(cleaned);
      walkParts(sub.headers, sub.body, out);
    }
    return;
  }
  const encoding = headers["content-transfer-encoding"] || "";
  if (filename || disposition.main === "attachment") {
    const data = partBytes(body, encoding);
    out.attachments.push({
      name: decodeEncodedWords(filename || "attachment"),
      size: data.length,
      contentType: ctype || "application/octet-stream",
      data,
    });
  } else if (ctype === "text/plain") {
    out.plain.push(decodePartBody(body, encoding, params.charset));
  } else if (ctype === "text/html") {
    out.html.push(decodePartBody(body, encoding, params.charset));
  }
}

export function parseEmail(rawText) {
  const result = { subject: "", sender: "", recipient: "", date: "", text: "", html: "", attachments: [], preview: "" };
  if (!rawText) return result;
  try {
    const { headers, body } = splitHeadersBody(rawText);
    result.subject = decodeEncodedWords(headers.subject || "");
    result.sender = decodeEncodedWords(headers.from || "");
    result.recipient = decodeEncodedWords(headers.to || "");
    result.date = headers.date || "";
    const out = { plain: [], html: [], attachments: [] };
    walkParts(headers, body, out);
    result.attachments = out.attachments;
    result.html = out.html.join("\n");
    let text = out.plain.filter(Boolean).join("\n").trim();
    if (!text && out.html.length) text = stripHtml(out.html.join("\n"));
    result.text = text;
  } catch (_) {
    result.text = String(rawText).slice(0, 20000);
  }
  result.preview = result.text.replace(/\s+/g, " ").trim().slice(0, 200);
  return result;
}

// ------------------------------------------------------------------ config

function getConfig(env) {
  let domains = [];
  try {
    const parsed = typeof env.DOMAINS_JSON === "string"
      ? JSON.parse(env.DOMAINS_JSON || "{}") : (env.DOMAINS_JSON || {});
    domains = Object.entries(parsed)
      .filter(([d, z]) => String(d).trim() && String(z).trim())
      .map(([d, z]) => [String(d).trim().toLowerCase(), String(z).trim()]);
  } catch (_) { domains = []; }
  return {
    botToken: env.BOT_TOKEN || "",
    ownerId: Number(env.OWNER_ID || 0),
    cfApiToken: env.CF_API_TOKEN || "",
    cfAccountId: env.CF_ACCOUNT_ID || "",
    domains,
    workerName: env.WORKER_NAME || "mail-bridge",
    webhookSecret: env.WEBHOOK_SECRET || "",
    backupWorkerUrl: String(env.BACKUP_WORKER_URL || "").replace(/\/+$/, ""),
    failoverAfterSeconds: Math.max(30, Number(env.FAILOVER_AFTER_SECONDS || 90)),
  };
}

// ----------------------------------------------------------------- clients

async function telegramCall(cfg, method, payload = {}) {
  const resp = await fetch(`${TELEGRAM_API}${cfg.botToken}/${method}`, {
    method: "POST",
    headers: { "content-type": "application/json" },
    body: JSON.stringify(payload),
  });
  const data = await resp.json().catch(() => ({}));
  if (!data.ok) {
    const err = new Error(data.description || `Telegram HTTP ${resp.status}`);
    err.status = resp.status;
    throw err;
  }
  return data.result;
}

function tgSend(cfg, chatId, text, keyboard) {
  const payload = { chat_id: chatId, text, parse_mode: "HTML", disable_web_page_preview: true };
  if (keyboard) payload.reply_markup = { inline_keyboard: keyboard };
  return telegramCall(cfg, "sendMessage", payload);
}

function tgSendRich(cfg, chatId, richHtml, keyboard) {
  const payload = {
    chat_id: chatId,
    rich_message: { html: richHtml, is_rtl: true, skip_entity_detection: true },
  };
  if (keyboard) payload.reply_markup = { inline_keyboard: keyboard };
  return telegramCall(cfg, "sendRichMessage", payload);
}

async function tgEdit(cfg, chatId, messageId, text, keyboard) {
  const payload = { chat_id: chatId, message_id: messageId, text, parse_mode: "HTML", disable_web_page_preview: true };
  if (keyboard) payload.reply_markup = { inline_keyboard: keyboard };
  try {
    return await telegramCall(cfg, "editMessageText", payload);
  } catch (err) {
    if (/not modified/i.test(String(err?.message || err))) return null;
    return tgSend(cfg, chatId, text, keyboard);
  }
}

async function cfCall(cfg, path, method = "GET", body) {
  const resp = await fetch(CLOUDFLARE_API + path, {
    method,
    headers: {
      Authorization: `Bearer ${cfg.cfApiToken}`,
      "content-type": "application/json",
    },
    body: body === undefined ? undefined : JSON.stringify(body),
  });
  const data = await resp.json().catch(() => ({}));
  if (!resp.ok || data.success === false) {
    const detail = (data.errors || []).map((e) => e.message || String(e)).join("; ");
    const err = new Error(detail || `Cloudflare HTTP ${resp.status}`);
    err.status = resp.status;
    throw err;
  }
  return data;
}

async function listRules(cfg, zoneId) {
  const rules = [];
  let page = 1;
  while (true) {
    const data = await cfCall(cfg, `/zones/${zoneId}/email/routing/rules?page=${page}&per_page=50`);
    const batch = data.result || [];
    rules.push(...batch);
    const totalPages = Number(data.result_info?.total_pages || 1);
    if (page >= totalPages || !batch.length) return rules;
    page += 1;
  }
}

export function ruleAddress(rule) {
  for (const m of rule.matchers || []) {
    if (m.field === "to" && m.value) return String(m.value);
  }
  const name = String(rule.name || "");
  return name.startsWith("tg-bot:") ? name.slice("tg-bot:".length) : name;
}

export function isBotRule(rule, workerName) {
  if (String(rule.name || "").startsWith("tg-bot:")) return true;
  return (rule.actions || []).some(
    (a) => a.type === "worker" && (a.value || []).includes(workerName));
}

// ------------------------------------------------------------- D1 state

async function ensureBotState(env) {
  await env.DB.prepare(
    "CREATE TABLE IF NOT EXISTS bot_state (key TEXT PRIMARY KEY, value TEXT NOT NULL)"
  ).run();
}

async function getBotState(env) {
  const { results } = await env.DB.prepare("SELECT key, value FROM bot_state").all();
  const state = {};
  for (const row of results || []) state[String(row.key)] = row.value;
  return state;
}

async function setBotState(env, key, value) {
  await env.DB.prepare(
    "INSERT INTO bot_state (key, value) VALUES (?, ?) " +
    "ON CONFLICT(key) DO UPDATE SET value = excluded.value"
  ).bind(String(key), String(value)).run();
}

// is_read / is_starred columns, added once per isolate (cached promise)
// so steady-state requests pay no extra D1 queries.
let emailColumnsReady = null;
export function ensureEmailColumns(env) {
  if (!emailColumnsReady) {
    emailColumnsReady = (async () => {
      const { results } = await env.DB.prepare("PRAGMA table_info(emails)").all();
      const names = new Set((results || []).map((r) => String(r.name)));
      for (const col of ["is_read", "is_starred"]) {
        if (!names.has(col)) {
          await env.DB.prepare(
            `ALTER TABLE emails ADD COLUMN ${col} INTEGER NOT NULL DEFAULT 0`).run();
        }
      }
    })().catch((err) => { emailColumnsReady = null; throw err; });
  }
  return emailColumnsReady;
}

// Catch-all architecture: valid addresses live in D1 `addresses`, not in
// per-address Email Routing rules (Cloudflare caps rules per zone).
// One-time migration from existing tg-bot rules + known recipients.
let addressesReady = null;
export function ensureAddresses(env, cfg) {
  if (!addressesReady) {
    addressesReady = (async () => {
      await env.DB.prepare(
        "CREATE TABLE IF NOT EXISTS addresses " +
        "(address TEXT PRIMARY KEY, created_at TEXT NOT NULL DEFAULT '')"
      ).run();
      const { results: cols } = await env.DB.prepare(
        "PRAGMA table_info(addresses)").all();
      if (!(cols || []).some((c) => String(c.name) === "expires_at")) {
        await env.DB.prepare(
          "ALTER TABLE addresses ADD COLUMN expires_at INTEGER").run();
      }
      await ensureBotState(env);
      const imported = await getStateValue(env, "addresses_imported");
      if (imported !== null && String(imported) !== "") return;
      const row = await env.DB.prepare(
        "SELECT COUNT(*) AS c FROM addresses").first();
      if (Number(row?.c || 0) > 0) {
        await setBotState(env, "addresses_imported", "1");
        return;
      }
      const found = new Set();
      let migrationFailed = false;
      try {
        for (const { rule } of await collectMyRules(cfg)) {
          const address = ruleAddress(rule).trim().toLowerCase();
          if (validAddress(address)) found.add(address);
        }
      } catch (err) {
        migrationFailed = true;
        console.error("addresses migration (rules) failed:", err.message || err);
      }
      try {
        const { results } = await env.DB.prepare(
          "SELECT DISTINCT lower(recipient) AS r FROM emails").all();
        for (const r of results || []) {
          if (validAddress(r.r)) found.add(String(r.r).trim().toLowerCase());
        }
      } catch (err) {
        migrationFailed = true;
        console.error("addresses migration (recipients) failed:", err.message || err);
      }
      const now = new Date().toISOString();
      const list = [...found];
      for (let i = 0; i < list.length; i += 50) {
        await env.DB.batch(list.slice(i, i + 50).map((address) =>
          env.DB.prepare(
            "INSERT OR IGNORE INTO addresses (address, created_at) VALUES (?, ?)")
            .bind(address, now)));
      }
      // Only mark the one-time import done after it actually ran, so an
      // intentionally empty table never resurrects deleted addresses,
      // while a failed migration can still retry in a fresh isolate.
      if (!migrationFailed) {
        await setBotState(env, "addresses_imported", "1");
      }
    })().catch((err) => { addressesReady = null; throw err; });
  }
  return addressesReady;
}

async function addressExists(env, address) {
  const row = await env.DB.prepare(
    "SELECT 1 AS x FROM addresses WHERE lower(address) = lower(?)")
    .bind(address).first();
  return !!row;
}

async function insertAddress(env, address, expiresAt = null) {
  await env.DB.prepare(
    "INSERT INTO addresses (address, created_at, expires_at) VALUES (?, ?, ?)")
    .bind(address, new Date().toISOString(), expiresAt).run();
}

function expiryTimestamp(hours) {
  return hours > 0 ? Math.floor(Date.now() / 1000) + hours * 3600 : null;
}

// Blocked senders: mail from them is dropped by the email Worker
// before store/forward. Table created once per isolate (cached).
let blockedSendersReady = null;
export function ensureBlockedSenders(env) {
  if (!blockedSendersReady) {
    blockedSendersReady = env.DB.prepare(
      "CREATE TABLE IF NOT EXISTS blocked_senders " +
      "(sender TEXT PRIMARY KEY, created_at TEXT NOT NULL DEFAULT '')"
    ).run().catch((err) => { blockedSendersReady = null; throw err; });
  }
  return blockedSendersReady;
}

async function isSenderBlocked(env, sender) {
  try {
    await ensureBlockedSenders(env);
    const row = await env.DB.prepare(
      "SELECT 1 AS x FROM blocked_senders WHERE sender = ?")
      .bind(senderKey(sender)).first();
    return !!row;
  } catch (_) {
    return false; // fail-open: never hide the button state on D1 errors
  }
}

async function getStateValue(env, key) {
  const row = await env.DB.prepare(
    "SELECT value FROM bot_state WHERE key = ?").bind(String(key)).first();
  return row ? row.value : null;
}

/** Pending free-text input, shared with the primary via bot_state:
 * pending_action = "search" | "custom:<domainIndex>", pending_at = unix. */
async function setPending(env, action) {
  await ensureBotState(env);
  await setBotState(env, "pending_action", action);
  await setBotState(env, "pending_at", Math.floor(Date.now() / 1000));
}

async function clearPending(env) {
  await setBotState(env, "pending_action", "");
  await setBotState(env, "pending_at", 0);
}

/** pending_custom_name = "name|domainIndex|unixTs"; valid for 600s and
 * only for the domain it was entered for. Returns the name or "". */
export function parsePendingCustomName(value, domainIndex, now) {
  const parts = String(value ?? "").split("|");
  if (parts.length !== 3) return "";
  const [rawName, rawDomain, rawTs] = parts;
  const name = rawName.trim().toLowerCase();
  const ts = Number(rawTs);
  const age = Number(now) - ts;
  if (!validLocalPart(name)) return "";
  if (!/^\d+$/.test(rawDomain.trim()) ||
      Number(rawDomain) !== Number(domainIndex)) return "";
  if (!Number.isFinite(ts) || age < 0 || age >= 600) return "";
  return name;
}

async function clearPendingCustomName(env) {
  await ensureBotState(env);
  await setBotState(env, "pending_custom_name", "");
}

async function ensureBotMessages(env) {
  await env.DB.prepare(
    "CREATE TABLE IF NOT EXISTS bot_messages (" +
    "chat_id INTEGER NOT NULL, message_id INTEGER NOT NULL, " +
    "email_id INTEGER NOT NULL, created_at TEXT NOT NULL DEFAULT '', " +
    "PRIMARY KEY (chat_id, message_id))"
  ).run();
}

/** Map a sent Telegram message to its email for reply-«حذف» deletion.
 * Best-effort: never break sending/notifying. */
async function recordBotMessage(env, chatId, sent, emailId) {
  try {
    const messageId = Number(sent?.message_id);
    if (!messageId) return;
    await ensureBotMessages(env);
    await env.DB.prepare(
      "INSERT OR REPLACE INTO bot_messages (chat_id, message_id, email_id, created_at) " +
      "VALUES (?, ?, ?, ?)"
    ).bind(Number(chatId), messageId, Number(emailId), new Date().toISOString()).run();
  } catch (err) {
    console.error("recordBotMessage failed:", err.message || err);
  }
}

// ----------------------------------------------------------------- screens

function mainKeyboard() {
  return [
    [{ text: "📥 صندوق ورودی", callback_data: CB.INBOX }],
    [{ text: "📧 ساخت ایمیل جدید", callback_data: CB.CREATE }],
    [{ text: "🗑️ ایمیل‌های من (حذف)", callback_data: CB.LIST }],
    [{ text: "🔎 جست‌وجو", callback_data: CB.SEARCH },
     { text: "⭐ ستاره‌دارها", callback_data: CB.STARRED }],
    [{ text: "📊 آمار", callback_data: CB.STATS },
     { text: "🤖 هوش مصنوعی", callback_data: CB.AI }],
  ];
}

function backKeyboard() {
  return [[{ text: "⬅️ بازگشت", callback_data: CB.HOME }]];
}

async function showHome(cfg, chatId, messageId) {
  const text = "سلام 👋\nبه ربات ایمیل دامنه‌هایت خوش آمدی.\n" +
    "ایمیل‌های ورودی همین‌جا به تو اطلاع داده می‌شوند.\n\nیکی را انتخاب کن:";
  if (messageId) await tgEdit(cfg, chatId, messageId, text, mainKeyboard());
  else await tgSend(cfg, chatId, text, mainKeyboard());
}

async function showDomains(cfg, chatId, messageId) {
  const rows = cfg.domains.map(([domain], i) => [
    { text: "🌐 " + domain, callback_data: cbDomain(i) },
  ]);
  rows.push([{ text: "⬅️ بازگشت", callback_data: CB.HOME }]);
  await tgEdit(cfg, chatId, messageId, "یکی را برای ساخت ایمیل انتخاب کن:", rows);
}

async function showDomainChoice(cfg, chatId, messageId, domainIndex) {
  if (!(domainIndex >= 0 && domainIndex < cfg.domains.length)) {
    await tgEdit(cfg, chatId, messageId, "⚠️ دامنه نامعتبر است.", backKeyboard());
    return;
  }
  const [domain] = cfg.domains[domainIndex];
  const rows = [
    [{ text: "🎲 اسم تصادفی", callback_data: cbCreateRandom(domainIndex) }],
    [{ text: "✏️ اسم دلخواه", callback_data: cbCreateCustom(domainIndex) }],
    [{ text: "⬅️ بازگشت", callback_data: CB.CREATE }],
  ];
  await tgEdit(cfg, chatId, messageId,
    `برای دامنه <code>${htmlEscape(domain)}</code> اسم ایمیل چطور باشد؟`, rows);
}

const CUSTOM_NAME_RULES =
  "اسم باید ۲ تا ۳۰ کاراکتر باشد و فقط از حروف کوچک انگلیسی، عدد، " +
  "نقطه، خط تیره و آندرلاین تشکیل شود؛ اول و آخرش هم باید حرف یا عدد باشد.\n" +
  "مثال: <code>shop</code> یا <code>my.mail-1</code>";

async function promptCustomName(env, cfg, chatId, messageId, domainIndex) {
  if (!(domainIndex >= 0 && domainIndex < cfg.domains.length)) {
    await tgEdit(cfg, chatId, messageId, "⚠️ دامنه نامعتبر است.", backKeyboard());
    return;
  }
  const [domain] = cfg.domains[domainIndex];
  await setPending(env, `custom:${domainIndex}`);
  await tgEdit(cfg, chatId, messageId,
    `✏️ اسم دلخواه را بفرست تا آدرس <code>اسم@${htmlEscape(domain)}</code> ساخته شود.\n\n` +
    CUSTOM_NAME_RULES, backKeyboard());
}

async function showExpiryChoice(cfg, chatId, messageId, domainIndex, custom) {
  if (!(domainIndex >= 0 && domainIndex < cfg.domains.length)) {
    await tgSend(cfg, chatId, "⚠️ دامنه نامعتبر است.", backKeyboard());
    return;
  }
  const cb = custom ? cbExpiryCustom : cbExpiry;
  const rows = [
    [{ text: "♾️ بدون انقضا", callback_data: cb(domainIndex, 0) }],
    [{ text: "⏳ یک ساعت", callback_data: cb(domainIndex, 1) },
     { text: "📅 یک روز", callback_data: cb(domainIndex, 24) },
     { text: "🗓️ یک ماه", callback_data: cb(domainIndex, 720) }],
    [{ text: "⬅️ بازگشت", callback_data: CB.CREATE }],
  ];
  const text = "⏳ این آدرس کی منقضی شود؟\n" +
    "پیش‌فرض «بدون انقضا» است؛ آدرس منقضی‌شده خودکار حذف می‌شود.";
  if (messageId) await tgEdit(cfg, chatId, messageId, text, rows);
  else await tgSend(cfg, chatId, text, rows);
}

async function sendCreatedMessage(cfg, chatId, address, expiresAt = null) {
  const keyboard = [
    [{ text: "📋 کپی ایمیل", copy_text: { text: address } }],
    [{ text: "📧 ساخت یکی دیگر", callback_data: CB.CREATE },
     { text: "⬅️ بازگشت", callback_data: CB.HOME }],
  ];
  let text = `✅ ایمیل جدید ساخته شد:\n\n<code>${htmlEscape(address)}</code>\n\n`;
  if (expiresAt) {
    const line = faDatetimeLine(new Date(expiresAt * 1000).toISOString());
    text += `⏳ انقضا: ${line.replace(/^📅 /, "")}\n\n`;
  }
  text += "روی آدرس بزن تا کپی شود. هر ایمیلی به این آدرس بیاید، " +
    "همین‌جا در تلگرام به تو اطلاع داده می‌شود.";
  await tgSend(cfg, chatId, text, keyboard);
}

async function handleCustomName(env, cfg, chatId, domainIndex, rawName) {
  if (!(domainIndex >= 0 && domainIndex < cfg.domains.length)) {
    await tgSend(cfg, chatId, "⚠️ دامنه نامعتبر است.", backKeyboard());
    return;
  }
  const [domain] = cfg.domains[domainIndex];
  const name = String(rawName ?? "").trim().toLowerCase();
  if (!validLocalPart(name)) {
    await setPending(env, `custom:${domainIndex}`);
    await tgSend(cfg, chatId,
      "⚠️ این اسم معتبر نیست.\n" + CUSTOM_NAME_RULES + "\n\nدوباره بفرست:",
      backKeyboard());
    return;
  }
  const address = `${name}@${domain}`;
  try {
    await ensureAddresses(env, cfg);
    if (await addressExists(env, address)) {
      await setPending(env, `custom:${domainIndex}`);
      await tgSend(cfg, chatId,
        `⚠️ این آدرس قبلاً ساخته شده است: <code>${htmlEscape(address)}</code>\n` +
        "یک اسم دیگر بفرست:", backKeyboard());
      return;
    }
  } catch (err) {
    await tgSend(cfg, chatId,
      `⚠️ ساخت ایمیل ناموفق بود.\n<code>${htmlEscape(String(err.message || "خطای نامشخص"))}</code>`,
      backKeyboard());
    return;
  }
  await ensureBotState(env);
  await setBotState(env, "pending_custom_name",
    `${name}|${domainIndex}|${Math.floor(Date.now() / 1000)}`);
  await showExpiryChoice(cfg, chatId, null, domainIndex, true);
}

async function createCustomEmail(env, cfg, chatId, domainIndex, hours) {
  if (!(domainIndex >= 0 && domainIndex < cfg.domains.length)) {
    await tgSend(cfg, chatId, "⚠️ دامنه نامعتبر است.", backKeyboard());
    return;
  }
  const [domain] = cfg.domains[domainIndex];
  const stored = await getStateValue(env, "pending_custom_name");
  const name = parsePendingCustomName(
    stored, domainIndex, Math.floor(Date.now() / 1000));
  // One-shot: consume it whatever happens next, so an old expiry button
  // cannot replay the creation later.
  await clearPendingCustomName(env).catch(() => {});
  if (!name) {
    await tgSend(cfg, chatId,
      "⚠️ اسم دلخواه پیدا نشد؛ از اول شروع کن.", backKeyboard());
    return;
  }
  const address = `${name}@${domain}`;
  const expiresAt = expiryTimestamp(hours);
  try {
    await ensureAddresses(env, cfg);
    if (await addressExists(env, address)) {
      await tgSend(cfg, chatId,
        `⚠️ این آدرس قبلاً ساخته شده است: <code>${htmlEscape(address)}</code>`,
        backKeyboard());
      return;
    }
    await insertAddress(env, address, expiresAt);
  } catch (err) {
    await tgSend(cfg, chatId,
      `⚠️ ساخت ایمیل ناموفق بود.\n<code>${htmlEscape(String(err.message || "خطای نامشخص"))}</code>`,
      backKeyboard());
    return;
  }
  await sendCreatedMessage(cfg, chatId, address, expiresAt);
}

async function createEmail(env, cfg, chatId, domainIndex, hours = 0) {
  if (!(domainIndex >= 0 && domainIndex < cfg.domains.length)) {
    await tgSend(cfg, chatId, "⚠️ دامنه نامعتبر است.", backKeyboard());
    return;
  }
  const [domain] = cfg.domains[domainIndex];
  let lastError = null;
  for (let attempt = 0; attempt < 5; attempt++) {
    const address = `${randomLocalPart()}@${domain}`;
    try {
      await ensureAddresses(env, cfg);
      if (await addressExists(env, address)) continue; // taken -> new name
      await insertAddress(env, address, expiryTimestamp(hours));
    } catch (err) {
      lastError = err;
      if (String(err.message || err).toLowerCase().includes("unique")) continue;
      break;
    }
    await sendCreatedMessage(cfg, chatId, address, expiryTimestamp(hours));
    return;
  }
  await tgSend(cfg, chatId,
    `⚠️ ساخت ایمیل ناموفق بود.\n<code>${htmlEscape(String(lastError?.message || "خطای نامشخص"))}</code>`,
    backKeyboard());
}

async function collectMyRules(cfg) {
  const out = [];
  for (let zi = 0; zi < cfg.domains.length; zi++) {
    const [domain, zoneId] = cfg.domains[zi];
    for (const rule of await listRules(cfg, zoneId)) {
      if (isBotRule(rule, cfg.workerName) && rule.id) out.push({ zi, domain, rule });
    }
  }
  return out;
}

/** Disabled «۳ از ۱۰» indicator + prev/next rows (nav only when needed). */
function pageNavRows(page, totalPages, navCallback) {
  const rows = [[{ text: `${faDigits(page)} از ${faDigits(totalPages)}`, disabled: {} }]];
  const nav = [];
  if (page > 1) nav.push({ text: "⬅️ صفحه قبل", callback_data: navCallback(page - 1) });
  if (page < totalPages) nav.push({ text: "صفحه بعد ➡️", callback_data: navCallback(page + 1) });
  if (nav.length) rows.push(nav);
  return rows;
}

async function showMyEmails(env, cfg, chatId, messageId, page = 1) {
  let total = 0;
  let rowsDb = [];
  try {
    await ensureAddresses(env, cfg);
    const countRow = await env.DB.prepare(
      "SELECT COUNT(*) AS c FROM addresses").first();
    total = Number(countRow?.c || 0);
    const pg0 = paginate(total, page, ADDRESS_PAGE_SIZE);
    const { results } = await env.DB.prepare(
      "SELECT address, expires_at FROM addresses ORDER BY address LIMIT ? OFFSET ?")
      .bind(ADDRESS_PAGE_SIZE, pg0.offset).all();
    rowsDb = results || [];
    page = pg0.page;
    var totalPages = pg0.totalPages;
  } catch (err) {
    await tgEdit(cfg, chatId, messageId,
      `⚠️ گرفتن فهرست ایمیل‌ها ناموفق بود:\n<code>${htmlEscape(err.message || err)}</code>`,
      backKeyboard());
    return;
  }
  if (!total) {
    await tgEdit(cfg, chatId, messageId,
      "هنوز ایمیلی نساخته‌ای.\nاز «📧 ساخت ایمیل جدید» شروع کن.", backKeyboard());
    return;
  }
  const rows = [];
  for (const r of rowsDb) {
    const data = cbDeleteAsk(r.address);
    if (callbackOk(data)) {
      const label = "🗑️ " + r.address + (r.expires_at ? " ⏳" : "");
      rows.push([{ text: label, callback_data: data }]);
    }
  }
  rows.push(...pageNavRows(page, totalPages, cbListPage));
  rows.push([{ text: "⬅️ بازگشت", callback_data: CB.HOME }]);
  await tgEdit(cfg, chatId, messageId,
    `ایمیل‌های تو (${faDigits(total)} آدرس):\nبرای حذف، روی هرکدام بزن:`, rows);
}

async function askDelete(cfg, chatId, messageId, address) {
  const rows = [[
    { text: "✅ بله، حذف شود", callback_data: cbDeleteYes(address) },
    { text: "❌ نه", callback_data: CB.LIST },
  ]];
  await tgEdit(cfg, chatId, messageId,
    `<code>${htmlEscape(address)}</code> حذف شود؟\n` +
    "ایمیل‌های قبلی این آدرس در صندوق می‌مانند.", rows);
}

async function doDelete(env, cfg, chatId, messageId, address) {
  try {
    await ensureAddresses(env, cfg);
    await env.DB.prepare("DELETE FROM addresses WHERE lower(address) = lower(?)")
      .bind(address).run();
    await tgEdit(cfg, chatId, messageId, "✅ ایمیل حذف شد.", backKeyboard());
  } catch (err) {
    await tgEdit(cfg, chatId, messageId,
      `⚠️ حذف ناموفق بود:\n<code>${htmlEscape(err.message || err)}</code>`, backKeyboard());
  }
}

async function showInbox(env, cfg, chatId, messageId, page = 1) {
  // First level: one button per address, so mail is not mixed together.
  const warnings = [];
  let ruleAddresses = [];
  try {
    await ensureAddresses(env, cfg);
    const { results } = await env.DB.prepare(
      "SELECT address FROM addresses").all();
    ruleAddresses = (results || []).map((r) => r.address);
  } catch (err) {
    warnings.push(`⚠️ گرفتن فهرست آدرس‌های ساخته‌شده ناموفق بود: ${err.message || err}`);
  }
  let recipientRows = [];
  try {
    const { results } = await env.DB.prepare(
      "SELECT recipient, COUNT(*) AS c, MAX(id) AS m, " +
      "SUM(CASE WHEN is_read = 0 THEN 1 ELSE 0 END) AS u FROM emails GROUP BY recipient"
    ).all();
    recipientRows = results || [];
  } catch (err) {
    warnings.push(`⚠️ خواندن ایمیل‌های دریافتی ناموفق بود: ${err.message || err}`);
  }
  const entries = mergeInboxAddresses(ruleAddresses, recipientRows)
    .filter((entry) => callbackOk(cbAddress(entry.address)));
  const pg = paginate(entries.length, page, ADDRESS_PAGE_SIZE);
  const rows = [];
  for (const entry of entries.slice(pg.offset, pg.offset + ADDRESS_PAGE_SIZE)) {
    const label = `📬 ${entry.address} (${entry.count})` +
      (entry.unread > 0 ? ` 🔵${entry.unread}` : "");
    rows.push([{ text: label, callback_data: cbAddress(entry.address) }]);
  }
  if (entries.length) rows.push(...pageNavRows(pg.page, pg.totalPages, cbInboxPage));
  rows.push([{ text: "⬅️ بازگشت", callback_data: CB.HOME }]);
  let text = entries.length
    ? `📥 صندوق ورودی (${faDigits(entries.length)} آدرس)\nیک آدرس را انتخاب کن تا ایمیل‌هایش را ببینی:`
    : "📥 صندوق ورودی\nهنوز آدرسی نداری؛ اول از «📧 ساخت ایمیل جدید» یک آدرس بساز.";
  if (warnings.length) text += "\n\n" + warnings.map(htmlEscape).join("\n");
  await tgEdit(cfg, chatId, messageId, text, rows);
}

function emailButtonText(r) {
  const icon = Number(r.is_read) ? "✉️" : "🔵";
  const star = Number(r.is_starred) ? " ⭐" : "";
  return `${icon}${star} ${truncateText(r.subject || "(بدون موضوع)", 32)} — ` +
    truncateText(r.sender || "", 22);
}

/** Email buttons + disabled «۳ از ۱۰» indicator + prev/next + back rows. */
function pagedEmailRows(rowsDb, page, totalPages, navCallback, backRows) {
  const rows = rowsDb.map((r) => [{ text: emailButtonText(r), callback_data: cbView(r.id) }]);
  rows.push([{ text: `${faDigits(page)} از ${faDigits(totalPages)}`, disabled: {} }]);
  const nav = [];
  if (page > 1 && callbackOk(navCallback(page - 1)))
    nav.push({ text: "⬅️ صفحه قبل", callback_data: navCallback(page - 1) });
  if (page < totalPages && callbackOk(navCallback(page + 1)))
    nav.push({ text: "صفحه بعد ➡️", callback_data: navCallback(page + 1) });
  if (nav.length) rows.push(nav);
  rows.push(...backRows);
  return rows;
}

async function showAddressInbox(env, cfg, chatId, messageId, address, page = 1) {
  // Second level: one address's emails, 5 per page.
  const backRows = [[
    { text: "⬅️ بازگشت", callback_data: CB.INBOX },
    { text: "🏠 منوی اصلی", callback_data: CB.HOME },
  ]];
  if (!validAddress(address)) {
    await tgEdit(cfg, chatId, messageId, "⚠️ آدرس نامعتبر است.", backRows);
    return;
  }
  const addr = String(address).trim().toLowerCase();
  let rowsDb, total, totalPages;
  try {
    const countRow = await env.DB.prepare(
      "SELECT COUNT(*) AS c FROM emails WHERE lower(recipient) = lower(?)"
    ).bind(addr).first();
    total = Number(countRow?.c) || 0;
    const pg = paginate(total, page);
    page = pg.page;
    totalPages = pg.totalPages;
    const { results } = await env.DB.prepare(
      "SELECT id, received_at, sender, recipient, subject, is_read, is_starred " +
      "FROM emails WHERE lower(recipient) = lower(?) " +
      "ORDER BY id DESC LIMIT ? OFFSET ?"
    ).bind(addr, INBOX_PAGE_SIZE, pg.offset).all();
    rowsDb = results || [];
  } catch (err) {
    await tgEdit(cfg, chatId, messageId,
      `⚠️ خواندن صندوق این آدرس ناموفق بود:\n<code>${htmlEscape(err.message || err)}</code>`,
      backRows);
    return;
  }
  const bulkRows = [];
  if (total > 0 && callbackOk(`bulkdel:${addr}`)) {
    bulkRows.push([
      { text: "🧺 حذف همه ایمیل‌ها", callback_data: `bulkdel:${addr}` },
      { text: "✉️ خوانده‌شده همه", callback_data: `readall:${addr}` },
    ]);
  }
  const rows = pagedEmailRows(rowsDb, page, totalPages,
    (p) => cbAddressPage(p, addr), [...bulkRows, ...backRows]);
  const text = !rowsDb.length
    ? `📬 <code>${htmlEscape(addr)}</code>\nبرای این آدرس هنوز ایمیلی نیامده است.`
    : `📬 <code>${htmlEscape(addr)}</code>\n${faDigits(total)} ایمیل — برای خواندن روی هرکدام بزن:`;
  await tgEdit(cfg, chatId, messageId, text, rows);
}

async function askBulkDelete(env, cfg, chatId, messageId, address) {
  const row = await env.DB.prepare(
    "SELECT COUNT(*) AS c FROM emails WHERE lower(recipient) = lower(?)")
    .bind(address).first();
  const total = Number(row?.c || 0);
  const rows = [[
    { text: "✅ بله، همه حذف شوند", callback_data: `bulkdely:${address}` },
    { text: "❌ نه", callback_data: cbAddress(address) },
  ]];
  await tgEdit(cfg, chatId, messageId,
    `🧺 همه ${faDigits(total)} ایمیل آدرس <code>${htmlEscape(address)}</code> حذف شود؟\n` +
    "نسخه‌های فورواردشده در جیمیل می‌مانند.", rows);
}

async function doBulkDelete(env, cfg, chatId, messageId, address) {
  try {
    await ensureBotMessages(env).catch(() => {});
    await env.DB.prepare(
      "DELETE FROM bot_messages WHERE email_id IN " +
      "(SELECT id FROM emails WHERE lower(recipient) = lower(?))")
      .bind(address).run().catch(() => {});
    const res = await env.DB.prepare(
      "DELETE FROM emails WHERE lower(recipient) = lower(?)")
      .bind(address).run();
    const n = Number(res?.meta?.changes || 0);
    await tgEdit(cfg, chatId, messageId,
      `🧺 ${faDigits(n)} ایمیل آدرس <code>${htmlEscape(address)}</code> حذف شد.`,
      backKeyboard());
  } catch (err) {
    await tgEdit(cfg, chatId, messageId,
      `⚠️ حذف همه ناموفق بود:\n<code>${htmlEscape(err.message || err)}</code>`,
      backKeyboard());
  }
}

async function readAll(env, cfg, chatId, messageId, address) {
  try {
    const res = await env.DB.prepare(
      "UPDATE emails SET is_read = 1 WHERE lower(recipient) = lower(?) " +
      "AND is_read = 0").bind(address).run();
    const n = Number(res?.meta?.changes || 0);
    await tgEdit(cfg, chatId, messageId,
      `✉️ ${faDigits(n)} ایمیل آدرس <code>${htmlEscape(address)}</code> خوانده‌شده شد.`,
      [[{ text: "📥 صندوق این آدرس", callback_data: cbAddress(address) }],
       [{ text: "⬅️ بازگشت", callback_data: CB.HOME }]]);
  } catch (err) {
    await tgEdit(cfg, chatId, messageId,
      `⚠️ ناموفق بود:\n<code>${htmlEscape(err.message || err)}</code>`,
      backKeyboard());
  }
}

export function formatStatsRich(s) {
  const row = (label, value) =>
    `<tr><td>${label}</td><td><b>${faDigits(value)}</b></td></tr>`;
  let html = "<h2>📊 آمار ربات ایمیل</h2><table>" +
    "<tr><th>شاخص</th><th>مقدار</th></tr>" +
    row("✉️ کل ایمیل‌ها", s.total) +
    row("🔵 خوانده‌نشده", s.unread) +
    row("⭐ ستاره‌دار", s.starred) +
    row("📬 آدرس‌های فعال", s.addresses) +
    row("🕐 ۲۴ ساعت اخیر", s.today) +
    row("📅 ۷ روز اخیر", s.week) +
    row("🗓️ ۳۰ روز اخیر", s.month) +
    "</table>";
  if ((s.domains || []).length) {
    html += "<h3>🌐 به تفکیک دامنه</h3><table>" +
      "<tr><th>دامنه</th><th>ایمیل</th></tr>" +
      s.domains.map((r) =>
        `<tr><td><code>${htmlEscape(r.d || "")}</code></td>` +
        `<td><b>${faDigits(r.c)}</b></td></tr>`).join("") +
      "</table>";
  }
  if ((s.senders || []).length) {
    html += "<h3>👤 فرستنده‌های برتر</h3><ul>" +
      s.senders.map((r) =>
        `<li><code>${htmlEscape(truncateText(r.sender || "", 40))}</code>: ` +
        `<b>${faDigits(r.c)}</b></li>`).join("") +
      "</ul>";
  }
  return html;
}

async function showStats(env, cfg, chatId, messageId) {
  try {
    await ensureAddresses(env, cfg);
    const one = async (sql, ...binds) => {
      const row = await env.DB.prepare(sql).bind(...binds).first();
      return Number(row?.c || 0);
    };
    const total = await one("SELECT COUNT(*) AS c FROM emails");
    const unread = await one("SELECT COUNT(*) AS c FROM emails WHERE is_read = 0");
    const starred = await one("SELECT COUNT(*) AS c FROM emails WHERE is_starred = 1");
    const addresses = await one("SELECT COUNT(*) AS c FROM addresses");
    const today = await one(
      "SELECT COUNT(*) AS c FROM emails WHERE received_at >= datetime('now', '-1 day')");
    const week = await one(
      "SELECT COUNT(*) AS c FROM emails WHERE received_at >= datetime('now', '-7 days')");
    const month = await one(
      "SELECT COUNT(*) AS c FROM emails WHERE received_at >= datetime('now', '-30 days')");
    const { results: domains } = await env.DB.prepare(
      "SELECT substr(recipient, instr(recipient, '@') + 1) AS d, COUNT(*) AS c " +
      "FROM emails GROUP BY d ORDER BY c DESC LIMIT 10").all();
    const { results: senders } = await env.DB.prepare(
      "SELECT lower(sender) AS sender, COUNT(*) AS c FROM emails " +
      "GROUP BY lower(sender) " +
      "ORDER BY c DESC LIMIT 5").all();
    let text = "📊 آمار ربات ایمیل\n\n" +
      `✉️ کل ایمیل‌ها: ${faDigits(total)}\n` +
      `🔵 خوانده‌نشده: ${faDigits(unread)}\n` +
      `⭐ ستاره‌دار: ${faDigits(starred)}\n` +
      `📬 آدرس‌ها: ${faDigits(addresses)}\n\n` +
      `🕐 ۲۴ ساعت اخیر: ${faDigits(today)}\n` +
      `📅 ۷ روز اخیر: ${faDigits(week)}\n` +
      `🗓️ ۳۰ روز اخیر: ${faDigits(month)}`;
    if ((domains || []).length) {
      text += "\n\n🌐 به تفکیک دامنه:";
      for (const r of domains) {
        text += `\n• <code>${htmlEscape(r.d || "")}</code>: ${faDigits(r.c)}`;
      }
    }
    if ((senders || []).length) {
      text += "\n\n👤 فرستنده‌های برتر:";
      for (const r of senders) {
        text += `\n• <code>${htmlEscape(truncateText(r.sender || "", 40))}</code>: ${faDigits(r.c)}`;
      }
    }
    // Rich Message first (standing rule); classic text only as fallback.
    try {
      await tgSendRich(cfg, chatId, formatStatsRich({
        total, unread, starred, addresses, today, week, month,
        domains: domains || [], senders: senders || [],
      }), backKeyboard());
    } catch (richErr) {
      await tgEdit(cfg, chatId, messageId, text, backKeyboard());
    }
  } catch (err) {
    await tgEdit(cfg, chatId, messageId,
      `⚠️ گرفتن آمار ناموفق بود:\n<code>${htmlEscape(err.message || err)}</code>`,
      backKeyboard());
  }
}

// ------------------------------------------------------------- AI models
// Owner-added OpenAI-compatible models (shared D1 table with the
// primary). API keys live only in ai_models.api_key: never shown in
// messages, logs or errors. Rich Message first, classic fallback.

export function normalizeAiBaseUrl(value) {
  const v = String(value ?? "").trim().replace(/\/+$/, "");
  return /^https:\/\/[^\s]+$/i.test(v) ? v : "";
}

/** choices[0].message.content as text (string or array of parts). */
export function aiContentText(content) {
  if (typeof content === "string") return content.trim();
  if (Array.isArray(content)) {
    return content.map((part) =>
      typeof part === "string" ? part : String(part?.text ?? ""))
      .join("").trim();
  }
  return "";
}

/** Default model first, then the rest by id (fallback order). */
export function orderAiModels(models) {
  return [...(models || [])].sort((a, b) =>
    (Number(b.is_default || 0) - Number(a.is_default || 0)) ||
    (Number(a.id) - Number(b.id)));
}

export function formatAiModelsRich(models) {
  let html = "<h2>🤖 هوش مصنوعی</h2>";
  if (!(models || []).length) {
    html += "<p>هنوز مدلی اضافه نشده است.</p>" +
      "<p>با دکمه «➕ افزودن مدل» یک مدل سازگار با OpenAI اضافه کن " +
      "(نام، آدرس پایه، شناسه مدل و کلید API). بعد زیر هر ایمیل دکمه " +
      "«🌐 ترجمه به فارسی» کار می‌کند و با ریپلای روی ایمیل می‌توانی " +
      "درباره‌اش سؤال بپرسی.</p>";
    return html;
  }
  html += "<p>مدل‌های اضافه‌شده (⭐ یعنی پیش‌فرض؛ در خطا بقیه به ترتیب امتحان می‌شوند):</p><ul>" +
    models.map((m) =>
      `<li>${Number(m.is_default) === 1 ? "⭐ " : ""}<b>${htmlEscape(m.name || "")}</b> ` +
      `<code>${htmlEscape(m.model_id || "")}</code></li>`).join("") + "</ul>";
  return html;
}

export function formatAiAnswerRich(title, text) {
  const rich = `<h2>${htmlEscape(title)}</h2>` + plainTextToRich(text);
  return rich.length <= RICH_MAX_LEN ? rich : "";
}

/** Email context for the model; body capped at 12000 chars. */
export function buildEmailAiContext(row, parsed) {
  const subject = parsed?.subject || row?.subject || "(بدون موضوع)";
  const sender = parsed?.sender || row?.sender || "";
  const recipient = parsed?.recipient || row?.recipient || "";
  const body = String(parsed?.text || "").slice(0, 12000);
  return `موضوع: ${subject}\nاز: ${sender}\nبه: ${recipient}\n` +
    `تاریخ: ${row?.received_at || ""}\n\n${body}`;
}

let aiModelsReady = null;
export function ensureAiModels(env) {
  if (!aiModelsReady) {
    aiModelsReady = env.DB.prepare(
      "CREATE TABLE IF NOT EXISTS ai_models (" +
      "id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT, base_url TEXT, " +
      "model_id TEXT, api_key TEXT, " +
      "is_default INTEGER NOT NULL DEFAULT 0, created_at TEXT)"
    ).run().catch((err) => { aiModelsReady = null; throw err; });
  }
  return aiModelsReady;
}

async function listAiModels(env, withKey = false) {
  await ensureAiModels(env);
  const cols = withKey ? "*" :
    "id, name, base_url, model_id, is_default, created_at";
  const { results } = await env.DB.prepare(
    `SELECT ${cols} FROM ai_models ORDER BY is_default DESC, id ASC`).all();
  return results || [];
}

function aiErrorText(err, model) {
  let msg = String(err?.message || err || "خطای نامشخص");
  const key = String(model?.api_key || "");
  if (key) msg = msg.split(key).join("•••");
  return truncateText(msg, 200);
}

async function callAiModel(model, messages) {
  const controller = new AbortController();
  const timer = setTimeout(() => controller.abort(), 60000);
  try {
    const resp = await fetch(`${normalizeAiBaseUrl(model.base_url)}/chat/completions`, {
      method: "POST",
      headers: {
        "content-type": "application/json",
        "user-agent": "email-telegram-bot/1.0",
        authorization: `Bearer ${model.api_key || ""}`,
      },
      body: JSON.stringify({
        model: model.model_id, messages, temperature: 0.3,
      }),
      signal: controller.signal,
    });
    const data = await resp.json().catch(() => ({}));
    if (!resp.ok) {
      const detail = data?.error?.message || data?.message || "";
      throw new Error(`HTTP ${resp.status}${detail ? ": " + detail : ""}`);
    }
    const text = aiContentText(data?.choices?.[0]?.message?.content);
    if (!text) throw new Error("پاسخ خالی از مدل");
    return text;
  } catch (err) {
    if (err?.name === "AbortError") throw new Error("تایم‌اوت ۶۰ ثانیه‌ای مدل");
    throw err;
  } finally {
    clearTimeout(timer);
  }
}

/** Default model first; on error/timeout the rest in order. */
async function callAi(env, messages) {
  const models = orderAiModels(await listAiModels(env, true));
  if (!models.length) throw new Error("NO_AI_MODEL");
  const errors = [];
  for (const model of models) {
    try {
      const text = await callAiModel(model, messages);
      return { text, modelName: model.name || "" };
    } catch (err) {
      errors.push(`${model.name || "مدل"}: ${aiErrorText(err, model)}`);
    }
  }
  throw new Error(errors.join("\n"));
}

function aiKeyboard(models) {
  const rows = (models || []).map((m) => [{
    text: `🤖 ${truncateText(m.name || "", 40)}${Number(m.is_default) === 1 ? " ⭐" : ""}`,
    callback_data: `aimodel:${Number(m.id)}`,
  }]);
  rows.push([{ text: "➕ افزودن مدل", callback_data: CB.AI_ADD }]);
  rows.push([{ text: "⬅️ بازگشت", callback_data: CB.HOME }]);
  return rows;
}

async function showAi(env, cfg, chatId, messageId) {
  let models;
  try {
    models = await listAiModels(env);
  } catch (err) {
    await tgSend(cfg, chatId,
      `⚠️ خواندن مدل‌ها ناموفق بود:\n<code>${htmlEscape(aiErrorText(err))}</code>`,
      backKeyboard());
    return;
  }
  const keyboard = aiKeyboard(models);
  try {
    await tgSendRich(cfg, chatId, formatAiModelsRich(models), keyboard);
  } catch (_) {
    const text = models.length
      ? "🤖 <b>هوش مصنوعی</b>\n\n" + models.map((m) =>
          `${Number(m.is_default) === 1 ? "⭐ " : "• "}<b>${htmlEscape(m.name || "")}</b> ` +
          `<code>${htmlEscape(m.model_id || "")}</code>`).join("\n")
      : "🤖 <b>هوش مصنوعی</b>\n\nهنوز مدلی اضافه نشده است. " +
        "با دکمه «➕ افزودن مدل» یک مدل سازگار با OpenAI اضافه کن.";
    if (messageId) await tgEdit(cfg, chatId, messageId, text, keyboard);
    else await tgSend(cfg, chatId, text, keyboard);
  }
}

async function showAiModel(env, cfg, chatId, modelId) {
  await ensureAiModels(env);
  const m = await env.DB.prepare(
    "SELECT id, name, base_url, model_id, is_default FROM ai_models WHERE id = ?")
    .bind(Number(modelId)).first();
  if (!m) {
    await tgSend(cfg, chatId, "⚠️ این مدل پیدا نشد.", backKeyboard());
    return;
  }
  const keyboard = [
    [{ text: "⭐ پیش‌فرض کن", callback_data: `aidflt:${Number(m.id)}` }],
    [{ text: "🧪 تست مدل", callback_data: `aitest:${Number(m.id)}` }],
    [{ text: "🗑️ حذف مدل", callback_data: `aidel:${Number(m.id)}` }],
    [{ text: "⬅️ بازگشت", callback_data: CB.AI }],
  ];
  const rich = `<h2>🤖 ${htmlEscape(m.name || "")}${Number(m.is_default) === 1 ? " ⭐" : ""}</h2>` +
    `<p>آدرس پایه:<br><code>${htmlEscape(m.base_url || "")}</code></p>` +
    `<p>شناسه مدل:<br><code>${htmlEscape(m.model_id || "")}</code></p>`;
  try {
    await tgSendRich(cfg, chatId, rich, keyboard);
  } catch (_) {
    await tgSend(cfg, chatId,
      `🤖 <b>${htmlEscape(m.name || "")}</b>${Number(m.is_default) === 1 ? " ⭐" : ""}\n\n` +
      `آدرس پایه:\n<code>${htmlEscape(m.base_url || "")}</code>\n\n` +
      `شناسه مدل:\n<code>${htmlEscape(m.model_id || "")}</code>`, keyboard);
  }
}

async function promptAiAdd(env, cfg, chatId, messageId) {
  await ensureBotState(env);
  await setBotState(env, "ai_draft", "");
  await setPending(env, "ai_base");
  const text = "🤖 افزودن مدل هوش مصنوعی (قدم ۱ از ۲)\n\n" +
    "آدرس پایه (base_url) را بفرست؛ باید با <code>https://</code> " +
    "شروع شود، مثلاً:\n<code>https://api.example.com/v1</code>";
  const keyboard = [[{ text: "⬅️ بازگشت", callback_data: CB.AI }]];
  if (messageId) await tgEdit(cfg, chatId, messageId, text, keyboard);
  else await tgSend(cfg, chatId, text, keyboard);
}

export function parseAiModelIds(data) {
  const list = Array.isArray(data?.data) ? data.data : [];
  const ids = [];
  for (const item of list) {
    const id = String(item?.id || "").trim();
    if (id && !ids.includes(id)) ids.push(id);
    if (ids.length >= 30) break;
  }
  return ids;
}

async function fetchAiModelIds(baseUrl, apiKey) {
  const controller = new AbortController();
  const timer = setTimeout(() => controller.abort(), 30000);
  try {
    const resp = await fetch(`${baseUrl}/models`, {
      headers: { Authorization: `Bearer ${apiKey}`,
        "user-agent": "email-telegram-bot/1.0" },
      signal: controller.signal,
    });
    if (!resp.ok) throw new Error(`HTTP ${resp.status}`);
    return parseAiModelIds(await resp.json());
  } finally {
    clearTimeout(timer);
  }
}

async function saveAiModel(env, cfg, chatId, draft, modelId) {
  await ensureAiModels(env);
  const countRow = await env.DB.prepare(
    "SELECT COUNT(*) AS c FROM ai_models").first();
  const isDefault = Number(countRow?.c || 0) === 0 ? 1 : 0;
  const name = truncateText(modelId, 60).replace(/…$/, "");
  await env.DB.prepare(
    "INSERT INTO ai_models (name, base_url, model_id, api_key, is_default, created_at) " +
    "VALUES (?, ?, ?, ?, ?, ?)")
    .bind(name, draft.base_url, modelId, draft.api_key,
      isDefault, new Date().toISOString()).run();
  await setBotState(env, "ai_draft", "");
  await tgSend(cfg, chatId,
    `✅ مدل «${htmlEscape(name)}» اضافه شد.` +
    (isDefault ? "\n⭐ این مدل پیش‌فرض شد." : ""),
    [[{ text: "🤖 هوش مصنوعی", callback_data: CB.AI }],
     [{ text: "⬅️ بازگشت", callback_data: CB.HOME }]]);
}

async function loadAiDraft(env) {
  try {
    return JSON.parse(String((await getStateValue(env, "ai_draft")) || "{}"));
  } catch (_) {
    return {};
  }
}

async function handleAiPending(env, cfg, chatId, pending, text) {
  const keyboard = [[{ text: "⬅️ بازگشت", callback_data: CB.AI }]];
  await ensureBotState(env);
  const draft = await loadAiDraft(env);
  if (pending === "ai_base") {
    const baseUrl = normalizeAiBaseUrl(text);
    if (!baseUrl) {
      await setPending(env, "ai_base");
      await tgSend(cfg, chatId,
        "⚠️ آدرس پایه معتبر نیست؛ باید با <code>https://</code> شروع شود. دوباره بفرست:",
        keyboard);
      return;
    }
    await setBotState(env, "ai_draft", JSON.stringify({ base_url: baseUrl }));
    await setPending(env, "ai_key");
    await tgSend(cfg, chatId,
      "🤖 قدم ۲ از ۲\n\nکلید API را بفرست. بعدش خودم فهرست مدل‌ها را " +
      "از سرویس می‌گیرم تا انتخاب کنی. کلید هیچ‌جا نمایش داده نمی‌شود.",
      keyboard);
    return;
  }
  if (pending === "ai_key") {
    if (!text || !draft.base_url) {
      await setBotState(env, "ai_draft", "");
      await tgSend(cfg, chatId,
        "⚠️ اطلاعات مدل کامل نیست؛ از منوی 🤖 دوباره شروع کن.", backKeyboard());
      return;
    }
    draft.api_key = text;
    await tgSend(cfg, chatId, "⏳ در حال گرفتن فهرست مدل‌ها…");
    let ids = [];
    try {
      ids = await fetchAiModelIds(draft.base_url, draft.api_key);
    } catch (_) {
      ids = [];
    }
    if (!ids.length) {
      await setBotState(env, "ai_draft", JSON.stringify(draft));
      await setPending(env, "ai_model");
      await tgSend(cfg, chatId,
        "⚠️ فهرست مدل‌ها از سرویس گرفته نشد.\n" +
        "شناسه مدل (model_id) را دستی بفرست:", keyboard);
      return;
    }
    draft.models = ids;
    await setBotState(env, "ai_draft", JSON.stringify(draft));
    const rows = ids.map((id, i) => [{
      text: `🤖 ${truncateText(id, 40)}`, callback_data: `aipick:${i}` }]);
    rows.push([{ text: "✏️ وارد کردن دستی", callback_data: "aiman" }]);
    rows.push([{ text: "⬅️ بازگشت", callback_data: CB.AI }]);
    await tgSend(cfg, chatId,
      `🤖 ${ids.length} مدل پیدا شد؛ یکی را انتخاب کن:`, rows);
    return;
  }
  if (pending === "ai_model") {
    if (!text) {
      await setPending(env, "ai_model");
      await tgSend(cfg, chatId, "⚠️ شناسه مدل نمی‌تواند خالی باشد. دوباره بفرست:", keyboard);
      return;
    }
    if (!draft.base_url || !draft.api_key) {
      await setBotState(env, "ai_draft", "");
      await tgSend(cfg, chatId,
        "⚠️ اطلاعات مدل کامل نیست؛ از منوی 🤖 دوباره شروع کن.", backKeyboard());
      return;
    }
    await saveAiModel(env, cfg, chatId, draft,
      truncateText(text, 200).replace(/…$/, ""));
  }
}

async function pickAiModel(env, cfg, chatId, index) {
  await ensureBotState(env);
  const draft = await loadAiDraft(env);
  const modelId = Array.isArray(draft.models) ? draft.models[index] : "";
  if (!modelId || !draft.base_url || !draft.api_key) {
    await setBotState(env, "ai_draft", "");
    await tgSend(cfg, chatId,
      "⚠️ این انتخاب دیگر معتبر نیست؛ از منوی 🤖 دوباره شروع کن.",
      backKeyboard());
    return;
  }
  await saveAiModel(env, cfg, chatId, draft, String(modelId));
}

async function manualAiModel(env, cfg, chatId) {
  await ensureBotState(env);
  const draft = await loadAiDraft(env);
  if (!draft.base_url || !draft.api_key) {
    await setBotState(env, "ai_draft", "");
    await tgSend(cfg, chatId,
      "⚠️ اطلاعات مدل کامل نیست؛ از منوی 🤖 دوباره شروع کن.", backKeyboard());
    return;
  }
  await setPending(env, "ai_model");
  await tgSend(cfg, chatId, "✏️ شناسه مدل (model_id) را بفرست:",
    [[{ text: "⬅️ بازگشت", callback_data: CB.AI }]]);
}

async function setAiDefault(env, cfg, chatId, modelId) {
  await ensureAiModels(env);
  await env.DB.batch([
    env.DB.prepare("UPDATE ai_models SET is_default = 0"),
    env.DB.prepare("UPDATE ai_models SET is_default = 1 WHERE id = ?")
      .bind(Number(modelId)),
  ]);
  await tgSend(cfg, chatId, "⭐ مدل پیش‌فرض شد.", backKeyboard());
  await showAiModel(env, cfg, chatId, modelId);
}

async function testAiModel(env, cfg, chatId, modelId) {
  await ensureAiModels(env);
  const m = await env.DB.prepare("SELECT * FROM ai_models WHERE id = ?")
    .bind(Number(modelId)).first();
  if (!m) {
    await tgSend(cfg, chatId, "⚠️ این مدل پیدا نشد.", backKeyboard());
    return;
  }
  await tgSend(cfg, chatId, "⏳ در حال تست مدل…");
  try {
    const text = await callAiModel(m, [
      { role: "user", content: "فقط بنویس: سلام" },
    ]);
    await tgSend(cfg, chatId,
      `✅ مدل «${htmlEscape(m.name || "")}» کار می‌کند.\n` +
      `پاسخ تست: ${htmlEscape(truncateText(text, 200))}`,
      [[{ text: "⬅️ بازگشت", callback_data: CB.AI }]]);
  } catch (err) {
    await tgSend(cfg, chatId,
      `⚠️ تست مدل «${htmlEscape(m.name || "")}» ناموفق بود:\n` +
      `<code>${htmlEscape(aiErrorText(err, m))}</code>`,
      [[{ text: "⬅️ بازگشت", callback_data: CB.AI }]]);
  }
}

async function askDeleteAiModel(env, cfg, chatId, messageId, modelId) {
  await ensureAiModels(env);
  const m = await env.DB.prepare(
    "SELECT id, name FROM ai_models WHERE id = ?").bind(Number(modelId)).first();
  if (!m) {
    await tgSend(cfg, chatId, "⚠️ این مدل پیدا نشد.", backKeyboard());
    return;
  }
  const keyboard = [[
    { text: "✅ بله، حذف شود", callback_data: `aidely:${Number(m.id)}` },
    { text: "❌ نه", callback_data: CB.AI },
  ]];
  const text = `🗑️ مدل «${htmlEscape(m.name || "")}» حذف شود؟`;
  if (messageId) await tgEdit(cfg, chatId, messageId, text, keyboard);
  else await tgSend(cfg, chatId, text, keyboard);
}

async function deleteAiModel(env, cfg, chatId, modelId) {
  await ensureAiModels(env);
  const m = await env.DB.prepare(
    "SELECT id, name, is_default FROM ai_models WHERE id = ?")
    .bind(Number(modelId)).first();
  if (!m) {
    await tgSend(cfg, chatId, "⚠️ این مدل پیدا نشد.", backKeyboard());
    return;
  }
  await env.DB.prepare("DELETE FROM ai_models WHERE id = ?")
    .bind(Number(modelId)).run();
  if (Number(m.is_default) === 1) {
    const next = await env.DB.prepare(
      "SELECT id FROM ai_models ORDER BY id ASC LIMIT 1").first();
    if (next) {
      await env.DB.prepare("UPDATE ai_models SET is_default = 1 WHERE id = ?")
        .bind(Number(next.id)).run();
    }
  }
  await tgSend(cfg, chatId,
    `✅ مدل «${htmlEscape(m.name || "")}» حذف شد.`,
    [[{ text: "🤖 هوش مصنوعی", callback_data: CB.AI }],
     [{ text: "⬅️ بازگشت", callback_data: CB.HOME }]]);
}

async function loadEmailRow(env, emailId) {
  return env.DB.prepare(
    "SELECT id, received_at, sender, recipient, subject, raw_text " +
    "FROM emails WHERE id = ?").bind(Number(emailId)).first();
}

async function sendAiAnswer(env, cfg, chatId, emailId, title, text) {
  const keyboard = [
    [{ text: "🌐 ترجمه به فارسی", callback_data: `tr:${Number(emailId)}` }],
    [{ text: "⬅️ بازگشت", callback_data: CB.HOME }],
  ];
  const rich = formatAiAnswerRich(title, text);
  if (rich) {
    try {
      const sent = await tgSendRich(cfg, chatId, rich, keyboard);
      await recordBotMessage(env, chatId, sent, emailId);
      return;
    } catch (_) { /* classic fallback below */ }
  }
  const chunks = chunkText(`<b>${htmlEscape(title)}</b>\n\n${htmlEscape(text)}`)
    .slice(0, 10);
  for (let i = 0; i < chunks.length; i++) {
    const sent = await tgSend(cfg, chatId, chunks[i],
      i === chunks.length - 1 ? keyboard : undefined);
    await recordBotMessage(env, chatId, sent, emailId);
  }
}

async function noAiModelGuidance(cfg, chatId) {
  await tgSend(cfg, chatId,
    "🤖 هنوز مدلی اضافه نشده است.\nاز منوی «🤖 هوش مصنوعی» یک مدل اضافه کن تا ترجمه و پاسخ به سؤال کار کند.",
    [[{ text: "🤖 هوش مصنوعی", callback_data: CB.AI }],
     [{ text: "⬅️ بازگشت", callback_data: CB.HOME }]]);
}

async function translateEmail(env, cfg, chatId, emailId) {
  const row = await loadEmailRow(env, emailId).catch(() => null);
  if (!row) {
    await tgSend(cfg, chatId, "⚠️ این ایمیل پیدا نشد (ممکن است پاک شده باشد).",
      backKeyboard());
    return;
  }
  if (!(await listAiModels(env)).length) {
    await noAiModelGuidance(cfg, chatId);
    return;
  }
  await tgSend(cfg, chatId, "⏳ در حال ترجمه…");
  const parsed = parseEmail(row.raw_text || "");
  try {
    const { text } = await callAi(env, [
      { role: "system", content:
        "تو مترجم ایمیل هستی. ایمیل زیر را کامل و روان به فارسی ترجمه کن. " +
        "لینک‌ها، کدها، آدرس‌های ایمیل و اعداد را دقیقاً همان‌طور نگه دار. " +
        "فقط ترجمه را بنویس و توضیح اضافه نده." },
      { role: "user", content: buildEmailAiContext(row, parsed) },
    ]);
    await sendAiAnswer(env, cfg, chatId, emailId, "🌐 ترجمه فارسی ایمیل", text);
  } catch (err) {
    if (String(err?.message) === "NO_AI_MODEL") {
      await noAiModelGuidance(cfg, chatId);
      return;
    }
    await tgSend(cfg, chatId,
      `⚠️ ترجمه ناموفق بود:\n<code>${htmlEscape(aiErrorText(err))}</code>`,
      backKeyboard());
  }
}

async function answerEmailQuestion(env, cfg, chatId, emailId, question) {
  const row = await loadEmailRow(env, emailId).catch(() => null);
  if (!row) {
    await tgSend(cfg, chatId, "⚠️ این ایمیل پیدا نشد (ممکن است پاک شده باشد).",
      backKeyboard());
    return;
  }
  if (!(await listAiModels(env)).length) {
    await noAiModelGuidance(cfg, chatId);
    return;
  }
  await tgSend(cfg, chatId, "⏳ در حال فکر کردن…");
  const parsed = parseEmail(row.raw_text || "");
  try {
    const { text } = await callAi(env, [
      { role: "system", content:
        "به فارسی جواب بده و فقط بر اساس متن ایمیل زیر پاسخ بده. " +
        "اگر پاسخ در ایمیل نیست، صریح بگو در ایمیل نیست و حدس نزن." },
      { role: "user", content:
        `ایمیل:\n${buildEmailAiContext(row, parsed)}\n\nسؤال من: ${question}` },
    ]);
    await sendAiAnswer(env, cfg, chatId, emailId, "🤖 پاسخ هوش مصنوعی", text);
  } catch (err) {
    if (String(err?.message) === "NO_AI_MODEL") {
      await noAiModelGuidance(cfg, chatId);
      return;
    }
    await tgSend(cfg, chatId,
      `⚠️ پاسخ‌گویی ناموفق بود:\n<code>${htmlEscape(aiErrorText(err))}</code>`,
      backKeyboard());
  }
}


async function promptSearch(env, cfg, chatId, messageId) {
  await setPending(env, "search");
  await tgEdit(cfg, chatId, messageId,
    "🔎 کلمه یا عبارت جست‌وجو را بفرست:", backKeyboard());
}

function likePattern(query) {
  const escaped = String(query).replace(/[\\%_]/g, (c) => "\\" + c);
  return `%${escaped}%`;
}

async function showSearchResults(env, cfg, chatId, messageId, page = 1) {
  const query = truncateText(String((await getStateValue(env, "last_search")) || "").trim(), 100).replace(/…$/, "");
  const send = (text, rows) => messageId
    ? tgEdit(cfg, chatId, messageId, text, rows)
    : tgSend(cfg, chatId, text, rows);
  if (!query) {
    await send("🔎 اول یک کلمه برای جست‌وجو بفرست.", backKeyboard());
    return;
  }
  const pattern = likePattern(query);
  const where = "(subject LIKE ? ESCAPE '\\' OR sender LIKE ? ESCAPE '\\' OR " +
    "recipient LIKE ? ESCAPE '\\' OR raw_text LIKE ? ESCAPE '\\')";
  let rowsDb, total, totalPages;
  try {
    const countRow = await env.DB.prepare(
      `SELECT COUNT(*) AS c FROM emails WHERE ${where}`
    ).bind(pattern, pattern, pattern, pattern).first();
    total = Number(countRow?.c) || 0;
    const pg = paginate(total, page);
    page = pg.page;
    totalPages = pg.totalPages;
    const { results } = await env.DB.prepare(
      "SELECT id, subject, sender, is_read, is_starred FROM emails " +
      `WHERE ${where} ORDER BY id DESC LIMIT ? OFFSET ?`
    ).bind(pattern, pattern, pattern, pattern, INBOX_PAGE_SIZE, pg.offset).all();
    rowsDb = results || [];
  } catch (err) {
    await send(`⚠️ جست‌وجو ناموفق بود:\n<code>${htmlEscape(err.message || err)}</code>`,
      backKeyboard());
    return;
  }
  if (!total) {
    await send(`🔎 برای «${htmlEscape(query)}» ایمیلی پیدا نشد.`, backKeyboard());
    return;
  }
  const rows = pagedEmailRows(rowsDb, page, totalPages, cbSearchPage, backKeyboard());
  await send(
    `🔎 نتایج جست‌وجو برای «${htmlEscape(query)}»: ${faDigits(total)} ایمیل`, rows);
}

async function showStarred(env, cfg, chatId, messageId, page = 1) {
  let rowsDb, total, totalPages;
  try {
    const countRow = await env.DB.prepare(
      "SELECT COUNT(*) AS c FROM emails WHERE is_starred = 1").first();
    total = Number(countRow?.c) || 0;
    const pg = paginate(total, page);
    page = pg.page;
    totalPages = pg.totalPages;
    const { results } = await env.DB.prepare(
      "SELECT id, subject, sender, is_read, is_starred FROM emails " +
      "WHERE is_starred = 1 ORDER BY id DESC LIMIT ? OFFSET ?"
    ).bind(INBOX_PAGE_SIZE, pg.offset).all();
    rowsDb = results || [];
  } catch (err) {
    await tgEdit(cfg, chatId, messageId,
      `⚠️ خواندن ستاره‌دارها ناموفق بود:\n<code>${htmlEscape(err.message || err)}</code>`,
      backKeyboard());
    return;
  }
  if (!total) {
    await tgEdit(cfg, chatId, messageId,
      "⭐ هنوز ایمیلی ستاره‌دار نشده است.\n" +
      "وقتی ایمیلی را باز می‌کنی، با دکمه «⭐ ستاره‌دار کن» می‌توانی نگهش داری.",
      backKeyboard());
    return;
  }
  const rows = pagedEmailRows(rowsDb, page, totalPages, cbStarredPage, backKeyboard());
  await tgEdit(cfg, chatId, messageId,
    `⭐ ایمیل‌های ستاره‌دار: ${faDigits(total)} ایمیل`, rows);
}

export function formatEmail(row, parsed = parseEmail(row.raw_text || "")) {
  const subject = parsed.subject || row.subject || "(بدون موضوع)";
  const sender = parsed.sender || row.sender || "";
  const recipient = parsed.recipient || row.recipient || "";
  const faLine = faDatetimeLine(row.received_at);
  const head = `✉️ <b>${htmlEscape(subject)}</b>\nاز: <code>${htmlEscape(sender)}</code>\n` +
    `به: <code>${htmlEscape(recipient)}</code>\nزمان: ${htmlEscape(row.received_at || "")}\n` +
    (faLine ? `${faLine}\n` : "");
  const body = parsed.text || "(متن قابل خواندنی در این ایمیل پیدا نشد)";
  let text = head + "\n" + htmlEscape(body);
  if (parsed.attachments.length) {
    const lines = ["\n\n📎 پیوست‌ها:"];
    for (const a of parsed.attachments) {
      lines.push(`• ${htmlEscape(a.name)} (${humanSize(a.size)}, ${htmlEscape(a.contentType)})`);
    }
    lines.push("(برای دانلود پیوست‌ها از دکمه «📎 دانلود پیوست‌ها» استفاده کن.)");
    text += lines.join("\n");
  }
  return text;
}

export function formatEmailRich(row, parsed = parseEmail(row.raw_text || "")) {
  const subject = parsed.subject || row.subject || "(بدون موضوع)";
  const sender = parsed.sender || row.sender || "";
  const recipient = parsed.recipient || row.recipient || "";
  const faLine = faDatetimeLine(row.received_at);
  const meta = [`از: <code>${htmlEscape(sender)}</code>`,
    `به: <code>${htmlEscape(recipient)}</code>`,
    `زمان: ${htmlEscape(row.received_at || "")}`];
  if (faLine) meta.push(htmlEscape(faLine));
  const parts = [`<h2>✉️ ${htmlEscape(subject)}</h2>`,
    `<p>${meta.join("<br>")}</p>`, "<hr/>"];
  let body = emailHtmlToRich(parsed.html);
  if (!body) {
    body = plainTextToRich(parsed.text || "(متن قابل خواندنی در این ایمیل پیدا نشد)");
  }
  parts.push(body);
  if (parsed.attachments.length) {
    const items = parsed.attachments.map((a) =>
      `<li>${htmlEscape(a.name)} (${humanSize(a.size)}, ${htmlEscape(a.contentType)})</li>`).join("");
    parts.push(`<hr/><p>📎 <b>پیوست‌ها:</b></p><ul>${items}</ul>` +
      "<footer>برای دانلود پیوست‌ها از دکمه «📎 دانلود پیوست‌ها» استفاده کن.</footer>");
  }
  const rich = parts.join("");
  return rich.length <= RICH_MAX_LEN ? rich : "";
}

async function showEmail(env, cfg, chatId, emailId) {
  let row;
  try {
    row = await env.DB.prepare(
      "SELECT id, received_at, sender, recipient, subject, raw_text, is_starred " +
      "FROM emails WHERE id = ?"
    ).bind(Number(emailId)).first();
  } catch (err) {
    await tgSend(cfg, chatId,
      `⚠️ خواندن ایمیل ناموفق بود:\n<code>${htmlEscape(err.message || err)}</code>`, backKeyboard());
    return;
  }
  if (!row) {
    await tgSend(cfg, chatId, "⚠️ این ایمیل پیدا نشد (ممکن است پاک شده باشد).", backKeyboard());
    return;
  }
  // Mark read (best-effort; awaited so the Worker does not cancel it).
  await env.DB.prepare("UPDATE emails SET is_read = 1 WHERE id = ?")
    .bind(Number(emailId)).run().catch(() => {});
  const parsed = parseEmail(row.raw_text || "");
  const otp = extractOtpCode(parsed.subject || row.subject, parsed.text);
  const recipient = String(row.recipient || parsed.recipient || "").trim();
  const blocked = await isSenderBlocked(env, row.sender || parsed.sender);
  const keyboard = await emailKeyboard(cfg, emailId,
    Number(row.is_starred) === 1, parsed.attachments.length > 0,
    otp, recipient, blocked);
  try {
    const rich = formatEmailRich(row, parsed);
    if (rich) {
      const sent = await tgSendRich(cfg, chatId, rich, keyboard);
      await recordBotMessage(env, chatId, sent, emailId);
      return;
    }
  } catch (_) { /* fall back to the classic chunked message below */ }
  const chunks = chunkText(formatEmail(row, parsed));
  const shown = chunks.slice(0, 10);
  for (let i = 0; i < shown.length; i++) {
    let text = shown[i];
    if (i === shown.length - 1 && chunks.length > shown.length) {
      text += "\n\n… ادامه ایمیل در «🌐 مشاهده در مرورگر» است.";
    }
    const sent = await tgSend(cfg, chatId, text,
      i === shown.length - 1 ? keyboard : undefined);
    await recordBotMessage(env, chatId, sent, emailId);
  }
}

async function notifyNewEmail(env, cfg, row) {
  const parsed = parseEmail(row.raw_text || "");
  const subject = truncateText(parsed.subject || row.subject || "(بدون موضوع)", 200);
  const otp = extractOtpCode(parsed.subject || row.subject, parsed.text);
  const text = "📩 <b>ایمیل جدید</b>\n" +
    `از: <code>${htmlEscape(truncateText(row.sender || parsed.sender, 100))}</code>\n` +
    `به: <code>${htmlEscape(truncateText(row.recipient || parsed.recipient, 100))}</code>\n` +
    `موضوع: <b>${htmlEscape(subject)}</b>\n` +
    (otp ? `🔢 کد تایید: <code>${otp}</code>\n` : "") +
    `\n${htmlEscape(truncateText(parsed.preview, 200))}`;
  const keyboard = [[{ text: "👁️ مشاهده محتوا", callback_data: cbView(row.id) }],
    [{ text: "🌐 مشاهده در مرورگر", url: await viewUrl(cfg, row.id) }],
    [{ text: "🌐 ترجمه به فارسی", callback_data: `tr:${Number(row.id)}` }]];
  if (otp) {
    keyboard.push([{ text: "📋 کپی کد تایید", copy_text: { text: otp } }]);
  }
  const recipientAddr = String(row.recipient || parsed.recipient || "").trim();
  if (validAddress(recipientAddr)) {
    keyboard.push([{ text: "📋 کپی آدرس من", copy_text: { text: recipientAddr } }]);
  }
  if (parsed.attachments.length) {
    keyboard.push([{ text: "📎 دانلود پیوست‌ها", callback_data: cbAttachments(row.id) }]);
  }
  const recipient = String(row.recipient || parsed.recipient || "").trim();
  if (validAddress(recipient) && callbackOk(cbAddress(recipient))) {
    keyboard.push([{ text: "📥 صندوق این آدرس", callback_data: cbAddress(recipient) }]);
  }
  const sent = await tgSend(cfg, cfg.ownerId, text, keyboard);
  await recordBotMessage(env, cfg.ownerId, sent, row.id);
}

async function toggleStar(env, cfg, chatId, emailId) {
  let row;
  try {
    row = await env.DB.prepare("SELECT is_starred FROM emails WHERE id = ?")
      .bind(Number(emailId)).first();
  } catch (err) {
    await tgSend(cfg, chatId,
      `⚠️ خطا:\n<code>${htmlEscape(err.message || err)}</code>`, backKeyboard());
    return;
  }
  if (!row) {
    await tgSend(cfg, chatId, "⚠️ این ایمیل پیدا نشد (ممکن است پاک شده باشد).",
      backKeyboard());
    return;
  }
  const starred = Number(row.is_starred) === 1 ? 0 : 1;
  await env.DB.prepare("UPDATE emails SET is_starred = ? WHERE id = ?")
    .bind(starred, Number(emailId)).run();
  await tgSend(cfg, chatId,
    starred ? "⭐ ایمیل ستاره‌دار شد." : "☆ ستاره ایمیل برداشته شد.", backKeyboard());
}

async function toggleBlock(env, cfg, chatId, emailId) {
  let row;
  try {
    row = await env.DB.prepare("SELECT sender FROM emails WHERE id = ?")
      .bind(Number(emailId)).first();
  } catch (err) {
    await tgSend(cfg, chatId,
      `⚠️ خطا:\n<code>${htmlEscape(err.message || err)}</code>`, backKeyboard());
    return;
  }
  if (!row) {
    await tgSend(cfg, chatId, "⚠️ این ایمیل پیدا نشد (ممکن است پاک شده باشد).",
      backKeyboard());
    return;
  }
  const sender = senderKey(row.sender);
  if (!sender) {
    await tgSend(cfg, chatId, "⚠️ فرستنده این ایمیل مشخص نیست.", backKeyboard());
    return;
  }
  await ensureBlockedSenders(env);
  const existing = await env.DB.prepare(
    "SELECT 1 AS x FROM blocked_senders WHERE sender = ?").bind(sender).first();
  if (existing) {
    await env.DB.prepare("DELETE FROM blocked_senders WHERE sender = ?")
      .bind(sender).run();
    await tgSend(cfg, chatId,
      `✅ رفع مسدودی شد:\n<code>${htmlEscape(sender)}</code>\n` +
      "ایمیل‌های بعدی این فرستنده دوباره می‌رسند. 📬", backKeyboard());
  } else {
    await env.DB.prepare(
      "INSERT OR IGNORE INTO blocked_senders (sender, created_at) VALUES (?, ?)")
      .bind(sender, new Date().toISOString()).run();
    await tgSend(cfg, chatId,
      `🚫 فرستنده مسدود شد:\n<code>${htmlEscape(sender)}</code>\n` +
      "ایمیل‌های بعدی این فرستنده خودکار رد می‌شوند و اعلانی نمی‌آید. 🔕",
      backKeyboard());
  }
}

const MAX_ATTACHMENTS = 10;
const MAX_ATTACHMENT_BYTES = 20 * 1024 * 1024;

export function sanitizeFilename(name) {
  const clean = String(name ?? "").replace(/[/\\\u0000-\u001f]/g, "_").trim();
  return clean && clean !== "." && clean !== ".." ? clean : "attachment";
}

async function tgSendDocument(cfg, chatId, attachment) {
  const form = new FormData();
  form.append("chat_id", String(chatId));
  form.append("document",
    new Blob([attachment.data], { type: attachment.contentType }),
    sanitizeFilename(attachment.name));
  const resp = await fetch(`${TELEGRAM_API}${cfg.botToken}/sendDocument`, {
    method: "POST", body: form,
  });
  const data = await resp.json().catch(() => ({}));
  if (!data.ok) {
    const err = new Error(data.description || `Telegram HTTP ${resp.status}`);
    err.status = resp.status;
    throw err;
  }
  return data.result;
}

async function sendAttachments(env, cfg, chatId, emailId) {
  let row;
  try {
    row = await env.DB.prepare("SELECT raw_text FROM emails WHERE id = ?")
      .bind(Number(emailId)).first();
  } catch (err) {
    await tgSend(cfg, chatId,
      `⚠️ خواندن ایمیل ناموفق بود:\n<code>${htmlEscape(err.message || err)}</code>`,
      backKeyboard());
    return;
  }
  if (!row) {
    await tgSend(cfg, chatId, "⚠️ این ایمیل پیدا نشد (ممکن است پاک شده باشد).",
      backKeyboard());
    return;
  }
  const attachments = parseEmail(row.raw_text || "").attachments;
  if (!attachments.length) {
    await tgSend(cfg, chatId, "📎 این ایمیل پیوستی ندارد.", backKeyboard());
    return;
  }
  let sent = 0, skipped = 0, failed = 0;
  for (const att of attachments.slice(0, MAX_ATTACHMENTS)) {
    if (!att.data.length || att.data.length > MAX_ATTACHMENT_BYTES) {
      skipped++; continue;
    }
    try {
      await tgSendDocument(cfg, chatId, att);
      sent++;
    } catch (err) {
      failed++;
      console.error("sendDocument failed:", err.message || err);
    }
  }
  skipped += Math.max(0, attachments.length - MAX_ATTACHMENTS);
  if (skipped || failed) {
    const notes = [];
    if (sent) notes.push(`✅ ${faDigits(sent)} پیوست فرستاده شد.`);
    if (skipped) notes.push(`⚠️ ${faDigits(skipped)} پیوست به دلیل سقف تعداد/حجم فرستاده نشد.`);
    if (failed) notes.push(`⚠️ ارسال ${faDigits(failed)} پیوست ناموفق بود.`);
    await tgSend(cfg, chatId, notes.join("\n"), backKeyboard());
  }
}

// ------------------------------------------------- delete by replying «حذف»

async function askDeleteEmailByReply(env, cfg, chatId, replyMessageId) {
  let row = null;
  try {
    await ensureBotMessages(env);
    row = await env.DB.prepare(
      "SELECT e.id AS id, e.subject AS subject, e.sender AS sender " +
      "FROM bot_messages b JOIN emails e ON e.id = b.email_id " +
      "WHERE b.chat_id = ? AND b.message_id = ?"
    ).bind(Number(chatId), Number(replyMessageId)).first();
  } catch (err) {
    console.error("delete-by-reply lookup failed:", err.message || err);
  }
  if (!row) {
    await tgSend(cfg, chatId, "برای حذف، روی پیام ایمیل ریپلای کن و بنویس: حذف",
      backKeyboard());
    return;
  }
  const text = "🗑️ این ایمیل حذف شود؟\n" +
    `موضوع: <b>${htmlEscape(truncateText(row.subject || "(بدون موضوع)", 200))}</b>\n` +
    `از: <code>${htmlEscape(truncateText(row.sender || "", 100))}</code>`;
  await tgSend(cfg, chatId, text, [[
    { text: "✅ بله، حذف شود", callback_data: cbDeleteEmail(row.id) },
    { text: "❌ نه", callback_data: CB.CANCEL },
  ]]);
}

async function deleteEmail(env, cfg, chatId, messageId, emailId) {
  try {
    await ensureBotMessages(env);
    const row = await env.DB.prepare("SELECT id FROM emails WHERE id = ?")
      .bind(Number(emailId)).first();
    if (!row) {
      await tgEdit(cfg, chatId, messageId, "این ایمیل قبلاً حذف شده است.", backKeyboard());
      return;
    }
    await env.DB.prepare("DELETE FROM emails WHERE id = ?").bind(Number(emailId)).run();
    await env.DB.prepare("DELETE FROM bot_messages WHERE email_id = ?")
      .bind(Number(emailId)).run();
  } catch (err) {
    await tgEdit(cfg, chatId, messageId,
      `⚠️ حذف ایمیل ناموفق بود:\n<code>${htmlEscape(err.message || err)}</code>`,
      backKeyboard());
    return;
  }
  await tgEdit(cfg, chatId, messageId,
    "✅ ایمیل حذف شد.\nنسخه فورواردشده در جیمیل باقی می‌ماند.", backKeyboard());
}

// ---------------------------------------------------------- update handling

async function handleUpdate(env, cfg, update) {
  await ensureEmailColumns(env).catch((err) =>
    console.error("ensureEmailColumns failed:", err.message || err));
  await ensureAddresses(env, cfg).catch((err) =>
    console.error("ensureAddresses failed:", err.message || err));
  if (update.message) {
    const msg = update.message;
    if (Number(msg.from?.id || 0) !== cfg.ownerId) return; // owner only
    const chatId = msg.chat?.id;
    if (isDeleteWord(msg.text)) {
      await clearPending(env).catch(() => {});
      const replyId = msg.reply_to_message?.message_id;
      if (replyId) await askDeleteEmailByReply(env, cfg, chatId, replyId);
      else {
        await tgSend(cfg, chatId, "برای حذف، روی پیام ایمیل ریپلای کن و بنویس: حذف",
          backKeyboard());
      }
      return;
    }
    // Pending free-text input (search query / custom address name),
    // shared with the primary through bot_state; valid for 10 minutes.
    const text = String(msg.text ?? "").trim();
    if (text) {
      try {
        const pending = String((await getStateValue(env, "pending_action")) || "");
        const pendingAt = Number(await getStateValue(env, "pending_at")) || 0;
        const age = Math.floor(Date.now() / 1000) - pendingAt;
        if (pending && age >= 0 && age < 600) {
          await clearPending(env);
          if (pending === "search") {
            await setBotState(env, "last_search",
              truncateText(text, 100).replace(/…$/, ""));
            await showSearchResults(env, cfg, chatId, null, 1);
            return;
          }
          const custom = pending.match(/^custom:(\d+)$/);
          if (custom) {
            await handleCustomName(env, cfg, chatId, Number(custom[1]), text);
            return;
          }
          if (["ai_base", "ai_key", "ai_model"].includes(pending)) {
            await handleAiPending(env, cfg, chatId, pending, text);
            return;
          }
        } else if (pending) {
          await clearPending(env).catch(() => {}); // stale pending
        }
      } catch (err) {
        console.error("pending input handling failed:", err.message || err);
      }
    }
    // Question about an email by replying to its bot message (notice /
    // view / translation / answer). «حذف» and active pending handled above.
    const replyMsg = msg.reply_to_message;
    if (text && replyMsg?.message_id && !text.startsWith("/")) {
      let mapped = null;
      try {
        await ensureBotMessages(env);
        mapped = await env.DB.prepare(
          "SELECT email_id FROM bot_messages " +
          "WHERE chat_id = ? AND message_id = ?")
          .bind(Number(chatId), Number(replyMsg.message_id)).first();
      } catch (err) {
        console.error("reply-question lookup failed:", err.message || err);
      }
      if (mapped?.email_id) {
        await answerEmailQuestion(env, cfg, chatId, mapped.email_id, text);
        return;
      }
      if (replyMsg.from?.is_bot) {
        await tgSend(cfg, chatId,
          "🤖 برای سؤال درباره یک ایمیل، روی پیام همان ایمیل (اعلان، " +
          "نمایش یا ترجمه‌اش) ریپلای کن و سؤالت را بنویس.",
          backKeyboard());
        return;
      }
    }
    await showHome(cfg, chatId);
    return;
  }
  if (update.callback_query) {
    const cb = update.callback_query;
    const answer = () => telegramCall(cfg, "answerCallbackQuery",
      { callback_query_id: cb.id }).catch(() => {});
    if (Number(cb.from?.id || 0) !== cfg.ownerId) { await answer(); return; }
    const chatId = cb.message?.chat?.id;
    const messageId = cb.message?.message_id;
    const { action, args } = decodeCallback(cb.data);
    try {
      if (action === CB.HOME || action === CB.CANCEL) {
        await clearPending(env).catch(() => {});
        await clearPendingCustomName(env).catch(() => {});
        await setBotState(env, "ai_draft", "").catch(() => {});
        await showHome(cfg, chatId, messageId);
      }
      else if (action === CB.CREATE) {
        await clearPendingCustomName(env).catch(() => {});
        await showDomains(cfg, chatId, messageId);
      }
      else if (action === "domain") await showDomainChoice(cfg, chatId, messageId, args[0]);
      else if (action === "create_random") await showExpiryChoice(cfg, chatId, messageId, args[0], false);
      else if (action === "expiry_random") await createEmail(env, cfg, chatId, args[0], args[1]);
      else if (action === "expiry_custom") await createCustomEmail(env, cfg, chatId, args[0], args[1]);
      else if (action === CB.STATS) await showStats(env, cfg, chatId, messageId);
      else if (action === CB.AI) await showAi(env, cfg, chatId, messageId);
      else if (action === CB.AI_ADD) await promptAiAdd(env, cfg, chatId, messageId);
      else if (action === "ai_model") await showAiModel(env, cfg, chatId, args[0]);
      else if (action === "ai_pick") await pickAiModel(env, cfg, chatId, args[0]);
      else if (action === "ai_manual") await manualAiModel(env, cfg, chatId);
      else if (action === "ai_default") await setAiDefault(env, cfg, chatId, args[0]);
      else if (action === "ai_test") await testAiModel(env, cfg, chatId, args[0]);
      else if (action === "ai_delete_ask") await askDeleteAiModel(env, cfg, chatId, messageId, args[0]);
      else if (action === "ai_delete_yes") await deleteAiModel(env, cfg, chatId, args[0]);
      else if (action === "translate") await translateEmail(env, cfg, chatId, args[0]);
      else if (action === "bulk_delete_ask") await askBulkDelete(env, cfg, chatId, messageId, args[0]);
      else if (action === "bulk_delete_yes") await doBulkDelete(env, cfg, chatId, messageId, args[0]);
      else if (action === "read_all") await readAll(env, cfg, chatId, messageId, args[0]);
      else if (action === "create_custom") await promptCustomName(env, cfg, chatId, messageId, args[0]);
      else if (action === CB.SEARCH) await promptSearch(env, cfg, chatId, messageId);
      else if (action === "search_page") await showSearchResults(env, cfg, chatId, messageId, args[0]);
      else if (action === CB.STARRED) await showStarred(env, cfg, chatId, messageId, 1);
      else if (action === "starred_page") await showStarred(env, cfg, chatId, messageId, args[0]);
      else if (action === "toggle_star") await toggleStar(env, cfg, chatId, args[0]);
      else if (action === "attachments") await sendAttachments(env, cfg, chatId, args[0]);
      else if (action === "toggle_block") await toggleBlock(env, cfg, chatId, args[0]);
      else if (action === CB.LIST) await showMyEmails(env, cfg, chatId, messageId);
      else if (action === "list_page") await showMyEmails(env, cfg, chatId, messageId, args[0]);
      else if (action === "delete_ask") await askDelete(cfg, chatId, messageId, args[0]);
      else if (action === "delete_yes") await doDelete(env, cfg, chatId, messageId, args[0]);
      else if (action === CB.INBOX) await showInbox(env, cfg, chatId, messageId);
      else if (action === "inbox_page") await showInbox(env, cfg, chatId, messageId, args[0]);
      else if (action === "address_inbox") await showAddressInbox(env, cfg, chatId, messageId, args[0], args[1]);
      else if (action === "view") await showEmail(env, cfg, chatId, args[0]);
      else if (action === "delete_email") await deleteEmail(env, cfg, chatId, messageId, args[0]);
      else if (action === "wisp_ok") {
        await setBotState(env, "wispbyte_anchor", Math.floor(Date.now() / 1000));
        await setBotState(env, "wispbyte_last_reminder", "");
        await tgSend(cfg, chatId,
          "✅ ثبت شد؛ چرخه ۱۴ روزه از امروز دوباره شروع شد و یادآوری " +
          "بعدی ۱۲ روز دیگر می‌آید. 😴➡️🔔", backKeyboard());
      }
      else if (action === CB.NOOP) { /* page indicator: answer only */ }
    } finally {
      await answer();
    }
  }
}

// ---------------------------------------------------------------- failover

async function ensureWebhook(cfg) {
  if (!cfg.backupWorkerUrl) {
    throw new Error("BACKUP_WORKER_URL is not set; cannot set Telegram webhook");
  }
  await telegramCall(cfg, "setWebhook", {
    url: cfg.backupWorkerUrl + "/telegram",
    secret_token: cfg.webhookSecret,
    allowed_updates: ["message", "callback_query"],
  });
}

async function notifyPendingEmails(env, cfg, state) {
  let lastNotified = state.last_notified_id;
  if (lastNotified === undefined || lastNotified === null || lastNotified === "") {
    const row = await env.DB.prepare(
      "SELECT COALESCE(MAX(id), 0) AS m FROM emails").first();
    lastNotified = mergeLastNotified(null, row?.m);
    await setBotState(env, "last_notified_id", lastNotified);
    return; // first run: skip old mail
  }
  lastNotified = mergeLastNotified(lastNotified, 0);
  const { results } = await env.DB.prepare(
    "SELECT id, received_at, sender, recipient, subject, raw_text " +
    "FROM emails WHERE id > ? ORDER BY id ASC LIMIT 20"
  ).bind(lastNotified).all();
  for (const row of results || []) {
    await notifyNewEmail(env, cfg, row); // throws -> stop, retry next cron
    lastNotified = Math.max(lastNotified, Number(row.id));
    await setBotState(env, "last_notified_id", lastNotified);
  }
}

// -------------------------------------------------- Wispbyte reminder
// Free server sleeps if the panel is not visited for 14 days. Shared
// state: wispbyte_anchor (cycle start, unix) and wispbyte_last_reminder
// (Tehran date YYYY-MM-DD of the last reminder sent). Reminders go out
// on cycle days 12, 13 and 14 (2 / 1 / 0 days left), at most one per
// Tehran day; only the active instance sends (primary, or this backup
// while it is in charge), and the shared dedupe key prevents doubles.

export function wispbyteDaysLeft(anchor, now) {
  const a = Number(anchor);
  const n = Number(now);
  if (!Number.isFinite(a) || a <= 0 || !Number.isFinite(n) || n < a) return null;
  const elapsedDays = Math.floor((n - a) / 86400);
  const mod = elapsedDays % 14;
  if (mod === 0 && elapsedDays > 0) return 0; // day 14: last day
  return 14 - mod;
}

function tehranDate(nowSeconds) {
  return new Intl.DateTimeFormat("en-CA", {
    timeZone: "Asia/Tehran", year: "numeric", month: "2-digit", day: "2-digit",
  }).format(new Date(nowSeconds * 1000));
}

const WISPBYTE_PANEL_URL = "https://wispbyte.com/client";
const WISPBYTE_LINK_LINE = `\n🔗 لینک پنل: ${WISPBYTE_PANEL_URL}`;
const WISPBYTE_REMINDERS = {
  2: "⏰ یادآوری Wispbyte\nدو روز تا خوابیدن سرور اصلی مانده است.\n" +
     "برای روشن ماندنش یک بار وارد پنل شو 👇" + WISPBYTE_LINK_LINE,
  1: "⚠️ یادآوری Wispbyte\nیک روز تا خوابیدن سرور اصلی مانده است.\n" +
     "امروز یا فردا حتماً وارد پنل شو 👇" + WISPBYTE_LINK_LINE,
  0: "🚨 یادآوری Wispbyte\nامروز آخرین روز است؛ اگر وارد پنل نشوی سرور " +
     "اصلی می‌خوابد و ربات روی پشتیبان می‌رود.\nهمین حالا وارد پنل شو 👇" +
     WISPBYTE_LINK_LINE,
};

async function maybeSendWispbyteReminder(env, cfg, state) {
  if (state.active_mode !== "worker") return; // primary sends its own
  const now = Math.floor(Date.now() / 1000);
  const daysLeft = wispbyteDaysLeft(state.wispbyte_anchor, now);
  if (daysLeft === null || !(daysLeft in WISPBYTE_REMINDERS)) return;
  const today = tehranDate(now);
  if (state.wispbyte_last_reminder === today) return;
  const keyboard = [
    [{ text: "🌐 ورود به پنل Wispbyte", url: WISPBYTE_PANEL_URL }],
    [{ text: "✅ وارد پنل شدم", callback_data: "wisp_ok" }],
  ];
  try {
    await tgSendRich(cfg, cfg.ownerId,
      plainTextToRich(WISPBYTE_REMINDERS[daysLeft]), keyboard);
  } catch (_) {
    await tgSend(cfg, cfg.ownerId, WISPBYTE_REMINDERS[daysLeft], keyboard);
  }
  await setBotState(env, "wispbyte_last_reminder", today);
}

async function runCron(env) {
  const cfg = getConfig(env);
  await ensureEmailColumns(env).catch((err) =>
    console.error("ensureEmailColumns failed:", err.message || err));
  await ensureAddresses(env, cfg).catch((err) =>
    console.error("ensureAddresses failed:", err.message || err));
  await ensureBotState(env);
  await ensureBotMessages(env).catch(() => {});
  const state = await getBotState(env);
  const decision = failoverDecision({
    now: Math.floor(Date.now() / 1000),
    heartbeatAt: state.heartbeat_at,
    mode: state.active_mode,
    threshold: cfg.failoverAfterSeconds,
  });
  if (decision === "idle") return;
  if (decision === "handback_state") {
    // Primary heartbeat is fresh again; it deletes the webhook itself.
    // Just keep the shared state truthful.
    await setBotState(env, "active_mode", "primary");
    return;
  }
  if (decision === "takeover") {
    await setBotState(env, "active_mode", "worker");
    await ensureWebhook(cfg);
    await tgSend(cfg, cfg.ownerId,
      "⚠️ سرور اصلی در دسترس نیست؛ ربات پشتیبان روی Cloudflare فعال شد.",
      mainKeyboard());
  } else {
    // Already active: re-assert the webhook in case an earlier
    // setWebhook failed, then deliver pending notifications.
    await ensureWebhook(cfg).catch((err) =>
      console.error("ensureWebhook failed:", err.message || err));
  }
  const freshState = await getBotState(env);
  // Periodic checks first: a notification that keeps failing must not
  // starve the reminder / cleanup / expiry checks on every cron run.
  await maybeSendWispbyteReminder(env, cfg, freshState).catch((err) =>
    console.error("wispbyte reminder failed:", err.message || err));
  await maybeCleanupOldMail(env, freshState).catch((err) =>
    console.error("cleanup failed:", err.message || err));
  await maybeExpireAddresses(env, cfg, freshState).catch((err) =>
    console.error("expiry failed:", err.message || err));
  await notifyPendingEmails(env, cfg, freshState);
}

/** Hourly: delete expired addresses and tell the owner. Only the
 * active instance runs it; last_expiry_check (unix) dedupes. */
async function maybeExpireAddresses(env, cfg, state) {
  if (state.active_mode !== "worker") return; // primary handles it itself
  const now = Math.floor(Date.now() / 1000);
  if (now - (Number(state.last_expiry_check) || 0) < 3600) return;
  await ensureAddresses(env, cfg);
  const { results } = await env.DB.prepare(
    "SELECT address FROM addresses WHERE expires_at IS NOT NULL " +
    "AND expires_at <= ? ORDER BY address LIMIT 50").bind(now).all();
  const expired = (results || []).map((r) => String(r.address));
  if (expired.length) {
    const results = await env.DB.batch(expired.map((address) =>
      env.DB.prepare(
        "DELETE FROM addresses WHERE address = ? " +
        "AND expires_at IS NOT NULL AND expires_at <= ?")
        .bind(address, now)));
    const deleted = (results || []).reduce(
      (sum, r) => sum + Number(r?.meta?.changes || 0), 0);
    if (deleted > 0) {
      const list = expired.map((a) => `• <code>${htmlEscape(a)}</code>`).join("\n");
      await tgSend(cfg, cfg.ownerId,
        `⏳ ${faDigits(deleted)} آدرس منقضی‌شده حذف شد:\n` + list,
        mainKeyboard());
    }
  }
  await setBotState(env, "last_expiry_check", now);
}

/** Daily cleanup: delete non-starred mail older than 30 days plus its
 * bot_messages rows. Only the active instance runs it (primary, or
 * this backup while in charge); the shared last_cleanup Tehran-date
 * key dedupes across instances. */
async function maybeCleanupOldMail(env, state) {
  if (state.active_mode !== "worker") return; // primary cleans up itself
  const today = tehranDate(Math.floor(Date.now() / 1000));
  if (state.last_cleanup === today) return;
  await ensureEmailColumns(env);
  await env.DB.prepare(
    "DELETE FROM emails WHERE is_starred = 0 " +
    "AND date(received_at) < date('now', '-30 days')").run();
  await ensureBotMessages(env).catch(() => {});
  await env.DB.prepare(
    "DELETE FROM bot_messages WHERE email_id NOT IN (SELECT id FROM emails)"
  ).run().catch(() => {});
  await setBotState(env, "last_cleanup", today);
}

// ------------------------------------------------------------------- entry

// ------------------------------------------------------- browser view
// GET /view/<id>?exp=<unix>&sig=<hmac> renders the email as a web page.
// The signature is HMAC-SHA256 with the bot token as key (both the primary
// and this Worker have it; the token itself never appears in the URL) and
// expires after 30 days. The email HTML runs in a sandboxed iframe with no
// scripts; remote images are blocked until the reader taps "show images".

export const VIEW_LINK_TTL = 30 * 86400;

async function viewSignature(botToken, emailId, exp) {
  const key = await crypto.subtle.importKey(
    "raw", new TextEncoder().encode(botToken),
    { name: "HMAC", hash: "SHA-256" }, false, ["sign"]);
  const mac = await crypto.subtle.sign(
    "HMAC", key, new TextEncoder().encode(`view:${Number(emailId)}:${Number(exp)}`));
  return [...new Uint8Array(mac)].map((b) => b.toString(16).padStart(2, "0")).join("");
}

export async function viewUrl(cfg, emailId, exp) {
  const expires = Number(exp ?? (Math.floor(Date.now() / 1000) + VIEW_LINK_TTL));
  const sig = await viewSignature(cfg.botToken, emailId, expires);
  return `${cfg.backupWorkerUrl}/view/${Number(emailId)}?exp=${expires}&sig=${sig}`;
}

export async function emailKeyboard(cfg, emailId, starred = false,
    hasAttachments = false, otp = "", recipient = "", blocked = false) {
  const rows = [
    [{ text: "🌐 مشاهده در مرورگر", url: await viewUrl(cfg, emailId) }],
    [{ text: "🌐 ترجمه به فارسی", callback_data: `tr:${Number(emailId)}` }],
  ];
  if (otp) {
    rows.push([{ text: "📋 کپی کد تایید", copy_text: { text: String(otp) } }]);
  }
  if (recipient && validAddress(recipient)) {
    rows.push([{ text: "📋 کپی آدرس من",
                 copy_text: { text: String(recipient).trim() } }]);
  }
  rows.push([{ text: starred ? "☆ حذف ستاره" : "⭐ ستاره‌دار کن",
               callback_data: cbStar(emailId) }]);
  rows.push([{ text: blocked ? "✅ رفع مسدودی فرستنده" : "🚫 مسدود کردن فرستنده",
               callback_data: cbBlock(emailId) }]);
  if (hasAttachments) {
    rows.push([{ text: "📎 دانلود پیوست‌ها", callback_data: cbAttachments(emailId) }]);
  }
  rows.push([{ text: "⬅️ بازگشت", callback_data: CB.HOME }]);
  return rows;
}

export function blockRemoteImages(htmlText) {
  let html = String(htmlText);
  // Meta refresh would navigate the frame away: drop the tag entirely.
  html = html.replace(/<meta\b[^>]*>/gi, (tag) =>
    /http-equiv\s*=\s*(?:"refresh"|'refresh'|refresh\b)/i.test(tag) ? "" : tag);
  const blockAttr = (attr) => (whole, before, dq, sq, bare) => {
    const value = dq ?? sq ?? bare ?? "";
    if (/^(data:|cid:)/i.test(value.trim())) return whole;
    return `${before} data-blocked-${attr}="${htmlEscape(value).replace(/"/g, "&quot;")}"`;
  };
  html = html.replace(
    /<img\b([^>]*?)\bsrc\s*=\s*(?:"([^"]*)"|'([^']*)'|([^\s>]+))/gi,
    (whole, before, dq, sq, bare) => {
      const src = dq ?? sq ?? bare ?? "";
      if (/^(data:|cid:)/i.test(src)) return whole;
      return `<img${before} data-blocked-src="${htmlEscape(src).replace(/"/g, "&quot;")}"`;
    });
  for (const [tag, attr] of [["img", "srcset"], ["source", "srcset"],
                             ["source", "src"], ["video", "poster"]]) {
    const re = new RegExp(
      `(<${tag}\\b[^>]*?)\\s${attr}\\s*=\\s*(?:"([^"]*)"|'([^']*)'|([^\\s>]+))`, "gi");
    html = html.replace(re, blockAttr(attr));
  }
  // External url(...) in <style> blocks and inline style attributes.
  const killUrls = (css) => css.replace(
    /url\(\s*(['"]?)(?!data:)[^)]*\)/gi, "none");
  html = html.replace(/(<style\b[^>]*>)([\s\S]*?)(<\/style>)/gi,
    (_, open, css, close) => open + killUrls(css) + close);
  html = html.replace(/\bstyle\s*=\s*"([^"]*)"/gi,
    (whole, css) => `style="${killUrls(css)}"`);
  html = html.replace(/\bstyle\s*=\s*'([^']*)'/gi,
    (whole, css) => `style='${killUrls(css)}'`);
  return html;
}
function srcdocDocument(bodyHtml, mobile) {
  const mobileCss = mobile
    ? "body{padding:14px;font-size:15px}" +
      "*{max-width:100%!important;box-sizing:border-box}" +
      "table{width:100%!important}td,th{width:auto!important}" +
      "div,p,section,article{width:auto!important}"
    : "";
  return "<!doctype html><html><head><meta charset=\"utf-8\">" +
    "<meta name=\"viewport\" content=\"width=device-width, initial-scale=1\">" +
    "<base target=\"_blank\">" +
    "<style>body{margin:0;padding:20px;font-family:system-ui,-apple-system,'Segoe UI',Tahoma,sans-serif;" +
    "font-size:16px;line-height:1.7;color:#1a1a2e;background:#fff;word-break:break-word}" +
    "img{max-width:100%;height:auto}table{max-width:100%}a{color:#2563eb}" +
    mobileCss + "</style>" +
    `</head><body>${bodyHtml}</body></html>`;
}

export function renderViewPage(row) {
  const parsed = parseEmail(row.raw_text || "");
  const subject = parsed.subject || row.subject || "(بدون موضوع)";
  const sender = parsed.sender || row.sender || "";
  const recipient = parsed.recipient || row.recipient || "";
  const faLine = faDatetimeLine(row.received_at);
  const bodyHtml = parsed.html
    ? parsed.html
    : `<pre style="white-space:pre-wrap;font-family:inherit">${htmlEscape(
        parsed.text || "(متن قابل خواندنی در این ایمیل پیدا نشد)")}</pre>`;
  const docs = {
    desktopBlocked: srcdocDocument(blockRemoteImages(bodyHtml), false),
    desktopOriginal: srcdocDocument(bodyHtml, false),
    mobileBlocked: srcdocDocument(blockRemoteImages(bodyHtml), true),
    mobileOriginal: srcdocDocument(bodyHtml, true),
  };
  const hasRemoteImages = docs.desktopBlocked !== docs.desktopOriginal;
  const attachments = parsed.attachments.length
    ? `<div class="attachments"><h3>📎 پیوست‌ها</h3><ul>${parsed.attachments.map((a) =>
        `<li>${htmlEscape(a.name)} <span>(${humanSize(a.size)}, ${htmlEscape(a.contentType)})</span></li>`).join("")}</ul>` +
      "<p>پیوست‌ها اینجا دانلود نمی‌شوند؛ نسخه کامل در جیمیلِ فورواردشده است.</p></div>"
    : "";
  const json = (v) => JSON.stringify(v).replace(/</g, "\\u003c");
  return `<!doctype html>
<html lang="fa" dir="rtl">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta name="robots" content="noindex, nofollow">
<title>${htmlEscape(subject)}</title>
<style>
  *{box-sizing:border-box}
  body{margin:0;min-height:100vh;font-family:system-ui,-apple-system,"Segoe UI",Tahoma,sans-serif;
    background:linear-gradient(135deg,#0f0c29,#302b63 55%,#24243e);color:#f5f5fa;padding:20px 14px 40px}
  .wrap{max-width:1100px;margin:0 auto;transition:max-width .35s ease}
  .wrap.mobile{max-width:430px}
  .card{background:rgba(255,255,255,.07);border:1px solid rgba(255,255,255,.14);border-radius:20px;
    backdrop-filter:blur(14px);box-shadow:0 24px 60px rgba(0,0,0,.45);overflow:hidden}
  .head{padding:26px 28px 18px;border-bottom:1px solid rgba(255,255,255,.12)}
  .badge{display:inline-block;background:linear-gradient(90deg,#667eea,#764ba2);color:#fff;
    font-size:12px;padding:4px 12px;border-radius:999px;margin-bottom:12px}
  h1{margin:0 0 16px;font-size:clamp(20px,4vw,28px);line-height:1.5}
  .meta{display:grid;gap:8px;font-size:14px;color:#cfcfe8}
  .meta b{color:#fff;font-weight:600}
  .meta code{background:rgba(255,255,255,.1);padding:2px 8px;border-radius:8px;direction:ltr;display:inline-block}
  .toolbar{display:flex;gap:10px;flex-wrap:wrap;padding:14px 28px;border-bottom:1px solid rgba(255,255,255,.12)}
  button{cursor:pointer;border:1px solid rgba(255,255,255,.25);background:rgba(255,255,255,.1);
    color:#fff;padding:9px 18px;border-radius:999px;font-size:14px;font-family:inherit;transition:.2s}
  button:hover{background:rgba(255,255,255,.22)}
  button.primary{background:linear-gradient(90deg,#667eea,#764ba2);border:none}
  iframe{display:block;width:100%;height:72vh;border:0;background:#fff}
  .wrap.mobile iframe{height:76vh}
  button.active{background:linear-gradient(90deg,#667eea,#764ba2);border:none}
  .attachments{padding:18px 28px;border-top:1px solid rgba(255,255,255,.12);font-size:14px;color:#cfcfe8}
  .attachments h3{margin:0 0 10px;color:#fff;font-size:16px}
  .attachments ul{margin:0;padding-inline-start:20px}
  .attachments span{opacity:.75}
  .foot{text-align:center;color:#9a9ac0;font-size:12px;margin-top:16px}
</style>
</head>
<body>
<div class="wrap">
  <div class="card">
    <div class="head">
      <span class="badge">✉️ ایمیل</span>
      <h1>${htmlEscape(subject)}</h1>
      <div class="meta">
        <div>از: <code>${htmlEscape(sender)}</code></div>
        <div>به: <code>${htmlEscape(recipient)}</code></div>
        <div>زمان: <b>${htmlEscape(row.received_at || "")}</b>${faLine ? ` &nbsp;·&nbsp; <b>${htmlEscape(faLine)}</b>` : ""}</div>
      </div>
    </div>
    <div class="toolbar">
      <button id="mobileBtn">📱 حالت گوشی</button>
      <button id="desktopBtn">🖥️ حالت دسکتاپ</button>
      ${hasRemoteImages ? '<button class="primary" id="imgBtn">🖼️ نمایش عکس‌های ایمیل</button>' : ""}
      <button id="fullBtn">⛶ تمام‌صفحه</button>
    </div>
    <iframe id="mail" sandbox="allow-popups allow-popups-to-escape-sandbox" title="متن ایمیل"></iframe>
    ${attachments}
  </div>
  <div class="foot">این لینک خصوصی است و بعد از ۳۰ روز منقضی می‌شود؛ آن را با کسی به اشتراک نگذار.</div>
</div>
<script>
  var docs = {
    desktopBlocked: ${json(docs.desktopBlocked)},
    desktopOriginal: ${json(docs.desktopOriginal)},
    mobileBlocked: ${json(docs.mobileBlocked)},
    mobileOriginal: ${json(docs.mobileOriginal)}
  };
  var frame = document.getElementById("mail");
  var wrap = document.querySelector(".wrap");
  var mobileBtn = document.getElementById("mobileBtn");
  var desktopBtn = document.getElementById("desktopBtn");
  var mode = window.innerWidth <= 640 ? "mobile" : "desktop";
  var showImages = false;
  function render() {
    frame.srcdoc = docs[mode + (showImages ? "Original" : "Blocked")];
    wrap.classList.toggle("mobile", mode === "mobile");
    mobileBtn.classList.toggle("active", mode === "mobile");
    desktopBtn.classList.toggle("active", mode === "desktop");
  }
  mobileBtn.addEventListener("click", function () { mode = "mobile"; render(); });
  desktopBtn.addEventListener("click", function () { mode = "desktop"; render(); });
  render();
  var imgBtn = document.getElementById("imgBtn");
  if (imgBtn) imgBtn.addEventListener("click", function () {
    showImages = true;
    render();
    imgBtn.textContent = "✅ عکس‌ها نمایش داده شدند";
    imgBtn.disabled = true;
  });
  document.getElementById("fullBtn").addEventListener("click", function () {
    if (frame.requestFullscreen) frame.requestFullscreen();
  });
</script>
</body>
</html>`;
}

function viewErrorPage(message) {
  return `<!doctype html><html lang="fa" dir="rtl"><head><meta charset="utf-8">` +
    `<meta name="viewport" content="width=device-width, initial-scale=1">` +
    `<title>لینک نامعتبر</title><style>body{margin:0;min-height:100vh;display:grid;place-items:center;` +
    `font-family:system-ui,Tahoma,sans-serif;background:linear-gradient(135deg,#0f0c29,#302b63,#24243e);color:#fff}` +
    `.box{text-align:center;padding:40px}.box div{font-size:56px}</style></head>` +
    `<body><div class="box"><div>🔒</div><h1>${htmlEscape(message)}</h1>` +
    `<p>از داخل ربات تلگرام دوباره روی «مشاهده در مرورگر» بزن.</p></div></body></html>`;
}

async function handleViewRequest(env, cfg, url) {
  const match = url.pathname.match(/^\/view\/(\d+)$/);
  const headers = {
    "content-type": "text/html; charset=utf-8",
    "cache-control": "no-store",
    "referrer-policy": "no-referrer",
    "x-robots-tag": "noindex, nofollow",
    "content-security-policy":
      "default-src 'none'; style-src 'unsafe-inline'; script-src 'unsafe-inline'; " +
      "img-src data: https: http:; frame-src 'self' about: data: blob:",
  };
  if (!match) return new Response(viewErrorPage("لینک نامعتبر است"), { status: 404, headers });
  const emailId = Number(match[1]);
  const exp = Number(url.searchParams.get("exp") || 0);
  const sig = String(url.searchParams.get("sig") || "");
  const expected = cfg.botToken ? await viewSignature(cfg.botToken, emailId, exp) : "";
  let valid = sig.length === expected.length && expected.length > 0;
  if (valid) {
    let diff = 0;
    for (let i = 0; i < sig.length; i++) diff |= sig.charCodeAt(i) ^ expected.charCodeAt(i);
    valid = diff === 0;
  }
  if (!valid) return new Response(viewErrorPage("لینک نامعتبر است"), { status: 403, headers });
  if (exp < Math.floor(Date.now() / 1000)) {
    return new Response(viewErrorPage("این لینک منقضی شده است"), { status: 410, headers });
  }
  const row = await env.DB.prepare(
    "SELECT id, received_at, sender, recipient, subject, raw_text FROM emails WHERE id = ?"
  ).bind(emailId).first();
  if (!row) return new Response(viewErrorPage("این ایمیل پیدا نشد"), { status: 404, headers });
  return new Response(renderViewPage(row), { headers });
}

export default {
  async scheduled(event, env, ctx) {
    ctx.waitUntil(runCron(env).catch((err) =>
      console.error("backup cron failed:", err.message || err)));
  },

  async fetch(request, env, ctx) {
    const cfg = getConfig(env);
    const url = new URL(request.url);
    if (request.method === "GET" && url.pathname === "/") {
      // Health check only — never exposes mail, state or configuration.
      return new Response(
        JSON.stringify({ ok: true, service: "mail-backup-bot" }),
        { headers: { "content-type": "application/json; charset=utf-8" } });
    }
    if (request.method === "GET" && url.pathname.startsWith("/view/")) {
      return handleViewRequest(env, cfg, url);
    }
    if (request.method === "POST" && url.pathname === "/telegram") {
      const secret = request.headers.get("x-telegram-bot-api-secret-token") || "";
      if (!cfg.webhookSecret || secret !== cfg.webhookSecret) {
        return new Response("unauthorized", { status: 401 });
      }
      let update;
      try {
        update = await request.json();
      } catch (_) {
        return new Response("bad request", { status: 400 });
      }
      // Answer Telegram fast; do the work in the background. The table
      // ensure keeps old deployments upgrading without manual SQL.
      ctx.waitUntil((async () => {
        await ensureBotState(env).catch(() => {});
        await ensureBotMessages(env).catch(() => {});
        await handleUpdate(env, cfg, update);
      })().catch(async (err) => {
        console.error("update handling failed:", err.message || err);
        try {
          await tgSend(cfg, cfg.ownerId,
            `⚠️ خطایی رخ داد:\n<code>${htmlEscape(String(err.message || err).slice(0, 500))}</code>`);
        } catch (_) { /* owner unreachable; nothing else to do */ }
      }));
      return new Response("ok");
    }
    return new Response("not found", { status: 404 });
  },
};
