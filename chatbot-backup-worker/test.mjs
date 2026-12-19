// Unit tests for the chatbot backup Worker. Run: node test.mjs
import assert from "node:assert/strict";
import {
  acquireUserLock, CB, callbackBytes, capabilityOutcome, chacha20,
  claimRequest, claimUpdate, clampFailoverThreshold, clampPage,
  clampRetryAfter, classicAnswerChunks, classifyError,
  createSseParser,
  decryptSecret, encryptSecret, estimatePct, extractPdfText,
  failoverDecision, firstCandidate, IMAGE_GEN_TIMEOUT_MS,
  isExtractableDocument, isSensitivePending, isTextLike, markdownToClassic,
  markdownToRich, mdSafe, needsSummary, orderCandidates, parseDesired,
  pendingExpired,
  PROGRESS_DEADLINE_MS, progressBar, releaseUserLock, sanitizeCronError,
  selectSummaryBatch, streamDeltaText, streamEventError, streamHasActivity,
  telegramSecretToken, TG_TIMEOUT_MS, translateCallback, truncateDisplay,
  usageTokens, voiceFormat,
} from "./src/index.js";

let passed = 0;
async function test(name, fn) {
  await fn();
  passed++;
  console.log(`ok - ${name}`);
}

const hex = (bytes) => [...bytes].map((b) => b.toString(16).padStart(2, "0")).join("");

await test("switch timeout is 60s for all models (parity with primary)", () => {
  assert.equal(PROGRESS_DEADLINE_MS, 60000);
});

// --------------------------------------------------------------- crypto
await test("chacha20 zero key/nonce keystream vector (shared with Python)", () => {
  const key = new Uint8Array(32);
  const nonce = new Uint8Array(12);
  const out = chacha20(key, nonce, new Uint8Array(64), 0);
  assert.equal(hex(out),
    "76b8e0ada0f13d90405d6ae55386bd28bdd219b8a08ded1aa836efcc8b770dc7" +
    "da41597c5157488d7724e03fb8d84a376a43b8f41518a11cc387b669b2ee6586");
});

await test("chacha20 RFC 8439 block vector (counter 1)", () => {
  const key = new Uint8Array([...Array(32).keys()]);
  const nonce = new Uint8Array([0, 0, 0, 0, 0, 0, 0, 0x4a, 0, 0, 0, 0]);
  const plain = new TextEncoder().encode(
    "Ladies and Gentlemen of the class of '99: If I could offer you only one tip for the future, sunscreen would be it.");
  const out = chacha20(key, nonce, plain, 1);
  assert.equal(hex(out.slice(0, 16)), "6e2e359a2568f98041ba0728dd0d6981");
});

await test("encrypt/decrypt roundtrip with fixed nonce is deterministic", async () => {
  const nonce = new Uint8Array(12).fill(7);
  const a = await encryptSecret("material-x", "sk-test-key-123", nonce);
  const b = await encryptSecret("material-x", "sk-test-key-123", nonce);
  assert.equal(a, b);
  assert.match(a, /^v1\.[A-Za-z0-9+/=]+\.[A-Za-z0-9+/=]+\.[A-Za-z0-9+/=]+$/);
  assert.equal(await decryptSecret("material-x", a), "sk-test-key-123");
});

await test("decrypt rejects tampered ciphertext and wrong material", async () => {
  const stored = await encryptSecret("material-x", "secret-value");
  const parts = stored.split(".");
  parts[2] = (parts[2][0] === "A" ? "B" : "A") + parts[2].slice(1);
  await assert.rejects(() => decryptSecret("material-x", parts.join(".")));
  await assert.rejects(() => decryptSecret("other-material", stored));
  await assert.rejects(() => decryptSecret("material-x", "garbage"));
});

