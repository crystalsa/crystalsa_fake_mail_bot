# -*- coding: utf-8 -*-
"""Unit tests — stdlib only. Run: python3 -m unittest discover -s tests -v"""
import os
import re
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import main  # noqa: E402  (import must not need env vars nor start polling)

PLAIN = (
    "From: Alice <alice@example.com>\r\n"
    "To: swift-falcon-123@crystalsa.ir\r\n"
    "Subject: Hello there\r\n"
    "Content-Type: text/plain; charset=utf-8\r\n\r\n"
    "This is the body.\r\nSecond line.\r\n"
)

HTML_ONLY = (
    "From: bob@example.com\r\nTo: x@crystalsa.ir\r\nSubject: HTML mail\r\n"
    "MIME-Version: 1.0\r\nContent-Type: text/html; charset=utf-8\r\n\r\n"
    "<html><body><p>First&nbsp;paragraph</p><p>Second<br>line</p>"
    "<script>alert(1)</script></body></html>\r\n"
)

ATTACHMENT = (
    "From: carol@example.com\r\nTo: x@crystalsa.ir\r\nSubject: With file\r\n"
    "MIME-Version: 1.0\r\n"
    'Content-Type: multipart/mixed; boundary="BOUND"\r\n\r\n'
    "--BOUND\r\nContent-Type: text/plain; charset=utf-8\r\n\r\nSee attached.\r\n"
    "--BOUND\r\nContent-Type: application/pdf; name=\"report.pdf\"\r\n"
    'Content-Disposition: attachment; filename="report.pdf"\r\n'
    "Content-Transfer-Encoding: base64\r\n\r\n"
    "aGVsbG8gd29ybGQ=\r\n"  # "hello world" = 11 bytes
    "--BOUND--\r\n"
)


def persian_raw():
    import base64
    subject_b64 = base64.b64encode("سلام دنیا".encode("utf-8")).decode()
    body_b64 = base64.b64encode("این یک ایمیل آزمایشی است.".encode("utf-8")).decode()
    return (
        "From: sender@example.com\r\nTo: x@crystalsa.indevs.in\r\n"
        "Subject: =?utf-8?b?%s?=\r\nMIME-Version: 1.0\r\n"
        "Content-Type: text/plain; charset=utf-8\r\n"
        "Content-Transfer-Encoding: base64\r\n\r\n%s\r\n" % (subject_b64, body_b64)
    )


class TestParseEmail(unittest.TestCase):
    def test_plain_text(self):
        p = main.parse_email(PLAIN)
        self.assertEqual(p["subject"], "Hello there")
        self.assertIn("alice@example.com", p["sender"])
        self.assertIn("This is the body.", p["text"])
        self.assertEqual(p["attachments"], [])
        self.assertIn("This is the body.", p["preview"])

    def test_html_fallback_strips_tags_and_script(self):
        p = main.parse_email(HTML_ONLY)
        self.assertIn("First", p["text"])
        self.assertIn("Second", p["text"])
        self.assertNotIn("<p>", p["text"])
        self.assertNotIn("alert", p["text"])

    def test_persian_utf8(self):
        p = main.parse_email(persian_raw())
        self.assertEqual(p["subject"], "سلام دنیا")
        self.assertIn("این یک ایمیل آزمایشی است.", p["text"])

    def test_attachment_listing(self):
        p = main.parse_email(ATTACHMENT)
        self.assertIn("See attached.", p["text"])
        self.assertEqual(len(p["attachments"]), 1)
        att = p["attachments"][0]
        self.assertEqual(att["name"], "report.pdf")
        self.assertEqual(att["size"], 11)
        self.assertEqual(att["content_type"], "application/pdf")

    def test_empty_and_garbage_never_raise(self):
        self.assertEqual(main.parse_email("")["text"], "")
        self.assertIsInstance(main.parse_email("not an email at all")["text"], str)


