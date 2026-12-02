import fcntl
import json
import os
import re
import time
import urllib.parse
import urllib.request
from datetime import datetime
from zoneinfo import ZoneInfo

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
QUEUE_FILE = "queue.json"
# Окно рывка по московскому времени
LOGIN_AT = (7, 55, 0)      # во столько бот входит в портфолио и открывает меню
RUSH_AT = (7, 59, 59)      # во столько первый раз жмёт «Отработки»
RUSH_END = (8, 4, 0)       # до сюда крутит цикл
WINDOW_START = (7, 30, 0)  # с этого времени работает только рывок, обычные проверки молчат
RETRY_PAUSE_MS = 400       # пауза между заходами меню -> «Отработки»
MAX_ATTEMPTS = 6           # попыток записи на одну карточку

JS = """
() => {
  const has = t => /Записано\\s*\\d+\\s*из\\s*\\d+/.test(t) && /\\d{2}\\.\\d{2}\\.\\d{4}/.test(t);
  const count = t => (t.match(/Записано\\s*\\d+\\s*из\\s*\\d+/g) || []).length;
  const out = [];
  let i = 0;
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
      root.setAttribute('data-cardidx', String(i));
      out.push([i, root.innerText]);
      i++;
    }
  }
  return out;
}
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
        time.sleep(min(d - 1, 30) if d > 2 else 0.005)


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
    tg_api("sendMessage", **params)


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
    m = re.search(r"Записано\s*(\d+)\s*из\s*(\d+)", text)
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


def collect(page):
    cards = {}
    for idx, t in page.evaluate(JS):
        try:
            c = parse(t)
            c["idx"] = idx
            cards[c["key"]] = c
        except Exception as e:
            print("  ошибка разбора:", e)
    return cards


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
        dated = [(date_key(l), i, l) for i, l in real if date_key(l)]
        if dated:
            dated.sort(reverse=(how.lower() == "newest"))
            return dated[0][1], dated[0][2]
        return real[0]
    for i, l in real:
        if how.lower() in l.lower():
            return i, l
    return None


# ---------- вход, меню, всплывающие окна ----------

def login(page):
    page.goto(URL, wait_until="networkidle")
    page.locator("input[type=password]").first.fill(PASSWORD)
    page.locator(
        "input:not([type=password]):not([type=hidden]):not([type=checkbox])"
    ).first.fill(LOGIN)
    page.get_by_role("button", name="Войти").first.click()
    page.wait_for_timeout(5000)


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
        page.wait_for_timeout(200)
    item.click(timeout=1000)  # не нашли: бросит TimeoutError


def open_otrabotki(page):
    """Выход в главное меню и заход в «Отработки» (так сайт обновляет данные)."""
    try:
        page.goto(URL, wait_until="domcontentloaded", timeout=10000)
    except Exception:
        pass  # сайт тормозит, пробуем жать кнопку на том, что успело загрузиться
    dismiss(page)
    click_otrabotki(page, 10000)


def wait_cards(page, limit=12):
    end = time.time() + limit
    while time.time() < end:
        try:
            cards = collect(page)
            if cards:
                return cards
        except Exception:
            pass
        page.wait_for_timeout(150)
    return {}


# ---------- запись ----------

def find_register_button(card):
    b = card.locator(
        "button:has-text('Записаться'), [role=button]:has-text('Записаться'), "
        "a:has-text('Записаться')"
    )
    if b.count():
        return b.first
    return card.locator("button").filter(
        has_not_text=re.compile("закрыта|Отменить", re.I)
    ).first


def is_closed(c):
    return "закрыта" in c["text"].lower()


def try_register(page, c, rule, live):
    card = page.locator(f'[data-cardidx="{c["idx"]}"]')
    step = "поиск карточки"
    try:
        label = "без выбора задолженности"
        idx = None
        sel = card.locator("select").first
        step = "список задолженностей"
        if not card.locator("select").count():
            return False, "⚠️ Не нашёл список задолженностей, «Записаться» не нажимал."
        opts = sel.evaluate(
            "s => [...s.options].map((o, i) => [i, o.text.trim()])", timeout=8000
        )
        choice = pick_option(opts, "first")
        if not choice:
            return False, "⚠️ В списке нет задолженностей, «Записаться» не нажимал."
        idx, label = choice
        if not live:
            return False, f"🧪 Пробный режим: записал бы на задолженность «{label}»."
        before = page.get_by_text("Отменить запись").count()
        step = "выбор задолженности"
        sel.select_option(index=idx, timeout=8000)
        page.wait_for_timeout(100)
        chosen = sel.evaluate(
            "s => s.options[s.selectedIndex] ? s.options[s.selectedIndex].text.trim() : ''",
            timeout=5000,
        )
        if not chosen or "Выберите" in chosen:
            return False, "⚠️ Задолженность не выбралась, «Записаться» не нажимал."
        dismiss(page)
        step = "кнопка «Записаться»"
        btn = find_register_button(card)
        try:
            btn.click(timeout=8000)
        except Exception:
            dismiss(page)
            btn.click(timeout=3000, force=True)
        step = "подтверждение записи"
        end = time.time() + 6
        while time.time() < end:
            if page.get_by_text("Отменить запись").count() > before:
                return True, f"✅ Записал тебя на «{label}»."
            page.wait_for_timeout(150)
        return False, "⚠️ Нажал «Записаться», но подтверждения не вижу. Проверь на сайте."
    except Exception as e:
        first = (str(e).strip().splitlines() or [""])[0][:120]
        print(f"  ошибка на шаге «{step}»: {type(e).__name__}: {first}")
        return False, f"⚠️ Не удалось на шаге «{step}» ({type(e).__name__}). Запишись сам."


def rush(page, rules, live, armed):
    """В 7:59:59 жмёт меню -> «Отработки» по кругу, пока не запишется."""
    # заранее: главная страница и открытое меню
    try:
        page.goto(URL, wait_until="domcontentloaded", timeout=15000)
        dismiss(page)
        ok = prepare_menu(page)
        print("Меню подготовлено" if ok else "Меню подготовить не удалось")
    except Exception as e:
        print("Подготовка меню:", type(e).__name__)
    wait_until(at(RUSH_AT))
    deadline = at(RUSH_END)
    attempts = {}
    loops = 0
    first = True
    while now() < deadline:
        loops += 1
        try:
            if first:
                first = False
                click_otrabotki(page, 10000)  # без перезагрузки, ровно в 7:59:59
            else:
                open_otrabotki(page)
            cards = wait_cards(page)
        except Exception as e:
            print(f"  заход {loops}: {type(e).__name__}")
            page.wait_for_timeout(RETRY_PAUSE_MS)
            continue
        for key, c in cards.items():
            if c["free"] <= 0 or "Отменить запись" in c["text"] or is_closed(c):
                continue
            is_armed = key in armed
            rule = {} if is_armed else match_rule(c, rules)
            if rule is None or attempts.get(key, 0) >= MAX_ATTEMPTS:
                continue
            attempts[key] = attempts.get(key, 0) + 1
            real = live or is_armed
            try:
                done, note = try_register(page, c, rule, real)
            except Exception as e:
                done, note = False, (
                    f"⚠️ Автозапись не удалась ({type(e).__name__}). Запишись сам."
                )
            if done or attempts[key] >= MAX_ATTEMPTS or not real:
                tg(
                    f"{c['name']}\n{c['date']}, {c['time']}\nауд. {c['room']}\n\n{note}"
                )
            else:
                print(f"  попытка {attempts[key]}: {note}")
            if done and is_armed:
                armed.remove(key)
            if done and not armed:
                print(f"Рывок завершён, заходов: {loops}")
                return
            if not real:
                print(f"Рывок (пробный) завершён, заходов: {loops}")
                return
        page.wait_for_timeout(RETRY_PAUSE_MS)
    print(f"Рывок закончился по времени, заходов: {loops}")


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
            "Запишу, как только откроется запись (в 7:59:59)."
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

def queue_update(fn):
    """Читает и меняет queue.json под замком, чтобы два процесса не мешали друг другу."""
    with open("queue.lock", "a") as lk:
        fcntl.flock(lk, fcntl.LOCK_EX)
        data = load_json(QUEUE_FILE, {})
        data.setdefault("armed", [])
        data.setdefault("buttons", {})
        fn(data)
        with open(QUEUE_FILE, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
        return data


def not_past(key):
    m = re.search(r"\d{2}\.\d{2}\.\d{4}", key)
    d = date_key(m.group()) if m else None
    t = now()
    return d is None or d >= (t.year, t.month, t.day)


def listen():
    """Работает постоянно: мгновенно принимает нажатия «Записаться» и ставит в очередь."""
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
            if not data.startswith("reg:"):
                continue
            if str(cq.get("from", {}).get("id")) != str(TG_CHAT):
                continue
            res = {}

            def upd(d, tid=data[4:]):
                key = d["buttons"].get(tid)
                res["key"] = key
                if key and key not in d["armed"]:
                    d["armed"].append(key)
                    res["new"] = True

            queue_update(upd)
            key = res.get("key")
            try:
                tg_api(
                    "answerCallbackQuery",
                    callback_query_id=cq["id"],
                    text="В очереди" if key else "Кнопка устарела",
                )
            except Exception:
                pass
            if res.get("new"):
                name, date, tm = (key.split("|") + ["", ""])[:3]
                tg(
                    f"📌 В очереди: {name}\n{date}, {tm}\n"
                    "Запишу, как только откроется запись (в 7:59:59)."
                )


def taps(meta):
    if not LISTENER:
        process_taps(meta)


def wait_login(meta):
    if LISTENER:
        wait_until(at(LOGIN_AT))
    else:
        wait_with_taps(at(LOGIN_AT), meta)


# ---------- тест меню: присылает скриншоты в Telegram ----------

def tg_photo(path, caption=""):
    boundary = "----bot" + str(int(time.time() * 1000))

    def part(name, value):
        return (
            f'--{boundary}\r\nContent-Disposition: form-data; name="{name}"\r\n\r\n{value}\r\n'
        ).encode()

    with open(path, "rb") as f:
        img = f.read()
    body = part("chat_id", TG_CHAT) + part("caption", caption)
    body += (
        f'--{boundary}\r\nContent-Disposition: form-data; name="photo"; '
        'filename="shot.png"\r\nContent-Type: image/png\r\n\r\n'
    ).encode() + img + f"\r\n--{boundary}--\r\n".encode()
    req = urllib.request.Request(
        f"https://api.telegram.org/bot{TG_TOKEN}/sendPhoto",
        data=body,
        headers={"Content-Type": f"multipart/form-data; boundary={boundary}"},
    )
    urllib.request.urlopen(req, timeout=60).read()


def run_test():
    """Входит, открывает меню, жмёт «Отработки» и присылает два скриншота."""
    with sync_playwright() as p:
        browser = p.chromium.launch()
        page = browser.new_page(viewport={"width": 1280, "height": 900})
        login(page)
        page.goto(URL, wait_until="domcontentloaded", timeout=15000)
        dismiss(page)
        ok = prepare_menu(page)
        page.screenshot(path="/tmp/t1.png")
        tg_photo("/tmp/t1.png", f"1/3 Меню подготовлено: {'да' if ok else 'НЕТ'}")
        try:
            click_otrabotki(page, 10000)
            page.wait_for_timeout(3000)
            n = len(collect(page))
            msg = f"2/3 После нажатия «Отработки»: карточек {n}"
        except Exception as e:
            msg = f"2/3 «Отработки» не нажались ({type(e).__name__})"
        page.screenshot(path="/tmp/t2.png")
        tg_photo("/tmp/t2.png", msg)

        # 3/3: поиск нужной отработки и выбор задолженности (БЕЗ нажатия «Записаться»)
        try:
            rules = load_json(RULES_FILE, {}).get("rules", [])
            armed = queue_update(lambda d: None)["armed"] if LISTENER else []
            cards = collect(page)
            target, why, rule = None, "", {}
            for key, c in cards.items():
                if c["free"] > 0 and key in armed:
                    target, why, rule = c, "из очереди (кнопка в Telegram)", {}
                    break
            if not target:
                for key, c in cards.items():
                    r = match_rule(c, rules) if c["free"] > 0 else None
                    if r is not None:
                        target, why, rule = c, "по правилу из rules.json", r
                        break
            if not target:
                for key, c in cards.items():
                    if c["free"] > 0:
                        target, why, rule = c, "просто первая со свободным местом (для примера)", {}
                        break
            if not target and cards:
                target, why, rule = list(cards.values())[0], "свободных мест нет, беру первую (для примера)", {}
            if not target:
                tg("3/3 Карточек не нашёл, показывать нечего.")
            else:
                card = page.locator(f'[data-cardidx="{target["idx"]}"]')
                card.scroll_into_view_if_needed(timeout=5000)
                card.evaluate(
                    "el => { el.style.outline = '4px solid #00e676'; el.style.outlineOffset = '2px'; }"
                )
                label = "выбора задолженности у карточки нет"
                if card.locator("select").count():
                    sel = card.locator("select").first
                    opts = sel.evaluate(
                        "s => [...s.options].map((o, i) => [i, o.text.trim()])", timeout=8000
                    )
                    choice = pick_option(opts, "first")
                    if choice:
                        idx, label = choice
                        sel.select_option(index=idx, timeout=8000)
                        page.wait_for_timeout(500)
                    else:
                        label = "подходящую задолженность не нашёл"
                btns = [t.strip() for t in card.locator("button").all_inner_texts()]
                btn = find_register_button(card)
                has_btn = btn.count() > 0
                if has_btn:
                    btn.evaluate("el => { el.style.outline = '4px solid #ff1744'; }")
                page.wait_for_timeout(300)
                page.screenshot(path="/tmp/t3.png")
                tg_photo(
                    "/tmp/t3.png",
                    f"3/3 Нашёл: {target['name']}, {target['date']} {target['time']} "
                    f"({why}). Свободно: {target['free']}. Задолженность: «{label}». "
                    f"Кнопки в карточке: {btns}. "
                    f"Нужная кнопка: {'найдена (красная рамка)' if has_btn else 'не найдена'}. "
                    "Я её НЕ нажимал.",
                )
        except Exception as e:
            tg(f"3/3 Не получилось показать выбор ({type(e).__name__}).")
        browser.close()


# ---------- основной запуск ----------

def main():
    if MODE == "listen":
        listen()
        return
    if MODE == "test":
        run_test()
        return
    cfg = load_json(RULES_FILE, {})
    rules = cfg.get("rules", [])
    live = True  # пробный режим убран: бот всегда записывает по-настоящему
    old = load_json(STATE_FILE, {})
    tried = old.get("__tried__", [])
    suffix = "|live"
    if LISTENER:
        q = queue_update(lambda d: d.update(armed=[k for k in d["armed"] if not_past(k)]))
        meta = {"buttons": dict(q["buttons"]), "armed": list(q["armed"])}
    else:
        meta = {
            "buttons": old.get("__buttons__", {}),
            "armed": old.get("__armed__", []),
        }
    armed = meta["armed"]
    armed_start = list(armed)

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

    taps(meta)
    if in_window and now() < at(LOGIN_AT):
        wait_login(meta)

    with sync_playwright() as p:
        browser = p.chromium.launch()
        page = browser.new_page(viewport={"width": 1280, "height": 900})
        login(page)
        taps(meta)

        if MODE == "rush" and (rules or armed):
            rush(page, rules, live, armed)
        else:
            try:
                click_otrabotki(page, 8000)
                page.wait_for_timeout(3000)
            except Exception:
                print("Вкладка «Отработки» не нажалась")
                try:
                    page.screenshot(path="/root/debug.png")
                except Exception:
                    pass

        cards = collect(page)
        print(f"Найдено карточек: {len(cards)}")
        if not cards:
            print("Карточки не найдены, состояние не меняю")
            browser.close()
            return

        stamp = str(int(time.time()) % 100000)
        n = 0
        for key, c in list(cards.items()):
            if c["free"] <= 0:
                continue
            transition = old.get(key, 0) == 0
            armed_now = key in armed and now() >= at(RUSH_AT)
            rule = {} if armed_now else match_rule(c, rules)
            tkey = key + ("|armed" if armed_now else suffix)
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
                    done, note = try_register(page, fresh, rule, live or armed_now)
                except Exception as e:
                    note = (
                        f"⚠️ Автозапись не удалась ({type(e).__name__}). "
                        "Запишись сам."
                    )
                if done and key in armed:
                    armed.remove(key)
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
                buttons = [{"text": "✅ Записаться", "callback_data": f"reg:{tid}"}]
            for i in range(1 if done else 5):
                tg(msg, buttons)
                time.sleep(5)
        browser.close()

    tried = [t for t in tried if t.rsplit("|", 1)[0] in cards]
    data = {k: c["free"] for k, c in cards.items()}
    data["__tried__"] = tried
    if LISTENER:
        registered = set(armed_start) - set(armed)

        def finish(d):
            d["armed"] = [k for k in d["armed"] if k not in registered and not_past(k)]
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
    with open(STATE_FILE, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)


if __name__ == "__main__":
    main()
