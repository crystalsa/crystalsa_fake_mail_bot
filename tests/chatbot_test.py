# -*- coding: utf-8 -*-
"""Unit tests for chatbot/main.py — stdlib only, no network, no env needed.
Run: python3 tests/chatbot_test.py
"""
import importlib.util
import os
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


if __name__ == "__main__":
    unittest.main(verbosity=2)
