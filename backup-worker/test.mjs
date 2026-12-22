// Unit tests for backup-worker pure helpers. Run: node --test backup-worker/
import { test } from "node:test";
import assert from "node:assert/strict";
import {
  cbAddress, cbAddressPage, cbDeleteEmail, chunkText, decodeCallback,
  decodeEncodedWords, emailHtmlToRich, faDatetimeLine, formatEmailRich, faDigits, failoverDecision, formatEmail, htmlEscape,
  isBotRule, isDeleteWord, mergeInboxAddresses, mergeLastNotified, paginate,
  parseEmail, randomLocalPart, renderViewPage, viewUrl, ruleAddress, validAddress,
  validLocalPart, emailKeyboard, sanitizeFilename, blockRemoteImages,
  truncateText, wispbyteDaysLeft, extractOtpCode, senderKey,
  parsePendingCustomName, formatStatsRich, normalizeAiBaseUrl,
  aiContentText, orderAiModels, formatAiModelsRich, formatAiAnswerRich,
  buildEmailAiContext, parseAiModelIds,
} from "./src/index.js";

const b64 = (s) => Buffer.from(s, "utf-8").toString("base64");

test("callback decode matches main.py format", () => {
  assert.deepEqual(decodeCallback("home"), { action: "home", args: [] });
  assert.deepEqual(decodeCallback("create"), { action: "create", args: [] });
  assert.deepEqual(decodeCallback("d:1"), { action: "domain", args: [1] });
  assert.deepEqual(decodeCallback("v:42"), { action: "view", args: [42] });
  assert.deepEqual(decodeCallback("x:shop@crystalsa.ir"),
    { action: "delete_ask", args: ["shop@crystalsa.ir"] });
  assert.deepEqual(decodeCallback("y:Shop@Crystalsa.IR"),
    { action: "delete_yes", args: ["shop@crystalsa.ir"] });
  assert.deepEqual(decodeCallback(cbAddress("Swift.Falcon42@Crystalsa.IR")),
    { action: "address_inbox", args: ["swift.falcon42@crystalsa.ir", 1] });
  assert.deepEqual(decodeCallback(cbAddressPage(3, "Swift.Falcon42@Crystalsa.IR")),
    { action: "address_inbox", args: ["swift.falcon42@crystalsa.ir", 3] });
  assert.deepEqual(decodeCallback(cbDeleteEmail(7)), { action: "delete_email", args: [7] });
  assert.deepEqual(decodeCallback("search"), { action: "search", args: [] });
  assert.deepEqual(decodeCallback("starred"), { action: "starred", args: [] });
  assert.deepEqual(decodeCallback("sp:2"), { action: "starred_page", args: [2] });
  assert.deepEqual(decodeCallback("qp:3"), { action: "search_page", args: [3] });
  assert.deepEqual(decodeCallback("star:9"), { action: "toggle_star", args: [9] });
  assert.deepEqual(decodeCallback("att:9"), { action: "attachments", args: [9] });
  assert.deepEqual(decodeCallback("cr:1"), { action: "create_random", args: [1] });
  assert.deepEqual(decodeCallback("cn:0"), { action: "create_custom", args: [0] });
  assert.deepEqual(decodeCallback("lp:2"), { action: "list_page", args: [2] });
  assert.deepEqual(decodeCallback("ip:3"), { action: "inbox_page", args: [3] });
  assert.deepEqual(decodeCallback("noop"), { action: "noop", args: [] });
  for (const bad of ["", "zzz", "d:x", "v:", "x:1", null,
                     "a:not-an-address", "a:has space@x.ir", "a:'quote@x.ir",
                     'a:"quote@x.ir', "a:@x.ir", "a:x@",
                     "p:0:a@x.ir", "p:-1:a@x.ir", "p:x:a@x.ir",
                     "p:2:not-an-address", "p:2", "del:x", "del:",
                     "sp:0", "qp:x", "star:", "att:-1", "cr:", "cn:x",
                     "lp:0", "ip:-1", "lp:x", "ip:",
                     "search:1", "starred:2"]) {
    assert.equal(decodeCallback(bad).action, "unknown");
  }
});

test("html escape and chunking", () => {
  assert.equal(htmlEscape("<b>&"), "&lt;b&gt;&amp;");
  const text = Array.from({ length: 500 }, (_, i) => `line ${i}`).join("\n");
  const chunks = chunkText(text, 3900);
  assert.ok(chunks.length > 1 && chunks.every((c) => c.length <= 3900));
  assert.deepEqual(chunkText("short"), ["short"]);
});

