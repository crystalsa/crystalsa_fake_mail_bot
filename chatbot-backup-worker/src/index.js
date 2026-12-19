// crystalsa-chatbot-backup — Cloudflare Worker backup for the AI chatbot.
//
// Primary: chatbot/main.py on Wispbyte (long polling), beside the email bot.
// This backup stays idle while the primary heartbeat (chat_state in the
// shared D1 database) is fresh. If it goes stale, the cron trigger takes
// over via Telegram webhook; updates are queued (CHAT_QUEUE) and processed
// by the queue consumer so long model fallback chains do not block the
// webhook. When the primary returns it deletes the webhook itself.
//
// No dependencies. Secrets (CHATBOT_BOT_TOKEN, CHATBOT_ENCRYPTION_KEY,
// CHATBOT_WEBHOOK_SECRET) are Worker secrets — never put them in code or
// wrangler.toml. Provider API keys are stored encrypted in D1 and are
// never displayed or logged.

const TELEGRAM_API = "https://api.telegram.org/bot";
const MAX_TG_LEN = 3900;
export const RICH_MAX_LEN = 28000;
const PENDING_TTL = 900; // 15 minutes
export const PROGRESS_DEADLINE_MS = 60000;
const OVERALL_CAP_MS = 300000;
const NONSTREAM_CAP_MS = 120000;
export const IMAGE_GEN_TIMEOUT_MS = 180000;
export const TG_TIMEOUT_MS = 35000;
const CAP_TEST_PROGRESS_MS = 60000;
const CAP_TEST_OVERALL_MS = 120000;
const CAP_TEST_MAX_TOKENS = 256;
const MAX_ATTEMPTS = 10; // bound subrequests per job on the free plan
const MAX_STATUS_EDITS = 30;
const MAX_MEDIA_BYTES = 20 * 1024 * 1024;
const SYSTEM_PROMPT =
  "تو یک دستیار هوش مصنوعی فارسی‌زبان هستی. پاسخ‌ها را روشن، دقیق و " +
  "به‌اندازه لازم مفصل بده. اگر کاربر به زبان دیگری نوشت، به همان زبان پاسخ بده.";

// ------------------------------------------------------------ pure helpers

export function htmlEscape(text) {
  return String(text ?? "")
    .replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;");
}

