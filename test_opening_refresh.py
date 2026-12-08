import os
import unittest

from playwright.sync_api import sync_playwright

from test_login import monitor


FIXTURE = """
<button id="menu">Отработки</button>
<main>
    <article data-session-id="target">
        Пример<br>16.12.2030<br>09:00–10:00<br>Записано 5 из 5
    </article>
</main>
<script>
    window.clicks = [];
    window.replaceCards = () => {
        document.querySelector('main').innerHTML = `
            <article data-session-id="target">
                Пример<br>16.12.2030<br>09:00–10:00<br>Записано 3 из 5
            </article>
        `;
    };
    document.querySelector('#menu').onclick = event => window.clicks.push(event.isTrusted);
</script>
"""


class OpeningRefreshTests(unittest.TestCase):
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

        def serve(route):
            if route.request.url == "https://portal.fixture/":
                route.fulfill(status=200, content_type="text/html; charset=utf-8", body=FIXTURE)
            elif route.request.url in ("https://portal.fixture/cards", "https://other.fixture/cards"):
                route.fulfill(status=200, headers={"access-control-allow-origin": "*"}, body="fixture")
            else:
                route.abort()

        self.page.route("**/*", serve)
        self.page.goto("https://portal.fixture/")

    def test_accepts_replacement_after_fresh_same_origin_response(self):
        self.page.evaluate("""() => {
            document.querySelector('#menu').addEventListener('click', () =>
                fetch('/cards').then(response => response.text()).then(replaceCards)
            );
        }""")

        cards, elapsed = monitor.refresh_opening_cards(self.page)

        self.assertEqual(len(cards), 1)
        self.assertEqual(next(iter(cards.values()))["free"], 2)
        self.assertGreater(elapsed, 0)
        self.assertEqual(self.page.evaluate("window.clicks"), [True])

    def test_declines_response_started_before_click_and_a_cross_origin_response(self):
        self.page.evaluate("() => fetch('/cards').then(response => response.text())")
        self.page.evaluate("""() => {
            document.querySelector('#menu').addEventListener('click', () =>
                fetch('https://other.fixture/cards').then(response => response.text()).then(replaceCards)
            );
        }""")

        cards, elapsed = monitor.refresh_opening_cards(self.page, timeout_ms=350)

        self.assertEqual(cards, {})
        self.assertIsNotNone(elapsed)
        self.assertEqual(self.page.evaluate("window.clicks"), [True])

    def test_declines_replacement_without_network(self):
        self.page.evaluate("""() => {
            document.querySelector('#menu').addEventListener('click', replaceCards);
        }""")

        cards, elapsed = monitor.refresh_opening_cards(self.page, timeout_ms=350)

        self.assertEqual(cards, {})
        self.assertIsNotNone(elapsed)

    def test_ignores_replacement_before_the_trusted_click(self):
        self.page.evaluate("""() => {
            const menu = document.querySelector('#menu');
            menu.disabled = true;
            menu.addEventListener('click', () => fetch('/cards'));
            setTimeout(() => {
                replaceCards();
                menu.disabled = false;
            }, 120);
        }""")

        cards, elapsed = monitor.refresh_opening_cards(self.page, timeout_ms=600)

        self.assertEqual(cards, {})
        self.assertIsNotNone(elapsed)
        self.assertEqual(self.page.evaluate("window.clicks"), [True])

    def test_declines_navigation_after_click(self):
        self.page.route("https://portal.fixture/another", lambda route: route.fulfill(
            status=200, content_type="text/html; charset=utf-8",
            body=FIXTURE.replace('Записано 5 из 5', 'Записано 1 из 5'),
        ))
        self.page.evaluate("""() => {
            document.querySelector('#menu').addEventListener('click', () => location.href = '/another');
        }""")

        cards, _ = monitor.refresh_opening_cards(self.page, timeout_ms=600)

        self.assertEqual(cards, {})
        self.assertEqual(self.page.url, "https://portal.fixture/another")

    def test_returns_ineligible_without_click_if_stable_ids_missing(self):
        self.page.locator("article").evaluate("card => card.removeAttribute('data-session-id')")

        self.assertEqual(monitor.refresh_opening_cards(self.page), (None, None))
        self.assertEqual(self.page.evaluate("window.clicks"), [])