// ------------------------------------------------------------ candidates
const models = [
  { id: 1, priority: 2, enabled: 1, provider_enabled: 1, cooldown_until: 0,
    cap_text: 1, cap_image: 0, cap_voice: 1 },
  { id: 2, priority: 1, enabled: 1, provider_enabled: 1, cooldown_until: 0,
    cap_text: 1, cap_image: 1, cap_voice: 0 },
  { id: 3, priority: 3, enabled: 0, provider_enabled: 1, cooldown_until: 0,
    cap_text: 1, cap_image: 1, cap_voice: 1 },
  { id: 4, priority: 4, enabled: 1, provider_enabled: 0, cooldown_until: 0,
    cap_text: 1, cap_image: 1, cap_voice: 1 },
];

await test("auto order is priority order, disabled skipped", () => {
  const { ordered, ready } = orderCandidates(models, { mode: "auto" }, { nowSec: 100 });
  assert.deepEqual(ordered.map((m) => m.id), [2, 1]);
  assert.deepEqual(ready.map((m) => m.id), [2, 1]);
});

await test("manual order puts selected first", () => {
  const user = { mode: "manual", selected_model_id: 1 };
  const { ordered } = orderCandidates(models, user, { nowSec: 100 });
  assert.deepEqual(ordered.map((m) => m.id), [1, 2]);
  assert.equal(firstCandidate(models, user).id, 1);
});

await test("capability filtering for media", () => {
  const { ordered } = orderCandidates(models, { mode: "auto" },
    { cap: "image", nowSec: 100 });
  assert.deepEqual(ordered.map((m) => m.id), [2]);
  const voice = orderCandidates(models, { mode: "auto" },
    { cap: "voice", nowSec: 100 });
  assert.deepEqual(voice.ordered.map((m) => m.id), [1]);
});

await test("cooldown models are not ready; earliest reported", () => {
  const cooled = models.map((m) => ({ ...m, cooldown_until: m.id === 2 ? 500 : 300 }));
  const { ready, earliestCooldown } = orderCandidates(cooled, { mode: "auto" },
    { nowSec: 100 });
  assert.deepEqual(ready, []);
  assert.equal(earliestCooldown, 300);
  const mixed = orderCandidates(
    models.map((m) => ({ ...m, cooldown_until: m.id === 2 ? 500 : 0 })),
    { mode: "auto" }, { nowSec: 100 });
  assert.deepEqual(mixed.ready.map((m) => m.id), [1]);
});

// ------------------------------------------------------------- classify
await test("error classification and cooldowns", () => {
  assert.deepEqual(classifyError(429, "rate limit", 120),
    { kind: "quota", cooldownSec: 120 });
  assert.equal(classifyError(429, "").cooldownSec, 1800);
  assert.equal(classifyError(401, "").cooldownSec, 86400);
  assert.equal(classifyError(404, "model not found").kind, "notfound");
  assert.equal(classifyError(0, "timeout: no progress").cooldownSec, 300);
  assert.equal(classifyError(500, "boom").kind, "server");
  assert.equal(classifyError(0, "empty response").kind, "empty");
});

// ------------------------------------------------------------- callbacks
await test("all callback data fits 64 bytes with large ids", () => {
  const big = 9999999999;
  const samples = [
    CB.home, CB.newConv, CB.cancel, CB.noop, CB.stats, CB.profile,
    CB.settings, CB.imageGen, CB.models, CB.addProvider, CB.addUser,
    CB.selectAuto, CB.convList(99), CB.convOpen(big), CB.convRename(big),
    CB.convDel(big), CB.convDelYes(big), CB.providers(99), CB.provider(big),
    CB.providerToggle(big), CB.providerKey(big), CB.providerBase(big),
    CB.providerModels(big), CB.providerDel(big), CB.providerDelYes(big),
    CB.provModelsPage(big, 99), CB.provModelToggle(big, 99),
    CB.provModelsDone(big), CB.provManual(big), CB.modelsList(99),
    CB.model(big), CB.modelToggle(big), CB.modelUp(big), CB.modelDown(big),
    CB.modelCap(big, "ig"), CB.modelTest(big), CB.modelTestGen(big),
    CB.modelTestGenYes(big), CB.modelRename(big), CB.modelDel(big),
    CB.modelDelYes(big), CB.users(99), CB.user(big), CB.userToggle(big),
    CB.userManual(big), CB.userDel(big), CB.userDelYes(big),
    CB.selectList(99), CB.selectModel(big), CB.retry(big),
    CB.mediaSwitch(big), CB.mediaCancel(big),
  ];
  for (const s of samples) assert.ok(callbackBytes(s) <= 64, s);
});