test("random local part format", () => {
  for (let i = 0; i < 50; i++) {
    assert.match(randomLocalPart(), /^[a-z]+-[a-z]+-\d{3}$/);
  }
});

test("failover decision", () => {
  const base = { now: 1000, threshold: 90 };
  assert.equal(failoverDecision({ ...base, heartbeatAt: 950, mode: "primary" }), "idle");
  assert.equal(failoverDecision({ ...base, heartbeatAt: 900, mode: "primary" }), "takeover");
  assert.equal(failoverDecision({ ...base, heartbeatAt: undefined, mode: undefined }), "takeover");
  assert.equal(failoverDecision({ ...base, heartbeatAt: 900, mode: "worker" }), "notify");
  assert.equal(failoverDecision({ ...base, heartbeatAt: 990, mode: "worker" }), "handback_state");
});

test("merge last notified", () => {
  assert.equal(mergeLastNotified("7", 100), 7);
  assert.equal(mergeLastNotified(undefined, 100), 100);
  assert.equal(mergeLastNotified("", 0), 0);
});

test("parse plain and Persian base64 email", () => {
  const raw = [
    "From: sender@example.com",
    "To: x@crystalsa.indevs.in",
    `Subject: =?utf-8?b?${b64("سلام دنیا")}?=`,
    "MIME-Version: 1.0",
    "Content-Type: text/plain; charset=utf-8",
    "Content-Transfer-Encoding: base64",
    "",
    b64("این یک ایمیل آزمایشی است."),
  ].join("\r\n");
  const p = parseEmail(raw);
  assert.equal(p.subject, "سلام دنیا");
  assert.ok(p.text.includes("این یک ایمیل آزمایشی است."));
  assert.ok(p.preview.includes("ایمیل"));
});

test("parse quoted-printable and html fallback", () => {
  const qp = [
    "From: a@example.com", "To: x@crystalsa.ir", "Subject: QP",
    "Content-Type: text/plain; charset=utf-8",
    "Content-Transfer-Encoding: quoted-printable", "",
    "=D8=B3=D9=84=D8=A7=D9=85", // سلام
  ].join("\r\n");
  assert.ok(parseEmail(qp).text.includes("سلام"));

  const htmlOnly = [
    "From: b@example.com", "To: x@crystalsa.ir", "Subject: HTML",
    "Content-Type: text/html; charset=utf-8", "",
    "<html><body><p>First&nbsp;paragraph</p><script>alert(1)</script></body></html>",
  ].join("\r\n");
  const p = parseEmail(htmlOnly);
  assert.ok(p.text.includes("First"));
  assert.ok(!p.text.includes("alert"));
});

test("parse attachment listing and formatEmail", () => {
  const raw = [
    "From: carol@example.com", "To: x@crystalsa.ir", "Subject: With file",
    "MIME-Version: 1.0",
    'Content-Type: multipart/mixed; boundary="BOUND"', "",
    "--BOUND", "Content-Type: text/plain; charset=utf-8", "", "See attached.",
    "--BOUND", 'Content-Type: application/pdf; name="report.pdf"',
    'Content-Disposition: attachment; filename="report.pdf"',
    "Content-Transfer-Encoding: base64", "",
    b64("hello world"), // 11 bytes
    "--BOUND--", "",
  ].join("\r\n");
  const p = parseEmail(raw);
  assert.ok(p.text.includes("See attached."));
  assert.equal(p.attachments.length, 1);
  assert.equal(p.attachments[0].name, "report.pdf");
  assert.equal(p.attachments[0].size, 11);
  assert.ok(p.attachments[0].data instanceof Uint8Array);
  assert.equal(new TextDecoder().decode(p.attachments[0].data), "hello world");
  const formatted = formatEmail({
    subject: "With file", sender: "carol@example.com",
    recipient: "x@crystalsa.ir", received_at: "2026-01-01", raw_text: raw,
  });
  assert.ok(formatted.includes("report.pdf"));
  assert.ok(formatted.includes("11 B"));
});

