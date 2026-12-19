# -*- coding: utf-8 -*-
"""Unit tests for chatbot/main.py — stdlib only, no network, no env needed.
Run: python3 tests/chatbot_test.py
"""
import http.client
import importlib.util
import json
import os
import threading
import time
import unittest
import zlib

_PATH = os.path.join(os.path.dirname(__file__), "..", "chatbot", "main.py")
_spec = importlib.util.spec_from_file_location("chatbot_main", _PATH)
cb = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(cb)  # import must not need env vars or network


def model(mid, priority, **kw):
    base = {"id": mid, "priority": priority, "enabled": 1,
            "provider_enabled": 1, "cooldown_until": 0, "cap_text": 1,
            "cap_image": 0, "cap_file": 0, "cap_voice": 0, "cap_search": 0,
            "cap_image_gen": 0, "display_name": "m%d" % mid,
            "model_id": "model-%d" % mid}
    base.update(kw)
    return base


class ProgressDeadlineTest(unittest.TestCase):
    def test_switch_timeout_is_60s_for_all_models(self):
        # User decision 2026-12-19: every model gets 60s to start/keep
        # progressing before the bot switches to the next one.
        self.assertEqual(cb.PROGRESS_DEADLINE, 60)


class CryptoTest(unittest.TestCase):
    def test_chacha20_zero_vector(self):
        # RFC 8439 style zero key/nonce/counter keystream block.
        block = cb.chacha20_block(bytes(32), bytes(12), 0)
        self.assertEqual(
            block.hex(),
            "76b8e0ada0f13d90405d6ae55386bd28bdd219b8a08ded1aa836efcc8b770dc7"
            "da41597c5157488d7724e03fb8d84a376a43b8f41518a11cc387b669b2ee6586")

    def test_shared_encrypt_vector(self):
        # Shared with chatbot-backup-worker: same material/nonce/plaintext
        # must produce this exact stored string on both runtimes.
        stored = cb.encrypt_secret("test-material", "sk-test-123",
                                   nonce=bytes(range(12)))
        self.assertEqual(
            stored,
            "v1.AAECAwQFBgcICQoL.6UsE8mfoWsI7Krg=."
            "9Az+rMKrJS+CPOEZ/bzRLEg8rcYjavWBmValLqU/cJo=")
        self.assertEqual(cb.decrypt_secret("test-material", stored),
                         "sk-test-123")

    def test_roundtrip_and_tamper(self):
        stored = cb.encrypt_secret("material", "کلید-مخفی-123")
        self.assertEqual(cb.decrypt_secret("material", stored), "کلید-مخفی-123")
        parts = stored.split(".")
        parts[2] = ("A" if parts[2][0] != "A" else "B") + parts[2][1:]
        with self.assertRaises(ValueError):
            cb.decrypt_secret("material", ".".join(parts))
        with self.assertRaises(ValueError):
            cb.decrypt_secret("wrong-material", stored)
        with self.assertRaises(ValueError):
            cb.decrypt_secret("material", "not-a-secret")


class ClassifyTest(unittest.TestCase):
    def test_quota(self):
        kind, cooldown, _ = cb.classify_error(429, "rate limit")
        self.assertEqual((kind, cooldown), ("quota", 1800))
        kind, cooldown, _ = cb.classify_error(429, "", retry_after=120)
        self.assertEqual(cooldown, 120)

    def test_auth_notfound(self):
        self.assertEqual(cb.classify_error(401, "bad key")[1], 86400)
        self.assertEqual(cb.classify_error(403, "")[0], "auth")
        self.assertEqual(cb.classify_error(404, "no model")[0], "notfound")

    def test_timeout_server(self):
        self.assertEqual(cb.classify_error(None, "timeout")[1], 300)
        self.assertEqual(cb.classify_error(500, "boom")[0], "server")