// ------------------------------------------------------------------ rich
await test("markdown to rich escapes html and formats", () => {
  const rich = markdownToRich(
    "# عنوان\n\nمتن **پررنگ** و <script>alert(1)</script> و `code`\n\n- یک\n- دو\n\n```js\nconst x = 1 < 2;\n```\n\n[لینک](https://example.com)");
  assert.ok(rich.includes("<h1>عنوان</h1>"));
  assert.ok(rich.includes("<b>پررنگ</b>"));
  assert.ok(rich.includes("&lt;script&gt;"));
  assert.ok(!rich.includes("<script>"));
  assert.ok(rich.includes("<code>code</code>"));
  assert.ok(rich.includes("<ul><li>یک</li><li>دو</li></ul>"));
  assert.ok(rich.includes("const x = 1 &lt; 2;"));
  assert.ok(rich.includes('<a href="https://example.com">لینک</a>'));
});

await test("classic fallback escapes too", () => {
  const classic = markdownToClassic("**سلام** <b>دنیا</b>");
  assert.ok(classic.includes("<b>سلام</b>"));
  assert.ok(classic.includes("&lt;b&gt;"));
});

// --------------------------------------------------------------- misc pure
await test("pending expiry and summary threshold", () => {
  assert.equal(pendingExpired(100, 200), true);
  assert.equal(pendingExpired(300, 200), false);
  assert.equal(pendingExpired(0, 200), true);
  assert.equal(needsSummary(41, 10), true);
  assert.equal(needsSummary(10, 30001), true);
  assert.equal(needsSummary(40, 30000), false);
});

await test("progress estimate caps at 95", () => {
  assert.equal(estimatePct(0, 15000), 1);
  assert.equal(estimatePct(7500, 15000), 50);
  assert.equal(estimatePct(999999, 15000), 95);
  assert.equal(progressBar(50), "█████░░░░░");
  assert.equal(progressBar(100).length, 10);
});

await test("failover decision", () => {
  assert.equal(failoverDecision(
    { now: 1000, heartbeatAt: 100, mode: "primary", threshold: 90 }), "takeover");
  assert.equal(failoverDecision(
    { now: 1000, heartbeatAt: 100, mode: "backup", threshold: 90 }), "reassert");
  assert.equal(failoverDecision(
    { now: 1000, heartbeatAt: 990, mode: "backup", threshold: 90 }), "handback_wait");
  assert.equal(failoverDecision(
    { now: 1000, heartbeatAt: null, mode: "primary", threshold: 90 }), "takeover");
});

await test("sse parser and delta/usage extraction", () => {
  const parser = createSseParser();
  let events = parser.push('data: {"choices":[{"delta":{"content":"سل"}}]}\n\nda');
  events = events.concat(parser.push(
    'ta: {"choices":[{"delta":{"content":"ام"}}],"usage":{"total_tokens":42}}\n\ndata: [DONE]\n'));
  assert.equal(events.map(streamDeltaText).join(""), "سلام");
  assert.equal(usageTokens(events[1].usage), 42);
  assert.equal(usageTokens({ prompt_tokens: 3, completion_tokens: 4 }), 7);
});