class TestHelpers(unittest.TestCase):
    def test_random_local_part_format(self):
        for _ in range(50):
            part = main.random_local_part()
            self.assertRegex(part, r"^[a-z]+-[a-z]+-\d{3}$")

    def test_html_escape(self):
        self.assertEqual(main.html_escape("<b>&"), "&lt;b&gt;&amp;")
        self.assertEqual(main.html_escape(None), "")

    def test_chunking(self):
        text = "\n".join("line %d" % i for i in range(500))
        chunks = main.chunk_text(text, limit=3900)
        self.assertTrue(all(len(c) <= 3900 for c in chunks))
        self.assertGreater(len(chunks), 1)
        self.assertEqual(main.chunk_text("short"), ["short"])
        long_line = "x" * 9000
        self.assertTrue(all(len(c) <= 3900 for c in main.chunk_text(long_line)))

    def test_strip_html(self):
        self.assertEqual(main.strip_html("<p>a &amp; b</p>"), "a & b")

    def test_human_size(self):
        self.assertEqual(main.human_size(500), "500 B")
        self.assertIn("KB", main.human_size(2048))


class TestCallbacks(unittest.TestCase):
    def test_roundtrip(self):
        self.assertEqual(main.decode_callback(main.cb_domain(1)), ("domain", (1,)))
        self.assertEqual(main.decode_callback(main.cb_view(42)), ("view", (42,)))
        self.assertEqual(main.decode_callback(main.cb_delete_ask("Shop@Crystalsa.IR")),
                         ("delete_ask", ("shop@crystalsa.ir",)))
        self.assertEqual(main.decode_callback(main.cb_delete_yes("a@b.ir")),
                         ("delete_yes", ("a@b.ir",)))
        self.assertEqual(main.decode_callback("home"), ("home", ()))
        self.assertEqual(main.decode_callback(main.cb_address("Swift.Falcon42@Crystalsa.IR")),
                         ("address_inbox", ("swift.falcon42@crystalsa.ir", 1)))
        self.assertEqual(
            main.decode_callback(main.cb_address_page(3, "Swift.Falcon42@Crystalsa.IR")),
            ("address_inbox", ("swift.falcon42@crystalsa.ir", 3)))
        self.assertEqual(main.decode_callback(main.cb_delete_email(7)),
                         ("delete_email", (7,)))
        self.assertEqual(main.decode_callback("noop"), ("noop", ()))

    def test_callback_size_limit(self):
        long_addr = "a" * 30 + "@crystalsa.indevs.in"
        for data in (main.cb_delete_ask(long_addr), main.cb_delete_yes(long_addr),
                     main.cb_domain(9), main.cb_view(999999999)):
            self.assertTrue(main.callback_ok(data), data)

    def test_malformed(self):
        for bad in ("", "zzz", "d:x", "v:", "x:1", None,
                    "a:not-an-address", "a:has space@x.ir", "a:'quote@x.ir",
                    'a:"quote@x.ir', "a:@x.ir", "a:x@",
                    "p:0:a@x.ir", "p:-1:a@x.ir", "p:x:a@x.ir",
                    "p:2:not-an-address", "p:2", "del:x", "del:"):
            self.assertEqual(main.decode_callback(bad), ("unknown", ()))


class TestInboxAddresses(unittest.TestCase):
    def test_merge_union_counts_and_sort(self):
        entries = main.merge_inbox_addresses(
            ["zeta@crystalsa.ir", "alpha@crystalsa.ir", "busy@crystalsa.ir"],
            [{"recipient": "busy@crystalsa.ir", "c": 3, "m": 10},
             {"recipient": "deleted@crystalsa.ir", "c": 1, "m": 20},
             {"recipient": "old@crystalsa.ir", "c": 5, "m": 5},
             {"recipient": "not an address", "c": 9, "m": 99}])
        self.assertEqual(
            [(e["address"], e["count"]) for e in entries],
            [("deleted@crystalsa.ir", 1),   # deleted rule, newest mail first
             ("busy@crystalsa.ir", 3),
             ("old@crystalsa.ir", 5),
             ("alpha@crystalsa.ir", 0),     # zero-mail, alphabetical
             ("zeta@crystalsa.ir", 0)])

    def test_valid_address(self):
        self.assertTrue(main.valid_address("a.b-1@crystalsa.indevs.in"))
        for bad in ("", "no-at", "a b@x.ir", "a@x ir", "'a@x.ir", None):
            self.assertFalse(main.valid_address(bad), bad)