class CandidateOrderTest(unittest.TestCase):
    def setUp(self):
        self.models = [model(1, 1), model(2, 2), model(3, 3)]
        self.auto = {"mode": "auto", "selected_model_id": None}

    def test_auto_priority(self):
        got, earliest = cb.candidate_order(self.models, self.auto, now=1000)
        self.assertEqual([m["id"] for m in got], [1, 2, 3])
        self.assertIsNone(earliest)

    def test_manual_selected_first(self):
        user = {"mode": "manual", "selected_model_id": 3}
        got, _ = cb.candidate_order(self.models, user, now=1000)
        self.assertEqual([m["id"] for m in got], [3, 1, 2])

    def test_disabled_and_provider_disabled_skipped(self):
        models = [model(1, 1, enabled=0), model(2, 2, provider_enabled=0),
                  model(3, 3)]
        got, _ = cb.candidate_order(models, self.auto, now=1000)
        self.assertEqual([m["id"] for m in got], [3])

    def test_cooldown_skipped(self):
        models = [model(1, 1, cooldown_until=2000), model(2, 2)]
        got, _ = cb.candidate_order(models, self.auto, now=1000)
        self.assertEqual([m["id"] for m in got], [2])

    def test_all_cooldown_reports_earliest(self):
        models = [model(1, 1, cooldown_until=5000),
                  model(2, 2, cooldown_until=3000)]
        got, earliest = cb.candidate_order(models, self.auto, now=1000)
        self.assertEqual(got, [])
        self.assertEqual(earliest, 3000)

    def test_capability_filter(self):
        models = [model(1, 1), model(2, 2, cap_image=1)]
        got, _ = cb.candidate_order(models, self.auto,
                                    capability="cap_image", now=1000)
        self.assertEqual([m["id"] for m in got], [2])

    def test_forced_first(self):
        got, _ = cb.candidate_order(self.models, self.auto, now=1000,
                                    forced_id=2)
        self.assertEqual([m["id"] for m in got], [2, 1, 3])

    def test_no_models(self):
        self.assertEqual(cb.candidate_order([], self.auto, now=1000), ([], None))


class CallbackLengthTest(unittest.TestCase):
    def test_all_callbacks_within_64_bytes(self):
        big = 999999999
        callbacks = [
            cb.cb_home(), cb.cb_new_conv(), cb.cb_convs(99),
            cb.cb_conv_open(big), cb.cb_conv_rename(big), cb.cb_conv_del(big),
            cb.cb_conv_del_yes(big), cb.cb_models(99), cb.cb_model(big),
            cb.cb_model_toggle(big), cb.cb_model_up(big), cb.cb_model_down(big),
            cb.cb_model_test(big), cb.cb_model_ig_test(big),
            cb.cb_model_ig_test_yes(big), cb.cb_model_rename(big),
            cb.cb_model_del(big), cb.cb_model_del_yes(big),
            cb.cb_providers(99), cb.cb_provider(big), cb.cb_provider_add(),
            cb.cb_provider_toggle(big), cb.cb_provider_base(big),
            cb.cb_provider_key(big), cb.cb_provider_models(big),
            cb.cb_provider_manual(big), cb.cb_provider_del(big),
            cb.cb_provider_del_yes(big), cb.cb_pm_toggle(big, 199),
            cb.cb_pm_page(big, 99), cb.cb_pm_ok(big), cb.cb_users(99),
            cb.cb_user(9999999999), cb.cb_user_add(),
            cb.cb_user_toggle(9999999999), cb.cb_user_allow_manual(9999999999),
            cb.cb_user_del(9999999999), cb.cb_user_del_yes(9999999999),
            cb.cb_select_page(99), cb.cb_select_auto(), cb.cb_select(big),
            cb.cb_image_gen(), cb.cb_retry(big), cb.cb_media_go(big),
            cb.cb_media_cancel(big), cb.cb_stats(), cb.cb_profile(),
            cb.cb_settings(), cb.cb_cancel(), "noop",
        ]
        callbacks += [cb.cb_model_cap(big, cap) for cap in cb.CAP_COLUMNS]
        for data in callbacks:
            self.assertLessEqual(len(data.encode("utf-8")), 64, data)


