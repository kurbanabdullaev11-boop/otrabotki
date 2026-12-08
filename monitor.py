import fcntl
import json
import os
import re
import time
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from zoneinfo import ZoneInfo

from playwright.sync_api import Error as PlaywrightError
from playwright.sync_api import TimeoutError as PlaywrightTimeoutError
from playwright.sync_api import sync_playwright

URL = "https://portfolio.ncsa.ru/?tab=dashboard"
LOGIN = os.environ["PORTFOLIO_LOGIN"]
PASSWORD = os.environ["PORTFOLIO_PASSWORD"]
TG_TOKEN = os.environ["TG_TOKEN"]
TG_CHAT = os.environ["TG_CHAT_ID"]
STATE_FILE = "state.json"
RULES_FILE = "rules.json"

MSK = ZoneInfo("Europe/Moscow")
# check = обычная проверка (monitor), rush = утренний рывок (sprint)
MODE = os.environ.get("MODE", "check")
# LISTENER=1: на сервере кнопки принимает отдельный процесс (MODE=listen), очередь в queue.json
LISTENER = os.environ.get("LISTENER") == "1"
PREOPEN_SECTION = os.environ.get("PREOPEN_SECTION") == "1"
QUEUE_FILE = "queue.json"
# Окно рывка по московскому времени
LOGIN_AT = (7, 55, 0)      # во столько бот входит в портфолио и открывает меню
PREOPEN_AT = (7, 59, 35)
RUSH_AT = (8, 0, 0)      # во столько первый раз жмёт «Отработки»
RUSH_END = (8, 4, 0)       # до сюда крутит цикл
WINDOW_START = (7, 30, 0)  # с этого времени работает только рывок, обычные проверки молчат
RETRY_PAUSE_MS = 50       # пауза между заходами меню -> «Отработки»
IN_PLACE_RETRY_INTERVAL = 1.3  # секунды до следующего запроса после быстрого обновления
MAX_ATTEMPTS = 6           # попыток записи на одну карточку
BOOKING_COUNT = re.compile(r"Записано\s*(\d+)\s*из\s*(\d+)")

JS = """
() => {
  const has = t => /Записано\\s*\\d+\\s*из\\s*\\d+/.test(t) && /\\d{2}\\.\\d{2}\\.\\d{4}/.test(t);
  const count = t => (t.match(/Записано\\s*\\d+\\s*из\\s*\\d+/g) || []).length;
  const out = [];
  const add = (el, text) => {
    const idx = out.length;
    el.setAttribute('data-cardidx', String(idx));
    out.push([idx, text, el.matches('article') ? el.dataset.sessionId ?? null : null]);
  };

  for (const card of document.querySelectorAll('article[data-session-id]')) {
    const text = card.innerText;
    if (has(text)) add(card, text);
  }
  if (out.length) return out;

  for (const el of document.querySelectorAll('div, section, article, li')) {
    if (!has(el.innerText || '')) continue;
    let inner = false;
    for (const c of el.children) {
      if (has(c.innerText || '')) { inner = true; break; }
    }
    if (!inner) {
      let root = el;
      while (root.parentElement && root.parentElement !== document.body &&
             count(root.parentElement.innerText || '') === 1) {
        root = root.parentElement;
      }
      add(root, root.innerText);
    }
  }
  return out;
}
"""

WAIT_CARDS_JS = f"""
timeout => new Promise(resolve => {{
  const collect = {JS};
  const initial = collect();
  if (initial.length) {{
    resolve(initial);
    return;
  }}

  const finish = rows => {{
    clearTimeout(timer);
    observer.disconnect();
    resolve(rows);
  }};
  const observer = new MutationObserver(() => {{
    const rows = collect();
    if (rows.length) finish(rows);
  }});
  observer.observe(document, {{
    subtree: true, childList: true, characterData: true,
    attributes: true, attributeFilter: ['class', 'hidden', 'style']
  }});
  const timer = setTimeout(() => finish([]), timeout);
}})
"""


# ---------- время ----------

def now():
    return datetime.now(MSK)


def at(hms):
    h, m, s = hms
    return now().replace(hour=h, minute=m, second=s, microsecond=0)


def wait_until(t):
    while True:
        d = (t - now()).total_seconds()
        if d <= 0:
            return
        time.sleep(min(d - 1, 30) if d > 2 else (0.0005 if d < 0.05 else 0.005))


# ---------- telegram / файлы ----------

def tg_api(method, **params):
    data = urllib.parse.urlencode(params).encode()
    with urllib.request.urlopen(
        f"https://api.telegram.org/bot{TG_TOKEN}/{method}", data, timeout=40
    ) as r:
        return json.loads(r.read().decode())


def tg(text, buttons=None):
    params = {"chat_id": TG_CHAT, "text": text}
    if buttons:
        params["reply_markup"] = json.dumps({"inline_keyboard": [buttons]})
    try:
        tg_api("sendMessage", **params)
    except Exception as e:
        print("tg:", type(e).__name__)


def load_json(path, default):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return default


# ---------- разбор карточек ----------

def parse(text):
    lines = [l.strip() for l in text.split("\n") if l.strip()]
    name = lines[0]
    date = re.search(r"\d{2}\.\d{2}\.\d{4}", text).group()
    tm = re.search(r"\d{1,2}:\d{2}\s*[–-]\s*\d{1,2}:\d{2}", text)
    tm = tm.group() if tm else ""
    room = lines[lines.index("Аудитория") + 1] if "Аудитория" in lines else ""
    m = BOOKING_COUNT.search(text)
    booked, total = int(m.group(1)), int(m.group(2))
    free = total - booked
    m2 = re.search(r"ещ[её]\s*(\d+)\s*мест", text, re.I)
    if m2:
        free = int(m2.group(1))
    elif "Мест нет" in text:
        free = 0
    return {
        "key": f"{name}|{date}|{tm}",
        "name": name,
        "date": date,
        "time": tm,
        "room": room,
        "free": max(free, 0),
        "total": total,
        "text": text,
    }


def parse_cards(rows):
    cards = {}
    for idx, t, session_id in rows:
        try:
            c = parse(t)
            c["idx"] = idx
            c["session_id"] = session_id
            cards[c["key"]] = c
        except Exception as e:
            print("  ошибка разбора:", e)
    return cards