test("encoded words and rule helpers", () => {
  assert.equal(decodeEncodedWords("=?utf-8?q?=D8=B3=D9=84=D8=A7=D9=85?="), "سلام");
  assert.equal(decodeEncodedWords(`=?utf-8?b?${b64("سلام دنیا")} ?=`), "سلام دنیا");
  const rule = {
    name: "tg-bot:swift-falcon-123@crystalsa.ir",
    matchers: [{ type: "literal", field: "to", value: "swift-falcon-123@crystalsa.ir" }],
    actions: [{ type: "worker", value: ["crystalsa-mail-bridge"] }],
  };
  assert.equal(isBotRule(rule, "crystalsa-mail-bridge"), true);
  assert.equal(ruleAddress(rule), "swift-falcon-123@crystalsa.ir");
  assert.equal(isBotRule({ name: "manual", actions: [{ type: "forward", value: ["a@b.c"] }] },
    "crystalsa-mail-bridge"), false);
});

test("empty and garbage never throw", () => {
  assert.equal(parseEmail("").text, "");
  assert.equal(typeof parseEmail("not an email at all").text, "string");
});

test("inbox address merge: union, counts, deleted recipient, sort", () => {
  const entries = mergeInboxAddresses(
    ["zeta@crystalsa.ir", "alpha@crystalsa.ir", "busy@crystalsa.ir"],
    [{ recipient: "busy@crystalsa.ir", c: 3, m: 10, u: 2 },
     { recipient: "deleted@crystalsa.ir", c: 1, m: 20 },
     { recipient: "old@crystalsa.ir", c: 5, m: 5 },
     { recipient: "not an address", c: 9, m: 99 }]);
  assert.deepEqual(entries.map((e) => [e.address, e.count]), [
    ["deleted@crystalsa.ir", 1],
    ["busy@crystalsa.ir", 3],
    ["old@crystalsa.ir", 5],
    ["alpha@crystalsa.ir", 0],
    ["zeta@crystalsa.ir", 0],
  ]);
  assert.equal(entries.find((e) => e.address === "busy@crystalsa.ir").unread, 2);
  assert.equal(entries.find((e) => e.address === "alpha@crystalsa.ir").unread, 0);
  assert.equal(validAddress("a.b-1@crystalsa.indevs.in"), true);
  for (const bad of ["", "no-at", "a b@x.ir", "a@x ir", "'a@x.ir", null]) {
    assert.equal(validAddress(bad), false, String(bad));
  }
});

test("fa digits, pagination clamp, delete word", () => {
  assert.equal(faDigits(3), "۳");
  assert.equal(`${faDigits(3)} از ${faDigits(10)}`, "۳ از ۱۰");
  assert.deepEqual(paginate(0, 1), { page: 1, totalPages: 1, offset: 0 });
  assert.deepEqual(paginate(6, 2), { page: 2, totalPages: 2, offset: 5 });
  assert.deepEqual(paginate(50, 3), { page: 3, totalPages: 10, offset: 10 });
  assert.deepEqual(paginate(50, 99), { page: 10, totalPages: 10, offset: 45 });
  assert.deepEqual(paginate(50, 0), { page: 1, totalPages: 10, offset: 0 });
  for (const good of ["حذف", " حذف ", "حذف کن"]) assert.equal(isDeleteWord(good), true, good);
  for (const bad of ["", "حذفش کن", "delete", "/start", null]) {
    assert.equal(isDeleteWord(bad), false, String(bad));
  }
});

test("fa datetime line (Jalali, Tehran)", () => {
  assert.equal(faDatetimeLine("2026-12-16T18:03:00Z"),
    "📅 چهارشنبه ۲۵ آذر ۱۴۰۵ - ساعت ۲۱:۳۳ تهران");
  assert.equal(faDatetimeLine("2026-03-20T20:30:00Z"),
    "📅 شنبه ۱ فروردین ۱۴۰۵ - ساعت ۰۰:۰۰ تهران");
  assert.equal(faDatetimeLine("bad"), "");
  assert.equal(faDatetimeLine(""), "");
});