class RichTest(unittest.TestCase):
    def test_escaping_and_markdown(self):
        rich = cb.markdown_to_rich(
            "# عنوان\n\nمتن **پررنگ** و *کج* و `x<y` و <script>alert(1)</script>")
        self.assertIn("<h2>عنوان</h2>", rich)
        self.assertIn("<b>پررنگ</b>", rich)
        self.assertIn("<i>کج</i>", rich)
        self.assertIn("<code>x&lt;y</code>", rich)
        self.assertIn("&lt;script&gt;", rich)
        self.assertNotIn("<script>", rich)

    def test_code_block_and_list_and_link(self):
        rich = cb.markdown_to_rich(
            "- یک\n- دو\n\n```py\nprint('<hi>')\n```\n\n"
            "[لینک](https://example.com) و [بد](javascript:alert(1))")
        self.assertIn("<ul><li>یک</li><li>دو</li></ul>", rich)
        self.assertIn("<pre>print('&lt;hi&gt;')</pre>", rich)
        self.assertIn('<a href="https://example.com">لینک</a>', rich)
        self.assertNotIn("javascript:", rich.replace("[بد](javascript:alert(1))", ""))


class MiscPureTest(unittest.TestCase):
    def test_pending_expiry(self):
        self.assertTrue(cb.pending_expired(100, now=100))
        self.assertTrue(cb.pending_expired(99, now=100))
        self.assertFalse(cb.pending_expired(101, now=100))

    def test_summary_threshold(self):
        self.assertFalse(cb.summary_needed(40, 30000))
        self.assertTrue(cb.summary_needed(41, 10))
        self.assertTrue(cb.summary_needed(5, 30001))

    def test_progress(self):
        self.assertEqual(cb.estimate_pct(0, 15000), 1)
        self.assertEqual(cb.estimate_pct(7500, 15000), 50)
        self.assertEqual(cb.estimate_pct(999999, 15000), 95)
        self.assertEqual(cb.progress_bar(50), "█████░░░░░")
        self.assertIn("۵۰٪", cb.status_text("مدل", 50))

    def test_valid_base_url(self):
        self.assertEqual(cb.valid_base_url("https://api.example.com/v1/"),
                         "https://api.example.com/v1")
        self.assertEqual(cb.valid_base_url("ftp://x"), "")
        self.assertEqual(cb.valid_base_url("not a url"), "")

    def test_pdf_extract(self):
        stream = zlib.compress(b"BT (Hello PDF) Tj [(A) 10 (B)] TJ ET")
        pdf = b"%PDF-1.4\nstream\n" + stream + b"\nendstream\n%%EOF"
        text = cb.pdf_extract_text(pdf)
        self.assertIn("Hello PDF", text)
        self.assertIn("AB", text)

    def test_extract_media(self):
        msg = {"photo": [{"file_id": "small", "file_size": 10},
                         {"file_id": "big", "file_size": 99}],
               "caption": "توضیح"}
        media = cb.Bot.extract_media(msg)
        self.assertEqual(media["file_id"], "big")
        self.assertEqual(media["media_kind"], "photo")
        voice = cb.Bot.extract_media(
            {"voice": {"file_id": "v", "file_size": 5, "mime_type": "audio/ogg"}})
        self.assertEqual(voice["media_kind"], "voice")
        self.assertIsNone(cb.Bot.extract_media({"text": "سلام"}))

    def test_config(self):
        cfg = cb.Config(env={})
        self.assertIn("CHATBOT_BOT_TOKEN", cfg.missing())
        cfg = cb.Config(env={"CHATBOT_BOT_TOKEN": "tok", "OWNER_ID": "42",
                             "CF_API_TOKEN": "x", "CF_ACCOUNT_ID": "a",
                             "CF_D1_DATABASE_ID": "d"})
        self.assertEqual(cfg.missing(), [])
        self.assertEqual(cfg.key_material, "tok")
        cfg = cb.Config(env={"CHATBOT_BOT_TOKEN": "tok",
                             "CHATBOT_ENCRYPTION_KEY": "separate"})
        self.assertEqual(cfg.key_material, "separate")

    def test_short_error_redacts(self):
        self.assertNotIn("sk-abcdefghij", cb.short_error("key sk-abcdefghij123"))



class FakeDB:
    def __init__(self, handler=None):
        self.queries = []
        self.handler = handler or (lambda sql, params: [])
        self.lock = threading.Lock()

    def query(self, sql, params=None):
        with self.lock:
            self.queries.append((sql, list(params or [])))
        return self.handler(sql, params or [])

    def one(self, sql, params=None):
        rows = self.query(sql, params)
        return rows[0] if rows else None