def collect(page):
    return parse_cards(page.evaluate(JS))


def match_rule(c, rules):
    for r in rules:
        if r.get("date", "*") not in ("*", c["date"]):
            continue
        if r.get("discipline") and r["discipline"].lower() not in c["text"].lower():
            continue
        if r.get("teacher") and r["teacher"].lower() not in c["name"].lower():
            continue
        return r
    return None


def date_key(label):
    m = re.findall(r"(\d{2})\.(\d{2})\.(\d{4})", label)
    if not m:
        return None
    dd, mm, yy = m[-1]
    return (int(yy), int(mm), int(dd))


def pick_option(options, how):
    real = [(i, l) for i, l in options if l.strip() and "Выберите" not in l]
    if not real:
        return None
    how = (how or "first").strip()
    if how.lower() == "first":
        return real[0]
    if how.lower() in ("oldest", "newest"):
        dated = [(date, i, l) for i, l in real if (date := date_key(l)) is not None]
        if dated:
            dated.sort(reverse=(how.lower() == "newest"))
            return dated[0][1], dated[0][2]
        return None
    for i, l in real:
        if how.lower() in l.lower():
            return i, l
    return None


# ---------- вход, меню, всплывающие окна ----------

class PortalLoginError(RuntimeError):
    """Личный кабинет не подтвердил готовность после входа."""


def login(page, timeout=30_000):
    deadline = time.monotonic() + timeout / 1000

    def time_left():
        return max(1, int((deadline - time.monotonic()) * 1000))

    try:
        page.goto(URL, wait_until="domcontentloaded", timeout=time_left())
        password = page.locator("input[type=password]:visible").first
        password.fill(PASSWORD, timeout=time_left())
        page.locator(
            "input:not([type=password]):not([type=hidden]):not([type=checkbox]):visible"
        ).first.fill(LOGIN, timeout=time_left())
        page.get_by_role("button", name="Войти").first.click(timeout=time_left())
        password.wait_for(state="hidden", timeout=time_left())
        if prepare_menu(page, timeout=time_left()):
            return
    except PlaywrightError:
        pass
    raise PortalLoginError(
        "Не удалось подтвердить вход в личный кабинет. Проверь доступ к порталу и настройки входа."
    )


def dismiss(page):
    """Убирает любое всплывающее окно, если оно мешает."""
    try:
        page.keyboard.press("Escape")
        b = page.get_by_role(
            "button", name=re.compile(r"^(Закрыть|Понятно|Ок|OK|Хорошо|Да)$", re.I)
        )
        if b.count():
            b.first.click(timeout=500)
    except Exception:
        pass


MENU_SELECTORS = [
    "button:has-text('≡')",
    "[aria-label*='еню' i]",
    "[aria-label*='menu' i]",
    "[class*='burger' i]",
    "[class*='hamburger' i]",
    "header button:not(:has-text('Выход')):not(:has-text('Студент'))",
]


def item_in_view(page, item):
    """Пункт виден на экране (не спрятан за краем закрытого меню)."""
    try:
        if not item.is_visible():
            return False
        box = item.bounding_box()
        vp = page.viewport_size or {"width": 1280, "height": 900}
        return bool(box) and box["x"] + box["width"] > 5 and box["x"] < vp["width"] - 5
    except Exception:
        return False


def open_menu(page):
    """Нажимает три полоски, если меню закрыто."""
    for sel in MENU_SELECTORS:
        try:
            b = page.locator(sel).first
            if b.count() and b.is_visible():
                b.click(timeout=1500)
                return True
        except Exception:
            continue
    return False


def prepare_menu(page, timeout=15000):
    """Заранее открывает главную и меню, чтобы «Отработки» были под пальцем."""
    item = page.get_by_text("Отработки", exact=True).first
    end = time.time() + timeout / 1000
    opened = False
    while time.time() < end:
        if item_in_view(page, item):
            return True
        if not opened:
            opened = open_menu(page)
        page.wait_for_timeout(200)
    return False


def click_otrabotki(page, timeout=10000):
    """Нажимает «Отработки»; если пункт спрятан, сначала открывает меню (три полоски)."""
    item = page.get_by_text("Отработки", exact=True).first
    end = time.time() + timeout / 1000
    opened = False
    while time.time() < end:
        try:
            if item_in_view(page, item):
                item.click(timeout=3000)
                return
            if not opened:
                opened = open_menu(page)
        except Exception:
            pass
        page.wait_for_timeout(40)
    item.click(timeout=1000)  # не нашли: бросит TimeoutError


def prepare_opening_section(page):
    dashboard = page.url
    click_otrabotki(page, timeout=4000)
    cards = wait_cards(page, limit=5)
    if page.url != dashboard and cards and all(card.get("session_id") for card in cards.values()):
        return page.url
    return None


def open_otrabotki(page):
    """Выход в главное меню и заход в «Отработки» (так сайт обновляет данные)."""
    try:
        page.goto(URL, wait_until="domcontentloaded", timeout=10000)
    except Exception:
        pass  # сайт тормозит, пробуем жать кнопку на том, что успело загрузиться
    dismiss(page)
    click_otrabotki(page, 10000)


def refresh_otrabotki(page, section_url):
    if section_url and page.url == section_url:
        try:
            response = page.reload(wait_until="domcontentloaded", timeout=10000)
            if page.url == section_url and (response is None or response.ok):
                return
        except PlaywrightError:
            pass
    open_otrabotki(page)


WAIT_REPLACED_CARDS_JS = f"""
(previousCards, timeout) => new Promise(resolve => {{
    const collect = {JS};
    const readFresh = () => previousCards.some(card => card.isConnected)
        ? [] : collect().filter(([, , id]) => id);
    const initial = readFresh();
    if (initial.length) return resolve(initial);

    const finish = rows => {{
        observer.disconnect();
        clearTimeout(timer);
        resolve(rows);
    }};
    const observer = new MutationObserver(() => {{
        const rows = readFresh();
        if (rows.length) finish(rows);
    }});
    observer.observe(document, {{
        subtree: true, childList: true, characterData: true,
        attributes: true, attributeFilter: ['class', 'hidden', 'style', 'data-session-id']
    }});
    const timer = setTimeout(() => finish(readFresh()), timeout);
}})
"""