class TestConfigAndRules(unittest.TestCase):
    def test_config_parses_domains_json(self):
        cfg = main.Config({
            "BOT_TOKEN": "x", "OWNER_ID": "123", "CF_API_TOKEN": "y",
            "CF_ACCOUNT_ID": "a", "CF_D1_DATABASE_ID": "d",
            "DOMAINS_JSON": '{"crystalsa.ir": "zone1", "crystalsa.indevs.in": "zone2"}',
        })
        self.assertEqual(cfg.domains,
                         [("crystalsa.ir", "zone1"), ("crystalsa.indevs.in", "zone2")])
        self.assertEqual(cfg.worker_name, "crystalsa-mail-bridge")
        self.assertEqual(cfg.missing(), [])

    def test_config_missing_and_bad_json(self):
        cfg = main.Config({"DOMAINS_JSON": "not json"})
        self.assertIn("BOT_TOKEN", cfg.missing())
        self.assertIn("DOMAINS_JSON", cfg.missing())

    def test_rule_helpers(self):
        rule = {"name": "tg-bot:swift-falcon-123@crystalsa.ir",
                "matchers": [{"type": "literal", "field": "to",
                              "value": "swift-falcon-123@crystalsa.ir"}],
                "actions": [{"type": "worker", "value": ["crystalsa-mail-bridge"]}]}
        self.assertTrue(main.is_bot_rule(rule, "crystalsa-mail-bridge"))
        self.assertEqual(main.rule_address(rule), "swift-falcon-123@crystalsa.ir")
        other = {"name": "manual", "matchers": [], "actions": [
            {"type": "forward", "value": ["someone@example.com"]}]}
        self.assertFalse(main.is_bot_rule(other, "crystalsa-mail-bridge"))


class TestFailover(unittest.TestCase):
    def test_heartbeat_staleness(self):
        self.assertFalse(main.is_heartbeat_stale(950, 1000, 90))
        self.assertTrue(main.is_heartbeat_stale(900, 1000, 90))
        self.assertTrue(main.is_heartbeat_stale(None, 1000, 90))
        self.assertTrue(main.is_heartbeat_stale("garbage", 1000, 90))
        self.assertEqual(main.heartbeat_age(1200, 1000), 0.0)  # clock skew

    def test_heartbeat_action_state_machine(self):
        # Active primary keeps writing.
        self.assertEqual(main.heartbeat_action("primary", 990, 1000, 90), "write")
        self.assertEqual(main.heartbeat_action(None, None, 1000, 90), "write")
        # Backup active, heartbeat fresh: do not fight it (anti-flap).
        self.assertEqual(main.heartbeat_action("worker", 990, 1000, 90), "wait")
        # Backup active, heartbeat stale: we are back, reclaim.
        self.assertEqual(main.heartbeat_action("worker", 900, 1000, 90), "reclaim")
        self.assertEqual(main.heartbeat_action("worker", None, 1000, 90), "reclaim")

    def test_should_notify_only_when_not_worker(self):
        self.assertTrue(main.should_notify("primary"))
        self.assertTrue(main.should_notify(None))
        self.assertFalse(main.should_notify("worker"))

    def test_merge_last_notified_migration(self):
        # First ever run: skip old mail up to MAX(id)...
        self.assertEqual(main.merge_last_notified(None, None, 100), 100)
        # ...but never below a higher local state.json value.
        self.assertEqual(main.merge_last_notified(None, 150, 100), 150)
        self.assertEqual(main.merge_last_notified(None, 50, 100), 100)
        # Later runs: max of shared and local, MAX(id) ignored.
        self.assertEqual(main.merge_last_notified("7", 5, 100), 7)
        self.assertEqual(main.merge_last_notified("7", 9, 100), 9)
        self.assertEqual(main.merge_last_notified("garbage", None, 3), 3)

    def test_failover_config_defaults_and_overrides(self):
        cfg = main.Config({})
        self.assertEqual(cfg.instance_name, "wispbyte")
        self.assertEqual(cfg.heartbeat_seconds, 30)
        self.assertEqual(cfg.poll_seconds, 30)
        self.assertEqual(cfg.failover_after_seconds, 90)
        # Idle-CPU floors: an old .env cannot re-enable hot polling.
        cfg = main.Config({"INSTANCE_NAME": "srv2", "HEARTBEAT_SECONDS": "10",
                           "POLL_SECONDS": "5",
                           "FAILOVER_AFTER_SECONDS": "120"})
        self.assertEqual(cfg.instance_name, "srv2")
        self.assertEqual(cfg.heartbeat_seconds, 30)
        self.assertEqual(cfg.poll_seconds, 30)
        self.assertEqual(cfg.failover_after_seconds, 120)

    def test_schema_ensures_run_once_per_process(self):
        bot = main.Bot.__new__(main.Bot)
        import threading as _t
        bot._ensured = set()
        bot._ensure_lock = _t.Lock()
        calls = []
        class FakeCF:
            def d1_query(self, sql, params=None):
                calls.append(sql)
                return []
        bot.cf = FakeCF()
        for _ in range(5):
            bot.ensure_bot_state_table()
            bot.ensure_bot_messages_table()
        self.assertEqual(len(calls), 2)

    def test_http_connection_reused(self):
        import http.client as _hc
        instances = []
        class FakeResp:
            status = 200
            will_close = False
            def read(self):
                return b'{"ok": true, "result": {}}'
            def getheader(self, name):
                return None
        class FakeConn:
            sock = None
            timeout = None
            def __init__(self, host, port, timeout=None, context=None):
                instances.append(self)
            def request(self, method, path, body=None, headers=None):
                pass
            def getresponse(self):
                return FakeResp()
            def close(self):
                pass
        orig = main.http.client.HTTPSConnection
        main.http.client.HTTPSConnection = FakeConn
        main._http_local.pool = {}
        try:
            main.http_json("https://api.telegram.org/botX/getMe",
                           method="POST", body={})
            main.http_json("https://api.telegram.org/botX/sendMessage",
                           method="POST", body={})
        finally:
            main.http.client.HTTPSConnection = orig
            main._http_local.pool = {}
        self.assertEqual(len(instances), 1)