class FakeTG:
    def __init__(self):
        self.sent = []
        self.answered = []
        self.deleted = []

    def send(self, chat_id, text, keyboard=None):
        self.sent.append((chat_id, text))
        return {"message_id": 1}

    def send_screen(self, chat_id, text, keyboard=None):
        self.sent.append((chat_id, text))
        return {"message_id": 1}

    def edit(self, chat_id, message_id, text, keyboard=None):
        self.sent.append((chat_id, text))
        return {"message_id": message_id}

    def answer(self, callback_id, text=None):
        self.answered.append(callback_id)

    def delete(self, chat_id, message_id):
        self.deleted.append((chat_id, message_id))


def make_bot(db):
    cfg = cb.Config(env={"CHATBOT_BOT_TOKEN": "tok", "OWNER_ID": "42",
                         "CF_API_TOKEN": "x", "CF_ACCOUNT_ID": "a",
                         "CF_D1_DATABASE_ID": "d"})
    bot = cb.Bot(cfg)
    bot.db = db
    bot.tg = FakeTG()
    return bot


def user_row(**kw):
    row = {"telegram_id": 42, "is_owner": 1, "enabled": 1, "mode": "auto",
           "selected_model_id": None, "allow_manual": 1,
           "active_conversation_id": 0, "last_seen_at": int(time.time()),
           "_p_kind": None, "_p_data": None, "_p_expires": None}
    row.update(kw)
    return row