/** Escape a name/error for interpolation into our markdown screens. */
export function mdSafe(text) {
  return String(text ?? "").replace(/([\\`*_~\[\]()#])/g, "\\$1");
}
/** Names inside `code spans`: a backtick would break the span. */
export function codeSafe(text) {
  return String(text ?? "").replace(/`/g, "'");
}
export function truncateDisplay(text, max = 80) {
  const s = String(text ?? "");
  return s.length <= max ? s : truncateText(s, max - 1);
}

export function truncateText(text, max) {
  let s = String(text ?? "");
  if (s.length <= max) return s;
  s = s.slice(0, max);
  const last = s.charCodeAt(s.length - 1);
  if (last >= 0xd800 && last <= 0xdbff) s = s.slice(0, -1);
  return s + "…";
}

function safeCut(text, cut) {
  if (cut > 0) {
    const last = text.charCodeAt(cut - 1);
    if (last >= 0xd800 && last <= 0xdbff) cut -= 1;
  }
  const amp = text.lastIndexOf("&", cut - 1);
  const semi = text.lastIndexOf(";", cut - 1);
  if (amp > semi && cut - amp <= 12 && amp > 0) cut = amp;
  return Math.max(1, cut);
}

/** Classic-fallback chunks: escaped plain text, so no HTML tag can be
 *  split; chunkText's safeCut also avoids splitting entities/surrogates. */
export function classicAnswerChunks(text, limit = MAX_TG_LEN) {
  return chunkText(htmlEscape(text), limit);
}

export function chunkText(text, limit = MAX_TG_LEN) {
  text = String(text ?? "");
  if (text.length <= limit) return [text];
  const chunks = [];
  let rest = text;
  while (rest.length > limit) {
    let cut = rest.lastIndexOf("\n", limit);
    if (cut < limit / 3) cut = limit;
    cut = safeCut(rest, cut);
    chunks.push(rest.slice(0, cut));
    rest = rest.slice(cut).replace(/^\n+/, "");
  }
  if (rest) chunks.push(rest);
  return chunks;
}

export function faNum(n) {
  return String(n).replace(/\d/g, (d) => "۰۱۲۳۴۵۶۷۸۹"[Number(d)]);
}

export function progressBar(pct) {
  const filled = Math.max(0, Math.min(10, Math.round(pct / 10)));
  return "█".repeat(filled) + "░".repeat(10 - filled);
}

/** Estimated completion percent from the model's average latency. */
export function estimatePct(elapsedMs, avgLatencyMs) {
  const avg = Number(avgLatencyMs) > 0 ? Number(avgLatencyMs) : 15000;
  return Math.max(1, Math.min(95, Math.round((elapsedMs / avg) * 100)));
}

export function pendingExpired(expiresAt, nowSec) {
  return !expiresAt || Number(expiresAt) <= nowSec;
}

export function needsSummary(messageCount, totalChars) {
  return messageCount > 40 || totalChars > 30000;
}

/**
 * Classify a provider failure and its cooldown.
 * kind: quota | auth | notfound | server | network | timeout | empty
 */
export function clampRetryAfter(sec) {
  const v = Number(sec) || 0;
  return v > 0 ? Math.max(60, Math.min(86400, Math.round(v))) : 0;
}

export function classifyError(status, message = "", retryAfterSec = 0) {
  const msg = String(message || "").toLowerCase();
  const retry = clampRetryAfter(retryAfterSec);
  // Quota/balance first: a 403 about balance is quota, not bad credentials.
  if (msg.includes("insufficient_quota") || msg.includes("insufficient quota") ||
      msg.includes("insufficient balance") || msg.includes("insufficient_balance") ||
      msg.includes("balance") || msg.includes("billing")) {
    return { kind: "quota", cooldownSec: retry || 86400 };
  }
  if (status === 429 || msg.includes("rate limit") || msg.includes("quota")) {
    return { kind: "quota", cooldownSec: retry || 1800 };
  }
  if (status === 401 || status === 403 || msg.includes("permission") ||
      msg.includes("unauthorized") || msg.includes("invalid api key") ||
      msg.includes("authentication")) {
    return { kind: "auth", cooldownSec: 86400 };
  }
  if (status === 404) return { kind: "notfound", cooldownSec: 86400 };
  if (msg.includes("timeout") || msg.includes("deadline")) {
    return { kind: "timeout", cooldownSec: 300 };
  }
  if (msg.includes("empty")) return { kind: "empty", cooldownSec: 300 };
  return { kind: "server", cooldownSec: 300 };
}

/**
 * Capability-probe outcome: "unknown" = transient (timeout/5xx/429/empty;
 * keep the previous cap value), "no" = definitive rejection only.
 */
export function capabilityOutcome(status, message = "") {
  const msg = String(message || "").toLowerCase();
  if (status === 429 || status >= 500) return "unknown";
  if (["timeout", "timed out", "rate limit", "quota", "empty response",
       "network", "connection", "temporarily", "overloaded", "try again"]
      .some((x) => msg.includes(x))) return "unknown";
  if ([400, 401, 403, 404, 422].includes(status)) return "no";
  if (["unsupported", "not supported", "model not found", "invalid api key",
       "unauthorized", "authentication"].some((x) => msg.includes(x))) {
    return "no";
  }
  return "unknown";
}

export function errorReasonFa(kind) {
  return {
    quota: "سهمیه تمام شده",
    auth: "کلید API پذیرفته نشد",
    notfound: "مدل پیدا نشد",
    timeout: "پاسخ نداد یا گیر کرد",
    empty: "پاسخ خالی برگرداند",
    server: "خطای سرور یا شبکه",
    setup: "خطای تنظیمات (کلید/آدرس)",
  }[kind] || "خطا";
}

const CAP_COLUMN = {
  text: "cap_text", image: "cap_image", file: "cap_file",
  voice: "cap_voice", search: "cap_search", image_gen: "cap_image_gen",
};

/**
 * Order fallback candidates.
 * models: rows with priority, enabled, provider_enabled, cooldown_until, caps.
 * Returns { ordered, ready, earliestCooldown } where ordered is the full
 * candidate order (manual: selected first, then priority) and ready is the
 * subset not in cooldown. Media capability filtering happens via `cap`.
 */
export function orderCandidates(models, user, { cap = null, nowSec = 0 } = {}) {
  let list = (models || []).filter(
    (m) => Number(m.enabled) === 1 && Number(m.provider_enabled ?? 1) === 1);
  if (cap && CAP_COLUMN[cap]) {
    list = list.filter((m) => Number(m[CAP_COLUMN[cap]]) === 1);
  }
  list = [...list].sort((a, b) =>
    (Number(a.priority) - Number(b.priority)) || (Number(a.id) - Number(b.id)));
  if (user && user.mode === "manual" && user.selected_model_id) {
    const idx = list.findIndex((m) => Number(m.id) === Number(user.selected_model_id));
    if (idx > 0) {
      const [sel] = list.splice(idx, 1);
      list.unshift(sel);
    }
  }
  const ready = list.filter((m) => Number(m.cooldown_until || 0) <= nowSec);
  const cooled = list.filter((m) => Number(m.cooldown_until || 0) > nowSec);
  const earliestCooldown = cooled.length
    ? Math.min(...cooled.map((m) => Number(m.cooldown_until))) : 0;
  return { ordered: list, ready, earliestCooldown };
}

/** First candidate a message would hit (before cooldown skipping). */
export function firstCandidate(models, user) {
  const { ordered } = orderCandidates(models, user, { nowSec: 0 });
  return ordered[0] || null;
}

export function failoverDecision({ now, heartbeatAt, mode, threshold }) {
  const hb = Number(heartbeatAt) || 0;
  const stale = !hb || now - hb > threshold;
  if (stale && mode !== "backup") return "takeover";
  // Already backup but heartbeat still stale: periodically re-assert the
  // webhook (idempotent) instead of idling forever if it was lost.
  if (stale && mode === "backup") return "reassert";
  if (!stale && mode === "backup") return "handback_wait";
  return "idle";
}

/** Primary clamps its threshold to >=30 with a 30s heartbeat; the backup
 *  uses max(60, value) so the two never fight over a just-missed beat. */
export function clampFailoverThreshold(value) {
  const v = Number(value);
  return Math.max(60, Number.isFinite(v) && v > 0 ? v : 90);
}

export function clampPage(page, total, per) {
  const totalPages = Math.max(1, Math.ceil((Number(total) || 0) / per));
  const p = Math.floor(Number(page)) || 0;
  return Math.max(0, Math.min(totalPages - 1, p));
}

export function parseDesired(v) {
  return v === "0" ? 0 : v === "1" ? 1 : null;
}

export function isSensitivePending(kind) {
  return kind === "add_provider_key" ||
    String(kind || "").startsWith("edit_provider_key:");
}

export function isExtractableDocument(name = "", mime = "") {
  return isTextLike(name, mime) || mime === "application/pdf" ||
    String(name).toLowerCase().endsWith(".pdf");
}

/** Bounded summary batch: oldest messages first, stop before the char
 *  budget so summary_upto_id only advances past included messages. */
export function selectSummaryBatch(rows, maxChars = 30000, perMsg = 2000) {
  const included = [];
  let chars = 0;
  for (const row of rows || []) {
    const cost = Math.min(String(row.content || "").length, perMsg) + 12;
    if (included.length && chars + cost > maxChars) break;
    included.push(row);
    chars += cost;
  }
  return included;
}

// Callback data: short prefixes, numeric ids only, <= 64 bytes. Identical
// contract with the Python primary; buttons sent by either side work.
export const CB = {
  home: "home", newConv: "newconv", cancel: "cancel", noop: "noop",
  stats: "stats", profile: "profile", settings: "settings",
  imageGen: "imggen", models: "models:0", addProvider: "prov:add",
  addUser: "user:add", selectAuto: "sel:auto",
  convList: (p) => `convs:${p}`, convOpen: (id) => `conv:o:${id}`,
  convRename: (id) => `conv:r:${id}`, convDel: (id) => `conv:d:${id}`,
  convDelYes: (id) => `conv:dy:${id}`,
  providers: (p) => `providers:${p}`, provider: (id) => `prov:${id}`,
  providerToggle: (id, desired) => `prov:t:${id}` + (desired === undefined ? "" : `:${desired}`), providerKey: (id) => `prov:key:${id}`,
  providerBase: (id) => `prov:base:${id}`,
  providerModels: (id) => `prov:models:${id}`,
  providerDel: (id) => `prov:d:${id}`, providerDelYes: (id) => `prov:dy:${id}`,
  provModelsPage: (pid, p) => `pm:p:${pid}:${p}`,
  provModelToggle: (pid, idx, desired) => `pm:t:${pid}:${idx}` + (desired === undefined ? "" : `:${desired}`),
  provModelsDone: (pid) => `pm:ok:${pid}`,
  provManual: (pid) => `prov:manual:${pid}`,
  modelsList: (p) => `models:${p}`, model: (id) => `model:${id}`,
  modelToggle: (id, desired) => `model:t:${id}` + (desired === undefined ? "" : `:${desired}`), modelUp: (id) => `model:up:${id}`,
  modelDown: (id) => `model:dn:${id}`,
  modelCap: (id, cap, desired) => `model:cap:${id}:${cap}` + (desired === undefined ? "" : `:${desired}`),
  modelTest: (id) => `model:test:${id}`,
  modelTestGen: (id) => `model:igt:${id}`,
  modelTestGenYes: (id) => `model:igty:${id}`,
  modelRename: (id) => `model:ren:${id}`,
  modelDel: (id) => `model:d:${id}`, modelDelYes: (id) => `model:dy:${id}`,
  users: (p) => `users:${p}`, user: (id) => `user:${id}`,
  userToggle: (id, desired) => `user:t:${id}` + (desired === undefined ? "" : `:${desired}`),
  userManual: (id, desired) => `user:am:${id}` + (desired === undefined ? "" : `:${desired}`),
  userDel: (id) => `user:d:${id}`, userDelYes: (id) => `user:dy:${id}`,
  userDelKeep: (id) => `user:dyk:${id}`,
  userStats: (id) => `ustats:${id}`,
  userCapMsg: (id) => `user:capm:${id}`, userCapToken: (id) => `user:capt:${id}`,
  selectList: (p) => `selmodel:${p}`, selectModel: (id) => `sel:${id}`,
  retry: (id) => `retry:${id}`, mediaSwitch: (id) => `media:go:${id}`,
  mediaCancel: (id) => `media:cancel:${id}`,
  pfDel: (id) => `pf:del:${id}`, pfLearn: (desired) => `pf:learn:${desired}`,
  pfNow: "pf:now", pfClear: "pf:clear", pfClearYes: "pf:cleary",
  ansRegen: (id) => `ans:regen:${id}`, ansCont: (id) => `ans:cont:${id}`,
  ansCopy: (id) => `ans:copy:${id}`, ansModels: (id) => `ans:models:${id}`,
  ansModel: (rid, mid) => `ans:model:${rid}:${mid}`,
};

export function callbackBytes(data) {
  return new TextEncoder().encode(String(data)).length;
}

// ------------------------------------------------------- markdown -> rich

function inlineRich(escaped) {
  const stash = [];
  const keep = (html) => `\u0001${stash.push(html) - 1}\u0002`;
  let s = escaped.replace(/\\([\\`*_~\[\]()#])/g, (_, c) => keep(c));
  s = s.replace(/`([^`\n]+)`/g, (_, c) => keep(`<code>${c}</code>`));
  s = s.replace(/\[([^\]\n]+)\]\((https?:\/\/[^\s)]+)\)/g,
    (_, t, u) => keep(`<a href="${u.replace(/"/g, "&quot;")}">${t}</a>`));
  s = s.replace(/\*\*([^*\n]+)\*\*/g, "<b>$1</b>");
  s = s.replace(/__([^_\n]+)__/g, "<b>$1</b>");
  s = s.replace(/(^|[^*])\*([^*\n]+)\*/g, "$1<i>$2</i>");
  s = s.replace(/~~([^~\n]+)~~/g, "<s>$1</s>");
  return s.replace(/\u0001(\d+)\u0002/g, (_, i) => stash[Number(i)]);
}

/** Markdown-lite -> Telegram Rich HTML. Everything else is escaped. */
export function markdownToRich(md) {
  const lines = String(md ?? "").replace(/\r\n?/g, "\n").split("\n");
  const out = [];
  let para = [];
  let list = null; // {tag, items}
  const flushPara = () => {
    if (para.length) {
      out.push(`<p>${para.map((l) => inlineRich(htmlEscape(l))).join("<br>")}</p>`);
      para = [];
    }
  };
  const flushList = () => {
    if (list) {
      out.push(`<${list.tag}>${list.items
        .map((i) => `<li>${inlineRich(htmlEscape(i))}</li>`).join("")}</${list.tag}>`);
      list = null;
    }
  };
  for (let i = 0; i < lines.length; i++) {
    const line = lines[i];
    const fence = line.match(/^```/);
    if (fence) {
      flushPara(); flushList();
      const buf = [];
      i++;
      while (i < lines.length && !/^```/.test(lines[i])) buf.push(lines[i++]);
      out.push(`<pre><code>${htmlEscape(buf.join("\n"))}</code></pre>`);
      continue;
    }
    const heading = line.match(/^(#{1,6})\s+(.*)$/);
    if (heading) {
      flushPara(); flushList();
      const lvl = Math.min(6, heading[1].length);
      out.push(`<h${lvl}>${inlineRich(htmlEscape(heading[2].trim()))}</h${lvl}>`);
      continue;
    }
    if (/^\s*(-{3,}|\*{3,}|_{3,})\s*$/.test(line)) {
      flushPara(); flushList(); out.push("<hr/>"); continue;
    }
    const ul = line.match(/^\s*[-*•]\s+(.*)$/);
    const ol = line.match(/^\s*\d+[.)]\s+(.*)$/);
    if (ul || ol) {
      flushPara();
      const tag = ul ? "ul" : "ol";
      if (!list || list.tag !== tag) { flushList(); list = { tag, items: [] }; }
      list.items.push((ul || ol)[1]);
      continue;
    }
    const quote = line.match(/^>\s?(.*)$/);
    if (quote) {
      flushPara(); flushList();
      out.push(`<blockquote>${inlineRich(htmlEscape(quote[1]))}</blockquote>`);
      continue;
    }
    if (!line.trim()) { flushPara(); flushList(); continue; }
    flushList();
    para.push(line);
  }
  flushPara(); flushList();
  return out.join("");
}

/** Markdown-lite -> classic Telegram HTML (fallback). */
export function markdownToClassic(md) {
  const lines = String(md ?? "").replace(/\r\n?/g, "\n").split("\n");
  const out = [];
  let inFence = false;
  for (const line of lines) {
    if (/^```/.test(line)) { out.push(inFence ? "</pre>" : "<pre>"); inFence = !inFence; continue; }
    if (inFence) { out.push(htmlEscape(line)); continue; }
    const heading = line.match(/^#{1,6}\s+(.*)$/);
    const ul = line.match(/^\s*[-*•]\s+(.*)$/);
    const text = heading ? heading[1] : ul ? `• ${ul[1]}` : line;
    let s = inlineRich(htmlEscape(text));
    if (heading) s = `<b>${s}</b>`;
    out.push(s);
  }
  if (inFence) out.push("</pre>");
  return out.join("\n");
}

export function plainToRich(text) {
  return String(text || "").trim().split(/\n\s*\n/)
    .map((p) => p.trim()).filter(Boolean)
    .map((p) => `<p>${htmlEscape(p).replace(/\n/g, "<br>")}</p>`).join("");
}

// ------------------------------------------------------------------- crypto
// ChaCha20 (IETF, 12-byte nonce, counter 0) + HMAC-SHA256, identical to the
// Python primary. Stored: v1.<nonce_b64>.<ct_b64>.<tag_b64>

export function bytesToB64(bytes) {
  let bin = "";
  const CH = 0x8000;
  for (let i = 0; i < bytes.length; i += CH) {
    bin += String.fromCharCode(...bytes.subarray(i, i + CH));
  }
  return btoa(bin);
}

export function b64ToBytes(b64) {
  const bin = atob(String(b64));
  const out = new Uint8Array(bin.length);
  for (let i = 0; i < bin.length; i++) out[i] = bin.charCodeAt(i);
  return out;
}

function rotl(v, c) { return ((v << c) | (v >>> (32 - c))) >>> 0; }

function quarterRound(x, a, b, c, d) {
  x[a] = (x[a] + x[b]) >>> 0; x[d] = rotl(x[d] ^ x[a], 16);
  x[c] = (x[c] + x[d]) >>> 0; x[b] = rotl(x[b] ^ x[c], 12);
  x[a] = (x[a] + x[b]) >>> 0; x[d] = rotl(x[d] ^ x[a], 8);
  x[c] = (x[c] + x[d]) >>> 0; x[b] = rotl(x[b] ^ x[c], 7);
}

export function chacha20(key, nonce, data, counter = 0) {
  const consts = [0x61707865, 0x3320646e, 0x79622d32, 0x6b206574];
  const words = (bytes) => {
    const out = [];
    for (let i = 0; i < bytes.length; i += 4) {
      out.push((bytes[i] | (bytes[i + 1] << 8) | (bytes[i + 2] << 16) |
        (bytes[i + 3] << 24)) >>> 0);
    }
    return out;
  };
  const keyWords = words(key);
  const nonceWords = words(nonce);
  const out = new Uint8Array(data.length);
  let ctr = counter >>> 0;
  for (let offset = 0; offset < data.length; offset += 64) {
    const state = [...consts, ...keyWords, ctr, ...nonceWords];
    const work = [...state];
    for (let round = 0; round < 10; round++) {
      quarterRound(work, 0, 4, 8, 12);
      quarterRound(work, 1, 5, 9, 13);
      quarterRound(work, 2, 6, 10, 14);
      quarterRound(work, 3, 7, 11, 15);
      quarterRound(work, 0, 5, 10, 15);
      quarterRound(work, 1, 6, 11, 12);
      quarterRound(work, 2, 7, 8, 13);
      quarterRound(work, 3, 4, 9, 14);
    }
    const block = new Uint8Array(64);
    for (let i = 0; i < 16; i++) {
      const v = (work[i] + state[i]) >>> 0;
      block[i * 4] = v & 0xff;
      block[i * 4 + 1] = (v >>> 8) & 0xff;
      block[i * 4 + 2] = (v >>> 16) & 0xff;
      block[i * 4 + 3] = (v >>> 24) & 0xff;
    }
    const n = Math.min(64, data.length - offset);
    for (let i = 0; i < n; i++) out[offset + i] = data[offset + i] ^ block[i];
    ctr = (ctr + 1) >>> 0;
  }
  return out;
}

async function deriveKeys(material) {
  const enc = new TextEncoder();
  const [encKey, macKey] = await Promise.all([
    crypto.subtle.digest("SHA-256", enc.encode(`chatbot-enc-v1:${material}`)),
    crypto.subtle.digest("SHA-256", enc.encode(`chatbot-mac-v1:${material}`)),
  ]);
  return { encKey: new Uint8Array(encKey), macKey: new Uint8Array(macKey) };
}

async function hmac(macKey, data) {
  const key = await crypto.subtle.importKey(
    "raw", macKey, { name: "HMAC", hash: "SHA-256" }, false, ["sign"]);
  return new Uint8Array(await crypto.subtle.sign("HMAC", key, data));
}

export async function encryptSecret(material, plaintext, nonce = null) {
  const { encKey, macKey } = await deriveKeys(material);
  const iv = nonce ? new Uint8Array(nonce) : crypto.getRandomValues(new Uint8Array(12));
  const ct = chacha20(encKey, iv, new TextEncoder().encode(String(plaintext)), 0);
  const macData = new Uint8Array(iv.length + ct.length);
  macData.set(iv); macData.set(ct, iv.length);
  const tag = await hmac(macKey, macData);
  return `v1.${bytesToB64(iv)}.${bytesToB64(ct)}.${bytesToB64(tag)}`;
}

export async function decryptSecret(material, stored) {
  const parts = String(stored || "").split(".");
  if (parts.length !== 4 || parts[0] !== "v1") throw new Error("bad ciphertext format");
  const { encKey, macKey } = await deriveKeys(material);
  const iv = b64ToBytes(parts[1]);
  const ct = b64ToBytes(parts[2]);
  const tag = b64ToBytes(parts[3]);
  const macData = new Uint8Array(iv.length + ct.length);
  macData.set(iv); macData.set(ct, iv.length);
  const expected = await hmac(macKey, macData);
  let diff = expected.length ^ tag.length;
  for (let i = 0; i < Math.min(expected.length, tag.length); i++) {
    diff |= expected[i] ^ tag[i];
  }
  if (diff !== 0) throw new Error("ciphertext tag mismatch");
  return new TextDecoder().decode(chacha20(encKey, iv, ct, 0));
}

// -------------------------------------------------------------- SSE parsing

/** Incremental SSE parser: feed text chunks, get parsed JSON events. */
export function createSseParser() {
  let buffer = "";
  const parseLine = (line, events) => {
    const clean = line.replace(/\r$/, "");
    if (!clean.startsWith("data:")) return;
    const data = clean.slice(5).trim();
    if (!data || data === "[DONE]") return;
    try { events.push(JSON.parse(data)); } catch { /* partial line */ }
  };
  return {
    push(chunk) {
      buffer += chunk;
      const events = [];
      let idx;
      while ((idx = buffer.indexOf("\n")) >= 0) {
        parseLine(buffer.slice(0, idx), events);
        buffer = buffer.slice(idx + 1);
      }
      return events;
    },
    /** EOF: parse a final line that arrived without a trailing newline. */
    flush() {
      const events = [];
      if (buffer) parseLine(buffer, events);
      buffer = "";
      return events;
    },
  };
}

function contentPartsText(content) {
  if (typeof content === "string") return content;
  if (Array.isArray(content)) {
    return content.map((p) => (typeof p === "string" ? p
      : p?.text || p?.content || "")).join("");
  }
  return "";
}

export function streamDeltaText(event) {
  const choice = event?.choices?.[0];
  return contentPartsText(choice?.delta?.content ?? choice?.message?.content ?? "");
}

/** Only real content/reasoning counts as progress; keepalive comments,
 *  role-only deltas, empty chunks and usage-only events do not. */
export function streamHasActivity(event) {
  const delta = event?.choices?.[0]?.delta || {};
  return Boolean(
    contentPartsText(delta.content) ||
    contentPartsText(delta.reasoning_content) ||
    contentPartsText(delta.reasoning));
}

export function streamEventError(event) {
  const err = event?.error;
  if (!err) return null;
  const status = Number(err.status || err.code);
  return {
    status: status >= 400 && status < 600 ? status : 0,
    message: String(err.message || err.type || "stream error"),
  };
}

export function usageTokens(usage) {
  if (!usage) return 0;
  return Number(usage.total_tokens) ||
    (Number(usage.prompt_tokens) || 0) + (Number(usage.completion_tokens) || 0);
}

// ------------------------------------------------- phase 3: usage / caps
// Tehran is fixed UTC+3:30 (no DST); daily caps/stats use Tehran days.
export const TEHRAN_OFFSET_SEC = 3 * 3600 + 30 * 60;

export function tehranDay(tsSec) {
  return new Date((Number(tsSec) + TEHRAN_OFFSET_SEC) * 1000)
    .toISOString().slice(0, 10);
}

/** Unix second of Tehran midnight starting the day containing tsSec. */
export function tehranDayStartTs(tsSec) {
  const shifted = Number(tsSec) + TEHRAN_OFFSET_SEC;
  return Math.floor(shifted / 86400) * 86400 - TEHRAN_OFFSET_SEC;
}

/** Text characters of a chat-completions messages array (media excluded). */
export function promptChars(messages) {
  let chars = 0;
  for (const m of messages || []) {
    if (typeof m.content === "string") chars += m.content.length;
    else if (Array.isArray(m.content)) {
      for (const part of m.content) {
        if (typeof part === "string") chars += part.length;
        else if (part?.type === "text") chars += String(part.text || "").length;
      }
    }
  }
  return chars;
}

/**
 * Split provider usage into in/out. Provider split if present; total-only
 * estimates input as promptChars/4 (clamped to the total); no usage at all
 * estimates both sides. Estimated splits carry est=1.
 */
export function splitUsage(usage, promptCharCount = 0, answerCharCount = 0) {
  const num = (v) => (v === undefined || v === null || v === "" ||
    !Number.isFinite(Number(v)) ? null : Math.max(0, Math.round(Number(v))));
  const pin = num(usage?.prompt_tokens ?? usage?.input_tokens);
  const pout = num(usage?.completion_tokens ?? usage?.output_tokens);
  const total = num(usage?.total_tokens);
  if (pin !== null && pout !== null) {
    return { tokens: total || pin + pout, tokensIn: pin, tokensOut: pout, est: 0 };
  }
  if (total) {
    if (pin !== null) {
      return { tokens: total, tokensIn: Math.min(pin, total),
        tokensOut: Math.max(0, total - pin), est: 0 };
    }
    if (pout !== null) {
      return { tokens: total, tokensIn: Math.max(0, total - pout),
        tokensOut: Math.min(pout, total), est: 0 };
    }
    const estIn = Math.max(0, Math.min(total, Math.round(promptCharCount / 4)));
    return { tokens: total, tokensIn: estIn, tokensOut: total - estIn, est: 1 };
  }
  if (pin !== null || pout !== null) {
    const tokensIn = pin ?? Math.round(promptCharCount / 4);
    const tokensOut = pout ?? Math.round(answerCharCount / 4);
    return { tokens: tokensIn + tokensOut, tokensIn, tokensOut, est: 1 };
  }
  const tokensIn = Math.round(promptCharCount / 4);
  const tokensOut = Math.round(answerCharCount / 4);
  return { tokens: tokensIn + tokensOut, tokensIn, tokensOut, est: 1 };
}

/** Cap input: Persian/Arabic digits ok, integer >= 0 (0 = unlimited). */
export function parseCapInput(text) {
  const normalized = String(text ?? "")
    .replace(/[۰-۹]/g, (d) => "۰۱۲۳۴۵۶۷۸۹".indexOf(d))
    .replace(/[٠-٩]/g, (d) => "٠١٢٣٤٥٦٧٨٩".indexOf(d))
    .replace(/[,٬\s]/g, "");
  if (!/^\d+$/.test(normalized)) return null;
  const value = Number(normalized);
  return Number.isSafeInteger(value) && value <= 999999999 ? value : null;
}

/**
 * Pure cap decision. caps: {daily_msg_cap, daily_token_cap};
 * used: {messages, tokens}. Returns null or {kind:'msg'|'token',cap,used}.
 */
export function capDecision(caps, used) {
  const msgCap = Number(caps?.daily_msg_cap) || 0;
  const tokenCap = Number(caps?.daily_token_cap) || 0;
  if (msgCap > 0 && (Number(used?.messages) || 0) >= msgCap) {
    return { kind: "msg", cap: msgCap, used: Number(used.messages) || 0 };
  }
  if (tokenCap > 0 && (Number(used?.tokens) || 0) >= tokenCap) {
    return { kind: "token", cap: tokenCap, used: Number(used.tokens) || 0 };
  }
  return null;
}

export function capRemaining(cap, used) {
  const c = Number(cap) || 0;
  return c > 0 ? Math.max(0, c - (Number(used) || 0)) : null; // null = unlimited
}

export function capBlockText(block) {
  const what = block.kind === "msg" ? "پیام" : "توکن";
  return `⛔ سقف روزانه ${what} تو تمام شده است.\n\n` +
    `سقف امروز: **${faNum(block.cap)}** · مصرف امروز: **${faNum(block.used)}**\n` +
    "سقف ساعت ۰۰:۰۰ به وقت تهران بازنشانی می‌شود.";
}

export function capLine(label, cap, used) {
  const c = Number(cap) || 0;
  if (!c) return `${label}: **نامحدود** (مصرف امروز: ${faNum(used || 0)})`;
  return `${label}: **${faNum(c)}** (مصرف امروز: ${faNum(used || 0)}، ` +
    `باقی‌مانده: ${faNum(capRemaining(c, used))})`;
}

// ------------------------------------------------------- phase 3: profile

export const PROFILE_LABELS = {
  language: "زبان و لحن",
  detail: "سطح جزئیات",
  topics: "موضوع‌ها و پروژه‌ها",
  level: "سطح دانش",
  address: "نحوه خطاب",
  format: "قالب پاسخ",
  other: "سایر",
};
export const PROFILE_CATEGORIES = Object.keys(PROFILE_LABELS);
export const LEARN_EVERY = 8;

/** Parse the learning model's JSON array; anything invalid is dropped. */
export function parseProfileItems(text) {
  const raw = String(text ?? "");
  const start = raw.indexOf("[");
  const end = raw.lastIndexOf("]");
  if (start < 0 || end <= start) return [];
  let parsed;
  try { parsed = JSON.parse(raw.slice(start, end + 1)); } catch { return []; }
  if (!Array.isArray(parsed)) return [];
  const seen = new Set();
  const items = [];
  for (const entry of parsed) {
    const category = String(entry?.category || "").trim();
    const item = String(entry?.item || "").replace(/\s+/g, " ").trim().slice(0, 120);
    if (!PROFILE_CATEGORIES.includes(category) || !item) continue;
    const key = `${category}\n${item}`;
    if (seen.has(key)) continue;
    seen.add(key);
    items.push({ category, item });
    if (items.length >= 12) break;
  }
  return items;
}

/** Compact system-prompt profile block, hard-capped at 1200 chars. */
export function profileSystemText(items) {
  if (!items?.length) return "";
  const lines = ["پروفایل کاربر (ترجیح‌های یادگرفته‌شده از گفت‌وگوهای قبلی؛ در پاسخ رعایت کن):"];
  for (const category of PROFILE_CATEGORIES) {
    const group = items.filter((i) => i.category === category);
    if (!group.length) continue;
    lines.push(`- ${PROFILE_LABELS[category]}: ${group.map((i) => i.item).join("؛ ")}`);
  }
  let text = lines.join("\n");
  if (text.length > 1200) text = truncateText(text, 1199);
  return text;
}

/** Answer keyboard; copy uses copy_text when the answer fits 256 chars. */
export function answerKeyboard(requestId, answerText) {
  const copyBtn = String(answerText ?? "").length <= 256
    ? { text: "📋 کپی متن", copy_text: { text: String(answerText ?? "") } }
    : btn("📋 کپی متن", CB.ansCopy(requestId));
  return kb([
    [btn("🔁 پاسخ دوباره", CB.ansRegen(requestId)),
     btn("▶️ ادامه بده", CB.ansCont(requestId))],
    [copyBtn, btn("🤖 مدل دیگر جواب بده", CB.ansModels(requestId))],
    [btn("🆕 گفت‌وگوی جدید", CB.newConv), btn("💬 گفت‌وگوها", CB.convList(0)),
     btn("🏠 منو", CB.home)],
  ]);
}

// ------------------------------------------------------------- media helpers

const TEXT_EXTS = new Set(["txt", "md", "markdown", "json", "csv", "tsv", "log",
  "py", "js", "ts", "html", "htm", "css", "xml", "yaml", "yml", "toml", "ini",
  "sh", "c", "h", "cpp", "java", "go", "rs", "php", "sql", "srt", "vtt"]);

export function isTextLike(name = "", mime = "") {
  const ext = String(name).split(".").pop().toLowerCase();
  return TEXT_EXTS.has(ext) || String(mime).startsWith("text/") ||
    mime === "application/json";
}

export function voiceFormat(mime = "", name = "") {
  const m = String(mime).toLowerCase();
  if (m.includes("wav")) return "wav";
  if (m.includes("mpeg") || m.includes("mp3")) return "mp3";
  if (String(name).toLowerCase().endsWith(".wav")) return "wav";
  if (String(name).toLowerCase().endsWith(".mp3")) return "mp3";
  return "ogg";
}

/** Best-effort PDF text extraction (FlateDecode streams, Tj/TJ operators). */
export async function extractPdfText(bytes) {
  const latin = new TextDecoder("latin1").decode(bytes);
  const texts = [];
  const streamRe = /stream\r?\n([\s\S]*?)\r?\nendstream/g;
  let m;
  while ((m = streamRe.exec(latin)) !== null) {
    let content = m[1];
    const raw = new Uint8Array([...content].map((c) => c.charCodeAt(0) & 0xff));
    try {
      const ds = new DecompressionStream("deflate");
      const reader = new Blob([raw]).stream().pipeThrough(ds).getReader();
      const parts = [];
      let total = 0;
      const CAP = 5 * 1024 * 1024; // decompression-bomb guard per stream
      for (;;) {
        const { done, value } = await reader.read();
        if (done) break;
        total += value.byteLength;
        if (total > CAP) { try { await reader.cancel(); } catch { /* capped */ } break; }
        parts.push(value);
      }
      const merged = new Uint8Array(parts.reduce((n, c) => n + c.byteLength, 0));
      let off = 0;
      for (const c of parts) { merged.set(c, off); off += c.byteLength; }
      content = new TextDecoder("latin1").decode(merged);
    } catch { /* uncompressed stream: use as-is */ }
    for (const tm of content.matchAll(/\((?:\\.|[^()\\])*\)\s*Tj/g)) {
      texts.push(unescapePdfString(tm[0].slice(1, tm[0].lastIndexOf(")"))));
    }
    for (const tm of content.matchAll(/\[((?:\\.|[^\]\\])*)\]\s*TJ/g)) {
      for (const sm of tm[1].matchAll(/\((?:\\.|[^()\\])*\)/g)) {
        texts.push(unescapePdfString(sm[0].slice(1, -1)));
      }
    }
    if (texts.join("").length > 60000) break;
  }
  return texts.join(" ").replace(/\s+/g, " ").trim().slice(0, 60000);
}

function unescapePdfString(s) {
  return s.replace(/\\([nrtbf()\\])/g, (_, c) =>
    ({ n: "\n", r: "\r", t: "\t", b: "\b", f: "\f" }[c] || c))
    .replace(/\\([0-7]{1,3})/g, (_, o) => String.fromCharCode(parseInt(o, 8)));
}

// ------------------------------------------------------------------- config

function getConfig(env) {
  const trim = (v) => String(v || "").trim();
  return {
    token: trim(env.CHATBOT_BOT_TOKEN),
    ownerId: Number(env.OWNER_ID) || 0,
    encMaterial: trim(env.CHATBOT_ENCRYPTION_KEY) || trim(env.CHATBOT_BOT_TOKEN),
    webhookSecret: trim(env.CHATBOT_WEBHOOK_SECRET),
    backupUrl: trim(env.BACKUP_WORKER_URL).replace(/\/+$/, ""),
    failoverAfter: clampFailoverThreshold(env.FAILOVER_AFTER_SECONDS),
    db: env.DB,
    queue: env.CHAT_QUEUE || null,
  };
}

const nowSec = () => Math.floor(Date.now() / 1000);

// ----------------------------------------------------------------------- DB

const SCHEMA = [
  `CREATE TABLE IF NOT EXISTS chat_state (key TEXT PRIMARY KEY, value TEXT)`,
  `CREATE TABLE IF NOT EXISTS chat_users (
     telegram_id INTEGER PRIMARY KEY, is_owner INTEGER DEFAULT 0,
     enabled INTEGER DEFAULT 1, mode TEXT DEFAULT 'auto',
     selected_model_id INTEGER, allow_manual INTEGER DEFAULT 1,
     active_conversation_id INTEGER,
     daily_msg_cap INTEGER DEFAULT 0, daily_token_cap INTEGER DEFAULT 0,
     learning_enabled INTEGER DEFAULT 1,
     created_at INTEGER, last_seen_at INTEGER)`,
  `CREATE TABLE IF NOT EXISTS chat_providers (
     id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT, base_url TEXT,
     api_key_enc TEXT, enabled INTEGER DEFAULT 1, created_at INTEGER)`,
  `CREATE TABLE IF NOT EXISTS chat_models (
     id INTEGER PRIMARY KEY AUTOINCREMENT, provider_id INTEGER,
     model_id TEXT, display_name TEXT, priority INTEGER,
     enabled INTEGER DEFAULT 1, cap_text INTEGER DEFAULT 1,
     cap_image INTEGER DEFAULT 0, cap_file INTEGER DEFAULT 0,
     cap_voice INTEGER DEFAULT 0, cap_search INTEGER DEFAULT 0,
     cap_image_gen INTEGER DEFAULT 0, cooldown_until INTEGER DEFAULT 0,
     last_error TEXT, avg_latency_ms INTEGER DEFAULT 0, created_at INTEGER,
     UNIQUE(provider_id, model_id))`,
  `CREATE TABLE IF NOT EXISTS chat_conversations (
     id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER, title TEXT,
     summary TEXT DEFAULT '', summary_upto_id INTEGER DEFAULT 0,
     created_at INTEGER, updated_at INTEGER)`,
  `CREATE TABLE IF NOT EXISTS chat_messages (
     id INTEGER PRIMARY KEY AUTOINCREMENT, conversation_id INTEGER,
     user_id INTEGER, role TEXT, content TEXT, media_kind TEXT DEFAULT '',
     media_file_id TEXT DEFAULT '', media_name TEXT DEFAULT '',
     model_name TEXT DEFAULT '', tokens INTEGER DEFAULT 0,
     tokens_in INTEGER DEFAULT 0, tokens_out INTEGER DEFAULT 0,
     tokens_est INTEGER DEFAULT 0,
     created_at INTEGER)`,
  `CREATE TABLE IF NOT EXISTS chat_pending (
     user_id INTEGER PRIMARY KEY, kind TEXT, data TEXT, expires_at INTEGER)`,
  `CREATE TABLE IF NOT EXISTS chat_requests (
     id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER,
     conversation_id INTEGER, payload TEXT, status TEXT,
     created_at INTEGER, updated_at INTEGER)`,
  `CREATE TABLE IF NOT EXISTS chat_update_claims (
     update_id INTEGER PRIMARY KEY, status TEXT, claimed_at INTEGER)`,
  `CREATE TABLE IF NOT EXISTS chat_user_locks (
     user_id INTEGER PRIMARY KEY, token TEXT, expires_at INTEGER)`,
  `CREATE TABLE IF NOT EXISTS chat_profile_items (
     id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER, category TEXT,
     item TEXT, created_at INTEGER, updated_at INTEGER,
     UNIQUE(user_id,category,item))`,
  `CREATE TABLE IF NOT EXISTS chat_profile_state (
     user_id INTEGER PRIMARY KEY, msgs_since INTEGER DEFAULT 0,
     last_learned_at INTEGER DEFAULT 0, last_msg_id INTEGER DEFAULT 0)`,
  `CREATE TABLE IF NOT EXISTS chat_usage (
     user_id INTEGER, day TEXT, messages INTEGER DEFAULT 0,
     tokens_in INTEGER DEFAULT 0, tokens_out INTEGER DEFAULT 0,
     tokens_est INTEGER DEFAULT 0, PRIMARY KEY(user_id,day))`,
  `CREATE TABLE IF NOT EXISTS chat_model_usage (
     user_id INTEGER, day TEXT, model_name TEXT, messages INTEGER DEFAULT 0,
     tokens INTEGER DEFAULT 0, PRIMARY KEY(user_id,day,model_name))`,
  `CREATE INDEX IF NOT EXISTS chat_messages_conv ON chat_messages(conversation_id, id)`,
  `CREATE INDEX IF NOT EXISTS chat_conversations_user ON chat_conversations(user_id, updated_at)`,
  `CREATE INDEX IF NOT EXISTS chat_usage_day ON chat_usage(day)`,
  `CREATE INDEX IF NOT EXISTS chat_model_usage_day ON chat_model_usage(day)`,
  `CREATE INDEX IF NOT EXISTS chat_profile_items_user ON chat_profile_items(user_id)`,
];

// Columns added after the first deploy; ALTER is a no-op error if present.
const SCHEMA_ALTERS = [
  "ALTER TABLE chat_users ADD COLUMN active_conversation_id INTEGER",
  "ALTER TABLE chat_users ADD COLUMN daily_msg_cap INTEGER DEFAULT 0",
  "ALTER TABLE chat_users ADD COLUMN daily_token_cap INTEGER DEFAULT 0",
  "ALTER TABLE chat_users ADD COLUMN learning_enabled INTEGER DEFAULT 1",
  "ALTER TABLE chat_messages ADD COLUMN tokens_in INTEGER DEFAULT 0",
  "ALTER TABLE chat_messages ADD COLUMN tokens_out INTEGER DEFAULT 0",
  "ALTER TABLE chat_messages ADD COLUMN tokens_est INTEGER DEFAULT 0",
];

let schemaReady = false;
async function ensureSchema(db) {
  if (schemaReady || !db) return;
  await db.batch(SCHEMA.map((sql) => db.prepare(sql)));
  for (const sql of SCHEMA_ALTERS) {
    try { await db.prepare(sql).run(); } catch { /* column already exists */ }
  }
  schemaReady = true;
}

async function dbAll(db, sql, ...params) {
  const { results } = await dbReadRetry(
    () => db.prepare(sql).bind(...params).all());
  return results || [];
}
// Read retries: one transient D1 failure must not fail a whole update
// (parity with primary D1.query; writes are never retried here).
export async function dbReadRetry(fn, attempts = 3) {
  let last;
  for (let i = 0; i < attempts; i++) {
    try { return await fn(); } catch (e) {
      last = e;
      if (i + 1 < attempts) {
        await new Promise((r) => setTimeout(r, 200 * (i + 1)));
      }
    }
  }
  throw last;
}
async function dbFirst(db, sql, ...params) {
  return dbReadRetry(() => db.prepare(sql).bind(...params).first());
}
async function dbRun(db, sql, ...params) {
  return db.prepare(sql).bind(...params).run();
}

async function getState(db, key) {
  const row = await dbFirst(db, "SELECT value FROM chat_state WHERE key=?", key);
  return row ? row.value : null;
}
async function setState(db, key, value) {
  await dbRun(db,
    "INSERT INTO chat_state(key,value) VALUES(?,?) " +
    "ON CONFLICT(key) DO UPDATE SET value=excluded.value", key, String(value));
}

async function ensureOwner(cfg) {
  if (!cfg.ownerId) return;
  await dbRun(cfg.db,
    `INSERT INTO chat_users(telegram_id,is_owner,enabled,mode,created_at,last_seen_at)
     VALUES(?,1,1,'auto',?,?)
     ON CONFLICT(telegram_id) DO UPDATE SET is_owner=1, enabled=1`,
    cfg.ownerId, nowSec(), nowSec());
}

async function getUser(cfg, telegramId) {
  if (telegramId === cfg.ownerId) await ensureOwner(cfg);
  return dbFirst(cfg.db, "SELECT * FROM chat_users WHERE telegram_id=?", telegramId);
}

async function setPending(cfg, userId, kind, data = {}) {
  // A pending API-key entry is never silently replaced by another
  // ask-text flow; the user must finish or cancel it first.
  const existing = await getPending(cfg, userId).catch(() => null);
  if (existing && isSensitivePending(existing.kind) &&
      !isSensitivePending(kind)) {
    return false;
  }
  await dbRun(cfg.db,
    `INSERT INTO chat_pending(user_id,kind,data,expires_at) VALUES(?,?,?,?)
     ON CONFLICT(user_id) DO UPDATE SET kind=excluded.kind,
       data=excluded.data, expires_at=excluded.expires_at`,
    userId, kind, JSON.stringify(data), nowSec() + PENDING_TTL);
  return true;
}
async function getPending(cfg, userId) {
  const row = await dbFirst(cfg.db, "SELECT * FROM chat_pending WHERE user_id=?", userId);
  if (!row) return null;
  if (pendingExpired(row.expires_at, nowSec())) {
    await clearPending(cfg, userId);
    return null;
  }
  let data = {};
  try { data = JSON.parse(row.data || "{}"); } catch { /* keep {} */ }
  return { kind: row.kind, data };
}
async function clearPending(cfg, userId) {
  await dbRun(cfg.db, "DELETE FROM chat_pending WHERE user_id=?", userId);
}

async function listModels(cfg) {
  return dbAll(cfg.db,
    `SELECT m.*, p.name AS provider_name, p.base_url, p.api_key_enc,
            p.enabled AS provider_enabled
     FROM chat_models m JOIN chat_providers p ON p.id=m.provider_id
     ORDER BY m.priority ASC, m.id ASC LIMIT 200`);
}

/** One D1 batch (one subrequest) for several statements: [[sql, ...params]]. */
async function dbBatch(cfg, statements) {
  return cfg.db.batch(statements.map(([sql, ...params]) =>
    cfg.db.prepare(sql).bind(...params)));
}

/**
 * Record one successful generation in Tehran-day usage tables (atomic
 * upserts in one batch). countMessage=false for profile learning, whose
 * tokens count but which is not a user message. tokens_est stores the
 * estimated-token amount so stats can mark estimated totals.
 */
export async function recordUsage(cfg, userId, modelName, tokensIn, tokensOut,
    est, { countMessage = true } = {}) {
  const day = tehranDay(nowSec());
  const msgs = countMessage ? 1 : 0;
  const tin = Math.max(0, Math.round(Number(tokensIn) || 0));
  const tout = Math.max(0, Math.round(Number(tokensOut) || 0));
  await dbBatch(cfg, [
    [`INSERT INTO chat_usage(user_id,day,messages,tokens_in,tokens_out,tokens_est)
      VALUES(?,?,?,?,?,?)
      ON CONFLICT(user_id,day) DO UPDATE SET
        messages=messages+excluded.messages,
        tokens_in=tokens_in+excluded.tokens_in,
        tokens_out=tokens_out+excluded.tokens_out,
        tokens_est=tokens_est+excluded.tokens_est`,
     userId, day, msgs, tin, tout, est ? tin + tout : 0],
    [`INSERT INTO chat_model_usage(user_id,day,model_name,messages,tokens)
      VALUES(?,?,?,?,?)
      ON CONFLICT(user_id,day,model_name) DO UPDATE SET
        messages=messages+excluded.messages, tokens=tokens+excluded.tokens`,
     userId, day, String(modelName || ""), msgs, tin + tout],
  ]);
}

/** Fresh caps + today's usage in one query; null when generation may run. */
export async function checkCaps(cfg, userId) {
  const row = await dbFirst(cfg.db,
    `SELECT u.daily_msg_cap, u.daily_token_cap,
            COALESCE(g.messages,0) AS used_messages,
            COALESCE(g.tokens_in,0)+COALESCE(g.tokens_out,0) AS used_tokens
     FROM chat_users u
     LEFT JOIN chat_usage g ON g.user_id=u.telegram_id AND g.day=?
     WHERE u.telegram_id=?`, tehranDay(nowSec()), userId);
  if (!row) return null;
  return capDecision(row,
    { messages: row.used_messages, tokens: row.used_tokens });
}

async function todayUsage(cfg, userId) {
  const row = await dbFirst(cfg.db,
    `SELECT messages, tokens_in, tokens_out, tokens_est FROM chat_usage
     WHERE user_id=? AND day=?`, userId, tehranDay(nowSec()));
  return row || { messages: 0, tokens_in: 0, tokens_out: 0, tokens_est: 0 };
}

// ----------------------------------------------------------------- telegram

async function tg(cfg, method, payload) {
  const res = await fetch(`${TELEGRAM_API}${cfg.token}/${method}`, {
    method: "POST",
    headers: { "content-type": "application/json" },
    body: JSON.stringify(payload),
    signal: AbortSignal.timeout(TG_TIMEOUT_MS),
  });
  const data = await res.json().catch(() => ({}));
  if (!data.ok) {
    throw new Error(`telegram ${method}: ${data.description || res.status}`);
  }
  return data.result;
}

const kb = (rows) => ({ inline_keyboard: rows });
const btn = (text, data) => ({ text, callback_data: data });

async function tgSend(cfg, chatId, markdown, keyboard = null) {
  const payload = {
    chat_id: chatId, text: markdownToClassic(markdown),
    parse_mode: "HTML", disable_web_page_preview: true,
  };
  if (keyboard) payload.reply_markup = keyboard;
  return tg(cfg, "sendMessage", payload);
}

async function tgSendRich(cfg, chatId, richHtml, keyboard = null) {
  const payload = {
    chat_id: chatId,
    rich_message: { html: richHtml, is_rtl: true, skip_entity_detection: true },
  };
  if (keyboard) payload.reply_markup = keyboard;
  return tg(cfg, "sendRichMessage", payload);
}

/** Rich-first display with classic fallback; edits in place when possible. */
async function showScreen(cfg, chatId, markdown, keyboard, messageId = null) {
  const rich = markdownToRich(markdown);
  if (messageId) {
    try {
      return await tg(cfg, "editMessageText", {
        chat_id: chatId, message_id: messageId,
        rich_message: { html: rich, is_rtl: true, skip_entity_detection: true },
        reply_markup: keyboard,
      });
    } catch { /* fall through to classic edit */ }
    try {
      return await tg(cfg, "editMessageText", {
        chat_id: chatId, message_id: messageId,
        text: markdownToClassic(markdown), parse_mode: "HTML",
        disable_web_page_preview: true, reply_markup: keyboard,
      });
    } catch { /* fall through to a fresh message */ }
  }
  try {
    return await tgSendRich(cfg, chatId, rich, keyboard);
  } catch {
    return tgSend(cfg, chatId, markdown, keyboard);
  }
}

async function answerCallback(cfg, callbackId, text = "") {
  try {
    await tg(cfg, "answerCallbackQuery",
      text ? { callback_query_id: callbackId, text } : { callback_query_id: callbackId });
  } catch { /* expired callback: ignore */ }
}

function mainMenu(user) {
  if (Number(user.is_owner) === 1) {
    return kb([
      [btn("🆕 گفت‌وگوی جدید", CB.newConv), btn("💬 گفت‌وگوهای من", CB.convList(0))],
      [btn("🤖 مدل‌ها", CB.models), btn("👥 کاربرهای مجاز", CB.users(0))],
      [btn("📊 آمار کلی", CB.stats), btn("⚙️ تنظیمات", CB.settings)],
      [btn("🎨 ساخت عکس", CB.imageGen), btn("🤖 انتخاب مدل", CB.selectList(0))],
      [btn("🧠 پروفایل من", CB.profile)],
    ]);
  }
  const rows = [
    [btn("🆕 گفت‌وگوی جدید", CB.newConv), btn("💬 گفت‌وگوهای من", CB.convList(0))],
  ];
  if (Number(user.allow_manual) === 1) {
    rows.push([btn("🎨 ساخت عکس", CB.imageGen), btn("🤖 انتخاب مدل", CB.selectList(0))]);
  } else {
    rows.push([btn("🎨 ساخت عکس", CB.imageGen)]);
  }
  rows.push([btn("📊 آمار من", CB.stats), btn("🧠 پروفایل من", CB.profile)]);
  return kb(rows);
}

const homeRow = () => [btn("🏠 منوی اصلی", CB.home)];
const cancelRow = () => [btn("✖️ لغو", CB.cancel)];

function pageRow(page, totalPages, makeCb) {
  const row = [];
  if (page > 0) row.push(btn("⬅️ قبلی", makeCb(page - 1)));
  row.push(btn(`${faNum(page + 1)} از ${faNum(Math.max(1, totalPages))}`, CB.noop));
  if (page < totalPages - 1) row.push(btn("بعدی ➡️", makeCb(page + 1)));
  return row;
}

function jalaliDate(unixSec) {
  try {
    return new Intl.DateTimeFormat("fa-IR-u-ca-persian", {
      year: "numeric", month: "2-digit", day: "2-digit",
    }).format(new Date(unixSec * 1000));
  } catch {
    return new Date(unixSec * 1000).toISOString().slice(0, 10);
  }
}

async function showHome(cfg, chatId, user, messageId = null) {
  const modeText = user.mode === "manual" ? "دستی" : "اتوماتیک";
  await showScreen(cfg, chatId,
    `# 🤖 ربات چت‌بات\n\nسلام! پیامت را بفرست تا پاسخ بدهم.\n\nحالت انتخاب مدل: **${modeText}**`,
    mainMenu(user), messageId);
}

// ----------------------------------------------------- stats (phase 3)

const estMark = (estTokens) => (Number(estTokens) > 0 ? " (شامل تخمینی)" : "");

async function showUserStats(cfg, chatId, targetId, messageId, viewerIsOwner) {
  const today = tehranDay(nowSec());
  const weekStart = tehranDay(nowSec() - 6 * 86400);
  const [usageRes, msgRes, modelsRes, userRes] = await dbBatch(cfg, [
    [`SELECT
        COALESCE(SUM(CASE WHEN day=? THEN messages ELSE 0 END),0) AS msgs_today,
        COALESCE(SUM(CASE WHEN day>=? THEN messages ELSE 0 END),0) AS msgs_7d,
        COALESCE(SUM(CASE WHEN day=? THEN tokens_in ELSE 0 END),0) AS tin_today,
        COALESCE(SUM(CASE WHEN day=? THEN tokens_out ELSE 0 END),0) AS tout_today,
        COALESCE(SUM(CASE WHEN day=? THEN tokens_est ELSE 0 END),0) AS est_today,
        COALESCE(SUM(CASE WHEN day>=? THEN tokens_in+tokens_out ELSE 0 END),0) AS tokens_7d,
        COALESCE(SUM(CASE WHEN day>=? THEN tokens_est ELSE 0 END),0) AS est_7d,
        COALESCE(SUM(tokens_in+tokens_out),0) AS tokens_total,
        COALESCE(SUM(tokens_est),0) AS est_total
      FROM chat_usage WHERE user_id=?`,
     today, weekStart, today, today, today, weekStart, weekStart, targetId],
    [`SELECT
        COALESCE(SUM(CASE WHEN role='user' THEN 1 ELSE 0 END),0) AS user_msgs,
        MAX(created_at) AS last_at
      FROM chat_messages WHERE user_id=?`, targetId],
    [`SELECT model_name, SUM(messages) AS messages, SUM(tokens) AS tokens
      FROM chat_model_usage WHERE user_id=?
      GROUP BY model_name ORDER BY tokens DESC, messages DESC LIMIT 5`, targetId],
    ["SELECT * FROM chat_users WHERE telegram_id=?", targetId],
  ]);
  const u = usageRes.results?.[0] || {};
  const m = msgRes.results?.[0] || {};
  const target = userRes.results?.[0];
  const topModels = (modelsRes.results || []).filter((r) => r.model_name);
  const lines = [
    `# 📊 آمار ${viewerIsOwner && Number(targetId) !== Number(chatId) ? `کاربر ${targetId}` : "من"}`,
    "",
    `تولید پاسخ امروز: **${faNum(u.msgs_today || 0)}** · ۷ روز اخیر: **${faNum(u.msgs_7d || 0)}**`,
    `پیام‌های کاربر (کل): **${faNum(m.user_msgs || 0)}**`,
    `توکن امروز: ورودی **${faNum(u.tin_today || 0)}** · خروجی **${faNum(u.tout_today || 0)}**${estMark(u.est_today)}`,
    `توکن ۷ روز اخیر: **${faNum(u.tokens_7d || 0)}**${estMark(u.est_7d)} · کل: **${faNum(u.tokens_total || 0)}**${estMark(u.est_total)}`,
  ];
  if (target) {
    lines.push("",
      capLine("✉️ سقف پیام روزانه", target.daily_msg_cap, u.msgs_today || 0),
      capLine("🔢 سقف توکن روزانه", target.daily_token_cap,
        (Number(u.tin_today) || 0) + (Number(u.tout_today) || 0)));
  }
  lines.push("", "## 🤖 مدل‌های پرمصرف",
    topModels.length
      ? topModels.map((r) =>
          `- ${mdSafe(r.model_name)}: ${faNum(r.messages)} پاسخ · ${faNum(r.tokens)} توکن`).join("\n")
      : "هنوز مصرفی ثبت نشده است.");
  lines.push("", `آخرین فعالیت: ${m.last_at ? jalaliDate(Number(m.last_at)) : "—"}`);
  const buttons = [];
  if (viewerIsOwner) {
    buttons.push([btn("👤 صفحه کاربر", CB.user(targetId)),
      btn("👥 کاربرها", CB.users(0))]);
  }
  buttons.push(homeRow());
  await showScreen(cfg, chatId, lines.join("\n"), kb(buttons), messageId);
}

async function showOverallStats(cfg, chatId, messageId) {
  const today = tehranDay(nowSec());
  const weekStart = tehranDay(nowSec() - 6 * 86400);
  const [countsRes, usageRes, modelsRes, usersRes] = await dbBatch(cfg, [
    [`SELECT (SELECT COUNT(*) FROM chat_users) AS users,
            (SELECT COUNT(*) FROM chat_conversations) AS conversations,
            (SELECT COUNT(*) FROM chat_messages) AS messages_total`],
    [`SELECT
        COALESCE(SUM(CASE WHEN day=? THEN messages ELSE 0 END),0) AS msgs_today,
        COALESCE(SUM(CASE WHEN day>=? THEN messages ELSE 0 END),0) AS msgs_7d,
        COALESCE(SUM(messages),0) AS msgs_total,
        COALESCE(SUM(CASE WHEN day=? THEN tokens_in+tokens_out ELSE 0 END),0) AS tokens_today,
        COALESCE(SUM(CASE WHEN day=? THEN tokens_est ELSE 0 END),0) AS est_today,
        COALESCE(SUM(CASE WHEN day>=? THEN tokens_in+tokens_out ELSE 0 END),0) AS tokens_7d,
        COALESCE(SUM(CASE WHEN day>=? THEN tokens_est ELSE 0 END),0) AS est_7d,
        COALESCE(SUM(tokens_in+tokens_out),0) AS tokens_total,
        COALESCE(SUM(tokens_est),0) AS est_total
      FROM chat_usage`, today, weekStart, today, today, weekStart, weekStart],
    [`SELECT model_name, SUM(messages) AS messages, SUM(tokens) AS tokens
      FROM chat_model_usage GROUP BY model_name
      ORDER BY tokens DESC, messages DESC LIMIT 5`],
    [`SELECT user_id, SUM(messages) AS messages,
            SUM(tokens_in+tokens_out) AS tokens
      FROM chat_usage GROUP BY user_id
      ORDER BY tokens DESC, messages DESC LIMIT 5`],
  ]);
  const c = countsRes.results?.[0] || {};
  const u = usageRes.results?.[0] || {};
  const topModels = (modelsRes.results || []).filter((r) => r.model_name);
  const topUsers = usersRes.results || [];
  const lines = [
    "# 📊 آمار کلی", "",
    `کاربرها: **${faNum(c.users || 0)}** · گفت‌وگوها: **${faNum(c.conversations || 0)}**`,
    `تولید پاسخ امروز: **${faNum(u.msgs_today || 0)}** · ۷ روز اخیر: **${faNum(u.msgs_7d || 0)}** · کل: **${faNum(u.msgs_total || 0)}**`,
    `پیام‌های ذخیره‌شده (کل): **${faNum(c.messages_total || 0)}**`,
    `توکن امروز: **${faNum(u.tokens_today || 0)}**${estMark(u.est_today)} · ۷ روز اخیر: **${faNum(u.tokens_7d || 0)}**${estMark(u.est_7d)} · کل: **${faNum(u.tokens_total || 0)}**${estMark(u.est_total)}`,
    "", "## 🤖 مدل‌های پرمصرف",
    topModels.length
      ? topModels.map((r) =>
          `- ${mdSafe(r.model_name)}: ${faNum(r.messages)} پاسخ · ${faNum(r.tokens)} توکن`).join("\n")
      : "هنوز مصرفی ثبت نشده است.",
    "", "## 👥 کاربرهای پرمصرف",
    topUsers.length
      ? topUsers.map((r) =>
          `- ${r.user_id}: ${faNum(r.messages)} پاسخ · ${faNum(r.tokens)} توکن`).join("\n")
      : "هنوز مصرفی ثبت نشده است.",
  ];
  await showScreen(cfg, chatId, lines.join("\n"), kb([homeRow()]), messageId);
}

async function showStats(cfg, chatId, user, messageId) {
  if (Number(user.is_owner) === 1) return showOverallStats(cfg, chatId, messageId);
  return showUserStats(cfg, chatId, user.telegram_id, messageId, false);
}

// --------------------------------------------------- profile (phase 3)

async function showProfile(cfg, chatId, user, messageId) {
  const [itemsRes, stateRes] = await dbBatch(cfg, [
    [`SELECT id, category, item FROM chat_profile_items
      WHERE user_id=? ORDER BY category, id LIMIT 24`, user.telegram_id],
    [`SELECT u.learning_enabled, s.msgs_since, s.last_learned_at
      FROM chat_users u LEFT JOIN chat_profile_state s ON s.user_id=u.telegram_id
      WHERE u.telegram_id=?`, user.telegram_id],
  ]);
  const items = itemsRes.results || [];
  const state = stateRes.results?.[0] || {};
  const learning = Number(state.learning_enabled ?? user.learning_enabled ?? 1) === 1;
  const lines = ["# 🧠 پروفایل من", "",
    `یادگیری خودکار: **${learning ? "روشن" : "خاموش"}**` +
    (state.last_learned_at
      ? ` · آخرین یادگیری: ${jalaliDate(Number(state.last_learned_at))}` : "")];
  if (!items.length) {
    lines.push("", "هنوز چیزی از سبک و ترجیح‌هایت یاد نگرفته‌ام. " +
      `بعد از هر ${faNum(LEARN_EVERY)} پیام، خودکار پروفایلت را به‌روز می‌کنم؛ ` +
      "یا همین حالا «یادگیری همین حالا» را بزن.");
  } else {
    for (const category of PROFILE_CATEGORIES) {
      const group = items.filter((i) => i.category === category);
      if (!group.length) continue;
      lines.push("", `## ${PROFILE_LABELS[category]}`,
        group.map((i) => `- ${mdSafe(i.item)}`).join("\n"));
    }
    lines.push("", "برای حذف هر مورد، دکمه‌اش را بزن:");
  }
  const buttons = items.map((i) => [btn(
    `🗑️ ${truncateText(i.item, 40)}`, CB.pfDel(i.id))]);
  buttons.push([
    btn(learning ? "⏸️ خاموش کردن یادگیری" : "▶️ روشن کردن یادگیری",
      CB.pfLearn(learning ? 0 : 1)),
    btn("🔄 یادگیری همین حالا", CB.pfNow),
  ]);
  if (items.length) buttons.push([btn("🧹 پاک کردن پروفایل", CB.pfClear)]);
  buttons.push(homeRow());
  await showScreen(cfg, chatId, lines.join("\n"), kb(buttons), messageId);
}

async function showSettings(cfg, chatId, user, messageId) {
  const usage = await todayUsage(cfg, user.telegram_id);
  const learning = Number(user.learning_enabled ?? 1) === 1;
  const lines = [
    "# ⚙️ تنظیمات", "",
    `⏱️ مهلت پاسخ هر مدل: **${faNum(PROGRESS_DEADLINE_MS / 1000)} ثانیه** ` +
      "(اگر مدلی در این مدت پیشرفتی نکند، مدل بعدی امتحان می‌شود)",
    `🧠 یادگیری پروفایل من: **${learning ? "روشن" : "خاموش"}**`,
    capLine("✉️ سقف پیام روزانه من", user.daily_msg_cap, usage.messages),
    capLine("🔢 سقف توکن روزانه من", user.daily_token_cap,
      (Number(usage.tokens_in) || 0) + (Number(usage.tokens_out) || 0)),
  ];
  const buttons = [
    [btn("🧠 پروفایل من", CB.profile), btn("📊 آمار", CB.stats)],
  ];
  if (Number(user.is_owner) === 1) {
    buttons.push([btn("🤖 مدل‌ها", CB.models), btn("👥 کاربرهای مجاز", CB.users(0))]);
    buttons.push([btn("✉️ سقف پیام روزانه من", CB.userCapMsg(user.telegram_id)),
      btn("🔢 سقف توکن روزانه من", CB.userCapToken(user.telegram_id))]);
  }
  buttons.push(homeRow());
  await showScreen(cfg, chatId, lines.join("\n"), kb(buttons), messageId);
}

// ------------------------------------------------- provider/model management

const CAP_LABELS = [
  ["tx", "text", "متن"], ["im", "image", "عکس"], ["fi", "file", "فایل"],
  ["vo", "voice", "صوت"], ["se", "search", "جست‌وجو"], ["ig", "image_gen", "ساخت عکس"],
];
const capByCode = (code) => CAP_LABELS.find(([c]) => c === code);

async function showModelsHome(cfg, chatId, messageId) {
  const counts = await dbFirst(cfg.db,
    `SELECT (SELECT COUNT(*) FROM chat_providers) AS providers,
            (SELECT COUNT(*) FROM chat_models) AS models`);
  await showScreen(cfg, chatId,
    `# 🤖 مدل‌ها\n\nارائه‌دهنده‌ها: **${faNum(counts.providers)}**\nمدل‌ها: **${faNum(counts.models)}**\n\nشماره ۱ قوی‌ترین مدل است و جایگزینی به همین ترتیب انجام می‌شود.`,
    kb([
      [btn("📋 فهرست مدل‌ها", CB.modelsList(0)), btn("🏢 ارائه‌دهنده‌ها", CB.providers(0))],
      [btn("➕ افزودن ارائه‌دهنده", CB.addProvider)],
      homeRow(),
    ]), messageId);
}

async function showProviders(cfg, chatId, page, messageId) {
  const per = 10;
  const total = Number((await dbFirst(cfg.db,
    "SELECT COUNT(*) AS c FROM chat_providers"))?.c) || 0;
  page = clampPage(page, total, per);
  const rows = await dbAll(cfg.db,
    `SELECT p.*, (SELECT COUNT(*) FROM chat_models m WHERE m.provider_id=p.id) AS model_count
     FROM chat_providers p ORDER BY p.id ASC LIMIT ? OFFSET ?`,
    per, page * per);
  const buttons = rows.map((p) => [btn(
    `${Number(p.enabled) ? "🟢" : "🔴"} ${truncateText(p.name, 30)} (${faNum(p.model_count)} مدل)`,
    CB.provider(p.id))]);
  buttons.push([btn("➕ افزودن ارائه‌دهنده", CB.addProvider)]);
  if (total > per) buttons.push(pageRow(page, Math.ceil(total / per), CB.providers));
  buttons.push([btn("🔙 مدل‌ها", CB.models), ...homeRow()]);
  await showScreen(cfg, chatId,
    total ? "# 🏢 ارائه‌دهنده‌ها" : "# 🏢 ارائه‌دهنده‌ها\n\nهنوز ارائه‌دهنده‌ای اضافه نشده است.",
    kb(buttons), messageId);
}

async function showProvider(cfg, chatId, providerId, messageId) {
  const p = await dbFirst(cfg.db, "SELECT * FROM chat_providers WHERE id=?", providerId);
  if (!p) return showProviders(cfg, chatId, 0, messageId);
  const models = await dbAll(cfg.db,
    "SELECT display_name, priority FROM chat_models WHERE provider_id=? ORDER BY priority LIMIT 20",
    providerId);
  const modelLines = models.length
    ? models.map((m) => `- ${faNum(m.priority)}. ${mdSafe(m.display_name)}`).join("\n")
    : "مدلی ندارد.";
  await showScreen(cfg, chatId,
    `# 🏢 ${mdSafe(p.name)}\n\nآدرس: \`${codeSafe(p.base_url)}\`\nوضعیت: **${Number(p.enabled) ? "فعال" : "غیرفعال"}**\nکلید API: 🔒 ذخیره‌شده (نمایش داده نمی‌شود)\n\n## مدل‌ها\n${modelLines}`,
    kb([
      [btn("➕ افزودن مدل", CB.providerModels(p.id)),
       btn("✏️ افزودن دستی مدل", CB.provManual(p.id))],
      [btn(Number(p.enabled) ? "⏸️ غیرفعال کن" : "▶️ فعال کن",
         CB.providerToggle(p.id, Number(p.enabled) ? 0 : 1))],
      [btn("✏️ تغییر آدرس", CB.providerBase(p.id)), btn("🔑 تعویض کلید", CB.providerKey(p.id))],
      [btn("🗑️ حذف ارائه‌دهنده", CB.providerDel(p.id))],
      [btn("🔙 ارائه‌دهنده‌ها", CB.providers(0)), ...homeRow()],
    ]), messageId);
}

async function showModelsList(cfg, chatId, page, messageId) {
  const per = 10;
  const total = Number((await dbFirst(cfg.db,
    "SELECT COUNT(*) AS c FROM chat_models"))?.c) || 0;
  page = clampPage(page, total, per);
  const rows = await dbAll(cfg.db,
    `SELECT m.*, p.name AS provider_name, p.enabled AS provider_enabled
     FROM chat_models m JOIN chat_providers p ON p.id=m.provider_id
     ORDER BY m.priority ASC, m.id ASC LIMIT ? OFFSET ?`, per, page * per);
  const now = nowSec();
  const buttons = rows.map((m) => [btn(
    `${faNum(m.priority)}. ${Number(m.enabled) && Number(m.provider_enabled) ? "🟢" : "🔴"} ` +
    `${truncateText(m.display_name, 34)}${Number(m.cooldown_until) > now ? " ⏳" : ""}`,
    CB.model(m.id))]);
  buttons.push([btn("🏢 ارائه‌دهنده‌ها", CB.providers(0)),
    btn("➕ افزودن ارائه‌دهنده", CB.addProvider)]);
  if (total > per) buttons.push(pageRow(page, Math.ceil(total / per), CB.modelsList));
  buttons.push([btn("🔙 مدل‌ها", CB.models), ...homeRow()]);
  await showScreen(cfg, chatId,
    total ? "# 📋 مدل‌ها\n\nبه ترتیب قدرت؛ شماره ۱ قوی‌ترین است."
      : "# 📋 مدل‌ها\n\nهنوز مدلی اضافه نشده است. اول یک ارائه‌دهنده اضافه کن.",
    kb(buttons), messageId);
}

async function showModel(cfg, chatId, modelId, messageId) {
  const m = await dbFirst(cfg.db,
    `SELECT m.*, p.name AS provider_name, p.enabled AS provider_enabled
     FROM chat_models m JOIN chat_providers p ON p.id=m.provider_id WHERE m.id=?`,
    modelId);
  if (!m) return showModelsList(cfg, chatId, 0, messageId);
  const caps = CAP_LABELS.map(([code, key, label]) =>
    `${Number(m[CAP_COLUMN[key]]) ? "✅" : "❌"} ${label}`).join("  ");
  const cooldown = Number(m.cooldown_until) > nowSec()
    ? `\n⏳ در استراحت تا ${jalaliDate(Number(m.cooldown_until))}` : "";
  const lastError = m.last_error ? `\nآخرین خطا: ${mdSafe(truncateText(m.last_error, 120))}` : "";
  const capButtons = [];
  for (let i = 0; i < CAP_LABELS.length; i += 3) {
    capButtons.push(CAP_LABELS.slice(i, i + 3).map(([code, key, label]) => btn(
      `${Number(m[CAP_COLUMN[key]]) ? "✅" : "❌"} ${label}`,
      CB.modelCap(m.id, code, Number(m[CAP_COLUMN[key]]) ? 0 : 1))));
  }
  await showScreen(cfg, chatId,
    `# ${faNum(m.priority)}. ${mdSafe(m.display_name)}\n\n` +
    `ارائه‌دهنده: **${mdSafe(m.provider_name)}**\nشناسه مدل: \`${codeSafe(m.model_id)}\`\n` +
    `وضعیت: **${Number(m.enabled) ? "فعال" : "غیرفعال"}**${cooldown}${lastError}\n\nقابلیت‌ها: ${caps}`,
    kb([
      [btn(Number(m.enabled) ? "⏸️ غیرفعال کن" : "▶️ فعال کن",
         CB.modelToggle(m.id, Number(m.enabled) ? 0 : 1)),
       btn("⬆️ بالاتر", CB.modelUp(m.id)), btn("⬇️ پایین‌تر", CB.modelDown(m.id))],
      ...capButtons,
      [btn("🧪 تست قابلیت‌ها", CB.modelTest(m.id)),
       btn("🎨 تست ساخت عکس", CB.modelTestGen(m.id))],
      [btn("✏️ تغییر نام", CB.modelRename(m.id)), btn("🗑️ حذف مدل", CB.modelDel(m.id))],
      [btn("🔙 فهرست مدل‌ها", CB.modelsList(0)), ...homeRow()],
    ]), messageId);
}

async function fetchProviderModelIds(cfg, provider) {
  const apiKey = await decryptProviderKey(cfg, provider.api_key_enc);
  const res = await fetch(`${provider.base_url}/models`, {
    headers: { authorization: `Bearer ${apiKey}` },
    signal: AbortSignal.timeout(20000),
  });
  if (!res.ok) throw new Error(`HTTP ${res.status}`);
  const data = await res.json();
  const ids = (data.data || data.models || [])
    .map((x) => (typeof x === "string" ? x : x.id || x.name))
    .filter(Boolean).slice(0, 100);
  if (!ids.length) throw new Error("empty model list");
  return ids;
}

/** After adding a provider (or pressing add-models): list or manual entry. */
async function startProviderModelsFlow(cfg, chatId, userId, provider, messageId = null) {
  await showScreen(cfg, chatId,
    `# 🏢 ${mdSafe(provider.name)}\n\nدر حال گرفتن فهرست مدل‌ها از ارائه‌دهنده…`,
    kb([cancelRow()]), messageId);
  let ids;
  try {
    ids = await fetchProviderModelIds(cfg, provider);
  } catch (err) {
    await setPending(cfg, userId, `add_model_manual:${provider.id}`, {});
    await showScreen(cfg, chatId,
      `# 🏢 ${mdSafe(provider.name)}\n\nفهرست مدل‌ها گرفته نشد (${mdSafe(truncateText(err.message, 120))}). شناسه مدل (model_id) را بفرست تا دستی اضافه کنم.`,
      kb([cancelRow()]));
    return;
  }
  const existing = new Set((await dbAll(cfg.db,
    "SELECT model_id FROM chat_models WHERE provider_id=?", provider.id))
    .map((r) => r.model_id));
  await setPending(cfg, userId, `provider_models:${provider.id}`,
    { models: ids, selected: [], page: 0, existing: [...existing] });
  await showProviderModelsPage(cfg, chatId, userId, provider.id, 0);
}

async function showProviderModelsPage(cfg, chatId, userId, providerId, page, messageId = null) {
  const pending = await getPending(cfg, userId);
  if (!pending || pending.kind !== `provider_models:${providerId}`) {
    return showProvider(cfg, chatId, providerId, messageId);
  }
  const ids = pending.data.models || pending.data.ids || [];
  const selected = pending.data.selected || [];
  const existing = pending.data.existing || [];
  const per = 10;
  page = clampPage(page, ids.length, per);
  const totalPages = Math.ceil(ids.length / per);
  const buttons = ids.slice(page * per, page * per + per).map((id, i) => {
    const idx = page * per + i;
    const mark = existing.includes(id) ? "✔️" : selected.includes(idx) ? "✅" : "⬜";
    return [btn(`${mark} ${truncateText(id, 44)}`,
      CB.provModelToggle(providerId, idx, selected.includes(idx) ? 0 : 1))];
  });
  if (totalPages > 1) {
    buttons.push(pageRow(page, totalPages, (p) => CB.provModelsPage(providerId, p)));
  }
  buttons.push([
    btn(`➕ افزودن انتخاب‌شده‌ها (${faNum(selected.length)})`, CB.provModelsDone(providerId)),
    btn("✏️ ورود دستی", CB.provManual(providerId)),
  ]);
  buttons.push(cancelRow());
  await showScreen(cfg, chatId,
    "# انتخاب مدل‌ها\n\nمدل‌هایی را که می‌خواهی انتخاب کن، بعد «افزودن» را بزن. ✔️ یعنی قبلاً اضافه شده.",
    kb(buttons), messageId);
}

async function addModelRow(cfg, providerId, modelId) {
  // Priority computed inside the INSERT: no read-then-write race.
  await dbRun(cfg.db,
    `INSERT OR IGNORE INTO chat_models(provider_id,model_id,display_name,priority,created_at)
     SELECT ?,?,?,COALESCE(MAX(priority),0)+1,? FROM chat_models`,
    providerId, modelId, truncateDisplay(modelId, 80), nowSec());
}

// ---------------------------------------------------------- user management

async function showUsers(cfg, chatId, page, messageId) {
  const per = 10;
  const total = Number((await dbFirst(cfg.db,
    "SELECT COUNT(*) AS c FROM chat_users"))?.c) || 0;
  page = clampPage(page, total, per);
  const rows = await dbAll(cfg.db,
    `SELECT * FROM chat_users ORDER BY is_owner DESC, telegram_id ASC
     LIMIT ? OFFSET ?`, per, page * per);
  const buttons = rows.map((u) => [btn(
    `${Number(u.is_owner) ? "👑" : Number(u.enabled) ? "🟢" : "🔴"} ${u.telegram_id}`,
    CB.user(u.telegram_id))]);
  buttons.push([btn("➕ افزودن کاربر با آیدی عددی", CB.addUser)]);
  if (total > per) buttons.push(pageRow(page, Math.ceil(total / per), CB.users));
  buttons.push(homeRow());
  await showScreen(cfg, chatId, "# 👥 کاربرهای مجاز", kb(buttons), messageId);
}

async function showUserDetail(cfg, chatId, telegramId, messageId) {
  const [userRes, usageRes] = await dbBatch(cfg, [
    ["SELECT * FROM chat_users WHERE telegram_id=?", telegramId],
    [`SELECT messages, tokens_in, tokens_out FROM chat_usage
      WHERE user_id=? AND day=?`, telegramId, tehranDay(nowSec())],
  ]);
  const u = userRes.results?.[0];
  if (!u) return showUsers(cfg, chatId, 0, messageId);
  const usage = usageRes.results?.[0] ||
    { messages: 0, tokens_in: 0, tokens_out: 0 };
  const isOwner = Number(u.is_owner) === 1;
  const buttons = [];
  if (!isOwner) {
    buttons.push([
      btn(Number(u.enabled) ? "⏸️ غیرفعال کن" : "▶️ فعال کن",
        CB.userToggle(telegramId, Number(u.enabled) ? 0 : 1)),
      btn(`انتخاب دستی مدل: ${Number(u.allow_manual) ? "✅" : "❌"}`,
        CB.userManual(telegramId, Number(u.allow_manual) ? 0 : 1)),
    ]);
  }
  buttons.push([btn("📊 آمار کاربر", CB.userStats(telegramId))]);
  buttons.push([
    btn("✉️ سقف پیام روزانه", CB.userCapMsg(telegramId)),
    btn("🔢 سقف توکن روزانه", CB.userCapToken(telegramId)),
  ]);
  if (!isOwner) buttons.push([btn("🗑️ حذف کاربر", CB.userDel(telegramId))]);
  buttons.push([btn("🔙 کاربرها", CB.users(0)), ...homeRow()]);
  await showScreen(cfg, chatId,
    `# 👤 ${telegramId}${isOwner ? " (مالک)" : ""}\n\n` +
    `وضعیت: **${Number(u.enabled) ? "فعال" : "غیرفعال"}**\n` +
    `حالت مدل: **${u.mode === "manual" ? "دستی" : "اتوماتیک"}**\n` +
    `اجازه انتخاب دستی: **${Number(u.allow_manual) ? "دارد" : "ندارد"}**\n` +
    `یادگیری پروفایل: **${Number(u.learning_enabled ?? 1) ? "روشن" : "خاموش"}**\n\n` +
    `${capLine("✉️ سقف پیام روزانه", u.daily_msg_cap, usage.messages)}\n` +
    `${capLine("🔢 سقف توکن روزانه", u.daily_token_cap,
      (Number(usage.tokens_in) || 0) + (Number(usage.tokens_out) || 0))}`,
    kb(buttons), messageId);
}

// ------------------------------------------------------------- conversations

async function createConversation(cfg, userId, title = "گفت‌وگوی جدید") {
  const res = await dbRun(cfg.db,
    `INSERT INTO chat_conversations(user_id,title,created_at,updated_at)
     VALUES(?,?,?,?)`, userId, title, nowSec(), nowSec());
  const id = Number(res.meta.last_row_id);
  await dbRun(cfg.db,
    "UPDATE chat_users SET active_conversation_id=? WHERE telegram_id=?", id, userId);
  return id;
}

async function activeConversation(cfg, user) {
  if (user.active_conversation_id) {
    const conv = await dbFirst(cfg.db,
      "SELECT * FROM chat_conversations WHERE id=? AND user_id=?",
      user.active_conversation_id, user.telegram_id);
    if (conv) return conv;
  }
  const id = await createConversation(cfg, user.telegram_id);
  return dbFirst(cfg.db, "SELECT * FROM chat_conversations WHERE id=?", id);
}

async function showConversations(cfg, chatId, user, page, messageId) {
  const per = 8;
  const total = Number((await dbFirst(cfg.db,
    "SELECT COUNT(*) AS c FROM chat_conversations WHERE user_id=?",
    user.telegram_id))?.c) || 0;
  page = clampPage(page, total, per);
  const rows = await dbAll(cfg.db,
    `SELECT * FROM chat_conversations WHERE user_id=?
     ORDER BY updated_at DESC LIMIT ? OFFSET ?`, user.telegram_id, per, page * per);
  const buttons = rows.map((c) => [btn(
    `${Number(c.id) === Number(user.active_conversation_id) ? "🟢 " : ""}` +
    `${truncateText(c.title || "بدون عنوان", 36)} · ${jalaliDate(c.updated_at)}`,
    CB.convOpen(c.id))]);
  buttons.push([btn("🆕 گفت‌وگوی جدید", CB.newConv)]);
  if (total > per) buttons.push(pageRow(page, Math.ceil(total / per), CB.convList));
  buttons.push(homeRow());
  await showScreen(cfg, chatId,
    total ? "# 💬 گفت‌وگوهای من" : "# 💬 گفت‌وگوهای من\n\nهنوز گفت‌وگویی نداری.",
    kb(buttons), messageId);
}

async function showConversation(cfg, chatId, user, convId, messageId) {
  const conv = await dbFirst(cfg.db,
    "SELECT * FROM chat_conversations WHERE id=? AND user_id=?",
    convId, user.telegram_id);
  if (!conv) return showConversations(cfg, chatId, user, 0, messageId);
  await dbRun(cfg.db,
    "UPDATE chat_users SET active_conversation_id=? WHERE telegram_id=?",
    convId, user.telegram_id);
  const count = Number((await dbFirst(cfg.db,
    "SELECT COUNT(*) AS c FROM chat_messages WHERE conversation_id=?", convId))?.c) || 0;
  await showScreen(cfg, chatId,
    `# 💬 ${mdSafe(conv.title || "بدون عنوان")}\n\n${faNum(count)} پیام · ${jalaliDate(conv.updated_at)}\n\nاین گفت‌وگو فعال شد؛ پیام بعدی‌ات همین‌جا ادامه پیدا می‌کند.`,
    kb([
      [btn("✏️ تغییر نام", CB.convRename(convId)), btn("🗑️ حذف", CB.convDel(convId))],
      [btn("🔙 گفت‌وگوها", CB.convList(0)), ...homeRow()],
    ]), messageId);
}

// ------------------------------------------------------------ model selection

async function showSelectModel(cfg, chatId, user, page, messageId) {
  const per = 10;
  const models = (await listModels(cfg)).filter(
    (m) => Number(m.enabled) === 1 && Number(m.provider_enabled) === 1);
  page = clampPage(page, models.length, per);
  const totalPages = Math.max(1, Math.ceil(models.length / per));
  const buttons = [[btn(
    `${user.mode === "auto" ? "✅ " : ""}🔄 اتوماتیک (قوی‌ترین مدل موجود)`, CB.selectAuto)]];
  for (const m of models.slice(page * per, page * per + per)) {
    const mark = user.mode === "manual" &&
      Number(user.selected_model_id) === Number(m.id) ? "✅ " : "";
    buttons.push([btn(`${mark}${faNum(m.priority)}. ${truncateText(m.display_name, 40)}`,
      CB.selectModel(m.id))]);
  }
  if (totalPages > 1) buttons.push(pageRow(page, totalPages, CB.selectList));
  buttons.push(homeRow());
  await showScreen(cfg, chatId,
    models.length ? "# 🤖 انتخاب مدل" : "# 🤖 انتخاب مدل\n\nهنوز مدلی اضافه نشده است.",
    kb(buttons), messageId);
}

// -------------------------------------------------------------- chat engine

class ProviderError extends Error {
  constructor(status, message, retryAfter = 0) {
    super(message);
    this.status = status;
    this.retryAfter = retryAfter;
  }
}

/** Local setup problem (undecryptable key etc.): reported, never cooled down. */
class SetupError extends Error {
  constructor(message) { super(message); this.isSetup = true; }
}

async function decryptProviderKey(cfg, enc) {
  try {
    return await decryptSecret(cfg.encMaterial, enc);
  } catch {
    throw new SetupError("کلید API ارائه‌دهنده قابل خواندن نیست (خطای تنظیمات/رمزنگاری).");
  }
}

function parseRetryAfter(res) {
  const v = Number(res.headers.get("retry-after"));
  return Number.isFinite(v) && v > 0 ? v : 0;
}

async function providerFetch(cfg, model, path, body, timeoutMs, signal = null) {
  const apiKey = await decryptProviderKey(cfg, model.api_key_enc);
  const signals = [AbortSignal.timeout(timeoutMs)];
  if (signal) signals.push(signal);
  return fetch(`${model.base_url}${path}`, {
    method: "POST",
    headers: {
      "content-type": "application/json",
      authorization: `Bearer ${apiKey}`,
    },
    body: JSON.stringify(body),
    signal: signals.length > 1 && AbortSignal.any
      ? AbortSignal.any(signals) : signals[0],
  });
}

async function readErrorBody(res) {
  const text = await res.text().catch(() => "");
  try {
    const data = JSON.parse(text);
    return String(data.error?.message || data.message || text).slice(0, 300);
  } catch {
    return text.slice(0, 300);
  }
}

/**
 * One chat attempt against one model. Streaming first with a 60s progress
 * deadline; falls back to non-streaming when the provider rejects stream,
 * stream_options, or web_search_options. Returns {text, tokens}.
 */
async function attemptChat(cfg, model, messages,
    { useSearch = false, progressDeadlineMs = PROGRESS_DEADLINE_MS,
      overallCapMs = OVERALL_CAP_MS, maxTokens = 0 } = {}) {
  const base = { model: model.model_id, messages };
  if (maxTokens) base.max_tokens = maxTokens;
  let search = useSearch && Number(model.cap_search) === 1;
  let includeUsage = true;

  for (let variant = 0; variant < 3; variant++) {
    const body = { ...base, stream: true };
    if (includeUsage) body.stream_options = { include_usage: true };
    if (search) body.web_search_options = {};
    // The progress deadline starts BEFORE response headers: a provider
    // that hangs before answering counts against the same 60s.
    const started = Date.now();
    let lastActivity = started;
    const controller = new AbortController();
    let progressTimedOut = false;
    const armProgressTimer = () => setTimeout(() => {
      progressTimedOut = true;
      controller.abort();
    }, Math.max(1, progressDeadlineMs - (Date.now() - lastActivity)));
    let progressTimer = armProgressTimer();
    let res;
    try {
      res = await providerFetch(cfg, model, "/chat/completions", body,
        overallCapMs, controller.signal);
    } catch (err) {
      clearTimeout(progressTimer);
      if (err.isSetup) throw err;
      if (progressTimedOut) throw new ProviderError(0, "timeout: no progress");
      throw new ProviderError(0, `network: ${err.message}`);
    }
    if (!res.ok) {
      clearTimeout(progressTimer);
      const message = await readErrorBody(res);
      const lower = message.toLowerCase();
      if (search && lower.includes("web_search")) {
        search = false;
        await dbRun(cfg.db, "UPDATE chat_models SET cap_search=0 WHERE id=?", model.id);
        continue;
      }
      if (includeUsage && (lower.includes("stream_options") || lower.includes("include_usage"))) {
        includeUsage = false;
        continue;
      }
      // Definitive stream rejection: one non-stream retry (120s cap).
      // 404/auth/quota are not stream problems and never fall back.
      if ([400, 422].includes(res.status)) {
        return attemptChatNonStream(cfg, model, messages, search,
          { maxTokens, timeoutMs: NONSTREAM_CAP_MS });
      }
      throw new ProviderError(res.status, message, parseRetryAfter(res));
    }
    if (!res.body) {
      clearTimeout(progressTimer);
      throw new ProviderError(0, "empty response");
    }
    const reader = res.body.getReader();
    const decoder = new TextDecoder();
    const parser = createSseParser();
    let text = "";
    let usage = null;
    const handleEvents = (events) => {
      for (const event of events) {
        const streamErr = streamEventError(event);
        if (streamErr) {
          throw new ProviderError(streamErr.status, streamErr.message);
        }
        if (streamHasActivity(event)) {
          // Only content/reasoning resets the deadline; keepalive or
          // empty chunks leave the timer running.
          lastActivity = Date.now();
          clearTimeout(progressTimer);
          progressTimer = armProgressTimer();
        }
        text += streamDeltaText(event);
        if (event.usage &&
            usageTokens(event.usage) >= usageTokens(usage)) usage = event.usage;
      }
    };
    try {
      for (;;) {
        if (Date.now() - started > overallCapMs) {
          throw new ProviderError(0, "timeout: overall cap");
        }
        let chunk;
        try {
          chunk = await reader.read();
        } catch (err) {
          if (progressTimedOut) {
            throw new ProviderError(0, "timeout: no progress");
          }
          throw err;
        }
        if (chunk.done) break;
        handleEvents(parser.push(decoder.decode(chunk.value, { stream: true })));
      }
      handleEvents(parser.flush()); // final line without trailing newline
    } catch (err) {
      try { await reader.cancel(); } catch { /* already closed */ }
      // Partial text then failure: fail so the fallback answers fully.
      throw err instanceof ProviderError || err.isSetup ? err
        : new ProviderError(0, `network: ${err.message}`);
    } finally {
      clearTimeout(progressTimer);
    }
    if (!text.trim()) throw new ProviderError(0, "empty response");
    return { text, ...splitUsage(usage, promptChars(messages), text.length) };
  }
  throw new ProviderError(0, "server: request variants exhausted");
}

async function attemptChatNonStream(cfg, model, messages, search,
    { maxTokens = 0, timeoutMs = NONSTREAM_CAP_MS } = {}) {
  const body = { model: model.model_id, messages, stream: false };
  if (maxTokens) body.max_tokens = maxTokens;
  if (search) body.web_search_options = {};
  let res;
  try {
    res = await providerFetch(cfg, model, "/chat/completions", body, timeoutMs);
  } catch (err) {
    if (err.isSetup) throw err;
    const timedOut = err.name === "TimeoutError" || err.name === "AbortError";
    throw new ProviderError(0, timedOut ? "timeout: no progress" : `network: ${err.message}`);
  }
  if (!res.ok) {
    const message = await readErrorBody(res);
    if (search && message.toLowerCase().includes("web_search")) {
      await dbRun(cfg.db, "UPDATE chat_models SET cap_search=0 WHERE id=?", model.id);
      return attemptChatNonStream(cfg, model, messages, false,
        { maxTokens, timeoutMs });
    }
    throw new ProviderError(res.status, message, parseRetryAfter(res));
  }
  const data = await res.json().catch(() => ({}));
  const text = streamDeltaText({ choices: data.choices });
  if (!text.trim()) throw new ProviderError(0, "empty response");
  return { text, ...splitUsage(data.usage, promptChars(messages), text.length) };
}

async function markModelFailure(cfg, model, err) {
  if (!(err instanceof ProviderError)) {
    // Generic/setup errors are not the model's fault: record, no cooldown.
    await dbRun(cfg.db,
      "UPDATE chat_models SET last_error=? WHERE id=?",
      truncateText(`setup: ${err.message}`, 200), model.id).catch(() => {});
    return err.isSetup ? "setup" : "server";
  }
  const { kind, cooldownSec } = classifyError(
    err.status || 0, err.message, err.retryAfter || 0);
  await dbRun(cfg.db,
    "UPDATE chat_models SET cooldown_until=?, last_error=? WHERE id=?",
    nowSec() + cooldownSec,
    truncateText(`${kind}: ${err.message}`, 200), model.id);
  return kind;
}

async function markModelSuccess(cfg, model, latencyMs) {
  const prev = Number(model.avg_latency_ms) || 0;
  const avg = prev ? Math.round(prev * 0.7 + latencyMs * 0.3) : Math.round(latencyMs);
  await dbRun(cfg.db,
    "UPDATE chat_models SET cooldown_until=0, last_error=NULL, avg_latency_ms=? WHERE id=?",
    avg, model.id);
}

// --------------------------------------------------------------------- media

async function downloadTelegramFile(cfg, fileId) {
  const file = await tg(cfg, "getFile", { file_id: fileId });
  if (Number(file.file_size) > MAX_MEDIA_BYTES) {
    throw new Error("فایل بزرگ‌تر از ۲۰ مگابایت است.");
  }
  const res = await fetch(
    `https://api.telegram.org/file/bot${cfg.token}/${file.file_path}`,
    { signal: AbortSignal.timeout(60000) });
  if (!res.ok || !res.body) throw new Error("دانلود فایل از تلگرام ناموفق بود.");
  if (Number(res.headers.get("content-length")) > MAX_MEDIA_BYTES) {
    throw new Error("فایل بزرگ‌تر از ۲۰ مگابایت است.");
  }
  // Stream with a hard cap: abort as soon as the limit is exceeded
  // instead of buffering an unbounded body first.
  const reader = res.body.getReader();
  const parts = [];
  let total = 0;
  for (;;) {
    const { done, value } = await reader.read();
    if (done) break;
    total += value.byteLength;
    if (total > MAX_MEDIA_BYTES) {
      try { await reader.cancel(); } catch { /* capped */ }
      throw new Error("فایل بزرگ‌تر از ۲۰ مگابایت است.");
    }
    parts.push(value);
  }
  const bytes = new Uint8Array(total);
  let off = 0;
  for (const part of parts) { bytes.set(part, off); off += part.byteLength; }
  return { bytes, path: file.file_path };
}

/** Build the OpenAI content part for a media attachment. */
async function buildMediaPart(cfg, media) {
  const { bytes } = await downloadTelegramFile(cfg, media.fileId);
  const mime = media.mime || "application/octet-stream";
  if (media.kind === "image") {
    return { type: "image_url",
      image_url: { url: `data:${mime};base64,${bytesToB64(bytes)}` } };
  }
  if (media.kind === "voice") {
    return { type: "input_audio",
      input_audio: { data: bytesToB64(bytes), format: voiceFormat(mime, media.name) } };
  }
  // file
  const name = media.name || "file";
  if (isTextLike(name, mime)) {
    const text = new TextDecoder().decode(bytes).slice(0, 60000);
    return { type: "text", text: `محتوای فایل «${name}»:\n\n${text}` };
  }
  if (mime === "application/pdf" || name.toLowerCase().endsWith(".pdf")) {
    const text = await extractPdfText(bytes);
    if (text) return { type: "text", text: `متن استخراج‌شده از PDF «${name}»:\n\n${text}` };
  }
  return { type: "file",
    file: { filename: name, file_data: `data:${mime};base64,${bytesToB64(bytes)}` } };
}

const MEDIA_FA = { image: "عکس", file: "فایل", voice: "پیام صوتی" };
const MEDIA_DEFAULT_PROMPT = {
  image: "این عکس را توضیح بده.",
  file: "این فایل را بررسی و خلاصه کن.",
  voice: "به این پیام صوتی پاسخ بده.",
};

// ------------------------------------------------------------------- summary

async function maybeSummarize(cfg, conv, candidate) {
  const stats = await dbFirst(cfg.db,
    `SELECT COUNT(*) AS c, COALESCE(SUM(LENGTH(content)),0) AS chars
     FROM chat_messages WHERE conversation_id=? AND id>?`,
    conv.id, conv.summary_upto_id || 0);
  if (!needsSummary(Number(stats.c), Number(stats.chars))) return conv;
  // Oldest first, excluding the 20 most recent messages. Taking the
  // newest 200 (the old query) silently skipped the oldest messages
  // beyond the limit while summary_upto_id jumped past them.
  const boundary = await dbFirst(cfg.db,
    `SELECT id FROM chat_messages WHERE conversation_id=? AND id>?
     ORDER BY id DESC LIMIT 1 OFFSET 20`, conv.id, conv.summary_upto_id || 0);
  if (!boundary) return conv;
  const rows = await dbAll(cfg.db,
    `SELECT id, role, content FROM chat_messages
     WHERE conversation_id=? AND id>? AND id<=?
     ORDER BY id ASC LIMIT 200`,
    conv.id, conv.summary_upto_id || 0, boundary.id);
  const older = selectSummaryBatch(rows);
  if (!older.length) return conv;
  const transcript = older
    .map((m) => `${m.role === "user" ? "کاربر" : "دستیار"}: ${truncateText(m.content, 2000)}`)
    .join("\n");
  try {
    const { text } = await attemptChatNonStream(cfg, candidate, [
      { role: "system", content: "تو خلاصه‌ساز گفت‌وگو هستی." },
      { role: "user", content:
        `خلاصه قبلی:\n${conv.summary || "(ندارد)"}\n\nبخش تازه گفت‌وگو:\n${transcript}\n\n` +
        "یک خلاصه یکپارچه و کوتاه فارسی از کل گفت‌وگو بنویس که موضوع‌ها، تصمیم‌ها و نکته‌های مهم را نگه دارد." },
    ], false);
    const upto = older[older.length - 1].id;
    await dbRun(cfg.db,
      "UPDATE chat_conversations SET summary=?, summary_upto_id=? WHERE id=?",
      text.slice(0, 8000), upto, conv.id);
    return { ...conv, summary: text.slice(0, 8000), summary_upto_id: upto };
  } catch {
    return conv; // summary failure: context builder caps to last 30
  }
}

async function buildContext(cfg, conv, mediaPart, promptText, excludeMsgId = null) {
  const excludes = (Array.isArray(excludeMsgId) ? excludeMsgId : [excludeMsgId])
    .filter((id) => Number(id) > 0).map(Number);
  const rows = await dbAll(cfg.db,
    `SELECT role, content FROM chat_messages
     WHERE conversation_id=? AND id>?
       AND id NOT IN (${excludes.length ? excludes.map(() => "?").join(",") : "-1"})
     ORDER BY id DESC LIMIT 30`,
    conv.id, conv.summary_upto_id || 0, ...excludes);
  rows.reverse();
  let chars = 0;
  const history = [];
  for (let i = rows.length - 1; i >= 0; i--) {
    chars += rows[i].content.length;
    if (chars > 30000 && history.length) break;
    history.unshift({ role: rows[i].role, content: rows[i].content });
  }
  // The current prompt is appended explicitly (its saved row is excluded
  // above), so media always attaches to this turn — including on retry,
  // where the saved row may no longer be the last history entry.
  history.push({
    role: "user",
    content: mediaPart
      ? [{ type: "text", text: promptText }, mediaPart]
      : promptText,
  });
  const messages = [{ role: "system", content: SYSTEM_PROMPT }];
  // Own profile only (conversation owner), only while learning is enabled.
  try {
    const items = await dbAll(cfg.db,
      `SELECT i.category, i.item FROM chat_profile_items i
       JOIN chat_users u ON u.telegram_id=i.user_id
       WHERE i.user_id=? AND u.learning_enabled=1
       ORDER BY i.category, i.id LIMIT 12`, conv.user_id);
    const profileText = profileSystemText(items);
    if (profileText) messages.push({ role: "system", content: profileText });
  } catch { /* profile is best-effort context */ }
  if (conv.summary) {
    messages.push({ role: "system", content: `خلاصه بخش‌های قبلی گفت‌وگو:
${conv.summary}` });
  }
  return [...messages, ...history];
}

// ------------------------------------------------- profile learning

const LEARN_SYSTEM =
  "تو تحلیل‌گر پروفایل کاربر هستی. از پیام‌های کاربر فقط ترجیح‌های پایدار " +
  "و سبک ارتباطی او را استخراج کن؛ هرگز اطلاعات حساس (رمز، کلید، اطلاعات " +
  "مالی/پزشکی، نشانی دقیق، شماره‌ها) را نیاور. خروجی فقط یک آرایه JSON " +
  "باشد، بدون هیچ متن دیگری: حداکثر ۱۲ عضو با قالب " +
  '{"category":"...","item":"..."} که category فقط یکی از ' +
  `${PROFILE_CATEGORIES.join(", ")} است و item حداکثر ۱۲۰ نویسه فارسی است. ` +
  "اگر ترجیح پایداری نیست، آرایه خالی [] بده.";

/**
 * One non-stream learning call. manual=true falls back to the latest 16
 * user text messages when nothing is new. Returns {ok, count, reason}.
 * Best-effort: failures keep the old profile and set msgs_since=4 so the
 * next attempt is not immediate.
 */
async function learnProfile(cfg, user, model, { manual = false } = {}) {
  const userId = user.telegram_id;
  const state = await dbFirst(cfg.db,
    "SELECT * FROM chat_profile_state WHERE user_id=?", userId);
  const lastMsgId = Number(state?.last_msg_id) || 0;
  let rows = await dbAll(cfg.db,
    `SELECT id, content FROM chat_messages
     WHERE user_id=? AND role='user' AND id>?
       AND (media_kind='' OR media_kind IS NULL) AND content<>''
     ORDER BY id DESC LIMIT 16`, userId, lastMsgId);
  if (!rows.length && manual) {
    rows = await dbAll(cfg.db,
      `SELECT id, content FROM chat_messages
       WHERE user_id=? AND role='user'
         AND (media_kind='' OR media_kind IS NULL) AND content<>''
       ORDER BY id DESC LIMIT 16`, userId);
  }
  if (!rows.length) return { ok: false, count: 0, reason: "no_messages" };
  rows.reverse();
  const maxMsgId = Math.max(...rows.map((r) => Number(r.id)));
  if (!model) return { ok: false, count: 0, reason: "no_model" };
  const existing = await dbAll(cfg.db,
    "SELECT category, item FROM chat_profile_items WHERE user_id=? LIMIT 12",
    userId).catch(() => []);
  const transcript = rows
    .map((r, i) => `${i + 1}. ${truncateText(r.content, 500)}`).join("\n");
  let result;
  try {
    result = await attemptChatNonStream(cfg, model, [
      { role: "system", content: LEARN_SYSTEM },
      { role: "user", content:
        `پروفایل فعلی:\n${existing.length
          ? existing.map((i) => `- [${i.category}] ${i.item}`).join("\n")
          : "(خالی)"}\n\nپیام‌های تازه کاربر:\n${transcript}\n\n` +
        "پروفایل به‌روزشده را فقط به صورت آرایه JSON بده." },
    ], false, { maxTokens: 600, timeoutMs: PROGRESS_DEADLINE_MS });
  } catch {
    await dbRun(cfg.db,
      `INSERT INTO chat_profile_state(user_id,msgs_since,last_learned_at,last_msg_id)
       VALUES(?,4,0,?)
       ON CONFLICT(user_id) DO UPDATE SET msgs_since=4`,
      userId, lastMsgId).catch(() => {});
    return { ok: false, count: 0, reason: "model_failed" };
  }
  // Learning tokens count toward usage, but not as a user message.
  await recordUsage(cfg, userId, model.display_name,
    result.tokensIn, result.tokensOut, result.est,
    { countMessage: false }).catch(() => {});
  const items = parseProfileItems(result.text);
  if (!items.length) {
    await dbRun(cfg.db,
      `INSERT INTO chat_profile_state(user_id,msgs_since,last_learned_at,last_msg_id)
       VALUES(?,4,0,?)
       ON CONFLICT(user_id) DO UPDATE SET msgs_since=4`,
      userId, lastMsgId).catch(() => {});
    return { ok: false, count: 0, reason: "empty" };
  }
  const now = nowSec();
  await dbBatch(cfg, [
    ["DELETE FROM chat_profile_items WHERE user_id=?", userId],
    ...items.map((i) => [
      `INSERT OR IGNORE INTO chat_profile_items
         (user_id,category,item,created_at,updated_at) VALUES(?,?,?,?,?)`,
      userId, i.category, i.item, now, now]),
    [`INSERT INTO chat_profile_state(user_id,msgs_since,last_learned_at,last_msg_id)
      VALUES(?,0,?,?)
      ON CONFLICT(user_id) DO UPDATE SET msgs_since=0,
        last_learned_at=excluded.last_learned_at,
        last_msg_id=excluded.last_msg_id`, userId, now, maxMsgId],
  ]);
  return { ok: true, count: items.length, reason: "" };
}

/** After a successful chat: count toward learning, learn inline at 8. */
async function maybeLearn(cfg, user, answeringModel) {
  try {
    const fresh = await dbFirst(cfg.db,
      "SELECT learning_enabled FROM chat_users WHERE telegram_id=?",
      user.telegram_id);
    if (Number(fresh?.learning_enabled ?? 1) !== 1) return;
    await dbRun(cfg.db,
      `INSERT OR IGNORE INTO chat_profile_state(user_id,msgs_since) VALUES(?,0)`,
      user.telegram_id);
    const state = await dbFirst(cfg.db,
      `UPDATE chat_profile_state SET msgs_since=msgs_since+1
       WHERE user_id=? RETURNING msgs_since, last_msg_id`, user.telegram_id);
    if (!state || Number(state.msgs_since) < LEARN_EVERY) return;
    // No new user text since the last learn: reset instead of relearning.
    const freshMsgs = await dbFirst(cfg.db,
      `SELECT COUNT(*) AS c FROM chat_messages
       WHERE user_id=? AND role='user' AND id>?
         AND (media_kind='' OR media_kind IS NULL) AND content<>''`,
      user.telegram_id, Number(state.last_msg_id) || 0);
    if (!Number(freshMsgs?.c)) {
      await dbRun(cfg.db,
        "UPDATE chat_profile_state SET msgs_since=0 WHERE user_id=?",
        user.telegram_id);
      return;
    }
    await learnProfile(cfg, user, answeringModel);
  } catch { /* learning is best-effort, never breaks the chat */ }
}

// --------------------------------------------------------------- chat job

async function saveRequest(cfg, userId, convId, payload, status) {
  const res = await dbRun(cfg.db,
    `INSERT INTO chat_requests(user_id,conversation_id,payload,status,created_at,updated_at)
     VALUES(?,?,?,?,?,?)`,
    userId, convId, JSON.stringify(payload), status, nowSec(), nowSec());
  return Number(res.meta.last_row_id);
}

/** Create the request row, or update the existing one in place. */
async function ensureRequest(cfg, userId, convId, payload, status) {
  if (payload.request_id) {
    await dbRun(cfg.db,
      "UPDATE chat_requests SET status=?, payload=?, conversation_id=?, updated_at=? WHERE id=?",
      status, JSON.stringify(payload), convId, nowSec(), payload.request_id);
    return payload.request_id;
  }
  const id = await saveRequest(cfg, userId, convId, payload, status);
  payload.request_id = id;
  return id;
}

async function notifyOwner(cfg, text) {
  if (!cfg.ownerId) return;
  try { await tgSend(cfg, cfg.ownerId, text); } catch { /* owner unreachable */ }
}

async function sendAnswer(cfg, chatId, text, footer, requestId = null) {
  const full = `${text}

—
${footer}`;
  const keyboard = requestId
    ? answerKeyboard(requestId, text)
    : kb([
        [btn("🆕 گفت‌وگوی جدید", CB.newConv), btn("💬 گفت‌وگوهای من", CB.convList(0))],
        homeRow(),
      ]);
  const rich = markdownToRich(full);
  // Length is judged on the final Rich HTML, not the markdown source.
  if (rich.length <= RICH_MAX_LEN) {
    try {
      const sent = await tgSendRich(cfg, chatId, rich, keyboard);
      return sent?.message_id || null;
    } catch { /* classic fallback */ }
  }
  const chunks = classicAnswerChunks(full);
  let lastId = null;
  for (let i = 0; i < chunks.length; i++) {
    const payload = {
      chat_id: chatId, text: chunks[i], parse_mode: "HTML",
      disable_web_page_preview: true,
    };
    if (i === chunks.length - 1) payload.reply_markup = keyboard;
    const sent = await tg(cfg, "sendMessage", payload);
    lastId = sent?.message_id || lastId;
  }
  return lastId;
}

export const CONTINUE_INSTRUCTION =
  "ادامه پاسخ قبلی را بنویس؛ از همان‌جا ادامه بده و تکرار نکن.";

/**
 * Process one chat job. Payload shape is shared with the Python primary:
 * {kind:'chat', text, media_kind, file_id, file_name, mime,
 *  forced_model_id, saved_user_msg_id, conversation_id,
 *  action:'chat'|'regen'|'continue', answer_msg_id}
 * answer_msg_id is the assistant chat_messages row id.
 */
async function processChatInner(cfg, user, chatId, payload) {
  const db = cfg.db;
  let conv = null;
  if (payload.conversation_id) {
    conv = await dbFirst(cfg.db,
      "SELECT * FROM chat_conversations WHERE id=? AND user_id=?",
      payload.conversation_id, user.telegram_id);
  }
  if (!conv) conv = await activeConversation(cfg, user);
  payload.conversation_id = conv.id;
  const action = ["regen", "continue"].includes(payload.action)
    ? payload.action : "chat";
  let answerRow = null;
  if (action !== "chat") {
    answerRow = payload.answer_msg_id ? await dbFirst(cfg.db,
      `SELECT * FROM chat_messages WHERE id=? AND user_id=?
         AND conversation_id=? AND role='assistant'`,
      payload.answer_msg_id, user.telegram_id, conv.id) : null;
    if (!answerRow) {
      const requestId = await ensureRequest(
        cfg, user.telegram_id, conv.id, payload, "failed");
      await tgSend(cfg, chatId,
        "این پاسخ دیگر پیدا نشد؛ شاید گفت‌وگو حذف شده باشد.",
        kb([[btn("🔁 تلاش دوباره", CB.retry(requestId))]]));
      return;
    }
  }
  // Daily caps gate every generation (chat/retry/regen/continue/other
  // model) before any model call, including summarization.
  const block = await checkCaps(cfg, user.telegram_id);
  if (block) {
    const requestId = await ensureRequest(
      cfg, user.telegram_id, conv.id, payload, "failed");
    await tgSend(cfg, chatId, capBlockText(block),
      kb([[btn("🔁 تلاش دوباره", CB.retry(requestId))], homeRow()]));
    return;
  }
  const mediaKind = action === "continue" ? null : payload.media_kind
    ? { photo: "image", document: "file", voice: "voice", audio: "voice" }[payload.media_kind]
    : null;
  const promptText = action === "continue" ? CONTINUE_INSTRUCTION
    : (payload.text || "").trim() || MEDIA_DEFAULT_PROMPT[mediaKind] || "";
  const models = await listModels(cfg);
  // Extractable documents (text/PDF) are routed as text: their content is
  // extracted locally, so no file-capable model is required.
  const extractable = mediaKind === "file" &&
    isExtractableDocument(payload.file_name || "", payload.mime || "");
  const cap = extractable ? "text" : mediaKind || "text";
  const now = nowSec();
  const { ordered, ready, earliestCooldown } =
    orderCandidates(models, user, { cap, nowSec: now });

  // Unsupported-media prompt, judged from READY candidates: only offer a
  // switch when a capable model is actually ready to take it. If every
  // capable model is in cooldown, fall through to the wait message.
  if (action === "chat" && mediaKind && cap !== "text" &&
      !payload.forced_model_id && ready.length) {
    const firstReady = orderCandidates(models, user, { cap: "text", nowSec: now })
      .ready[0];
    if (firstReady && Number(firstReady[CAP_COLUMN[cap]]) !== 1) {
      const requestId = await ensureRequest(
        cfg, user.telegram_id, conv.id, payload, "awaiting_media_choice");
      await tgSend(cfg, chatId,
        `مدل فعلی «${mdSafe(firstReady.display_name)}» ${MEDIA_FA[cap]} را پشتیبانی نمی‌کند.`,
        kb([[btn("🔄 تغییر مدل و ارسال", CB.mediaSwitch(requestId)),
             btn("✖️ لغو و نوشتن متن", CB.mediaCancel(requestId))]]));
      return;
    }
  }

  let candidates = ready;
  if (payload.forced_model_id) {
    const forced = ordered.find((m) => Number(m.id) === Number(payload.forced_model_id));
    // A forced model in cooldown is skipped, not attempted.
    candidates = forced && Number(forced.cooldown_until || 0) <= now
      ? [forced, ...ready.filter((m) => Number(m.id) !== Number(forced.id))]
      : ready;
  }

  if (!ordered.length) {
    const requestId = await ensureRequest(
      cfg, user.telegram_id, conv.id, payload, "failed");
    await tgSend(cfg, chatId,
      mediaKind && cap !== "text"
        ? `هیچ مدل فعالی ${MEDIA_FA[cap]} را پشتیبانی نمی‌کند.`
        : "هنوز مدل فعالی اضافه نشده است. مالک باید از بخش «مدل‌ها» یک ارائه‌دهنده و مدل اضافه کند.",
      kb([[btn("🔁 تلاش دوباره", CB.retry(requestId))]]));
    if (Number(user.is_owner) !== 1) {
      await notifyOwner(cfg, "⚠️ کاربر پیام فرستاد ولی مدل فعالی برای پاسخ وجود ندارد.");
    }
    return;
  }
  if (!candidates.length) {
    const requestId = await ensureRequest(
      cfg, user.telegram_id, conv.id, payload, "failed");
    await tgSend(cfg, chatId,
      `همه مدل‌ها موقتاً در استراحت‌اند. زودترین زمان بازگشت: ${jalaliDate(earliestCooldown)}`,
      kb([[btn("🔁 تلاش دوباره", CB.retry(requestId))]]));
    return;
  }

  // Media download/build once, before attempts.
  let mediaPart = null;
  if (mediaKind) {
    try {
      mediaPart = await buildMediaPart(cfg, {
        kind: mediaKind, fileId: payload.file_id,
        name: payload.file_name || "", mime: payload.mime || "",
      });
    } catch (err) {
      const requestId = await ensureRequest(
        cfg, user.telegram_id, conv.id, payload, "failed");
      await tgSend(cfg, chatId, `❌ ${mdSafe(err.message)}`,
        kb([[btn("🔁 تلاش دوباره", CB.retry(requestId))]]));
      return;
    }
  }

  // Save the user message (once; retry reuses it). Regen/continue never
  // create a new user row.
  if (action === "chat" && !payload.saved_user_msg_id) {
    const res = await dbRun(db,
      `INSERT INTO chat_messages(conversation_id,user_id,role,content,media_kind,
         media_file_id,media_name,created_at) VALUES(?,?,'user',?,?,?,?,?)`,
      conv.id, user.telegram_id, promptText,
      payload.media_kind || "", payload.file_id || "",
      payload.file_name || "", nowSec());
    payload.saved_user_msg_id = Number(res.meta.last_row_id);
    if (!conv.title || conv.title === "گفت‌وگوی جدید") {
      await dbRun(db, "UPDATE chat_conversations SET title=? WHERE id=?",
        truncateText(promptText, 40) || "گفت‌وگو", conv.id);
    }
  }
  await dbRun(db, "UPDATE chat_conversations SET updated_at=? WHERE id=?",
    nowSec(), conv.id);
  // Request persisted (with saved_user_msg_id) before any attempt.
  await ensureRequest(cfg, user.telegram_id, conv.id, payload, "processing");

  // Regen/continue keep the exact context (no summarization pass that
  // could fold the target answer into the summary).
  if (action === "chat") conv = await maybeSummarize(cfg, conv, candidates[0]);
  const excludes = action === "regen"
    ? [payload.saved_user_msg_id, payload.answer_msg_id]
    : action === "continue" ? [] : [payload.saved_user_msg_id];
  const messages = await buildContext(cfg, conv, mediaPart, promptText, excludes);
  if (action === "continue" &&
      !messages.some((m) => m.role === "assistant" && m.content === answerRow.content)) {
    // Previous answer was summarized/truncated out of history: re-add it
    // right before the continue instruction.
    messages.splice(messages.length - 1, 0,
      { role: "assistant", content: answerRow.content });
  }

  // Status message with estimated progress.
  const jobStart = Date.now();
  let currentModel = candidates[0];
  let statusId = null;
  let edits = 0;
  const statusText = () => {
    const pct = estimatePct(Date.now() - jobStart, currentModel.avg_latency_ms);
    return `🤖 ${currentModel.display_name} در حال پاسخ…\n${progressBar(pct)} ${faNum(pct)}٪`;
  };
  try {
    const sent = await tg(cfg, "sendMessage", { chat_id: chatId, text: statusText() });
    statusId = sent.message_id;
  } catch { /* status is best-effort */ }
  const timer = setInterval(async () => {
    if (!statusId || edits >= MAX_STATUS_EDITS) return;
    edits++;
    try {
      await tg(cfg, "editMessageText",
        { chat_id: chatId, message_id: statusId, text: statusText() });
    } catch { /* ignore */ }
  }, 5000);
  const stopStatus = async () => {
    clearInterval(timer);
    if (statusId) {
      try {
        await tg(cfg, "deleteMessage", { chat_id: chatId, message_id: statusId });
      } catch { /* ignore */ }
      statusId = null;
    }
  };

  const failures = [];
  const attempts = candidates.slice(0, MAX_ATTEMPTS);
  for (let i = 0; i < attempts.length; i++) {
    const model = attempts[i];
    currentModel = model;
    const started = Date.now();
    let result;
    try {
      // Generation only in this try: a delivery/DB failure afterwards
      // must not mark the model failed or trigger regeneration.
      result = await attemptChat(cfg, model, messages, { useSearch: true });
    } catch (err) {
      const kind = await markModelFailure(cfg, model, err);
      failures.push(`${model.display_name}: ${errorReasonFa(kind)}`);
      const next = attempts[i + 1];
      if (next) {
        currentModel = next;
        try {
          await tgSend(cfg, chatId,
            `⚠️ مدل «${mdSafe(model.display_name)}» کار نکرد (${errorReasonFa(kind)}). ادامه چت به مدل «${mdSafe(next.display_name)}» منتقل شد.`);
        } catch { /* ignore */ }
      }
      continue;
    }
    const latency = Date.now() - started;
    await stopStatus();
    try {
      await markModelSuccess(cfg, model, latency);
      if (action === "regen") {
        await dbRun(db,
          `UPDATE chat_messages SET content=?, model_name=?, tokens=?,
             tokens_in=?, tokens_out=?, tokens_est=? WHERE id=?`,
          result.text, model.display_name, result.tokens,
          result.tokensIn, result.tokensOut, result.est, answerRow.id);
      } else if (action === "continue") {
        const joined = answerRow.content.endsWith("\n") ||
            result.text.startsWith("\n")
          ? answerRow.content + result.text
          : `${answerRow.content}\n\n${result.text}`;
        await dbRun(db,
          `UPDATE chat_messages SET content=?, model_name=?,
             tokens=tokens+?, tokens_in=tokens_in+?, tokens_out=tokens_out+?,
             tokens_est=MAX(tokens_est,?) WHERE id=?`,
          joined, model.display_name, result.tokens,
          result.tokensIn, result.tokensOut, result.est, answerRow.id);
      } else {
        const inserted = await dbRun(db,
          `INSERT INTO chat_messages(conversation_id,user_id,role,content,
             model_name,tokens,tokens_in,tokens_out,tokens_est,created_at)
           VALUES(?,?,'assistant',?,?,?,?,?,?,?)`,
          conv.id, user.telegram_id, result.text, model.display_name,
          result.tokens, result.tokensIn, result.tokensOut, result.est,
          nowSec());
        payload.answer_msg_id = Number(inserted.meta.last_row_id);
      }
      await dbRun(db, "UPDATE chat_conversations SET updated_at=? WHERE id=?",
        nowSec(), conv.id);
      const footer = `🤖 ${mdSafe(model.display_name)} · ⏱️ ${faNum((latency / 1000).toFixed(1))} ثانیه` +
        (result.tokens
          ? ` · 🎟️ ${faNum(result.tokens)} توکن${result.est ? " (تخمینی)" : ""}` : "");
      // Continue delivers only the continuation; the stored row is joined.
      await sendAnswer(cfg, chatId, result.text, footer, payload.request_id);
      // Counted only on success (delivered), never for a failed attempt.
      await recordUsage(cfg, user.telegram_id, model.display_name,
        result.tokensIn, result.tokensOut, result.est).catch(() => {});
      await ensureRequest(cfg, user.telegram_id, conv.id, payload, "done");
      if (action === "chat") await maybeLearn(cfg, user, model);
    } catch (err) {
      // Answer generated but delivery/persistence failed: request failed
      // with retry; the model is not blamed and no fallback regenerates.
      const requestId = await ensureRequest(
        cfg, user.telegram_id, conv.id, payload, "failed").catch(() => payload.request_id);
      await tgSend(cfg, chatId,
        "⚠️ پاسخ ساخته شد ولی ارسالش ناموفق بود. می‌توانی دوباره تلاش کنی.",
        kb([[btn("🔁 تلاش دوباره", CB.retry(requestId))]])).catch(() => {});
    }
    return;
  }

  await stopStatus();
  const requestId = await ensureRequest(
    cfg, user.telegram_id, conv.id, payload, "failed");
  await tgSend(cfg, chatId,
    "❌ همه مدل‌ها ناموفق بودند. پیامت ذخیره شده؛ می‌توانی دوباره تلاش کنی." +
    (failures.length
      ? `\n\n${failures.map((f) => `- ${mdSafe(f)}`).join("\n")}` : ""),
    kb([[btn("🔁 تلاش دوباره", CB.retry(requestId))]]));
  if (Number(user.is_owner) !== 1) {
    await notifyOwner(cfg,
      `⚠️ همه مدل‌ها برای یک کاربر ناموفق بودند:\n${failures.map((f) => `- ${mdSafe(f)}`).join("\n")}`);
  }
}


// ---------------------------------------------------------- image generation

async function processImageGenInner(cfg, user, chatId, prompt, requestId = null) {
  const conv = await activeConversation(cfg, user);
  const payload = { kind: "image_gen", prompt, request_id: requestId || undefined };
  const block = await checkCaps(cfg, user.telegram_id);
  if (block) {
    const reqId = await ensureRequest(cfg, user.telegram_id, conv.id, payload, "failed");
    await tgSend(cfg, chatId, capBlockText(block),
      kb([[btn("🔁 تلاش دوباره", CB.retry(reqId))], homeRow()]));
    return;
  }
  const models = await listModels(cfg);
  const { ready, ordered, earliestCooldown } = orderCandidates(models, user,
    { cap: "image_gen", nowSec: nowSec() });
  if (!ordered.length) {
    const reqId = await ensureRequest(cfg, user.telegram_id, conv.id, payload, "failed");
    await tgSend(cfg, chatId,
      "هیچ مدل فعالی ساخت عکس را پشتیبانی نمی‌کند. مالک باید قابلیت «ساخت عکس» یک مدل را فعال کند.",
      kb([[btn("🔁 تلاش دوباره", CB.retry(reqId))]]));
    return;
  }
  if (!ready.length) {
    const reqId = await ensureRequest(cfg, user.telegram_id, conv.id, payload, "failed");
    await tgSend(cfg, chatId,
      `همه مدل‌های ساخت عکس موقتاً در استراحت‌اند. زودترین زمان بازگشت: ${jalaliDate(earliestCooldown)}`,
      kb([[btn("🔁 تلاش دوباره", CB.retry(reqId))]]));
    return;
  }
  // Persisted before attempts.
  await ensureRequest(cfg, user.telegram_id, conv.id, payload, "processing");
  const failures = [];
  const attempts = ready.slice(0, MAX_ATTEMPTS);
  for (let i = 0; i < attempts.length; i++) {
    const model = attempts[i];
    let item;
    try {
      // Generation only: delivery failure below is not a model failure.
      await tg(cfg, "sendChatAction", { chat_id: chatId, action: "upload_photo" })
        .catch(() => {});
      const res = await providerFetch(cfg, model, "/images/generations",
        { model: model.model_id, prompt, n: 1 }, IMAGE_GEN_TIMEOUT_MS);
      if (!res.ok) {
        throw new ProviderError(res.status, await readErrorBody(res), parseRetryAfter(res));
      }
      const data = await res.json();
      item = data.data?.[0] || {};
      if (!item.b64_json && !item.url) {
        throw new ProviderError(0, "empty image response");
      }
    } catch (err) {
      const kind = await markModelFailure(cfg, model, err);
      failures.push(`${model.display_name}: ${errorReasonFa(kind)}`);
      const next = attempts[i + 1];
      if (next) {
        await tgSend(cfg, chatId,
          `⚠️ مدل «${mdSafe(model.display_name)}» برای ساخت عکس کار نکرد. ادامه با مدل «${mdSafe(next.display_name)}».`)
          .catch(() => {});
      }
      continue;
    }
    try {
      if (item.b64_json) {
        const bytes = b64ToBytes(item.b64_json);
        const form = new FormData();
        form.append("chat_id", String(chatId));
        form.append("photo", new Blob([bytes], { type: "image/png" }), "image.png");
        form.append("caption", `🎨 ${model.display_name}`);
        const up = await fetch(`${TELEGRAM_API}${cfg.token}/sendPhoto`,
          { method: "POST", body: form, signal: AbortSignal.timeout(TG_TIMEOUT_MS) });
        const upData = await up.json().catch(() => ({}));
        if (!upData.ok) throw new Error(upData.description || "sendPhoto failed");
      } else {
        await tg(cfg, "sendPhoto",
          { chat_id: chatId, photo: item.url, caption: `🎨 ${model.display_name}` });
      }
      await dbRun(cfg.db,
        "UPDATE chat_models SET cooldown_until=0, last_error=NULL WHERE id=?",
        model.id).catch(() => {});
      // Image generation counts as a message with zero tokens.
      await recordUsage(cfg, user.telegram_id, model.display_name, 0, 0, 0)
        .catch(() => {});
      await ensureRequest(cfg, user.telegram_id, conv.id, payload, "done");
    } catch {
      const reqId = await ensureRequest(
        cfg, user.telegram_id, conv.id, payload, "failed").catch(() => payload.request_id);
      await tgSend(cfg, chatId,
        "⚠️ عکس ساخته شد ولی ارسالش ناموفق بود. می‌توانی دوباره تلاش کنی.",
        kb([[btn("🔁 تلاش دوباره", CB.retry(reqId))]])).catch(() => {});
    }
    return;
  }
  const reqId = await ensureRequest(cfg, user.telegram_id, conv.id, payload, "failed");
  await tgSend(cfg, chatId, "❌ ساخت عکس با همه مدل‌ها ناموفق بود." +
    (failures.length
      ? `\n\n${failures.map((f) => `- ${mdSafe(f)}`).join("\n")}` : ""),
    kb([[btn("🔁 تلاش دوباره", CB.retry(reqId))]]));
  if (Number(user.is_owner) !== 1) {
    await notifyOwner(cfg,
      `⚠️ ساخت عکس برای یک کاربر ناموفق بود:\n${failures.map((f) => `- ${mdSafe(f)}`).join("\n")}`);
  }
}

// -------------------------------------------------- per-user serialization
// Best-effort D1 lock row with expiry around chat/image jobs, so two
// concurrent jobs for one user do not interleave history/requests.

export async function acquireUserLock(cfg, userId, ttlSec = 1800) {
  const token = crypto.randomUUID();
  const expires = nowSec() + ttlSec;
  let res = await dbRun(cfg.db,
    "INSERT OR IGNORE INTO chat_user_locks(user_id,token,expires_at) VALUES(?,?,?)",
    userId, token, expires);
  if (Number(res.meta?.changes)) return token;
  res = await dbRun(cfg.db,
    `UPDATE chat_user_locks SET token=?, expires_at=?
     WHERE user_id=? AND expires_at<=?`,
    token, expires, userId, nowSec());
  return Number(res.meta?.changes) ? token : null;
}

export async function releaseUserLock(cfg, userId, token) {
  if (!token) return;
  await dbRun(cfg.db,
    "DELETE FROM chat_user_locks WHERE user_id=? AND token=?", userId, token)
    .catch(() => {});
}

async function withUserLock(cfg, user, chatId, busyPayload, fn) {
  let token = await acquireUserLock(cfg, user.telegram_id).catch(() => "nolock");
  const deadline = Date.now() + 180000;
  while (!token && Date.now() < deadline) {
    await new Promise((r) => setTimeout(r, 3000));
    token = await acquireUserLock(cfg, user.telegram_id).catch(() => null);
  }
  if (!token) {
    const convId = busyPayload.conversation_id || 0;
    const reqId = await ensureRequest(
      cfg, user.telegram_id, convId, busyPayload, "failed").catch(() => null);
    await tgSend(cfg, chatId,
      "⏳ درخواست قبلی‌ات هنوز در حال انجام است؛ کمی بعد دوباره تلاش کن.",
      reqId ? kb([[btn("🔁 تلاش دوباره", CB.retry(reqId))]]) : null).catch(() => {});
    return;
  }
  const renew = token === "nolock" ? null : setInterval(() => {
    dbRun(cfg.db,
      "UPDATE chat_user_locks SET expires_at=? WHERE user_id=? AND token=?",
      nowSec() + 1800, user.telegram_id, token).catch(() => {});
  }, 60000);
  try {
    return await fn();
  } finally {
    if (renew) clearInterval(renew);
    if (token !== "nolock") await releaseUserLock(cfg, user.telegram_id, token);
  }
}

async function processChat(cfg, user, chatId, payload) {
  return withUserLock(cfg, user, chatId, payload,
    () => processChatInner(cfg, user, chatId, payload));
}

async function processImageGen(cfg, user, chatId, prompt, requestId = null) {
  const busy = { kind: "image_gen", prompt, request_id: requestId || undefined };
  return withUserLock(cfg, user, chatId, busy,
    () => processImageGenInner(cfg, user, chatId, prompt, requestId));
}


// ---------------------------------------------------------- capability tests

function tinyWavBase64() {
  const sampleRate = 8000;
  const samples = 800; // 0.1s silence
  const bytes = new Uint8Array(44 + samples * 2);
  const view = new DataView(bytes.buffer);
  const writeStr = (off, s) => { for (let i = 0; i < s.length; i++) bytes[off + i] = s.charCodeAt(i); };
  writeStr(0, "RIFF"); view.setUint32(4, 36 + samples * 2, true);
  writeStr(8, "WAVEfmt "); view.setUint32(16, 16, true);
  view.setUint16(20, 1, true); view.setUint16(22, 1, true);
  view.setUint32(24, sampleRate, true); view.setUint32(28, sampleRate * 2, true);
  view.setUint16(32, 2, true); view.setUint16(34, 16, true);
  writeStr(36, "data"); view.setUint32(40, samples * 2, true);
  return bytesToB64(bytes);
}

const TINY_PNG_B64 =
  "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8Xw8AAwMCAO+ip1sAAAAASUVORK5CYII=";

async function capabilityProbe(cfg, model, content, stream = false) {
  try {
    const messages = [{ role: "user", content }];
    if (stream) {
      await attemptChat(cfg, model, messages, {
        progressDeadlineMs: CAP_TEST_PROGRESS_MS,
        overallCapMs: CAP_TEST_OVERALL_MS,
        maxTokens: CAP_TEST_MAX_TOKENS,
      });
    } else {
      await attemptChatNonStream(cfg, model, messages, false, {
        maxTokens: CAP_TEST_MAX_TOKENS, timeoutMs: CAP_TEST_PROGRESS_MS,
      });
    }
    return { outcome: "yes", error: "" };
  } catch (err) {
    if (err.isSetup) {
      return { outcome: "unknown", error: truncateText(err.message, 120) };
    }
    return { outcome: capabilityOutcome(err.status || 0, err.message),
             error: truncateText(err.message, 80) };
  }
}

async function runCapabilityTestsInner(cfg, chatId, modelId, messageId) {
  const model = await dbFirst(cfg.db,
    `SELECT m.*, p.base_url, p.api_key_enc, p.enabled AS provider_enabled
     FROM chat_models m JOIN chat_providers p ON p.id=m.provider_id WHERE m.id=?`,
    modelId);
  if (!model) return;
  await showScreen(cfg, chatId,
    `# 🧪 تست قابلیت‌های ${mdSafe(model.display_name)}\n\nدر حال تست متن، عکس، فایل و صوت…`,
    kb([cancelRow()]), messageId);
  const probes = [
    ["text", "متن", "فقط بگو: سلام", true],
    ["image", "عکس", [
      { type: "text", text: "این عکس چیست؟ کوتاه بگو." },
      { type: "image_url", image_url: { url: `data:image/png;base64,${TINY_PNG_B64}` } },
    ], true],
    ["file", "فایل", [
      { type: "text", text: "محتوای فایل را کوتاه بگو." },
      { type: "file", file: { filename: "test.txt",
        file_data: `data:text/plain;base64,${btoa("hello test file")}` } },
    ]],
    ["voice", "صوت", [
      { type: "text", text: "به این صوت کوتاه پاسخ بده." },
      { type: "input_audio", input_audio: { data: tinyWavBase64(), format: "wav" } },
    ]],
  ];
  const lines = [];
  const icons = { yes: "✅", no: "❌", unknown: "⚠️" };
  for (const [cap, label, content, stream] of probes) {
    const { outcome, error } = await capabilityProbe(cfg, model, content, stream);
    if (outcome === "yes") { // success also clears any cooldown
      await dbRun(cfg.db,
        `UPDATE chat_models SET ${CAP_COLUMN[cap]}=1, cooldown_until=0,
           last_error=NULL WHERE id=?`, modelId);
    } else if (outcome === "no") {
      await dbRun(cfg.db,
        `UPDATE chat_models SET ${CAP_COLUMN[cap]}=0 WHERE id=?`, modelId);
    } // unknown/transient: keep previous cap value
    lines.push(`${icons[outcome]} ${label}` +
      `${outcome === "unknown" ? " نامشخص/موقت" : ""}` +
      `${error ? ` — ${mdSafe(error)}` : ""}`);
  }
  lines.push("", "⚠️ یعنی خطای موقت (کندی/شلوغی مدل)؛ مقدار قبلی آن قابلیت دست‌نخورده ماند و بعداً دوباره تست کن.",
    "جست‌وجو خودکار تست نمی‌شود؛ دستی فعالش کن. اگر نتیجه‌ای اشتباه بود، از صفحه مدل دستی اصلاحش کن.");
  await showScreen(cfg, chatId,
    `# 🧪 نتیجه تست ${mdSafe(model.display_name)}\n\n${lines.join("\n")}`,
    kb([[btn("🔙 صفحه مدل", CB.model(modelId)), ...homeRow()]]));
}

async function runImageGenTestInner(cfg, chatId, modelId) {
  const model = await dbFirst(cfg.db,
    `SELECT m.*, p.base_url, p.api_key_enc
     FROM chat_models m JOIN chat_providers p ON p.id=m.provider_id WHERE m.id=?`,
    modelId);
  if (!model) return;
  await tgSend(cfg, chatId, `🎨 در حال تست ساخت عکس با «${mdSafe(model.display_name)}»…`);
  try {
    const res = await providerFetch(cfg, model, "/images/generations",
      { model: model.model_id, prompt: "a small red circle on white background", n: 1 },
      IMAGE_GEN_TIMEOUT_MS);
    if (!res.ok) throw new ProviderError(res.status, await readErrorBody(res));
    const data = await res.json();
    if (!data.data?.[0]?.b64_json && !data.data?.[0]?.url) {
      throw new ProviderError(0, "empty image response");
    }
    await dbRun(cfg.db,
      "UPDATE chat_models SET cap_image_gen=1, cooldown_until=0, last_error=NULL WHERE id=?",
      modelId);
    await tgSend(cfg, chatId, `✅ ساخت عکس با «${mdSafe(model.display_name)}» کار می‌کند.`,
      kb([[btn("🔙 صفحه مدل", CB.model(modelId))]]));
  } catch (err) {
    const outcome = err.isSetup ? "unknown"
      : capabilityOutcome(err.status || 0, err.message);
    if (outcome !== "unknown") {
      await dbRun(cfg.db, "UPDATE chat_models SET cap_image_gen=0 WHERE id=?", modelId);
    }
    await tgSend(cfg, chatId,
      `${outcome === "unknown" ? "⚠️ ساخت عکس نامشخص/موقت" : "❌ ساخت عکس ناموفق بود"}: ${mdSafe(truncateText(err.message, 160))}`,
      kb([[btn("🔙 صفحه مدل", CB.model(modelId))]]));
  }
}

// ------------------------------------------------------------ update handling

const capTestsInFlight = new Set();
async function withCapTestGuard(cfg, chatId, modelId, fn) {
  if (capTestsInFlight.has(modelId)) {
    await tgSend(cfg, chatId, "⏳ تست این مدل همین حالا در حال انجام است.").catch(() => {});
    return;
  }
  capTestsInFlight.add(modelId);
  try { return await fn(); } finally { capTestsInFlight.delete(modelId); }
}
async function runCapabilityTests(cfg, chatId, modelId, messageId) {
  return withCapTestGuard(cfg, chatId, modelId,
    () => runCapabilityTestsInner(cfg, chatId, modelId, messageId));
}
async function runImageGenTest(cfg, chatId, modelId) {
  return withCapTestGuard(cfg, chatId, modelId,
    () => runImageGenTestInner(cfg, chatId, modelId));
}

function validBaseUrl(text) {
  try {
    const url = new URL(String(text).trim());
    if (!["http:", "https:"].includes(url.protocol)) return null;
    return String(text).trim().replace(/\/+$/, "");
  } catch {
    return null;
  }
}

async function handlePendingText(cfg, user, chatId, text, messageId) {
  const pending = await getPending(cfg, user.telegram_id);
  if (!pending) return false;
  const { kind, data } = pending;
  const isOwner = Number(user.is_owner) === 1;

  if (kind === "add_provider_name" && isOwner) {
    await setPending(cfg, user.telegram_id, "add_provider_base",
      { name: truncateText(text.trim(), 60) });
    await tgSend(cfg, chatId,
      "آدرس پایه ارائه‌دهنده (base_url) را بفرست؛ مثلاً `https://api.example.com/v1`",
      kb([cancelRow()]));
    return true;
  }
  if (kind === "add_provider_base" && isOwner) {
    const base = validBaseUrl(text);
    if (!base) {
      await tgSend(cfg, chatId, "آدرس معتبر نیست. یک آدرس با http یا https بفرست.",
        kb([cancelRow()]));
      return true;
    }
    await setPending(cfg, user.telegram_id, "add_provider_key",
      { name: data.name, base_url: base });
    await tgSend(cfg, chatId,
      "کلید API را بفرست. پیام حاوی کلید بلافاصله حذف و کلید رمزنگاری‌شده ذخیره می‌شود و هیچ‌جا نمایش داده نمی‌شود.",
      kb([cancelRow()]));
    return true;
  }
  if (kind === "add_provider_key" && isOwner) {
    try {
      await tg(cfg, "deleteMessage", { chat_id: chatId, message_id: messageId });
    } catch { /* deletion best-effort */ }
    const enc = await encryptSecret(cfg.encMaterial, text.trim());
    const res = await dbRun(cfg.db,
      `INSERT INTO chat_providers(name,base_url,api_key_enc,enabled,created_at)
       VALUES(?,?,?,1,?)`, data.name, data.base_url, enc, nowSec());
    await clearPending(cfg, user.telegram_id);
    const provider = await dbFirst(cfg.db,
      "SELECT * FROM chat_providers WHERE id=?", Number(res.meta.last_row_id));
    await tgSend(cfg, chatId, `✅ ارائه‌دهنده «${mdSafe(provider.name)}» اضافه شد.`);
    await startProviderModelsFlow(cfg, chatId, user.telegram_id, provider);
    return true;
  }
  if (kind.startsWith("edit_provider_key:") && isOwner) {
    const providerId = Number(kind.split(":")[1]);
    try {
      await tg(cfg, "deleteMessage", { chat_id: chatId, message_id: messageId });
    } catch { /* ignore */ }
    const enc = await encryptSecret(cfg.encMaterial, text.trim());
    await dbRun(cfg.db, "UPDATE chat_providers SET api_key_enc=? WHERE id=?",
      enc, providerId);
    await clearPending(cfg, user.telegram_id);
    await tgSend(cfg, chatId, "✅ کلید API تعویض شد.");
    await showProvider(cfg, chatId, providerId);
    return true;
  }
  if (kind.startsWith("edit_provider_base:") && isOwner) {
    const providerId = Number(kind.split(":")[1]);
    const base = validBaseUrl(text);
    if (!base) {
      await tgSend(cfg, chatId, "آدرس معتبر نیست. یک آدرس با http یا https بفرست.",
        kb([cancelRow()]));
      return true;
    }
    await dbRun(cfg.db, "UPDATE chat_providers SET base_url=? WHERE id=?",
      base, providerId);
    await clearPending(cfg, user.telegram_id);
    await showProvider(cfg, chatId, providerId);
    return true;
  }
  if (kind.startsWith("add_model_manual:") && isOwner) {
    const providerId = Number(kind.split(":")[1]);
    await addModelRow(cfg, providerId, text.trim());
    await clearPending(cfg, user.telegram_id);
    await tgSend(cfg, chatId, `✅ مدل «${mdSafe(truncateDisplay(text.trim(), 80))}» اضافه شد.`);
    await showProvider(cfg, chatId, providerId);
    return true;
  }
  if (kind.startsWith("edit_model_name:") && isOwner) {
    const modelId = Number(kind.split(":")[1]);
    await dbRun(cfg.db, "UPDATE chat_models SET display_name=? WHERE id=?",
      truncateText(text.trim(), 60), modelId);
    await clearPending(cfg, user.telegram_id);
    await showModel(cfg, chatId, modelId);
    return true;
  }
  if (kind === "add_user" && isOwner) {
    const idText = text.trim();
    if (!/^\d{5,15}$/.test(idText)) {
      await tgSend(cfg, chatId,
        "فقط آیدی عددی تلگرام را بفرست (عدد، بدون @).", kb([cancelRow()]));
      return true;
    }
    await dbRun(cfg.db,
      `INSERT INTO chat_users(telegram_id,is_owner,enabled,mode,created_at,last_seen_at)
       VALUES(?,0,1,'auto',?,?)
       ON CONFLICT(telegram_id) DO UPDATE SET enabled=1`,
      Number(idText), nowSec(), nowSec());
    await clearPending(cfg, user.telegram_id);
    await tgSend(cfg, chatId, `✅ کاربر ${idText} مجاز شد.`);
    await showUsers(cfg, chatId, 0);
    return true;
  }
  if ((kind.startsWith("set_msg_cap:") || kind.startsWith("set_token_cap:")) &&
      isOwner) {
    const targetId = Number(kind.split(":")[1]);
    const value = parseCapInput(text);
    if (value === null) {
      await tgSend(cfg, chatId,
        "فقط یک عدد صحیح صفر یا بزرگ‌تر بفرست (۰ یعنی نامحدود).",
        kb([cancelRow()]));
      return true;
    }
    const column = kind.startsWith("set_msg_cap:")
      ? "daily_msg_cap" : "daily_token_cap";
    await dbRun(cfg.db,
      `UPDATE chat_users SET ${column}=? WHERE telegram_id=?`, value, targetId);
    await clearPending(cfg, user.telegram_id);
    await tgSend(cfg, chatId, value === 0
      ? "✅ سقف برداشته شد (نامحدود)."
      : `✅ سقف روزانه ${faNum(value)} ثبت شد.`);
    await showUserDetail(cfg, chatId, targetId);
    return true;
  }
  if (kind.startsWith("rename_conv:")) {
    const convId = Number(kind.split(":")[1]);
    await dbRun(cfg.db,
      "UPDATE chat_conversations SET title=? WHERE id=? AND user_id=?",
      truncateText(text.trim(), 60), convId, user.telegram_id);
    await clearPending(cfg, user.telegram_id);
    await showConversation(cfg, chatId, user, convId);
    return true;
  }
  if (kind === "image_prompt") {
    await clearPending(cfg, user.telegram_id);
    await processImageGen(cfg, user, chatId, text.trim());
    return true;
  }
  return false;
}

async function handleMessage(cfg, msg) {
  const chatId = msg.chat.id;
  const fromId = msg.from?.id;
  if (!fromId || msg.chat.type !== "private") return;
  const user = await getUser(cfg, fromId);
  if (!user) {
    await tgSend(cfg, chatId,
      `سلام! این ربات خصوصی است.\n\nآیدی عددی تلگرام تو: \`${fromId}\`\nاین عدد را برای مالک بفرست تا مجازت کند.`);
    return;
  }
  if (!Number(user.enabled)) {
    await tgSend(cfg, chatId, "دسترسی تو غیرفعال شده است.");
    return;
  }
  await dbRun(cfg.db, "UPDATE chat_users SET last_seen_at=? WHERE telegram_id=?",
    nowSec(), fromId);

  const text = (msg.text || "").trim();
  if (text === "/start" || text === "/menu") {
    await clearPending(cfg, fromId);
    await showHome(cfg, chatId, user);
    return;
  }
  if (text === "/cancel") {
    await clearPending(cfg, fromId);
    await showHome(cfg, chatId, user);
    return;
  }
  if (text === "/new") {
    await clearPending(cfg, fromId);
    await createConversation(cfg, fromId);
    await tgSend(cfg, chatId, "🆕 گفت‌وگوی جدید شروع شد. پیامت را بفرست.",
      mainMenu(user));
    return;
  }

  if (text && await handlePendingText(cfg, user, chatId, text, msg.message_id)) return;

  let media = null;
  if (msg.photo?.length) {
    const largest = msg.photo[msg.photo.length - 1];
    media = { media_kind: "photo", file_id: largest.file_id, mime: "image/jpeg",
      file_size: largest.file_size || 0, file_name: "" };
  } else if (msg.document) {
    media = { media_kind: "document", file_id: msg.document.file_id,
      mime: msg.document.mime_type || "",
      file_size: msg.document.file_size || 0,
      file_name: msg.document.file_name || "" };
  } else if (msg.voice) {
    media = { media_kind: "voice", file_id: msg.voice.file_id,
      mime: msg.voice.mime_type || "audio/ogg",
      file_size: msg.voice.file_size || 0, file_name: "" };
  } else if (msg.audio) {
    media = { media_kind: "audio", file_id: msg.audio.file_id,
      mime: msg.audio.mime_type || "audio/mpeg",
      file_size: msg.audio.file_size || 0,
      file_name: msg.audio.file_name || "" };
  }

  if (!text && !media) {
    await tgSend(cfg, chatId,
      "این نوع پیام پشتیبانی نمی‌شود. متن، عکس، فایل یا پیام صوتی بفرست.",
      mainMenu(user));
    return;
  }
  if (media) await clearPending(cfg, fromId); // media supersedes any pending ask
  if (media && media.file_size > MAX_MEDIA_BYTES) {
    await tgSend(cfg, chatId, "❌ حجم فایل بیشتر از ۲۰ مگابایت است و نمی‌توانم پردازشش کنم.");
    return;
  }
  await processChat(cfg, user, chatId, media
    ? { kind: "chat", text: (msg.caption || "").trim(), ...media }
    : { kind: "chat", text });
}

/** Translate shared callback data (identical to chatbot/main.py) to the
 *  internal dispatch tokens used below. */
export function translateCallback(data) {
  const parts = String(data || "").split(":");
  const [a, b, c, d, e] = parts;
  const desired = (v) => (v === "0" || v === "1" ? `:${v}` : "");
  const capCode = { tx: "tx", im: "im", fi: "fi", vo: "vo", se: "se", ig: "ig" };
  switch (a) {
    case "home": return "h";
    case "newconv": return "nc";
    case "cancel": return "x";
    case "noop": return "noop";
    case "stats": return "st";
    case "ustats": return `ustats:${b}`;
    case "profile": return "pf";
    case "pf":
      return { del: `pfdel:${c}`, learn: `pflearn:${c}`, now: "pfnow",
        clear: "pfclear", cleary: "pfcleary" }[b] || "pf";
    case "ans":
      return { regen: `ansregen:${c}`, cont: `anscont:${c}`,
        copy: `anscopy:${c}`, models: `ansmodels:${c}`,
        model: `ansmodel:${c}:${d}` }[b] || "h";
    case "settings": return "se";
    case "imggen": return "ig";
    case "convs": return `cl:${b || 0}`;
    case "conv":
      return { o: `co:${c}`, r: `crn:${c}`, d: `cdel:${c}`, dy: `cdelY:${c}` }[b] || "h";
    case "models": return `ml:${b || 0}`;
    case "model":
      if (!b || /^\d+$/.test(b)) return `mdt:${b}`;
      return {
        t: `mtg:${c}${desired(d)}`, up: `mup:${c}`, dn: `mdn:${c}`,
        cap: `mcap:${c}:${capCode[d] || d}${desired(e)}`, test: `mtest:${c}`,
        igt: `mtestg:${c}`, igty: `mtestgY:${c}`, ren: `mrn:${c}`,
        d: `mdel:${c}`, dy: `mdelY:${c}`,
      }[b] || "h";
    case "providers": return `pv:${b || 0}`;
    case "prov":
      if (b === "add") return "pva";
      if (/^\d+$/.test(b || "")) return `pvd:${b}`;
      return {
        t: `pve:${c}${desired(d)}`, base: `pvb:${c}`, key: `pvk:${c}`,
        models: `pvm:${c}`, manual: `pmanual:${c}`,
        d: `pvdel:${c}`, dy: `pvdelY:${c}`,
      }[b] || "h";
    case "pm":
      return { t: `pmt:${c}:${d}${desired(e)}`, p: `pm:${c}:${d}`, ok: `pmdone:${c}` }[b] || "h";
    case "users": return `us:${b || 0}`;
    case "user":
      if (b === "add") return "usa";
      if (/^\d+$/.test(b || "")) return `usd:${b}`;
      return { t: `ust:${c}${desired(d)}`, am: `usm:${c}${desired(d)}`,
        d: `usdel:${c}`, dy: `usdelY:${c}`, dyk: `usdelYK:${c}`,
        capm: `uscapm:${c}`, capt: `uscapt:${c}` }[b] || "h";
    case "selmodel": return `sel:${b || 0}`;
    case "sel": return b === "auto" ? "sela" : `selm:${b}`;
    case "retry": return `rt:${b}`;
    case "media": return b === "go" ? `msw:${c}` : `mcan:${c}`;
    default: return data;
  }
}

/** Atomic claim: only failed/awaiting requests can move to processing. */
export async function claimRequest(cfg, requestId, userId, payload = null) {
  const res = payload
    ? await dbRun(cfg.db,
        `UPDATE chat_requests SET status='processing', payload=?, updated_at=?
         WHERE id=? AND user_id=? AND status IN ('failed','awaiting_media_choice')`,
        JSON.stringify(payload), nowSec(), requestId, userId)
    : await dbRun(cfg.db,
        `UPDATE chat_requests SET status='processing', updated_at=?
         WHERE id=? AND user_id=? AND status IN ('failed','awaiting_media_choice')`,
        nowSec(), requestId, userId);
  return Number(res.meta?.changes) > 0;
}

/** Atomic claim for answer buttons: only a done request of this user can
 *  move back to processing (regen/continue/other-model). */
export async function claimAnswerRequest(cfg, requestId, userId) {
  const res = await dbRun(cfg.db,
    `UPDATE chat_requests SET status='processing', updated_at=?
     WHERE id=? AND user_id=? AND status='done'`,
    nowSec(), requestId, userId);
  return Number(res.meta?.changes) > 0;
}

async function handleCallback(cfg, query) {
  const chatId = query.message?.chat?.id;
  const messageId = query.message?.message_id;
  const fromId = query.from?.id;
  const data = translateCallback(query.data || "");
  if (!chatId || !fromId) return;
  const user = await getUser(cfg, fromId);
  if (!user || !Number(user.enabled)) {
    await answerCallback(cfg, query.id, "دسترسی نداری.");
    return;
  }
  await answerCallback(cfg, query.id);
  const isOwner = Number(user.is_owner) === 1;
  const ownerOnly = async () => {
    if (isOwner) return false;
    await tgSend(cfg, chatId, "این بخش فقط برای مالک است.");
    return true;
  };
  const [head, arg1, arg2, arg3] = data.split(":");
  const n1 = Number(arg1);
  // Navigation clears any pending ask, except the provider-models flow
  // (pm/pmt/pmdone) and callbacks that themselves set a pending ask.
  const pmFlow = ["pm", "pmt", "pmdone"].includes(head);
  const askSetters = ["crn", "ig", "pva", "pvk", "pvb", "pvm", "pmanual",
    "usa", "mrn", "uscapm", "uscapt"];
  const pendingNow = await getPending(cfg, fromId).catch(() => null);
  if (pendingNow && isSensitivePending(pendingNow.kind) &&
      askSetters.includes(head)) {
    // A key entry in progress is not replaced by another ask-text flow.
    await tgSend(cfg, chatId,
      "اول کلید API را بفرست یا با «لغو» از ورود کلید بیرون بیا؛ بعد سراغ کار دیگر برو.");
    return;
  }
  if (!pmFlow && !askSetters.includes(head) && head !== "noop") {
    await clearPending(cfg, fromId);
  }

  switch (head) {
    case "h":
      await clearPending(cfg, fromId);
      return showHome(cfg, chatId, user, messageId);
    case "x":
      await clearPending(cfg, fromId);
      return showHome(cfg, chatId, user, messageId);
    case "noop":
      return;
    case "nc": {
      await createConversation(cfg, fromId);
      return showScreen(cfg, chatId,
        "# 🆕 گفت‌وگوی جدید\n\nپیامت را بفرست.", mainMenu(user), messageId);
    }
    case "cl": return showConversations(cfg, chatId, user, n1 || 0, messageId);
    case "co": return showConversation(cfg, chatId, user, n1, messageId);
    case "crn":
      await setPending(cfg, fromId, `rename_conv:${n1}`, {});
      return showScreen(cfg, chatId, "نام جدید گفت‌وگو را بفرست.",
        kb([cancelRow()]), messageId);
    case "cdel":
      return showScreen(cfg, chatId, "این گفت‌وگو و همه پیام‌هایش حذف شود؟",
        kb([[btn("🗑️ بله، حذف کن", CB.convDelYes(n1)), btn("✖️ لغو", CB.convOpen(n1))]]),
        messageId);
    case "cdelY": {
      await dbRun(cfg.db,
        "DELETE FROM chat_messages WHERE conversation_id IN " +
        "(SELECT id FROM chat_conversations WHERE id=? AND user_id=?)", n1, fromId);
      await dbRun(cfg.db,
        "DELETE FROM chat_conversations WHERE id=? AND user_id=?", n1, fromId);
      if (Number(user.active_conversation_id) === n1) {
        await dbRun(cfg.db,
          "UPDATE chat_users SET active_conversation_id=NULL WHERE telegram_id=?", fromId);
      }
      return showConversations(cfg, chatId, user, 0, messageId);
    }
    case "st":
      return showStats(cfg, chatId, user, messageId);
    case "pf":
      return showProfile(cfg, chatId, user, messageId);
    case "pfdel":
      await dbRun(cfg.db,
        "DELETE FROM chat_profile_items WHERE id=? AND user_id=?", n1, fromId);
      return showProfile(cfg, chatId, user, messageId);
    case "pflearn": {
      const desired = parseDesired(arg1);
      if (desired !== null) {
        await dbRun(cfg.db,
          "UPDATE chat_users SET learning_enabled=? WHERE telegram_id=?",
          desired, fromId);
        user.learning_enabled = desired;
      }
      return showProfile(cfg, chatId, user, messageId);
    }
    case "pfclear":
      return showScreen(cfg, chatId,
        "# 🧹 پاک کردن پروفایل\n\nهمه موارد یادگرفته‌شده پروفایلت پاک شود؟",
        kb([[btn("🗑️ بله، پاک کن", CB.pfClearYes),
             btn("✖️ لغو", CB.profile)]]), messageId);
    case "pfcleary":
      await dbBatch(cfg, [
        ["DELETE FROM chat_profile_items WHERE user_id=?", fromId],
        [`INSERT INTO chat_profile_state(user_id,msgs_since,last_learned_at,last_msg_id)
          VALUES(?,0,0,COALESCE((SELECT MAX(id) FROM chat_messages
            WHERE user_id=? AND role='user'),0))
          ON CONFLICT(user_id) DO UPDATE SET msgs_since=0,
            last_msg_id=COALESCE((SELECT MAX(id) FROM chat_messages
              WHERE user_id=? AND role='user'),0)`, fromId, fromId, fromId],
      ]);
      await tgSend(cfg, chatId, "🧹 پروفایلت پاک شد.");
      return showProfile(cfg, chatId, user, messageId);
    case "pfnow": {
      await showScreen(cfg, chatId,
        "# 🧠 یادگیری پروفایل\n\nدر حال خواندن پیام‌های اخیرت و به‌روزرسانی پروفایل…",
        kb([homeRow()]), messageId);
      const models = await listModels(cfg);
      const candidate = orderCandidates(models, user,
        { cap: "text", nowSec: nowSec() }).ready[0] || null;
      const learned = candidate
        ? await learnProfile(cfg, user, candidate, { manual: true })
        : { ok: false, count: 0, reason: "no_model" };
      await tgSend(cfg, chatId, learned.ok
        ? `✅ پروفایلت به‌روز شد (${faNum(learned.count)} مورد).`
        : learned.reason === "no_messages"
          ? "هنوز پیام متنی از تو ندارم که از آن یاد بگیرم."
          : learned.reason === "no_model"
            ? "مدل آماده‌ای برای یادگیری نیست؛ کمی بعد دوباره تلاش کن."
            : "یادگیری این بار انجام نشد؛ پروفایل قبلی‌ات سر جایش ماند.");
      return showProfile(cfg, chatId, user, messageId);
    }
    case "se":
      return showSettings(cfg, chatId, user, messageId);
    case "ansregen":
    case "anscont": {
      if (!(await claimAnswerRequest(cfg, n1, fromId))) {
        return tgSend(cfg, chatId,
          "این پاسخ دیگر قابل بازتولید/ادامه نیست؛ شاید همین حالا در حال انجام است یا درخواستش تمام شده.");
      }
      const req = await dbFirst(cfg.db,
        "SELECT * FROM chat_requests WHERE id=? AND user_id=?", n1, fromId);
      const payload = JSON.parse(req?.payload || "{}");
      payload.request_id = n1;
      payload.action = head === "ansregen" ? "regen" : "continue";
      delete payload.forced_model_id;
      return processChat(cfg, user, chatId, payload);
    }
    case "anscopy": {
      const req = await dbFirst(cfg.db,
        "SELECT payload FROM chat_requests WHERE id=? AND user_id=?", n1, fromId);
      const payload = JSON.parse(req?.payload || "{}");
      const answer = payload.answer_msg_id ? await dbFirst(cfg.db,
        `SELECT content FROM chat_messages
         WHERE id=? AND user_id=? AND role='assistant'`,
        payload.answer_msg_id, fromId) : null;
      if (!answer) return tgSend(cfg, chatId, "متن این پاسخ پیدا نشد.");
      for (const chunk of chunkText(htmlEscape(answer.content), 3800)) {
        await tg(cfg, "sendMessage", {
          chat_id: chatId, text: `<code>${chunk}</code>`, parse_mode: "HTML",
        });
      }
      return;
    }
    case "ansmodels": {
      const req = await dbFirst(cfg.db,
        "SELECT status FROM chat_requests WHERE id=? AND user_id=?", n1, fromId);
      if (!req || req.status !== "done") {
        return tgSend(cfg, chatId, "این پاسخ دیگر قابل بازتولید با مدل دیگر نیست.");
      }
      const models = (await listModels(cfg)).filter((m) =>
        Number(m.enabled) === 1 && Number(m.provider_enabled) === 1 &&
        Number(m.cap_text) === 1);
      if (!models.length) return tgSend(cfg, chatId, "مدل متنی فعالی نیست.");
      return showScreen(cfg, chatId,
        "# 🤖 مدل دیگر جواب بده\n\nکدام مدل این پاسخ را دوباره بسازد؟",
        kb([...models.slice(0, 20).map((m) => [btn(
          `${faNum(m.priority)}. ${truncateText(m.display_name, 40)}`,
          CB.ansModel(n1, m.id))]), homeRow()]), messageId);
    }
    case "ansmodel": {
      if (!(await claimAnswerRequest(cfg, n1, fromId))) {
        return tgSend(cfg, chatId, "این پاسخ دیگر قابل بازتولید نیست.");
      }
      const req = await dbFirst(cfg.db,
        "SELECT * FROM chat_requests WHERE id=? AND user_id=?", n1, fromId);
      const payload = JSON.parse(req?.payload || "{}");
      payload.request_id = n1;
      payload.action = "regen";
      payload.forced_model_id = Number(arg2);
      return processChat(cfg, user, chatId, payload);
    }
    case "ig":
      await setPending(cfg, fromId, "image_prompt", {});
      return showScreen(cfg, chatId,
        "# 🎨 ساخت عکس\n\nتوضیح عکسی را که می‌خواهی بفرست.",
        kb([cancelRow()]), messageId);
    case "sel":
      if (!isOwner && !Number(user.allow_manual)) {
        return tgSend(cfg, chatId, "انتخاب دستی مدل برای تو فعال نیست.");
      }
      return showSelectModel(cfg, chatId, user, n1 || 0, messageId);
    case "sela":
      if (!isOwner && !Number(user.allow_manual)) {
        return tgSend(cfg, chatId, "انتخاب دستی مدل برای تو فعال نیست.");
      }
      await dbRun(cfg.db,
        "UPDATE chat_users SET mode='auto', selected_model_id=NULL WHERE telegram_id=?",
        fromId);
      user.mode = "auto"; user.selected_model_id = null;
      return showSelectModel(cfg, chatId, user, 0, messageId);
    case "selm": {
      if (!isOwner && !Number(user.allow_manual)) {
        return tgSend(cfg, chatId, "انتخاب دستی مدل برای تو فعال نیست.");
      }
      const chosen = await dbFirst(cfg.db,
        `SELECT m.id FROM chat_models m JOIN chat_providers p ON p.id=m.provider_id
         WHERE m.id=? AND m.enabled=1 AND p.enabled=1`, n1);
      if (!chosen) {
        return tgSend(cfg, chatId, "این مدل فعال نیست یا پیدا نشد.");
      }
      await dbRun(cfg.db,
        "UPDATE chat_users SET mode='manual', selected_model_id=? WHERE telegram_id=?",
        n1, fromId);
      user.mode = "manual"; user.selected_model_id = n1;
      return showSelectModel(cfg, chatId, user, 0, messageId);
    }
    case "rt": {
      const req = await dbFirst(cfg.db,
        "SELECT * FROM chat_requests WHERE id=? AND user_id=?", n1, fromId);
      if (!req) return tgSend(cfg, chatId, "این درخواست پیدا نشد.");
      const payload = JSON.parse(req.payload || "{}");
      if (!(await claimRequest(cfg, n1, fromId))) {
        return tgSend(cfg, chatId, "این درخواست همین حالا در حال انجام است یا تمام شده.");
      }
      if (payload.kind === "image_gen") {
        return processImageGen(cfg, user, chatId, payload.prompt || "", n1);
      }
      payload.request_id = n1;
      return processChat(cfg, user, chatId, payload);
    }
    case "msw": {
      const req = await dbFirst(cfg.db,
        "SELECT * FROM chat_requests WHERE id=? AND user_id=?", n1, fromId);
      if (!req) return tgSend(cfg, chatId, "این درخواست پیدا نشد.");
      const payload = JSON.parse(req.payload || "{}");
      const models = await listModels(cfg);
      const rawKind = { photo: "image", document: "file", voice: "voice",
        audio: "voice" }[payload.media_kind];
      const capKind = rawKind === "file" &&
        isExtractableDocument(payload.file_name || "", payload.mime || "")
        ? "text" : rawKind;
      const { ready } = orderCandidates(models, user,
        { cap: capKind, nowSec: nowSec() });
      if (!ready.length) {
        return tgSend(cfg, chatId,
          `هیچ مدل آماده‌ای ${MEDIA_FA[capKind] || ""} را پشتیبانی نمی‌کند.`);
      }
      payload.forced_model_id = ready[0].id;
      payload.request_id = n1;
      if (!(await claimRequest(cfg, n1, fromId, payload))) {
        return tgSend(cfg, chatId, "این درخواست همین حالا در حال انجام است یا تمام شده.");
      }
      return processChat(cfg, user, chatId, payload);
    }
    case "mcan": {
      const res = await dbRun(cfg.db,
        `UPDATE chat_requests SET status='cancelled', updated_at=?
         WHERE id=? AND user_id=? AND status='awaiting_media_choice'`,
        nowSec(), n1, fromId);
      if (!Number(res.meta?.changes)) {
        return tgSend(cfg, chatId, "این درخواست دیگر در انتظار انتخاب نیست.");
      }
      return showScreen(cfg, chatId,
        "لغو شد. می‌توانی متنت را بنویسی.", mainMenu(user), messageId);
    }
  }

  // Owner-only management below.
  if (await ownerOnly()) return;
  switch (head) {
    case "md": return showModelsHome(cfg, chatId, messageId);
    case "pv": return showProviders(cfg, chatId, n1 || 0, messageId);
    case "pva":
      await setPending(cfg, fromId, "add_provider_name", {});
      return showScreen(cfg, chatId,
        "# ➕ افزودن ارائه‌دهنده\n\nاسم ارائه‌دهنده را بفرست (مثلاً اسم سرویس API).",
        kb([cancelRow()]), messageId);
    case "pvd": return showProvider(cfg, chatId, n1, messageId);
    case "pve": {
      const desired = parseDesired(arg2);
      if (desired === null) {
        await dbRun(cfg.db,
          "UPDATE chat_providers SET enabled=1-enabled WHERE id=?", n1);
      } else {
        await dbRun(cfg.db,
          "UPDATE chat_providers SET enabled=? WHERE id=?", desired, n1);
      }
      return showProvider(cfg, chatId, n1, messageId);
    }
    case "pvk":
      await setPending(cfg, fromId, `edit_provider_key:${n1}`, {});
      return showScreen(cfg, chatId,
        "کلید API جدید را بفرست. پیامش بلافاصله حذف می‌شود.",
        kb([cancelRow()]), messageId);
    case "pvb":
      await setPending(cfg, fromId, `edit_provider_base:${n1}`, {});
      return showScreen(cfg, chatId, "آدرس پایه جدید (base_url) را بفرست.",
        kb([cancelRow()]), messageId);
    case "pvm": {
      const provider = await dbFirst(cfg.db,
        "SELECT * FROM chat_providers WHERE id=?", n1);
      if (provider) await startProviderModelsFlow(cfg, chatId, fromId, provider, messageId);
      return;
    }
    case "pvdel":
      return showScreen(cfg, chatId,
        "ارائه‌دهنده و همه مدل‌هایش حذف شود؟",
        kb([[btn("🗑️ بله، حذف کن", CB.providerDelYes(n1)),
             btn("✖️ لغو", CB.provider(n1))]]), messageId);
    case "pvdelY":
      await dbRun(cfg.db, "DELETE FROM chat_models WHERE provider_id=?", n1);
      await dbRun(cfg.db, "DELETE FROM chat_providers WHERE id=?", n1);
      return showProviders(cfg, chatId, 0, messageId);
    case "pm":
      return showProviderModelsPage(cfg, chatId, fromId, n1, Number(arg2) || 0, messageId);
    case "pmt": {
      const pending = await getPending(cfg, fromId);
      if (!pending || pending.kind !== `provider_models:${n1}`) {
        return showProvider(cfg, chatId, n1, messageId);
      }
      const idx = Number(arg2);
      const selected = new Set(pending.data.selected || []);
      const desired = parseDesired(arg3);
      if (desired === 1) selected.add(idx);
      else if (desired === 0) selected.delete(idx);
      else if (selected.has(idx)) selected.delete(idx);
      else selected.add(idx);
      pending.data.selected = [...selected];
      await setPending(cfg, fromId, pending.kind, pending.data);
      return showProviderModelsPage(cfg, chatId, fromId, n1,
        Math.floor(idx / 10), messageId);
    }
    case "pmdone": {
      const pending = await getPending(cfg, fromId);
      if (!pending || pending.kind !== `provider_models:${n1}`) {
        return showProvider(cfg, chatId, n1, messageId);
      }
      let added = 0;
      const pendingIds = pending.data.models || pending.data.ids || [];
      for (const idx of pending.data.selected || []) {
        const modelId = pendingIds[idx];
        if (modelId && !(pending.data.existing || []).includes(modelId)) {
          await addModelRow(cfg, n1, modelId);
          added++;
        }
      }
      await clearPending(cfg, fromId);
      await tgSend(cfg, chatId, `✅ ${faNum(added)} مدل اضافه شد.`);
      return showProvider(cfg, chatId, n1);
    }
    case "pmanual":
      await setPending(cfg, fromId, `add_model_manual:${n1}`, {});
      return showScreen(cfg, chatId, "شناسه مدل (model_id) را بفرست.",
        kb([cancelRow()]), messageId);
    case "ml": return showModelsList(cfg, chatId, n1 || 0, messageId);
    case "mdt": return showModel(cfg, chatId, n1, messageId);
    case "mtg": {
      const desired = parseDesired(arg2);
      if (desired === null) {
        // Toggling on also clears cooldown (RHS reads pre-update values).
        await dbRun(cfg.db,
          `UPDATE chat_models SET enabled=1-enabled,
             cooldown_until=CASE WHEN enabled=0 THEN 0 ELSE cooldown_until END
           WHERE id=?`, n1);
      } else {
        await dbRun(cfg.db,
          `UPDATE chat_models SET enabled=?,
             cooldown_until=CASE WHEN ?=1 THEN 0 ELSE cooldown_until END
           WHERE id=?`, desired, desired, n1);
      }
      return showModel(cfg, chatId, n1, messageId);
    }
    case "mup":
    case "mdn": {
      const model = await dbFirst(cfg.db,
        "SELECT id, priority FROM chat_models WHERE id=?", n1);
      if (model) {
        const neighbor = await dbFirst(cfg.db,
          head === "mup"
            ? `SELECT id, priority FROM chat_models WHERE priority<?
               ORDER BY priority DESC LIMIT 1`
            : `SELECT id, priority FROM chat_models WHERE priority>?
               ORDER BY priority ASC LIMIT 1`,
          model.priority);
        if (neighbor) {
          await dbRun(cfg.db, "UPDATE chat_models SET priority=? WHERE id=?",
            neighbor.priority, model.id);
          await dbRun(cfg.db, "UPDATE chat_models SET priority=? WHERE id=?",
            model.priority, neighbor.id);
        }
      }
      return showModel(cfg, chatId, n1, messageId);
    }
    case "mcap": {
      const cap = capByCode(arg2);
      const desired = parseDesired(arg3);
      if (cap && desired === null) {
        await dbRun(cfg.db,
          `UPDATE chat_models SET ${CAP_COLUMN[cap[1]]}=1-${CAP_COLUMN[cap[1]]} WHERE id=?`,
          n1);
      } else if (cap) {
        await dbRun(cfg.db,
          `UPDATE chat_models SET ${CAP_COLUMN[cap[1]]}=? WHERE id=?`,
          desired, n1);
      }
      return showModel(cfg, chatId, n1, messageId);
    }
    case "mtest": return runCapabilityTests(cfg, chatId, n1, messageId);
    case "mtestg":
      return showScreen(cfg, chatId,
        "تست ساخت عکس سهمیه مصرف می‌کند. ادامه بدهم؟",
        kb([[btn("🎨 بله، تست کن", CB.modelTestGenYes(n1)),
             btn("✖️ لغو", CB.model(n1))]]), messageId);
    case "mtestgY": return runImageGenTest(cfg, chatId, n1);
    case "mrn":
      await setPending(cfg, fromId, `edit_model_name:${n1}`, {});
      return showScreen(cfg, chatId, "نام نمایشی جدید مدل را بفرست.",
        kb([cancelRow()]), messageId);
    case "mdel":
      return showScreen(cfg, chatId, "این مدل حذف شود؟",
        kb([[btn("🗑️ بله، حذف کن", CB.modelDelYes(n1)),
             btn("✖️ لغو", CB.model(n1))]]), messageId);
    case "mdelY":
      await dbRun(cfg.db, "DELETE FROM chat_models WHERE id=?", n1);
      return showModelsList(cfg, chatId, 0, messageId);
    case "us": return showUsers(cfg, chatId, n1 || 0, messageId);
    case "usa":
      await setPending(cfg, fromId, "add_user", {});
      return showScreen(cfg, chatId,
        "# ➕ افزودن کاربر\n\nآیدی عددی تلگرام کاربر را بفرست (فقط عدد). اگر نمی‌داند، از او بخواه به ربات پیام بدهد؛ ربات آیدی‌اش را نشانش می‌دهد.",
        kb([cancelRow()]), messageId);
    case "usd": return showUserDetail(cfg, chatId, n1, messageId);
    case "ust": {
      const desired = parseDesired(arg2);
      if (desired === null) {
        await dbRun(cfg.db,
          "UPDATE chat_users SET enabled=1-enabled WHERE telegram_id=? AND is_owner=0", n1);
      } else {
        await dbRun(cfg.db,
          "UPDATE chat_users SET enabled=? WHERE telegram_id=? AND is_owner=0",
          desired, n1);
      }
      return showUserDetail(cfg, chatId, n1, messageId);
    }
    case "usm": {
      const desired = parseDesired(arg2);
      if (desired === null) {
        await dbRun(cfg.db,
          "UPDATE chat_users SET allow_manual=1-allow_manual WHERE telegram_id=?", n1);
      } else {
        await dbRun(cfg.db,
          "UPDATE chat_users SET allow_manual=? WHERE telegram_id=?", desired, n1);
      }
      return showUserDetail(cfg, chatId, n1, messageId);
    }
    case "ustats":
      return showUserStats(cfg, chatId, n1, messageId, true);
    case "uscapm":
    case "uscapt": {
      const target = await dbFirst(cfg.db,
        "SELECT daily_msg_cap, daily_token_cap FROM chat_users WHERE telegram_id=?",
        n1);
      if (!target) return showUsers(cfg, chatId, 0, messageId);
      const isMsg = head === "uscapm";
      await setPending(cfg, fromId,
        isMsg ? `set_msg_cap:${n1}` : `set_token_cap:${n1}`, {});
      const current = isMsg ? target.daily_msg_cap : target.daily_token_cap;
      return showScreen(cfg, chatId,
        `# ${isMsg ? "✉️ سقف پیام روزانه" : "🔢 سقف توکن روزانه"} کاربر ${n1}\n\n` +
        `سقف فعلی: **${Number(current) ? faNum(current) : "نامحدود"}**\n\n` +
        "عدد جدید را بفرست (۰ یعنی نامحدود). سقف هر روز ساعت ۰۰:۰۰ به وقت تهران بازنشانی می‌شود.",
        kb([cancelRow()]), messageId);
    }
    case "usdel":
      return showScreen(cfg, chatId,
        `# 🗑️ حذف کاربر ${n1}\n\nچطور حذف شود؟ آمار مصرفش در هر دو حالت می‌ماند.`,
        kb([
          [btn("🗑️ حذف کامل (با گفت‌وگوها و پیام‌ها)", CB.userDelYes(n1))],
          [btn("👤 فقط حذف کاربر (داده‌ها بماند)", CB.userDelKeep(n1))],
          [btn("✖️ لغو", CB.user(n1))],
        ]), messageId);
    case "usdelY": {
      const target = await dbFirst(cfg.db,
        "SELECT is_owner FROM chat_users WHERE telegram_id=?", n1);
      if (!target || Number(target.is_owner) === 1) {
        return showUsers(cfg, chatId, 0, messageId);
      }
      // Full delete; chat_usage/chat_model_usage are kept for stats.
      await dbBatch(cfg, [
        ["DELETE FROM chat_messages WHERE user_id=?", n1],
        ["DELETE FROM chat_conversations WHERE user_id=?", n1],
        ["DELETE FROM chat_profile_items WHERE user_id=?", n1],
        ["DELETE FROM chat_profile_state WHERE user_id=?", n1],
        ["DELETE FROM chat_pending WHERE user_id=?", n1],
        ["DELETE FROM chat_requests WHERE user_id=?", n1],
        ["DELETE FROM chat_user_locks WHERE user_id=?", n1],
        ["DELETE FROM chat_users WHERE telegram_id=? AND is_owner=0", n1],
      ]);
      await tgSend(cfg, chatId, `🗑️ کاربر ${n1} با همه داده‌هایش حذف شد.`);
      return showUsers(cfg, chatId, 0, messageId);
    }
    case "usdelYK": {
      const target = await dbFirst(cfg.db,
        "SELECT is_owner FROM chat_users WHERE telegram_id=?", n1);
      if (!target || Number(target.is_owner) === 1) {
        return showUsers(cfg, chatId, 0, messageId);
      }
      await dbBatch(cfg, [
        ["DELETE FROM chat_pending WHERE user_id=?", n1],
        ["DELETE FROM chat_user_locks WHERE user_id=?", n1],
        ["DELETE FROM chat_users WHERE telegram_id=? AND is_owner=0", n1],
      ]);
      await tgSend(cfg, chatId,
        `👤 کاربر ${n1} حذف شد؛ گفت‌وگوها و داده‌هایش ماند.`);
      return showUsers(cfg, chatId, 0, messageId);
    }
    default:
      return showHome(cfg, chatId, user, messageId);
  }
}

/** Atomic per-update claim. Returns "claimed" | "duplicate".
 *  Throws on a concurrent in-flight claim so the queue retries later. */
export async function claimUpdate(cfg, updateId) {
  const res = await dbRun(cfg.db,
    "INSERT OR IGNORE INTO chat_update_claims(update_id,status,claimed_at) VALUES(?,'processing',?)",
    updateId, nowSec());
  if (Number(res.meta?.changes)) return "claimed";
  const row = await dbFirst(cfg.db,
    "SELECT status, claimed_at FROM chat_update_claims WHERE update_id=?", updateId);
  if (!row || row.status === "done") return "duplicate";
  // Stale processing claim (worker died mid-update): steal it atomically.
  if (nowSec() - Number(row.claimed_at || 0) > 600) {
    const steal = await dbRun(cfg.db,
      `UPDATE chat_update_claims SET claimed_at=? WHERE update_id=?
       AND status='processing' AND claimed_at=?`,
      nowSec(), updateId, row.claimed_at);
    if (Number(steal.meta?.changes)) return "claimed";
  }
  throw new Error("update already in flight");
}

async function processUpdate(cfg, update) {
  await ensureSchema(cfg.db);
  const updateId = Number(update.update_id) || 0;
  if (updateId) {
    const claim = await claimUpdate(cfg, updateId);
    if (claim === "duplicate") return;
  }
  try {
    if (update.message) await handleMessage(cfg, update.message);
    else if (update.callback_query) await handleCallback(cfg, update.callback_query);
  } catch (err) {
    // Release the claim so the queue retry can actually reprocess;
    // the caller must not ack on transient failure.
    if (updateId) {
      await dbRun(cfg.db,
        "DELETE FROM chat_update_claims WHERE update_id=? AND status='processing'",
        updateId).catch(() => {});
    }
    throw err;
  }
  if (updateId) {
    await dbRun(cfg.db,
      "UPDATE chat_update_claims SET status='done' WHERE update_id=?", updateId)
      .catch(() => {});
    // Watermark for handback to the primary.
    const last = Number(await getState(cfg.db, "last_update_id")) || 0;
    if (updateId > last) await setState(cfg.db, "last_update_id", updateId);
  }
}

// ------------------------------------------------------------------- failover

/**
 * Telegram only accepts secret_token values matching [A-Za-z0-9_-]{1,256};
 * a user-chosen CHATBOT_WEBHOOK_SECRET with any other character makes
 * setWebhook fail on every cron tick and failover never happens. Derive a
 * Telegram-safe token from the configured secret instead of sending it raw.
 * The webhook handler compares against this same derived value.
 */
export async function telegramSecretToken(webhookSecret) {
  if (!webhookSecret) return "";
  const digest = await crypto.subtle.digest(
    "SHA-256", new TextEncoder().encode(`chatbot-webhook-v1:${webhookSecret}`));
  return [...new Uint8Array(digest)]
    .map((b) => b.toString(16).padStart(2, "0")).join("");
}

/** Error text safe to store/log: never carries bot tokens or API keys. */
export function sanitizeCronError(err) {
  return String(err?.message || err || "unknown error")
    .replace(/\d{5,}:[A-Za-z0-9_-]{20,}/g, "<bot-token>")
    .replace(/sk-[A-Za-z0-9_-]{8,}/g, "sk-…")
    .slice(0, 200);
}

async function runCron(cfg) {
  try {
    await ensureSchema(cfg.db);
    await ensureOwner(cfg);
    const heartbeatAt = await getState(cfg.db, "heartbeat_at");
    const mode = (await getState(cfg.db, "active_mode")) || "primary";
    const decision = failoverDecision({
      now: nowSec(), heartbeatAt, mode, threshold: cfg.failoverAfter,
    });
    if (decision !== "takeover" && decision !== "reassert") {
      return; // idle, or primary reclaims itself
    }
    // Refuse takeover with incomplete config; recorded as cron_last_error
    // by the catch below instead of silently doing nothing.
    const missing = [];
    if (!cfg.token) missing.push("CHATBOT_BOT_TOKEN");
    if (!cfg.webhookSecret) missing.push("CHATBOT_WEBHOOK_SECRET");
    if (!cfg.backupUrl || cfg.backupUrl.includes("REPLACE_ME")) {
      missing.push("BACKUP_WORKER_URL");
    }
    if (missing.length) {
      throw new Error(`failover refused, missing: ${missing.join(", ")}`);
    }
    // Idempotent: safe to re-assert every cron tick while stale, so a
    // lost webhook does not leave the backup idle forever.
    await tg(cfg, "setWebhook", {
      url: `${cfg.backupUrl}/webhook`,
      secret_token: await telegramSecretToken(cfg.webhookSecret),
      allowed_updates: ["message", "callback_query"],
      drop_pending_updates: false,
    });
    await setState(cfg.db, "active_mode", "backup");
    await setState(cfg.db, "cron_last_error", "");
    await dbRun(cfg.db,
      "DELETE FROM chat_update_claims WHERE claimed_at<?",
      nowSec() - 7 * 86400).catch(() => {});
    if (decision === "takeover") {
      await notifyOwner(cfg,
        "🟡 سرور اصلی چت‌بات در دسترس نیست؛ پشتیبان روی Cloudflare فعال شد.");
    }
  } catch (err) {
    // Record the failure in D1 so a stuck failover is diagnosable without
    // Worker logs; the next cron tick retries the takeover.
    const message = sanitizeCronError(err);
    console.error("chatbot cron failed:", message);
    try {
      await setState(cfg.db, "cron_last_error", message);
      await setState(cfg.db, "cron_last_error_at", nowSec());
    } catch { /* D1 itself may be the failure */ }
  }
}

function timingSafeEqual(a, b) {
  const ea = new TextEncoder().encode(String(a));
  const eb = new TextEncoder().encode(String(b));
  let diff = ea.length ^ eb.length;
  for (let i = 0; i < Math.min(ea.length, eb.length); i++) diff |= ea[i] ^ eb[i];
  return diff === 0;
}

// --------------------------------------------------------------------- worker

export default {
  async fetch(request, env, ctx) {
    const cfg = getConfig(env);
    const url = new URL(request.url);
    if (url.pathname === "/health") {
      return Response.json({ ok: true, service: "chatbot-backup" });
    }
    if (url.pathname === "/webhook" && request.method === "POST") {
      const secret = request.headers.get("x-telegram-bot-api-secret-token") || "";
      if (!cfg.webhookSecret ||
          !timingSafeEqual(secret, await telegramSecretToken(cfg.webhookSecret))) {
        return new Response("forbidden", { status: 403 });
      }
      let update;
      try {
        update = await request.json();
      } catch {
        return new Response("bad request", { status: 400 });
      }
      if (cfg.queue) {
        await cfg.queue.send(update);
      } else {
        ctx.waitUntil(processUpdate(cfg, update).catch(() => {}));
      }
      return new Response("ok");
    }
    return new Response("not found", { status: 404 });
  },

  async scheduled(event, env, ctx) {
    const cfg = getConfig(env);
    ctx.waitUntil(runCron(cfg).catch((err) =>
      console.error("chatbot cron failed:", sanitizeCronError(err))));
  },

  async queue(batch, env) {
    const cfg = getConfig(env);
    for (const message of batch.messages) {
      try {
        await processUpdate(cfg, message.body);
        message.ack(); // success or duplicate claim
      } catch (err) {
        // Transient handling failure: do NOT ack; the claim was released
        // in processUpdate, so the queue retry can reprocess. Never log
        // payloads (they may contain provider keys in flow messages).
        console.error("chatbot queue error:", sanitizeCronError(err));
        if (message.retry) message.retry();
      }
    }
  },
};
