"""Farpost: new owner flat listings in Vladivostok -> Telegram."""
import html
import json
import logging
import os
import random
import re
import statistics
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import urlsplit

import requests
from bs4 import BeautifulSoup
from playwright.sync_api import TimeoutError as PlaywrightTimeout, sync_playwright

BASE = "https://www.farpost.ru"
# date_created_min switches the order to "by creation date"; without it bumped old listings come first
SEARCH_URL = BASE + "/vladivostok/realty/sell_flats/?agentType%5B%5D=privatePerson&city=1&date_created_min=1561953414"
VL = timezone(timedelta(hours=10))  # Vladivostok, no DST since 2014; avoids tzdata on Windows
SUMMARY_HOUR = 9
FORGET_AFTER_DAYS = 30  # page 1 spans ~10 days, so a month away means the listing really left
HERE = Path(__file__).resolve().parent
STATE_FILE = HERE / "state.json"

BOT_TOKEN = ""
CHAT_IDS: list[str] = []
ADMIN_CHAT_ID = ""

log = logging.getLogger("farpost")
# Chrome tab opened in main(): farpost shows reCAPTCHA to plain HTTP clients after a few polls, a browser runs its JS like a person
page = None


class Captcha(Exception):
    pass


class EmptyPage(Exception):
    pass


def fetch_html(url):
    r = page.goto(url, wait_until="domcontentloaded", timeout=60_000)
    if "/verify" in page.url:  # farpost redirects suspected bots to its "Вы не робот?" page
        try:  # in a real browser it may let us through by itself, or a human solves it via chrome://inspect
            page.wait_for_url(lambda u: "/verify" not in u, wait_until="domcontentloaded", timeout=60_000)
        except PlaywrightTimeout:
            raise Captcha(page.url) from None
        log.info("проверка «Вы не робот?» пройдена")
    elif r and not r.ok:
        raise RuntimeError(f"farpost ответил {r.status}")
    return page.content()


class TelegramError(Exception):
    pass


def tg(method, **params):
    r = requests.post(f"https://api.telegram.org/bot{BOT_TOKEN}/{method}", data=params, timeout=30)
    if not r.json().get("ok"):
        raise TelegramError(f"{method}: {r.text}")


def caption(listing):
    esc = {k: html.escape(v) for k, v in listing.items()}
    lines = [f"<b>{esc['price']}</b>  {esc['price_m2']}", f"<a href=\"{esc['url']}\">{esc['title']}</a>", esc["info"], f"🕒 {esc['date']}"]
    return "\n".join(line for line in lines if line.strip())


def send_listing(listing):
    # shortcut: if one of several chats fails, the ones before it get a duplicate on retry; fine for 1-2 chats
    for chat in CHAT_IDS:
        if listing["photo"]:
            try:
                tg("sendPhoto", chat_id=chat, photo=listing["photo"], caption=caption(listing), parse_mode="HTML")
                continue
            except TelegramError as e:  # broken photo must not block the listing forever
                log.warning("фото не ушло, шлю текстом: %s", e)
        tg("sendMessage", chat_id=chat, text=caption(listing), parse_mode="HTML")


def alert(text, chats=None):
    """Service message; never raises, a dead Telegram must not stop polling."""
    for chat in chats or [ADMIN_CHAT_ID]:
        try:
            tg("sendMessage", chat_id=chat, text=text)
        except Exception:
            log.exception("не удалось отправить служебное сообщение в %s", chat)


def _text(card, selector):
    el = card.select_one(selector)
    return " ".join(el.get_text().split()) if el else ""


def parse_listings(page):
    """Listing cards of a farpost search page, in page order (newest first)."""
    listings = []
    for card in BeautifulSoup(page, "html.parser").select("div[data-bulletin-id]"):
        link = card.select_one("a[data-role=bulletin-link]")
        img = card.select_one("img.bull-image-preloader")
        listings.append({
            "id": card["data-bulletin-id"],
            "title": _text(card, "a[data-role=bulletin-link]"),
            "url": BASE + link["href"] if link else "",
            "price": _text(card, "[data-role=price]"),
            "price_m2": _text(card, ".bull-item__additional-price"),
            "info": _text(card, ".bull-item__annotation-row"),
            "date": _text(card, ".date"),
            "photo": img["src"] if img else "",
        })
    return listings


def published_at(text, now):
    """'сегодня в 09:57' / 'вчера в 18:38' -> datetime; other formats carry no time -> None."""
    m = re.fullmatch(r"(сегодня|вчера) в (\d\d):(\d\d)", text)
    if not m:
        return None
    day = now - timedelta(days=1 if m[1] == "вчера" else 0)
    return day.replace(hour=int(m[2]), minute=int(m[3]), second=0, microsecond=0)