await test("media helpers", () => {
  assert.equal(isTextLike("a.py", ""), true);
  assert.equal(isTextLike("a.bin", "application/octet-stream"), false);
  assert.equal(isTextLike("x", "text/plain"), true);
  assert.equal(voiceFormat("audio/ogg"), "ogg");
  assert.equal(voiceFormat("audio/wav"), "wav");
  assert.equal(voiceFormat("audio/mpeg"), "mp3");
});

await test("pdf text extraction from uncompressed stream", async () => {
  const pdf = new TextEncoder().encode(
    "%PDF-1.4\n1 0 obj\nstream\nBT (Hello PDF) Tj [(wor) 10 (ld)] TJ ET\nendstream\nendobj");
  const text = await extractPdfText(pdf);
  assert.ok(text.includes("Hello PDF"));
  assert.ok(text.includes("wor"));
});


await test("shared crypto vector matches Python primary exactly", async () => {
  const nonce = new Uint8Array([...Array(12).keys()]);
  const stored = await encryptSecret("test-material", "sk-test-123", nonce);
  assert.equal(stored,
    "v1.AAECAwQFBgcICQoL.6UsE8mfoWsI7Krg=.9Az+rMKrJS+CPOEZ/bzRLEg8rcYjavWBmValLqU/cJo=");
  assert.equal(await decryptSecret("test-material", stored), "sk-test-123");
});

await test("callback builders match the shared contract", () => {
  assert.equal(CB.home, "home");
  assert.equal(CB.newConv, "newconv");
  assert.equal(CB.convList(2), "convs:2");
  assert.equal(CB.convOpen(5), "conv:o:5");
  assert.equal(CB.convDelYes(5), "conv:dy:5");
  assert.equal(CB.modelsList(1), "models:1");
  assert.equal(CB.model(7), "model:7");
  assert.equal(CB.modelCap(7, "tx"), "model:cap:7:tx");
  assert.equal(CB.modelTestGenYes(7), "model:igty:7");
  assert.equal(CB.providers(0), "providers:0");
  assert.equal(CB.provider(3), "prov:3");
  assert.equal(CB.addProvider, "prov:add");
  assert.equal(CB.providerModels(3), "prov:models:3");
  assert.equal(CB.provModelToggle(3, 4), "pm:t:3:4");
  assert.equal(CB.provModelsPage(3, 1), "pm:p:3:1");
  assert.equal(CB.provModelsDone(3), "pm:ok:3");
  assert.equal(CB.users(0), "users:0");
  assert.equal(CB.user(123), "user:123");
  assert.equal(CB.addUser, "user:add");
  assert.equal(CB.userManual(123), "user:am:123");
  assert.equal(CB.selectList(0), "selmodel:0");
  assert.equal(CB.selectAuto, "sel:auto");
  assert.equal(CB.selectModel(9), "sel:9");
  assert.equal(CB.imageGen, "imggen");
  assert.equal(CB.retry(11), "retry:11");
  assert.equal(CB.mediaSwitch(11), "media:go:11");
  assert.equal(CB.mediaCancel(11), "media:cancel:11");
  assert.equal(CB.stats, "stats");
  assert.equal(CB.profile, "profile");
  assert.equal(CB.settings, "settings");
  assert.equal(CB.cancel, "cancel");
  assert.equal(CB.noop, "noop");
});

await test("incoming shared callbacks dispatch correctly", () => {
  assert.equal(translateCallback("home"), "h");
  assert.equal(translateCallback("conv:o:5"), "co:5");
  assert.equal(translateCallback("model:cap:7:ig"), "mcap:7:ig");
  assert.equal(translateCallback("model:7"), "mdt:7");
  assert.equal(translateCallback("models:2"), "ml:2");
  assert.equal(translateCallback("prov:add"), "pva");
  assert.equal(translateCallback("prov:models:3"), "pvm:3");
  assert.equal(translateCallback("pm:t:3:4"), "pmt:3:4");
  assert.equal(translateCallback("user:am:123"), "usm:123");
  assert.equal(translateCallback("sel:auto"), "sela");
  assert.equal(translateCallback("media:go:11"), "msw:11");
  assert.equal(translateCallback("imggen"), "ig");
});

