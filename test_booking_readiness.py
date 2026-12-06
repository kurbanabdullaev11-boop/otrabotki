import os
import unittest
from unittest.mock import patch

from playwright.sync_api import sync_playwright

with patch.dict(os.environ, {
    "PORTFOLIO_LOGIN": "fixture",
    "PORTFOLIO_PASSWORD": "fixture",
    "TG_TOKEN": "fixture",
    "TG_CHAT_ID": "0",
}):
    import monitor


class BookingReadinessTests(unittest.TestCase):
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

    def setup_card(self, on_selection, *, initially_disabled=False):
        self.page.set_content("""
            <article data-session-id="target">
                Занятие<br>10.12.2030<br>09:00 – 10:00<br>
                <p>Записано 2 из 5</p>
                <select>
                    <option>Выберите задолженность</option>
                    <option>Задолженность</option>
                    <option>Другая задолженность</option>
                </select>
                <button>Записаться позже</button>
            </article>
            <article data-session-id="other">
                <button>Записаться</button>
            </article>
            <script>
                window.clicks = [];
                document.addEventListener('click', event => {
                    if (event.target.tagName !== 'BUTTON') return;
                    const card = event.target.closest('article');
                    clicks.push([card.dataset.sessionId, event.target.textContent]);
                    event.target.textContent = 'Отменить запись';
                    card.querySelector('p')?.replaceChildren('Записано 3 из 5');
                    window.clickedAt = performance.now();
                });
            </script>
        """)
        if initially_disabled:
            self.page.locator('[data-session-id="target"]').evaluate("""
                card => card.insertAdjacentHTML('beforeend', '<button disabled>Записаться</button>')
            """)
        self.page.evaluate(f"""() => {{
            const card = document.querySelector('[data-session-id="target"]');
            card.querySelector('select').addEventListener('change', () => {{
                setTimeout(() => {{ {on_selection} }}, 300);
            }});
        }}""")
        return next(iter(monitor.collect(self.page).values()))

    def test_detects_new_button_on_rerender_and_clicks_only_the_target(self):
        card = self.setup_card("""
            const replacement = card.cloneNode(true);
            replacement.querySelector('select').selectedIndex = 1;
            replacement.insertAdjacentHTML('beforeend', '<button>Записаться</button>');
            card.replaceWith(replacement);
            window.readyAt = performance.now();
        """)

        registered, _ = monitor.try_register(self.page, card, {}, live=True)

        self.assertTrue(registered)
        self.assertEqual(self.page.evaluate("clicks"), [["target", "Записаться"]])
        self.assertGreaterEqual(self.page.evaluate("clickedAt - readyAt"), 0)

    def test_waits_until_the_target_button_is_enabled(self):
        card = self.setup_card("""
            card.querySelector('button:disabled').disabled = false;
            window.readyAt = performance.now();
        """, initially_disabled=True)
        self.page.locator('[data-session-id="other"] button').evaluate(
            "button => button.textContent = 'Запись закрыта'"
        )

        registered, _ = monitor.try_register(self.page, card, {}, live=True)

        self.assertTrue(registered)
        self.assertEqual(self.page.evaluate("clicks"), [["target", "Записаться"]])
        self.assertGreaterEqual(self.page.evaluate("clickedAt - readyAt"), 0)

    def test_leaves_card_promptly_when_the_portal_closes_booking_during_selection(self):
        card = self.setup_card("""
            const button = card.querySelector('button:disabled');
            button.textContent = 'Запись закрыта';
            card.querySelector('p').textContent = 'Записано 5 из 5';
        """, initially_disabled=True)
        with patch.object(monitor, "BOOKING_CLICK_TIMEOUT_MS", 1200):
            registered, note = monitor.try_register(self.page, card, {}, live=True)

        self.assertFalse(registered)
        self.assertIn("Портал закрыл запись", note)
        self.assertEqual(self.page.evaluate("clicks"), [])

    def test_does_not_click_if_the_card_rerender_loses_the_selected_debt(self):
        card = self.setup_card("""
            const replacement = card.cloneNode(true);
            replacement.querySelector('select').selectedIndex = 2;
            replacement.insertAdjacentHTML('beforeend', '<button>Записаться</button>');
            card.replaceWith(replacement);
        """)
        with patch.object(monitor, "BOOKING_CLICK_TIMEOUT_MS", 1000, create=True):
            registered, _ = monitor.try_register(self.page, card, {}, live=True)

        self.assertFalse(registered)
        self.assertEqual(self.page.evaluate("clicks"), [])

    def test_only_a_visible_cancel_action_on_the_target_confirms_a_booking(self):
        self.page.set_content("""
            <article data-session-id="other"><button>Отменить запись</button></article>
            <article data-session-id="target">
                <p>Отменить запись</p><button>Отменить запись нельзя</button>
                <button hidden>Отменить запись</button><button>Отменить ожидание</button>
            </article>
        """)
        selector = 'article[data-session-id="target"]'
        self.assertFalse(monitor.wait_booking_confirmation(self.page, selector, True, 350))
        self.page.evaluate("""() => setTimeout(() => {
            const card = document.querySelector('[data-session-id="target"]');
            const replacement = card.cloneNode(false);
            replacement.innerHTML = '<button><span>Отменить</span> запись</button>';
            card.replaceWith(replacement);
        }, 40)""")
        self.assertTrue(monitor.wait_booking_confirmation(self.page, selector, True, 500))

    def test_confirmation_remains_scoped_if_the_portal_changes_the_controls(self):
        self.page.set_content("""
            <article data-session-id="target" data-cardidx="0">
                <span id="action-label" hidden>Отменить запись</span>
                <button aria-labelledby="action-label"><span>×</span></button>
            </article>
        """)
        self.assertTrue(monitor.wait_booking_confirmation(
            self.page, 'article[data-session-id="target"]', True, 500
        ))
        self.assertTrue(monitor.wait_booking_confirmation(self.page, '[data-cardidx="0"]', False, 500))

    def test_confirmation_survives_a_navigation_after_submission(self):
        self.page.route("https://fixture.invalid/**", lambda route: route.fulfill(
            content_type="text/html; charset=utf-8",
            body='<article data-session-id="target"><button>Отменить запись</button></article>',
        ))
        self.page.set_content('<article data-session-id="target"><button>Записаться</button></article>')
        self.page.evaluate("""() => setTimeout(() => location.href = 'https://fixture.invalid/done', 50)""")
        self.assertTrue(monitor.wait_booking_confirmation(
            self.page, 'article[data-session-id="target"]', True, 1600
        ))


if __name__ == "__main__":
    unittest.main()