test("email HTML to rich HTML", () => {
  const out = emailHtmlToRich(
    "<html><head><style>x{}</style><script>alert(1)</" + "script></head>" +
    '<body><h1>سلام</h1><p>متن <b>مهم</b> و <a href="https://example.com">لینک</a> و ' +
    '<a href="javascript:evil()">بد</a></p><div>خط دوم</div>' +
    '<img src="https://tracker.example/p.gif" alt="لوگو"></body></html>');
  assert.ok(out.includes("<h1>سلام</h1>"));
  assert.ok(out.includes('<a href="https://example.com">لینک</a>'));
  assert.ok(!out.includes("javascript:"));
  assert.ok(!out.includes("alert"));
  assert.ok(out.includes('<a href="https://tracker.example/p.gif">🖼️ لوگو</a>'));
  assert.ok(!out.includes("<img"));
  assert.equal(emailHtmlToRich(""), "");
  assert.equal(emailHtmlToRich("<p>بدون بستن <b>بولد"), "<p>بدون بستن <b>بولد</b></p>");
  const raw = "From: a@b.c\r\nSubject: T\r\nContent-Type: text/html\r\n\r\n<p>بدنه</p>";
  assert.ok(formatEmailRich({ raw_text: raw, received_at: "2026-12-16T18:03:00Z" })
    .includes("۲۵ آذر ۱۴۰۵"));
});

test("browser view url signature matches main.py", async () => {
  const cfg = { botToken: "TESTTOKEN", backupWorkerUrl: "https://example.workers.dev" };
  assert.equal(await viewUrl(cfg, 13, 1799999999),
    "https://example.workers.dev/view/13?exp=1799999999&sig=" +
    "3cc35096cced5caa93f388d095ca1b807688cc798d99906c129832a52bdee9fb");
  const raw = "From: a@b.c\r\nSubject: T\r\nContent-Type: text/html\r\n\r\n" +
    '<h1>سلام</h1><img src="https://tracker.example/p.gif" alt="لوگو">';
  const page = renderViewPage({ raw_text: raw, received_at: "2026-12-16T18:03:00Z" });
  assert.ok(page.includes("data-blocked-src"));
  assert.ok(page.includes('sandbox="allow-popups'));
  assert.ok(page.includes("۲۵ آذر ۱۴۰۵"));
  assert.ok(page.includes("حالت گوشی") && page.includes("حالت دسکتاپ"));
});

test("validLocalPart (custom address names)", () => {
  for (const good of ["ab", "shop", "my.mail-1", "a_b", "x9", "a".repeat(30)]) {
    assert.equal(validLocalPart(good), true, good);
  }
  for (const bad of ["a", "", "a".repeat(31), "-abc", "abc-", ".abc", "abc.",
                     "Abc", "a b", "a@b", "سلام", "postmaster", "admin",
                     "abuse", "webmaster", "hostmaster", null]) {
    assert.equal(validLocalPart(bad), false, String(bad));
  }
});

test("emailKeyboard star/attachment rows", async () => {
  const cfg = { botToken: "TESTTOKEN", backupWorkerUrl: "https://example.workers.dev" };
  const plain = await emailKeyboard(cfg, 5, false, false);
  assert.deepEqual(plain.map((r) => r[0].text),
    ["🌐 مشاهده در مرورگر", "🌐 ترجمه به فارسی", "⭐ ستاره‌دار کن",
     "🚫 مسدود کردن فرستنده", "⬅️ بازگشت"]);
  assert.equal(plain[1][0].callback_data, "tr:5");
  assert.equal(plain[2][0].callback_data, "star:5");
  const full = await emailKeyboard(cfg, 5, true, true);
  assert.deepEqual(full.map((r) => r[0].text),
    ["🌐 مشاهده در مرورگر", "🌐 ترجمه به فارسی", "☆ حذف ستاره",
     "🚫 مسدود کردن فرستنده", "📎 دانلود پیوست‌ها", "⬅️ بازگشت"]);
  assert.equal(full[4][0].callback_data, "att:5");
  const rich = await emailKeyboard(cfg, 5, false, false, "123456",
    "shop@crystalsa.ir", true);
  assert.deepEqual(rich.map((r) => r[0].text),
    ["🌐 مشاهده در مرورگر", "🌐 ترجمه به فارسی", "📋 کپی کد تایید",
     "📋 کپی آدرس من",
     "⭐ ستاره‌دار کن", "✅ رفع مسدودی فرستنده", "⬅️ بازگشت"]);
  assert.equal(rich[2][0].copy_text.text, "123456");
  assert.equal(rich[3][0].copy_text.text, "shop@crystalsa.ir");
  assert.equal(rich[5][0].callback_data, "blk:5");
  assert.equal(sanitizeFilename("../../etc/passwd"), ".._.._etc_passwd");
  assert.equal(sanitizeFilename("a\\b.pdf"), "a_b.pdf");
  assert.equal(sanitizeFilename(""), "attachment");
});

