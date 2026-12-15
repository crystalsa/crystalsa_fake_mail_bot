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
        rid = "a" * 32
        self.assertEqual(main.decode_callback(main.cb_delete_ask(0, rid)),
                         ("delete_ask", (0, rid)))
        self.assertEqual(main.decode_callback(main.cb_delete_yes(2, rid)),
                         ("delete_yes", (2, rid)))
        self.assertEqual(main.decode_callback("home"), ("home", ()))

    def test_callback_size_limit(self):
        rid = "f" * 32
        for data in (main.cb_delete_ask(9, rid), main.cb_delete_yes(9, rid),
                     main.cb_domain(9), main.cb_view(999999999)):
            self.assertTrue(main.callback_ok(data), data)

    def test_malformed(self):
        for bad in ("", "zzz", "d:x", "v:", "x:1", None):
            self.assertEqual(main.decode_callback(bad), ("unknown", ()))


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


if __name__ == "__main__":
    unittest.main()