def check(state, now):
    """One poll: fetch the search page, send unseen listings, record them in state."""
    listings = parse_listings(fetch_html(SEARCH_URL))
    if not listings:
        raise EmptyPage("на странице 0 объявлений: farpost поменял вёрстку или отдал заглушку")
    day = state.setdefault("day", blank_day())
    day["polls"] += 1
    today = now.date().isoformat()
    if "seen" not in state:  # first run: remember the current page silently
        state["seen"] = {listing["id"]: today for listing in listings}
        alert(f"🚀 Запущен, отслеживаю. Последнее объявление: {listings[0]['title']}\n{listings[0]['url']}")
        return
    # id -> day last seen on the page; an id gone for a month that is back on page 1 was re-activated, so it is new again
    cutoff = (now - timedelta(days=FORGET_AFTER_DAYS)).date().isoformat()
    seen = state["seen"] = {i: d for i, d in state["seen"].items() if d >= cutoff}
    new = [listing for listing in reversed(listings) if listing["id"] not in seen]
    for listing in listings:
        if listing["id"] in seen:
            seen[listing["id"]] = today
    log.info("опрос: %d объявлений, новых %d", len(listings), len(new))
    for listing in new:
        send_listing(listing)  # raises on failure: the listing stays unseen and is retried next poll
        seen[listing["id"]] = today
        day["new"] += 1
        published = published_at(listing["date"], now)
        delay = round((now - published).total_seconds() / 60, 1) if published else None
        if delay is not None:
            day["delays"].append(delay)
        log.info("отправлено %s (%s, задержка %s мин)", listing["url"], listing["date"], delay)


def blank_day():
    return {"polls": 0, "new": 0, "captchas": 0, "delays": []}


def maybe_summary(state, now):
    """Daily report at 09:00 Vladivostok; its absence tells people the bot is dead."""
    today = now.date().isoformat()
    if state.setdefault("summary_date", today) == today or now.hour < SUMMARY_HOUR:
        return
    day = state.get("day") or blank_day()
    delays = day["delays"]
    lag = f"задержка: медиана {statistics.median(delays):.0f} мин, макс {max(delays):.0f} мин" if delays else "задержка: нет данных"
    alert(f"📊 С прошлой сводки: новых объявлений {day['new']}, опросов {day['polls']}, капч {day['captchas']}; {lag}.",
          list(dict.fromkeys([ADMIN_CHAT_ID, *CHAT_IDS])))
    state["summary_date"] = today
    state["day"] = blank_day()


def load_state():
    try:
        return json.loads(STATE_FILE.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}


def save_state(state):
    tmp = STATE_FILE.with_suffix(".tmp")  # write-then-rename: a crash mid-write must not wipe the seen list
    tmp.write_text(json.dumps(state, ensure_ascii=False), encoding="utf-8")
    os.replace(tmp, STATE_FILE)


def run():
    state = load_state()
    captchas = errors = 0  # consecutive failures
    alerted = False
    while True:
        now = datetime.now(VL)
        pause = random.uniform(90, 150)
        try:
            check(state, now)
            if captchas or alerted:
                alert("✅ Снова работаю.")
            captchas = errors = 0
            alerted = False
        except Captcha:
            state.setdefault("day", blank_day())["captchas"] += 1
            pause = min(5 * 2 ** captchas, 40) * 60
            captchas += 1
            errors = 0  # a captcha breaks the run of "5 errors in a row"
            log.warning("капча, пауза %d мин", pause // 60)
            if captchas == 1:
                alert("⚠️ Farpost показывает капчу. Делаю паузы 5→10→20→40 мин и пробую снова.")
        except Exception as e:  # network, 5xx, Telegram, changed layout
            errors += 1
            log.exception("опрос не удался (%d подряд)", errors)
            if not alerted and (isinstance(e, EmptyPage) or errors >= 5):
                alert(f"⚠️ Опрос не удаётся {errors} раз подряд: {e}")
                alerted = True
        finally:
            maybe_summary(state, now)
            try:
                save_state(state)
            except OSError:  # e.g. antivirus holding state.json on Windows; next poll saves again
                log.exception("не удалось сохранить состояние")
        time.sleep(pause)


def load_env(path):
    """Minimal .env reader: KEY=value lines; real environment variables win."""
    if path.exists():
        for line in path.read_text(encoding="utf-8").splitlines():
            key, sep, value = line.partition("=")
            if sep and not key.strip().startswith("#"):
                os.environ.setdefault(key.strip(), value.strip())


def main():
    global BOT_TOKEN, CHAT_IDS, ADMIN_CHAT_ID, page
    load_env(HERE / ".env")
    BOT_TOKEN = os.environ["BOT_TOKEN"]
    CHAT_IDS = [c.strip() for c in os.environ["CHAT_IDS"].split(",") if c.strip()]
    ADMIN_CHAT_ID = os.environ["ADMIN_CHAT_ID"]
    proxy = os.environ.get("PROXY_URL")
    p = urlsplit(proxy) if proxy else None  # Playwright wants proxy credentials separately from the address
    # shortcut: one tab lives for weeks; if Chrome memory grows, restart the service from a daily timer
    browser = sync_playwright().start().chromium.launch_persistent_context(
        HERE / ".chrome-profile", channel="chrome", headless=False,  # headless Chrome announces itself in User-Agent
        # port 9230 (localhost only): solve a captcha by hand through an ssh tunnel and chrome://inspect, see README
        args=["--disable-blink-features=AutomationControlled", "--remote-debugging-port=9230"], ignore_default_args=["--enable-automation"],
        proxy={"server": f"{p.scheme}://{p.hostname}:{p.port}", "username": p.username or "", "password": p.password or ""} if p else None)
    browser.on("close", lambda _: os._exit(1))  # Chrome died: exit so systemd restarts the bot with a fresh browser
    page = browser.pages[0]
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s",
                        handlers=[logging.StreamHandler(), logging.FileHandler(HERE / "bot.log", encoding="utf-8")])
    log.info("старт, получатели %s, админ %s, прокси %s", CHAT_IDS, ADMIN_CHAT_ID, "да" if proxy else "нет")
    run()


if __name__ == "__main__":
    main()