test("blockRemoteImages: srcset, poster, meta refresh, css url", () => {
  const out = blockRemoteImages(
    '<img srcset="https://x/a.png 1x, https://x/b.png 2x">' +
    '<source srcset="https://x/c.png"><source src="https://x/v.mp4">' +
    '<video poster="https://x/p.jpg"></video>' +
    '<meta http-equiv="refresh" content="0;url=https://evil.example">' +
    '<style>.a{background:url(https://x/bg.png)}</style>' +
    '<div style="background:url(\'https://x/d.png\')"></div>' +
    '<img src="data:image/png;base64,AA">');
  assert.ok(!out.includes(' srcset="https://'));
  assert.ok(out.includes("data-blocked-srcset"));
  assert.ok(out.includes("data-blocked-poster"));
  assert.ok(!out.includes("refresh"));
  assert.ok(!out.includes("url(https://"));
  assert.ok(out.includes("background:none"));
  assert.ok(out.includes('src="data:image/png;base64,AA"')); // data: kept
});

test("chunkText/truncateText never split entity or surrogate", () => {
  const chunks = chunkText("x".repeat(3897) + "&amp;" + "y".repeat(100));
  assert.ok(chunks[0].endsWith("x") && chunks[1].startsWith("&amp;"));
  const emoji = chunkText("x".repeat(3899) + "\u{1F600}" + "y".repeat(100));
  assert.equal(emoji[0].length, 3899);
  assert.ok(emoji[1].startsWith("\u{1F600}"));
  assert.equal(truncateText("ab\u{1F600}cd", 3), "ab…");
  assert.equal(truncateText("short", 10), "short");
});

test("invalid numeric entities do not crash rich conversion", () => {
  assert.equal(emailHtmlToRich("<p>&#999999999; &#xD800; ok</p>"), "<p> ok</p>");
});

test("wispbyteDaysLeft cycle days", () => {
  const anchor = 1_700_000_000;
  const day = 86400;
  assert.equal(wispbyteDaysLeft(anchor, anchor + 5 * day), 9);   // normal day
  assert.equal(wispbyteDaysLeft(anchor, anchor + 12 * day), 2);  // two days left
  assert.equal(wispbyteDaysLeft(anchor, anchor + 13 * day), 1);  // one day left
  assert.equal(wispbyteDaysLeft(anchor, anchor + 14 * day), 0);  // last day
  assert.equal(wispbyteDaysLeft(anchor, anchor + 26 * day), 2);  // next cycle
  assert.equal(wispbyteDaysLeft("", anchor), null);
  assert.equal(wispbyteDaysLeft(null, anchor), null);
  assert.deepEqual(decodeCallback("wisp_ok"), { action: "wisp_ok", args: [] });
});

test("extractOtpCode english, persian, none, year", () => {
  assert.equal(extractOtpCode("Your verification code is 482913", ""), "482913");
  assert.equal(extractOtpCode("", "Your OTP: 7712. Do not share."), "7712");
  assert.equal(extractOtpCode("کد تایید شما", "کد تایید: ۴۸۲۹۱۳"), "482913");
  assert.equal(extractOtpCode("رمز یکبار مصرف ۹۹۱۱", ""), "9911");
  assert.equal(extractOtpCode("123456 is your code", ""), "123456");
  assert.equal(extractOtpCode("Meeting notes", "See you at the office tomorrow."), "");
  assert.equal(extractOtpCode("Report 2026", "Annual report for 2026 is ready."), "");
  assert.equal(extractOtpCode("Order shipped", "Tracking number 123456789012"), "");
  assert.deepEqual(decodeCallback("blk:7"), { action: "toggle_block", args: [7] });
  assert.equal(senderKey("Shop <NoReply@Example.COM>"), "noreply@example.com");
  assert.equal(senderKey("plain@example.com"), "plain@example.com");
});