await test("telegram secret token is Telegram-safe for any configured secret", async () => {
  const derived = await telegramSecretToken("p@ss w0rd!#$%^&*()+=[]{}|;:,.<>?/`~\"'");
  assert.match(derived, /^[A-Za-z0-9_-]{1,256}$/);
  assert.equal(derived, await telegramSecretToken("p@ss w0rd!#$%^&*()+=[]{}|;:,.<>?/`~\"'"));
  assert.notEqual(derived, await telegramSecretToken("other-secret"));
  assert.equal(await telegramSecretToken(""), "");
});

await test("cron error sanitizer strips tokens", () => {
  const msg = sanitizeCronError(new Error(
    "telegram setWebhook: bad token 123456789:AAEabcdefghijklmnopqrstuvwxyz0123 sk-abcdefghijklmnop"));
  assert.ok(!msg.includes("AAEabcdefghijklmnopqrstuvwxyz0123"));
  assert.ok(!msg.includes("sk-abcdefghijklmnop"));
});

await test("capability outcome: transient keeps cap, definitive clears", () => {
  assert.equal(capabilityOutcome(0, "timeout: no progress"), "unknown");
  assert.equal(capabilityOutcome(502, "bad gateway"), "unknown");
  assert.equal(capabilityOutcome(429, "rate limit"), "unknown");
  assert.equal(capabilityOutcome(0, "empty response"), "unknown");
  assert.equal(capabilityOutcome(400, "Invalid or unsupported content block"), "no");
  assert.equal(capabilityOutcome(404, "model not found"), "no");
  assert.equal(capabilityOutcome(401, "invalid api key"), "no");
});


// ------------------------------------------------------- regression fixes
await test("retry-after clamped 60..86400; quota vs auth distinguished", () => {
  assert.equal(clampRetryAfter(5), 60);
  assert.equal(clampRetryAfter(999999), 86400);
  assert.equal(classifyError(429, "rate limit", 5).cooldownSec, 60);
  assert.equal(classifyError(429, "rate limit", 999999).cooldownSec, 86400);
  assert.equal(classifyError(403, "insufficient_quota").kind, "quota");
  assert.equal(classifyError(403, "insufficient balance").kind, "quota");
  assert.equal(classifyError(403, "permission denied").kind, "auth");
  assert.equal(classifyError(401, "invalid api key").kind, "auth");
});

await test("failover threshold clamped to >=60, timeouts at parity", () => {
  assert.equal(clampFailoverThreshold(30), 60);
  assert.equal(clampFailoverThreshold(90), 90);
  assert.equal(clampFailoverThreshold(""), 90);
  assert.equal(clampFailoverThreshold(10), 60);
  assert.equal(IMAGE_GEN_TIMEOUT_MS, 180000);
  assert.equal(TG_TIMEOUT_MS, 35000);
});

await test("classic chunks within limit, no split tags/entities", () => {
  const long = ("متن <b>پررنگ</b> &amp; نماد & ".repeat(200)) + "😀".repeat(50);
  const chunks = classicAnswerChunks(long, 200);
  assert.ok(chunks.length > 1);
  for (const c of chunks) {
    assert.ok(c.length <= 200, c.length);
    assert.ok(!/&[a-z]*$/.test(c), c.slice(-20));
    assert.ok(!c.includes("<b>"));
  }
  assert.ok(chunks.join("").includes("&lt;b&gt;"));
});

await test("summary batch bounded, oldest first, no skipping", () => {
  const rows = Array.from({ length: 50 }, (_, i) =>
    ({ id: i + 1, role: "user", content: "x".repeat(2000) }));
  const batch = selectSummaryBatch(rows, 30000, 2000);
  assert.equal(batch[0].id, 1);
  assert.ok(batch.length < 50);
  assert.equal(batch[batch.length - 1].id, batch.length); // contiguous
  assert.deepEqual(selectSummaryBatch([], 30000), []);
});