if __name__ == "__main__":
    unittest.main()


class TestPaginationAndDeleteWord(unittest.TestCase):
    def test_fa_digits(self):
        self.assertEqual(main.fa_digits(3), "۳")
        self.assertEqual(main.fa_digits(10), "۱۰")
        self.assertEqual(main.fa_digits(0), "۰")
        self.assertEqual("%s از %s" % (main.fa_digits(3), main.fa_digits(10)),
                         "۳ از ۱۰")

    def test_paginate_five_per_page_and_clamp(self):
        self.assertEqual(main.paginate(0, 1), (1, 1, 0))       # empty: ۱ از ۱
        self.assertEqual(main.paginate(5, 1), (1, 1, 0))
        self.assertEqual(main.paginate(6, 2), (2, 2, 5))
        self.assertEqual(main.paginate(50, 3), (3, 10, 10))
        self.assertEqual(main.paginate(50, 99), (10, 10, 45))  # clamp high
        self.assertEqual(main.paginate(50, 0), (1, 10, 0))     # clamp low
        self.assertEqual(main.paginate(50, "x"), (1, 10, 0))
        self.assertEqual(main.INBOX_PAGE_SIZE, 5)

    def test_delete_word(self):
        for good in ("حذف", " حذف ", "حذف کن"):
            self.assertTrue(main.is_delete_word(good), good)
        for bad in ("", "حذفش کن", "delete", "/start", None):
            self.assertFalse(main.is_delete_word(bad), bad)

    def test_fa_datetime_line(self):
        self.assertEqual(main.fa_datetime_line("2026-12-16T18:03:00Z"),
                         "📅 چهارشنبه ۲۵ آذر ۱۴۰۵ - ساعت ۲۱:۳۳ تهران")
        self.assertEqual(main.fa_datetime_line("2026-03-20T20:30:00Z"),
                         "📅 شنبه ۱ فروردین ۱۴۰۵ - ساعت ۰۰:۰۰ تهران")
        self.assertEqual(main.fa_datetime_line("bad"), "")
        self.assertEqual(main.fa_datetime_line(""), "")

    def test_email_html_to_rich(self):
        out = main.email_html_to_rich(
            '<html><head><style>x{}</style><script>alert(1)</script></head>'
            '<body><h1>سلام</h1><p>متن <b>مهم</b> و '
            '<a href="https://example.com">لینک</a> و '
            '<a href="javascript:evil()">بد</a></p><div>خط دوم</div>'
            '<img src="https://tracker.example/p.gif" alt="لوگو"></body></html>')
        self.assertIn("<h1>سلام</h1>", out)
        self.assertIn('<a href="https://example.com">لینک</a>', out)
        self.assertNotIn("javascript:", out)
        self.assertNotIn("alert", out)
        self.assertIn('<a href="https://tracker.example/p.gif">🖼️ لوگو</a>', out)
        self.assertNotIn("<img", out)
        self.assertEqual(main.email_html_to_rich(""), "")
        self.assertEqual(main.email_html_to_rich("<p>بدون بستن <b>بولد"),
                         "<p>بدون بستن <b>بولد</b></p>")

    def test_view_url_signature(self):
        class Cfg:
            bot_token = "TESTTOKEN"
            view_base_url = "https://example.workers.dev"
        self.assertEqual(
            main.view_url(Cfg(), 13, exp=1799999999),
            "https://example.workers.dev/view/13?exp=1799999999&sig="
            "3cc35096cced5caa93f388d095ca1b807688cc798d99906c129832a52bdee9fb")

