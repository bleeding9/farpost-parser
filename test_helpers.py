import unittest
from unittest.mock import MagicMock, call, patch

import bot


def make_listing(**overrides):
    listing = {
        "price": "11 700 000₽",
        "price_m2": "276 596₽/кв.м",
        "url": "https://www.farpost.ru/vladivostok/x.html?a=1&b=2",
        "title": "1-комнатная, частное лицо",
        "info": "Снеговая падь, частное лицо, 42,3 кв. м.",
        "date": "сегодня в 09:57",
    }
    listing.update(overrides)
    return listing


class CaptionTests(unittest.TestCase):
    def test_caption_formats_price_link_info_and_date(self):
        self.assertEqual(
            bot.caption(make_listing()),
            "<b>11 700 000₽</b>  276 596₽/кв.м\n"
            '<a href="https://www.farpost.ru/vladivostok/x.html?a=1&amp;b=2">1-комнатная, частное лицо</a>\n'
            "Снеговая падь, частное лицо, 42,3 кв. м.\n"
            "🕒 сегодня в 09:57",
        )

    def test_caption_escapes_html_and_skips_empty_info(self):
        text = bot.caption(make_listing(title='<b>1-комнатная</b> & "акция"', info=""))
        self.assertEqual(
            text.splitlines(),
            [
                "<b>11 700 000₽</b>  276 596₽/кв.м",
                '<a href="https://www.farpost.ru/vladivostok/x.html?a=1&amp;b=2">'
                "&lt;b&gt;1-комнатная&lt;/b&gt; &amp; &quot;акция&quot;</a>",
                "🕒 сегодня в 09:57",
            ],
        )


class TgTests(unittest.TestCase):
    def test_tg_posts_data_and_returns_none_on_success(self):
        response = MagicMock()
        response.json.return_value = {"ok": True}
        with patch.object(bot, "BOT_TOKEN", "test-token"), patch.object(
            bot.requests, "post", return_value=response
        ) as post:
            self.assertIsNone(bot.tg("sendMessage", chat_id="1", text="Привет"))
        post.assert_called_once_with(
            "https://api.telegram.org/bottest-token/sendMessage",
            data={"chat_id": "1", "text": "Привет"},
            timeout=30,
        )

    def test_tg_raises_with_method_and_telegram_response(self):
        response = MagicMock()
        response.json.return_value = {"ok": False}
        response.text = "Bad Request: chat not found"
        with patch.object(bot, "BOT_TOKEN", "test-token"), patch.object(
            bot.requests, "post", return_value=response
        ):
            with self.assertRaisesRegex(bot.TelegramError, "sendMessage: Bad Request: chat not found"):
                bot.tg("sendMessage", chat_id="bad", text="Привет")


class AlertTests(unittest.TestCase):
    def test_alert_sends_only_to_admin(self):
        with patch.object(bot, "ADMIN_CHAT_ID", "admin"), patch.object(bot, "tg") as tg:
            bot.alert("тревога")
        tg.assert_called_once_with("sendMessage", chat_id="admin", text="тревога")

    def test_alert_never_raises_when_telegram_is_down(self):
        with patch.object(bot, "ADMIN_CHAT_ID", "admin"), patch.object(
            bot, "tg", side_effect=bot.TelegramError("down")
        ) as tg, self.assertLogs("farpost", level="ERROR") as logs:
            self.assertIsNone(bot.alert("тревога"))
        tg.assert_called_once_with("sendMessage", chat_id="admin", text="тревога")
        self.assertTrue(any("не удалось отправить служебное сообщение" in line for line in logs.output))


class SendListingTests(unittest.TestCase):
    def test_listing_is_sent_as_html_text_to_every_chat(self):
        listing = make_listing()
        with patch.object(bot, "CHAT_IDS", ["realtor", "admin"]), patch.object(bot, "tg") as tg:
            bot.send_listing(listing)
        self.assertEqual(
            tg.call_args_list,
            [
                call("sendMessage", chat_id="realtor", text=bot.caption(listing), parse_mode="HTML"),
                call("sendMessage", chat_id="admin", text=bot.caption(listing), parse_mode="HTML"),
            ],
        )


if __name__ == "__main__":
    unittest.main()