class CacheTest(unittest.TestCase):
    def test_user_cached_and_pending_seeded_in_one_query(self):
        row = user_row(_p_kind="add_provider_base",
                       _p_data=json.dumps({"name": "Sandbase"}),
                       _p_expires=int(time.time()) + 600)
        db = FakeDB(lambda sql, params: [dict(row)])
        bot = make_bot(db)
        user = bot.get_user(42)
        self.assertEqual(user["telegram_id"], 42)
        self.assertNotIn("_p_kind", user)
        self.assertEqual(bot.get_user(42)["telegram_id"], 42)
        pending = bot.get_pending(42)
        self.assertEqual(pending["kind"], "add_provider_base")
        self.assertEqual(pending["data"]["name"], "Sandbase")
        self.assertEqual(len(db.queries), 1)  # one cold query total
        bot.invalidate_user(42)
        bot.get_user(42)
        self.assertEqual(len(db.queries), 2)

    def test_unknown_user_negative_cached(self):
        db = FakeDB(lambda sql, params: [])
        bot = make_bot(db)
        self.assertIsNone(bot.get_user(7))
        self.assertIsNone(bot.get_user(7))
        self.assertEqual(len(db.queries), 1)

    def test_pending_write_through_ordered_and_nonblocking(self):
        release = threading.Event()
        writes = []

        def handler(sql, params):
            if "chat_pending" in sql:
                release.wait(5)
                writes.append((sql.split()[0], params[1] if len(params) > 1
                               else None))
            return []

        db = FakeDB(handler)
        bot = make_bot(db)
        bot._pending_cache[42] = None
        started = time.time()
        bot.set_pending(42, "add_provider_base", {"name": "x"})
        bot.clear_pending(42)
        bot.set_pending(42, "add_provider_key", {"name": "x"})
        # Returns immediately even though D1 writes are blocked.
        self.assertLess(time.time() - started, 1)
        self.assertEqual(bot.get_pending(42)["kind"], "add_provider_key")
        release.set()
        self.assertTrue(bot._flush_writes(5))
        self.assertEqual([w[0] for w in writes],
                         ["INSERT", "DELETE", "INSERT"])

    def test_clear_known_empty_pending_skips_d1(self):
        db = FakeDB()
        bot = make_bot(db)
        bot._pending_cache[42] = None
        bot.clear_pending(42)
        self.assertTrue(bot._flush_writes(5))
        self.assertEqual(db.queries, [])

    def test_last_update_coalesced_after_queued_writes(self):
        release = threading.Event()
        order = []

        def handler(sql, params):
            if "chat_pending" in sql:
                release.wait(5)
                order.append("pending")
            elif "chat_state" in sql:
                order.append(("state", params[1]))
            return []

        bot = make_bot(FakeDB(handler))
        bot.set_pending(42, "add_user")
        bot._persist_last_update(100)
        bot._persist_last_update(101)
        bot._persist_last_update(99)  # never goes backwards
        release.set()
        self.assertTrue(bot._flush_writes(5))
        self.assertEqual(order, ["pending", ("state", "101")])

    def test_warm_pending_reply_has_no_blocking_d1(self):
        row = user_row(_p_kind="add_provider_base",
                       _p_data=json.dumps({"name": "Sandbase"}),
                       _p_expires=int(time.time()) + 600)
        release = threading.Event()

        def handler(sql, params):
            if "chat_pending" in sql and sql.startswith("INSERT"):
                release.wait(5)
            return [dict(row)] if "chat_users u" in sql else []

        db = FakeDB(handler)
        bot = make_bot(db)
        bot.get_user(42)  # warm caches (one query)
        db.queries.clear()
        msg = {"chat": {"id": 42}, "from": {"id": 42},
               "text": "https://api.sandbase.ai/v1", "message_id": 9}
        started = time.time()
        bot.handle_message(msg)
        self.assertLess(time.time() - started, 1)
        self.assertEqual(len(bot.tg.sent), 1)  # asked for the API key
        self.assertIn("کلید API", bot.tg.sent[0][1])
        release.set()
        self.assertTrue(bot._flush_writes(5))

    def test_add_model_single_query_returning(self):
        db = FakeDB(lambda sql, params: [{"id": 5}])
        bot = make_bot(db)
        self.assertEqual(bot.add_model(1, "deepseek/x"), 5)
        self.assertEqual(len(db.queries), 1)
        self.assertIn("RETURNING", db.queries[0][0])

    def test_add_model_sql_valid_on_real_sqlite_and_idempotent(self):
        # Regression: INSERT...SELECT ... ON CONFLICT is a SQLite syntax
        # error, which silently broke manual model adding in production.
        import sqlite3
        conn = sqlite3.connect(":memory:")
        conn.row_factory = sqlite3.Row
        conn.execute(
            "CREATE TABLE chat_models (id INTEGER PRIMARY KEY AUTOINCREMENT,"
            " provider_id INTEGER, model_id TEXT, display_name TEXT,"
            " priority INTEGER, created_at INTEGER,"
            " UNIQUE(provider_id, model_id))")

        def handler(sql, params):
            cur = conn.execute(sql, params)
            return [dict(r) for r in cur.fetchall()]

        bot = make_bot(FakeDB(handler))
        first = bot.add_model(1, "deepseek/deepseek-v4.1-flash-1214-free")
        self.assertIsNotNone(first)
        # Duplicate add: same id back, still one row.
        self.assertEqual(
            bot.add_model(1, "deepseek/deepseek-v4.1-flash-1214-free"),
            first)
        second = bot.add_model(1, "other/model")
        self.assertNotEqual(second, first)
        rows = conn.execute(
            "SELECT model_id, priority FROM chat_models ORDER BY id"
        ).fetchall()
        self.assertEqual(len(rows), 2)
        self.assertEqual([r["priority"] for r in rows], [1, 2])


class _FakeResp:
    status = 200
    will_close = False

    def read(self):
        return b'{"ok": true, "result": 1}'

    def getheader(self, name):
        return None

    def getheaders(self):
        return []


