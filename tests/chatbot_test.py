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
            cb.cb_user_del_keep(9999999999), cb.cb_user_stats(9999999999),
            cb.cb_user_cap_msg(9999999999), cb.cb_user_cap_token(9999999999),
            cb.cb_profile_del(big), cb.cb_profile_learn(0),
            cb.cb_profile_learn(1), cb.cb_profile_now(),
            cb.cb_profile_clear(), cb.cb_profile_clear_yes(),
            cb.cb_ans_regen(big), cb.cb_ans_cont(big), cb.cb_ans_copy(big),
            cb.cb_ans_models(big), cb.cb_ans_model(big, big),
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
        self.keyboards = []
        self.rich = []
        self.answered = []
        self.deleted = []
        self.photos = []

    def send(self, chat_id, text, keyboard=None):
        self.sent.append((chat_id, text))
        self.keyboards.append(keyboard)
        return {"message_id": 1}

    def send_screen(self, chat_id, text, keyboard=None):
        self.sent.append((chat_id, text))
        self.keyboards.append(keyboard)
        return {"message_id": 1}

    def send_rich(self, chat_id, rich_html, keyboard=None):
        self.rich.append((chat_id, rich_html))
        self.keyboards.append(keyboard)
        return {"message_id": 2}

    def send_photo_bytes(self, chat_id, data, caption=None):
        self.photos.append((chat_id, data, caption))
        return {"message_id": 3}

    def send_photo_url(self, chat_id, url, caption=None):
        self.photos.append((chat_id, url, caption))
        return {"message_id": 3}

    def edit(self, chat_id, message_id, text, keyboard=None, fallback=True):
        self.sent.append((chat_id, text))
        self.keyboards.append(keyboard)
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
           "daily_msg_cap": 0, "daily_token_cap": 0, "learning_enabled": 1,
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
        bot.set_pending(42, "add_user", {"name": "x"})
        # Returns immediately even though D1 writes are blocked.
        self.assertLess(time.time() - started, 1)
        self.assertEqual(bot.get_pending(42)["kind"], "add_user")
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
        row = user_row(_p_kind="add_provider_name",
                       _p_data=json.dumps({}),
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
        msg = {"chat": {"id": 42, "type": "private"}, "from": {"id": 42},
               "text": "Sandbase", "message_id": 9}
        started = time.time()
        bot.handle_message(msg)
        self.assertLess(time.time() - started, 1)
        self.assertEqual(len(bot.tg.sent), 1)  # asked for base_url
        self.assertIn("base_url", bot.tg.sent[0][1])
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
                    return "سلام", 5, {}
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
        sqls_joined = " ".join(sqls)
        self.assertIn("cap_text=1", sqls_joined)
        self.assertIn("cooldown_until=0", sqls_joined)  # success clears it
        self.assertIn("cap_file=0", sqls_joined)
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



class ClassifyQuotaAuthTest(unittest.TestCase):
    def test_insufficient_quota_and_balance_are_quota(self):
        self.assertEqual(cb.classify_error(403, "insufficient_quota")[0], "quota")
        self.assertEqual(cb.classify_error(400, "insufficient balance")[0], "quota")
        self.assertEqual(cb.classify_error(402, "balance too low")[0], "quota")

    def test_insufficient_permissions_with_401_403_is_auth(self):
        self.assertEqual(
            cb.classify_error(403, "insufficient permissions")[0], "auth")
        self.assertEqual(
            cb.classify_error(401, "insufficient permissions")[0], "auth")


class ChunkRichPdfTest(unittest.TestCase):
    def test_chunk_after_escaping_within_limit_and_no_split_entity(self):
        text = ("<b>&amp;</b> " * 900) + "پایان"
        chunks = cb.chunk_escaped(text)
        self.assertTrue(all(len(c) <= cb.MAX_TG_LEN for c in chunks))
        for c in chunks:
            self.assertNotRegex(c, r"&[a-z#0-9]*$")
        import html as _html
        joined = " ".join(chunks)
        self.assertIn("پایان", _html.unescape(joined))

    def test_rich_href_quote_escaped(self):
        rich = cb.markdown_to_rich('[x](https://e.com/a"b)')
        self.assertIn('href="https://e.com/a&quot;b"', rich)

    def test_pdf_decompression_capped(self):
        bomb = zlib.compress(b"(Hi) Tj " + b"0" * (10 * 1024 * 1024))
        pdf = b"%PDF\nstream\n" + bomb + b"\nendstream"
        text = cb.pdf_extract_text(pdf)
        self.assertLessEqual(len(text), cb.MAX_FILE_TEXT_CHARS)


class MediaRoutingTest(unittest.TestCase):
    def test_extractable_document_is_text_capability(self):
        self.assertEqual(cb.media_capability("document", "a.txt", ""), "cap_text")
        self.assertEqual(
            cb.media_capability("document", "a.pdf", "application/pdf"),
            "cap_text")
        self.assertEqual(
            cb.media_capability("document", "a.zip", "application/zip"),
            "cap_file")
        self.assertEqual(cb.media_capability("photo"), "cap_image")

    def test_audio_format_map(self):
        self.assertEqual(cb.audio_format("audio/mp4", ""), "m4a")
        self.assertEqual(cb.audio_format("", "x.aac"), "aac")
        self.assertEqual(cb.audio_format("audio/webm", ""), "webm")
        self.assertEqual(cb.audio_format("audio/ogg", ""), "ogg")

    def test_photo_largest_dimensions_not_file_size(self):
        msg = {"photo": [
            {"file_id": "compressed-big", "file_size": 999,
             "width": 100, "height": 100},
            {"file_id": "large-dims", "file_size": 10,
             "width": 2000, "height": 1000}]}
        self.assertEqual(cb.Bot.extract_media(msg)["file_id"], "large-dims")

    def test_content_parts_and_usage_fallback(self):
        self.assertEqual(cb.extract_content_text(
            [{"type": "text", "text": "سلام "},
             {"type": "text", "text": {"value": "دنیا"}}]), "سلام دنیا")
        self.assertEqual(cb.usage_tokens(
            {"prompt_tokens": 3, "completion_tokens": 4}), 7)
        self.assertEqual(cb.usage_tokens({"total_tokens": 9,
                                          "prompt_tokens": 3}), 9)


class _StreamResp:
    status = 200

    def __init__(self, chunks):
        self.chunks = list(chunks)

    def read1(self, n):
        return self.chunks.pop(0) if self.chunks else b""

    def read(self, n=-1):
        return b""


def stream_client(chunks):
    client = cb.ProviderClient("http://example.com/v1", "key")
    orig = cb.http.client.HTTPConnection

    class FakeConn:
        def __init__(self, host, port, timeout=None):
            self.sock = None

        def request(self, *a, **kw):
            pass

        def getresponse(self):
            return _StreamResp(chunks)

        def close(self):
            pass

    cb.http.client.HTTPConnection = FakeConn
    return client, orig


class StreamingTest(unittest.TestCase):
    def tearDown(self):
        if hasattr(self, "_orig"):
            cb.http.client.HTTPConnection = self._orig

    def _run(self, chunks):
        client, self._orig = stream_client(chunks)
        return client.chat_stream({"model": "m", "messages": []})

    def test_final_line_without_newline_and_list_parts_and_usage(self):
        body = (b': keepalive\n'
                b'data: {"choices":[{"delta":{"role":"assistant",'
                b'"reasoning_content":"thinking"}}]}\n'
                b'data: {"choices":[{"delta":{"content":'
                b'[{"type":"text","text":"salam "}]}},'
                b'{"delta":{"content":"IGNORED"}}],'
                b'"usage":{"prompt_tokens":2,"completion_tokens":3}}\n'
                b'data: {"choices":[{"delta":{"content":"donya"}}]}')
        content, tokens, usage = self._run([body])
        self.assertEqual(content, "salam donya")
        self.assertEqual(tokens, 5)
        self.assertEqual(usage, {"prompt_tokens": 2,
                                 "completion_tokens": 3})

    def test_inband_error_raises_with_status(self):
        body = b'data: {"error":{"message":"no quota","code":429}}\n'
        with self.assertRaises(cb.ModelError) as ctx:
            self._run([body])
        self.assertEqual(ctx.exception.status, 429)

    def test_whitespace_only_is_empty(self):
        body = b'data: {"choices":[{"delta":{"content":"   "}}]}\n'
        with self.assertRaises(cb.ModelError):
            self._run([body])

    def test_nonstream_malformed_json_and_list_content(self):
        client = cb.ProviderClient("http://example.com/v1", "key")
        orig = cb._http_raw
        try:
            cb._http_raw = lambda *a, **kw: (200, b"not json", {})
            with self.assertRaises(cb.ModelError):
                client.chat_nonstream({"model": "m", "messages": []})
            cb._http_raw = lambda *a, **kw: (200, json.dumps({
                "choices": [{"message": {"content": [
                    {"type": "text", "text": "hi"}]}}],
                "usage": {"prompt_tokens": 1, "completion_tokens": 2},
            }).encode(), {})
            content, tokens, ok, usage = client.chat_nonstream(
                {"model": "m", "messages": []})
            self.assertEqual((content, tokens, ok), ("hi", 3, True))
            self.assertEqual(usage["prompt_tokens"], 1)
        finally:
            cb._http_raw = orig


class RedirectRetryTest(unittest.TestCase):
    def setUp(self):
        self.instances = []
        self.headers_seen = []
        outer = self

        class Resp:
            will_close = False

            def __init__(self, status, location=None):
                self.status = status
                self.location = location

            def read(self):
                return b'{"ok": true}'

            def getheader(self, name):
                return self.location if name == "Location" else None

            def getheaders(self):
                return []

        self.Resp = Resp
        self.responses = []
        self.fail_response = [False]

        class FakeConn:
            def __init__(self, host, port, timeout=None, context=None):
                self.host = host
                self.sock = None
                self.timeout = timeout
                outer.instances.append(self)

            def request(self, method, path, body=None, headers=None):
                outer.headers_seen.append((self.host, dict(headers or {})))

            def getresponse(self):
                if outer.fail_response[0]:
                    outer.fail_response[0] = False
                    raise http.client.RemoteDisconnected("dropped")
                return outer.responses.pop(0)

            def close(self):
                pass

        self.orig = cb.http.client.HTTPSConnection
        cb.http.client.HTTPSConnection = FakeConn
        cb._http_local.pool = {}

    def tearDown(self):
        cb.http.client.HTTPSConnection = self.orig
        cb._http_local.pool = {}

    def test_redirect_cross_host_strips_authorization(self):
        self.responses = [self.Resp(302, "https://other.example/x"),
                          self.Resp(200)]
        cb._http_raw("https://api.example.com/v1/chat", "POST", b"{}",
                     {"Authorization": "Bearer secret"}, 5)
        self.assertEqual(self.headers_seen[0][1].get("Authorization"),
                         "Bearer secret")
        self.assertNotIn("Authorization", self.headers_seen[1][1])

    def test_ambiguous_post_on_reused_connection_not_retried(self):
        self.responses = [self.Resp(200)]
        cb._http_raw("https://api.example.com/a", "POST", b"{}", {}, 5)
        self.fail_response[0] = True
        with self.assertRaises(Exception):
            cb._http_raw("https://api.example.com/a", "POST", b"{}", {}, 5)
        self.assertEqual(len(self.instances), 1)

    def test_get_on_reused_connection_retried(self):
        self.responses = [self.Resp(200), self.Resp(200)]
        cb._http_raw("https://api.example.com/a", "GET", None, {}, 5)
        self.fail_response[0] = True
        status, _, _ = cb._http_raw("https://api.example.com/a", "GET",
                                    None, {}, 5)
        self.assertEqual(status, 200)
        self.assertEqual(len(self.instances), 2)


def bare_bot():
    bot = make_bot(FakeDB())
    bot._pending_cache[42] = None
    return bot


class PendingSafetyTest(unittest.TestCase):
    def test_sensitive_key_pending_not_replaced_and_sync_persist(self):
        writes = []
        bot = make_bot(FakeDB(lambda sql, params: writes.append(sql) or []))
        bot._pending_cache[42] = None
        bot.set_pending(42, "add_provider_key", {"name": "x"})
        # Synchronous: persisted before set_pending returned.
        self.assertTrue(any("INSERT INTO chat_pending" in q for q in writes))
        self.assertFalse(bot.ask_text(42, user_row(), "add_user", "prompt"))
        self.assertEqual(bot.get_pending(42)["kind"], "add_provider_key")
        bot.clear_pending(42)
        self.assertTrue(any("DELETE FROM chat_pending" in q for q in writes))
        self.assertIsNone(bot.get_pending(42))

    def test_navigation_clears_pending_but_pm_keeps(self):
        bot = bare_bot()
        bot.show_conversations = lambda *a: None
        bot.set_pending(42, "add_user")
        bot.dispatch_callback(user_row(), 42, 1, "convs:0")
        self.assertIsNone(bot.get_pending(42))
        bot.set_pending(42, "provider_models:1",
                        {"models": ["a", "b"], "selected": [], "page": 0})
        bot.show_provider_models = lambda *a: None
        bot.dispatch_callback(user_row(), 42, 1, "pm:t:1:0:1")
        self.assertEqual(bot.get_pending(42)["data"]["selected"], [0])
        # Absolute state: same tap again does not toggle it off.
        bot.dispatch_callback(user_row(), 42, 1, "pm:t:1:0:1")
        self.assertEqual(bot.get_pending(42)["data"]["selected"], [0])

    def test_cancel_new_and_media_clear_pending(self):
        bot = bare_bot()
        bot.get_user = lambda uid: user_row()
        bot.new_conversation = lambda user: 5
        bot.set_pending(42, "add_user")
        bot.handle_message({"chat": {"id": 42, "type": "private"},
                            "from": {"id": 42}, "text": "/cancel"})
        self.assertIsNone(bot.get_pending(42))
        bot.set_pending(42, "add_user")
        bot.handle_message({"chat": {"id": 42, "type": "private"},
                            "from": {"id": 42}, "text": "/new"})
        self.assertIsNone(bot.get_pending(42))
        handled = []
        bot.handle_media = lambda user, chat_id, media: handled.append(media)
        bot.set_pending(42, "add_user")
        bot.handle_message({"chat": {"id": 42, "type": "private"},
                            "from": {"id": 42},
                            "photo": [{"file_id": "p", "width": 1,
                                       "height": 1}]})
        self.assertIsNone(bot.get_pending(42))
        self.assertEqual(len(handled), 1)

    def test_pm_ok_zero_selected_keeps_flow(self):
        bot = bare_bot()
        bot.set_pending(42, "provider_models:1",
                        {"models": ["a"], "selected": [], "page": 0})
        shown = []
        bot.show_provider_models = lambda *a: shown.append(a)
        bot.dispatch_callback(user_row(), 42, 1, "pm:ok:1")
        self.assertIsNotNone(bot.get_pending(42))
        self.assertTrue(shown)
        self.assertIn("انتخاب کن", bot.tg.sent[-1][1])


class AccessGateTest(unittest.TestCase):
    def test_private_chat_only(self):
        bot = bare_bot()
        bot.get_user = lambda uid: user_row()
        bot.handle_message({"chat": {"id": -5, "type": "group"},
                            "from": {"id": 42}, "text": "سلام"})
        self.assertEqual(bot.tg.sent, [])
        bot.handle_callback({"id": "1", "from": {"id": 42}, "data": "home",
                             "message": {"message_id": 1, "chat": {
                                 "id": -5, "type": "supergroup"}}})
        self.assertEqual(bot.tg.sent, [])

    def test_settings_owner_only_and_sel_gates(self):
        bot = bare_bot()
        calls = []
        bot.show_settings = lambda *a: calls.append("settings")
        bot.show_home = lambda *a: calls.append("home")
        bot.show_select_model = lambda *a: calls.append("select")
        bot._pending_cache[99] = None
        non_owner = user_row(telegram_id=99, is_owner=0, allow_manual=0)
        bot.dispatch_callback(non_owner, 99, 1, "settings")
        bot.dispatch_callback(non_owner, 99, 1, "sel:auto")
        self.assertEqual(calls, ["home", "home"])
        self.assertEqual(bot.db.queries, [])
        # sel validates enabled/provider/cap_text
        bot.get_model = lambda mid: model(5, 1, cap_text=0)
        allowed = user_row(telegram_id=99, is_owner=0, allow_manual=1)
        bot.dispatch_callback(allowed, 99, 1, "sel:5")
        self.assertEqual(bot.db.queries, [])
        bot.get_model = lambda mid: model(5, 1, cap_text=1)
        bot.dispatch_callback(allowed, 99, 1, "sel:5")
        self.assertTrue(any("selected_model_id" in q
                            for q, _ in bot.db.queries))

    def test_malformed_model_cap_no_crash_and_confirm_label(self):
        bot = bare_bot()
        shown = []
        bot.show_model = lambda *a: shown.append(a)
        bot.dispatch_callback(user_row(), 42, 1, "model:cap:5")
        bot.dispatch_callback(user_row(), 42, 1, "model:cap:5:zz:1")
        self.assertEqual(len(shown), 2)
        keyboards = []
        bot.show_screen = lambda chat_id, text, kb, mid=None: keyboards.append(kb)
        bot.confirm_screen(42, "تست؟", "model:igty:5", "model:5",
                           yes_label="✅ بله، تست کن")
        self.assertEqual(keyboards[0][0][0]["text"], "✅ بله، تست کن")


class AbsoluteToggleTest(unittest.TestCase):
    def test_dispatch_absolute_states(self):
        bot = bare_bot()
        bot.show_model = bot.show_provider = bot.show_user = lambda *a: None
        user = user_row()
        bot.dispatch_callback(user, 42, 1, "model:t:5:1")
        bot.dispatch_callback(user, 42, 1, "model:t:5:0")
        bot.dispatch_callback(user, 42, 1, "model:cap:5:im:1")
        bot.dispatch_callback(user, 42, 1, "prov:t:2:0")
        bot.dispatch_callback(user, 42, 1, "user:t:99:0")
        bot.dispatch_callback(user, 42, 1, "user:am:99:1")
        sqls = [q for q, _ in bot.db.queries]
        self.assertIn("enabled=1", sqls[0])
        self.assertIn("cooldown_until=0", sqls[0])  # toggle-on clears
        self.assertIn("enabled=0", sqls[1])
        self.assertNotIn("cooldown_until", sqls[1])
        self.assertIn("cap_image=?", sqls[2])
        self.assertIn("chat_providers SET enabled=?", sqls[3])
        self.assertIn("chat_users SET enabled=?", sqls[4])
        self.assertIn("allow_manual=?", sqls[5])
        # Old format still toggles.
        bot.dispatch_callback(user, 42, 1, "model:t:5")
        self.assertIn("1-enabled", bot.db.queries[-1][0])

    def test_callback_formats(self):
        self.assertEqual(cb.cb_model_toggle(5, 1), "model:t:5:1")
        self.assertEqual(cb.cb_model_cap(5, "im", 0), "model:cap:5:im:0")
        self.assertEqual(cb.cb_provider_toggle(2, 0), "prov:t:2:0")
        self.assertEqual(cb.cb_user_toggle(99, 1), "user:t:99:1")
        self.assertEqual(cb.cb_user_allow_manual(99, 0), "user:am:99:0")
        self.assertEqual(cb.cb_pm_toggle(2, 3, 1), "pm:t:2:3:1")


class ClaimTest(unittest.TestCase):
    def test_retry_atomic_claim_double_tap_and_bad_payload(self):
        rows = [[{"id": 7, "payload": json.dumps(
                    {"kind": "chat", "text": "hi"})}],
                []]
        bot = make_bot(FakeDB(lambda sql, params: rows.pop(0)))
        jobs = []
        bot.run_job = lambda fn, *a: jobs.append(a)
        bot.retry_request(user_row(), 42, 7)
        bot.retry_request(user_row(), 42, 7)
        self.assertEqual(len(jobs), 1)
        sql = bot.db.queries[0][0]
        self.assertIn("status IN ('failed', 'awaiting_media_choice')", sql)
        self.assertIn("RETURNING", sql)
        bot2 = make_bot(FakeDB(lambda sql, params: [
            {"id": 8, "payload": "not-json"}] if "RETURNING" in sql else []))
        bot2.run_job = lambda fn, *a: jobs.append(a)
        bot2.retry_request(user_row(), 42, 8)
        self.assertEqual(len(jobs), 1)  # no new job

    def test_media_cancel_only_from_awaiting(self):
        bot = bare_bot()  # FakeDB returns [] -> not awaiting
        bot.dispatch_callback(user_row(), 42, 1, "media:cancel:5")
        self.assertIn("awaiting_media_choice", bot.db.queries[-1][0])
        self.assertIn("قابل لغو نیست", bot.tg.sent[-1][1])

    def test_cap_test_double_tap_guard(self):
        bot = bare_bot()
        jobs = []
        bot.run_job = lambda fn, *a: jobs.append(a)
        bot.dispatch_callback(user_row(), 42, 1, "model:test:5")
        bot.dispatch_callback(user_row(), 42, 1, "model:test:5")
        bot.dispatch_callback(user_row(), 42, 1, "model:igty:5")
        self.assertEqual(len(jobs), 1)
        self.assertIn("در حال انجام", bot.tg.sent[-1][1])


class ChatEngineTest(unittest.TestCase):
    def _chat_bot(self, models):
        bot = bare_bot()
        bot.all_models = lambda: models
        bot.active_conversation = lambda user: {
            "id": 1, "title": "x", "summary": "", "summary_upto_id": 0}
        bot.maybe_summarize = lambda conv, cands: conv
        bot.build_context = lambda conv, user=None, exclude_ids=None: []
        bot.saved = []
        bot.save_request = lambda user, cid, payload, status="pending": (
            bot.saved.append(status) or 9)
        bot.updates = []
        bot.update_request = lambda rid, payload=None, status=None: \
            bot.updates.append(status)
        return bot

    def test_text_chat_filters_cap_text(self):
        bot = self._chat_bot([model(1, 1, cap_text=0, cap_image_gen=1)])
        bot.run_chat(user_row(), 42, {"kind": "chat", "text": "سلام"})
        self.assertEqual(bot.saved, ["processing"])
        self.assertEqual(bot.updates[-1], "failed")
        self.assertIn("متن‌پشتیبانی", bot.tg.sent[-1][1])

    def test_generic_error_cooldown_switch_notice_and_delivery_done(self):
        bot = self._chat_bot([model(1, 1), model(2, 2)])
        attempts = []

        def attempt(m, messages):
            attempts.append(m["id"])
            if m["id"] == 1:
                raise ValueError("decrypt failed")
            return "پاسخ", 10, 4, 6, False

        bot.attempt_model = attempt
        bot.run_chat(user_row(), 42,
                     {"kind": "chat", "text": "سلام", "saved_user_msg_id": 3})
        self.assertEqual(attempts, [1, 2])
        self.assertTrue(any("منتقل شد" in t for _, t in bot.tg.sent))
        self.assertTrue(any("cooldown_until" in q for q, _ in bot.db.queries))
        self.assertEqual(len(bot.tg.rich), 1)
        self.assertEqual(bot.updates[-1], "done")

    def test_delivery_failure_failed_and_retry_redelivers(self):
        bot = self._chat_bot([model(1, 1)])
        bot.attempt_model = lambda m, messages: ("پاسخ مهم", 5, 2, 3, False)
        bot.tg.send_rich = lambda *a, **kw: (_ for _ in ()).throw(
            Exception("rich down"))
        real_send = bot.tg.send
        bot.tg.send = lambda *a, **kw: (_ for _ in ()).throw(
            Exception("send down"))
        payload = {"kind": "chat", "text": "سلام", "saved_user_msg_id": 3}
        bot.run_chat(user_row(), 42, payload)
        self.assertEqual(bot.updates[-1], "failed")
        self.assertEqual(payload["answer"]["content"], "پاسخ مهم")
        # Retry: redeliver stored answer, never regenerate.
        bot.tg.send = real_send
        bot.attempt_model = lambda m, messages: (_ for _ in ()).throw(
            AssertionError("regenerated"))
        bot.run_chat(user_row(), 42, payload, request_id=9)
        self.assertEqual(bot.updates[-1], "done")
        self.assertTrue(any("پاسخ مهم" in t for _, t in bot.tg.sent))

    def test_mark_success_failure_db_errors_best_effort(self):
        bot = make_bot(FakeDB(lambda sql, params: (_ for _ in ()).throw(
            Exception("d1 down"))))
        bot.mark_model_success(model(1, 1), 100)
        kind, reason = bot.mark_model_failure(
            model(1, 1), cb.ModelError("boom", status=500))
        self.assertEqual(kind, "server")

    def test_image_delivery_failure_no_regeneration(self):
        bot = self._chat_bot([model(1, 1, cap_image_gen=1),
                              model(2, 2, cap_image_gen=1)])
        generated = []

        class Client:
            def generate_image(self, model_id, prompt):
                generated.append(model_id)
                return "b64", "aGVsbG8="

        bot.provider_client = lambda m: Client()
        bot.tg.send_photo_bytes = lambda *a: (_ for _ in ()).throw(
            Exception("photo down"))
        bot.run_image_gen(user_row(), 42, "یک گربه")
        self.assertEqual(len(generated), 1)
        self.assertEqual(bot.updates[-1], "failed")

    def test_media_cooldown_wait_and_extractable_doc_routes_text(self):
        future = int(time.time()) + 3600
        bot = self._chat_bot([model(1, 1, cap_image=1, cooldown_until=future)])
        bot.handle_media(user_row(), 42, {
            "media_kind": "photo", "file_id": "p", "file_size": 1,
            "mime": "image/jpeg", "file_name": "", "text": ""})
        self.assertIn("استراحت", bot.tg.sent[-1][1])
        self.assertNotIn("پشتیبانی نمی‌کند", bot.tg.sent[-1][1])
        self.assertEqual(bot.saved, ["failed"])
        bot2 = self._chat_bot([model(1, 1, cap_text=1, cap_file=0)])
        jobs = []
        bot2.run_job = lambda fn, *a: jobs.append(a)
        bot2.handle_media(user_row(), 42, {
            "media_kind": "document", "file_id": "d", "file_size": 1,
            "mime": "text/plain", "file_name": "a.txt", "text": ""})
        self.assertEqual(len(jobs), 1)  # no media-choice prompt


class SummaryBoundedTest(unittest.TestCase):
    def test_only_included_messages_marked_summarized(self):
        rows = [{"id": i, "role": "user", "content": "x" * 2000}
                for i in range(1, 101)]
        captured = {}

        def handler(sql, params):
            captured.setdefault("queries", []).append((sql, params))
            return rows if sql.startswith("SELECT") else []

        bot = make_bot(FakeDB(handler))

        class Client:
            def chat_nonstream(self, payload, timeout=None):
                captured["prompt"] = payload["messages"][0]["content"]
                return "خلاصه", 1, True, {}

        bot.provider_client = lambda m: Client()
        conv = {"id": 1, "summary": "", "summary_upto_id": 0}
        out = bot.maybe_summarize(conv, [model(1, 1)])
        select_sql, select_params = captured["queries"][0]
        self.assertIn("LIMIT", select_sql)
        self.assertEqual(select_params[-1], cb.SUMMARY_FETCH_LIMIT)
        self.assertLess(len(captured["prompt"]),
                        cb.SUMMARY_TRANSCRIPT_CHARS + 500)
        # 100 rows, last 20 reserved, transcript fits ~20 of 2000 chars.
        self.assertLess(out["summary_upto_id"], 80)
        self.assertGreater(out["summary_upto_id"], 0)


class StatusMessageTest(unittest.TestCase):
    def test_permanent_error_stops_editing_no_send_fallback(self):
        tg = FakeTG()
        status = cb.StatusMessage(tg, 42, model(1, 1))
        status._stop.set()  # stop background loop for determinism
        status._deleted = False
        edits = []

        def bad_edit(chat_id, message_id, text, keyboard=None,
                     fallback=True):
            edits.append(fallback)
            raise cb.ApiError("message to edit not found", status=400)

        tg.edit = bad_edit
        status._stop.clear()
        status._edit()
        self.assertEqual(edits, [False])
        self.assertTrue(status._stop.is_set())
        self.assertIsNone(status.message_id)
        self.assertEqual(len(tg.sent), 1)  # only the initial status
        status.delete()
        status._edit()  # after delete: no-op
        self.assertEqual(len(edits), 1)


class CapabilitySetupTest(unittest.TestCase):
    def test_setup_error_reported_and_stream_fallback(self):
        bot = bare_bot()
        bot.get_model = lambda mid: {"id": mid, "model_id": "m",
                                     "display_name": "m"}
        bot.provider_client = lambda m: (_ for _ in ()).throw(
            ValueError("bad key material"))
        bot.run_capability_test(42, 5)
        self.assertIn("تست شروع نشد", bot.tg.sent[-1][1])

        class Client:
            def chat_stream(self, payload, progress_deadline=None,
                            overall_cap=None):
                raise cb.ModelError("stream unsupported", status=400)

            def chat_nonstream(self, payload, timeout=None):
                return "سلام", 1, True, {}

        bot.provider_client = lambda m: Client()
        bot.run_capability_test(42, 5, image_gen_only=False)
        self.assertIn("✅ متن", bot.tg.sent[-1][1])


class PendingApplyVerifyTest(unittest.TestCase):
    def test_add_model_manual_missing_provider_honest(self):
        bot = bare_bot()  # provider lookup returns []
        bot.show_providers = lambda *a: None
        pending = {"kind": "add_model_manual:3", "data": {}}
        bot.handle_pending_text(user_row(), 42, {"message_id": 1},
                                "some-model", pending)
        self.assertIn("وجود ندارد", bot.tg.sent[-1][1])


class SqliteDB(FakeDB):
    """Real SQLite behind the FakeDB interface (schema/claim/upsert SQL
    is exercised exactly as D1 would run it)."""

    def __init__(self):
        import sqlite3
        import threading
        self.conn = sqlite3.connect(":memory:", check_same_thread=False)
        self.conn.row_factory = sqlite3.Row
        self._lock = threading.Lock()
        super().__init__(self._exec)

    def _exec(self, sql, params):
        # Bot background writer/learning threads share this connection.
        with self._lock:
            cur = self.conn.execute(sql, params)
            rows = [dict(r) for r in cur.fetchall()]
            self.conn.commit()
            return rows


def sqlite_bot():
    db = SqliteDB()
    bot = make_bot(db)
    bot._pending_cache[42] = None
    return bot, db


class Phase3PureTest(unittest.TestCase):
    def test_tehran_day_boundary(self):
        import calendar
        # 20:29:59 UTC = 23:59:59 Tehran; 20:30 UTC = Tehran midnight.
        before = calendar.timegm((2026, 1, 1, 20, 29, 59))
        after = calendar.timegm((2026, 1, 1, 20, 30, 0))
        self.assertEqual(cb.tehran_day(before), "2026-01-01")
        self.assertEqual(cb.tehran_day(after), "2026-01-02")
        self.assertEqual(cb.seconds_until_tehran_midnight(before), 1)
        self.assertEqual(cb.seconds_until_tehran_midnight(after), 86400)

    def test_usage_split(self):
        self.assertEqual(
            cb.usage_split({"prompt_tokens": 10, "completion_tokens": 5,
                            "total_tokens": 15}, 100, "x" * 40),
            (15, 10, 5, False))
        # total only: input estimated from prompt chars/4
        self.assertEqual(cb.usage_split({"total_tokens": 100}, 200, "y"),
                         (100, 50, 50, True))
        # no usage: both estimated
        self.assertEqual(cb.usage_split({}, 40, "x" * 20),
                         (15, 10, 5, True))
        self.assertEqual(cb.usage_split(None, 0, ""), (0, 0, 0, True))
        # one side + total: exact by subtraction
        self.assertEqual(
            cb.usage_split({"input_tokens": 7, "total_tokens": 10}, 0, ""),
            (10, 7, 3, False))

    def test_parse_cap_value(self):
        self.assertEqual(cb.parse_cap_value("0"), 0)
        self.assertEqual(cb.parse_cap_value("۵۰"), 50)      # Persian digits
        self.assertEqual(cb.parse_cap_value("٥٠٠"), 500)    # Arabic digits
        self.assertEqual(cb.parse_cap_value(" 1,000 "), 1000)
        for bad in ("", "-5", "1.5", "abc", "۱۲x", "نامحدود"):
            self.assertIsNone(cb.parse_cap_value(bad), bad)

    def test_parse_profile_items(self):
        raw = ('```json\n[{"category":"language","item":"فارسی و صمیمی"},'
               '{"category":"bogus","item":"حذف شود"},'
               '{"category":"other","item":"رمز عبور کاربر 1234"},'
               '{"category":"language","item":"فارسی و صمیمی"},'
               '{"category":"detail","item":"' + "ط" * 200 + '"}]\n```')
        items = cb.parse_profile_items(raw)
        self.assertEqual([i["category"] for i in items],
                         ["language", "detail"])
        self.assertLessEqual(len(items[1]["item"]), 120)
        self.assertIsNone(cb.parse_profile_items("بدون json"))
        self.assertIsNone(cb.parse_profile_items("[خراب"))
        self.assertEqual(cb.parse_profile_items("[]"), [])
        many = json.dumps([{"category": "topics", "item": "موضوع %d" % i}
                           for i in range(30)])
        self.assertEqual(len(cb.parse_profile_items(many)), 12)

    def test_answer_keyboard_copy_variants(self):
        kb = cb.answer_keyboard("سلام", 7)
        self.assertEqual(kb[0][0]["callback_data"], "ans:regen:7")
        self.assertEqual(kb[0][1]["callback_data"], "ans:cont:7")
        self.assertEqual(kb[1][0]["copy_text"], {"text": "سلام"})
        self.assertNotIn("callback_data", kb[1][0])
        self.assertEqual(kb[1][1]["callback_data"], "ans:models:7")
        long_kb = cb.answer_keyboard("x" * 257, 7)
        self.assertEqual(long_kb[1][0]["callback_data"], "ans:copy:7")
        self.assertNotIn("copy_text", long_kb[1][0])
        edge = cb.answer_keyboard("x" * 256, 7)
        self.assertIn("copy_text", edge[1][0])


class Phase3SchemaTest(unittest.TestCase):
    def test_ensure_schema_migrates_old_tables_idempotently(self):
        bot, db = sqlite_bot()
        # Pre-phase-3 shape for the two altered tables.
        db.conn.execute(
            "CREATE TABLE chat_users (telegram_id INTEGER PRIMARY KEY,"
            " is_owner INTEGER, enabled INTEGER, mode TEXT DEFAULT 'auto',"
            " selected_model_id INTEGER, allow_manual INTEGER DEFAULT 1,"
            " created_at INTEGER, last_seen_at INTEGER)")
        db.conn.execute(
            "CREATE TABLE chat_messages (id INTEGER PRIMARY KEY"
            " AUTOINCREMENT, conversation_id INTEGER, user_id INTEGER,"
            " role TEXT, content TEXT, media_kind TEXT DEFAULT '',"
            " media_file_id TEXT DEFAULT '', media_name TEXT DEFAULT '',"
            " model_name TEXT DEFAULT '', tokens INTEGER DEFAULT 0,"
            " created_at INTEGER)")
        bot.ensure_schema()
        bot.ensure_schema()  # idempotent
        user_cols = {r[1] for r in db.conn.execute(
            "PRAGMA table_info(chat_users)")}
        self.assertTrue({"active_conversation_id", "daily_msg_cap",
                         "daily_token_cap", "learning_enabled"} <= user_cols)
        msg_cols = {r[1] for r in db.conn.execute(
            "PRAGMA table_info(chat_messages)")}
        self.assertTrue({"tokens_in", "tokens_out", "tokens_est"} <= msg_cols)
        tables = {r[0] for r in db.conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table'")}
        self.assertTrue({"chat_profile_items", "chat_profile_state",
                         "chat_usage", "chat_model_usage"} <= tables)
        owner = db.conn.execute(
            "SELECT daily_msg_cap, learning_enabled FROM chat_users"
            " WHERE telegram_id=42").fetchone()
        self.assertEqual(tuple(owner), (0, 1))


class Phase3CapsUsageTest(unittest.TestCase):
    def setUp(self):
        self.bot, self.db = sqlite_bot()
        self.bot.ensure_schema()

    def test_record_usage_upserts_and_learning_not_counted(self):
        bot = self.bot
        bot.record_usage(42, "m1", 10, 5, False)
        bot.record_usage(42, "m1", 4, 6, True)
        bot.record_usage(42, "m1", 100, 50, False, count_message=False)
        usage = bot.today_usage(42)
        self.assertEqual(usage, {"messages": 2, "tokens_in": 114,
                                 "tokens_out": 61, "tokens_est": 10})
        row = self.db.conn.execute(
            "SELECT messages, tokens FROM chat_model_usage"
            " WHERE user_id=42 AND model_name='m1'").fetchone()
        self.assertEqual(tuple(row), (2, 175))

    def test_check_caps_blocks_and_marks_failed(self):
        bot = self.bot
        bot.record_usage(42, "m1", 10, 5, False)
        bot.record_usage(42, "m1", 10, 5, False)
        user = user_row(daily_msg_cap=2)
        rid = bot.save_request(user, 1, {"kind": "chat", "text": "سلام"},
                               status="processing")
        self.assertFalse(bot.check_caps(user, 42, rid,
                                        {"kind": "chat", "text": "سلام"}))
        status = self.db.conn.execute(
            "SELECT status FROM chat_requests WHERE id=?",
            (rid,)).fetchone()[0]
        self.assertEqual(status, "failed")
        self.assertIn("سقف روزانه", bot.tg.sent[-1][1])
        self.assertIn("نیمه‌شب تهران", bot.tg.sent[-1][1])
        # Token cap and unlimited/under-cap paths.
        self.assertFalse(bot.check_caps(user_row(daily_token_cap=30), 42))
        self.assertTrue(bot.check_caps(user_row(daily_token_cap=31), 42))
        self.assertTrue(bot.check_caps(user_row(), 42))

    def test_cap_pending_accepts_persian_digits_rejects_invalid(self):
        bot = self.bot
        bot.get_user = lambda uid: user_row(telegram_id=uid)
        bot.show_user = lambda *a: None
        pending = {"kind": "set_msg_cap:99", "data": {}}
        bot.set_pending(42, "set_msg_cap:99")
        handled = bot.handle_pending_text(user_row(), 42,
                                          {"message_id": 1}, "abc", pending)
        self.assertTrue(handled)
        self.assertIsNotNone(bot.get_pending(42))  # re-ask keeps pending
        self.assertIn("عدد صحیح", bot.tg.sent[-1][1])
        bot.handle_pending_text(user_row(), 42, {"message_id": 2}, "۲۵",
                                pending)
        self.assertIsNone(bot.get_pending(42))
        sqls = [q for q, _ in self.db.queries]
        self.assertTrue(any("daily_msg_cap=?" in q for q in sqls))


class Phase3ProfileTest(unittest.TestCase):
    def setUp(self):
        self.bot, self.db = sqlite_bot()
        self.bot.ensure_schema()

    def _seed_messages(self, n=3, user_id=42):
        for i in range(n):
            self.db.conn.execute(
                "INSERT INTO chat_messages (conversation_id, user_id, role,"
                " content, media_kind, created_at)"
                " VALUES (1, ?, 'user', ?, '', ?)",
                (user_id, "پیام %d درباره پروژه" % i, int(time.time())))
        self.db.conn.commit()

    def test_learning_threshold_submits_at_eight(self):
        bot = self.bot
        submitted = []
        bot._bg_pool = type("Pool", (), {
            "submit": lambda self, fn, *a: submitted.append((fn, a))})()
        self.db.conn.execute(
            "INSERT INTO chat_profile_state (user_id, msgs_since)"
            " VALUES (42, 6)")
        self.db.conn.commit()
        bot.maybe_trigger_learning(user_row(), preferred_model=model(1, 1))
        self.assertEqual(submitted, [])  # 7 < 8
        bot.maybe_trigger_learning(user_row(), preferred_model=model(1, 1))
        self.assertEqual(len(submitted), 1)  # 8 -> learn
        bot.maybe_trigger_learning(user_row(learning_enabled=0))
        state = self.db.conn.execute(
            "SELECT msgs_since FROM chat_profile_state WHERE user_id=42"
        ).fetchone()[0]
        self.assertEqual(state, 8)  # disabled: not counted

    def test_learn_profile_replaces_items_and_records_usage(self):
        bot = self.bot
        self._seed_messages(3)
        self.db.conn.execute(
            "INSERT INTO chat_profile_items (user_id, category, item,"
            " created_at, updated_at) VALUES (42, 'other', 'قدیمی', 1, 1)")
        self.db.conn.commit()

        class Client:
            def chat_nonstream(self, payload, timeout=None):
                assert payload["max_tokens"] == 600
                return ('[{"category":"language","item":"فارسی صمیمی"},'
                        '{"category":"topics","item":"پروژه ربات"}]',
                        30, True, {"prompt_tokens": 20,
                                   "completion_tokens": 10})

        bot.provider_client = lambda m: Client()
        self.assertTrue(bot.learn_profile(user_row(),
                                          preferred_model=model(1, 1)))
        items = bot.profile_items(42)
        self.assertEqual([i["item"] for i in items],
                         ["فارسی صمیمی", "پروژه ربات"])
        state = self.db.conn.execute(
            "SELECT msgs_since, last_msg_id FROM chat_profile_state"
            " WHERE user_id=42").fetchone()
        self.assertEqual(state[0], 0)
        self.assertGreater(state[1], 0)
        usage = bot.today_usage(42)
        self.assertEqual(usage["messages"], 0)  # learning not a message
        self.assertEqual(usage["tokens_in"] + usage["tokens_out"], 30)

    def test_learn_failure_keeps_items_sets_retry_sooner(self):
        bot = self.bot
        self._seed_messages(2)
        self.db.conn.execute(
            "INSERT INTO chat_profile_items (user_id, category, item,"
            " created_at, updated_at) VALUES (42, 'other', 'قدیمی', 1, 1)")
        self.db.conn.commit()
        bot.provider_client = lambda m: (_ for _ in ()).throw(
            cb.ModelError("boom", status=500))
        self.assertFalse(bot.learn_profile(user_row(),
                                           preferred_model=model(1, 1)))
        self.assertEqual([i["item"] for i in bot.profile_items(42)],
                         ["قدیمی"])
        state = self.db.conn.execute(
            "SELECT msgs_since FROM chat_profile_state WHERE user_id=42"
        ).fetchone()[0]
        self.assertEqual(state, 4)

    def test_build_context_injects_own_profile_only(self):
        bot = self.bot
        now = int(time.time())
        self.db.conn.execute(
            "INSERT INTO chat_messages (conversation_id, user_id, role,"
            " content, created_at) VALUES (1, 42, 'user', 'سلام', ?)",
            (now,))
        self.db.conn.execute(
            "INSERT INTO chat_messages (conversation_id, user_id, role,"
            " content, created_at) VALUES (1, 42, 'assistant', 'درود', ?)",
            (now,))
        for uid, item in ((42, "فارسی صمیمی"), (99, "نکته کاربر دیگر")):
            self.db.conn.execute(
                "INSERT INTO chat_profile_items (user_id, category, item,"
                " created_at, updated_at) VALUES (?, 'language', ?, ?, ?)",
                (uid, item, now, now))
        self.db.conn.commit()
        conv = {"id": 1, "summary": "", "summary_upto_id": 0}
        msgs = bot.build_context(conv, user=user_row(), exclude_ids=[1])
        self.assertEqual(msgs[0]["content"], cb.SYSTEM_PROMPT)
        self.assertIn("پروفایل یادگرفته‌شده", msgs[1]["content"])
        self.assertIn("فارسی صمیمی", msgs[1]["content"])
        self.assertNotIn("کاربر دیگر", msgs[1]["content"])
        contents = [m["content"] for m in msgs]
        self.assertNotIn("سلام", contents)      # excluded id
        self.assertIn("درود", contents)
        off = bot.build_context(conv, user=user_row(learning_enabled=0))
        self.assertFalse(any("پروفایل" in m["content"] for m in off))

    def test_profile_screen_buttons_and_delete(self):
        bot = self.bot
        now = int(time.time())
        self.db.conn.execute(
            "INSERT INTO chat_profile_items (user_id, category, item,"
            " created_at, updated_at)"
            " VALUES (42, 'format', 'پاسخ کوتاه', ?, ?)", (now, now))
        self.db.conn.commit()
        bot.show_profile(42, user_row())
        text = bot.tg.sent[-1][1]
        self.assertIn("قالب پاسخ", text)
        self.assertIn("پاسخ کوتاه", text)
        callbacks = [b.get("callback_data")
                     for row in bot.tg.keyboards[-1] for b in row]
        self.assertTrue(any(c and c.startswith("pf:del:") for c in callbacks))
        self.assertIn("pf:learn:0", callbacks)
        self.assertIn("pf:now", callbacks)
        self.assertIn("pf:clear", callbacks)


class Phase3StatsTest(unittest.TestCase):
    def test_user_and_overall_stats(self):
        bot, db = sqlite_bot()
        bot.ensure_schema()
        now = int(time.time())
        db.conn.execute(
            "INSERT INTO chat_users (telegram_id, is_owner, enabled, mode,"
            " allow_manual, created_at, last_seen_at)"
            " VALUES (99, 0, 1, 'auto', 1, ?, ?)", (now, now))
        db.conn.execute(
            "INSERT INTO chat_conversations (user_id, title, created_at,"
            " updated_at) VALUES (42, 'گفت‌وگو', ?, ?)", (now, now))
        db.conn.execute(
            "INSERT INTO chat_messages (conversation_id, user_id, role,"
            " content, model_name, tokens, created_at)"
            " VALUES (1, 42, 'user', 'سلام', '', 0, ?)", (now,))
        db.conn.execute(
            "INSERT INTO chat_messages (conversation_id, user_id, role,"
            " content, model_name, tokens, created_at)"
            " VALUES (1, 42, 'assistant', 'درود', 'm1', 15, ?)", (now,))
        db.conn.commit()
        bot.record_usage(42, "m1", 10, 5, True)
        db.conn.execute(
            "UPDATE chat_users SET daily_msg_cap=10 WHERE telegram_id=42")
        db.conn.commit()
        bot.show_stats(42, user_row(daily_msg_cap=10))
        text = bot.tg.sent[-1][1]
        self.assertIn("آمار کلی", text)
        self.assertIn("m1", text)
        bot.show_stats(42, user_row(), target_id=42)
        text = bot.tg.sent[-1][1]
        self.assertIn("ورودی", text)
        self.assertIn("تخمینی", text)
        self.assertIn("باقی‌مانده: ۹", text)
        bot.show_stats(99, user_row(telegram_id=99, is_owner=0))
        self.assertIn("آمار ۹۹", bot.tg.sent[-1][1])


class Phase3AnswerActionTest(unittest.TestCase):
    def setUp(self):
        self.bot, self.db = sqlite_bot()
        self.bot.ensure_schema()
        self.payload = {"kind": "chat", "text": "سلام",
                        "conversation_id": 1, "saved_user_msg_id": 1,
                        "answer_msg_id": 2,
                        "answer": {"content": "پاسخ قبلی",
                                   "model_name": "m1", "tokens": 5}}
        self.rid = self.bot.save_request(user_row(), 1, self.payload,
                                         status="done")

    def test_claim_done_double_tap(self):
        bot = self.bot
        jobs = []
        bot.run_job = lambda fn, *a: jobs.append(a)
        bot.answer_action(user_row(), 42, self.rid, "regen")
        bot.answer_action(user_row(), 42, self.rid, "regen")
        self.assertEqual(len(jobs), 1)
        payload = jobs[0][2]
        self.assertEqual(payload["action"], "regen")
        self.assertNotIn("answer", payload)
        self.assertEqual(payload["saved_user_msg_id"], 1)
        self.assertIn("قابل تغییر نیست", bot.tg.sent[-1][1])

    def test_answer_copy_long_in_code_chunks(self):
        bot = self.bot
        payload = dict(self.payload)
        payload["answer"] = {"content": "الف " * 2000}
        bot.update_request(self.rid, payload, "done")
        bot.answer_copy(user_row(), 42, self.rid)
        self.assertTrue(all(t.startswith("<code>") and t.endswith("</code>")
                            for _, t in bot.tg.sent))
        bot.tg.sent.clear()
        bot.answer_copy(user_row(telegram_id=99, is_owner=0), 99, self.rid)
        self.assertIn("پیدا نشد", bot.tg.sent[-1][1])  # not their request

    def test_regen_and_continue_update_same_row(self):
        bot, db = self.bot, self.db
        now = int(time.time())
        db.conn.execute(
            "INSERT INTO chat_conversations (id, user_id, title,"
            " created_at, updated_at) VALUES (1, 42, 'x', ?, ?)",
            (now, now))
        db.conn.execute(
            "INSERT INTO chat_messages (id, conversation_id, user_id, role,"
            " content, created_at) VALUES (1, 1, 42, 'user', 'سلام', ?)",
            (now,))
        db.conn.execute(
            "INSERT INTO chat_messages (id, conversation_id, user_id, role,"
            " content, model_name, tokens, tokens_in, tokens_out,"
            " created_at) VALUES (2, 1, 42, 'assistant', 'پاسخ قبلی',"
            " 'm1', 5, 2, 3, ?)", (now,))
        db.conn.commit()
        bot.all_models = lambda: [model(1, 1)]
        bot.maybe_summarize = lambda conv, cands: conv
        seen = {}
        bot.build_context = lambda conv, user=None, exclude_ids=None: (
            seen.update(exclude_ids=exclude_ids) or [])
        bot.attempt_model = lambda m, messages: (
            seen.update(messages=messages) or ("ادامه متن", 7, 3, 4, False))
        payload = {"kind": "chat", "text": "سلام", "conversation_id": 1,
                   "saved_user_msg_id": 1, "answer_msg_id": 2,
                   "action": "continue"}
        bot.run_chat(user_row(), 42, payload, request_id=self.rid)
        row = db.conn.execute(
            "SELECT content, tokens FROM chat_messages WHERE id=2"
        ).fetchone()
        self.assertEqual(row[0], "پاسخ قبلی\nادامه متن")
        self.assertEqual(row[1], 12)
        self.assertEqual(seen["exclude_ids"], [1])  # answer kept in context
        self.assertEqual(seen["messages"][-1]["content"], cb.CONTINUE_PROMPT)
        self.assertEqual(payload["answer"]["content"], "ادامه متن")
        # Regen replaces the same row and hides it from context.
        bot.attempt_model = lambda m, messages: ("پاسخ تازه", 9, 4, 5, True)
        payload2 = {"kind": "chat", "text": "سلام", "conversation_id": 1,
                    "saved_user_msg_id": 1, "answer_msg_id": 2,
                    "action": "regen"}
        bot.run_chat(user_row(), 42, payload2, request_id=self.rid)
        row = db.conn.execute(
            "SELECT content, tokens, tokens_est FROM chat_messages"
            " WHERE id=2").fetchone()
        self.assertEqual(tuple(row), ("پاسخ تازه", 9, 9))
        self.assertEqual(seen["exclude_ids"], [1, 2])
        count = db.conn.execute(
            "SELECT COUNT(*) FROM chat_messages WHERE role='assistant'"
        ).fetchone()[0]
        self.assertEqual(count, 1)  # no new assistant row
        self.assertEqual(bot.today_usage(42)["messages"], 2)


class Phase3DeleteUserTest(unittest.TestCase):
    def _seed(self):
        bot, db = sqlite_bot()
        bot.ensure_schema()
        now = int(time.time())
        db.conn.execute(
            "INSERT INTO chat_users (telegram_id, is_owner, enabled, mode,"
            " allow_manual, created_at, last_seen_at)"
            " VALUES (99, 0, 1, 'auto', 1, ?, ?)", (now, now))
        db.conn.execute(
            "INSERT INTO chat_conversations (id, user_id, title,"
            " created_at, updated_at) VALUES (5, 99, 'x', ?, ?)",
            (now, now))
        db.conn.execute(
            "INSERT INTO chat_messages (conversation_id, user_id, role,"
            " content, created_at) VALUES (5, 99, 'user', 'سلام', ?)",
            (now,))
        db.conn.execute(
            "INSERT INTO chat_profile_items (user_id, category, item,"
            " created_at, updated_at)"
            " VALUES (99, 'other', 'نکته', ?, ?)", (now, now))
        db.conn.commit()
        bot.record_usage(99, "m1", 1, 1, False)
        bot.show_users = lambda *a: None
        return bot, db

    def test_delete_wipe_keeps_usage(self):
        bot, db = self._seed()
        bot.delete_user(42, 99, wipe=True)
        for table in ("chat_users", "chat_messages", "chat_conversations",
                      "chat_profile_items"):
            count = db.conn.execute(
                "SELECT COUNT(*) FROM %s WHERE %s=99"
                % (table, "telegram_id" if table == "chat_users"
                   else "user_id")).fetchone()[0]
            self.assertEqual(count, 0, table)
        self.assertEqual(bot.today_usage(99)["messages"], 1)  # kept

    def test_delete_keep_only_user_row(self):
        bot, db = self._seed()
        bot.delete_user(42, 99, wipe=False)
        self.assertIsNone(db.conn.execute(
            "SELECT 1 FROM chat_users WHERE telegram_id=99").fetchone())
        self.assertIsNotNone(db.conn.execute(
            "SELECT 1 FROM chat_messages WHERE user_id=99").fetchone())


class LauncherTest(unittest.TestCase):
    def test_env_validation_and_child_termination(self):
        path = os.path.join(os.path.dirname(__file__), "..", "main.py")
        spec = importlib.util.spec_from_file_location("launcher_main", path)
        launcher = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(launcher)
        env = dict(os.environ)
        try:
            for key in ("CHATBOT_BOT_TOKEN", "OWNER_ID", "CF_API_TOKEN",
                        "CF_ACCOUNT_ID", "CF_D1_DATABASE_ID"):
                os.environ.pop(key, None)
            self.assertEqual(len(launcher._chatbot_missing_env()), 5)
            os.environ["CHATBOT_BOT_TOKEN"] = "tok"
            self.assertIn("OWNER_ID", launcher._chatbot_missing_env())
            os.environ.update({"OWNER_ID": "42", "CF_API_TOKEN": "x",
                               "CF_ACCOUNT_ID": "a",
                               "CF_D1_DATABASE_ID": "d"})
            self.assertEqual(launcher._chatbot_missing_env(), [])
        finally:
            os.environ.clear()
            os.environ.update(env)

        class Proc:
            terminated = False

            def poll(self):
                return None

            def terminate(self):
                self.terminated = True

            def wait(self, timeout=None):
                return 0

        proc = Proc()
        launcher._chatbot_child = proc
        launcher._terminate_chatbot_child()
        self.assertTrue(proc.terminated)
        with open(path, encoding="utf-8") as fh:
            source = fh.read()
        self.assertIn('"-u", "-B"', source)
        self.assertIn("atexit.register(_terminate_chatbot_child)", source)


class D1ReadRetryTest(unittest.TestCase):
    """2026-12-19: first message after phase-3 deploy got «خطای داخلی»
    with no request row and last_seen_at untouched — the cold get_user
    SELECT hit a transient D1 failure and the whole update was lost.
    Reads retry; writes never do (duplicate INSERT risk)."""

    def _d1(self, failures):
        cfg = cb.Config(env={"CHATBOT_BOT_TOKEN": "tok", "OWNER_ID": "42",
                             "CF_API_TOKEN": "x", "CF_ACCOUNT_ID": "a",
                             "CF_D1_DATABASE_ID": "d"})
        calls = []
        orig = cb.http_json

        def fake_http_json(url, method="GET", body=None, headers=None,
                           timeout=35):
            calls.append(body["sql"])
            if len(calls) <= failures:
                raise cb.ApiError("boom", status=503)
            return {"success": True,
                    "result": [{"results": [{"telegram_id": 42}]}]}

        cb.http_json = fake_http_json
        self.addCleanup(setattr, cb, "http_json", orig)
        return cb.D1(cfg), calls

    def test_select_retries_transient_failure(self):
        d1, calls = self._d1(failures=2)
        row = d1.one("SELECT * FROM chat_users WHERE telegram_id=?", [42])
        self.assertEqual(row["telegram_id"], 42)
        self.assertEqual(len(calls), 3)

    def test_insert_never_retried(self):
        d1, calls = self._d1(failures=5)
        with self.assertRaises(cb.ApiError):
            d1.query("INSERT INTO chat_requests (user_id) VALUES (?)", [42])
        self.assertEqual(len(calls), 1)

    def test_select_gives_up_after_three(self):
        d1, calls = self._d1(failures=5)
        with self.assertRaises(cb.ApiError):
            d1.query("SELECT 1")
        self.assertEqual(len(calls), 3)


if __name__ == "__main__":
    unittest.main(verbosity=2)