def refresh_cards_in_place(page, timeout_ms=1000):
    """Fetch via the visible menu. None means no click, {} means no verified cards."""
    deadline = time.monotonic() + timeout_ms / 1000
    item = page.get_by_role("button", name="Отработки", exact=True)
    previous_cards = None
    click_attempted = False
    try:
        if item.count() != 1 or not item_in_view(page, item):
            return None
        previous_cards = page.evaluate_handle(
            "() => [...document.querySelectorAll('article[data-session-id]')]"
        )
        if not previous_cards.evaluate("cards => cards.length"):
            return None
        remaining_ms = int((deadline - time.monotonic()) * 1000)
        if remaining_ms <= 0:
            return None

        click_attempted = True
        item.click(timeout=remaining_ms)
        remaining_ms = int((deadline - time.monotonic()) * 1000)
        if remaining_ms <= 0:
            return {}
        return parse_cards(previous_cards.evaluate(WAIT_REPLACED_CARDS_JS, remaining_ms))
    except PlaywrightError:
        return {} if click_attempted else None
    finally:
        if previous_cards is not None:
            try:
                previous_cards.dispose()
            except PlaywrightError:
                pass


OBSERVE_OPENING_CLICK_JS = f"""
menu => {{
    const collect = {JS};
    const articles = () => [...document.querySelectorAll('article[data-session-id]')];
    if (!articles().length) return null;
    let clickedAt;
    let previousCards;
    const onClick = event => {{
        if (clickedAt === undefined && event.isTrusted && event.composedPath().includes(menu)) {{
            clickedAt = performance.now();
            previousCards = articles();
        }}
    }};
    document.addEventListener('click', onClick, true);
    return {{
        stop: () => document.removeEventListener('click', onClick, true),
        wait: timeout => new Promise(resolve => {{
            if (!previousCards?.length) return resolve([]);
            const readFresh = () => {{
                if (previousCards.some(card => card.isConnected)) return [];
                const hasResponse = performance.getEntriesByType('resource').some(entry =>
                    ['fetch', 'xmlhttprequest'].includes(entry.initiatorType) &&
                    entry.startTime >= clickedAt && entry.responseEnd > 0 && entry.transferSize > 0 &&
                    new URL(entry.name, location.href).origin === location.origin
                );
                return hasResponse ? collect().filter(([, , id]) => id) : [];
            }};
            const initial = readFresh();
            if (initial.length) return resolve(initial);
            const finish = rows => {{
                mutations.disconnect();
                resources.disconnect();
                clearTimeout(timer);
                resolve(rows);
            }};
            const check = () => {{
                const rows = readFresh();
                if (rows.length) finish(rows);
            }};
            const mutations = new MutationObserver(check);
            const resources = new PerformanceObserver(check);
            mutations.observe(document, {{
                subtree: true, childList: true, characterData: true,
                attributes: true, attributeFilter: ['class', 'hidden', 'style', 'data-session-id']
            }});
            resources.observe({{entryTypes: ['resource']}});
            const timer = setTimeout(() => finish(readFresh()), timeout);
        }}),
    }};
}}
"""


def refresh_opening_cards(page, timeout_ms=9000):
    """Return observed replacements and time until the native click returned."""
    started_at = time.monotonic()
    deadline = started_at + timeout_ms / 1000
    item = page.get_by_role("button", name="Отработки", exact=True)
    observer = None
    click_attempted = False
    click_elapsed = None
    try:
        if item.count() != 1 or not item_in_view(page, item):
            return None, None
        observer = item.evaluate_handle(OBSERVE_OPENING_CLICK_JS, timeout=timeout_ms)
        remaining_ms = int((deadline - time.monotonic()) * 1000)
        if remaining_ms <= 0 or not observer.evaluate("observer => !!observer"):
            return None, None
        remaining_ms = int((deadline - time.monotonic()) * 1000)
        if remaining_ms <= 0:
            return None, None

        click_attempted = True
        item.click(timeout=remaining_ms)
        click_elapsed = time.monotonic() - started_at
        remaining_ms = int((deadline - time.monotonic()) * 1000)
        if remaining_ms <= 0:
            return {}, click_elapsed
        rows = observer.evaluate("(observer, timeout) => observer.wait(timeout)", remaining_ms)
        return parse_cards(rows), click_elapsed
    except PlaywrightError:
        return ({} if click_attempted else None), click_elapsed
    finally:
        if observer is not None:
            try:
                observer.evaluate("observer => observer?.stop()")
                observer.dispose()
            except PlaywrightError:
                pass


def wait_cards(page, limit=12):
    end = time.monotonic() + limit
    while (remaining := end - time.monotonic()) > 0:
        try:
            rows = page.evaluate(WAIT_CARDS_JS, max(1, round(remaining * 1000)))
            if not rows:
                return {}
            cards = parse_cards(rows)
            if cards:
                return cards
        except PlaywrightError:
            if page.is_closed():
                return {}
        remaining_ms = (end - time.monotonic()) * 1000
        if remaining_ms > 0:
            page.wait_for_timeout(min(30, remaining_ms))
    return {}