class KeepAliveTest(unittest.TestCase):
    def setUp(self):
        self.instances = []
        self.fail_next = [False]
        outer = self

        class FakeConn:
            def __init__(self, host, port, timeout=None, context=None):
                self.sock = None
                self.timeout = timeout
                outer.instances.append(self)

            def request(self, method, path, body=None, headers=None):
                if outer.fail_next[0]:
                    outer.fail_next[0] = False
                    raise http.client.RemoteDisconnected("stale")

            def getresponse(self):
                return _FakeResp()

            def close(self):
                pass

        self.orig = cb.http.client.HTTPSConnection
        cb.http.client.HTTPSConnection = FakeConn
        cb._http_local.pool = {}

    def tearDown(self):
        cb.http.client.HTTPSConnection = self.orig
        cb._http_local.pool = {}

    def test_connection_reused(self):
        cb.http_json("https://api.telegram.org/botX/getMe", method="POST",
                     body={})
        cb.http_json("https://api.telegram.org/botX/sendMessage",
                     method="POST", body={})
        self.assertEqual(len(self.instances), 1)

    def test_stale_connection_retried_once_on_fresh(self):
        cb.http_json("https://api.telegram.org/botX/getMe", method="POST",
                     body={})
        self.fail_next[0] = True
        out = cb.http_json("https://api.telegram.org/botX/sendMessage",
                           method="POST", body={})
        self.assertTrue(out["ok"])
        self.assertEqual(len(self.instances), 2)

    def test_rich_failure_disables_rich_temporarily(self):
        tg = cb.Telegram("tok")
        calls = []
        tg.send_rich = lambda *a: (_ for _ in ()).throw(Exception("no rich"))
        tg.send = lambda chat_id, text, keyboard=None: calls.append(text)
        tg.send_screen(1, "hello")
        tg.send_screen(1, "again")
        self.assertEqual(calls, ["hello", "again"])
        self.assertFalse(tg.rich_enabled)



class CapabilityTestTest(unittest.TestCase):
    def _bot(self, client):
        bot = cb.Bot.__new__(cb.Bot)
        bot.get_model = lambda mid: {"id": mid, "model_id": "m",
                                     "display_name": "m"}
        bot.provider_client = lambda model: client
        updates, sent = [], []
        bot.db = type("DB", (), {"query": lambda self, sql, params=None:
                                 updates.append((sql, params))})()
        bot.tg = type("TG", (), {"send": lambda self, chat_id, text, kb=None:
                                 sent.append(text)})()
        return bot, updates, sent

    def test_stream_success_and_transient_and_unsupported(self):
        calls = []

        class Client:
            def chat_stream(self, payload, progress_deadline=None,
                            overall_cap=None):
                calls.append((payload, progress_deadline, overall_cap))
                content = payload["messages"][0]["content"]
                if isinstance(content, str):
                    return "سلام", 5
                raise cb.ModelError("error code: 502", status=502)

            def chat_nonstream(self, payload, timeout=None):
                part = payload["messages"][0]["content"][1]["type"]
                if part == "file":
                    raise cb.ModelError(
                        "Invalid or unsupported content block", status=400)
                raise cb.ModelError("timeout")

        bot, updates, sent = self._bot(Client())
        bot.run_capability_test(1, 7)
        # text+image streamed with 60s progress / 120s cap / 256 tokens
        self.assertEqual(len(calls), 2)
        for payload, progress, overall in calls:
            self.assertEqual(payload["max_tokens"], 256)
            self.assertEqual((progress, overall), (60, 120))
        sqls = [u[0] for u in updates]
        self.assertTrue(any("cap_text" in q for q in sqls))       # yes -> 1
        self.assertFalse(any("cap_image" in q for q in sqls))     # 502 kept
        self.assertTrue(any("cap_file" in q for q in sqls))       # no -> 0
        self.assertFalse(any("cap_voice" in q for q in sqls))     # timeout kept
        params = {q.split("SET ")[1].split("=")[0]: prm[0]
                  for q, prm in updates}
        self.assertEqual(params, {"cap_text": 1, "cap_file": 0})
        self.assertIn("✅ متن", sent[0])
        self.assertIn("⚠️ عکس نامشخص/موقت", sent[0])
        self.assertIn("❌ فایل", sent[0])
        self.assertIn("⚠️ صوت نامشخص/موقت", sent[0])

    def test_capability_outcome_classification(self):
        self.assertEqual(cb.capability_outcome(None, "timeout"), "unknown")
        self.assertEqual(cb.capability_outcome(502, "bad gateway"), "unknown")
        self.assertEqual(cb.capability_outcome(429, "rate limit"), "unknown")
        self.assertEqual(cb.capability_outcome(400, "unsupported content"), "no")
        self.assertEqual(cb.capability_outcome(404, "model not found"), "no")
        self.assertEqual(cb.capability_outcome(401, "bad key"), "no")


if __name__ == "__main__":
    unittest.main(verbosity=2)