test("expiry, bulk, read-all and stats callbacks", () => {
  assert.deepEqual(decodeCallback("exp:1:0"),
    { action: "expiry_random", args: [1, 0] });
  assert.deepEqual(decodeCallback("exp:0:720"),
    { action: "expiry_random", args: [0, 720] });
  assert.deepEqual(decodeCallback("expc:1:24"),
    { action: "expiry_custom", args: [1, 24] });
  assert.equal(decodeCallback("exp:0:5").action, "unknown");
  assert.deepEqual(decodeCallback("bulkdel:Shop@Crystalsa.IR"),
    { action: "bulk_delete_ask", args: ["shop@crystalsa.ir"] });
  assert.deepEqual(decodeCallback("bulkdely:a@b.ir"),
    { action: "bulk_delete_yes", args: ["a@b.ir"] });
  assert.deepEqual(decodeCallback("readall:a@b.ir"),
    { action: "read_all", args: ["a@b.ir"] });
  assert.equal(decodeCallback("bulkdel:not-an-address").action, "unknown");
  assert.deepEqual(decodeCallback("stats"), { action: "stats", args: [] });
});

test("parsePendingCustomName: domain lock and 600s expiry", () => {
  const now = 1_800_000_000;
  assert.equal(parsePendingCustomName(`shop|1|${now - 599}`, 1, now), "shop");
  assert.equal(parsePendingCustomName(`shop|1|${now - 600}`, 1, now), "");
  assert.equal(parsePendingCustomName(`shop|1|${now}`, 0, now), "");
  assert.equal(parsePendingCustomName(`shop|1|${now + 5}`, 1, now), "");
  assert.equal(parsePendingCustomName("shop", 1, now), ""); // legacy format
  assert.equal(parsePendingCustomName(`-bad|0|${now}`, 0, now), "");
  assert.equal(parsePendingCustomName(`shop|x|${now}`, 0, now), "");
  assert.equal(parsePendingCustomName("", 0, now), "");
  assert.equal(parsePendingCustomName(null, 0, now), "");
});

function mockDb({ state = {}, addressCount = 0, recipients = [] } = {}) {
  const queries = [];
  const inserts = [];
  const db = {
    prepare(sql) {
      queries.push(sql);
      let binds = [];
      const stmt = {
        bind(...args) { binds = args; return stmt; },
        async run() {
          if (sql.startsWith("INSERT INTO bot_state")) state[binds[0]] = binds[1];
          if (sql.startsWith("INSERT OR IGNORE INTO addresses")) inserts.push(binds[0]);
          return { meta: { changes: 1 } };
        },
        async first() {
          if (sql.includes("FROM bot_state")) {
            return binds[0] in state ? { value: state[binds[0]] } : null;
          }
          if (sql.includes("COUNT(*) AS c FROM addresses")) return { c: addressCount };
          return null;
        },
        async all() {
          if (sql.startsWith("PRAGMA")) return { results: [{ name: "expires_at" }] };
          if (sql.includes("DISTINCT lower(recipient)")) {
            return { results: recipients.map((r) => ({ r })) };
          }
          return { results: [] };
        },
      };
      return stmt;
    },
    async batch(stmts) {
      const out = [];
      for (const stmt of stmts) out.push(await stmt.run());
      return out;
    },
  };
  return { env: { DB: db }, state, queries, inserts };
}

test("ensureAddresses: imported flag stops resurrection", async () => {
  // Flag set + empty table: no re-import of old recipients.
  let mod = await import("./src/index.js?ensure=flag-set");
  let m = mockDb({ state: { addresses_imported: "1" }, recipients: ["old@x.ir"] });
  await mod.ensureAddresses(m.env, { domains: [] });
  assert.deepEqual(m.inserts, []);
  assert.ok(!m.queries.some((q) => q.includes("DISTINCT")));

  // No flag + non-empty table: set flag, no import.
  mod = await import("./src/index.js?ensure=nonempty");
  m = mockDb({ addressCount: 2, recipients: ["old@x.ir"] });
  await mod.ensureAddresses(m.env, { domains: [] });
  assert.equal(m.state.addresses_imported, "1");
  assert.deepEqual(m.inserts, []);

  // No flag + empty table: one-time import, then flag set.
  mod = await import("./src/index.js?ensure=import");
  m = mockDb({ recipients: ["old@x.ir"] });
  await mod.ensureAddresses(m.env, { domains: [] });
  assert.deepEqual(m.inserts, ["old@x.ir"]);
  assert.equal(m.state.addresses_imported, "1");
});

