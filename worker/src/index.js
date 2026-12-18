// crystalsa-mail-bridge — Cloudflare Email Worker
// Receives mail via Email Routing, stores it in D1, optionally forwards a copy.
// No dependencies. Secrets: none in code; FORWARD_TO is a plain var in wrangler.toml.

const MAX_RAW_BYTES = 1_500_000; // ~1.5 MB cap for D1 storage; larger mail is truncated in D1.

async function readRawCapped(stream, cap) {
  const reader = stream.getReader();
  const chunks = [];
  let total = 0;
  let truncated = false;
  while (true) {
    const { done, value } = await reader.read();
    if (done) break;
    if (total + value.byteLength > cap) {
      const room = cap - total;
      if (room > 0) chunks.push(value.slice(0, room));
      total = cap;
      truncated = true;
      try { await reader.cancel(); } catch (_) {}
      break;
    }
    chunks.push(value);
    total += value.byteLength;
  }
  const buf = new Uint8Array(total);
  let off = 0;
  for (const c of chunks) { buf.set(c, off); off += c.byteLength; }
  return { text: new TextDecoder("utf-8", { fatal: false }).decode(buf), size: total, truncated };
}

export default {
  async email(message, env, ctx) {
    const receivedAt = new Date().toISOString();
    const sender = message.from || "";
    const recipient = message.to || "";
    const subject = message.headers.get("subject") || "";
    const messageId = message.headers.get("message-id") || "";

    // Catch-all routing sends every address on the domain here; only
    // addresses the owner created (D1 `addresses`) are kept. Unknown
    // recipients are dropped silently (no store, no forward) so spam to
    // never-created addresses does not land anywhere. If the table does
    // not exist yet or D1 errors, fall through to the old behaviour so
    // real mail is never lost during setup/migration.
    try {
      const row = await env.DB.prepare(
        "SELECT 1 AS x FROM addresses WHERE lower(address) = lower(?) " +
        "AND (expires_at IS NULL OR expires_at > unixepoch())"
      ).bind(recipient).first();
      if (!row) {
        const table = await env.DB.prepare(
          "SELECT name FROM sqlite_master WHERE type = 'table' AND name = 'addresses'"
        ).first();
        if (table) return; // known table, unknown address -> drop
      }
    } catch (err) {
      console.error("addresses check failed (keeping mail):",
        err && err.message ? err.message : String(err));
    }

    // Blocked senders (owner-managed in the bot): drop silently before
    // store/forward. Missing table or D1 error -> fail-open, keep mail.
    try {
      const blocked = await env.DB.prepare(
        "SELECT 1 AS x FROM blocked_senders WHERE sender = ?"
      ).bind(String(sender).trim().toLowerCase()).first();
      if (blocked) return;
    } catch (err) {
      console.error("blocked_senders check failed (keeping mail):",
        err && err.message ? err.message : String(err));
    }

    // 1) Store in D1 (independent of forwarding).
    let storeError = null;
    try {
      const { text, size, truncated } = await readRawCapped(message.raw, MAX_RAW_BYTES);
      const note = truncated
        ? "\n\n[crystalsa-mail-bridge: پیام بزرگ‌تر از سقف ذخیره‌سازی بود و متن ذخیره‌شده در D1 بریده شده است؛ نسخه کامل در صورت تنظیم FORWARD_TO به جیمیل ارسال می‌شود.]\n"
        : "";
      await env.DB.prepare(
        `INSERT INTO emails (received_at, sender, recipient, subject, message_id, raw_size, raw_text)
         VALUES (?, ?, ?, ?, ?, ?, ?)`
      ).bind(receivedAt, sender, recipient, subject, messageId, size, text + note).run();
    } catch (err) {
      storeError = err;
      console.error("D1 store failed:", err && err.message ? err.message : String(err));
    }

    // 2) Forward a copy to the verified destination (independent of storage).
    //    Note: message.raw was consumed above; Cloudflare's forward() uses the
    //    original message, so forwarding still sends the complete original.
    if (env.FORWARD_TO) {
      try {
        await message.forward(env.FORWARD_TO);
      } catch (err) {
        console.error("Forward failed:", err && err.message ? err.message : String(err));
        // If storage also failed, rethrow so Cloudflare can retry / bounce visibly
        // instead of silently losing the mail.
        if (storeError) throw err;
      }
    } else if (storeError) {
      throw storeError;
    }
  },

  async fetch(request, env, ctx) {
    // Health check only — never exposes stored mail or configuration.
    return new Response(
      JSON.stringify({ ok: true, service: "crystalsa-mail-bridge" }),
      { headers: { "content-type": "application/json; charset=utf-8" } }
    );
  },
};