await test("pagination clamp, desired parse, sensitive pending, extractable", () => {
  assert.equal(clampPage(99, 25, 10), 2);
  assert.equal(clampPage(-3, 25, 10), 0);
  assert.equal(clampPage(1, 0, 10), 0);
  assert.equal(parseDesired("0"), 0);
  assert.equal(parseDesired("1"), 1);
  assert.equal(parseDesired(undefined), null);
  assert.equal(parseDesired("2"), null);
  assert.equal(isSensitivePending("add_provider_key"), true);
  assert.equal(isSensitivePending("edit_provider_key:3"), true);
  assert.equal(isSensitivePending("add_provider_name"), false);
  assert.equal(isExtractableDocument("a.pdf", ""), true);
  assert.equal(isExtractableDocument("a.txt", ""), true);
  assert.equal(isExtractableDocument("a.zip", "application/zip"), false);
  assert.equal(truncateDisplay("x".repeat(100), 80).length, 80);
});

await test("mdSafe neutralizes markdown in names/errors", () => {
  const rich = markdownToRich(`# ${mdSafe("**بد** `code`")}`);
  assert.ok(!rich.includes("<b>بد</b>"));
  assert.ok(rich.includes("**بد**"));
});

await test("absolute toggle callbacks build and translate, old format kept", () => {
  assert.equal(CB.modelToggle(7, 1), "model:t:7:1");
  assert.equal(CB.modelToggle(7), "model:t:7");
  assert.equal(CB.modelCap(7, "ig", 0), "model:cap:7:ig:0");
  assert.equal(CB.providerToggle(3, 0), "prov:t:3:0");
  assert.equal(CB.userToggle(9, 1), "user:t:9:1");
  assert.equal(CB.userManual(9, 0), "user:am:9:0");
  assert.equal(CB.provModelToggle(3, 4, 1), "pm:t:3:4:1");
  assert.equal(translateCallback("model:t:7:1"), "mtg:7:1");
  assert.equal(translateCallback("model:t:7"), "mtg:7");
  assert.equal(translateCallback("model:cap:7:ig:0"), "mcap:7:ig:0");
  assert.equal(translateCallback("model:cap:7:ig"), "mcap:7:ig");
  assert.equal(translateCallback("prov:t:3:0"), "pve:3:0");
  assert.equal(translateCallback("user:t:9:1"), "ust:9:1");
  assert.equal(translateCallback("user:am:9:0"), "usm:9:0");
  assert.equal(translateCallback("pm:t:3:4:1"), "pmt:3:4:1");
  assert.equal(translateCallback("pm:t:3:4"), "pmt:3:4");
});

await test("sse activity only on content/reasoning; flush and in-band error", () => {
  assert.equal(streamHasActivity({ choices: [{ delta: { role: "assistant" } }] }), false);
  assert.equal(streamHasActivity({ choices: [{ delta: { content: "" } }] }), false);
  assert.equal(streamHasActivity({ usage: { total_tokens: 5 } }), false);
  assert.equal(streamHasActivity({ choices: [{ delta: { content: "س" } }] }), true);
  assert.equal(streamHasActivity(
    { choices: [{ delta: { reasoning_content: "فکر" } }] }), true);
  const parser = createSseParser();
  assert.deepEqual(parser.push('data: {"choices":[{"delta":{"content":"پایان"}}]}'), []);
  const flushed = parser.flush();
  assert.equal(streamDeltaText(flushed[0]), "پایان");
  assert.deepEqual(streamEventError({ error: { message: "boom", code: 429 } }),
    { status: 429, message: "boom" });
  assert.equal(streamEventError({ choices: [] }), null);
  assert.equal(streamDeltaText({ choices: [{ message: { content: [
    { type: "text", text: "الف" }, { type: "text", content: "ب" }] } }] }), "الفب");
});

