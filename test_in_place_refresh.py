import os
import unittest

from playwright.sync_api import sync_playwright

from test_login import monitor


class InPlaceRefreshTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        playwright = sync_playwright().start()
        cls.addClassCleanup(playwright.stop)
        cls.browser = playwright.chromium.launch(
            executable_path=os.environ.get("PLAYWRIGHT_EXECUTABLE_PATH"),
        )
        cls.addClassCleanup(cls.browser.close)

    def setUp(self):
        self.page = self.browser.new_page()
        self.addCleanup(self.page.close)
        self.page.route("**/*", lambda route: route.abort())
        self.page.set_content("""
            <button type="button" id="menu">Отработки</button>
            <h1>Отработки</h1>
            <main>
                <article data-session-id="target">
                    Тестовая карточка<br>16.12.2026<br>08:00–09:00<br>
                    <span>Записано 5 из 5</span>
                </article>
                <article data-session-id="other">
                    Другая карточка<br>16.12.2026<br>09:00–10:00<br>
                    <span>Записано 3 из 5</span>
                </article>
            </main>
            <script>
                window.clicks = [];
                document.querySelector('#menu').onclick = event => {
                    window.clicks.push(event.isTrusted);
                };
            </script>
        """)

    def test_waits_until_old_cards_are_gone_and_replacements_are_valid(self):
        self.page.evaluate("""() => {
            document.querySelector('#menu').addEventListener('click', () => {
                const main = document.querySelector('main');
                const old = main.firstElementChild;
                const fresh = old.cloneNode(true);
                fresh.querySelector('span').remove();
                main.append(fresh);
                setTimeout(() => {
                    main.firstElementChild.remove();
                    main.firstElementChild.remove();
                    fresh.insertAdjacentHTML('beforeend', '<span>Записано 2 из 5</span>');
                }, 75);
            });
        }""")

        cards = monitor.refresh_cards_in_place(self.page)

        self.assertEqual(len(cards), 1)
        self.assertEqual(next(iter(cards.values()))["session_id"], "target")
        self.assertEqual(next(iter(cards.values()))["free"], 3)
        self.assertEqual(self.page.evaluate("window.clicks"), [True])

    def test_does_not_accept_cards_that_were_preserved_or_mutated(self):
        self.page.evaluate("""() => {
            document.querySelector('#menu').addEventListener('click', () => {
                document.querySelector('main span').textContent = 'Записано 1 из 5';
            });
        }""")

        self.assertEqual(monitor.refresh_cards_in_place(self.page, timeout_ms=250), {})
        self.assertEqual(self.page.evaluate("window.clicks"), [True])

    def test_does_not_click_if_menu_unavailable_or_session_ids_missing(self):
        menu = self.page.locator("#menu")
        menu.evaluate("button => { button.hidden = true; }")
        self.assertIsNone(monitor.refresh_cards_in_place(self.page))
        menu.evaluate("button => { button.hidden = false; }")
        self.page.locator("article").evaluate_all(
            "cards => cards.forEach(card => card.removeAttribute('data-session-id'))"
        )
        self.assertIsNone(monitor.refresh_cards_in_place(self.page))
        self.assertEqual(self.page.evaluate("window.clicks"), [])

    def test_a_navigation_after_native_click_does_not_adopt_the_new_document(self):
        self.page.route("https://portal.fixture/redirect", lambda route: route.fulfill(
            status=200, content_type="text/html",
            body="<article data-session-id='new'>Новый<br>16.12.2026<br>Записано 0 из 3</article>",
        ))
        self.page.evaluate("""() => {
            document.querySelector('#menu').addEventListener('click', () => {
                location.href = 'https://portal.fixture/redirect';
            });
        }""")

        self.assertEqual(monitor.refresh_cards_in_place(self.page), {})
        self.assertEqual(self.page.url, "https://portal.fixture/redirect")