test("formatStatsRich builds tables with Persian digits", () => {
  const html = formatStatsRich({
    total: 13, unread: 2, starred: 1, addresses: 3,
    today: 4, week: 5, month: 6,
    domains: [{ d: "crystalsa.ir", c: 7 }],
    senders: [{ sender: "a@example.com", c: 3 }],
  });
  assert.match(html, /<h2>📊 آمار ربات ایمیل<\/h2>/);
  assert.match(html, /<table>/);
  assert.match(html, /۱۳/);
  assert.match(html, /crystalsa\.ir/);
  assert.match(html, /a@example\.com/);
});

test("AI callbacks decode", () => {
  assert.deepEqual(decodeCallback("ai"), { action: "ai", args: [] });
  assert.deepEqual(decodeCallback("aiadd"), { action: "aiadd", args: [] });
  assert.deepEqual(decodeCallback("aimodel:3"), { action: "ai_model", args: [3] });
  assert.deepEqual(decodeCallback("aidflt:3"), { action: "ai_default", args: [3] });
  assert.deepEqual(decodeCallback("aitest:3"), { action: "ai_test", args: [3] });
  assert.deepEqual(decodeCallback("aidel:3"), { action: "ai_delete_ask", args: [3] });
  assert.deepEqual(decodeCallback("aidely:3"), { action: "ai_delete_yes", args: [3] });
  assert.deepEqual(decodeCallback("tr:42"), { action: "translate", args: [42] });
  assert.deepEqual(decodeCallback("aipick:0"), { action: "ai_pick", args: [0] });
  assert.deepEqual(decodeCallback("aipick:29"), { action: "ai_pick", args: [29] });
  assert.deepEqual(decodeCallback("aiman"), { action: "ai_manual", args: [] });
  for (const bad of ["ai:1", "aiadd:2", "aimodel:0", "aimodel:x", "aidflt:",
                     "aitest:-1", "aidel:0", "aidely:x", "tr:0", "tr:", "tr:x",
                     "aipick:-1", "aipick:x", "aipick:", "aiman:1"]) {
    assert.equal(decodeCallback(bad).action, "unknown", bad);
  }
});

test("AI pure helpers", () => {
  assert.equal(normalizeAiBaseUrl("https://api.example.com/v1/"),
    "https://api.example.com/v1");
  assert.equal(normalizeAiBaseUrl(" https://api.example.com/v1/// "),
    "https://api.example.com/v1");
  assert.equal(normalizeAiBaseUrl("http://api.example.com/v1"), "");
  assert.equal(normalizeAiBaseUrl("api.example.com"), "");
  assert.equal(normalizeAiBaseUrl(""), "");
  assert.equal(aiContentText(" سلام "), "سلام");
  assert.equal(aiContentText([{ text: "س" }, { text: "لام" }, {}]), "سلام");
  assert.equal(aiContentText(null), "");
  const ordered = orderAiModels([
    { id: 2, is_default: 0 }, { id: 1, is_default: 0 }, { id: 3, is_default: 1 }]);
  assert.deepEqual(ordered.map((m) => m.id), [3, 1, 2]);
  const rich = formatAiModelsRich([
    { id: 1, name: "DeepSeek", model_id: "ds-v3", is_default: 1 }]);
  assert.match(rich, /<h2>🤖 هوش مصنوعی<\/h2>/);
  assert.match(rich, /⭐/);
  assert.match(rich, /DeepSeek/);
  assert.match(formatAiModelsRich([]), /هنوز مدلی اضافه نشده/);
  assert.match(formatAiAnswerRich("🌐 ترجمه", "متن <b>تست</b>"),
    /&lt;b&gt;/);
  const ctx = buildEmailAiContext(
    { subject: "S", sender: "a@x.ir", recipient: "b@x.ir",
      received_at: "2026-12-22T00:00:00Z" },
    { subject: "S", sender: "a@x.ir", recipient: "b@x.ir",
      text: "x".repeat(20000) });
  assert.ok(ctx.includes("موضوع: S"));
  assert.ok(ctx.length < 12500);
});

test("parseAiModelIds caps at 30 and dedupes", () => {
  assert.deepEqual(parseAiModelIds({ data: [{ id: "a" }, { id: " b " },
    { id: "a" }, {}, { id: "" }] }), ["a", "b"]);
  assert.deepEqual(parseAiModelIds({}), []);
  assert.deepEqual(parseAiModelIds(null), []);
  const many = { data: Array.from({ length: 40 }, (_, i) => ({ id: "m" + i })) };
  assert.equal(parseAiModelIds(many).length, 30);
});