def log_first_load_timing(page, started_at, cards_at):
    """Сводка Chromium после первой попытки, без адресов и содержимого запросов."""
    try:
        timings = page.evaluate("""([startedAt, cardsAt]) => {
            const start = startedAt * 1000 - performance.timeOrigin;
            const end = cardsAt * 1000 - performance.timeOrigin;
            const completedInWindow = entry =>
                entry.startTime >= start && entry.responseEnd > 0 && entry.responseEnd <= end;
            const requests = performance.getEntriesByType('resource').filter(entry =>
                (entry.initiatorType === 'fetch' || entry.initiatorType === 'xmlhttprequest') &&
                completedInWindow(entry) && new URL(entry.name).origin === location.origin
            );
            const navigation = performance.getEntriesByType('navigation').filter(completedInWindow);
            const slowest = [...requests].sort((a, b) => b.duration - a.duration)[0] || navigation[0];
            const offset = time => (time - start) / 1000;
            const knownOffset = time => time > 0 ? offset(time) : null;
            return {
                requests: requests.length,
                navigation: navigation.length,
                slowest: slowest && [
                    offset(slowest.startTime),
                    slowest.responseStart > 0 ? offset(slowest.responseStart) : null,
                    offset(slowest.responseEnd),
                ],
                chain: requests.sort((a, b) => a.startTime - b.startTime).slice(0, 6).map(entry => [
                    offset(entry.startTime),
                    knownOffset(entry.requestStart),
                    knownOffset(entry.responseStart),
                    offset(entry.responseEnd),
                    entry.connectStart > 0 && entry.connectEnd >= entry.connectStart
                        ? (entry.connectEnd - entry.connectStart) / 1000 : null,
                ]),
            };
        }""", [started_at, cards_at])
    except PlaywrightError:
        timings = None
    if not isinstance(timings, dict):
        print("⏱ ПЕРВАЯ ЗАГРУЗКА: тайминги браузера недоступны")
        return

    details = f"fetch/xhr={timings['requests']}; навигация={timings['navigation']}"
    if timings["slowest"] is not None:
        start, first_byte, end = timings["slowest"]
        first_byte_text = f"{first_byte:.3f}с" if first_byte is not None else "недоступен"
        request = "самый долгий fetch/xhr" if timings["requests"] else "навигация"
        details += (
            f"; {request}: старт={start:.3f}с; первый байт={first_byte_text}; полный ответ={end:.3f}с"
        )
    details += f"; карточки={cards_at-started_at:.3f}с"
    if timings["chain"]:
        def seconds(value):
            return f"{value:.3f}с" if value is not None else "н/д"

        fields = ("startTime", "requestStart", "responseStart", "responseEnd", "соединение")
        chain = [
            f"#{number} " + ", ".join(f"{key}={seconds(value)}" for key, value in zip(fields, request))
            for number, request in enumerate(timings["chain"], 1)
        ]
        details += "; запросы по порядку: [" + "]; [".join(chain) + "]"
    print(f"⏱ ПЕРВАЯ ЗАГРУЗКА: {details}")


# ---------- запись ----------

def is_closed(c):
    return "закрыта" in c["text"].lower()


def booking_position(before, after):
    if after is None:
        return "Порядковый номер неизвестен."
    booked, total = map(int, after.groups())
    count_text = f"После подтверждения записано {booked} из {total}."
    if before is not None and booked == int(before.group(1)) + 1 and booked <= total:
        return (
            f"Ориентировочно №{booked} по счётчику. {count_text} "
            "При одновременных записях и отменах номер может отличаться."
        )
    return f"{count_text} Порядковый номер неизвестен."


BOOKING_CLICK_TIMEOUT_MS = 8000
REGISTRATION_STATUS_JS = r"""card => {
    if (!card) return null;
    let status = null;
    for (const control of card.querySelectorAll('button, [role=button], a')) {
        const label = control.textContent.trim();
        if (!/^(Записаться|Запись\s+закрыта)$/i.test(label) ||
            !control.getClientRects().length || getComputedStyle(control).visibility !== 'visible') continue;
        if (/^Запись\s+закрыта$/i.test(label)) {
            status = 'closed';
        } else if (!control.matches(':disabled') && !control.closest('[aria-disabled="true"]')) {
            return 'ready';
        }
    }
    return status;
}"""


WAIT_CONFIRMATION_JS = r"""([selector, timeout]) => new Promise(resolve => {
    const check = () => {
        const cards = document.querySelectorAll(selector);
        if (cards.length !== 1) return null;
        const actions = cards[0].querySelectorAll(
            'button:not([role]), [role=button], a[href]:not([role]), [role=link], input[type=button], input[type=submit]'
        );
        let nativeLocator = false;
        for (const action of actions) {
            if (action.hasAttribute('aria-labelledby') || action.tagName === 'INPUT') {
                nativeLocator = true;
                continue;
            }
            const label = action.getAttribute('aria-label') || action.innerText;
            if (!/^\s*Отменить\s+запись\s*$/i.test(label) ||
                action.closest('[aria-hidden="true"], [inert]')) continue;
            const box = action.getBoundingClientRect();
            if (box.width && box.height && getComputedStyle(action).visibility === 'visible') return 'visible';
            nativeLocator = true;
        }
        return nativeLocator ? 'locator' : null;
    };
    const initial = check();
    if (initial) return resolve(initial);
    const finish = result => {
        observer.disconnect();
        clearTimeout(timer);
        resolve(result);
    };
    const observer = new MutationObserver(() => {
        const status = check();
        if (status) finish(status);
    });
    observer.observe(document, {subtree: true, childList: true, characterData: true, attributes: true});
    const timer = setTimeout(() => finish(check()), timeout);
})"""


