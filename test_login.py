import os
import time
import unittest
from unittest.mock import patch

from playwright.sync_api import sync_playwright

with patch.dict(os.environ, {
    "PORTFOLIO_LOGIN": "fixture-login",
    "PORTFOLIO_PASSWORD": "fixture-password",
    "TG_TOKEN": "fixture-token",
    "TG_CHAT_ID": "0",
}):
    import monitor


class PortalLoginTests(unittest.TestCase):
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

    def serve_login(self, submit_script):
        def serve(route):
            if route.request.url != monitor.URL:
                route.abort()
                return
            route.fulfill(status=200, content_type="text/html; charset=utf-8", body=f"""
                <form>
                    <input type="text" name="login">
                    <input type="password">
                    <button>Войти</button>
                </form>
                <script>
                    document.querySelector('form').addEventListener('submit', event => {{
                        event.preventDefault();
                        {submit_script}
                    }});
                </script>
            """)

        self.page.route("**/*", serve)

    def test_waits_until_authenticated_menu_opens_without_a_fixed_pause(self):
        self.serve_login("""
            setTimeout(() => {
                document.querySelector('form').replaceChildren();
                const menu = document.createElement('button');
                menu.setAttribute('aria-label', 'Открыть меню');
                menu.addEventListener('click', () => {
                    document.body.insertAdjacentHTML('beforeend', '<a>Отработки</a>');
                });
                document.body.append(menu);
            }, 250);
        """)

        started = time.monotonic()
        monitor.login(self.page)

        self.assertTrue(self.page.get_by_text("Отработки", exact=True).is_visible())
        self.assertLess(time.monotonic() - started, 5)

    def test_rejects_unsuccessful_login_even_if_other_menu_is_present(self):
        self.serve_login("""
            document.body.insertAdjacentHTML('beforeend',
                '<header><button aria-label="Меню">Меню</button></header>');
        """)

        with self.assertRaisesRegex(RuntimeError, "^Не удалось подтвердить вход"):
            monitor.login(self.page, timeout=1000)

    def test_requires_logged_in_navigation_after_form_is_removed(self):
        self.serve_login("document.querySelector('form').remove();")

        with self.assertRaisesRegex(RuntimeError, "^Не удалось подтвердить вход"):
            monitor.login(self.page, timeout=1000)


if __name__ == "__main__":
    unittest.main()