// Minimal fake D1 for claim/lock SQL paths.
function fakeDb() {
  const claims = new Map();
  const locks = new Map();
  const requests = new Map();
  return {
    _claims: claims, _locks: locks, _requests: requests,
    prepare(sql) {
      return {
        bind(...params) {
          return {
            async run() {
              let changes = 0;
              if (sql.includes("INSERT OR IGNORE INTO chat_update_claims")) {
                if (!claims.has(params[0])) {
                  claims.set(params[0], { status: "processing", claimed_at: params[1] });
                  changes = 1;
                }
              } else if (sql.includes("INSERT OR IGNORE INTO chat_user_locks")) {
                if (!locks.has(params[0])) {
                  locks.set(params[0], { token: params[1], expires_at: params[2] });
                  changes = 1;
                }
              } else if (sql.includes("UPDATE chat_user_locks SET token")) {
                const row = locks.get(params[2]);
                if (row && row.expires_at <= params[3]) {
                  locks.set(params[2], { token: params[0], expires_at: params[1] });
                  changes = 1;
                }
              } else if (sql.includes("DELETE FROM chat_user_locks")) {
                const row = locks.get(params[0]);
                if (row && row.token === params[1]) { locks.delete(params[0]); changes = 1; }
              } else if (sql.includes("UPDATE chat_requests SET status='processing'")) {
                const withPayload = sql.includes("payload=?");
                const id = withPayload ? params[2] : params[1];
                const uid = withPayload ? params[3] : params[2];
                const row = requests.get(id);
                if (row && row.user_id === uid &&
                    ["failed", "awaiting_media_choice"].includes(row.status)) {
                  row.status = "processing";
                  changes = 1;
                }
              }
              return { meta: { changes, last_row_id: 0 } };
            },
            async first() {
              if (sql.includes("FROM chat_update_claims")) {
                return claims.get(params[0]) || null;
              }
              return null;
            },
            async all() { return { results: [] }; },
          };
        },
      };
    },
  };
}

await test("update claim dedupe is atomic; in-flight throws for queue retry", async () => {
  const cfg = { db: fakeDb() };
  assert.equal(await claimUpdate(cfg, 42), "claimed");
  await assert.rejects(() => claimUpdate(cfg, 42), /in flight/);
  cfg.db._claims.get(42).status = "done";
  assert.equal(await claimUpdate(cfg, 42), "duplicate");
});

await test("request claim only from failed/awaiting", async () => {
  const cfg = { db: fakeDb() };
  cfg.db._requests.set(5, { user_id: 9, status: "failed" });
  assert.equal(await claimRequest(cfg, 5, 9), true);
  assert.equal(await claimRequest(cfg, 5, 9), false); // now processing
  cfg.db._requests.set(6, { user_id: 9, status: "awaiting_media_choice" });
  assert.equal(await claimRequest(cfg, 6, 9, { kind: "chat" }), true);
  cfg.db._requests.set(7, { user_id: 9, status: "done" });
  assert.equal(await claimRequest(cfg, 7, 9), false);
});

await test("per-user lock claim, contention, expiry steal, release", async () => {
  const cfg = { db: fakeDb() };
  const token = await acquireUserLock(cfg, 9);
  assert.ok(token);
  assert.equal(await acquireUserLock(cfg, 9), null);
  cfg.db._locks.get(9).expires_at = 0; // expired
  const token2 = await acquireUserLock(cfg, 9);
  assert.ok(token2 && token2 !== token);
  await releaseUserLock(cfg, 9, token); // stale token cannot release
  assert.ok(cfg.db._locks.has(9));
  await releaseUserLock(cfg, 9, token2);
  assert.ok(!cfg.db._locks.has(9));
});

console.log(`\n${passed} tests passed (incl. parity)`);