class NewFeaturesTest(unittest.TestCase):
    def test_callbacks(self):
        self.assertEqual(main.decode_callback("search"), ("search", ()))
        self.assertEqual(main.decode_callback("starred"), ("starred", ()))
        self.assertEqual(main.decode_callback("sp:2"), ("starred_page", (2,)))
        self.assertEqual(main.decode_callback("qp:3"), ("search_page", (3,)))
        self.assertEqual(main.decode_callback("star:5"), ("toggle_star", (5,)))
        self.assertEqual(main.decode_callback("att:5"), ("attachments", (5,)))
        self.assertEqual(main.decode_callback("cr:1"), ("create_random", (1,)))
        self.assertEqual(main.decode_callback("cn:0"), ("create_custom", (0,)))

    def test_valid_local_part(self):
        self.assertTrue(main.valid_local_part("shop"))
        self.assertTrue(main.valid_local_part("my.shop-1"))
        self.assertFalse(main.valid_local_part("a"))
        self.assertFalse(main.valid_local_part("admin"))
        self.assertFalse(main.valid_local_part("bad name"))
        self.assertFalse(main.valid_local_part("-shop"))

    def test_like_pattern_escapes(self):
        self.assertEqual(main.like_pattern("a%b_c"), "%a\\%b\\_c%")

    def test_attachment_data(self):
        import base64
        raw = ("From: a@b.c\r\nSubject: T\r\nMIME-Version: 1.0\r\n"
               "Content-Type: multipart/mixed; boundary=x\r\n\r\n"
               "--x\r\nContent-Type: text/plain\r\n\r\nhi\r\n"
               "--x\r\nContent-Type: application/pdf; name=\"f.pdf\"\r\n"
               "Content-Disposition: attachment; filename=\"f.pdf\"\r\n"
               "Content-Transfer-Encoding: base64\r\n\r\n"
               + base64.b64encode(b"PDFDATA").decode() + "\r\n--x--\r\n")
        att = main.parse_email(raw)["attachments"]
        self.assertEqual(att[0]["data"], b"PDFDATA")

    def test_merge_unread(self):
        entries = main.merge_inbox_addresses(
            [], [{"recipient": "a@b.ir", "c": 3, "m": 9, "u": 2}])
        self.assertEqual(entries[0]["unread"], 2)

class AuditFixesTest(unittest.TestCase):
    def test_rich_void_tags_do_not_swallow_body(self):
        out = main.email_html_to_rich(
            '<html><head><meta charset="utf-8"><link rel="x"></head>'
            '<body><p>سلام دنیا</p></body></html>')
        self.assertEqual(out, "<p>سلام دنیا</p>")

    def test_chunk_never_cuts_entity(self):
        chunks = main.chunk_text("x" * 3898 + "&amp;" + "y" * 500)
        self.assertTrue(chunks[1].startswith("&amp;"))

    def test_negative_callback_rejected(self):
        self.assertEqual(main.decode_callback("y:-1:abc"), ("unknown", ()))
        self.assertEqual(main.decode_callback("d:-1"), ("unknown", ()))
