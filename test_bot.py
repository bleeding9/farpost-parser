import re
import unittest
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import requests

import bot

FIXTURE = Path(__file__).with_name("fixture_page.html").read_bytes()


class ParseListings(unittest.TestCase):
    def test_real_page(self):
        listings = bot.parse_listings(FIXTURE)
        self.assertEqual(len(listings), 50)
        self.assertEqual(listings[0], {
            "id": "138864532",
            "title": "1-комнатная, улица Полковника Фесюна 17",
            "url": "https://www.farpost.ru/vladivostok/realty/sell_flats/kvartira-v-novom-dome-s-novym-remontom-i-mebelju-138864532.html",
            "price": "11 700 000₽",
            "price_m2": "276 596₽/кв.м",
            "info": "Снеговая падь, частное лицо, 42,3 кв. м., 3/19 этаж",
            "date": "вчера в 18:38",
        })
        self.assertEqual(listings[1]["id"], "138847704")


NOW = datetime(2026, 10, 29, 10, 0, tzinfo=bot.VL)


class PublishedAt(unittest.TestCase):
    def test_today_and_yesterday(self):
        self.assertEqual(bot.published_at("сегодня в 09:57", NOW), datetime(2026, 10, 29, 9, 57, tzinfo=bot.VL))
        self.assertEqual(bot.published_at("вчера в 18:38", NOW), datetime(2026, 10, 28, 18, 38, tzinfo=bot.VL))

    def test_no_time_is_unknown(self):
        self.assertIsNone(bot.published_at("27 октября", NOW))
        self.assertIsNone(bot.published_at("", NOW))


PAGE_IDS = [m.decode() for m in re.findall(rb'data-bulletin-id="(\d+)"', FIXTURE)]


def seen(ids, day="2026-10-29"):
    return dict.fromkeys(ids, day)


VERIFY_URL = "https://www.farpost.ru/verify?u=%2Fvladivostok"


def fake_page(url=bot.SEARCH_URL, content=FIXTURE, ok=True, verify_passes=False):
    """Fake Playwright page: every goto lands on the given final url with the given body."""
    def wait_for_url(*a, **kw):
        if not verify_passes:
            raise bot.PlaywrightTimeout("still on /verify")
        page.url = bot.SEARCH_URL
    page = SimpleNamespace(goto=lambda *a, **kw: SimpleNamespace(ok=ok, status=200 if ok else 503), url=url,
                           content=lambda: content, wait_for_url=wait_for_url)
    return page


class Check(unittest.TestCase):
    def setUp(self):
        self.sent = []
        self.telegram_down = False
        for name, value in [("page", fake_page()),("tg", self.fake_tg), ("CHAT_IDS", ["realtor"]), ("ADMIN_CHAT_ID", "admin")]:
            self.use(name, value)

    def use(self, name, value):
        p = patch.object(bot, name, value)
        p.start()
        self.addCleanup(p.stop)

    def fake_tg(self, method, **params):
        if self.telegram_down:
            raise requests.ConnectionError("telegram down")
        self.sent.append((method, params))

    def test_first_run_remembers_page_and_only_tells_admin(self):
        state: dict = {}
        bot.check(state, NOW)
        self.assertEqual(state["seen"], seen(PAGE_IDS))
        self.assertEqual([(m, p["chat_id"]) for m, p in self.sent], [("sendMessage", "admin")])

    def test_new_listings_go_to_realtor_oldest_first(self):
        state = {"seen": seen(PAGE_IDS[2:])}
        bot.check(state, NOW)
        self.assertEqual([(m, p["chat_id"]) for m, p in self.sent], [("sendMessage", "realtor")] * 2)
        self.assertIn("-138847704.html", self.sent[0][1]["text"])
        self.assertIn("-138864532.html", self.sent[1][1]["text"])
        self.assertIn("11 700 000₽", self.sent[1][1]["text"])
        self.assertEqual(sorted(state["seen"]), sorted(PAGE_IDS))

        self.sent.clear()
        bot.check(state, NOW)
        self.assertEqual(self.sent, [])

    def test_listing_back_after_a_month_away_is_sent_again(self):
        state = {"seen": {**seen(PAGE_IDS[1:]), "138864532": "2026-09-20", "1": "2026-09-20", "2": "2026-10-20"}}
        bot.check(state, NOW)
        self.assertEqual(len(self.sent), 1)
        self.assertIn("-138864532.html", self.sent[0][1]["text"])
        self.assertEqual(state["seen"]["138864532"], "2026-10-29")
        self.assertNotIn("1", state["seen"])  # off the page for over a month: forgotten
        self.assertIn("2", state["seen"])  # off the page for a week: may still flicker back from page 2

    def test_telegram_down_keeps_listing_unseen(self):
        state = {"seen": seen(PAGE_IDS[1:])}
        self.telegram_down = True
        with self.assertRaises(requests.ConnectionError):
            bot.check(state, NOW)
        self.assertNotIn("138864532", state["seen"])

        self.telegram_down = False
        bot.check(state, NOW)
        self.assertEqual(len(self.sent), 1)
        self.assertIn("138864532", state["seen"])

    def test_captcha_raises_and_changes_nothing(self):
        self.use("page", fake_page(url=VERIFY_URL, content="<h2>Вы не робот?</h2>"))
        state = {"seen": seen(PAGE_IDS[1:])}
        with self.assertRaises(bot.Captcha):
            bot.check(state, NOW)
        self.assertEqual(state["seen"], seen(PAGE_IDS[1:]))
        self.assertEqual(self.sent, [])

    def test_verify_page_that_lets_us_through_is_a_normal_poll(self):
        self.use("page", fake_page(url=VERIFY_URL, ok=False, verify_passes=True))  # verify's own status is irrelevant
        state = {"seen": seen(PAGE_IDS[1:])}
        bot.check(state, NOW)
        self.assertEqual(len(self.sent), 1)

    def test_daily_summary_goes_to_admin_only(self):
        state = {"summary_date": "2026-10-28", "day": bot.blank_day()}
        bot.maybe_summary(state, NOW)  # NOW is 10:00, past the 09:00 summary hour
        self.assertEqual([p["chat_id"] for m, p in self.sent], ["admin"])
        self.assertEqual(state["summary_date"], "2026-10-29")

    def test_page_without_listings_is_an_error(self):
        self.use("page", fake_page(content=b"<html><body>new layout</body></html>"))
        state = {"seen": seen(PAGE_IDS)}
        with self.assertRaises(bot.EmptyPage):
            bot.check(state, NOW)

    def test_server_error_is_not_mistaken_for_new_layout(self):
        self.use("page", fake_page(content=b"<html>503</html>", ok=False))
        with self.assertRaisesRegex(RuntimeError, "503"):
            bot.check({"seen": seen(PAGE_IDS)}, NOW)


if __name__ == "__main__":
    unittest.main()