def wait_booking_confirmation(page, selector, stable_id, timeout_ms=6000):
    deadline = time.monotonic() + timeout_ms / 1000
    if stable_id:
        # Leave time for the accessibility locator if a navigation interrupts the observer
        # or the portal changes how it labels the control.
        observer_ms = timeout_ms - min(200, timeout_ms // 2)
        try:
            if page.evaluate(WAIT_CONFIRMATION_JS, [selector, observer_ms]) == "visible":
                return True
        except PlaywrightError:
            pass
    remaining = int((deadline - time.monotonic()) * 1000)
    if remaining <= 0 or page.is_closed():
        return False
    card = page.locator(selector)
    label = re.compile(r"^\s*Отменить\s+запись\s*$", re.I)
    button = card.get_by_role("button", name=label)
    link = card.get_by_role("link", name=label)
    try:
        button.or_(link).first.wait_for(timeout=remaining)
        return card.count() == 1
    except PlaywrightError:
        return False


def read_booking_form(card):
    return card.evaluate_all("""cards => {
      if (cards.length !== 1) return null;
      const [card] = cards;
      const select = card.querySelector('select');
      return {
        text: card.innerText,
        options: select ? [...select.options].map((o, i) => [i, o.text.trim()]) : null,
      };
    }""")


def has_open_booking_form(form, key):
    if form is None:
        return False
    try:
        current = parse(form["text"])
    except (AttributeError, IndexError, ValueError):
        return False
    return (
        current["key"] == key and current["free"] > 0 and not is_closed(current)
        and not re.search(r"Отменить запись|Отменить ожидание|\bВ резерве\b", current["text"], re.I)
    )


def try_register(page, c, rule, live, *, wait_for_debt=None):
    session_id = c.get("session_id")
    selector = (
        f"article[data-session-id={json.dumps(session_id, ensure_ascii=False)}]"
        if session_id else f'[data-cardidx="{c["idx"]}"]'
    )
    card = page.locator(selector)
    step = "поиск карточки"
    try:
        current = read_booking_form(card)
        if current is None:
            return False, "⚠️ Не нашёл карточку отработки."
        if "Отменить запись" in current["text"]:
            return True, "✅ На эту отработку уже есть запись."
        debt = rule.get("debt", "first")
        choice = pick_option(current["options"] or [], debt)
        if not choice and wait_for_debt and has_open_booking_form(current, c["key"]):
            if not wait_for_debt(c["key"]):
                return False, "⚠️ Заявка уже не в очереди или время записи закончилось."
            current = read_booking_form(card)
            if not has_open_booking_form(current, c["key"]):
                return False, "⚠️ Карточка изменилась во время загрузки задолженности."
            choice = pick_option(current["options"] or [], debt)
        if current["options"] is None:
            return False, "⚠️ Не нашёл список задолженностей, «Записаться» не нажимал."
        if not choice:
            return False, "⚠️ Не нашёл задолженность по правилу, «Записаться» не нажимал."
        idx, label = choice
        if not live:
            return False, f"🧪 Пробный режим: записал бы на задолженность «{label}»."
        step = "выбор задолженности"
        sel = card.locator("select").first
        sel.select_option(index=idx, timeout=8000)
        selected = sel.evaluate(f"""s => {{
          const card = s.closest('article[data-session-id], [data-cardidx]');
          const status = {REGISTRATION_STATUS_JS};
          return {{
            label: s.options[s.selectedIndex]?.text.trim() ?? '',
            text: card?.innerText ?? '',
            status: status(card),
          }};
        }}""", timeout=5000)
        if selected["label"] != label:
            return False, "⚠️ Нужная задолженность не выбралась, «Записаться» не нажимал."
        before = BOOKING_COUNT.search(selected["text"] or current["text"])
        step = "кнопка «Записаться»"
        checked_debt = page.locator(
            f"option:checked:text-is({json.dumps(label, ensure_ascii=False)})"
        )
        card_with_debt = card.filter(has=page.locator("select").first.filter(has=checked_debt))
        btn = card_with_debt.locator(":is(button, [role=button], a):visible").filter(
            has_text=re.compile(r"^\s*Записаться\s*$", re.I)
        ).first
        click_started = time.perf_counter()
        timeout = BOOKING_CLICK_TIMEOUT_MS
        status = selected["status"]
        if status is None and session_id:
            # Playwright's click retries can wait hundreds of milliseconds after
            # a delayed button appears. Poll readiness before its native click.
            ready = page.wait_for_function(
                f"""selector => {{
                    const cards = document.querySelectorAll(selector);
                    return cards.length === 1 && ({REGISTRATION_STATUS_JS})(cards[0]);
                }}""",
                arg=selector,
                timeout=timeout,
            )
            status = ready.json_value()
            ready.dispose()
            timeout -= (time.perf_counter() - click_started) * 1000
            if timeout <= 0:
                raise PlaywrightTimeoutError("Кнопка записи не готова")
        if status == "closed":
            return False, "⚠️ Портал закрыл запись на эту отработку."
        btn.click(timeout=timeout)
        clicked_at = time.perf_counter()
        if MODE == "rush":
            clicked_wall = now()
            opening = at(RUSH_AT)
            elapsed = (clicked_wall - opening).total_seconds()
            print(
                f"⏱ НАЖАТИЕ «Записаться»: click() завершён в "
                f"{clicked_wall.time().isoformat(timespec='milliseconds')} МСК; "
                f"от {opening:%H:%M:%S} МСК={elapsed:.3f}с",
                flush=True,
            )
        step = "подтверждение записи"
        if not wait_booking_confirmation(page, selector, bool(session_id)):
            return False, "⚠️ Нажал «Записаться», но подтверждения не вижу. Проверь на сайте."
        confirmed_at = time.perf_counter()
        confirmed_wall = (
            f"; подтверждение видно в {now().time().isoformat(timespec='milliseconds')} МСК"
            if MODE == "rush" else ""
        )
        print(
            f"⏱ ЗАПИСЬ: ожидание кнопки и нажатие={clicked_at-click_started:.3f}с; "
            f"подтверждение={confirmed_at-clicked_at:.3f}с{confirmed_wall}"
        )
        try:
            after = BOOKING_COUNT.search(card.inner_text(timeout=1000))
        except PlaywrightError:
            after = None
        return True, f"✅ Записал тебя на «{label}».\n{booking_position(before, after)}"
    except Exception as e:
        first = (str(e).strip().splitlines() or [""])[0][:120]
        print(f"  ошибка на шаге «{step}»: {type(e).__name__}: {first}")
        return False, f"⚠️ Не удалось на шаге «{step}» ({type(e).__name__}). Запишись сам."


def sync_armed(armed, watched=None):
    """Подхватывает и добавления, и отмены в том порядке, как их принял Telegram."""
    if LISTENER:
        armed[:] = queue_update()["armed"]
    if watched is not None:
        watched.update(dict.fromkeys(armed))


def complete_armed(armed, key):
    if LISTENER:
        def finish(data):
            if key in data["armed"]:
                data["armed"].remove(key)

        armed[:] = queue_update(finish)["armed"]
    else:
        armed.remove(key)


def next_booking(cards, armed, rules, attempts, completed):
    for key in dict.fromkeys((*armed, *cards)):
        c = cards.get(key)
        if c is None or key in completed or attempts.get(key, 0) >= MAX_ATTEMPTS:
            continue
        if c["free"] <= 0 or "Отменить запись" in c["text"] or is_closed(c):
            continue
        manual = key in armed
        rule = {} if manual else match_rule(c, rules)
        if rule is not None:
            return key, c, rule, manual
    return None


def collect_after_pause(page, delay_ms):
    rows = page.evaluate(f"""async delay => {{
        await new Promise(resolve => setTimeout(resolve, delay));
        return ({JS})();
    }}""", delay_ms)
    return parse_cards(rows)


def _rush(page, rules, live, armed, notify, watched=None):
    """Открывает «Отработки» в RUSH_AT и ищет места до RUSH_END."""
    # заранее: главная страница и открытое меню
    dashboard_url = URL
    try:
        page.goto(URL, wait_until="domcontentloaded", timeout=15000)
        dashboard_url = page.url
        dismiss(page)
        ok = prepare_menu(page)
        print("Меню подготовлено" if ok else "Меню подготовить не удалось")
    except Exception as e:
        print("Подготовка меню:", type(e).__name__)
    opening = at(RUSH_AT)
    deadline = at(RUSH_END)
    attempts = {}
    completed = set()
    loops = 0
    first = True
    section_url = None
    next_refresh_at = 0.0
    prepared_section = None
    preopen_attempted = False
    opening_refresh_attempted = False

    if PREOPEN_SECTION:
        prepare_at = at(PREOPEN_AT)
        if now() < prepare_at:
            wait_until(prepare_at)
        sync_armed(armed, watched)
        if (armed or rules) and (opening - now()).total_seconds() >= 15:
            preopen_attempted = True
            try:
                prepared_section = prepare_opening_section(page)
            except PlaywrightError:
                pass
            print("Раздел заранее открыт" if prepared_section else "Раздел заранее не подготовлен")

    def wait_for_opening_debt(expected_key):
        nonlocal used_pause
        used_pause = True
        time_left_ms = (deadline - now()).total_seconds() * 1000
        if time_left_ms <= 0:
            return False
        page.wait_for_timeout(min(RETRY_PAUSE_MS, time_left_ms))
        sync_armed(armed, watched)
        return now() < deadline and armed == [expected_key]

    wait_until(opening)
    while now() < deadline:
        if next_refresh_at:
            wait = min(next_refresh_at - time.monotonic(), (deadline - now()).total_seconds())
            if wait > 0:
                time.sleep(wait)
            next_refresh_at = 0.0
            if now() >= deadline:
                break
        if not first or not LISTENER:
            sync_armed(armed, watched)
        if not armed and not rules:
            if not LISTENER:
                return
            if not first:
                time.sleep(0.1)
                continue
        loops += 1
        timing_start = time.perf_counter() if first else None
        first_load = None
        in_place_retry = None
        cards = None
        opening_path = "обычный"
        menu_click_seconds = None
        ignore_current_cards = False
        try:
            if first:
                first = False
                entry_started_at = time.time()
                if prepared_section and page.url == prepared_section:
                    section_url = prepared_section
                    retry_started = time.monotonic()
                    cards, menu_click_seconds = refresh_opening_cards(page)
                    if cards is not None:
                        opening_refresh_attempted = True
                        opening_path = "заранее открытый раздел" if cards else "обновление не подтверждено"
                        ignore_current_cards = not cards
                        next_refresh_at = retry_started + IN_PLACE_RETRY_INTERVAL
                if cards is None:
                    if preopen_attempted and (prepared_section or page.url != dashboard_url):
                        opening_path = "обычный после подготовки"
                        open_otrabotki(page)
                    else:
                        click_otrabotki(page, 10000)
            else:
                if (loops == 2 and not attempts and not opening_refresh_attempted
                        and section_url and page.url == section_url):
                    retry_started = time.monotonic()
                    cards = refresh_cards_in_place(page)
                    if cards is not None:
                        next_refresh_at = retry_started + IN_PLACE_RETRY_INTERVAL
                        in_place_retry = time.monotonic() - retry_started, len(cards)
                if cards is None:
                    refresh_otrabotki(page, section_url)
            clicked_at = time.perf_counter() if timing_start is not None else None
            if cards is None:
                cards = wait_cards(page)
            if cards or not next_refresh_at or page.url != section_url:
                section_url = page.url if cards and page.url != dashboard_url else None
            if timing_start is not None:
                finished_at = time.perf_counter()
                first_load = entry_started_at, time.time()
                click_elapsed = menu_click_seconds if opening_refresh_attempted else clicked_at - timing_start
                click_text = f"{click_elapsed:.3f}с" if click_elapsed is not None else "н/д"
                load_text = (
                    f"{max(0, finished_at - timing_start - click_elapsed):.3f}с"
                    if click_elapsed is not None else "н/д"
                )
                print(
                    f"⏱ ПЕРВЫЙ ВХОД: нажатие={click_text}; загрузка карточек={load_text}; "
                    f"всего={finished_at-timing_start:.3f}с; "
                    f"карточек={len(cards)}; "
                    f"старт от {opening:%H:%M:%S} МСК={entry_started_at-opening.timestamp():.3f}с; "
                    f"путь={opening_path}"
                )
        except Exception as e:
            print(f"  заход {loops}: {type(e).__name__}")
            page.wait_for_timeout(RETRY_PAUSE_MS)
            continue
        remaining = cards.copy()
        stop = False
        used_pause = False
        while now() < deadline:
            sync_armed(armed, watched)
            candidate = next_booking(remaining, armed, rules, attempts, completed)
            if candidate is None:
                if first_load is None or ignore_current_cards or attempts or used_pause or not (armed or rules):
                    break
                # The portal can render more cards during the normal retry pause.
                used_pause = True
                try:
                    time_left_ms = max(0, (deadline - now()).total_seconds() * 1000)
                    remaining = collect_after_pause(page, min(RETRY_PAUSE_MS, time_left_ms))
                except PlaywrightError:
                    break
                continue
            key, c, rule, is_armed = candidate
            del remaining[key]
            can_wait_for_debt = (
                first_load is not None and not used_pause and not attempts
                and live and is_armed and armed == [key] and not rules and c.get("session_id")
            )
            attempts[key] = attempts.get(key, 0) + 1
            started_at = time.perf_counter()
            try:
                registration_options = {"wait_for_debt": wait_for_opening_debt} if can_wait_for_debt else {}
                done, note = try_register(page, c, rule, live, **registration_options)
            except Exception as e:
                done, note = False, (
                    f"⚠️ Автозапись не удалась ({type(e).__name__}). Запишись сам."
                )
            print(f"⏱ Попытка {attempts[key]}: {time.perf_counter()-started_at:.3f}с")
            if done or attempts[key] >= MAX_ATTEMPTS or not live:
                notify(
                    f"{c['name']}\n{c['date']}, {c['time']}\nауд. {c['room']}\n\n{note}"
                )
            else:
                print(f"  попытка {attempts[key]}: {note}")
            if not live:
                print("Рывок (пробный) завершён, заходов:", loops)
                stop = True
                break
            if done:
                completed.add(key)
                if is_armed:
                    complete_armed(armed, key)
            if done and not armed:
                if not LISTENER:
                    print(f"Рывок завершён, заходов: {loops}")
                    stop = True
                    break
                # После успеха продолжаем принимать новые заявки в этом же окне.
                rules = []
                break
        if first_load is not None:
            log_first_load_timing(page, *first_load)
        if in_place_retry is not None:
            elapsed, count = in_place_retry
            print(f"⏱ ПОВТОР ЧЕРЕЗ МЕНЮ: обновление={elapsed:.3f}с; свежих карточек={count}")
        if stop:
            return
        if not used_pause:
            page.wait_for_timeout(RETRY_PAUSE_MS)
    print(f"Рывок закончился по времени, заходов: {loops}")


def report(page, keys):
    """В конце рывка присылает текст карточек, чтобы был виден точный статус."""
    if not keys:
        return
    open_otrabotki(page)
    cards = wait_cards(page, 8)
    for k in keys:
        c = cards.get(k)
        name, date, tm = (k.split("|") + ["", ""])[:3]
        if c:
            txt = " ".join(c["text"].split())[:350]
            tg(f"📋 Итог рывка: {name}\n{date}, {tm}\n{txt}")
        else:
            tg(f"📋 Итог рывка: {name}\n{date}, {tm}\nКарточку не вижу на странице.")


def rush(page, rules, live, armed):
    if not live:
        _rush(page, rules, False, armed, print)
        return
    keys = dict.fromkeys(armed)
    try:
        with ThreadPoolExecutor(max_workers=1) as telegram:
            _rush(page, rules, live, armed, lambda message: telegram.submit(tg, message), keys)
    finally:
        try:
            report(page, keys)
        except Exception as e:
            print("report:", type(e).__name__)


# ---------- кнопка «Записаться» в Telegram (очередь) ----------

def process_taps(meta):
    """Читает нажатия кнопок (Telegram хранит их до суток) и ставит отработки в очередь."""
    try:
        updates = tg_api(
            "getUpdates", timeout=0, allowed_updates=json.dumps(["callback_query"])
        ).get("result", [])
    except Exception:
        return
    last = None
    for u in updates:
        last = u["update_id"]
        cq = u.get("callback_query") or {}
        data = cq.get("data", "")
        if not data.startswith("reg:"):
            continue
        if str(cq.get("from", {}).get("id")) != str(TG_CHAT):
            continue
        key = meta["buttons"].get(data[4:])
        try:
            tg_api(
                "answerCallbackQuery",
                callback_query_id=cq["id"],
                text="В очереди" if key else "Кнопка устарела",
            )
        except Exception:
            pass
        if not key or key in meta["armed"]:
            continue
        meta["armed"].append(key)
        name, date, tm = (key.split("|") + ["", ""])[:3]
        tg(
            f"📌 В очереди: {name}\n{date}, {tm}\n"
            f"Попробую записать с {at(RUSH_AT):%H:%M:%S} МСК."
        )
    if last is not None:
        try:
            tg_api("getUpdates", offset=last + 1, timeout=0)
        except Exception:
            pass


def wait_with_taps(t, meta):
    """Ждёт до времени t и всё это время принимает нажатия кнопок."""
    while now() < t:
        process_taps(meta)
        d = (t - now()).total_seconds()
        if d > 0:
            time.sleep(min(d, 15))


# ---------- очередь на сервере (queue.json) и слушатель кнопок ----------

def queue_update(fn=None):
    """Читает согласованный снимок очереди или меняет её под тем же замком."""
    with open("queue.lock", "a") as lk:
        fcntl.flock(lk, fcntl.LOCK_SH if fn is None else fcntl.LOCK_EX)
        try:
            with open(QUEUE_FILE, encoding="utf-8") as f:
                data = json.load(f)
        except FileNotFoundError:
            data = {}
        data.setdefault("armed", [])
        data.setdefault("buttons", {})
        if fn is not None:
            fn(data)
            temp_path = f"{QUEUE_FILE}.tmp"
            with open(temp_path, "w", encoding="utf-8") as f:
                json.dump(data, f, ensure_ascii=False, indent=2)
            os.replace(temp_path, QUEUE_FILE)
        return data


def not_past(key):
    m = re.search(r"\d{2}\.\d{2}\.\d{4}", key)
    d = date_key(m.group()) if m else None
    t = now()
    return d is None or d >= (t.year, t.month, t.day)


def listen():
    """Работает постоянно: принимает кнопки «Записаться» и «Убрать из очереди»."""
    print("Слушатель кнопок запущен")
    offset = None
    while True:
        params = {"timeout": 25, "allowed_updates": json.dumps(["callback_query"])}
        if offset is not None:
            params["offset"] = offset
        try:
            updates = tg_api("getUpdates", **params).get("result", [])
        except Exception as e:
            print("getUpdates:", type(e).__name__)
            time.sleep(3)
            continue
        for u in updates:
            offset = u["update_id"] + 1
            cq = u.get("callback_query") or {}
            data = cq.get("data", "")
            remove = data.startswith("unreg:")
            if not (remove or data.startswith("reg:")):
                continue
            if str(cq.get("from", {}).get("id")) != str(TG_CHAT):
                continue
            tid0 = data.split(":", 1)[1]
            res = {}

            def upd(d, tid=tid0, remove=remove):
                key = d["buttons"].get(tid)
                res["key"] = key
                if not key:
                    return
                if remove:
                    if key in d["armed"]:
                        d["armed"].remove(key)
                        res["removed"] = True
                elif key not in d["armed"]:
                    d["armed"].append(key)
                    res["new"] = True

            queue_update(upd)
            key = res.get("key")
            if not key:
                ans = "Кнопка устарела"
            elif remove:
                ans = "Убрано из очереди" if res.get("removed") else "Не было в очереди"
            else:
                ans = "В очереди"
            try:
                tg_api("answerCallbackQuery", callback_query_id=cq["id"], text=ans)
            except Exception:
                pass
            if not key:
                continue
            name, date, tm = (key.split("|") + ["", ""])[:3]
            if res.get("new"):
                tg(
                    f"📌 В очереди: {name}\n{date}, {tm}\n"
                    f"Попробую записать с {at(RUSH_AT):%H:%M:%S} МСК.",
                    [{"text": "❌ Убрать из очереди", "callback_data": f"unreg:{tid0}"}],
                )
            elif res.get("removed"):
                tg(
                    f"❌ Убрано из очереди: {name}\n{date}, {tm}",
                    [{"text": "✅ Записаться", "callback_data": f"reg:{tid0}"}],
                )


def taps(meta):
    if not LISTENER:
        process_taps(meta)


def wait_login(meta):
    if LISTENER:
        wait_until(at(LOGIN_AT))
    else:
        wait_with_taps(at(LOGIN_AT), meta)


# ---------- основной запуск ----------

def main():
    dry_run = os.environ.get("DRY_RUN", "0")
    if dry_run not in ("0", "1"):
        raise SystemExit("Укажите DRY_RUN=0 для обычной работы или DRY_RUN=1 для проверки.")
    if MODE == "listen":
        if dry_run == "1":
            raise SystemExit("DRY_RUN доступен для MODE=check и MODE=rush.")
        listen()
        return
    if dry_run == "1":
        run_check_or_rush(False)
        return
    with open("state.lock", "a") as lock:
        flags = fcntl.LOCK_EX if MODE == "rush" else fcntl.LOCK_EX | fcntl.LOCK_NB
        try:
            fcntl.flock(lock, flags)
        except BlockingIOError:
            print("Пропускаю проверку: другой процесс бота уже работает.")
            return
        run_check_or_rush(True)


def run_check_or_rush(live):
    t0 = now()
    in_window = False
    if MODE == "rush":
        if not (at(WINDOW_START) <= t0 < at(RUSH_END)):
            print("Рывок: сейчас не время, выхожу")
            return
        in_window = True
    elif at(WINDOW_START) <= t0 < at(RUSH_END):
        print("Окно рывка: обычную проверку пропускаю")
        return

    rules = load_json(RULES_FILE, {}).get("rules", [])
    old = load_json(STATE_FILE, {})
    tried = old.get("__tried__", [])
    if LISTENER:
        if live:
            q = queue_update(lambda d: d.update(armed=[k for k in d["armed"] if not_past(k)]))
        else:
            q = queue_update()
        meta = {"buttons": dict(q["buttons"]), "armed": list(q["armed"])}
    else:
        meta = {
            "buttons": old.get("__buttons__", {}),
            "armed": old.get("__armed__", []),
        }
    armed = meta["armed"]

    if live:
        taps(meta)
    if in_window and now() < at(LOGIN_AT):
        if live:
            wait_login(meta)
        else:
            wait_until(at(LOGIN_AT))

    with sync_playwright() as p:
        browser = p.chromium.launch()
        page = browser.new_page(viewport={"width": 1280, "height": 900})
        try:
            login(page)
        except PortalLoginError as exc:
            raise SystemExit(str(exc)) from None
        if live:
            taps(meta)

        if MODE == "rush" and (LISTENER or rules or armed):
            rush(page, rules, live, armed)
            if not live:
                return
        else:
            try:
                click_otrabotki(page, 8000)
                wait_cards(page, 8)
            except Exception:
                print("Вкладка «Отработки» не нажалась")

        sync_armed(armed)
        cards = collect(page)
        print(f"Найдено карточек: {len(cards)}")
        if not cards:
            print("Карточки не найдены, состояние не меняю")
            browser.close()
            return

        stamp = str(int(time.time()) % 100000)
        n = 0
        for key in dict.fromkeys((*armed, *cards)):
            if key not in cards:
                continue
            c = cards[key]
            if c["free"] <= 0:
                continue
            transition = old.get(key, 0) == 0
            armed_now = key in armed and now() >= at(RUSH_AT)
            rule = {} if armed_now else match_rule(c, rules)
            tkey = key + ("|armed" if armed_now else "|live")
            note, done = "", False
            if (
                rule is not None
                and tkey not in tried
                and "Отменить запись" not in c["text"]
                and not is_closed(c)
            ):
                tried.append(tkey)
                try:
                    fresh = collect(page).get(key, c)
                    done, note = try_register(page, fresh, rule, live)
                except Exception as e:
                    note = (
                        f"⚠️ Автозапись не удалась ({type(e).__name__}). "
                        "Запишись сам."
                    )
                if live and done and key in armed:
                    complete_armed(armed, key)
            if not live:
                if note:
                    print(note)
                continue
            if not (transition or note):
                continue
            msg = (
                f"🔔 Есть место!\n{c['name']}\n{c['date']}, {c['time']}\n"
                f"ауд. {c['room']}\nСвободно: {c['free']} из {c['total']}\n{URL}"
            )
            if note:
                msg += "\n\n" + note
            buttons = None
            if not done and "Отменить запись" not in c["text"] and key not in armed:
                tid = f"{stamp}_{n}"
                n += 1
                meta["buttons"][tid] = key
                if LISTENER:
                    queue_update(lambda d, t=tid, k=key: d["buttons"].update({t: k}))
                buttons = [
                    {"text": "✅ Записаться", "callback_data": f"reg:{tid}"},
                    {"text": "❌ Убрать из очереди", "callback_data": f"unreg:{tid}"},
                ]
            tg(msg, buttons)
        browser.close()

    if not live:
        return
    tried = [t for t in tried if t.rsplit("|", 1)[0] in cards]
    data = {k: c["free"] for k, c in cards.items()}
    data["__tried__"] = tried
    if LISTENER:
        def finish(d):
            d["armed"] = [k for k in d["armed"] if not_past(k)]
            d["buttons"] = {
                t: k
                for t, k in d["buttons"].items()
                if k in cards or k in d["armed"]
            }

        queue_update(finish)
    else:
        data["__armed__"] = [k for k in armed if k in cards]
        data["__buttons__"] = {
            t: k for t, k in meta["buttons"].items() if k in cards
        }
    temp_path = f"{STATE_FILE}.tmp"
    with open(temp_path, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
    os.replace(temp_path, STATE_FILE)


if __name__ == "__main__":
    main()
